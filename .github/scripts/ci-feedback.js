// Tell a PR's author which checks failed (.github/workflows/ci-feedback.yml).

const BOT = "github-actions[bot]";
const MARKER = "<!-- ci-feedback";
const FAILED = ["failure", "timed_out", "startup_failure"];
const APPS = ["github-actions", "github-advanced-security"];

// Worst first: the opening line follows the worst failure.
const LEVELS = [
  ["serious", "some important checks are failing. This won't be merged until they pass."],
  ["security", "a security check flagged this change. Please look at it carefully: it has to be fixed or explained before a merge."],
  ["minor", "just a small thing, your code is not the problem here. It is quick to fix, and the check has to pass before a merge."],
];

const HINTS = [
  [/commit messages/i, "use `type(scope): subject`, e.g. `fix(api): handle an empty scan`. Reword with `git rebase -i`, then `git push --force-with-lease`."],
  [/docker/i, "the images must build: `docker compose build`."],
  [/^python tests/i, "run `pytest -q`."],
  [/^ui /i, "in `apps/ui`, run `bun run check` and `bun run test`."],
  [/e2e/i, "read the log. If the database failed to start, ask for a re-run."],
  [/workflow scripts/i, "run `node --test .github/scripts/*.test.js`."],
];

function severity(name) {
  if (/commit messages/i.test(name)) return "minor";
  if (/osv|trivy|zizmor|codeql|^analyze/i.test(name)) return "security";
  return "serious";
}

function message(login, failed) {
  const rank = (c) => LEVELS.findIndex(([level]) => level === severity(c.name));
  const sorted = [...failed].sort((a, b) => rank(a) - rank(b));
  const lines = sorted.map((c) => {
    const hint = HINTS.find(([pattern]) => pattern.test(c.name));
    return `- [${c.name}](${c.html_url})${hint ? `: ${hint[1]}` : ""}`;
  });
  return `@${login}, ${LEVELS[rank(sorted[0])][1]}\n\n${lines.join("\n")}`;
}

async function report({ github, context }) {
  const repo = context.repo;
  const run = context.payload.workflow_run;
  const owner = run.head_repository?.owner?.login;
  if (!owner) return; // the fork is gone

  // Looked up by branch: the event lists no pull requests for forks.
  const prs = await github.paginate(github.rest.pulls.list, { ...repo, state: "open", head: `${owner}:${run.head_branch}`, per_page: 100 });
  for (const pr of prs) {
    // A newer push gets its own run.
    if (pr.head.sha !== run.head_sha || pr.user.type === "Bot") continue;

    const checks = await github.paginate(github.rest.checks.listForRef, { ...repo, ref: run.head_sha, filter: "latest", per_page: 100 });
    const ours = checks.filter((c) => APPS.includes(c.app?.slug));
    const failed = ours.filter((c) => FAILED.includes(c.conclusion));
    const comments = await github.paginate(github.rest.issues.listComments, { ...repo, issue_number: pr.number, per_page: 100 });
    const ourComments = comments.filter((c) => c.user.login === BOT && c.body.includes(MARKER));
    const marker = `${MARKER}:${run.head_sha} -->`;

    // The one to keep: this commit's, else the latest. Extras are left by a delete that failed.
    const said = ourComments.find((c) => c.body.includes(marker)) || ourComments.at(-1);
    const drop = async (keep) => {
      for (const c of ourComments) if (c !== keep) await github.rest.issues.deleteComment({ ...repo, comment_id: c.id });
    };

    if (!failed.length) {
      // Only once everything has finished, and nothing was cancelled part way.
      const done = ours.every((c) => c.status === "completed" && c.conclusion !== "cancelled");
      const fixed = `${MARKER}:fixed -->`;
      if (done && said) {
        if (!said.body.includes(fixed)) {
          await github.rest.issues.updateComment({ ...repo, comment_id: said.id, body: `@${pr.user.login}, all checks pass now. Thank you!\n\n${fixed}` });
        }
        await drop(said);
      }
      continue;
    }

    const body = `${message(pr.user.login, failed)}\n\n${marker}`;
    if (said?.body.includes(marker)) {
      if (said.body !== body) await github.rest.issues.updateComment({ ...repo, comment_id: said.id, body });
      await drop(said);
      continue;
    }
    // A new push that still fails gets a new comment, so the author is notified, and the old one goes.
    await github.rest.issues.createComment({ ...repo, issue_number: pr.number, body });
    await drop();
  }
}

module.exports = { severity, message, report };
