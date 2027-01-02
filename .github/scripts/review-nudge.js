// Resolve outdated CodeRabbit threads, tell the author which others are open, and the owner when a PR is ready, and label PRs whose workflows await approval (.github/workflows/review-nudge.yml).

const BOT = "github-actions[bot]";
const RABBIT = "coderabbitai[bot]";
const MARKER = "<!-- review-nudge";
const LISTED = 20;
const LABEL = "ready for review";
const AWAITING = "needs workflow approval";
// CodeRabbit rewrites its summary comment; these states mean the current code has not been reviewed.
const NOT_REVIEWED = /(rate limited|review in progress|review paused|skip review) by coderabbit\.ai/;

const THREADS = `pageInfo { hasNextPage endCursor }
  nodes { id isResolved isOutdated path comments(first: 50) { pageInfo { hasNextPage } nodes { url author { login } } } }`;

const QUERY = `query($owner: String!, $repo: String!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, first: 20, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id number isDraft mergeable headRefOid
        author { login __typename }
        labels(first: 100) { nodes { name } } # GitHub allows no more on one PR
        reviewThreads(first: 100) { ${THREADS} }
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
  }
}`;

const MORE_THREADS = `query($id: ID!, $after: String) {
  node(id: $id) { ... on PullRequest { reviewThreads(first: 100, after: $after) { ${THREADS} } } }
}`;

const RESOLVE = `mutation($id: ID!) {
  resolveReviewThread(input: { threadId: $id }) { thread { id } }
}`;

// A reply from anyone but CodeRabbit or the PR author keeps a thread open, also after someone unresolves it.
// GraphQL names the app without the "[bot]" that REST adds.
// ponytail: only 50 comments are read, so a longer thread stays open; page them if that ever matters.
function outdated(t, author) {
  const [first, ...replies] = t.comments.nodes.map((c) => c.author?.login);
  return !t.isResolved && t.isOutdated && !t.comments.pageInfo?.hasNextPage && first === "coderabbitai" && replies.every((l) => l === first || (l && l === author));
}

// Ours, oldest first (the order the API lists them in).
const said = (pr) => pr.comments.filter((c) => c.user.login === BOT && c.body.includes(MARKER));

// Every thread and commit we have announced; each new comment carries them all, as the old one is deleted.
const seen = (pr) => new Set(said(pr).flatMap((c) => /:seen (\S+)/.exec(c.body)?.[1].split(",") || []));
const marker = (pr, added) => `${MARKER}:seen ${[...new Set([...seen(pr), ...added])].join(",")} -->`;

function threadsMessage(login, open, listed, footer) {
  const lines = listed.map((t) => {
    const first = t.comments.nodes[0];
    return `- [\`${t.path}\`](${first?.url}) from ${first?.author?.login || "a deleted user"}`;
  });
  if (open.length > listed.length) lines.push(`- and ${open.length - listed.length} more`);
  return [
    `@${login}, ${open.length === 1 ? "1 review comment is" : `${open.length} review comments are`} still unresolved:`,
    lines.join("\n"),
    "For each one, either push a fix or reply saying why you are not changing it, then click **Resolve conversation**.",
    footer,
  ].join("\n\n");
}

function isReady(pr, owner) {
  if (pr.awaitingApproval || pr.isDraft || pr.author?.login === owner || pr.mergeable !== "MERGEABLE") return false;
  if (pr.reviewThreads.nodes.some((t) => !t.isResolved)) return false;
  if (pr.commits.nodes[0]?.commit.statusCheckRollup?.state !== "SUCCESS") return false;
  // A rate limited PR still has a green CodeRabbit check, so read its summary comment.
  const summary = pr.comments.find((c) => c.user.login === RABBIT && c.body.includes("summarize by coderabbit.ai"));
  return Boolean(summary) && !NOT_REVIEWED.test(summary.body);
}

// What to post on a PR, or null.
function plan(pr, owner) {
  const open = pr.reviewThreads.nodes.filter((t) => !t.isResolved);
  const author = pr.author?.login;
  if (open.length) {
    if (!author || pr.author.__typename === "Bot") return null;
    const told = seen(pr);
    // Only a thread the author has not been told about is worth another notification.
    const fresh = open.filter((t) => !told.has(t.id));
    if (!fresh.length) return null;
    // New ones first, and only a linked thread counts as announced; the rest go in the next comment.
    const listed = [...fresh, ...open.filter((t) => told.has(t.id))].slice(0, LISTED);
    return { kind: "threads", body: threadsMessage(author, open, listed, marker(pr, listed.map((t) => t.id))) };
  }

  if (!isReady(pr, owner)) return null;
  if (seen(pr).has(pr.headRefOid)) return null;
  const body = `@${owner}, ready for your review: CI passes and no review comments are unresolved.`;
  return { kind: "ready", body: `${body}\n\n${marker(pr, [pr.headRefOid])}` };
}

// The query returns one page of threads; comments come from REST, which can be paged to the end.
async function load({ github, owner, repo }, pr) {
  let { pageInfo, nodes } = pr.reviewThreads;
  while (pageInfo.hasNextPage) {
    const next = (await github.graphql(MORE_THREADS, { id: pr.id, after: pageInfo.endCursor })).node.reviewThreads;
    nodes = nodes.concat(next.nodes);
    pageInfo = next.pageInfo;
  }
  const comments = await github.paginate(github.rest.issues.listComments, { owner, repo, issue_number: pr.number, per_page: 100 });
  return { ...pr, reviewThreads: { nodes }, comments: comments.map((c) => ({ ...c, body: c.body || "" })) };
}

// Marks the threads resolved here too, so this same run can call the PR ready.
async function resolveOutdated({ github, core, dryRun }, pr) {
  for (const t of pr.reviewThreads.nodes.filter((t) => outdated(t, pr.author?.login))) {
    core.info(`${dryRun ? "Would resolve" : "Resolving"} an outdated thread on #${pr.number}`);
    try {
      if (!dryRun) await github.graphql(RESOLVE, { id: t.id });
      t.isResolved = true;
    } catch (error) {
      core.setFailed(`#${pr.number}: could not resolve ${t.id}: ${error.message}`);
    }
  }
}

async function run({ github, context, core, dryRun }) {
  const { owner, repo } = context.repo;
  let after = null;
  let count = 0;
  // A fork's run names no pull request, so match on the head commit.
  const runs = await github.paginate(github.rest.actions.listWorkflowRunsForRepo, { owner, repo, status: "action_required", per_page: 100 });
  const waiting = new Set(runs.map((r) => r.head_sha));
  do {
    const page = (await github.graphql(QUERY, { owner, repo, after })).repository.pullRequests;
    for (const node of page.nodes) {
      try {
        const pr = await load({ github, owner, repo }, node);
        pr.awaitingApproval = waiting.has(pr.headRefOid);
        await resolveOutdated({ github, core, dryRun }, pr);
        const next = plan(pr, owner);
        const has = (name) => pr.labels.nodes.some((l) => l.name === name);
        const labelled = has(LABEL);
        const ready = isReady(pr, owner);
        // UNKNOWN is GitHub still working it out: keep the label only if nothing else is wrong.
        const pending = pr.mergeable === "UNKNOWN" && isReady({ ...pr, mergeable: "MERGEABLE" }, owner);
        const stale = labelled && !ready && !pending;
        const unlabelled = ready && !labelled;
        if (next) count += 1;
        const add = [unlabelled && LABEL, pr.awaitingApproval && !has(AWAITING) && AWAITING].filter(Boolean);
        const remove = [stale && LABEL, !pr.awaitingApproval && has(AWAITING) && AWAITING].filter(Boolean);
        const todo = [next && `post ${next.kind}`, ...add.map((l) => `add "${l}"`), ...remove.map((l) => `remove "${l}"`)].filter(Boolean);
        // A delete that failed earlier leaves an extra comment behind.
        const old = next ? said(pr) : said(pr).slice(0, -1);
        if (!todo.length && !old.length) continue;
        core.info(`${dryRun ? "Would " : ""}${todo.join(", ") || "clean up"} on #${pr.number}`);
        if (dryRun) continue;
        const issue = { owner, repo, issue_number: pr.number };
        if (next) await github.rest.issues.createComment({ ...issue, body: next.body });
        for (const c of old) await github.rest.issues.deleteComment({ owner, repo, comment_id: c.id });
        // After the comment, so the label never shows up before the tag.
        if (add.length) await github.rest.issues.addLabels({ ...issue, labels: add });
        for (const name of remove) await github.rest.issues.removeLabel({ ...issue, name });
      } catch (error) {
        // An unreadable, locked or already cleaned up PR must not stop the others.
        core.setFailed(`#${node.number}: ${error.message}`);
      }
    }
    after = page.pageInfo.hasNextPage ? page.pageInfo.endCursor : null;
  } while (after);
  core.info(`${count} to tell.`);
  return count;
}

module.exports = { QUERY, plan, run };
