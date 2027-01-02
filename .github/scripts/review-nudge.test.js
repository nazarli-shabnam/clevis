const test = require("node:test");
const assert = require("node:assert/strict");
const { plan, run } = require("./review-nudge.js");

const bot = (body, id = 1) => ({ id, body, user: { login: "github-actions[bot]" } });
const rabbit = (extra = "") => ({ body: `<!-- summarize by coderabbit.ai -->${extra}`, user: { login: "coderabbitai[bot]" } });
const thread = (id, isResolved = false) => ({ id, isResolved, path: "a.py", comments: { nodes: [{ url: "u", author: { login: "coderabbitai" } }] } });
const pr = ({ threads = [], comments = [rabbit()], state = "SUCCESS", ...rest } = {}) => ({
  number: 1,
  isDraft: false,
  mergeable: "MERGEABLE",
  headRefOid: "sha1",
  author: { login: "dev", __typename: "User" },
  labels: { nodes: [] },
  reviewThreads: { pageInfo: { hasNextPage: false }, nodes: threads },
  comments,
  commits: { nodes: [{ commit: { statusCheckRollup: { state } } }] },
  ...rest,
});
const told = (...bodies) => [rabbit(), ...bodies.map((body, i) => bot(body, i + 7))];

// A GitHub client that serves `nodes` and records what would be written.
function fake(nodes, { fail = () => false, more = [], waiting = [] } = {}) {
  const log = [];
  const act = (mark, key) => async (a) => {
    if (fail(a)) throw new Error("locked");
    log.push(`${mark}${a[key]}`);
  };
  const github = {
    graphql: async (query, vars) => {
      if (query.includes("resolveReviewThread")) return act("resolve ", "id")(vars);
      return query.includes("pullRequests")
        ? { repository: { pullRequests: { pageInfo: { hasNextPage: false }, nodes } } }
        : { node: { reviewThreads: { pageInfo: { hasNextPage: false }, nodes: more } } };
    },
    paginate: async (_, a) =>
      a.status === "action_required" ? waiting.map((head_sha) => ({ head_sha })) : nodes.find((n) => n.number === a.issue_number).comments,
    rest: {
      actions: { listWorkflowRunsForRepo: {} },
      issues: {
        listComments: {},
        createComment: act("post ", "issue_number"),
        deleteComment: act("delete ", "comment_id"),
        addLabels: act("+", "issue_number"),
        removeLabel: act("-", "issue_number"),
      },
    },
  };
  const failed = [];
  const args = { github, context: { repo: { owner: "boss", repo: "r" } }, core: { info: () => {}, setFailed: (m) => failed.push(m) } };
  return { args, log, failed };
}

test("tells the owner once per commit when everything is done", () => {
  const ready = plan(pr({ threads: [thread("t1", true)] }), "boss");
  assert.match(ready.body, /^@boss, ready/);
  assert.equal(plan(pr({ comments: told(ready.body) }), "boss"), null);
  assert.ok(plan(pr({ comments: told(ready.body), headRefOid: "sha2" }), "boss"));
});

test("is not ready without passing CI and a real CodeRabbit review", () => {
  for (const change of [
    { state: "FAILURE" },
    { state: "PENDING" },
    { isDraft: true },
    { mergeable: "CONFLICTING" },
    { mergeable: "UNKNOWN" },
    { author: { login: "boss", __typename: "User" } },
    { comments: [] },
    { comments: [rabbit("<!-- rate limited by coderabbit.ai -->")] },
    { comments: [rabbit("<!-- review in progress by coderabbit.ai -->")] },
    { comments: [rabbit("<!-- review paused by coderabbit.ai -->")] },
  ]) assert.equal(plan(pr(change), "boss"), null, JSON.stringify(change));
});

test("tags the author about open threads, again only for a new one", () => {
  const first = plan(pr({ threads: [thread("t1"), thread("t2")] }), "boss");
  assert.match(first.body, /^@dev, 2 review comments are still unresolved/);
  assert.equal(plan(pr({ threads: [thread("t1")], comments: told(first.body) }), "boss"), null);
  assert.ok(plan(pr({ threads: [thread("t1"), thread("t3")], comments: told(first.body) }), "boss"));
  assert.equal(plan(pr({ threads: [thread("t1")], author: { login: "dependabot", __typename: "Bot" } }), "boss"), null);
});

test("counts only linked threads as announced, new ones first", () => {
  const threads = Array.from({ length: 21 }, (_, i) => thread(`t${i}`));
  const first = plan(pr({ threads }), "boss").body;
  assert.match(first, /and 1 more/);
  const second = plan(pr({ threads, comments: told(first) }), "boss").body;
  assert.match(second, /seen .*t20/);
  assert.equal(plan(pr({ threads, comments: told(second) }), "boss"), null);
});

test("remembers what it announced after replacing its comment", () => {
  const ready = plan(pr(), "boss").body;
  const first = plan(pr({ threads: [thread("t1"), thread("t2")], comments: told(ready) }), "boss").body;
  const second = plan(pr({ threads: [thread("t2"), thread("t3")], comments: told(first) }), "boss").body;
  // t1 reopened, and the same commit ready again: neither is news.
  assert.equal(plan(pr({ threads: [thread("t1")], comments: told(second) }), "boss"), null);
  assert.equal(plan(pr({ comments: told(second) }), "boss"), null);
});

test("replaces its older comment, and posts nothing on a dry run", async () => {
  const gh = fake([pr({ threads: [thread("t2")], comments: told("<!-- review-nudge:seen t1 -->") })]);
  assert.equal(await run({ ...gh.args, dryRun: true }), 1);
  assert.deepEqual(gh.log, []);
  await run(gh.args);
  assert.deepEqual(gh.log, ["post 1", "delete 7"]);
});

test("clears a leftover comment, and reads every page of threads", async () => {
  const leftover = fake([pr({ state: "FAILURE", comments: told("<!-- review-nudge:seen a -->", "<!-- review-nudge:seen a,b -->") })]);
  await run(leftover.args);
  assert.deepEqual(leftover.log, ["delete 7"]);

  const long = pr({ threads: [thread("t1", true)] });
  long.reviewThreads.pageInfo = { hasNextPage: true, endCursor: "c" };
  const paged = fake([long], { more: [thread("t101")] });
  await run(paged.args);
  assert.deepEqual(paged.log, ["post 1"]);
});

test("one failing PR does not stop the others", async () => {
  const nodes = [1, 2].map((number) => ({ ...pr({ threads: [thread("t1")] }), number }));
  const gh = fake(nodes, { fail: (a) => a.issue_number === 1 });
  await run(gh.args);
  assert.deepEqual([gh.log, gh.failed], [["post 2"], ["#1: locked"]]);

  const unreadable = fake(nodes);
  unreadable.args.github.paginate = async (_, a) => {
    if (a.status) return [];
    if (a.issue_number === 1) throw new Error("boom");
    return [rabbit()];
  };
  await run(unreadable.args);
  assert.deepEqual([unreadable.log, unreadable.failed], [["post 2"], ["#1: boom"]]);
});

test("labels a ready PR and unlabels one that stopped being ready", async () => {
  const labels = { nodes: [{ name: "ready for review" }] };
  const comments = told("<!-- review-nudge:seen sha1 -->");
  const gh = fake([
    { ...pr({ comments }), number: 1 },
    { ...pr({ state: "FAILURE", labels }), number: 2 },
    { ...pr({ mergeable: "UNKNOWN", labels }), number: 3 },
    { ...pr({ comments, labels }), number: 4 },
    { ...pr({ mergeable: "UNKNOWN", state: "FAILURE", labels }), number: 5 },
  ]);
  await run(gh.args);
  assert.deepEqual(gh.log, ["+1", "-2", "-5"]);
});

test("resolves outdated CodeRabbit threads only, then counts them as done", async () => {
  const outdated = (id, login = "coderabbitai") => ({ ...thread(id), isOutdated: true, comments: { nodes: [{ url: "u", author: { login } }] } });
  const gh = fake([pr({ threads: [outdated("t1")] })]);
  const dry = fake([pr({ threads: [outdated("t1")] })]);
  await run({ ...dry.args, dryRun: true });
  assert.deepEqual(dry.log, []);
  await run(gh.args);
  assert.deepEqual(gh.log, ["resolve t1", "post 1", "+1"]);

  const human = fake([pr({ threads: [outdated("t2", "someone"), thread("t3")] })]);
  await run(human.args);
  assert.deepEqual(human.log, ["post 1"]);

  const refused = fake([pr({ threads: [outdated("t4")] })], { fail: (a) => a.id === "t4" });
  await run(refused.args);
  assert.deepEqual([refused.log, refused.failed], [["post 1"], ["#1: could not resolve t4: locked"]]);
});

test("leaves an outdated thread open once a third person has replied", async () => {
  const replied = (id, ...logins) => ({ ...thread(id), isOutdated: true, comments: { nodes: ["coderabbitai", ...logins].map((login) => ({ url: "u", author: { login } })) } });
  const gh = fake([pr({ threads: [replied("t1", "dev", "coderabbitai"), replied("t2", "dev", "boss")] })]);
  await run(gh.args);
  assert.deepEqual(gh.log, ["resolve t1", "post 1"]);

  const long = replied("t3");
  long.comments.pageInfo = { hasNextPage: true };
  const cut = fake([pr({ threads: [long] })]);
  await run(cut.args);
  assert.deepEqual(cut.log, ["post 1"]);
});

test("labels a PR whose workflows await approval, never calls it ready, and unlabels once approved", async () => {
  const labels = { nodes: [{ name: "needs workflow approval" }] };
  const gh = fake(
    [
      { ...pr({ headRefOid: "held" }), number: 1 },
      { ...pr({ headRefOid: "held", labels }), number: 2 },
      { ...pr({ state: "PENDING", labels }), number: 3 },
    ],
    { waiting: ["held"] },
  );
  await run(gh.args);
  assert.deepEqual(gh.log, ["+1", "-3"]);
});
