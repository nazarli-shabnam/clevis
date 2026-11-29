import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const replace = vi.fn();
let mockPathname = "/repos";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace }),
  usePathname: () => mockPathname,
}));

import { AuthGuard } from "@/components/auth-guard";
import { AuthProvider, useAuth } from "@/lib/auth-context";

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

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("AuthGuard clevis:unauthorized handling", () => {
  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    mockPathname = "/repos";
    localStorage.setItem(TOKEN_KEY, makeJwt(1, "user@example.com"));

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(
            jsonResponse({ id: 1, email: "user@example.com", name: null, is_workspace_admin: false }),
          );
        }
        if (url.endsWith("/auth/logout")) {
          return Promise.resolve(new Response(null, { status: 204 }));
        }
        if (url.endsWith("/auth/setup-required")) {
          return Promise.resolve(jsonResponse({ setup_required: false }));
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("calls logout() (clearing the token) and redirects to /login on a clevis:unauthorized event", async () => {
    render(
      <AuthProvider>
        <AuthGuard>
          <div>protected content</div>
        </AuthGuard>
      </AuthProvider>,
    );

    await waitFor(() => {
      expect(screen.getByText("protected content")).toBeInTheDocument();
    });

    await act(async () => {
      window.dispatchEvent(new Event("clevis:unauthorized"));
    });

    // logout() clears the stored token synchronously — proves logout() ran, not just a redirect.
    await waitFor(() => {
      expect(localStorage.getItem(TOKEN_KEY)).toBeNull();
    });

    expect(replace).toHaveBeenCalledWith("/login?reason=expired");
  });

  it("does not log out or redirect on a clevis:unauthorized event while on a public route", async () => {
    // e.g. a stale token attached to a best-effort call (invite preview) that 401s: must not
    // force-log-out someone merely viewing a public page.
    mockPathname = "/invite/abc123";

    render(
      <AuthProvider>
        <AuthGuard>
          <div>invite preview</div>
        </AuthGuard>
      </AuthProvider>,
    );

    await waitFor(() => {
      expect(screen.getByText("invite preview")).toBeInTheDocument();
    });

    await act(async () => {
      window.dispatchEvent(new Event("clevis:unauthorized"));
    });

    // Let any incorrect async logout/redirect fire before asserting it didn't.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(localStorage.getItem(TOKEN_KEY)).not.toBeNull();
    expect(replace).not.toHaveBeenCalledWith("/login");
    expect(screen.getByText("invite preview")).toBeInTheDocument();
  });
});

describe("AuthGuard keeps the destination when it sends someone to sign in (#661)", () => {
  const CALLBACK = "/settings/github-callback?installation_id=123&setup_action=install";
  const CALLBACK_NEXT = "%2Fsettings%2Fgithub-callback%3Finstallation_id%3D123%26setup_action%3Dinstall";

  function stubApi(setupRequired: boolean | "fail") {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.resolve(new Response(null, { status: 401 }));
        if (url.endsWith("/auth/setup-required")) {
          return setupRequired === "fail"
            ? Promise.reject(new Error("offline"))
            : Promise.resolve(jsonResponse({ setup_required: setupRequired }));
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
  }

  function renderGuard() {
    render(
      <AuthProvider>
        <AuthGuard>
          <div>protected content</div>
        </AuthGuard>
      </AuthProvider>,
    );
  }

  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    mockPathname = "/settings/github-callback";
    window.history.pushState({}, "", CALLBACK);
  });

  afterEach(() => {
    cleanup();
    window.history.pushState({}, "", "/");
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("redirects a logged-out visitor to /login?next=<path and query>", async () => {
    stubApi(false);
    renderGuard();

    await waitFor(() => expect(replace).toHaveBeenCalledWith(`/login?next=${CALLBACK_NEXT}`));
  });

  it("still goes to /setup on a fresh install (no next)", async () => {
    stubApi(true);
    renderGuard();

    await waitFor(() => expect(replace).toHaveBeenCalledWith("/setup"));
  });

  it("keeps the destination even when the setup check fails", async () => {
    stubApi("fail");
    renderGuard();

    await waitFor(() => expect(replace).toHaveBeenCalledWith(`/login?next=${CALLBACK_NEXT}`));
  });

  it("returns an expired session to the page it died on", async () => {
    localStorage.setItem(TOKEN_KEY, makeJwt(1, "user@example.com"));
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(jsonResponse({ id: 1, email: "user@example.com", name: null, is_workspace_admin: false }));
        }
        if (url.endsWith("/auth/logout")) return Promise.resolve(new Response(null, { status: 204 }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
    renderGuard();
    await waitFor(() => expect(screen.getByText("protected content")).toBeInTheDocument());

    await act(async () => {
      window.dispatchEvent(new Event("clevis:unauthorized"));
    });

    await waitFor(() => expect(replace).toHaveBeenCalledWith(`/login?next=${CALLBACK_NEXT}&reason=expired`));
  });
});

describe("AuthGuard authUnconfirmed banner", () => {
  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    mockPathname = "/repos";
    localStorage.setItem(TOKEN_KEY, makeJwt(1, "user@example.com"));
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("shows a banner once the session can't be confirmed with the server, without blocking the page", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) return Promise.reject(new Error("network down"));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    render(
      <AuthProvider>
        <AuthGuard>
          <div>protected content</div>
        </AuthGuard>
      </AuthProvider>,
    );

    await waitFor(() => expect(screen.getByText("protected content")).toBeInTheDocument());
    expect(screen.queryByText(/couldn.t confirm your session/i)).not.toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    await waitFor(() =>
      expect(screen.getByText(/couldn.t confirm your session/i)).toBeInTheDocument(),
    );
    // Still renders the page — the stale optimistic state is surfaced, not hidden behind it.
    expect(screen.getByText("protected content")).toBeInTheDocument();
  });
});

describe("AuthGuard cookie session check failure (#1690)", () => {
  const originalLocation = window.location;

  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    mockPathname = "/repos";
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
    Object.defineProperty(window, "location", { configurable: true, writable: true, value: originalLocation });
  });

  function renderGuard() {
    render(
      <AuthProvider>
        <AuthGuard>
          <div>protected content</div>
        </AuthGuard>
      </AuthProvider>,
    );
  }

  it("does not send a cookie user to the login page when /auth/me is temporarily unreachable", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let meStatus: number | "down" = "down";
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          if (meStatus === "down") return Promise.reject(new Error("network down"));
          return Promise.resolve(jsonResponse({ id: 7, email: "gh@example.com", name: null, is_workspace_admin: false }));
        }
        if (url.endsWith("/auth/setup-required")) return Promise.resolve(jsonResponse({ setup_required: false }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    renderGuard();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    expect(await screen.findByText(/couldn.t reach the server to check your session/i)).toBeInTheDocument();
    expect(replace).not.toHaveBeenCalled();

    const reload = vi.fn();
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: { ...originalLocation, pathname: "/repos", search: "", reload },
    });
    act(() => {
      screen.getByRole("button", { name: "Retry" }).click();
    });
    expect(reload).toHaveBeenCalled();

    // Connectivity returns: the cookie session is picked up without a trip through /login.
    meStatus = 200;
    await act(async () => {
      window.dispatchEvent(new Event("online"));
    });
    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(replace).not.toHaveBeenCalled();
  });

  it("goes to the login page once the server answers that there is no session", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let meStatus: number | "down" = "down";
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          if (meStatus === "down") return Promise.reject(new Error("network down"));
          return Promise.resolve(new Response(null, { status: 401 }));
        }
        if (url.endsWith("/auth/setup-required")) return Promise.resolve(jsonResponse({ setup_required: false }));
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );

    renderGuard();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(await screen.findByText(/couldn.t reach the server to check your session/i)).toBeInTheDocument();

    meStatus = 401;
    await act(async () => {
      window.dispatchEvent(new Event("online"));
    });
    await waitFor(() => expect(replace).toHaveBeenCalledWith(expect.stringMatching(/^\/login/)));
  });
});

function SetSessionWithInvite() {
  const { setSession } = useAuth();
  return (
    <button
      onClick={() =>
        setSession(makeJwt(1, "user@example.com"), { id: 1, email: "user@example.com", name: null, is_workspace_admin: false }, [
          { org_login: "acme", expires_at: "2030-01-01T00:00:00Z" },
        ])
      }
    >
      trigger setSession
    </button>
  )
}

describe("AuthGuard pending invitations banner", () => {
  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    mockPathname = "/repos";
    localStorage.setItem(TOKEN_KEY, makeJwt(1, "user@example.com"));

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(
            jsonResponse({ id: 1, email: "user@example.com", name: null, is_workspace_admin: false }),
          );
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("shows an informational (non-link) notice naming the org and dismisses it", async () => {
    render(
      <AuthProvider>
        <AuthGuard>
          <SetSessionWithInvite />
        </AuthGuard>
      </AuthProvider>,
    );

    const triggerButton = await screen.findByRole("button", { name: /trigger setSession/i });
    await act(async () => {
      triggerButton.click();
    });

    const notice = await screen.findByText(/pending invite to join.*acme/i);
    // Must never be a link: "logged in as email X" isn't proof of owning inbox X.
    expect(screen.queryByRole("link", { name: /acme/i })).not.toBeInTheDocument();

    await act(async () => {
      screen.getByRole("button", { name: /dismiss/i }).click();
    });

    expect(notice).not.toBeInTheDocument();
  });
});

describe("AuthGuard pending-invitation banner (#1023)", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPathname = "/repos";
    localStorage.setItem(TOKEN_KEY, makeJwt(1, "user@example.com"));
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(
            jsonResponse({ id: 1, email: "user@example.com", name: null, is_workspace_admin: false }),
          );
        }
        if (url.endsWith("/invitations/mine")) {
          return Promise.resolve(
            jsonResponse([{ org_login: "acme", token: "inv-tok", expires_at: "2030-01-01T00:00:00Z" }]),
          );
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("links to each invitation the server still has pending, with no in-memory login state", async () => {
    render(
      <AuthProvider>
        <AuthGuard>
          <div>dashboard</div>
        </AuthGuard>
      </AuthProvider>,
    );

    const link = await screen.findByRole("link", { name: "Accept invitation to acme" });
    expect(link).toHaveAttribute("href", "/invite/inv-tok");
  });
});
