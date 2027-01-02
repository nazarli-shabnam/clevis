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

test("rewriteBody parses spaced-comma, ampersand, slash, colon, star and unchecked checkbox bullets", () => {
  const states = new Map([
    [1, { closed: true, claimed: false }],
    [2, { closed: false, claimed: true }],
    [3, { closed: true, claimed: false }],
    [4, { closed: false, claimed: false }],
  ]);
  const supportedCases = [
    { line: "- #1 , #2 task", nums: [1, 2], rewritten: "- ~~#1~~, #2 (claimed) task" },
    { line: "- #1 & #2", nums: [1, 2], rewritten: "- ~~#1~~, #2 (claimed)" },
    { line: "- #1 and #2", nums: [1, 2], rewritten: "- ~~#1~~, #2 (claimed)" },
    { line: "- #2: description", nums: [2], rewritten: "- #2 (claimed): description" },
    { line: "* #2 description", nums: [2], rewritten: "* #2 (claimed) description" },
    { line: "- #1/#2", nums: [1, 2], rewritten: "- ~~#1~~, #2 (claimed)" },
    { line: "- #1 / #2", nums: [1, 2], rewritten: "- ~~#1~~, #2 (claimed)" },
    { line: "- #1, #3, and #4 description", nums: [1, 3, 4], rewritten: "- ~~#1~~, ~~#3~~, #4 description" },
    { line: "- [ ] #2 task with box", nums: [2], rewritten: "- [ ] #2 (claimed) task with box" },
    { line: "- [ ] #1, #2 mixed box", nums: [1, 2], rewritten: "- [ ] ~~#1~~, #2 (claimed) mixed box" },
  ];
  for (const { line, nums, rewritten } of supportedCases) {
    assert.deepEqual(indexIssues.extractNumbers(line), nums, line);
    const res = indexIssues.rewriteBody(line, states);
    assert.deepEqual(res.unparsed, [], line);
    assert.equal(res.body, rewritten, line);
    assert.equal(res.allClosed, false, line);
    assert.equal(res.remaining, 1, line);
  }

  // An unchecked `[ ]` item upgrades to `[x]` when all of its issues close, while plain `- #1` stays plain when open.
  assert.equal(indexIssues.rewriteBody("- [ ] #1 task", states).body, "- [x] ~~#1~~ task");
  assert.equal(indexIssues.rewriteBody("- #4 plain open", states).body, "- #4 plain open");

  // Unsupported separator forms, linked/cross-repo issue bullets, and unchecked free-text tasks block auto-closure,
  // while references later in ordinary description prose continue to be ignored.
  for (const extraLine of [
    "- #1; #2 unsupported",
    "- #1 or #2 choice",
    "- #1: #2 colon-separated",
    "- #1 - #2 hyphen-separated",
    "- #1 — #2 em-dash-separated",
    "- #1: and #2 mixed-separator",
    "- [ ] write the docs",
    "- [ ] [#2](https://github.com/o/r/issues/2) linked task",
    "- [#2](https://github.com/o/r/issues/2) linked task without box",
    "- owner/repo#2 cross-repo task",
  ]) {
    const blocked = indexIssues.rewriteBody(`- #1 done\n${extraLine}\n`, states);
    assert.equal(blocked.allClosed, false, extraLine);
    assert.ok(blocked.remaining >= 1, extraLine);
  }

  const unparsed = indexIssues.rewriteBody("- #1 done\n- #1; #2 unsupported\n- owner/repo#2 external\n", states);
  assert.equal(unparsed.unparsed.length, 2);

  const proseMention = indexIssues.rewriteBody("- #1 done (follow-up to #2 in description)\n", states);
  assert.equal(proseMention.allClosed, true);
  assert.deepEqual(proseMention.unparsed, []);
});

test("fenced code blocks are preserved verbatim and inline triple-backtick spans do not swallow later bullets", () => {
  const body = [
    "## Pick one",
    "- #1 real task",
    "```example``` inline code span on its own line",
    "- #5 real open task after inline triple-backtick span",
    "",
    "```markdown",
    "- #2 sample open bullet",
    "- #3 sample closed bullet",
    "```",
    "~~~not`closed~~~",
    "- #4 tilde-fenced example",
    "~~~",
  ].join("\n");

  assert.deepEqual(indexIssues.extractNumbers(body), [1, 5]);
  const states = new Map([
    [1, { closed: true, claimed: false }],
    [2, { closed: false, claimed: false }],
    [3, { closed: true, claimed: false }],
    [4, { closed: true, claimed: false }],
    [5, { closed: false, claimed: false }],
  ]);
  const res = indexIssues.rewriteBody(body, states);
  assert.equal(res.allClosed, false);
  assert.ok(res.body.includes("- [x] ~~#1~~ real task"));
  assert.ok(res.body.includes("- #5 real open task after inline triple-backtick span"));
  assert.ok(res.body.includes("- #2 sample open bullet"));
  assert.ok(res.body.includes("- #3 sample closed bullet"));
  assert.ok(res.body.includes("- #4 tilde-fenced example"));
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

function fakeEnv(issues, stateMap, { freshOverrides = {}, throwNotFound = false } = {}) {
  const updates = [];
  const errors = [];
  const warnings = [];
  const byNumber = new Map(issues.map((i) => [i.number, { state: "open", ...i }]));
  const github = {
    paginate: async (fn, args) => (await fn(args)).data,
    rest: {
      issues: {
        listForRepo: async () => ({ data: issues }),
        get: async ({ issue_number }) => ({
          data: freshOverrides[issue_number] || byNumber.get(issue_number),
        }),
        update: async (args) => {
          updates.push(args);
          return { data: args };
        },
      },
    },
    graphql: async (query) => {
      const repository = {};
      const gqlErrors = [];
      for (const [, numStr] of query.matchAll(/i(\d+):\s*issue/g)) {
        const n = Number(numStr);
        if (n > 2147483647) {
          const err = new Error("Int cannot represent non 32-bit signed integer value: " + numStr);
          err.errors = [{ type: "GRAPHQL_VALIDATION_FAILED", message: err.message }];
          throw err;
        }
        const s = stateMap[n];
        if (!s) {
          repository[`i${n}`] = null;
          if (throwNotFound) {
            gqlErrors.push({ type: "NOT_FOUND", path: ["repository", `i${n}`], message: `Could not resolve #${n}` });
          }
        } else {
          repository[`i${n}`] = {
            state: s.closed ? "CLOSED" : "OPEN",
            assignees: { totalCount: s.claimed ? 1 : 0 },
          };
        }
      }
      if (gqlErrors.length) {
        const err = new Error("GraphqlResponseError");
        err.errors = gqlErrors;
        err.data = { repository };
        throw err;
      }
      return { repository };
    },
  };
  const core = {
    info() {},
    warning(msg) {
      warnings.push(msg);
    },
    setFailed(msg) {
      errors.push(msg);
    },
  };
  const context = { repo: { owner: "o", repo: "r" } };
  return { github, core, context, updates, errors, warnings };
}

test("fetchStates tolerates partial GraphQL NOT_FOUND errors and rethrows other GraphQL failures", async () => {
  const env = fakeEnv([], { 1: { closed: true, claimed: false } }, { throwNotFound: true });
  const states = await indexIssues.fetchStates(env.github, env.context.repo, [1, 999], env.core);
  assert.deepEqual(states.get(1), { closed: true, claimed: false });
  assert.equal(states.has(999), false);
  assert.equal(env.warnings.length, 1);
  assert.match(env.warnings[0], /#999/);

  // Unresolved #999 keeps the index open while closed #1 is still marked.
  const rewritten = indexIssues.rewriteBody("- #1 closed\n- #999 missing\n", states);
  assert.equal(rewritten.allClosed, false);
  assert.equal(rewritten.body, "- [x] ~~#1~~ closed\n- #999 missing\n");

  const brokenGithub = {
    graphql: async () => {
      const err = new Error("FORBIDDEN");
      err.errors = [{ type: "FORBIDDEN", path: ["repository"] }];
      throw err;
    },
  };
  await assert.rejects(indexIssues.fetchStates(brokenGithub, { owner: "o", repo: "r" }, [1], env.core), /FORBIDDEN/);
});

test("run updates changed index bodies, closes finished indexes, honors dryRun, and skips concurrently edited bodies", async () => {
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
    {
      number: 104,
      title: "call for contributors: edited mid-run",
      body: "## Pick one\n- #3 done\n",
    },
  ];
  const stateMap = {
    1: { closed: true, claimed: false },
    2: { closed: false, claimed: true },
    3: { closed: true, claimed: false },
  };
  const freshOverrides = {
    104: {
      number: 104,
      state: "open",
      title: "call for contributors: edited mid-run",
      body: "## Pick one\n- #3 done\n- #99 newly added by maintainer\n",
    },
  };

  const dry = fakeEnv(issues, stateMap, { freshOverrides });
  assert.equal(await indexIssues.run({ ...dry, dryRun: true }), 3);
  assert.deepEqual(dry.updates, []);

  const live = fakeEnv(issues, stateMap, { freshOverrides });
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

test("out-of-range issue numbers (> 2147483647) are skipped with a warning so valid indexes still sync", async () => {
  const issues = [
    {
      number: 200,
      title: "call for contributors: bad number index",
      body: "## Pick one\n- #1 closed\n- #2147483648 overflow\n- #1, #1000000000000000000000 huge\n",
    },
    {
      number: 201,
      title: "call for contributors: healthy index",
      body: "## Pick one\n- #2 closed\n",
    },
  ];
  const env = fakeEnv(issues, {
    1: { closed: true, claimed: false },
    2: { closed: true, claimed: false },
  });
  assert.equal(await indexIssues.run({ ...env, dryRun: false }), 2);
  assert.ok(env.warnings.some((w) => w.includes("#2147483648")));
  const expectedBadBody =
    "## Pick one\n- [x] ~~#1~~ closed\n- #2147483648 overflow\n- #1, #1000000000000000000000 huge\n";
  assert.deepEqual(env.updates, [
    {
      owner: "o",
      repo: "r",
      issue_number: 200,
      body: expectedBadBody,
    },
    {
      owner: "o",
      repo: "r",
      issue_number: 201,
      body: "## Pick one\n- [x] ~~#2~~ closed\n",
      state: "closed",
      state_reason: "completed",
    },
  ]);
  assert.deepEqual(env.errors, []);

  // A second sync on the updated body preserves `#1000000000000000000000` verbatim (no `1e+21`) and still blocks closure.
  const secondSync = indexIssues.rewriteBody(
    expectedBadBody,
    new Map([[1, { closed: true, claimed: false }]]),
  );
  assert.equal(secondSync.body, expectedBadBody);
  assert.equal(secondSync.allClosed, false);
});
