const test = require("node:test");
const assert = require("node:assert/strict");
const ci = require("./ci-feedback.js");

const check = (name, conclusion = "failure", over = {}) => ({ name, conclusion, status: "completed", html_url: "u", app: { slug: "github-actions" }, ...over });

test("severity", () => {
  assert.equal(ci.severity("Commit Messages (Conventional Commits)"), "minor");
  for (const name of ["Python Tests + Compile", "Docker Build Verification", "E2E Tests", "UI Typecheck + Test + Build", "Upgrade from base branch"]) {
    assert.equal(ci.severity(name), "serious", name);
  }
  for (const name of ["Image scan (Trivy, api)", "Analyze (python)", "Workflow audit (zizmor)"]) assert.equal(ci.severity(name), "security", name);
});

test("the opening line follows the worst failure", () => {
  assert.match(ci.message("a", [check("Commit Messages (Conventional Commits)")]), /^@a, just a small thing/);
  const both = ci.message("a", [check("Commit Messages (Conventional Commits)"), check("Docker Build Verification")]);
  assert.match(both, /^@a, some important checks/);
  assert.ok(both.indexOf("Docker") < both.indexOf("Commit Messages"));
});

function fake({ checks = [], comments = [], sha = "s1", type = "User" } = {}) {
  const calls = [];
  const log = (name) => async (args) => (calls.push([name, args]), {});
  const github = {
    rest: {
      pulls: { list: "pulls" },
      checks: { listForRef: "checks" },
      issues: { listComments: "comments", createComment: log("create"), updateComment: log("update"), deleteComment: log("delete") },
    },
    paginate: async (m) => ({ pulls: [{ number: 3, head: { sha }, user: { login: "a", type } }], checks, comments })[m],
  };
  const context = { repo: { owner: "o", repo: "r" }, payload: { workflow_run: { head_sha: "s1", head_branch: "b", head_repository: { owner: { login: "a" } } } } };
  return { github, context, calls, names: () => calls.map((c) => c[0]) };
}

const said = (key, body = "old") => ({ id: 1, user: { login: "github-actions[bot]" }, body: `${body}\n\n<!-- ci-feedback:${key} -->` });
const run = async (over) => {
  const f = fake(over);
  await ci.report(f);
  return f;
};

test("report", async () => {
  const red = [check("E2E Tests")];
  assert.deepEqual((await run({ checks: red })).names(), ["create"]);
  assert.deepEqual((await run({ checks: red, comments: [said("s0")] })).names(), ["create", "delete"]);
  assert.deepEqual((await run({ checks: red, comments: [said("s1")] })).names(), ["update"]);
  assert.deepEqual((await run({ checks: red, sha: "s2" })).names(), []);
  assert.deepEqual((await run({ checks: red, type: "Bot" })).names(), []);
  assert.deepEqual((await run({ checks: [check("E2E Tests", "cancelled")] })).names(), []);
});

test("leftover comments from a failed delete are removed", async () => {
  const comments = [said("s0"), { ...said("s1"), id: 2 }];
  const f = await run({ checks: [check("E2E Tests")], comments });
  assert.deepEqual(f.names(), ["update", "delete"]);
  assert.equal(f.calls[0][1].comment_id, 2);
  assert.equal(f.calls[1][1].comment_id, 1);
});

test("a CodeQL python job gets no pytest hint", () => {
  assert.doesNotMatch(ci.message("a", [check("Analyze (python)")]), /pytest/);
});

test("all green updates the comment only once everything finished", async () => {
  const comments = [said("s0")];
  const running = check("E2E Tests", null, { status: "in_progress" });
  assert.deepEqual((await run({ checks: [running], comments })).names(), []);
  assert.deepEqual((await run({ checks: [check("E2E Tests", "success")], comments })).names(), ["update"]);
  assert.deepEqual((await run({ checks: [check("E2E Tests", "success")], comments: [said("fixed")] })).names(), []);
  assert.deepEqual((await run({ checks: [check("E2E Tests", "success")] })).names(), []);
});
