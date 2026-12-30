// Tell the author which review threads are still open, and the owner when a PR is ready (.github/workflows/review-nudge.yml).

const BOT = "github-actions"; // GraphQL logins carry no "[bot]"
const RABBIT = "coderabbitai";
const MARKER = "<!-- review-nudge";
const LISTED = 20;
// CodeRabbit rewrites its summary comment; these states mean the current code has not been reviewed.
const NOT_REVIEWED = /(rate limited|review in progress|skip review) by coderabbit\.ai/;

const QUERY = `query($owner: String!, $repo: String!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, first: 20, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number isDraft mergeable headRefOid
        author { login __typename }
        reviewThreads(first: 100) {
          pageInfo { hasNextPage }
          nodes { id isResolved path comments(first: 1) { nodes { url author { login } } } }
        }
        opening: comments(first: 30) { nodes { body author { login } } }
        latest: comments(last: 100) { nodes { databaseId body author { login } } }
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
  }
}`;

const said = (pr) => pr.latest.nodes.filter((c) => c.author?.login === BOT && c.body.includes(MARKER));

function threadsMessage(login, open) {
  const lines = open.slice(0, LISTED).map((t) => {
    const first = t.comments.nodes[0];
    return `- [\`${t.path}\`](${first?.url}) from ${first?.author?.login || "a deleted user"}`;
  });
  if (open.length > LISTED) lines.push(`- and ${open.length - LISTED} more`);
  return [
    `@${login}, ${open.length === 1 ? "1 review comment is" : `${open.length} review comments are`} still unresolved:`,
    lines.join("\n"),
    "For each one, either push a fix or reply saying why you are not changing it, then click **Resolve conversation**.",
    `${MARKER}:threads ${open.map((t) => t.id).join(",")} -->`,
  ].join("\n\n");
}

// What to post on a PR, or null.
function plan(pr, owner) {
  const open = pr.reviewThreads.nodes.filter((t) => !t.isResolved);
  const author = pr.author?.login;
  if (open.length) {
    if (!author || pr.author.__typename === "Bot") return null;
    const told = new Set(said(pr).flatMap((c) => /:threads (\S+)/.exec(c.body)?.[1].split(",") || []));
    // Only a thread the author has not been told about is worth another notification.
    return open.some((t) => !told.has(t.id)) ? { kind: "threads", body: threadsMessage(author, open) } : null;
  }

  if (pr.isDraft || author === owner || pr.mergeable !== "MERGEABLE" || pr.reviewThreads.pageInfo.hasNextPage) return null;
  if (pr.commits.nodes[0]?.commit.statusCheckRollup?.state !== "SUCCESS") return null;
  // A rate limited PR still has a green CodeRabbit check, so read its summary comment.
  const summary = pr.opening.nodes.find((c) => c.author?.login === RABBIT && c.body.includes("summarize by coderabbit.ai"));
  if (!summary || NOT_REVIEWED.test(summary.body)) return null;
  const marker = `${MARKER}:ready ${pr.headRefOid} -->`;
  if (said(pr).some((c) => c.body.includes(marker))) return null;
  return { kind: "ready", body: `@${owner}, ready for your review: CI passes and no review comments are unresolved.\n\n${marker}` };
}

async function run({ github, context, core, dryRun }) {
  const { owner, repo } = context.repo;
  let after = null;
  let count = 0;
  do {
    const page = (await github.graphql(QUERY, { owner, repo, after })).repository.pullRequests;
    for (const pr of page.nodes) {
      const next = plan(pr, owner);
      if (!next) continue;
      count += 1;
      core.info(`${dryRun ? "Would post" : "Posting"} ${next.kind} on #${pr.number}`);
      if (dryRun) continue;
      try {
        await github.rest.issues.createComment({ owner, repo, issue_number: pr.number, body: next.body });
        for (const c of said(pr)) await github.rest.issues.deleteComment({ owner, repo, comment_id: c.databaseId });
      } catch (error) {
        // A locked or already cleaned up PR must not stop the others.
        core.setFailed(`#${pr.number}: ${error.message}`);
      }
    }
    after = page.pageInfo.hasNextPage ? page.pageInfo.endCursor : null;
  } while (after);
  core.info(`${count} to tell.`);
  return count;
}

module.exports = { QUERY, plan, run };
