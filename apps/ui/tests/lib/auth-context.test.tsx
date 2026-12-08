import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthProvider, useAuth, type AuthUser } from "@/lib/auth-context";

const TOKEN_KEY = "clevis:token";

function b64url(value: object): string {
  return btoa(JSON.stringify(value))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function makeJwt(sub: number, email: string): string {
  const header = b64url({ alg: "none", typ: "JWT" });
  const payload = b64url({
    sub: String(sub),
    email,
    name: null,
    is_workspace_admin: false,
    exp: Math.floor(Date.now() / 1000) + 3600,
  });
  return `${header}.${payload}.sig`;
}

function makeJwtForUser(user: AuthUser): string {
  const header = b64url({ alg: "none", typ: "JWT" });
  const payload = b64url({
    sub: String(user.id),
    email: user.email,
    name: user.name,
    is_workspace_admin: user.is_workspace_admin,
    exp: Math.floor(Date.now() / 1000) + 3600,
  });
  return `${header}.${payload}.sig`;
}

const passwordUser: AuthUser = {
  id: 2,
  email: "password@example.com",
  name: "Password User",
  is_workspace_admin: false,
};

const cookieUser: AuthUser = {
  id: 1,
  email: "github@example.com",
  name: "GitHub User",
  is_workspace_admin: true,
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("AuthProvider login failures", () => {
  function stubLogin(handler: () => Promise<Response>) {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        if (url.endsWith("/auth/login")) return handler();
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
  }

  beforeEach(() => localStorage.clear());
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("reports 'Login failed' instead of a SyntaxError when a proxy answers with an HTML error page", async () => {
    stubLogin(() => Promise.resolve(new Response("<html>502 Bad Gateway</html>", { status: 502 })));
    const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider });

    await expect(result.current.login("a@example.com", "pw")).rejects.toThrow("Login failed");
  });

  it("rejects a 200 response that carries no access token", async () => {
    stubLogin(() => Promise.resolve(jsonResponse({ user: passwordUser })));
    const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider });

    await expect(result.current.login("a@example.com", "pw")).rejects.toThrow("Login failed");
    expect(localStorage.getItem(TOKEN_KEY)).toBeNull();
  });

  it("gives up with a timeout error when the API never answers", async () => {
    vi.useFakeTimers();
    // The login request hangs; only the abort signal can end it.
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/auth/login")) {
          return new Promise<Response>((_res, rej) =>
            init?.signal?.addEventListener("abort", () => rej(new DOMException("aborted", "AbortError"))),
          );
        }
        return Promise.resolve(new Response(null, { status: 401 }));
      }),
    );
    const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider });

    const pending = result.current.login("a@example.com", "pw");
    const assertion = expect(pending).rejects.toThrow(/timed out/);
    await vi.advanceTimersByTimeAsync(16_000);
    await assertion;
  });
});

describe("AuthProvider mount /auth/me race", () => {
  let meDeferred: {
    promise: Promise<Response>;
    resolve: (response: Response) => void;
  };

  beforeEach(() => {
    localStorage.clear();
    meDeferred = (() => {
      let resolve!: (response: Response) => void;
      const promise = new Promise<Response>((res) => {
        resolve = res;
      });
      return { promise, resolve };
    })();

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return meDeferred.promise;
        }
        if (url.endsWith("/auth/login")) {
          return Promise.resolve(
            jsonResponse({
              access_token: makeJwt(passwordUser.id, passwordUser.email),
              user: passwordUser,
            }),
          );
        }
        if (url.endsWith("/auth/logout")) {
          return Promise.resolve(new Response(null, { status: 204 }));
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("does not overwrite a concurrent password login with a stale /auth/me response", async () => {
    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await waitFor(() => {
      expect(result.current.isLoading).toBe(true);
    });

    await act(async () => {
      await result.current.login("password@example.com", "supersecret1234");
    });

    expect(result.current.user).toEqual(passwordUser);
    expect(result.current.token).toBeTruthy();

    await act(async () => {
      meDeferred.resolve(jsonResponse(cookieUser));
    });

    await waitFor(() => {
      expect(result.current.isLoading).toBe(false);
    });

    expect(result.current.user).toEqual(passwordUser);
  });

  it("does not overwrite a concurrent login even if the stale response's body resolves after the login completes", async () => {
    // Headers resolve before login() but res.json() after, exercising the epoch re-check
    // after `await res.json()` in the /auth/me handler.
    let resolveJson!: () => void;
    const jsonPromise = new Promise<unknown>((resolve) => {
      resolveJson = () => resolve(cookieUser);
    });
    const staleResponse = {
      ok: true,
      status: 200,
      json: () => jsonPromise,
    } as Response;

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      meDeferred.resolve(staleResponse);
    });

    await act(async () => {
      await result.current.login("password@example.com", "supersecret1234");
    });

    expect(result.current.user).toEqual(passwordUser);

    await act(async () => {
      resolveJson();
    });

    // The stale /auth/me body must not clobber the concurrently-logged-in user.
    expect(result.current.user).toEqual(passwordUser);
  });

  it("ignores a stale /auth/me response after logout", async () => {
    localStorage.setItem(TOKEN_KEY, makeJwt(cookieUser.id, cookieUser.email));

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      result.current.logout();
    });

    expect(result.current.user).toBeNull();

    await act(async () => {
      meDeferred.resolve(jsonResponse(cookieUser));
    });

    await waitFor(() => {
      expect(result.current.isLoading).toBe(false);
    });

    expect(result.current.user).toBeNull();
  });
});

describe("AuthProvider logoutWarning", () => {
  function stubFetch(logoutResponse: () => Promise<Response>) {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(new Response(null, { status: 401 }));
        }
        if (url.endsWith("/auth/logout")) {
          return logoutResponse();
        }
        if (url.endsWith("/auth/login")) {
          return Promise.resolve(
            jsonResponse({
              access_token: makeJwt(passwordUser.id, passwordUser.email),
              user: passwordUser,
            }),
          );
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
  }

  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("presents the stored bearer token to /auth/logout so the server can revoke it", async () => {
    const jwt = makeJwt(passwordUser.id, passwordUser.email);
    localStorage.setItem(TOKEN_KEY, jwt);
    stubFetch(() => Promise.resolve(new Response(null, { status: 204 })));

    /** Supply session state to the hook under test. */
    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    await act(async () => {
      result.current.logout();
    });

    const logoutCall = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.find(([url]) =>
      String(url).endsWith("/auth/logout"),
    );
    expect(logoutCall).toBeDefined();
    expect((logoutCall![1] as RequestInit).headers).toEqual({ Authorization: `Bearer ${jwt}` });
    expect(localStorage.getItem(TOKEN_KEY)).toBeNull();
  });

  it("sets logoutWarning when the /auth/logout network call rejects", async () => {
    stubFetch(() => Promise.reject(new Error("network down")));

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    await act(async () => {
      result.current.logout();
    });

    await waitFor(() => {
      expect(result.current.logoutWarning).toBeTruthy();
    });
  });

  it("sets logoutWarning when /auth/logout responds non-ok", async () => {
    stubFetch(() => Promise.resolve(new Response(null, { status: 500 })));

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    await act(async () => {
      result.current.logout();
    });

    await waitFor(() => {
      expect(result.current.logoutWarning).toBeTruthy();
    });
  });

  it("does not set logoutWarning when /auth/logout succeeds", async () => {
    stubFetch(() => Promise.resolve(new Response(null, { status: 204 })));

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    await act(async () => {
      result.current.logout();
    });

    // Give the logout() fetch promise a tick to settle before asserting the negative.
    await act(async () => {
      await Promise.resolve();
    });

    expect(result.current.logoutWarning).toBeNull();
  });

  it("clears logoutWarning via clearLogoutWarning", async () => {
    stubFetch(() => Promise.reject(new Error("network down")));

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    await act(async () => {
      result.current.logout();
    });

    await waitFor(() => {
      expect(result.current.logoutWarning).toBeTruthy();
    });

    act(() => {
      result.current.clearLogoutWarning();
    });

    expect(result.current.logoutWarning).toBeNull();
  });

  it("clears logoutWarning on the next successful login", async () => {
    stubFetch(() => Promise.reject(new Error("network down")));

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    await act(async () => {
      result.current.logout();
    });

    await waitFor(() => {
      expect(result.current.logoutWarning).toBeTruthy();
    });

    await act(async () => {
      await result.current.login("password@example.com", "supersecret1234");
    });

    expect(result.current.logoutWarning).toBeNull();
  });
});

describe("AuthProvider authUnconfirmed", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    // Unmount each test's provider: one left mounted with a failed check keeps its "online" listener, and the
    // next test's online event would then also run that provider's /auth/me re-check.
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("retries once after a transient /auth/me failure and clears authUnconfirmed on success", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    localStorage.setItem(TOKEN_KEY, makeJwtForUser(cookieUser));

    let meCallCount = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          meCallCount += 1;
          if (meCallCount === 1) return Promise.reject(new Error("network blip"));
          return Promise.resolve(jsonResponse(cookieUser));
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    // Optimistic decode from the stored JWT applies immediately.
    expect(result.current.user).toEqual(cookieUser);
    expect(result.current.authUnconfirmed).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    await waitFor(() => expect(meCallCount).toBe(2));
    expect(result.current.authUnconfirmed).toBe(false);
    expect(result.current.user).toEqual(cookieUser);
  });

  it("marks authUnconfirmed after the retry also fails, without clearing the optimistic user", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    localStorage.setItem(TOKEN_KEY, makeJwtForUser(cookieUser));

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.reject(new Error("network down"));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    expect(result.current.user).toEqual(cookieUser);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    await waitFor(() => expect(result.current.authUnconfirmed).toBe(true));
    // The optimistic user is kept (not wiped) — the caller decides what to do with the flag.
    expect(result.current.user).toEqual(cookieUser);
    expect(result.current.isLoading).toBe(false);
  });

  it("clears authUnconfirmed on the next 'online' event once connectivity returns", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    localStorage.setItem(TOKEN_KEY, makeJwtForUser(cookieUser));

    let online = false;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return online ? Promise.resolve(jsonResponse(cookieUser)) : Promise.reject(new Error("offline"));
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    await waitFor(() => expect(result.current.authUnconfirmed).toBe(true));

    online = true;
    await act(async () => {
      window.dispatchEvent(new Event("online"));
    });

    await waitFor(() => expect(result.current.authUnconfirmed).toBe(false));
    expect(result.current.user).toEqual(cookieUser);
  });

  it("does not set authUnconfirmed when there was no stored token to begin with", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.reject(new Error("network down"));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.authUnconfirmed).toBe(false);
    expect(result.current.user).toBeNull();
    // A cookie session may still exist: the check failed, it did not say "signed out" (#1690).
    expect(result.current.sessionCheckFailed).toBe(true);
  });

  describe("clearLocalSession after a failed session check", () => {
    async function failCheckThenClear(meAfterClear: () => Promise<Response>) {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      let failing = true;
      vi.stubGlobal(
        "fetch",
        vi.fn((input: RequestInfo | URL) => {
          const url = String(input);
          if (url.endsWith("/auth/me")) return failing ? Promise.reject(new Error("network down")) : meAfterClear();
          return Promise.reject(new Error(`Unexpected fetch: ${url}`));
        }),
      );
      const wrapper = ({ children }: { children: React.ReactNode }) => (
        <AuthProvider>{children}</AuthProvider>
      );
      const { result } = renderHook(() => useAuth(), { wrapper });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      await waitFor(() => expect(result.current.sessionCheckFailed).toBe(true));
      failing = false;
      // What the verify-email page does once verification succeeds.
      act(() => {
        result.current.clearLocalSession();
      });
      return result;
    }

    it("drops the failure once the server confirms there is no cookie session, so login applies", async () => {
      const result = await failCheckThenClear(() => Promise.resolve(new Response(null, { status: 401 })));
      await waitFor(() => expect(result.current.sessionCheckFailed).toBe(false));
      expect(result.current.user).toBeNull();
    });

    it("restores the cookie's user when its session is still valid (another account was verified)", async () => {
      const result = await failCheckThenClear(() =>
        Promise.resolve(
          new Response(JSON.stringify({ id: 9, email: "cookie@example.com", name: null, is_workspace_admin: false }), {
            status: 200,
          }),
        ),
      );
      await waitFor(() => expect(result.current.user?.id).toBe(9));
      expect(result.current.sessionCheckFailed).toBe(false);
    });
  });

  it("lets the latest reconnect check decide: a 200 that resolves after a newer 401 does not restore the session", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const resolvers: Array<(r: Response) => void> = [];
    let meCalls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (!url.endsWith("/auth/me")) return Promise.reject(new Error(`Unexpected fetch: ${url}`));
        meCalls += 1;
        // The mount check and its retry cannot reach the server (no stored token => sessionCheckFailed); the
        // reconnect checks that follow are answered by hand, in an order that makes them overlap.
        if (meCalls <= 2) return Promise.reject(new Error("network down"));
        return new Promise<Response>((resolve) => resolvers.push(resolve));
      }),
    );
    const wrapper = ({ children }: { children: React.ReactNode }) => <AuthProvider>{children}</AuthProvider>;
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    await waitFor(() => expect(result.current.sessionCheckFailed).toBe(true));

    // Two online events: two checks in flight, and neither bumps the session epoch.
    await act(async () => {
      window.dispatchEvent(new Event("online"));
      window.dispatchEvent(new Event("online"));
    });
    await waitFor(() => expect(resolvers).toHaveLength(2));

    await act(async () => {
      resolvers[1](new Response(null, { status: 401 })); // the later check: the session is gone
    });
    await waitFor(() => expect(result.current.sessionCheckFailed).toBe(false));
    await act(async () => {
      resolvers[0](jsonResponse(cookieUser)); // the older check's 200 arrives late and must be ignored
    });

    expect(result.current.user).toBeNull();
    expect(result.current.sessionCheckFailed).toBe(false);
  });

  it("re-checks after an online event that arrived while the initial check was still in flight", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let meCalls = 0;
    let failRetry: (() => void) | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (!url.endsWith("/auth/me")) return Promise.reject(new Error(`Unexpected fetch: ${url}`));
        meCalls += 1;
        if (meCalls === 1) return Promise.reject(new Error("network down"));
        if (meCalls === 2) return new Promise<Response>((_, reject) => (failRetry = () => reject(new Error("still down"))));
        return Promise.resolve(jsonResponse(cookieUser)); // the re-check once connectivity is back
      }),
    );
    const wrapper = ({ children }: { children: React.ReactNode }) => <AuthProvider>{children}</AuthProvider>;
    const { result } = renderHook(() => useAuth(), { wrapper });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    await waitFor(() => expect(failRetry).toBeDefined());

    // Connectivity returns while the retry is in flight; then that retry fails.
    await act(async () => {
      window.dispatchEvent(new Event("online"));
      failRetry?.();
    });

    await waitFor(() => expect(result.current.user).toEqual(cookieUser));
    expect(result.current.sessionCheckFailed).toBe(false);
  });

  it("does not overwrite a concurrent login with a stale online-reconnect /auth/me response", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    localStorage.setItem(TOKEN_KEY, makeJwtForUser(cookieUser));

    const passwordToken = makeJwt(passwordUser.id, passwordUser.email);

    let meCallCount = 0;
    const onlineDeferred = (() => {
      let resolve!: (response: Response) => void;
      const promise = new Promise<Response>((res) => {
        resolve = res;
      });
      return { promise, resolve };
    })();

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          meCallCount += 1;
          // Mount attempt and its retry fail (authUnconfirmed); the online-triggered call is held
          // open so a concurrent login can race it.
          if (meCallCount <= 2) return Promise.reject(new Error("network down"));
          return onlineDeferred.promise;
        }
        if (url.endsWith("/auth/login")) {
          return Promise.resolve(
            jsonResponse({ access_token: passwordToken, user: passwordUser }),
          );
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    await waitFor(() => expect(result.current.authUnconfirmed).toBe(true));

    // Connectivity returns; the online handler's /auth/me response is held open.
    await act(async () => {
      window.dispatchEvent(new Event("online"));
    });
    await waitFor(() => expect(meCallCount).toBe(3));

    // A password login happens while that fetch is still in flight.
    await act(async () => {
      await result.current.login("password@example.com", "supersecret1234");
    });

    expect(result.current.user).toEqual(passwordUser);
    expect(result.current.token).toEqual(passwordToken);

    // The stale online-triggered /auth/me response resolves after the login.
    await act(async () => {
      onlineDeferred.resolve(jsonResponse(cookieUser));
    });

    // It must not clobber the newer, concurrently-logged-in session.
    expect(result.current.user).toEqual(passwordUser);
    expect(result.current.token).toEqual(passwordToken);
  });
});

describe("AuthProvider pendingInvitations", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const invite = { org_login: "acme", expires_at: "2030-01-01T00:00:00Z" };

  it("captures pending_invitations from a successful login response", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/login")) {
          return Promise.resolve(
            jsonResponse({ access_token: makeJwt(1, "member@e.com"), user: passwordUser, pending_invitations: [invite] }),
          );
        }
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      await result.current.login("member@example.com", "supersecret1234");
    });

    expect(result.current.pendingInvitations).toEqual([invite]);
  });

  it("defaults to an empty list when the login response omits pending_invitations", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/login")) {
          return Promise.resolve(jsonResponse({ access_token: makeJwt(1, "member@e.com"), user: passwordUser }));
        }
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      await result.current.login("member@example.com", "supersecret1234");
    });

    expect(result.current.pendingInvitations).toEqual([]);
  });

  it("captures pending invitations passed to setSession (register flow)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    act(() => {
      result.current.setSession(makeJwt(1, "member@e.com"), passwordUser, [invite]);
    });

    expect(result.current.pendingInvitations).toEqual([invite]);
  });

  it("keeps the pending-invite banner when a password change hands the same user a new token with no invitations", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
    const wrapper = ({ children }: { children: React.ReactNode }) => <AuthProvider>{children}</AuthProvider>;
    const { result } = renderHook(() => useAuth(), { wrapper });
    act(() => {
      result.current.setSession(makeJwt(1, "member@e.com"), passwordUser, [invite]);
    });

    // POST /auth/me/password answers with pending_invitations: [] for the same user.
    act(() => {
      result.current.setSession(makeJwt(1, "member@e.com"), passwordUser, []);
    });
    expect(result.current.pendingInvitations).toEqual([invite]);

    // A different user signing in through setSession does not inherit it.
    act(() => {
      result.current.setSession(makeJwt(9, "new@e.com"), { ...passwordUser, id: 9, email: "new@e.com" }, []);
    });
    expect(result.current.pendingInvitations).toEqual([]);
  });

  it("clears pendingInvitations via dismissPendingInvitations", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    act(() => {
      result.current.setSession(makeJwt(1, "member@e.com"), passwordUser, [invite]);
    });
    expect(result.current.pendingInvitations).toEqual([invite]);

    act(() => {
      result.current.dismissPendingInvitations();
    });
    expect(result.current.pendingInvitations).toEqual([]);
  });

  it("clears pendingInvitations on logout", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        if (url.endsWith("/auth/logout")) return Promise.resolve(new Response(null, { status: 204 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });

    act(() => {
      result.current.setSession(makeJwt(1, "member@e.com"), passwordUser, [invite]);
    });
    expect(result.current.pendingInvitations).toEqual([invite]);

    act(() => {
      result.current.logout();
    });
    expect(result.current.pendingInvitations).toEqual([]);
  });
});

describe("AuthProvider per-user browser state", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function seedPerUserState() {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    localStorage.setItem("default_org", "acme");
    localStorage.setItem("activity_last_seen_at", "2024-01-01T00:00:00Z");
    localStorage.setItem("activity_last_seen_at:org:acme", "2024-01-01T00:00:00Z");
    localStorage.setItem("clevis:first-run-checklist-dismissed", "1");
    localStorage.setItem("clevis:first-run-checklist-dismissed:7:org:acme", "1");
  }

  function expectPerUserStateCleared() {
    expect(localStorage.getItem("active_scope")).toBeNull();
    expect(localStorage.getItem("default_org")).toBeNull();
    expect(localStorage.getItem("activity_last_seen_at")).toBeNull();
    expect(localStorage.getItem("activity_last_seen_at:org:acme")).toBeNull();
    expect(localStorage.getItem("clevis:first-run-checklist-dismissed")).toBeNull();
    expect(localStorage.getItem("clevis:first-run-checklist-dismissed:7:org:acme")).toBeNull();
  }

  const wrapper = ({ children }: { children: React.ReactNode }) => <AuthProvider>{children}</AuthProvider>;

  it("clears the previous user's scope and activity marker on setSession (register flow)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
    seedPerUserState();

    const { result } = renderHook(() => useAuth(), { wrapper });

    act(() => {
      result.current.setSession(makeJwt(9, "new-user@e.com"), { ...passwordUser, id: 9, email: "new-user@e.com" });
    });

    expectPerUserStateCleared();
  });

  it("keeps the signed-in user's scope and activity marker when setSession refreshes the same user (password change)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    act(() => {
      result.current.setSession(makeJwt(2, "password@example.com"), passwordUser, []);
    });
    seedPerUserState();

    act(() => {
      result.current.setSession(makeJwt(2, "password@example.com"), passwordUser, []);
    });

    expect(localStorage.getItem("active_scope")).not.toBeNull();
    expect(localStorage.getItem("activity_last_seen_at")).not.toBeNull();
    expect(localStorage.getItem("clevis:first-run-checklist-dismissed")).not.toBeNull();
  });

  it("clears the scope and activity markers when another tab has since stored a different user's token", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    act(() => {
      result.current.setSession(makeJwt(2, "password@example.com"), passwordUser, []);
    });
    seedPerUserState();
    // Another tab signed in as user 5 and stored that token (this tab has not rendered the change yet).
    localStorage.setItem(TOKEN_KEY, makeJwt(5, "other@example.com"));

    // This tab's password-change response (same user 2) arrives first: it must not inherit user 5's markers.
    act(() => {
      result.current.setSession(makeJwt(2, "password@example.com"), passwordUser, []);
    });

    expectPerUserStateCleared();
  });

  it("clearLocalSession forgets the identity and the per-user markers without calling the server", async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
      return Promise.reject(new Error(`Unexpected fetch: ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useAuth(), { wrapper });
    act(() => {
      result.current.setSession(makeJwt(2, "password@example.com"), passwordUser, []);
    });
    seedPerUserState();
    fetchMock.mockClear();

    act(() => {
      result.current.clearLocalSession();
    });

    expect(result.current.user).toBeNull();
    expect(result.current.token).toBeNull();
    expectPerUserStateCleared();
    expect(fetchMock.mock.calls.some(([u]) => String(u).endsWith("/auth/logout"))).toBe(false);
    expect(result.current.logoutWarning).toBeNull();
  });

  it("clears the previous user's scope and activity marker on login", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/login")) {
          return Promise.resolve(jsonResponse({ access_token: makeJwt(9, "new-user@e.com"), user: passwordUser }));
        }
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
    seedPerUserState();

    const { result } = renderHook(() => useAuth(), { wrapper });

    await act(async () => {
      await result.current.login("new-user@example.com", "supersecret1234");
    });

    expectPerUserStateCleared();
  });
});

describe("AuthProvider with blocked storage (#1121)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("boots signed out instead of throwing when localStorage is unavailable", async () => {
    const blocked = () => {
      throw new DOMException("blocked", "SecurityError");
    };
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(blocked);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(blocked);
    vi.spyOn(Storage.prototype, "removeItem").mockImplementation(blocked);
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(null, { status: 401 }))));

    const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider });

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.user).toBeNull();
  });
});

describe("AuthProvider cross-tab session sync (#1116)", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) =>
        String(input).endsWith("/auth/me")
          ? Promise.resolve(jsonResponse(cookieUser))
          : Promise.reject(new Error(`Unexpected fetch: ${String(input)}`)),
      ),
    );
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  // What another tab does: write the shared token, which the browser reports to this tab as a `storage` event.
  function otherTabSets(token: string | null) {
    if (token === null) localStorage.removeItem(TOKEN_KEY);
    else localStorage.setItem(TOKEN_KEY, token);
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: TOKEN_KEY, newValue: token }));
    });
  }

  it("switches to the user another tab signed in as", async () => {
    localStorage.setItem(TOKEN_KEY, makeJwtForUser(cookieUser));
    const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider });
    await waitFor(() => expect(result.current.user?.id).toBe(cookieUser.id));

    otherTabSets(makeJwtForUser(passwordUser));

    expect(result.current.user?.id).toBe(passwordUser.id);
    expect(result.current.user?.email).toBe(passwordUser.email);
  });

  it("signs this tab out when another tab logs out", async () => {
    localStorage.setItem(TOKEN_KEY, makeJwtForUser(cookieUser));
    const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider });
    await waitFor(() => expect(result.current.user?.id).toBe(cookieUser.id));

    otherTabSets(null);

    expect(result.current.user).toBeNull();
    expect(result.current.token).toBeNull();
  });

  it("ignores storage changes to other keys", async () => {
    localStorage.setItem(TOKEN_KEY, makeJwtForUser(cookieUser));
    const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider });
    await waitFor(() => expect(result.current.user?.id).toBe(cookieUser.id));

    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: "default_org", newValue: "acme" }));
    });

    expect(result.current.user?.id).toBe(cookieUser.id);
  });
});
