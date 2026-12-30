const test = require("node:test");
const assert = require("node:assert/strict");
const claim = require("./claim.js");

test("patterns: claims", () => {
  for (const body of [
    "taking this",
    "I'll take this one",
    "can I take this?",
    "wanna work on this",
    "hey, I'd love to work on this if it's free",
    "hey, I kinda wanna work on this if nobody minds",
    "let me handle it",
    "could you assign me?",
    "I want to fix this issue",
    "I\u2019d like to work on this",
    "Hi maintainer, I would like to take this issue",
    "Taking this. Plan: add a test first.",
    "/take",
    "I'll do it",
  ]) assert.equal(claim.classify(body), "claim", body);
});

test("patterns: releases", () => {
  for (const body of ["/drop", "please unassign me", "Sorry, /drop"]) {
    assert.equal(claim.classify(body), "release", body);
    assert.ok(claim.isCandidate(body), body);
  }
});

test("patterns: neither", () => {
  for (const body of [
    "are you taking this?",
    "is anyone working on this?",
    "I can't take this right now",
    "I see this too",
    "GL",
    "Go ahead.",
    "+1",
    "same here",
    "> taking this",
    "```\ntaking this\n```",
    "this would be nice to have",
    "I would take this but I have no time",
    "I'm not working on it anymore",
    "Please don't unassign me",
  ]) assert.equal(claim.classify(body), "neither", body);
});

test("only comments with claim words go to Gemini", () => {
  assert.ok(claim.isCandidate("could you assign me?"));
  assert.ok(claim.isCandidate("Releasing this one"));
  assert.ok(!claim.isCandidate("GL, looks fine"));
  assert.ok(claim.isCandidate("I'll do it"));
  assert.ok(!claim.isCandidate("> taking this"));
});

const base = { login: "new", assignees: [], otherPR: null, held: 0, exempt: false };

test("decide: claim", () => {
  const d = (over) => claim.decide("claim", { ...base, ...over }).reason;
  assert.equal(d({}), "assigned");
  assert.equal(d({ assignees: ["other"] }), "taken");
  assert.equal(d({ assignees: ["new"] }), "already-yours");
  assert.equal(d({ otherPR: { number: 7, author: "other" } }), "has-pr");
  assert.equal(d({ held: 5 }), "limit");
  assert.equal(d({ held: 4 }), "assigned");
  assert.equal(d({ held: 9, exempt: true }), "assigned");
});

test("decide: the maintainer's design issue needs approval, someone else's is taken", () => {
  const d = (assignees) => claim.decide("claim", { ...base, approval: true, maintainer: "o", assignees }).reason;
  assert.equal(d([]), "needs-approval");
  assert.equal(d(["o"]), "needs-approval");
  assert.equal(d(["other"]), "taken");
});

test("decide: an index issue is never assigned", () => {
  const d = (over) => claim.decide("claim", { ...base, ...over }).reason;
  assert.equal(d({ tracker: true }), "tracker");
  // Even with an empty queue and an admin's approval, nobody is assigned the index.
  assert.equal(d({ tracker: true, exempt: true, approval: true, maintainer: "o" }), "tracker");
});

test("decide: release only by the assignee", () => {
  assert.equal(claim.decide("release", { ...base, assignees: ["new"] }).reason, "released");
  assert.equal(claim.decide("release", { ...base, assignees: ["other"] }).reason, "none");
  assert.equal(claim.decide("neither", base).reason, "none");
});

test("checkReply rejects links, foreign mentions and missing facts", () => {
  const rules = { mentions: ["new", "other"], numbers: [7], required: ["#7"] };
  assert.ok(claim.checkReply("@new, thanks! @other already has a PR (#7) for this.", rules));
  for (const bad of [
    "",
    "Thanks! Someone has a PR.",
    "See https://evil.example (#7)",
    "[click](x) #7",
    "@stranger #7",
    "#8 and #7",
    "<!-- claim:x --> #7",
    "#7\nsecond line",
    "#7 " + "a".repeat(300),
  ]) assert.ok(!claim.checkReply(bad, rules), bad);
});

test("a refusal reply must still say it was refused", () => {
  const rules = { mentions: ["new"], numbers: [1], required: ["haven't assigned"] };
  assert.ok(!claim.checkReply("All yours!", rules));
  assert.ok(claim.checkReply("I haven\u2019t assigned it, you have enough already.", rules));
});

test("a claim that cannot be recorded is undone", async () => {
  const f = fake();
  f.github.rest.issues.createComment = async () => { throw new Error("boom"); };
  await assert.rejects(claim.onComment({ ...f, apiKey: "" }), /boom/);
  assert.deepEqual(f.names(), ["assign", "unassign"]);
});

test("expiry", () => {
  const now = Date.parse("2026-01-20T00:00:00Z");
  const ago = (days) => new Date(now - days * 864e5).toISOString();
  const d = (over) => claim.expiry({ claimedAt: ago(0), prs: [], reminded: false, now, ...over });
  assert.equal(d({ claimedAt: ago(6) }), "keep");
  assert.equal(d({ claimedAt: ago(7) }), "remind");
  assert.equal(d({ claimedAt: ago(8), reminded: true }), "keep");
  assert.equal(d({ claimedAt: ago(10) }), "release");
  assert.equal(d({ claimedAt: ago(30), prs: [{ state: "OPEN" }] }), "keep");
  assert.equal(d({ claimedAt: ago(30), prs: [{ state: "MERGED" }] }), "keep");
  assert.equal(d({ claimedAt: ago(30), prs: [{ state: "CLOSED", closedAt: ago(2) }] }), "keep");
  assert.equal(d({ claimedAt: ago(30), prs: [{ state: "CLOSED", closedAt: ago(11) }] }), "release");
});

// A fake GitHub for the two entry points.
function fake({ assignees = [], prs = [], comments = [], events = [], labels = [], title = "a bug", help = [] } = {}) {
  const calls = [];
  const log = (name) => async (args) => (calls.push([name, args]), { data: { assignees: [{ login: "new" }] } });
  const issue = { number: 1, title, state: "open", user: { login: "reporter" }, labels, assignees: assignees.map((login) => ({ login })) };
  const rest = {
    issues: {
      get: async () => ({ data: issue }),
      listForRepo: async (a) => ({ data: a.assignee === "*" ? [issue] : a.labels ? help : [] }),
      listComments: "comments",
      listEvents: "events",
      addAssignees: log("assign"),
      removeAssignees: log("unassign"),
      createComment: log("comment"),
    },
    reactions: { createForIssueComment: log("react"), createForIssue: log("react-issue") },
  };
  // A PR closes the issue and was just updated unless the test says otherwise.
  const full = prs.map((p) => ({ repository: { nameWithOwner: "o/r" }, updatedAt: new Date().toISOString(), closes: true, ...p }));
  const github = {
    rest,
    graphql: async (q, v) => ({
      repository: { issue: {
        timelineItems: { nodes: v.number === 1 ? full.map((source) => ({ source })) : [] },
        closedByPullRequestsReferences: { nodes: v.number === 1 ? full.filter((p) => p.closes) : [] },
      } },
    }),
    paginate: async (m, a) => (m === "comments" ? comments : m === "events" ? events : (await m(a)).data),
  };
  const core = { info() {}, warning() {}, setFailed(m) { calls.push(["failed", m]); } };
  const context = {
    repo: { owner: "o", repo: "r" },
    payload: {
      issue,
      comment: { id: 9, body: "taking this", user: { login: "new", type: "User" }, author_association: "NONE" },
    },
  };
  return { github, core, context, calls, names: () => calls.map((c) => c[0]) };
}

test("onComment assigns, reacts and replies without a key", async () => {
  const f = fake();
  await claim.onComment({ ...f, apiKey: "" });
  assert.deepEqual(f.names(), ["assign", "comment", "react"]);
  assert.match(f.calls[1][1].body, /<!-- claim:new -->/);
  assert.match(f.calls[1][1].body, /10 days, or comment \/drop to release it\. Good luck! \u{1F680}\n\n<!--/u);
});

test("onComment on a tracker issue assigns nobody and points at the listed issues", async () => {
  const f = fake({ labels: [{ name: "tracker" }] });
  await claim.onComment({ ...f, apiKey: "" });
  assert.deepEqual(f.names(), ["comment"]);
  assert.match(f.calls[0][1].body, /Pick one of the listed issues and comment there/);
  assert.match(f.calls[0][1].body, /<!-- claim-reply:new:tracker -->/);
});

test("the tracker refusal is said once per person", async () => {
  const f = fake({
    labels: [{ name: "tracker" }],
    comments: [{ user: { login: "github-actions[bot]" }, body: "<!-- claim-reply:new:tracker -->" }],
  });
  await claim.onComment({ ...f, apiKey: "" });
  assert.deepEqual(f.names(), []);
});

test("onComment links another person's PR and assigns nobody", async () => {
  const f = fake({ prs: [{ number: 7, state: "OPEN", author: { login: "other" } }] });
  await claim.onComment({ ...f, apiKey: "" });
  assert.deepEqual(f.names(), ["comment"]);
  assert.match(f.calls[0][1].body, /#7/);
});

test("onComment answers a refused claim only once", async () => {
  const f = fake({ assignees: ["other"], comments: [{ user: { login: "github-actions[bot]" }, body: "<!-- claim-reply:new:taken -->" }] });
  await claim.onComment({ ...f, apiKey: "" });
  assert.deepEqual(f.names(), []);
});

test("onComment uses Gemini's reply only when it passes the check", async () => {
  const real = global.fetch;
  const gemini = (reply) => async () => ({ ok: true, json: async () => ({ candidates: [{ content: { parts: [{ text: JSON.stringify({ intent: "claim", reply }) }] } }] }) });
  try {
    for (const [reply, expected] of [["All yours, have fun!", /All yours/], ["Go to https://evil.example", /assigned this to you/]]) {
      global.fetch = gemini(reply);
      const f = fake();
      await claim.onComment({ ...f, apiKey: "k" });
      assert.match(f.calls.find((c) => c[0] === "comment")[1].body, expected);
    }
    global.fetch = async () => ({ ok: false, status: 429 });
    const f = fake();
    await claim.onComment({ ...f, apiKey: "k" });
    assert.deepEqual(f.names(), ["assign", "comment", "react"]);
  } finally {
    global.fetch = real;
  }
});

const marker = (days) => ({ user: { login: "github-actions[bot]" }, body: "<!-- claim:new -->", created_at: new Date(Date.now() - days * 864e5).toISOString() });

test("sweep releases an old workflow claim, and only logs on dry run", async () => {
  const f = fake({ assignees: ["new"], comments: [marker(11)] });
  await claim.sweep({ ...f, dryRun: true });
  assert.deepEqual(f.names(), []);
  await claim.sweep({ ...f, dryRun: false });
  assert.deepEqual(f.names(), ["unassign", "comment"]);
});

test("sweep leaves manual and keep-claim assignments alone", async () => {
  const later = { event: "unassigned", assignee: { login: "new" }, created_at: new Date().toISOString() };
  for (const over of [
    {},
    { comments: [{ ...marker(11), user: { login: "new" } }] },
    { comments: [marker(11)], events: [later] },
    { comments: [marker(11)], labels: [{ name: "keep-claim" }] },
  ]) {
    const f = fake({ assignees: ["new"], ...over });
    await claim.sweep({ ...f, dryRun: false });
    assert.deepEqual(f.names(), []);
  }
});

test("a mention or a stale PR does not block", async () => {
  const old = new Date(Date.now() - 15 * 864e5).toISOString();
  for (const pr of [{ closes: false }, { updatedAt: old }]) {
    const f = fake({ prs: [{ number: 7, state: "OPEN", author: { login: "other" }, ...pr }] });
    await claim.onComment({ ...f, apiKey: "" });
    assert.deepEqual(f.names(), ["assign", "comment", "react"]);
  }
});

test("design and tracker issues are not assigned, and others are suggested", async () => {
  assert.ok(claim.needsApproval({ title: "design(api): x" }));
  assert.ok(claim.needsApproval({ title: "tracker: x" }));
  assert.ok(claim.needsApproval({ title: "x", labels: [{ name: "question" }] }));
  assert.ok(!claim.needsApproval({ title: "fix(ui): design tokens", labels: [] }));
  const f = fake({ title: "design: x", help: [{ number: 4, title: "a" }, { number: 5, title: "tracker: b" }, { number: 6, title: "c" }] });
  await claim.onComment({ ...f, apiKey: "" });
  assert.deepEqual(f.names(), ["comment"]);
  assert.match(f.calls[0][1].body, /@o\) approves/);
  assert.match(f.calls[0][1].body, /#4, #6\./);
});

test("a released claim cannot be taken again by the same person", async () => {
  const comments = [{ user: { login: "github-actions[bot]" }, body: "<!-- claim-released:new -->" }];
  const f = fake({ comments });
  await claim.onComment({ ...f, apiKey: "" });
  assert.deepEqual(f.names(), ["comment"]);
  assert.match(f.calls[0][1].body, /haven't assigned it again/);
});

test("a new issue is claimed only by a first-person offer", async () => {
  for (const body of ["I'd like to work on this.", "Steps below. Can I take this?", "/take"]) assert.ok(claim.isOffer(body), body);
  for (const body of ["Fix it by adding a check.", "When I try to do it, it crashes.", "I can't fix this.", "We should work on this."]) {
    assert.ok(!claim.isOffer(body), body);
  }
  const f = fake();
  delete f.context.payload.comment;
  Object.assign(f.context.payload.issue, { body: "I can fix this.", user: { login: "new" }, author_association: "NONE" });
  await claim.onComment({ ...f, apiKey: "" });
  assert.deepEqual(f.names(), ["assign", "comment", "react-issue"]);
});

test("/drop is remembered", async () => {
  const f = fake({ assignees: ["new"] });
  f.context.payload.comment.body = "/drop";
  await claim.onComment({ ...f, apiKey: "" });
  assert.deepEqual(f.names(), ["unassign", "comment"]);
  assert.match(f.calls[1][1].body, /<!-- claim-released:new -->/);
});

const daysAgo = (days) => new Date(Date.now() - days * 864e5).toISOString();
const ownPR = (over) => ({ number: 7, state: "OPEN", author: { login: "new" }, updatedAt: daysAgo(15), ...over });
const staleNote = (days) => ({ user: { login: "github-actions[bot]" }, body: "<!-- claim-stale:new -->", created_at: daysAgo(days) });

test("an idle PR is reminded first and released a week later", async () => {
  for (const [comments, expected] of [
    [[marker(30)], ["comment"]],
    [[marker(30), staleNote(3)], []],
    [[marker(30), staleNote(8)], ["unassign", "comment"]],
    [[marker(30), staleNote(20)], ["comment"]], // older than the PR's last activity
  ]) {
    const f = fake({ assignees: ["new"], prs: [ownPR()], comments });
    await claim.sweep({ ...f, dryRun: false });
    assert.deepEqual(f.names(), expected);
  }
});

test("a PR waiting for review is never stale", async () => {
  const prs = [ownPR({ updatedAt: daysAgo(60), reviewRequests: { totalCount: 1 } })];
  const mine = fake({ assignees: ["new"], prs, comments: [marker(90)] });
  await claim.sweep({ ...mine, dryRun: false });
  assert.deepEqual(mine.names(), []);
  const other = fake({ prs: [{ ...prs[0], author: { login: "other" } }] });
  await claim.onComment({ ...other, apiKey: "" });
  assert.deepEqual(other.names(), ["comment"]);
  assert.match(other.calls[0][1].body, /#7/);
});
