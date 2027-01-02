import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api, describeProgress, errorDetail, openActivityStream, parseJobProgress } from "@/lib/api/client";

const TOKEN_KEY = "clevis:token";

// The scan runs as a job: the POST answers 202 with an id and the first poll finds it done.
function stubJobResult(result: unknown) {
  vi.stubGlobal(
    "fetch",
    vi.fn((_url: string, init?: RequestInit) =>
      Promise.resolve(
        init?.method === "POST"
          ? new Response(JSON.stringify({ job_id: 1 }), { status: 202 })
          : new Response(JSON.stringify({ id: 1, status: "done", result: JSON.stringify(result) }), { status: 200 }),
      ),
    ),
  );
}

async function settleJob<T>(start: () => Promise<T>): Promise<T> {
  vi.useFakeTimers();
  try {
    const pending = start();
    await vi.advanceTimersByTimeAsync(2000);
    return await pending;
  } finally {
    vi.useRealTimers();
  }
}

const runOverview = (...args: Parameters<typeof api.analytics.overview>) =>
  settleJob(() => api.analytics.overview(...args));

describe("del() 401 handling", () => {
  beforeEach(() => {
    localStorage.setItem(TOKEN_KEY, "stale-token");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("clears the stored token and dispatches clevis:unauthorized on a 401", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(null, { status: 401 }))),
    );

    const dispatchSpy = vi.spyOn(window, "dispatchEvent");

    await expect(api.tokens.delete("acme")).rejects.toThrow();

    expect(localStorage.getItem(TOKEN_KEY)).toBeNull();
    expect(dispatchSpy).toHaveBeenCalledWith(expect.objectContaining({ type: "clevis:unauthorized" }));
  });

  it("does not clear the token or dispatch clevis:unauthorized on success", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(null, { status: 204 }))),
    );

    const dispatchSpy = vi.spyOn(window, "dispatchEvent");

    await api.tokens.delete("acme");

    expect(localStorage.getItem(TOKEN_KEY)).toBe("stale-token");
    expect(dispatchSpy).not.toHaveBeenCalledWith(expect.objectContaining({ type: "clevis:unauthorized" }));
  });
});

describe("workspace-admin health reads", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("reads the background loops and the signature rejections from the admin routes (#1600, #1602)", async () => {
    const fetchMock = vi.fn((url: string) =>
      Promise.resolve(new Response(JSON.stringify(url.endsWith("/admin/background-loops") ? [] : { rejected: 0 }), { status: 200 })),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.backgroundLoops()).resolves.toEqual([]);
    await expect(api.webhookRejections()).resolves.toEqual({ rejected: 0 });
    expect(fetchMock.mock.calls.map((c) => String(c[0]).replace(/^.*(?=\/admin)/, ""))).toEqual([
      "/admin/background-loops",
      "/admin/webhook-rejections",
    ]);
  });
});

describe("revokeOtherSessions (#1603)", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("posts to the other-sessions route", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response(JSON.stringify({ access_token: "t", signed_out: 1 }), { status: 200 })));
    vi.stubGlobal("fetch", fetchMock);

    await api.auth.revokeOtherSessions();

    expect(String((fetchMock.mock.calls[0] as unknown[])[0])).toMatch(/\/auth\/me\/revoke-other-sessions$/);
  });
});

describe("openActivityStream() 401 handling (#904)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("clears the token and dispatches clevis:unauthorized on a 401, still returning the response", async () => {
    localStorage.setItem(TOKEN_KEY, "stale-token");
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(null, { status: 401 }))));
    const dispatchSpy = vi.spyOn(window, "dispatchEvent");

    const res = await openActivityStream("acme", 7, new AbortController().signal);

    expect(res.status).toBe(401);
    expect(localStorage.getItem(TOKEN_KEY)).toBeNull();
    expect(dispatchSpy).toHaveBeenCalledWith(expect.objectContaining({ type: "clevis:unauthorized" }));
  });

  it("leaves the session alone on a 403", async () => {
    localStorage.setItem(TOKEN_KEY, "good-token");
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(null, { status: 403 }))));
    const dispatchSpy = vi.spyOn(window, "dispatchEvent");

    await openActivityStream("acme", 7, new AbortController().signal);

    expect(localStorage.getItem(TOKEN_KEY)).toBe("good-token");
    expect(dispatchSpy).not.toHaveBeenCalledWith(expect.objectContaining({ type: "clevis:unauthorized" }));
  });
});

describe("error codes", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("posts a decline to the invitation's token", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(null, { status: 204 }))));
    await api.invitations.decline("tok");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("/invitations/tok/decline");
    expect(init.method).toBe("POST");
  });

  it("exposes a machine-readable `code` from the error body on the thrown error", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify({ detail: "Verify your email first", code: "email_unverified" }), { status: 403 }),
        ),
      ),
    );
    await expect(api.invitations.accept("tok")).rejects.toMatchObject({ status: 403, code: "email_unverified" });
  });

  it("leaves `code` undefined when the body has none", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(JSON.stringify({ detail: "no" }), { status: 403 }))));
    await expect(api.invitations.accept("tok")).rejects.toMatchObject({ code: undefined });
  });
});

describe("del() errors", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("throws an error carrying the HTTP status so callers can branch on it", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify({ detail: "Token not found" }), { status: 404 }))),
    );
    await expect(api.tokens.delete("acme")).rejects.toMatchObject({ message: "Token not found", status: 404 });
  });

  it("falls back to a generic message with the status for a non-JSON error body", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("<html>Bad Gateway</html>", { status: 502 }))));
    await expect(api.tokens.delete("acme")).rejects.toMatchObject({ message: "Request failed: 502", status: 502 });
  });
});

describe("audit.actions", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("fetches the distinct audit actions from /audit/actions", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response(JSON.stringify(["config.update", "token.save"]), { status: 200 })));
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.audit.actions()).resolves.toEqual(["config.update", "token.save"]);
    expect(String((fetchMock.mock.calls[0] as unknown[])[0])).toMatch(/\/audit\/actions$/);
  });
});

describe("org-scoped endpoints", () => {
  afterEach(() => vi.unstubAllGlobals());

  function stub(body: unknown, status = 200) {
    const fetchMock = vi.fn(() =>
      Promise.resolve(status === 204 ? new Response(null, { status }) : new Response(JSON.stringify(body), { status })),
    );
    vi.stubGlobal("fetch", fetchMock);
    return () => [String((fetchMock.mock.calls[0] as unknown[])[0]), (fetchMock.mock.calls[0] as unknown[])[1] as RequestInit] as const;
  }

  it("audit.listForOrg sends only the non-blank filters", async () => {
    const call = stub([]);
    await api.audit.listForOrg("a/b", { action_prefix: "token.", actor: "", before_id: 7, limit: 50 });
    const [url] = call();
    expect(url).toMatch(/\/orgs\/a%2Fb\/audit\?/);
    expect(url).toContain("action_prefix=token.");
    expect(url).toContain("before_id=7");
    expect(url).toContain("limit=50");
    expect(url).not.toContain("actor=");
  });

  it("audit.listForOrg omits the query string with no filters", async () => {
    const call = stub([]);
    await api.audit.listForOrg("acme");
    expect(call()[0]).toMatch(/\/orgs\/acme\/audit$/);
  });

  it("jobs.listForOrg pages with before_id and limit", async () => {
    const call = stub([]);
    await api.jobs.listForOrg("acme", { before_id: 9, limit: 25 });
    expect(call()[0]).toMatch(/\/orgs\/acme\/jobs\?before_id=9&limit=25$/);
  });

  it("jobs.listForOrg omits the query string with no params", async () => {
    const call = stub([]);
    await api.jobs.listForOrg("acme");
    expect(call()[0]).toMatch(/\/orgs\/acme\/jobs$/);
  });

  it("notifications.feed fetches the org's feed", async () => {
    const call = stub({ org: "acme", items: [], unread_count: 0, last_read_at: null });
    await api.notifications.feed("acme");
    expect(call()[0]).toMatch(/\/orgs\/acme\/notifications$/);
  });

  it("notifications.markRead posts up_to only when given", async () => {
    const withUpTo = stub(null, 204);
    await api.notifications.markRead("acme", "2026-01-01T00:00:00Z");
    expect(JSON.parse(String(withUpTo()[1].body))).toEqual({ up_to: "2026-01-01T00:00:00Z" });

    const without = stub(null, 204);
    await api.notifications.markRead("acme");
    expect(JSON.parse(String(without()[1].body))).toEqual({});
  });

  it("notifications.markKindRead posts the kind to read-kind", async () => {
    const call = stub(null, 204);
    await api.notifications.markKindRead("acme", "score_drop");
    expect(call()[0]).toMatch(/\/orgs\/acme\/notifications\/read-kind$/);
    expect(JSON.parse(String(call()[1].body))).toEqual({ kind: "score_drop" });
  });
});

describe("optional token coercion (GitHub App installation fallback)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("sends token: undefined for analytics.overview when the token field is empty", async () => {
    stubJobResult({ owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });
    await runOverview("acme", "");
    const [, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({ owner: "acme", token: undefined });
  });

  it("sends token: undefined for cache.list when the token field is empty", async () => {
    stubOkJson({ repository: "acme/demo", total: 0, actions_caches: [] });
    await api.cache.list("acme", "demo", "");
    const [, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({ token: undefined });
  });

  it("sends token: undefined for cache.clear when the token field is empty", async () => {
    stubOkJson({ queued: false, dry_run: true });
    await api.cache.clear("acme", "demo", { token: "", dry_run: true });
    const [, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    // JSON.stringify drops the undefined token property entirely.
    expect(JSON.parse(init.body as string)).toEqual({ dry_run: true });
  });

  it("GETs a single job by id for the cache-clear status poll", async () => {
    stubOkJson({ id: 42, job_type: "github.clear_actions_cache", status: "done", result: null, created_at: "", updated_at: "" });
    await api.jobs.get(42);
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("/jobs/42");
    expect(init?.method ?? "GET").toBe("GET");
    expect(init?.body).toBeUndefined();
  });

  it("POSTs branch-protection/bulk with the org in the path and drops an empty token", async () => {
    stubJobResult({ dry_run: true, diffs: [] });
    await settleJob(() => api.branchProtection.bulk("acme", { repos: ["api"], dry_run: true, token: "" }));
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("/orgs/acme/branch-protection/bulk");
    expect(JSON.parse(init.body as string)).toEqual({ repos: ["api"], dry_run: true, token: undefined });
  });

  it("GETs a member's access review with both path segments encoded", async () => {
    stubOkJson({ org: "acme", login: "octo cat", synced: true });
    await api.collab.memberAccess("acme", "octo cat");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("/github/orgs/acme/members/octo%20cat/access");
    expect(init?.method ?? "GET").toBe("GET");
  });

  it("POSTs security/remediate/bulk with the org in the path and drops an empty token", async () => {
    stubJobResult({ check_id: "repository_secret_scanning_enabled", dry_run: true, items: [] });
    await settleJob(() =>
      api.security.remediateBulk("acme", { check_id: "repository_secret_scanning_enabled", repos: ["api"], dry_run: true, token: "" }),
    );
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("/orgs/acme/security/remediate/bulk");
    expect(JSON.parse(init.body as string)).toEqual({
      check_id: "repository_secret_scanning_enabled",
      repos: ["api"],
      dry_run: true,
    });
  });

  it("GETs the saved branch-protection preset for the org", async () => {
    stubOkJson({ preset: null });
    await api.branchProtection.savedPreset("acme");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("/orgs/acme/branch-protection/preset");
    expect(init?.method ?? "GET").toBe("GET");
  });

  it("POSTs workflow-lint under the personal route and drops an empty token", async () => {
    stubOkJson({ findings: [], fixable: false, pr_url: null });
    await api.workflowLint.scan("acme", "api", { open_pr: true }, "");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("/me/repos/acme/api/workflow-lint");
    expect(JSON.parse(init.body as string)).toEqual({ open_pr: true, token: undefined });
  });

  it("GET/PUTs the dependabot-triage setting and POSTs the run under the org path", async () => {
    stubOkJson({ enabled: false, mode: "approve_only", merge_method: "squash" });
    await api.dependabotTriage.getRepo("acme", "acme", "api");
    const [getUrl, getInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(getUrl).toContain("/orgs/acme/repos/acme/api/automation/dependabot-triage");
    expect(getInit.method).toBeUndefined();

    stubOkJson({ enabled: true, mode: "approve_only", merge_method: "squash" });
    await api.dependabotTriage.setRepo("acme", "acme", "api", { enabled: true, mode: "approve_only" });
    const [settingUrl, settingInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(settingUrl).toContain("/orgs/acme/repos/acme/api/automation/dependabot-triage");
    expect(settingInit.method).toBe("PUT");

    stubJobResult({ decisions: [] });
    await settleJob(() => api.dependabotTriage.run("acme", { repos: ["acme/api"], dry_run: true }, ""));
    const [runUrl, runInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(runUrl).toContain("/orgs/acme/dependabot-triage");
    expect(JSON.parse(runInit.body as string)).toEqual({ repos: ["acme/api"], dry_run: true, token: undefined });
  });

  it("GET/PUTs the org's hygiene-scoring setting, sending null to clear the override", async () => {
    stubOkJson({ enabled: null, effective: false, instance_default: false });
    await api.orgs.hygieneScoring("acme");
    const [getUrl, getInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(getUrl).toContain("/orgs/acme/hygiene-scoring");
    expect(getInit.method).toBeUndefined();

    stubOkJson({ enabled: null, effective: false, instance_default: false });
    await api.orgs.setHygieneScoring("acme", null);
    const [putUrl, putInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(putUrl).toContain("/orgs/acme/hygiene-scoring");
    expect(putInit.method).toBe("PUT");
    expect(JSON.parse(putInit.body as string)).toEqual({ enabled: null });
  });

  it("GETs one org's jobs with only the paging params that were given", async () => {
    stubOkJson([]);
    await api.jobs.listForOrg("acme");
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toMatch(/\/orgs\/acme\/jobs$/);

    stubOkJson([]);
    await api.jobs.listForOrg("acme", { before_id: 40, limit: 50 });
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toMatch(/\/orgs\/acme\/jobs\?before_id=40&limit=50$/);
  });

  it("GETs one org's audit log, dropping empty and undefined filters", async () => {
    stubOkJson([]);
    await api.audit.listForOrg("acme");
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toMatch(/\/orgs\/acme\/audit$/);

    stubOkJson([]);
    await api.audit.listForOrg("acme", { action_prefix: "token.", actor: "", target: undefined, before_id: 9, limit: 100 });
    const url = (fetch as ReturnType<typeof vi.fn>).mock.calls[0][0] as string;
    expect(url).toContain("/orgs/acme/audit?");
    expect(url).toContain("action_prefix=token.");
    expect(url).toContain("before_id=9");
    expect(url).not.toContain("actor=");
    expect(url).not.toContain("target=");
  });

  it("GETs the notification feed and POSTs mark-read, sending up_to only when given", async () => {
    stubOkJson({ org: "acme", items: [], unread_count: 0, last_read_at: null });
    await api.notifications.feed("acme");
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain("/orgs/acme/notifications");

    stubOkJson(null);
    await api.notifications.markRead("acme");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("/orgs/acme/notifications/read");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({});

    stubOkJson(null);
    await api.notifications.markRead("acme", "2026-01-01T00:00:00Z");
    expect(JSON.parse((fetch as ReturnType<typeof vi.fn>).mock.calls[0][1].body as string)).toEqual({ up_to: "2026-01-01T00:00:00Z" });
  });

  it("GET/PUTs the org's scheduled-scans setting and GETs the scan changes", async () => {
    stubOkJson({ enabled: null, effective: false, cadence: null, instance_cadence: "off" });
    await api.orgs.scheduledScans("acme");
    const [getUrl, getInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(getUrl).toContain("/orgs/acme/scheduled-scans");
    expect(getInit.method).toBeUndefined();

    stubOkJson({ enabled: true, effective: true, cadence: "weekly", instance_cadence: "off" });
    await api.orgs.setScheduledScans("acme", true);
    const [putUrl, putInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(putUrl).toContain("/orgs/acme/scheduled-scans");
    expect(putInit.method).toBe("PUT");
    expect(JSON.parse(putInit.body as string)).toEqual({ enabled: true });

    stubOkJson({ org: "acme", has_previous: false, comparable: true, changes: [] });
    await api.analytics.changes("acme");
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain("/orgs/acme/analytics/changes");
  });

  it("GET/PUTs the org's digest setting and previews or test-sends it", async () => {
    const settings = {
      enabled: null, effective: true, cadence: "weekly", instance_cadence: "weekly",
      recipients: null, resolved_recipients: [], available_recipients: [], smtp_configured: true,
    };
    stubOkJson(settings);
    await api.orgs.digest("acme");
    const [getUrl, getInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(getUrl).toContain("/orgs/acme/digest");
    expect(getInit.method).toBeUndefined();

    stubOkJson(settings);
    await api.orgs.setDigest("acme", { enabled: false, recipients: ["a@acme.com"] });
    const [putUrl, putInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(putUrl).toContain("/orgs/acme/digest");
    expect(putInit.method).toBe("PUT");
    expect(JSON.parse(putInit.body as string)).toEqual({ enabled: false, recipients: ["a@acme.com"] });

    stubOkJson({ subject: "s", body: "b", empty: false });
    await api.orgs.digestPreview("acme");
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain("/orgs/acme/digest/preview");

    stubOkJson({ sent_to: "a@acme.com" });
    await api.orgs.sendTestDigest("acme");
    const [testUrl, testInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(testUrl).toContain("/orgs/acme/digest/test");
    expect(testInit.method).toBe("POST");
  });

  it("GET/PUTs the org's automation schedules and a repo's PR-nudge opt-in", async () => {
    stubOkJson({ pr_nudges: {}, dependabot_triage: {}, pr_nudge_repos: [], triage_repos: [] });
    await api.orgs.automationSchedules("acme");
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain("/orgs/acme/automation-schedules");

    stubOkJson({ pr_nudges: {}, dependabot_triage: {}, pr_nudge_repos: [], triage_repos: [] });
    await api.orgs.setAutomationSchedules("acme", { dependabot_triage: true });
    const [putUrl, putInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(putUrl).toContain("/orgs/acme/automation-schedules");
    expect(putInit.method).toBe("PUT");
    expect(JSON.parse(putInit.body as string)).toEqual({ dependabot_triage: true });

    stubOkJson({ enabled: true });
    await api.orgs.setPrNudgeRepo("acme", "acme", "web", true);
    const [repoUrl, repoInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(repoUrl).toContain("/orgs/acme/repos/acme/web/automation/pr-nudge");
    expect(JSON.parse(repoInit.body as string)).toEqual({ enabled: true });
  });

  it("asks for the stale-cache preview with the idle-days threshold", async () => {
    stubOkJson({ count: 0, bytes: 0, capped: false });
    await api.orgs.previewStaleCache("acme", "acme", "web", 14);
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain(
      "/orgs/acme/repos/acme/web/automation/stale-cache-clear/preview?idle_days=14",
    );
  });

  it("GET/PUTs the org's badge setting", async () => {
    stubOkJson({ enabled: false });
    await api.orgs.badge("acme");
    const [getUrl, getInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(getUrl).toContain("/orgs/acme/badge");
    expect(getInit.method).toBeUndefined();

    stubOkJson({ enabled: true });
    await api.orgs.setBadge("acme", true);
    const [putUrl, putInit] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(putUrl).toContain("/orgs/acme/badge");
    expect(putInit.method).toBe("PUT");
    expect(JSON.parse(putInit.body as string)).toEqual({ enabled: true });
  });

  it("builds the analytics.exportHistory URL with only owner when no window is given", async () => {
    stubOkJson({ truncated: false, row_count: 0, entries: [] });
    await api.analytics.exportHistory("acme corp");
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("/me/analytics/export?owner=acme+corp");
    expect(url).not.toContain("since=");
    expect(url).not.toContain("until=");
  });

  it("adds since/until to the analytics.exportHistory URL when provided", async () => {
    stubOkJson({ truncated: false, row_count: 0, entries: [] });
    await api.analytics.exportHistory("acme", "2026-01-01", "2026-03-31");
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toContain("owner=acme");
    expect(url).toContain("since=2026-01-01");
    expect(url).toContain("until=2026-03-31");
  });
});

describe("parseJobProgress", () => {
  it("reads done/total and treats anything else as no progress", () => {
    expect(parseJobProgress('{"progress":{"done":2,"total":5}}')).toEqual({ done: 2, total: 5 })
    expect(parseJobProgress("GitHub returned 403")).toBeNull()
    expect(parseJobProgress("{}")).toBeNull()
    expect(parseJobProgress(null)).toBeNull()
  })

  it("keeps a scan's unit and label, and drops anything it does not know", () => {
    expect(parseJobProgress('{"progress":{"done":1,"total":9,"unit":"checks","label":"Org MFA"}}')).toEqual({
      done: 1, total: 9, unit: "checks", label: "Org MFA",
    })
    expect(parseJobProgress('{"progress":{"done":1,"total":9,"unit":"bananas","label":7}}')).toEqual({ done: 1, total: 9 })
  })

  it("describes progress in the unit the job counts, repos by default", () => {
    expect(describeProgress({ done: 120, total: 340 })).toBe("120 of 340 repos")
    expect(describeProgress({ done: 3, total: 12, unit: "checks" })).toBe("3 of 12 checks")
  })
})

describe("api.analytics value normalization", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("normalizes the Dependabot check's raw counts into a severity_counts value", async () => {
    stubJobResult({
      owner: "acme",
      score: 50,
      total_checks: 1,
      failed_checks: 1,
      repo_count: 1,
      checks: [
        {
          id: "repository_dependabot_alerts_clear",
          title: "No open critical/high Dependabot alerts",
          severity: "high",
          remediation: "n/a",
          status: "fail",
          value: { critical: 2, high: 1, medium: 0, low: 3 },
        },
      ],
    });
    const result = await runOverview("acme", "ghp_test");
    expect(result.checks[0].value).toEqual({ type: "severity_counts", critical: 2, high: 1, medium: 0, low: 3 });
  });

  it("normalizes the code-scanning check's raw shape into a ratio value", async () => {
    stubJobResult({
      owner: "acme",
      score: 50,
      total_checks: 1,
      failed_checks: 1,
      repo_count: 4,
      checks: [
        {
          id: "repository_code_scanning_alerts_clear",
          title: "No open code scanning alerts",
          severity: "medium",
          remediation: "n/a",
          status: "fail",
          value: { open: 3, repos_with_alerts: 1, total_repos: 4 },
        },
      ],
    });
    const result = await runOverview("acme", "ghp_test");
    expect(result.checks[0].value).toEqual({ type: "ratio", numerator: 3, denominator: 4 });
  });

  it("keeps an errored check's string explanation instead of coercing it", async () => {
    stubJobResult({
      owner: "acme",
      score: 0,
      total_checks: 1,
      failed_checks: 1,
      repo_count: 0,
      checks: [
        {
          id: "organization_members_mfa_required",
          title: "MFA",
          severity: "high",
          remediation: "n/a",
          status: "error",
          value: "Check failed: could not fetch repository list",
        },
      ],
    });
    const result = await runOverview("acme", "ghp_test");
    expect(result.checks[0].value).toEqual({ type: "text", text: "Check failed: could not fetch repository list" });
  });

  it("normalizes the force-push check's raw shape into a ratio value", async () => {
    stubJobResult({
      owner: "acme",
      score: 50,
      total_checks: 1,
      failed_checks: 1,
      repo_count: 2,
      checks: [
        {
          id: "repository_default_branch_no_force_push",
          title: "Default branch disallows force pushes",
          severity: "high",
          remediation: "n/a",
          status: "fail",
          value: { repos_checked: 2, force_push_allowed: 1 },
        },
      ],
    });
    const result = await runOverview("acme", "ghp_test");
    expect(result.checks[0].value).toEqual({ type: "ratio", numerator: 1, denominator: 2 });
  });

  it("normalizes a hygiene check's checked/missing counts into a ratio value", async () => {
    stubJobResult({
      owner: "acme",
      score: 100,
      total_checks: 1,
      failed_checks: 0,
      repo_count: 10,
      checks: [
        {
          id: "repository_has_codeowners",
          title: "CODEOWNERS present",
          severity: "low",
          remediation: "n/a",
          status: "pass",
          informational: true,
          value: { checked: 10, missing: 4 },
        },
      ],
    });
    const result = await runOverview("acme", "ghp_test");
    expect(result.checks[0].value).toEqual({ type: "ratio", numerator: 6, denominator: 10 });
  });

  it("carries a check's unknown repo count through the ratio value", async () => {
    stubJobResult({
      owner: "acme", score: 100, total_checks: 1, failed_checks: 1, repo_count: 3,
      checks: [{
        id: "repository_secret_scanning_enabled", title: "Secret scanning", severity: "high",
        remediation: "n/a", status: "error", value: { enabled: 2, total: 2, unknown: 1 },
      }],
    });
    const result = await runOverview("acme", "ghp_test");
    expect(result.checks[0].value).toEqual({ type: "ratio", numerator: 2, denominator: 2, unknown: 1 });
  });

  it("carries the unknown repo count of a branch-protection value too (#1275)", async () => {
    stubJobResult({
      owner: "acme", score: 50, total_checks: 1, failed_checks: 1, repo_count: 4,
      checks: [{
        id: "repository_default_branch_protection_enabled", title: "Branch protection", severity: "high",
        remediation: "n/a", status: "fail", value: { checked: 4, protected: 2, unknown: 1, repos: ["api"] },
      }],
    });
    const result = await runOverview("acme", "ghp_test");
    expect(result.checks[0].value).toEqual({ type: "ratio", numerator: 2, denominator: 4, unknown: 1, repos: ["api"] });
  });

  it("carries the repos a check names through its ratio value, and omits them when there are none (#832)", async () => {
    stubJobResult({
      owner: "acme", score: 50, total_checks: 2, failed_checks: 1, repo_count: 4,
      checks: [
        {
          id: "repository_default_branch_protection_enabled", title: "Branch protection", severity: "high",
          remediation: "n/a", status: "fail", value: { checked: 4, protected: 2, unknown: 0, repos: ["api", "web"] },
        },
        {
          id: "repository_secret_scanning_enabled", title: "Secret scanning", severity: "high",
          remediation: "n/a", status: "pass", value: { enabled: 4, total: 4 },
        },
      ],
    });
    const result = await runOverview("acme", "ghp_test");
    expect(result.checks[0].value).toEqual({ type: "ratio", numerator: 2, denominator: 4, repos: ["api", "web"] });
    expect(result.checks[1].value).toEqual({ type: "ratio", numerator: 4, denominator: 4 });
  });

  it("GETs /me/analytics/cockpit/{owner} with no body and no token header when omitted", async () => {
    stubOkJson({
      repo_count: 1, member_count: 2, latest_score: 90, score_trend: [90],
      recent_events: [], open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [],
      total_cache_size_bytes: 0, cache_job_success_rate: 0,
    });
    await api.analytics.cockpit("acme");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/analytics/cockpit/acme");
    expect(init.method).toBeUndefined();
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBeUndefined();
  });

  it("sends the token as an X-GitHub-Token header when supplied", async () => {
    stubOkJson({
      repo_count: 1, member_count: 2, latest_score: 90, score_trend: [90],
      recent_events: [], open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [],
      total_cache_size_bytes: 0, cache_job_success_rate: 0,
    });
    await api.analytics.cockpit("acme", "ghp_test");
    const [, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
  });

  it("GETs /me/github/my-view?owner=... with an X-GitHub-Token header when supplied", async () => {
    stubOkJson({ my_open_prs: [], review_requests: [], assigned_issues: [] });
    const result = await api.analytics.myView("acme", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/github/my-view?owner=acme");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual({ my_open_prs: [], review_requests: [], assigned_issues: [] });
  });

  it("GETs /me/github/my-prs?owner=...&page=...&per_page=... with an X-GitHub-Token header when supplied", async () => {
    stubOkJson({ items: [], total_count: 0, page: 2, per_page: 10 });
    const result = await api.analytics.myPrs("acme", 2, 10, "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/github/my-prs?owner=acme&page=2&per_page=10");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual({ items: [], total_count: 0, page: 2, per_page: 10 });
  });

  it("GETs /me/github/my-reviews?owner=...&page=...&per_page=... with an X-GitHub-Token header when supplied", async () => {
    stubOkJson({ items: [], total_count: 0, page: 1, per_page: 25 });
    const result = await api.analytics.myReviews("acme", 1, 25, "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/github/my-reviews?owner=acme&page=1&per_page=25");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual({ items: [], total_count: 0, page: 1, per_page: 25 });
  });

  it("GETs /me/github/my-issues?owner=...&page=...&per_page=... with an X-GitHub-Token header when supplied", async () => {
    stubOkJson({ items: [], total_count: 0, page: 1, per_page: 25 });
    const result = await api.analytics.myIssues("acme", 1, 25, "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/github/my-issues?owner=acme&page=1&per_page=25");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual({ items: [], total_count: 0, page: 1, per_page: 25 });
  });

  it("GETs /me/analytics/history?owner=... and returns the raw scan history", async () => {
    stubOkJson([{ id: 1, owner: "acme", score: 80, total_checks: 3, failed_checks: 0, created_at: "2026-07-17T00:00:00Z" }]);
    const result = await api.analytics.history("acme");
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/analytics/history?owner=acme");
    expect(result).toEqual([
      { id: 1, owner: "acme", score: 80, total_checks: 3, failed_checks: 0, created_at: "2026-07-17T00:00:00Z" },
    ]);
  });
});

describe("api.security", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("GETs /me/analytics/security-matrix/{owner} with an X-GitHub-Token header when supplied", async () => {
    const body = { owner: "acme", repos: [], summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } } };
    stubOkJson(body);
    const result = await api.security.matrix("acme", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/analytics/security-matrix/acme");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual(body);
  });

  it("GETs one repo's row at /me/analytics/security-matrix/{owner}/{repo}", async () => {
    const body = { repo: "demo" };
    stubOkJson(body);
    const result = await api.security.repoRow("acme", "demo", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/analytics/security-matrix/acme/demo");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual(body);

    stubOkJson(body);
    await api.security.repoRow("a b", "c/d");
    const [url2, init2] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url2)).toContain("/me/analytics/security-matrix/a%20b/c%2Fd");
    expect((init2.headers as Record<string, string>)["X-GitHub-Token"]).toBeUndefined();
  });

  it("GETs /me/repos/{owner}/{repo}/secret-scanning with no token header when omitted", async () => {
    const body = { repository: "acme/demo", alerts: [] };
    stubOkJson(body);
    const result = await api.security.secretScanning("acme", "demo");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/demo/secret-scanning");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBeUndefined();
    expect(result).toEqual(body);
  });

  it("POSTs /me/repos/{owner}/{repo}/issues with the title/body and token (#286)", async () => {
    stubOkJson({ number: 3, html_url: "https://github.com/acme/.github/issues/3" });
    const result = await api.issues.create(
      "acme",
      ".github",
      { title: "MFA off", body: "turn it on" },
      "ghp_admin",
    );
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/.github/issues");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      title: "MFA off",
      body: "turn it on",
      token: "ghp_admin",
    });
    expect(result).toEqual({ number: 3, html_url: "https://github.com/acme/.github/issues/3" });
  });

  it("omits the token from the issues.create body when none is supplied", async () => {
    stubOkJson({ number: 1, html_url: "u" });
    await api.issues.create("acme", ".github", { title: "x", body: "" });
    const [, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse(init.body as string).token).toBeUndefined();
  });
});

describe("api.analytics.actionsUsage (#294)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("GETs /orgs/{org}/usage/actions with an X-GitHub-Token header when supplied", async () => {
    const body = {
      total_minutes_used: 10,
      included_minutes_used: 10,
      paid_minutes_used: 0,
      minutes_used_breakdown: {},
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
    const result = await api.analytics.actionsUsage("acme", "ghp_admin");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/orgs/acme/usage/actions");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_admin");
    expect(result).toEqual(body);
  });
});

describe("api.repos", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("POSTs to /me/repos/{owner} (works for personal accounts too) with token: undefined when the token field is empty", async () => {
    stubOkJson({ org: "acme", total: 0, repos: [] });
    const result = await api.repos.list("acme", "");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme");
    expect(String(url)).not.toContain("/orgs/");
    expect(JSON.parse(init.body as string)).toEqual({ token: undefined });
    expect(result).toEqual({ org: "acme", total: 0, repos: [] });
  });

  it("POSTs to /me/repos/{owner}/{repo}/stats", async () => {
    stubOkJson({ repository: "acme/demo", commit_activity: [], participation: {}, contributors: [] });
    await api.repos.stats("acme", "demo", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/demo/stats");
    expect(JSON.parse(init.body as string)).toEqual({ token: "ghp_test" });
  });

  it("POSTs to /me/repos/{owner}/{repo}/pulls", async () => {
    stubOkJson({ repository: "acme/demo", total: 0, pulls: [] });
    await api.repos.pulls("acme", "demo", "");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/demo/pulls");
    expect(JSON.parse(init.body as string)).toEqual({ token: undefined });
  });

  it("POSTs to /me/repos/{owner}/{repo}/security", async () => {
    stubOkJson({ repository: "acme/demo", branch_protection: "protected", secret_scanning: "enabled" });
    await api.repos.security("acme", "demo", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/demo/security");
    expect(JSON.parse(init.body as string)).toEqual({ token: "ghp_test" });
  });

  it("POSTs to /me/repos/{owner}/{repo}/flow-metrics", async () => {
    stubOkJson({ repository: "acme/demo" });
    await api.repos.flowMetrics("acme", "demo", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/demo/flow-metrics");
    expect(JSON.parse(init.body as string)).toEqual({ token: "ghp_test" });
  });
});

describe("api.audit", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("sends no query string when no filter is given", async () => {
    stubOkJson([]);
    await api.audit.list();
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(new URL(String(url)).search).toBe("");
  });

  it("passes every filter, the cursor and the limit through as query params, dropping blanks", async () => {
    stubOkJson([]);
    await api.audit.list({
      action: "cache.clear",
      actor: "a@b.c",
      target: "acme",
      since: "2026-03-01T00:00:00Z",
      until: "2026-03-02T00:00:00Z",
      before_id: 42,
      limit: 200,
    });
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    const p = new URL(String(url)).searchParams;
    expect(Object.fromEntries(p)).toEqual({
      action: "cache.clear",
      actor: "a@b.c",
      target: "acme",
      since: "2026-03-01T00:00:00Z",
      until: "2026-03-02T00:00:00Z",
      before_id: "42",
      limit: "200",
    });

    await api.audit.list({ action: "", actor: undefined });
    const [url2] = (fetch as ReturnType<typeof vi.fn>).mock.calls[1];
    expect(new URL(String(url2)).search).toBe("");
  });
});

describe("api.collab", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("GETs /github/orgs/{org}/members with the role query param and an X-GitHub-Token header when supplied", async () => {
    stubOkJson({ org: "acme", members: [], two_factor_overlay_available: true });
    await api.collab.members("acme", "admin", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/github/orgs/acme/members?role=admin");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
  });

  it("GETs /github/orgs/{org}/outside_collaborators with no token header when omitted", async () => {
    stubOkJson({ org: "acme", collaborators: [], repos_scanned: 0, repos_total: 0 });
    await api.collab.outsideCollaborators("acme");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/github/orgs/acme/outside_collaborators");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBeUndefined();
  });

  it("GETs /github/orgs/{org}/invitations", async () => {
    stubOkJson({ org: "acme", invitations: [] });
    const result = await api.collab.invitations("acme", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/github/orgs/acme/invitations");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual({ org: "acme", invitations: [] });
  });

  it("GETs /github/orgs/{org}/members/{username}/membership", async () => {
    stubOkJson({ state: "active", role: "member" });
    const result = await api.collab.membership("acme", "alice", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/github/orgs/acme/members/alice/membership");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual({ state: "active", role: "member" });
  });

  it("GETs /github/orgs/{org}/permission-audit with an X-GitHub-Token header when supplied", async () => {
    const body = {
      generated_at: "2026-07-20T00:00:00Z",
      repos_scanned: 1,
      repos_total: 1,
      repos: [],
      risk_summary: { outside_with_write_or_admin: 0, members_with_admin: 0, total_outside_collaborators: 0 },
    };
    stubOkJson(body);
    const result = await api.collab.permissionAudit("acme", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/github/orgs/acme/permission-audit");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual(body);
  });

  it("GETs /github/orgs/{org}/inactive-members with a default days window and no token header when omitted", async () => {
    stubOkJson({ org: "acme", inactive_members: [], sampled_repos: [] });
    await api.collab.inactiveMembers("acme");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/github/orgs/acme/inactive-members?days=30");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBeUndefined();
  });

  it("GETs /github/orgs/{org}/inactive-members with a custom days window", async () => {
    stubOkJson({ org: "acme", inactive_members: [], sampled_repos: [] });
    await api.collab.inactiveMembers("acme", 60, "ghp_test");
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("days=60");
  });
});

describe("api.automation", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("GETs /me/repos/{owner}/{repo}/workflows with an X-GitHub-Token header when supplied", async () => {
    stubOkJson({ repository: "acme/demo", workflows: [] });
    const result = await api.automation.workflows("acme", "demo", "ghp_test");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/demo/workflows");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBe("ghp_test");
    expect(result).toEqual({ repository: "acme/demo", workflows: [] });
  });

  it("GETs /me/repos/{owner}/{repo}/actions/runs with a default per_page of 10 and no token header when omitted", async () => {
    stubOkJson({ repository: "acme/demo", runs: [] });
    const result = await api.automation.runs("acme", "demo");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/demo/actions/runs?per_page=10");
    expect((init.headers as Record<string, string>)["X-GitHub-Token"]).toBeUndefined();
    expect(result).toEqual({ repository: "acme/demo", runs: [] });
  });

  it("GETs /me/repos/{owner}/{repo}/actions/runs with a custom per_page", async () => {
    stubOkJson({ repository: "acme/demo", runs: [] });
    await api.automation.runs("acme", "demo", "ghp_test", 25);
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("per_page=25");
  });

  it("POSTs to /me/repos/{owner}/{repo}/workflows/{id}/dispatch with token: undefined when empty", async () => {
    stubOkJson({ dispatched: true, message: "Workflow dispatched." });
    const result = await api.automation.dispatch("acme", "demo", 1, { token: "", ref: "main" });
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/demo/workflows/1/dispatch");
    expect(JSON.parse(init.body as string)).toEqual({ token: undefined, ref: "main" });
    expect(result).toEqual({ dispatched: true, message: "Workflow dispatched." });
  });

  it("POSTs to /me/repos/{owner}/{repo}/workflows/dispatch-all with token: undefined when empty", async () => {
    stubOkJson({ ref: "main", results: [], dispatched_count: 0, skipped_count: 0, failed_count: 0 });
    await api.automation.dispatchAll("acme", "demo", { token: "", ref: "main" });
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/repos/acme/demo/workflows/dispatch-all");
    expect(JSON.parse(init.body as string)).toEqual({ token: undefined, ref: "main" });
  });
});

describe("api.security.remediate (issue #287)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("POSTs to the check remediation path with token: undefined when empty", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify({ check_id: "x", repo: "api", remediated: true }), { status: 200 }))),
    );
    await api.security.remediate("acme corp", "api", "repository_secret_scanning_enabled", "");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain(
      "/me/repos/acme%20corp/api/security/checks/repository_secret_scanning_enabled/remediate",
    );
    expect((init as RequestInit).method).toBe("POST");
    // JSON.stringify drops the undefined token, so the wire body is an empty object.
    expect(JSON.parse((init as RequestInit).body as string)).toEqual({});
  });

  it("forwards a supplied token in the body", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify({ check_id: "x", repo: "api", remediated: true }), { status: 200 }))),
    );
    await api.security.remediate("acme", "api", "repository_dependabot_alerts_clear", "ghp_x");
    const [, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse((init as RequestInit).body as string)).toEqual({ token: "ghp_x" });
  });
});

describe("api.prNudges.sweep (issue #289)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("POSTs the org-scoped nudge path and forwards a supplied token", async () => {
    const body = { mode: "comment", stale_days: 3, results: [] };
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
    const result = await api.prNudges.sweep("acme", "acme", "api", "ghp_admin");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/orgs/acme/repos/acme/api/pr-nudges");
    expect((init as RequestInit).method).toBe("POST");
    expect(JSON.parse((init as RequestInit).body as string)).toEqual({ token: "ghp_admin" });
    expect(result).toEqual(body);
  });

  it("asks for a dry run when previewing", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify({ mode: "comment", stale_days: 3, results: [] }), { status: 200 }))),
    );
    await api.prNudges.sweep("acme", "acme", "api", "t", true);
    const [, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse((init as RequestInit).body as string)).toEqual({ token: "t", dry_run: true });
  });

  it("omits the token when none is supplied", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify({ mode: "off", stale_days: 3, results: [] }), { status: 200 }))),
    );
    await api.prNudges.sweep("acme", "acme", "api");
    const [, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse((init as RequestInit).body as string)).toEqual({});
  });
});

describe("api.github", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("POSTs to /github/orgs/{org}/failed-runs with token: undefined and a default limit", async () => {
    stubOkJson({ org: "acme", failed_runs: [] });
    const result = await api.github.failedRuns("acme", "");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/github/orgs/acme/failed-runs");
    expect(JSON.parse(init.body as string)).toEqual({ token: undefined, limit: 20 });
    expect(result).toEqual({ org: "acme", failed_runs: [] });
  });

  it("POSTs to /github/orgs/{org}/release-timeline with a custom days window", async () => {
    stubOkJson({ org: "acme", releases: [] });
    await api.github.releaseTimeline("acme", "ghp_test", 30);
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/github/orgs/acme/release-timeline");
    expect(JSON.parse(init.body as string)).toEqual({ token: "ghp_test", days: 30 });
  });
});

describe("installations.lookup / installations.sync", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("GETs /me/pending-installations (#1014)", async () => {
    stubOkJson([{ installation_id: 501, account_login: "acme", created_at: "2026-11-15T00:00:00Z", role: "approver" }]);
    const result = await api.installations.pending();
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toMatch(/\/me\/pending-installations$/);
    expect(result[0]).toMatchObject({ installation_id: 501, role: "approver" });
  });

  it("GETs /me/installations/lookup/{id}", async () => {
    stubOkJson({ account_login: "shabnam", account_type: "User" });
    const result = await api.installations.lookup(42);
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/installations/lookup/42");
    expect(result).toEqual({ account_login: "shabnam", account_type: "User" });
  });

  it("POSTs to /me/installations/sync for scope: me", async () => {
    stubOkJson({ synced: true, token_ref: "tok_x" });
    await api.installations.sync(
      { scope: "me" },
      { account_login: "shabnam", account_type: "User", installation_id: 42 },
    );
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/installations/sync");
    expect(JSON.parse(init.body as string)).toEqual({
      account_login: "shabnam",
      account_type: "User",
      installation_id: 42,
    });
  });

  it("POSTs to /orgs/{orgLogin}/installations/sync for scope: org", async () => {
    stubOkJson({ synced: true, token_ref: "tok_y" });
    await api.installations.sync(
      { scope: "org", orgLogin: "acme" },
      { account_login: "acme", account_type: "Organization", installation_id: 7 },
    );
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/orgs/acme/installations/sync");
  });

  it("DELETEs /me/installations/{id} for scope: me", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(null, { status: 204 }))));
    await api.installations.remove({ scope: "me" }, 7);
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/installations/7");
    expect(init.method).toBe("DELETE");
  });

  it("DELETEs /orgs/{orgLogin}/installations/{id} for scope: org", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(null, { status: 204 }))));
    await api.installations.remove({ scope: "org", orgLogin: "acme" }, 42);
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/orgs/acme/installations/42");
    expect(init.method).toBe("DELETE");
  });
});

describe("installations.listForOrg", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("asks the API for each installation's repository selection when asked (#2370)", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("[]", { status: 200 }))));

    await api.installations.listForOrg("acme", true);

    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toMatch(/\/orgs\/acme\/installations\?selection=true$/);
  });
});

describe("installations.refreshPermissions", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("POSTs to /me/installations/{id}/refresh-permissions for scope: me", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("{}", { status: 200 }))));
    await api.installations.refreshPermissions({ scope: "me" }, 7);
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/me/installations/7/refresh-permissions");
    expect(init.method).toBe("POST");
  });

  it("POSTs to /orgs/{orgLogin}/installations/{id}/refresh-permissions for scope: org", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("{}", { status: 200 }))));
    await api.installations.refreshPermissions({ scope: "org", orgLogin: "acme" }, 42);
    const [url] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/orgs/acme/installations/42/refresh-permissions");
  });
});

describe("api.security.dependabotBurndown", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("GETs the org burndown with the default and an explicit window", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("{}", { status: 200 }))));
    await api.security.dependabotBurndown("ac me");
    await api.security.dependabotBurndown("acme", 90);
    const calls = (fetch as ReturnType<typeof vi.fn>).mock.calls;
    expect(String(calls[0][0])).toContain("/orgs/ac%20me/security/dependabot-burndown?days=30&kind=dependabot");
    expect(String(calls[1][0])).toContain("/orgs/acme/security/dependabot-burndown?days=90&kind=dependabot");
  });

  it("passes the alert kind", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("{}", { status: 200 }))));
    await api.security.dependabotBurndown("acme", 30, "code_scanning");
    expect(String((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0])).toContain("days=30&kind=code_scanning");
  });
});

describe("api.auth email verification (issue #217)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("POSTs the token and the new password to /auth/verify-email", async () => {
    stubOkJson({ ok: true });
    const result = await api.auth.verifyEmail("a-token", "a-long-password");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/auth/verify-email");
    expect(JSON.parse(init.body as string)).toEqual({ token: "a-token", password: "a-long-password" });
    expect(result).toEqual({ ok: true });
  });

  it("POSTs with no body to /auth/resend-verification", async () => {
    stubOkJson({ ok: true, already_verified: false });
    const result = await api.auth.resendVerification();
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/auth/resend-verification");
    expect(JSON.parse(init.body as string)).toEqual({});
    expect(result).toEqual({ ok: true, already_verified: false });
  });
});

describe("api.github.events window (#1286)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("sends since/until only when a window is given", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(JSON.stringify({ org: "acme", events: [] }), { status: 200 }))));
    await api.github.events("acme", "");
    expect(JSON.parse((fetch as ReturnType<typeof vi.fn>).mock.calls[0][1].body as string)).toEqual({ per_page: 30 });
    await api.github.events("acme", "", 100, { since: "2026-11-08", until: "2026-11-14" });
    expect(JSON.parse((fetch as ReturnType<typeof vi.fn>).mock.calls[1][1].body as string)).toEqual({
      per_page: 100,
      since: "2026-11-08",
      until: "2026-11-14",
    });
  });
});

describe("api.notifications snoozes (#1289)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("puts the target in the body and encodes it when cancelling", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response(JSON.stringify({}), { status: 200 })));
    vi.stubGlobal("fetch", fetchMock);
    await api.notifications.snooze("ac me", "repo", "acme/api", 7);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("/orgs/ac%20me/notifications/snoozes");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({ scope: "repo", target: "acme/api", days: 7 });
    fetchMock.mockImplementation(() => Promise.resolve(new Response(null, { status: 204 })));
    await api.notifications.cancelSnooze("acme", "repo", "acme/api");
    const [delUrl, delInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit];
    expect(delUrl).toContain("/notifications/snoozes?scope=repo&target=acme%2Fapi");
    expect(delInit.method).toBe("DELETE");
  });
});

describe("api.invitations (bulk / regenerate / resend)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOkJson(body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))),
    );
  }

  it("POSTs the addresses to /orgs/{org}/invitations/bulk", async () => {
    stubOkJson({ results: [] });
    const result = await api.invitations.createMany("ac me", ["a@x.com", "b@x.com"]);
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(url)).toContain("/orgs/ac%20me/invitations/bulk");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({ emails: ["a@x.com", "b@x.com"] });
    expect(result).toEqual({ results: [] });
  });

  it("sends a role only when it is not the default member (#1417)", async () => {
    stubOkJson({ invitation: {}, invite_link: "x" });
    await api.invitations.create("acme", "a@x.com", false, "admin");
    expect(JSON.parse((fetch as ReturnType<typeof vi.fn>).mock.calls[0][1].body as string)).toEqual({ email: "a@x.com", role: "admin" });
    stubOkJson({ results: [] });
    await api.invitations.createMany("acme", ["a@x.com"], false, "admin");
    expect(JSON.parse((fetch as ReturnType<typeof vi.fn>).mock.calls[0][1].body as string)).toEqual({ emails: ["a@x.com"], role: "admin" });
    stubOkJson({ invitation: {}, invite_link: "x" });
    await api.invitations.create("acme", "a@x.com");
    expect(JSON.parse((fetch as ReturnType<typeof vi.fn>).mock.calls[0][1].body as string)).toEqual({ email: "a@x.com" });
  });

  it("asks the server to email the link only when told to (#953)", async () => {
    stubOkJson({ results: [] });
    await api.invitations.createMany("acme", ["a@x.com"], true);
    const bulk = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse(bulk[1].body as string)).toEqual({ emails: ["a@x.com"], send_email: true });
    stubOkJson({ invitation: {}, invite_link: "x" });
    await api.invitations.create("acme", "a@x.com", true);
    const sent = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse(sent[1].body as string)).toEqual({ email: "a@x.com", send_email: true });

    stubOkJson({ invitation: {}, invite_link: "x" });
    await api.invitations.create("acme", "a@x.com");
    const plain = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(plain[0])).toContain("/orgs/acme/invitations");
    expect(JSON.parse(plain[1].body as string)).toEqual({ email: "a@x.com" });
  });

  it("POSTs to the regenerate and resend routes of one invitation", async () => {
    stubOkJson({});
    await api.invitations.regenerate("acme", 7);
    await api.invitations.resend("acme", 7);
    const calls = (fetch as ReturnType<typeof vi.fn>).mock.calls;
    expect(String(calls[0][0])).toContain("/orgs/acme/invitations/7/regenerate");
    expect(String(calls[1][0])).toContain("/orgs/acme/invitations/7/resend");
    expect(calls.map((c) => c[1].method)).toEqual(["POST", "POST"]);
  });
});

describe("analytics.history", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubStatus(status: number, body: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status }))),
    );
  }

  it("treats the API's 403 (no scans or installation for this owner) as an empty history", async () => {
    stubStatus(403, { detail: "You don't have access to this owner's scan history" });

    await expect(api.analytics.history("never-scanned")).resolves.toEqual([]);
  });

  it("still rejects, with the API's message, on other failures", async () => {
    stubStatus(500, { detail: "database unavailable" });

    await expect(api.analytics.history("acme")).rejects.toThrow("database unavailable");
  });

  it("returns the rows on success", async () => {
    const rows = [{ id: 1, owner: "acme", score: 70, total_checks: 2, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" }];
    stubStatus(200, rows);

    await expect(api.analytics.history("acme")).resolves.toEqual(rows);
  });
});

describe("errorDetail", () => {
  it("passes a string detail through", () => {
    expect(errorDetail({ detail: "Not found" }, "fb")).toBe("Not found");
  });

  it("joins the msg of each FastAPI 422 validation entry", () => {
    const json = { detail: [{ loc: ["body", "email"], msg: "value is not a valid email address", type: "value_error" }, { loc: ["body", "label"], msg: "too long", type: "string_too_long" }] };
    expect(errorDetail(json, "fb")).toBe("value is not a valid email address; too long");
  });

  it("falls back when detail is missing, empty or unusable", () => {
    expect(errorDetail(null, "fb")).toBe("fb");
    expect(errorDetail({}, "fb")).toBe("fb");
    expect(errorDetail({ detail: [] }, "fb")).toBe("fb");
    expect(errorDetail({ detail: [{}] }, "fb")).toBe("fb");
  });
});

describe("handleResponse 422", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("surfaces the validation message instead of [object Object]", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify({ detail: [{ loc: ["body", "email"], msg: "bad email", type: "value_error" }] }), { status: 422 }))),
    );
    await expect(api.tokens.delete("acme")).rejects.toThrow("bad email");
  });
});

describe("waivers, notification preferences and evidence endpoints", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  function stub(body: unknown, status = 200, headers: Record<string, string> = {}) {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        status === 204 ? new Response(null, { status }) : new Response(typeof body === "string" ? body : JSON.stringify(body), { status, headers }),
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
    return () => [String((fetchMock.mock.calls[0] as unknown[])[0]), (fetchMock.mock.calls[0] as unknown[])[1] as RequestInit] as const;
  }

  it("waivers list, create and revoke hit the org-scoped routes", async () => {
    const list = stub([]);
    await api.waivers.list("a/b");
    expect(list()[0]).toMatch(/\/orgs\/a%2Fb\/waivers$/);

    const create = stub({ id: 1 }, 201);
    const body = { check_id: "c", repos: null, reason: "r", owner: "o", expires_at: "2030-01-01T00:00:00Z" };
    await api.waivers.create("acme", body);
    const [url, init] = create();
    expect(url).toMatch(/\/orgs\/acme\/waivers$/);
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual(body);

    const revoke = stub(null, 204);
    await api.waivers.revoke("acme", 7);
    expect(revoke()[0]).toMatch(/\/orgs\/acme\/waivers\/7$/);
    expect(revoke()[1].method).toBe("DELETE");
  });

  it("waiver requests hit the org-scoped routes with the filter, body and note they are given (#1274)", async () => {
    const all = stub([])
    await api.waiverRequests.list("acme");
    expect(all()[0]).toMatch(/\/orgs\/acme\/waiver-requests$/);

    const pending = stub([])
    await api.waiverRequests.list("a/b", "pending");
    expect(pending()[0]).toMatch(/\/orgs\/a%2Fb\/waiver-requests\?status=pending$/);

    const create = stub({ id: 3 }, 201)
    const body = { check_id: "c", repos: ["r"], reason: "why", expires_at: "2030-01-01T00:00:00Z" }
    await api.waiverRequests.create("acme", body);
    expect(create()[0]).toMatch(/\/orgs\/acme\/waiver-requests$/);
    expect(create()[1].method).toBe("POST");
    expect(JSON.parse(String(create()[1].body))).toEqual(body);

    const approveDefault = stub({ id: 3 })
    await api.waiverRequests.approve("acme", 3);
    expect(approveDefault()[0]).toMatch(/\/orgs\/acme\/waiver-requests\/3\/approve$/);
    expect(JSON.parse(String(approveDefault()[1].body))).toEqual({});

    const approveAdjusted = stub({ id: 3 })
    await api.waiverRequests.approve("acme", 3, { owner: "platform", expires_at: "2030-02-01T00:00:00Z" });
    expect(JSON.parse(String(approveAdjusted()[1].body))).toEqual({ owner: "platform", expires_at: "2030-02-01T00:00:00Z" });

    const denyNote = stub({ id: 3 })
    await api.waiverRequests.deny("acme", 3, "not now");
    expect(denyNote()[0]).toMatch(/\/orgs\/acme\/waiver-requests\/3\/deny$/);
    expect(JSON.parse(String(denyNote()[1].body))).toEqual({ note: "not now" });

    const denyBare = stub({ id: 3 })
    await api.waiverRequests.deny("acme", 3);
    expect(JSON.parse(String(denyBare()[1].body))).toEqual({ note: null });

    const withdraw = stub(undefined, 204);
    await api.waiverRequests.withdraw("acme", 3);
    expect(withdraw()[0]).toMatch(/\/orgs\/acme\/waiver-requests\/3$/);
    expect(withdraw()[1].method).toBe("DELETE");
  });

  it("notification destinations use the org-scoped routes", async () => {
    const calls: Array<[string, RequestInit]> = []
    const run = async (fn: () => Promise<unknown>, body: unknown = {}, status = 200) => {
      const f = stub(body, status)
      await fn()
      calls.push([f()[0], f()[1]])
    }
    await run(() => api.notificationDestinations.list("a/b"), [])
    await run(() => api.notificationDestinations.create("acme", { kind: "slack", name: "n", url: "u", events: [], min_score_drop: 10 }), { id: 1 }, 201)
    await run(() => api.notificationDestinations.update("acme", 3, { enabled: false }), { id: 3 })
    await run(() => api.notificationDestinations.test("acme", 3), { ok: true, detail: "" })
    await run(() => api.notificationDestinations.remove("acme", 3), null, 204)
    await run(() => api.notificationDestinations.announceOpenAlerts("acme"), { announced: 0, truncated: false })
    await run(() => api.notificationDestinations.deliveries("acme", 3), [])
    await run(() => api.notificationDestinations.resendDelivery("acme", 3, 9), { ok: true, detail: "" })
    await run(() => api.orgs.scheduledScanStatus("acme"), { state: "off" })
    expect(calls.map(([u, i]) => `${i?.method ?? "GET"} ${u.replace(/^.*\/orgs\//, "")}`)).toEqual([
      "GET a%2Fb/notification-destinations",
      "POST acme/notification-destinations",
      "PATCH acme/notification-destinations/3",
      "POST acme/notification-destinations/3/test",
      "DELETE acme/notification-destinations/3",
      "POST acme/notification-destinations/announce-open-alerts",
      "GET acme/notification-destinations/3/deliveries",
      "POST acme/notification-destinations/3/deliveries/9/resend",
      "GET acme/scheduled-scans/status",
    ])
  })

  it("api tokens use the org-scoped routes and omit expires_in_days when the token never expires", async () => {
    const list = stub([])
    await api.apiTokens.list("a/b")
    expect(list()[0]).toMatch(/\/orgs\/a%2Fb\/api-tokens$/)

    const never = stub({ id: 1 }, 201)
    await api.apiTokens.create("acme", "ci")
    expect(JSON.parse(String(never()[1].body))).toEqual({ name: "ci" })

    const timed = stub({ id: 1 }, 201)
    await api.apiTokens.create("acme", "ci", 30)
    expect(JSON.parse(String(timed()[1].body))).toEqual({ name: "ci", expires_in_days: 30 })

    const revoke = stub(null, 204)
    await api.apiTokens.revoke("acme", 7)
    expect(revoke()[0]).toMatch(/\/orgs\/acme\/api-tokens\/7$/)
    expect(revoke()[1].method).toBe("DELETE")
  })

  it("the GitHub App setup routes post the manifest request and the one-time code", async () => {
    const status = stub({ source: "none" })
    await api.githubApp.status()
    expect(status()[0]).toMatch(/\/github-app$/)

    const manifest = stub({ post_url: "u", manifest: {}, state: "s" })
    await api.githubApp.manifest({ ui_origin: "http://localhost:3000", read_only: true })
    expect(manifest()[0]).toMatch(/\/github-app\/manifest$/)
    expect(JSON.parse(String(manifest()[1].body))).toEqual({ ui_origin: "http://localhost:3000", read_only: true })

    const convert = stub({ slug: "x", app_id: "1" })
    await api.githubApp.convert({ code: "c", state: "s" })
    expect(convert()[0]).toMatch(/\/github-app\/manifest\/preview$/)
    expect(JSON.parse(String(convert()[1].body))).toEqual({ code: "c", state: "s" })

    const confirm = stub({ slug: "x", app_id: "1" })
    await api.githubApp.confirm("sealed")
    expect(confirm()[0]).toMatch(/\/github-app\/manifest\/confirm$/)
    expect(JSON.parse(String(confirm()[1].body))).toEqual({ pending: "sealed" })

    const installations = stub([])
    await api.githubApp.installations()
    expect(installations()[0]).toMatch(/\/github-app\/installations$/)
  })

  it("the api-token revoke-on-leave policy is read and written per org", async () => {
    const read = stub({ revoke_on_creator_leave: false })
    await api.apiTokens.policy("a/b")
    expect(read()[0]).toMatch(/\/orgs\/a%2Fb\/api-token-policy$/)

    const write = stub({ revoke_on_creator_leave: true })
    await api.apiTokens.setPolicy("acme", true)
    expect(write()[0]).toMatch(/\/orgs\/acme\/api-token-policy$/)
    expect(write()[1].method).toBe("PUT")
    expect(JSON.parse(String(write()[1].body))).toEqual({ revoke_on_creator_leave: true })
  })

  it("notification preferences are read and replaced per org", async () => {
    const get = stub({ muted_kinds: [] });
    await api.notifications.preferences("acme");
    expect(get()[0]).toMatch(/\/orgs\/acme\/notifications\/preferences$/);

    const put = stub({ muted_kinds: ["score_drop"] });
    await api.notifications.setPreferences("acme", ["score_drop"]);
    const [url, init] = put();
    expect(url).toMatch(/\/orgs\/acme\/notifications\/preferences$/);
    expect(init.method).toBe("PUT");
    expect(JSON.parse(String(init.body))).toEqual({ muted_kinds: ["score_drop"] });
  });

  it("reads the profile with its linked GitHub login and starts linking with a POST (#1007)", async () => {
    const me = stub({ id: 1, email: "a@e.com", github_login: "octo" });
    const profile = await api.auth.me();
    expect(me()[0]).toMatch(/\/auth\/me$/);
    expect(profile.github_login).toBe("octo");

    const link = stub({ url: "https://github.com/login/oauth/authorize?state=s" });
    const started = await api.auth.linkGithub("pw", "123456");
    const [url, init] = link();
    expect(url).toMatch(/\/auth\/github\/link$/);
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({ password: "pw", code: "123456" });
    expect(started.url).toContain("github.com");
  });

  it("evidence.download sends the range and reads the filename and truncation header", async () => {
    localStorage.setItem(TOKEN_KEY, "tok");
    const call = stub("zip-bytes", 200, {
      "Content-Disposition": 'attachment; filename="clevis-evidence-acme-1.zip"',
      "X-Evidence-Truncated": "true",
    });
    const out = await api.evidence.download("acme", { since: "2026-01-01", until: "2026-03-31" });
    const [url, init] = call();
    expect(url).toMatch(/\/orgs\/acme\/evidence\?since=2026-01-01&until=2026-03-31$/);
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer tok");
    expect(out.filename).toBe("clevis-evidence-acme-1.zip");
    expect(out.truncated).toBe(true);
    expect(await out.blob.text()).toBe("zip-bytes");
  });

  it("evidence.download falls back to a default filename and no query without a range", async () => {
    const call = stub("z");
    const out = await api.evidence.download("acme");
    expect(call()[0]).toMatch(/\/orgs\/acme\/evidence$/);
    expect(out.filename).toBe("clevis-evidence-acme.zip");
    expect(out.truncated).toBe(false);
  });

  it("audit.exportForOrg sends the filters and reads the filename and truncation header (#952)", async () => {
    localStorage.setItem(TOKEN_KEY, "tok");
    const call = stub("id,actor\r\n1,a", 200, {
      "Content-Disposition": 'attachment; filename="clevis-audit-acme-1.csv"',
      "X-Audit-Truncated": "true",
    });
    const out = await api.audit.exportForOrg("acme", { action_prefix: "token.", actor: "a@e.com", since: "2026-01-01T00:00:00Z" });
    const [url, init] = call();
    expect(url).toMatch(/\/orgs\/acme\/audit\/export\?action_prefix=token\.&actor=a%40e\.com&since=2026-01-01T00%3A00%3A00Z$/);
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer tok");
    expect(out).toMatchObject({ filename: "clevis-audit-acme-1.csv", truncated: true });
    expect(await out.blob.text()).toBe("id,actor\r\n1,a");
  });

  it("audit.exportForOrg defaults the filename, sends no query without filters and reports a timeout", async () => {
    const call = stub("x");
    const out = await api.audit.exportForOrg("acme");
    expect(call()[0]).toMatch(/\/orgs\/acme\/audit\/export$/);
    expect(out).toMatchObject({ filename: "clevis-audit-acme.csv", truncated: false });

    vi.stubGlobal("fetch", vi.fn(() => Promise.reject(new DOMException("aborted", "AbortError"))));
    await expect(api.audit.exportForOrg("acme")).rejects.toThrow("The audit export timed out");
  });

  it("evidence.download surfaces the server's error and signs out on a 401", async () => {
    localStorage.setItem(TOKEN_KEY, "stale");
    stub({ detail: "Too many requests" }, 429);
    await expect(api.evidence.download("acme")).rejects.toThrow("Too many requests");

    const dispatchSpy = vi.spyOn(window, "dispatchEvent");
    stub({ detail: "nope" }, 401);
    await expect(api.evidence.download("acme")).rejects.toThrow("nope");
    expect(localStorage.getItem(TOKEN_KEY)).toBeNull();
    expect(dispatchSpy).toHaveBeenCalledWith(expect.objectContaining({ type: "clevis:unauthorized" }));
  });

  it("evidence.download reports a timeout as advice, not an AbortError", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.reject(new DOMException("aborted", "AbortError"))),
    );
    await expect(api.evidence.download("acme")).rejects.toThrow(/timed out/);
  });
});

describe("request timeouts", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  // A fetch that only settles when its signal aborts, like a server that never answers.
  function hangingFetch() {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_url: string, init: RequestInit) =>
          new Promise((_, reject) => {
            init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
          }),
      ),
    );
  }

  it("aborts an ordinary request after 15s and says the server may still be working", async () => {
    vi.useFakeTimers();
    hangingFetch();
    const pending = expect(api.analytics.changes("acme")).rejects.toThrow(/after 15s.*may still be working/);
    await vi.advanceTimersByTimeAsync(15_000);
    await pending;
  });
});

describe("long operations run as jobs", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  const calls = [
    ["scan", () => api.analytics.overview("acme", ""), "/me/analytics/overview"],
    [
      "bulk remediation",
      () => api.security.remediateBulk("acme", { check_id: "c", repos: ["r"], dry_run: false }),
      "/orgs/acme/security/remediate/bulk",
    ],
    ["bulk branch protection", () => api.branchProtection.bulk("acme", { repos: ["r"], dry_run: false }), "/orgs/acme/branch-protection/bulk"],
    ["Dependabot triage", () => api.dependabotTriage.run("acme", { dry_run: false }), "/orgs/acme/dependabot-triage"],
  ] as const;

  // POST answers 202 with a job id; the job is `running` for `runningPolls` polls, then ends as `end`.
  function stubJob(end: { status: "done" | "failed"; result: string }, runningPolls = 1) {
    let polls = 0;
    const fetchMock = vi.fn((url: string, init?: RequestInit) => {
      if (init?.method === "POST") return Promise.resolve(new Response(JSON.stringify({ job_id: 7 }), { status: 202 }));
      polls += 1;
      const job = polls <= runningPolls ? { status: "running", result: null } : end;
      return Promise.resolve(new Response(JSON.stringify({ id: 7, job_type: "api.x", ...job }), { status: 200 }));
    });
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  }

  it.each(calls)("starts %s with ?async=1 and resolves with the job result", async (_name, call, path) => {
    vi.useFakeTimers();
    const result = { checks: [], items: [], diffs: [], results: [], decisions: [], score: 90 };
    const fetchMock = stubJob({ status: "done", result: JSON.stringify(result) });
    const pending = call();
    await vi.advanceTimersByTimeAsync(2000);
    expect(String((fetchMock.mock.calls[2] ?? fetchMock.mock.calls[1])[0])).toContain("/jobs/7");
    await vi.advanceTimersByTimeAsync(2000);
    await expect(pending).resolves.toBeDefined();
    const first = new URL(String(fetchMock.mock.calls[0][0]));
    expect(first.pathname).toBe(path);
    expect(first.search).toBe("?async=1");
  });

  it("rejects with the job's message when it fails", async () => {
    vi.useFakeTimers();
    stubJob({ status: "failed", result: "GitHub returned 403 for every repo." }, 0);
    const pending = expect(api.branchProtection.bulk("acme", { repos: ["r"], dry_run: false })).rejects.toThrow(
      "GitHub returned 403 for every repo.",
    );
    await vi.advanceTimersByTimeAsync(2000);
    await pending;
  });

  it("rejects immediately when the request itself is refused", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify({ detail: "admin required" }), { status: 403 }))),
    );
    await expect(api.dependabotTriage.run("acme", { dry_run: false })).rejects.toThrow("admin required");
  });

  it("gives up with advice after 30 minutes of a job still running", async () => {
    vi.useFakeTimers();
    stubJob({ status: "done", result: "{}" }, Number.MAX_SAFE_INTEGER);
    const pending = expect(api.analytics.overview("acme", "")).rejects.toThrow(/taking longer than expected/);
    await vi.advanceTimersByTimeAsync(31 * 60_000);
    await pending;
  });
});

describe("api.notifications feed window and dismiss", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function stubOk(body: unknown, status = 200) {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(status === 204 ? null : JSON.stringify(body), { status }))));
  }

  it("adds days and limit only when given", async () => {
    stubOk({ org: "acme", items: [], unread_count: 0, last_read_at: null });
    await api.notifications.feed("acme");
    expect(new URL(String((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0])).search).toBe("");
    await api.notifications.feed("acme", { days: 90, limit: 200 });
    expect(new URL(String((fetch as ReturnType<typeof vi.fn>).mock.calls[1][0])).search).toBe("?days=90&limit=200");
  });

  it("POSTs a dismissal to the item's own path with the id encoded", async () => {
    stubOk(null, 204);
    await api.notifications.dismiss("acme", "critical_alert:12");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(new URL(String(url)).pathname).toBe("/orgs/acme/notifications/critical_alert%3A12/dismiss");
    expect(init.method).toBe("POST");
  });
});

describe("api.auth sessions", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("GETs the session list and DELETEs one session by its encoded id", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("[]", { status: 200 }))));
    await api.auth.sessions();
    expect(new URL(String((fetch as ReturnType<typeof vi.fn>).mock.calls[0][0])).pathname).toBe("/auth/me/sessions");

    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(null, { status: 204 }))));
    await api.auth.revokeSession("a/b c");
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(new URL(String(url)).pathname).toBe("/auth/me/sessions/a%2Fb%20c");
    expect(init.method).toBe("DELETE");
  });
});

describe("api.auth account and password endpoints", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const cases: [string, () => Promise<unknown>, string, string, unknown][] = [
    ["adminVerifyEmail", () => api.auth.adminVerifyEmail("a@b.c"), "POST", "/auth/admin/verify-email", { email: "a@b.c" }],
    ["requestEmailChange", () => api.auth.requestEmailChange("n@b.c", "pw"), "POST", "/auth/me/email", { new_email: "n@b.c", password: "pw" }],
    ["confirmEmailChange", () => api.auth.confirmEmailChange("tok", "pw"), "POST", "/auth/confirm-email-change", { token: "tok", password: "pw" }],
    ["deleteAccount", () => api.auth.deleteAccount("a@b.c", "pw"), "POST", "/auth/me/delete", { confirm_email: "a@b.c", password: "pw" }],
    ["register", () => api.auth.register("a@b.c", "pw", "Ann", "inv"), "POST", "/auth/register", { email: "a@b.c", password: "pw", name: "Ann", invite_token: "inv" }],
    ["forgotPassword", () => api.auth.forgotPassword("a@b.c"), "POST", "/auth/forgot-password", { email: "a@b.c" }],
    ["resetPassword", () => api.auth.resetPassword("tok", "pw"), "POST", "/auth/reset-password", { token: "tok", password: "pw" }],
    ["changePassword", () => api.auth.changePassword("old", "new"), "POST", "/auth/me/password", { current_password: "old", new_password: "new" }],
    ["leave an org", () => api.orgMemberships.leave("ac/me"), "DELETE", "/orgs/ac%2Fme/members/me", undefined],
  ];

  it.each(cases)("%s sends the right request", async (_name, call, method, path, body) => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("{}", { status: 200 }))));
    await call();
    const [url, init] = (fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(new URL(String(url)).pathname).toBe(path);
    expect(init.method).toBe(method);
    if (body !== undefined) expect(JSON.parse(init.body)).toEqual(body);
  });
});

describe("postJob resilience (#1110)", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  // POST answers a job id; each poll then consumes the next scripted outcome.
  function stubPolls(outcomes: Array<"network" | 503 | 404 | { status: "running" | "done"; result?: string }>) {
    let i = 0;
    const fetchMock = vi.fn((_url: string, init?: RequestInit) => {
      if (init?.method === "POST") return Promise.resolve(new Response(JSON.stringify({ job_id: 7 }), { status: 202 }));
      const next = outcomes[Math.min(i++, outcomes.length - 1)];
      if (next === "network") return Promise.reject(new TypeError("Failed to fetch"));
      if (next === 503 || next === 404) return Promise.resolve(new Response(JSON.stringify({ detail: "x" }), { status: next }));
      return Promise.resolve(new Response(JSON.stringify({ id: 7, job_type: "api.x", result: null, ...next }), { status: 200 }));
    });
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  }

  it("keeps polling through a few failed polls instead of reporting a failure for a job that is still running", async () => {
    vi.useFakeTimers();
    stubPolls(["network", 503, { status: "done", result: JSON.stringify({ ok: 1 }) }]);
    const pending = api.dependabotTriage.run("acme", { dry_run: false });
    await vi.advanceTimersByTimeAsync(3 * 2000 + 100);
    await expect(pending).resolves.toEqual({ ok: 1 });
  });

  it("gives up with a re-attachable 'still running' error after repeated failed polls", async () => {
    vi.useFakeTimers();
    stubPolls(["network"]);
    const pending = api.dependabotTriage.run("acme", { dry_run: false });
    const assertion = expect(pending).rejects.toMatchObject({ name: "JobStillRunningError", jobId: 7 });
    await vi.advanceTimersByTimeAsync(6 * 2000);
    await assertion;
  });

  it("does not retry a poll the server refused for good (the job is gone)", async () => {
    vi.useFakeTimers();
    const fetchMock = stubPolls([404]);
    const pending = expect(api.dependabotTriage.run("acme", { dry_run: false })).rejects.toThrow("x");
    await vi.advanceTimersByTimeAsync(2100);
    await pending;
    expect(fetchMock.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method !== "POST")).toHaveLength(1);
  });

  it("stops polling when the signal aborts", async () => {
    vi.useFakeTimers();
    const fetchMock = stubPolls([{ status: "running" }]);
    const { awaitJob } = await import("@/lib/api/client");
    const controller = new AbortController();
    const pending = expect(awaitJob(7, { signal: controller.signal })).rejects.toMatchObject({ name: "AbortError" });
    await vi.advanceTimersByTimeAsync(2100);
    controller.abort();
    await pending;
    const pollsBefore = fetchMock.mock.calls.length;
    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetchMock.mock.calls.length).toBe(pollsBefore);
  });
});


describe("orgs.scoringPreview", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it("POSTs the proposed policy to the org's scoring-preview route", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response(JSON.stringify({ exact: true }), { status: 200 })));
    vi.stubGlobal("fetch", fetchMock);
    await api.orgs.scoringPreview("acme corp", { hygiene: "off" });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("/orgs/acme%20corp/scoring-preview");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({ hygiene: "off" });
  });
});

describe("api.auth.activity (#1511)", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("asks for a page, with the paging cursor only when given", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response("[]", { status: 200 })));
    vi.stubGlobal("fetch", fetchMock);

    await api.auth.activity();
    await api.auth.activity(20, 81);

    const urls = fetchMock.mock.calls.map((c) => (c as unknown as [string])[0].replace(/^https?:\/\/[^/]+/, ""));
    expect(urls).toEqual(["/auth/me/activity?limit=20", "/auth/me/activity?limit=20&before_id=81"]);
  });
});

describe("api.orgMemberships.exportCsv (#1515)", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("requests the org's CSV and falls back to a name when the server sends none", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response("a,b", { status: 200 })));
    vi.stubGlobal("fetch", fetchMock);

    const out = await api.orgMemberships.exportCsv("acme");

    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toMatch(/\/orgs\/acme\/members\/export\.csv$/);
    expect(out.filename).toBe("clevis-members-acme.csv");
    expect(out.truncated).toBe(false);
  });
});

it("ignores a 401 for a token that was replaced while the request was in flight", async () => {
  const { api } = await import("@/lib/api/client")
  const onUnauthorized = vi.fn()
  window.addEventListener("clevis:unauthorized", onUnauthorized)
  localStorage.setItem("clevis:token", "old")
  vi.stubGlobal("fetch", vi.fn(async () => {
    localStorage.setItem("clevis:token", "new")
    return new Response(JSON.stringify({ detail: "Session revoked" }), { status: 401 })
  }))
  await expect(api.auth.me()).rejects.toThrow()
  expect(localStorage.getItem("clevis:token")).toBe("new")
  expect(onUnauthorized).not.toHaveBeenCalled()
  window.removeEventListener("clevis:unauthorized", onUnauthorized)
  localStorage.removeItem("clevis:token")
  vi.unstubAllGlobals()
})

describe("normalizeCheckValue unknown count preservation (#2406)", () => {
  it("preserves unknown > 0 for hygiene and force-push ratio shapes", async () => {
    const { normalizeCheckValue } = await import("@/lib/api/client")
    expect(normalizeCheckValue("repository_readme_present", { checked: 0, missing: 0, unknown: 4 })).toEqual({
      type: "ratio",
      numerator: 0,
      denominator: 0,
      unknown: 4,
    })
    expect(
      normalizeCheckValue("repository_default_branch_no_force_push", {
        repos_checked: 0,
        force_push_allowed: 0,
        unknown: 3,
      }),
    ).toEqual({
      type: "ratio",
      numerator: 0,
      denominator: 0,
      unknown: 3,
    })
  })
})
