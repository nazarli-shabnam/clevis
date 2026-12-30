// Ask CodeRabbit again for reviews it refused over the free plan's limit (.github/workflows/coderabbit-retry.yml).
// Stateless: everything is read back from the PR comments on each run.

const MARK = "<!-- coderabbit-retry -->";
const RABBIT = "coderabbitai[bot]";
const LIMITED = /rate limited by coderabbit\.ai|## Review limit reached/;
const UNIT = { h: 3_600_000, m: 60_000, s: 1000 };
const QUIET_MS = 10 * UNIT.m; // time for CodeRabbit to answer before asking about another PR

function waitMs(body) {
  const [, rest = ""] = /review available in([^\n]*)/i.exec(body) || [];
  const parts = [...rest.matchAll(/(\d+)\s*(h|m|s)/gi)];
  return parts.length ? parts.reduce((sum, [, n, u]) => sum + n * UNIT[u.toLowerCase()], 0) : UNIT.h;
}

const ours = (c) => c.body.includes(MARK) && (c.user.login === "github-actions[bot]" || c.author_association === "OWNER");

// PRs still waiting for a review, oldest first; empty while the limit has not reset or an ask is unanswered.
function due(prs, now) {
  const limited = [];
  for (const { number, comments } of prs) {
    const notices = comments.filter((c) => c.user.login === RABBIT && LIMITED.test(c.body));
    if (!notices.length) continue;
    const notice = notices.reduce((a, b) => (Date.parse(b.updated_at) > Date.parse(a.updated_at) ? b : a));
    limited.push({ number, comments, at: Date.parse(notice.updated_at), body: notice.body });
  }
  if (!limited.length) return [];
  // The limit is shared by all PRs, so the newest notice says when it resets.
  const latest = limited.reduce((a, b) => (b.at > a.at ? b : a));
  if (now < latest.at + waitMs(latest.body)) return [];
  if (prs.some((p) => p.comments.some((c) => ours(c) && now - Date.parse(c.created_at) < QUIET_MS))) return [];
  return limited
    .filter((p) => !p.comments.some((c) => ours(c) && Date.parse(c.created_at) > p.at))
    .sort((a, b) => a.number - b.number)
    .map(({ number, at }) => ({ number, at }));
}

async function run({ github, context, core, dryRun, now = Date.now() }) {
  const { owner, repo } = context.repo;
  const open = await github.paginate(github.rest.pulls.list, { owner, repo, state: "open", per_page: 100 });
  const prs = [];
  for (const { number, draft } of open) {
    if (draft) continue;
    const comments = await github.paginate(github.rest.issues.listComments, { owner, repo, issue_number: number, per_page: 100 });
    prs.push({ number, comments: comments.map((c) => ({ ...c, body: c.body || "" })) });
  }
  for (const { number, at } of due(prs, now)) {
    const reviews = await github.paginate(github.rest.pulls.listReviews, { owner, repo, pull_number: number, per_page: 100 });
    if (reviews.some((r) => r.user?.login === RABBIT && Date.parse(r.submitted_at) > at)) continue;
    core.info(`${dryRun ? "Would ask" : "Asking"} for a review of #${number}`);
    if (!dryRun) {
      await github.rest.issues.createComment({ owner, repo, issue_number: number, body: `@coderabbitai review\n\n${MARK}` });
    }
    return number; // one per run: the free plan has only a couple of reviews at a time
  }
  core.info("Nothing to ask for.");
  return null;
}

module.exports = { MARK, waitMs, due, run };
