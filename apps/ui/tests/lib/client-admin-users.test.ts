import { afterEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api/client";

function stubFetch() {
  const fetchMock = vi.fn(() => Promise.resolve(new Response("[]", { status: 200 })));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
const call = (m: ReturnType<typeof stubFetch>) => {
  const [url, init] = m.mock.calls[0] as unknown as [string, RequestInit];
  return { url: url.replace(/^https?:\/\/[^/]+/, ""), method: init.method ?? "GET" };
};

afterEach(() => vi.unstubAllGlobals());

describe("api.adminUsers (#1510)", () => {
  it("lists with an optional escaped search and a paging cursor", async () => {
    const m = stubFetch();
    await api.adminUsers.list("a b&c", 51);
    expect(call(m)).toEqual({ url: "/auth/admin/users?limit=50&q=a%20b%26c&before_id=51", method: "GET" });
    const m2 = stubFetch();
    await api.adminUsers.list("");
    expect(call(m2).url).toBe("/auth/admin/users?limit=50");
    const m3 = stubFetch();
    await api.adminUsers.list("", undefined, "unverified");
    expect(call(m3).url).toBe("/auth/admin/users?limit=50&state=unverified");
  });

  it.each([
    ["revokeSessions", "POST", "/auth/admin/users/7/revoke-sessions"],
    ["disable", "POST", "/auth/admin/users/7/disable"],
    ["enable", "POST", "/auth/admin/users/7/enable"],
    ["remove", "DELETE", "/auth/admin/users/7"],
  ] as const)("%s sends %s %s", async (name, method, url) => {
    const m = stubFetch();
    await api.adminUsers[name](7);
    expect(call(m)).toEqual({ url, method });
  });
});

describe("api.adminUsers workspace-admin role (#1404)", () => {
  it("grants with the password and whether the caller steps down, and revokes with the password", async () => {
    const m = stubFetch();
    await api.adminUsers.makeAdmin(7, "pw", true);
    await api.adminUsers.revokeAdmin(7, "pw");
    const calls = m.mock.calls as unknown as [string, RequestInit][];
    expect(calls.map(([url, init]) => [url.replace(/^https?:\/\/[^/]+/, ""), init.method, init.body])).toEqual([
      ["/auth/admin/users/7/make-admin", "POST", JSON.stringify({ password: "pw", demote_self: true })],
      ["/auth/admin/users/7/revoke-admin", "POST", JSON.stringify({ password: "pw" })],
    ]);
  });
});

describe("api.auth two-factor (#1509)", () => {
  it.each([
    ["mfaStatus", [], "GET", "/auth/me/mfa"],
    ["mfaSetup", ["pw"], "POST", "/auth/me/mfa/setup"],
    ["mfaEnable", ["123456"], "POST", "/auth/me/mfa/enable"],
    ["mfaDisable", ["pw", "123456"], "POST", "/auth/me/mfa/disable"],
  ] as const)("%s sends %s %s", async (name, args, method, url) => {
    const m = stubFetch();
    await (api.auth[name] as (...a: string[]) => Promise<unknown>)(...args);
    expect(call(m)).toEqual({ url, method });
  });
});
