// Keep "call for contributors" index issues up to date (.github/workflows/index-issues.yml, issue #2646).
// Marks closed items `- [x] ~~#N~~`, notes `(claimed)` on assigned open items, and closes empty indexes.

const INDEX_TITLE = /^call for contributors:/i;
const BATCH_SIZE = 50;
const MAX_GRAPHQL_INT = 2147483647;
const FENCE_RE = /^ {0,3}(`{3,}|~{3,})/;
// Any unordered list item starting with an issue reference (`- #1`, `* [#1](url)`, `- owner/repo#1`, etc.).
const ISSUE_BULLET_START_RE =
  /^\s*[-*+]\s+(?:\[[ xX]\]\s+)?(?:(?:~~)?#\d+(?:~~)?(?!\w)|\[(?:~~)?(?:[\w.-]+\/[\w.-]+)?#\d+(?:~~)?\]\([^)\r\n]+\)|https?:\/\/github\.com\/[\w.-]+\/[\w.-]+\/issues\/\d+|(?:~~)?[\w.-]+\/[\w.-]+#\d+(?:~~)?(?!\w))/;
const UNCHECKED_TASK_BULLET_RE = /^\s*[-*+]\s+\[\s\]\s+\S/;
const LEADING_SEP_REF_RE = /^\s*(?:(?:[,/&|;+:—–-]|and\b|or\b)\s*)+(?:~~#\d+~~|#\d+)(?!\w)/i;
// Literal regex for leading task bullets: supports `-`/`*`/`+`, optional checkbox, `,` / `, and` / `, &` / `&` / `and` / `/` joiners, and `: description`.
const BULLET_RE =
  /^(\s*[-*+]\s+)(\[[ xX]\]\s+)?((?:~~#\d+~~|#\d+)(?:\s*\(claimed\))?(?:(?:\s*,\s*(?:(?:&|and)\s+)?|\s*\/\s*|\s+(?:&|and)\s+)(?:~~#\d+~~|#\d+)(?:\s*\(claimed\))?)*)(.*)$/;

function isIndexIssue(issue) {
  return Boolean(issue && !issue.pull_request && INDEX_TITLE.test(issue.title || ""));
}

function nextFence(fence, line) {
  const match = FENCE_RE.exec(line);
  if (!match) return fence;
  const marker = match[1];
  if (!fence) {
    // CommonMark: backtick fence info strings cannot contain backticks (e.g. ```example``` is inline code).
    if (marker[0] === "`" && line.slice(match[0].length).includes("`")) return fence;
    return { char: marker[0], len: marker.length };
  }
  if (marker[0] === fence.char && marker.length >= fence.len && /^ {0,3}[`~]+\s*$/.test(line)) {
    return null;
  }
  return fence;
}

function parseBullet(line) {
  const match = BULLET_RE.exec(line);
  if (!match) return null;
  const [, prefix, boxPart, refsPart, rawRest] = match;
  // Description text (if any) must start with whitespace or `:`/`—`/`–` followed by whitespace/end so `#123foo` is rejected.
  if (rawRest && !/^(?:\s|[:—–](?:\s|$))/.test(rawRest)) return null;
  // If the remainder begins with another separator + `#N` (e.g. `or #3`), treat the bullet as unparsed so it cannot close stale.
  if (rawRest && LEADING_SEP_REF_RE.test(rawRest)) return null;
  const rawMatches = [...refsPart.matchAll(/#(\d+)/g)];
  if (!rawMatches.length) return null;
  const numbers = [];
  for (const [, digits] of rawMatches) {
    if (digits.length > 10) return null;
    const n = Number(digits);
    if (!Number.isSafeInteger(n) || n < 1 || n > MAX_GRAPHQL_INT) return null;
    numbers.push(n);
  }
  const rest = (rawRest || "").replace(/\s+\(claimed\)\s*$/, "");
  const hadUncheckedBox = Boolean(boxPart && /^\[\s\]/.test(boxPart));
  return { prefix, hadUncheckedBox, numbers, rest };
}

function isUnparsedTaskBullet(line) {
  return ISSUE_BULLET_START_RE.test(line);
}

function isUncheckedCheckboxBullet(line) {
  return UNCHECKED_TASK_BULLET_RE.test(line);
}

function extractNumbers(body) {
  const seen = new Set();
  let fence = null;
  for (const rawLine of (body || "").split(/\r?\n/)) {
    const updatedFence = nextFence(fence, rawLine);
    if (fence || updatedFence) {
      fence = updatedFence;
      continue;
    }
    const parsed = parseBullet(rawLine);
    if (!parsed) continue;
    for (const n of parsed.numbers) seen.add(n);
  }
  return [...seen];
}

// Rewrites one index body against a Map<number, { closed: boolean, claimed: boolean }>.
// Unknown issue numbers (missing from `states`, e.g. deleted, PR, or out-of-range numbers) stay open and unclaimed.
// Unparsed issue bullets and unchecked `[ ]` task items also count toward `remaining` so `allClosed` stays false.
function rewriteBody(body, states) {
  const source = body || "";
  const eol = source.includes("\r\n") ? "\r\n" : "\n";
  const lines = source.split(/\r?\n/);
  let total = 0;
  let remaining = 0;
  let fence = null;
  const unparsed = [];

  const updated = lines.map((line) => {
    const updatedFence = nextFence(fence, line);
    if (fence || updatedFence) {
      fence = updatedFence;
      return line;
    }
    const parsed = parseBullet(line);
    if (!parsed) {
      if (isUnparsedTaskBullet(line)) {
        total += 1;
        remaining += 1;
        unparsed.push(line.trim());
      } else if (isUncheckedCheckboxBullet(line)) {
        total += 1;
        remaining += 1;
      }
      return line;
    }
    const { prefix, hadUncheckedBox, numbers, rest } = parsed;
    total += numbers.length;
    const tokens = numbers.map((n) => {
      const info = states.get(n);
      if (info?.closed) return `~~#${n}~~`;
      remaining += 1;
      return info?.claimed ? `#${n} (claimed)` : `#${n}`;
    });
    const allClosed = numbers.every((n) => states.get(n)?.closed);
    const box = allClosed ? "[x] " : hadUncheckedBox ? "[ ] " : "";
    return `${prefix}${box}${tokens.join(", ")}${rest}`;
  });

  return {
    body: updated.join(eol),
    total,
    remaining,
    unparsed,
    allClosed: total > 0 && remaining === 0,
  };
}

function isOnlyIssueNotFound(error) {
  return Boolean(
    error &&
      Array.isArray(error.errors) &&
      error.errors.length > 0 &&
      error.data?.repository &&
      error.errors.every(
        (entry) =>
          entry?.type === "NOT_FOUND" &&
          Array.isArray(entry.path) &&
          entry.path[0] === "repository" &&
          /^i\d+$/.test(String(entry.path[1] || "")),
      ),
  );
}

async function fetchStates(github, repo, numbers, core) {
  const states = new Map();
  const valid = [];
  const outOfRange = [];
  for (const n of numbers) {
    if (!Number.isSafeInteger(n) || n < 1 || n > MAX_GRAPHQL_INT) {
      outOfRange.push(`#${n}`);
    } else {
      valid.push(n);
    }
  }
  if (outOfRange.length && core?.warning) {
    core.warning(`Out-of-range contributor index references skipped (kept open): ${outOfRange.join(", ")}`);
  }

  for (let i = 0; i < valid.length; i += BATCH_SIZE) {
    const chunk = valid.slice(i, i + BATCH_SIZE);
    const fields = chunk
      .map((n) => `i${n}: issue(number: ${n}) { state assignees(first: 1) { totalCount } }`)
      .join(" ");
    const query = `query($owner: String!, $repo: String!) { repository(owner: $owner, name: $repo) { ${fields} } }`;
    let repository;
    try {
      repository = (await github.graphql(query, repo)).repository || {};
    } catch (error) {
      if (!isOnlyIssueNotFound(error)) throw error;
      repository = error.data.repository || {};
    }
    const unresolved = [];
    for (const n of chunk) {
      const node = repository[`i${n}`];
      if (!node) {
        unresolved.push(`#${n}`);
        continue;
      }
      states.set(n, {
        closed: node.state === "CLOSED",
        claimed: (node.assignees?.totalCount || 0) > 0,
      });
    }
    if (unresolved.length && core?.warning) {
      core.warning(`Unresolved contributor index references (kept open): ${unresolved.join(", ")}`);
    }
  }
  return states;
}

async function run({ github, context, core, dryRun }) {
  const repo = context.repo;
  const open = await github.paginate(github.rest.issues.listForRepo, {
    ...repo,
    state: "open",
    per_page: 100,
  });
  const indexes = open.filter(isIndexIssue);
  if (!indexes.length) {
    core.info("No open contributor index issues.");
    return 0;
  }

  const allNumbers = [...new Set(indexes.flatMap((issue) => extractNumbers(issue.body)))];
  const states = allNumbers.length ? await fetchStates(github, repo, allNumbers, core) : new Map();

  let changed = 0;
  for (const issue of indexes) {
    try {
      const current = issue.body || "";
      const next = rewriteBody(current, states);
      if (next.unparsed.length && core?.warning) {
        core.warning(
          `#${issue.number}: unparsed task bullet(s) kept index open: ${next.unparsed.join(" | ")}`,
        );
      }
      const bodyChanged = next.body !== current;
      if (!bodyChanged && !next.allClosed) continue;

      const actions = [bodyChanged && "update body", next.allClosed && "close index"].filter(Boolean);
      if (dryRun) {
        changed += 1;
        core.info(`[dry run] would ${actions.join(" and ")} on #${issue.number}`);
        continue;
      }

      // Re-read just before writing so a concurrent edit is neither overwritten nor closed stale.
      const { data: fresh } = await github.rest.issues.get({ ...repo, issue_number: issue.number });
      if (fresh.state !== "open" || (fresh.body || "") !== current) {
        core.info(`Skipping #${issue.number}: modified or closed during sync.`);
        continue;
      }

      changed += 1;
      core.info(`${actions.join(" and ")} on #${issue.number}`);
      const update = { ...repo, issue_number: issue.number };
      if (bodyChanged) update.body = next.body;
      if (next.allClosed) {
        update.state = "closed";
        update.state_reason = "completed";
      }
      await github.rest.issues.update(update);
    } catch (error) {
      core.setFailed(`#${issue.number}: ${error.message}`);
    }
  }
  return changed;
}

module.exports = { isIndexIssue, extractNumbers, rewriteBody, fetchStates, run };
