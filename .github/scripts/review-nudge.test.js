const test = require("node:test");
const assert = require("node:assert/strict");
const { plan, run } = require("./review-nudge.js");

const bot = (body, databaseId = 1) => ({ databaseId, body, author: { login: "github-actions" } });
const rabbit = (extra = "") => ({ body: `<!-- summarize by coderabbit.ai -->${extra}`, author: { login: "coderabbitai" } });
const thread = (id, isResolved = false) => ({ id, isResolved, path: "a.py", comments: { nodes: [{ url: "u", author: { login: "coderabbitai" } }] } });
const pr = ({ threads = [], opening = [rabbit()], latest = [], state = "SUCCESS", ...rest } = {}) => ({
  number: 1,
  isDraft: false,
  mergeable: "MERGEABLE",
  headRefOid: "sha1",
  author: { login: "dev", __typename: "User" },
  labels: { nodes: [] },
  reviewThreads: { pageInfo: { hasNextPage: false }, nodes: threads },
  opening: { nodes: opening },
  latest: { nodes: latest },
  commits: { nodes: [{ commit: { statusCheckRollup: { state } } }] },
  ...rest,
});

test("tells the owner once per commit when everything is done", () => {
  const ready = plan(pr({ threads: [thread("t1", true)] }), "boss");
  assert.match(ready.body, /^@boss, ready/);
  assert.equal(plan(pr({ latest: [bot(ready.body)] }), "boss"), null);
  assert.ok(plan(pr({ latest: [bot(ready.body)], headRefOid: "sha2" }), "boss"));
});

test("is not ready without passing CI and a real CodeRabbit review", () => {
  for (const change of [
    { state: "FAILURE" },
    { state: "PENDING" },
    { isDraft: true },
    { mergeable: "CONFLICTING" },
    { mergeable: "UNKNOWN" },
    { author: { login: "boss", __typename: "User" } },
    { opening: [] },
    { opening: [rabbit("<!-- rate limited by coderabbit.ai -->")] },
    { opening: [rabbit("<!-- review in progress by coderabbit.ai -->")] },
  ]) assert.equal(plan(pr(change), "boss"), null, JSON.stringify(change));
});

test("tags the author about open threads, again only for a new one", () => {
  const first = plan(pr({ threads: [thread("t1"), thread("t2")] }), "boss");
  assert.match(first.body, /^@dev, 2 review comments are still unresolved/);
  assert.equal(plan(pr({ threads: [thread("t1")], latest: [bot(first.body)] }), "boss"), null);
  assert.ok(plan(pr({ threads: [thread("t1"), thread("t3")], latest: [bot(first.body)] }), "boss"));
  assert.equal(plan(pr({ threads: [thread("t1")], author: { login: "dependabot", __typename: "Bot" } }), "boss"), null);
});

test("replaces its older comment, and posts nothing on a dry run", async () => {
  const posted = [];
  const deleted = [];
  const node = pr({ threads: [thread("t2")], latest: [bot("<!-- review-nudge:threads t1 -->", 7), bot("<!-- review-nudge:ready sha0 -->", 8)] });
  const github = {
    graphql: async () => ({ repository: { pullRequests: { pageInfo: { hasNextPage: false }, nodes: [node] } } }),
    rest: { issues: { createComment: async (a) => posted.push(a.issue_number), deleteComment: async (a) => deleted.push(a.comment_id) } },
  };
  const args = { github, context: { repo: { owner: "boss", repo: "r" } }, core: { info: () => {} } };
  assert.equal(await run({ ...args, dryRun: true }), 1);
  assert.deepEqual([posted, deleted], [[], []]);
  await run(args);
  assert.deepEqual([posted, deleted], [[1], [7, 8]]);
});

test("one failing PR does not stop the others", async () => {
  const posted = [];
  const failed = [];
  const nodes = [1, 2].map((number) => ({ ...pr({ threads: [thread("t1")] }), number }));
  const createComment = async (a) => {
    if (a.issue_number === 1) throw new Error("locked");
    posted.push(a.issue_number);
  };
  const github = {
    graphql: async () => ({ repository: { pullRequests: { pageInfo: { hasNextPage: false }, nodes } } }),
    rest: { issues: { createComment } },
  };
  await run({ github, context: { repo: { owner: "boss", repo: "r" } }, core: { info: () => {}, setFailed: (m) => failed.push(m) } });
  assert.deepEqual([posted, failed], [[2], ["#1: locked"]]);
});

test("labels a ready PR and unlabels one that stopped being ready", async () => {
  const labelled = { nodes: [{ name: "ready for review" }] };
  const marker = bot("<!-- review-nudge:ready sha1 -->");
  const nodes = [
    { ...pr({ latest: [marker] }), number: 1 },
    { ...pr({ state: "FAILURE" }), number: 2, labels: labelled },
    { ...pr({ mergeable: "UNKNOWN" }), number: 3, labels: labelled },
    { ...pr({ latest: [marker] }), number: 4, labels: labelled },
  ];
  const changes = [];
  const github = {
    graphql: async () => ({ repository: { pullRequests: { pageInfo: { hasNextPage: false }, nodes } } }),
    rest: {
      issues: {
        addLabels: async (a) => changes.push(`+${a.issue_number}`),
        removeLabel: async (a) => changes.push(`-${a.issue_number}`),
      },
    },
  };
  await run({ github, context: { repo: { owner: "boss", repo: "r" } }, core: { info: () => {} } });
  assert.deepEqual(changes, ["+1", "-2"]);
});
