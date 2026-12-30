const test = require("node:test");
const assert = require("node:assert/strict");
const { MARK, waitMs, due, run } = require("./coderabbit-retry.js");

const NOW = Date.parse("2026-01-01T12:00:00Z");
const ago = (minutes) => new Date(NOW - minutes * 60_000).toISOString();
const notice = (minutesAgo, wait = "30 minutes") => ({
  user: { login: "coderabbitai[bot]" },
  body: `## Review limit reached\n> **Next included review available in ${wait}.**`,
  updated_at: ago(minutesAgo),
});
const ask = (minutesAgo, login = "github-actions[bot]") => ({ user: { login }, body: MARK, created_at: ago(minutesAgo) });
const pr = (number, ...comments) => ({ number, comments });
const numbers = (prs) => due(prs, NOW).map((p) => p.number);

test("reads the wait from the notice", () => {
  assert.equal(waitMs(notice(0, "52 minutes").body), 52 * 60_000);
  assert.equal(waitMs(notice(0, "1 hour and 5 minutes").body), 65 * 60_000);
  assert.equal(waitMs(notice(0, "20 minutes. 3 more are queued").body), 20 * 60_000);
  assert.equal(waitMs(notice(0, "1h 30m").body), 90 * 60_000);
  assert.equal(waitMs("## Review limit reached"), 3_600_000);
});

test("waits for the newest notice to run out, then goes oldest PR first", () => {
  assert.deepEqual(numbers([pr(2, notice(40)), pr(1, notice(90))]), [1, 2]);
  assert.deepEqual(numbers([pr(1, notice(90)), pr(2, notice(10))]), []);
  assert.deepEqual(numbers([pr(1)]), []);
});

test("does not ask twice, and holds while an ask is unanswered", () => {
  assert.deepEqual(numbers([pr(1, notice(90), ask(60)), pr(2, notice(80))]), [2]);
  assert.deepEqual(numbers([pr(1, notice(90), ask(30)), pr(2, notice(80))]), []);
  const answer = { user: { login: "coderabbitai[bot]" }, body: "Review triggered.", updated_at: ago(29) };
  assert.deepEqual(numbers([pr(1, notice(90), ask(30), answer), pr(2, notice(80))]), [2]);
  // A new notice after the ask means it was refused again.
  assert.deepEqual(numbers([pr(1, notice(40), ask(60))]), [1]);
  // Someone else pasting the marker does not suppress the retry.
  assert.deepEqual(numbers([pr(1, notice(90), ask(5, "stranger"))]), [1]);
});

test("posts one command, skipping drafts and already reviewed PRs", async () => {
  const comments = { 1: [notice(90)], 2: [notice(90)], 3: [notice(90)], 4: [notice(90)] };
  const posted = [];
  const list = { pulls: () => {}, comments: () => {}, reviews: () => {} };
  const github = {
    paginate: async (fn, args) => {
      if (fn === list.pulls) return [1, 2, 3, 4].map((number) => ({ number, draft: number === 1 }));
      if (fn === list.comments) return comments[args.issue_number];
      // PR 2 has a real review; PR 3 only a thread reply, which has no body.
      const review = { user: { login: "coderabbitai[bot]" }, submitted_at: ago(1) };
      return { 2: [{ ...review, body: "Actionable comments posted: 1" }], 3: [{ ...review, body: "" }] }[args.pull_number] || [];
    },
    rest: {
      pulls: { list: list.pulls, listReviews: list.reviews },
      issues: { listComments: list.comments, createComment: async (args) => posted.push(args.issue_number) },
    },
  };
  const args = { github, context: { repo: {} }, core: { info: () => {} }, now: NOW };
  assert.equal(await run({ ...args, dryRun: true }), 3);
  assert.deepEqual(posted, []);
  assert.equal(await run(args), 3);
  assert.deepEqual(posted, [3]);
});
