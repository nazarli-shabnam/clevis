// Keep "call for contributors" index issues up to date (.github/workflows/index-issues.yml, issue #2646).
// Marks closed items `- [x] ~~#N~~`, notes `(claimed)` on assigned open items, and closes empty indexes.

const INDEX_TITLE = /^call for contributors:/i;
const BATCH_SIZE = 50;
const REF_TOKEN = "(?:~~#\\d+~~|#\\d+)(?:\\s*\\(claimed\\))?";
const BULLET_RE = new RegExp(`^(\\s*-\\s+)(?:\\[[ xX]\\]\\s+)?(${REF_TOKEN}(?:,\\s*${REF_TOKEN})*)(.*)$`);

function isIndexIssue(issue) {
  return Boolean(issue && !issue.pull_request && INDEX_TITLE.test(issue.title || ""));
}

function parseBullet(line) {
  const match = BULLET_RE.exec(line);
  if (!match) return null;
  const [, prefix, refsPart, rawRest] = match;
  // Description text (if any) must start with whitespace so `#123foo` is never treated as a task ref.
  if (rawRest && !/^\s/.test(rawRest)) return null;
  const numbers = [...refsPart.matchAll(/#(\d+)/g)].map((m) => Number(m[1]));
  if (!numbers.length) return null;
  const rest = (rawRest || "").replace(/\s+\(claimed\)\s*$/, "");
  return { prefix, numbers, rest };
}

function extractNumbers(body) {
  const seen = new Set();
  for (const rawLine of (body || "").split(/\r?\n/)) {
    const parsed = parseBullet(rawLine);
    if (!parsed) continue;
    for (const n of parsed.numbers) seen.add(n);
  }
  return [...seen];
}

// Rewrites one index body against a Map<number, { closed: boolean, claimed: boolean }>.
// Unknown issue numbers (missing from `states`, e.g. deleted) are left open and unclaimed rather than crashing.
function rewriteBody(body, states) {
  const source = body || "";
  const eol = source.includes("\r\n") ? "\r\n" : "\n";
  const lines = source.split(/\r?\n/);
  let total = 0;
  let remaining = 0;

  const updated = lines.map((line) => {
    const parsed = parseBullet(line);
    if (!parsed) return line;
    const { prefix, numbers, rest } = parsed;
    total += numbers.length;
    const tokens = numbers.map((n) => {
      const info = states.get(n);
      if (info?.closed) return `~~#${n}~~`;
      remaining += 1;
      return info?.claimed ? `#${n} (claimed)` : `#${n}`;
    });
    const allClosed = numbers.every((n) => states.get(n)?.closed);
    return `${prefix}${allClosed ? "[x] " : ""}${tokens.join(", ")}${rest}`;
  });

  return {
    body: updated.join(eol),
    total,
    remaining,
    allClosed: total > 0 && remaining === 0,
  };
}

async function fetchStates(github, repo, numbers) {
  const states = new Map();
  for (let i = 0; i < numbers.length; i += BATCH_SIZE) {
    const chunk = numbers.slice(i, i + BATCH_SIZE);
    const fields = chunk
      .map((n) => `i${n}: issue(number: ${n}) { state assignees(first: 1) { totalCount } }`)
      .join(" ");
    const query = `query($owner: String!, $repo: String!) { repository(owner: $owner, name: $repo) { ${fields} } }`;
    const repository = (await github.graphql(query, repo)).repository || {};
    for (const n of chunk) {
      const node = repository[`i${n}`];
      if (!node) continue;
      states.set(n, {
        closed: node.state === "CLOSED",
        claimed: (node.assignees?.totalCount || 0) > 0,
      });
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
  const states = allNumbers.length ? await fetchStates(github, repo, allNumbers) : new Map();

  let changed = 0;
  for (const issue of indexes) {
    try {
      const current = issue.body || "";
      const next = rewriteBody(current, states);
      const bodyChanged = next.body !== current;
      if (!bodyChanged && !next.allClosed) continue;
      changed += 1;

      const actions = [bodyChanged && "update body", next.allClosed && "close index"].filter(Boolean);
      core.info(`${dryRun ? "[dry run] would " : ""}${actions.join(" and ")} on #${issue.number}`);
      if (dryRun) continue;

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
