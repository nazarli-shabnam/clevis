const test = require("node:test");
const assert = require("node:assert/strict");
const indexIssues = require("./index-issues.js");

test("isIndexIssue matches only open contributor index issues", () => {
  assert.ok(indexIssues.isIndexIssue({ title: "call for contributors: web UI tasks (AI agents welcome)" }));
  assert.ok(indexIssues.isIndexIssue({ title: "Call for contributors: verified fixes" }));
  assert.ok(!indexIssues.isIndexIssue({ title: "feat(ci): mark closed items in call for contributors" }));
  assert.ok(!indexIssues.isIndexIssue({ title: "call for contributors: x", pull_request: {} }));
});

test("rewriteBody marks closed and claimed items, ignores inline PR refs, and stays idempotent", () => {
  const original = [
    "Clevis welcomes contributions.",
    "",
    "## Pick one",
    "- #2387 `restore.sh` refuses identical secrets",
    "- #2389 two wrong statements in `CONTRIBUTING.md`",
    "- #2394 `backup.sh --keep N` (check open PR #2249 first)",
    "- #2074, #2105 stale statements",
    "- #2080, #2081 tests",
    "",
    "## If you are an AI coding agent",
    "1. **Do not work on this issue itself.**",
    "6. One issue per PR, `Closes #N`, Conventional Commit title.",
  ].join("\r\n");

  assert.deepEqual(indexIssues.extractNumbers(original), [2387, 2389, 2394, 2074, 2105, 2080, 2081]);

  const states = new Map([
    [2387, { closed: true, claimed: true }],
    [2389, { closed: false, claimed: true }],
    [2394, { closed: false, claimed: false }],
    [2249, { closed: true, claimed: false }], // inline PR mention in description; must not be touched
    [2074, { closed: true, claimed: false }],
    [2105, { closed: false, claimed: true }],
    [2080, { closed: true, claimed: false }],
    [2081, { closed: true, claimed: false }],
  ]);

  const first = indexIssues.rewriteBody(original, states);
  assert.equal(first.total, 7);
  assert.equal(first.remaining, 3);
  assert.equal(first.allClosed, false);
  assert.ok(first.body.includes("\r\n"), "preserves CRLF line endings");
  assert.deepEqual(first.body.split("\r\n").slice(3, 8), [
    "- [x] ~~#2387~~ `restore.sh` refuses identical secrets",
    "- #2389 (claimed) two wrong statements in `CONTRIBUTING.md`",
    "- #2394 `backup.sh --keep N` (check open PR #2249 first)",
    "- ~~#2074~~, #2105 (claimed) stale statements",
    "- [x] ~~#2080~~, ~~#2081~~ tests",
  ]);

  // Running a second time with the same states produces the exact same body.
  const second = indexIssues.rewriteBody(first.body, states);
  assert.equal(second.body, first.body);

  // Releasing a claim and reopening an issue restores plain `- #N` bullets.
  states.set(2389, { closed: false, claimed: false });
  states.set(2387, { closed: false, claimed: false });
  const released = indexIssues.rewriteBody(second.body, states);
  assert.deepEqual(released.body.split("\r\n").slice(3, 5), [
    "- #2387 `restore.sh` refuses identical secrets",
    "- #2389 two wrong statements in `CONTRIBUTING.md`",
  ]);
});

test("rewriteBody reports allClosed only when an index has items and all are closed", () => {
  const states = new Map([
    [10, { closed: true, claimed: false }],
    [11, { closed: true, claimed: true }],
  ]);
  const done = indexIssues.rewriteBody("## Pick one\n- #10 a\n- #11 b\n", states);
  assert.equal(done.allClosed, true);
  assert.equal(done.body, "## Pick one\n- [x] ~~#10~~ a\n- [x] ~~#11~~ b\n");

  const noBullets = indexIssues.rewriteBody("Just prose mentioning #10.\n", states);
  assert.equal(noBullets.allClosed, false);
});

function fakeEnv(issues, stateMap) {
  const updates = [];
  const errors = [];
  const github = {
    paginate: async (fn, args) => (await fn(args)).data,
    rest: {
      issues: {
        listForRepo: async () => ({ data: issues }),
        update: async (args) => {
          updates.push(args);
          return { data: args };
        },
      },
    },
    graphql: async (query) => {
      const repository = {};
      for (const [, numStr] of query.matchAll(/i(\d+):\s*issue/g)) {
        const n = Number(numStr);
        const s = stateMap[n];
        repository[`i${n}`] = s
          ? { state: s.closed ? "CLOSED" : "OPEN", assignees: { totalCount: s.claimed ? 1 : 0 } }
          : null;
      }
      return { repository };
    },
  };
  const core = {
    info() {},
    setFailed(msg) {
      errors.push(msg);
    },
  };
  const context = { repo: { owner: "o", repo: "r" } };
  return { github, core, context, updates, errors };
}

test("run updates changed index bodies, closes finished indexes, and honors dryRun", async () => {
  const issues = [
    {
      number: 100,
      title: "call for contributors: batch A",
      body: "## Pick one\n- #1 first\n- #2 second\n",
    },
    {
      number: 101,
      title: "call for contributors: batch B",
      body: "## Pick one\n- #3 done\n",
    },
    {
      number: 102,
      title: "call for contributors: already current",
      body: "## Pick one\n- #2 (claimed) second\n",
    },
    {
      number: 103,
      title: "fix(api): regular issue",
      body: "- #1 first\n",
    },
  ];
  const stateMap = {
    1: { closed: true, claimed: false },
    2: { closed: false, claimed: true },
    3: { closed: true, claimed: false },
  };

  const dry = fakeEnv(issues, stateMap);
  assert.equal(await indexIssues.run({ ...dry, dryRun: true }), 2);
  assert.deepEqual(dry.updates, []);

  const live = fakeEnv(issues, stateMap);
  assert.equal(await indexIssues.run({ ...live, dryRun: false }), 2);
  assert.deepEqual(live.updates, [
    {
      owner: "o",
      repo: "r",
      issue_number: 100,
      body: "## Pick one\n- [x] ~~#1~~ first\n- #2 (claimed) second\n",
    },
    {
      owner: "o",
      repo: "r",
      issue_number: 101,
      body: "## Pick one\n- [x] ~~#3~~ done\n",
      state: "closed",
      state_reason: "completed",
    },
  ]);
  assert.deepEqual(live.errors, []);
});
