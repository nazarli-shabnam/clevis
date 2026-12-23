import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const replace = vi.fn();

let mockPathname = "/";
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace }),
  usePathname: () => mockPathname,
}));

import { AppSidebar } from "@/components/app-sidebar";
import { invalidateTokens } from "@/lib/query-invalidation";
import { AuthProvider } from "@/lib/auth-context";
import { SidebarProvider, useSidebar } from "@/components/ui/sidebar";

const TOKEN_KEY = "clevis:token";

function b64url(value: object): string {
  return btoa(JSON.stringify(value))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function makeJwt(isWorkspaceAdmin = false): string {
  const header = b64url({ alg: "none", typ: "JWT" });
  const payload = b64url({
    sub: "1",
    email: "user@example.com",
    name: "User",
    is_workspace_admin: isWorkspaceAdmin,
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

function renderSidebar() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return {
    queryClient,
    ...render(
      <QueryClientProvider client={queryClient}>
        <AuthProvider>
          <SidebarProvider>
            <AppSidebar />
          </SidebarProvider>
        </AuthProvider>
      </QueryClientProvider>,
    ),
  };
}

// Mutable per-test fixture for the /me/orgs response; reset in beforeEach.
let orgMemberships: { org_login: string; role: "admin" | "member" }[] = [];
// Mutable per-test fixture for the /me/installations response; reset in beforeEach.
let installations: { id: number; account_login: string; account_type: string; installation_id: number | null; created_at: string }[] = [];
// Mutable per-test fixture for the GET /tokens response (workspace admins only); reset in beforeEach.
let meIsAdmin = false;
let savedTokens: { org: string; label: string | null; created_at: string; updated_at: string }[] = [];
// Mutable per-test fixture for the cockpit response driving the health dot/badge.
let cockpitResponse: {
  latest_score: number | null;
  recent_events: { id: string; type: string; actor: string; actor_avatar: string; repo: string; summary: string; created_at: string }[];
} = { latest_score: null, recent_events: [] };

describe("AppSidebar Invite members button", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPathname = "/";
    replace.mockClear();
    localStorage.setItem(TOKEN_KEY, makeJwt());
    orgMemberships = [];
    installations = [];
    cockpitResponse = { latest_score: null, recent_events: [] };

    vi.stubGlobal(
      "matchMedia",
      vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    );

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(
            jsonResponse({ id: 1, email: "user@example.com", name: "User", is_workspace_admin: false }),
          );
        }
        if (url.endsWith("/me/orgs")) {
          return Promise.resolve(jsonResponse(orgMemberships));
        }
        if (url.endsWith("/me/installations")) {
          return Promise.resolve(jsonResponse(installations));
        }
        if (url.endsWith("/tokens/resolve")) {
          return Promise.resolve(jsonResponse({ detail: "No saved token for this org" }, 404));
        }
        if (url.includes("/me/analytics/cockpit/")) {
          return Promise.resolve(
            jsonResponse({
              repo_count: 0,
              member_count: 0,
              latest_score: cockpitResponse.latest_score,
              score_trend: [],
              recent_events: cockpitResponse.recent_events,
              open_pr_count: 0,
              pr_merge_rate_4w: [],
              commit_activity_4w: [],
              total_cache_size_bytes: 0,
              cache_job_success_rate: 0,
            }),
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

  it("links to the org's members page when a default_org is set and the user is admin there", async () => {
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    localStorage.setItem("default_org", "acme");
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /user/i }));

    const link = await screen.findByRole("link", { name: /invite members/i });
    await waitFor(() => expect(link).toHaveAttribute("href", "/settings/org/acme/members"));
  });

  it("links to Settings when no default_org is set, instead of being a dead disabled button", async () => {
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /guest|user/i }));

    const link = await screen.findByRole("link", { name: /invite members/i });
    expect(link).toHaveAttribute("href", "/settings");
    expect(link).not.toHaveAttribute("disabled");
  });

  it("falls back to the first admin org when default_org is set but the user isn't admin there", async () => {
    orgMemberships = [
      { org_login: "acme", role: "member" },
      { org_login: "widgets-inc", role: "admin" },
    ];
    localStorage.setItem("default_org", "acme");
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /user/i }));

    const link = await screen.findByRole("link", { name: /invite members/i });
    await waitFor(() => expect(link).toHaveAttribute("href", "/settings/org/widgets-inc/members"));
  });

  it("falls back to Settings when default_org is set but the user is admin of no org", async () => {
    orgMemberships = [{ org_login: "acme", role: "member" }];
    localStorage.setItem("default_org", "acme");
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /user/i }));

    const link = await screen.findByRole("link", { name: /invite members/i });
    await waitFor(() => expect(link).toHaveAttribute("href", "/settings"));
  });

  it("offers an Org settings link to an admin of the active org, and none to a plain member (#2050)", async () => {
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    localStorage.setItem("default_org", "acme");
    const { unmount } = renderSidebar();
    const link = await screen.findByRole("link", { name: "Org settings" });
    expect(link).toHaveAttribute("href", "/settings/org/acme/settings");
    unmount();

    orgMemberships = [{ org_login: "acme", role: "member" }];
    renderSidebar();
    await screen.findByRole("link", { name: /collaborators/i });
    expect(screen.queryByRole("link", { name: "Org settings" })).not.toBeInTheDocument();
  });

  it("marks the Org settings link current on an org's settings page (#2050)", async () => {
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    localStorage.setItem("default_org", "acme");
    mockPathname = "/settings/org/acme/settings";
    renderSidebar();
    const link = await screen.findByRole("link", { name: "Org settings" });
    expect(link).toHaveAttribute("aria-current", "page");
    mockPathname = "/";
  });

  it("still sends a plain member to the org's roster from the Collaborators item (#663)", async () => {
    orgMemberships = [{ org_login: "acme", role: "member" }];
    localStorage.setItem("default_org", "acme");
    renderSidebar();

    const link = await screen.findByRole("link", { name: /collaborators/i });
    await waitFor(() => expect(link).toHaveAttribute("href", "/settings/org/acme/members"));
  });
});

describe("AppSidebar health dot and unread badge", () => {
  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    localStorage.setItem(TOKEN_KEY, makeJwt());
    localStorage.setItem("default_org", "acme");
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    installations = [];
    cockpitResponse = { latest_score: null, recent_events: [] };

    vi.stubGlobal(
      "matchMedia",
      vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    );

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(
            jsonResponse({ id: 1, email: "user@example.com", name: "User", is_workspace_admin: false }),
          );
        }
        if (url.endsWith("/me/orgs")) {
          return Promise.resolve(jsonResponse(orgMemberships));
        }
        if (url.endsWith("/me/installations")) {
          return Promise.resolve(jsonResponse(installations));
        }
        if (url.endsWith("/tokens/resolve")) {
          return Promise.resolve(jsonResponse({ detail: "No saved token for this org" }, 404));
        }
        if (url.includes("/me/analytics/cockpit/")) {
          return Promise.resolve(
            jsonResponse({
              repo_count: 0,
              member_count: 0,
              latest_score: cockpitResponse.latest_score,
              score_trend: [],
              recent_events: cockpitResponse.recent_events,
              open_pr_count: 0,
              pr_merge_rate_4w: [],
              commit_activity_4w: [],
              total_cache_size_bytes: 0,
              cache_job_success_rate: 0,
            }),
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

  it("shows no dot when there's no score yet", async () => {
    renderSidebar();
    const link = await screen.findByRole("link", { name: "Health & Security" });
    expect(link.querySelector(".bg-green-400, .bg-yellow-400, .bg-red-400")).toBeNull();
  });

  it("shows a green dot for a high score", async () => {
    cockpitResponse = { latest_score: 90, recent_events: [] };
    renderSidebar();

    // The state is also said in words (#1089): the dot is not the only signal.
    const link = await screen.findByRole("link", { name: /^Health & Security/ });
    await waitFor(() => expect(link.querySelector(".bg-green-400")).not.toBeNull());
    await waitFor(() => expect(link).toHaveTextContent("Security score 90, healthy"));
    expect(link.querySelector("[title]")).toHaveAttribute("title", "Security score 90, healthy");
  });

  it("shows a yellow dot for a mid score", async () => {
    cockpitResponse = { latest_score: 60, recent_events: [] };
    renderSidebar();

    // The state is also said in words (#1089): the dot is not the only signal.
    const link = await screen.findByRole("link", { name: /^Health & Security/ });
    await waitFor(() => expect(link.querySelector(".bg-yellow-400")).not.toBeNull());
    await waitFor(() => expect(link).toHaveTextContent("Security score 60, needs attention"));
    expect(link.querySelector("[title]")).toHaveAttribute("title", "Security score 60, needs attention");
  });

  it("shows a red dot for a low score", async () => {
    cockpitResponse = { latest_score: 20, recent_events: [] };
    renderSidebar();

    // The state is also said in words (#1089): the dot is not the only signal.
    const link = await screen.findByRole("link", { name: /^Health & Security/ });
    await waitFor(() => expect(link.querySelector(".bg-red-400")).not.toBeNull());
    await waitFor(() => expect(link).toHaveTextContent("Security score 20, at risk"));
    expect(link.querySelector("[title]")).toHaveAttribute("title", "Security score 20, at risk");
  });

  it("shows an unread badge counting events newer than the last-seen timestamp", async () => {
    localStorage.setItem("default_org", "acme");
    localStorage.setItem("activity_last_seen_at:org:acme", "2026-07-01T00:00:00Z");
    cockpitResponse = {
      latest_score: null,
      recent_events: [
        { id: "1", type: "PushEvent", actor: "alice", actor_avatar: "", repo: "acme/api", summary: "pushed", created_at: "2026-07-15T00:00:00Z" },
        { id: "2", type: "PushEvent", actor: "bob", actor_avatar: "", repo: "acme/api", summary: "pushed", created_at: "2026-06-01T00:00:00Z" },
      ],
    };
    renderSidebar();

    const link = await screen.findByRole("link", { name: /Activity/ });
    await waitFor(() => expect(link).toHaveTextContent("1"));
  });

  it("does not let another account's last-seen stamp hide this account's unread events (#798)", async () => {
    localStorage.setItem("default_org", "acme");
    // Activity was viewed (just now) for a different account only.
    localStorage.setItem("activity_last_seen_at:org:other", "2026-12-31T00:00:00Z");
    cockpitResponse = {
      latest_score: null,
      recent_events: [
        { id: "1", type: "PushEvent", actor: "alice", actor_avatar: "", repo: "acme/api", summary: "pushed", created_at: "2026-07-15T00:00:00Z" },
      ],
    };
    renderSidebar();

    const link = await screen.findByRole("link", { name: /Activity/ });
    await waitFor(() => expect(link).toHaveTextContent("1"));
  });

  it("still renders when localStorage cannot be read (#591)", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation((key: string) => {
      if (key.startsWith("activity_last_seen_at")) throw new Error("storage blocked");
      return null;
    });
    renderSidebar();

    expect(await screen.findByRole("link", { name: /Activity/ })).toBeInTheDocument();
  });

  it("shows no unread badge when there are no events newer than last-seen", async () => {
    localStorage.setItem("default_org", "acme");
    localStorage.setItem("activity_last_seen_at:org:acme", "2026-07-20T00:00:00Z");
    cockpitResponse = {
      latest_score: null,
      recent_events: [
        { id: "1", type: "PushEvent", actor: "alice", actor_avatar: "", repo: "acme/api", summary: "pushed", created_at: "2026-07-15T00:00:00Z" },
      ],
    };
    renderSidebar();

    await screen.findByRole("link", { name: /Activity/ });
    const link = screen.getByRole("link", { name: /Activity/ });
    await waitFor(() => expect(link.querySelector(".bg-primary\\/20")).toBeNull());
  });
});

describe("AppSidebar coming-soon badges", () => {
  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    localStorage.setItem(TOKEN_KEY, makeJwt());
    orgMemberships = [];
    installations = [];
    cockpitResponse = { latest_score: null, recent_events: [] };

    vi.stubGlobal(
      "matchMedia",
      vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    );

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(
            jsonResponse({ id: 1, email: "user@example.com", name: "User", is_workspace_admin: false }),
          );
        }
        if (url.endsWith("/me/orgs")) {
          return Promise.resolve(jsonResponse(orgMemberships));
        }
        if (url.endsWith("/me/installations")) {
          return Promise.resolve(jsonResponse(installations));
        }
        if (url.endsWith("/tokens/resolve")) {
          return Promise.resolve(jsonResponse({ detail: "No saved token for this org" }, 404));
        }
        if (url.includes("/me/analytics/cockpit/")) {
          return Promise.resolve(
            jsonResponse({
              repo_count: 0,
              member_count: 0,
              latest_score: cockpitResponse.latest_score,
              score_trend: [],
              recent_events: cockpitResponse.recent_events,
              open_pr_count: 0,
              pr_merge_rate_4w: [],
              commit_activity_4w: [],
              total_cache_size_bytes: 0,
              cache_job_success_rate: 0,
            }),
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

  it.each([
    "Overview",
    "Activity",
    "Pull Requests",
    "Releases",
    "Repositories",
    "Actions Cache",
    "Health & Security",
    "Collaborators",
    "Automation",
    "My Work",
  ])(
    "shows no 'Soon' badge on the shipped '%s' nav item",
    async (title) => {
      renderSidebar();
      const link = await screen.findByRole("link", { name: new RegExp(title) });
      expect(link).not.toHaveTextContent("Soon");
    },
  );
});

describe("AppSidebar scope switcher", () => {
  beforeEach(() => {
    localStorage.clear();
    replace.mockClear();
    localStorage.setItem(TOKEN_KEY, makeJwt());
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    installations = [];
    savedTokens = [];
    meIsAdmin = false;
    cockpitResponse = { latest_score: null, recent_events: [] };

    vi.stubGlobal(
      "matchMedia",
      vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    );

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/auth/me")) {
          return Promise.resolve(
            jsonResponse({ id: 1, email: "user@example.com", name: "User", is_workspace_admin: meIsAdmin }),
          );
        }
        if (url.endsWith("/me/orgs")) {
          return Promise.resolve(jsonResponse(orgMemberships));
        }
        if (url.endsWith("/me/installations")) {
          return Promise.resolve(jsonResponse(installations));
        }
        if (url.endsWith("/tokens")) {
          return Promise.resolve(jsonResponse(savedTokens));
        }
        if (url.endsWith("/tokens/resolve")) {
          return Promise.resolve(jsonResponse({ detail: "No saved token for this org" }, 404));
        }
        if (url.includes("/me/analytics/cockpit/")) {
          return Promise.resolve(
            jsonResponse({
              repo_count: 0,
              member_count: 0,
              latest_score: cockpitResponse.latest_score,
              score_trend: [],
              recent_events: cockpitResponse.recent_events,
              open_pr_count: 0,
              pr_merge_rate_4w: [],
              commit_activity_4w: [],
              total_cache_size_bytes: 0,
              cache_job_success_rate: 0,
            }),
          );
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`));
      }),
    );
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it("lists the personal account and org memberships, marking the active scope", async () => {
    installations = [
      { id: 1, account_login: "octocat", account_type: "User", installation_id: 5, created_at: "2026-01-01T00:00:00Z" },
    ];
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /user/i }));

    const acmeRow = await screen.findByRole("button", { name: /acme/i });
    const personalRow = await screen.findByRole("button", { name: /octocat/i });
    expect(acmeRow.querySelector("svg")).not.toBeNull();
    expect(personalRow.querySelector("svg")).toBeNull();
  });

  it("switches the active scope when a different option is selected", async () => {
    installations = [
      { id: 1, account_login: "octocat", account_type: "User", installation_id: 5, created_at: "2026-01-01T00:00:00Z" },
    ];
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /user/i }));
    const personalRow = await screen.findByRole("button", { name: /octocat/i });
    fireEvent.click(personalRow);

    await waitFor(() =>
      expect(localStorage.getItem("active_scope")).toBe(JSON.stringify({ kind: "personal", login: "octocat" })),
    );
  });

  it("shows a connect-personal-account prompt when no personal installation exists", async () => {
    vi.stubEnv("NEXT_PUBLIC_GITHUB_APP_SLUG", "clevis");
    installations = [];
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /user/i }));

    const connectLink = await screen.findByRole("link", { name: /connect your personal github account/i });
    expect(connectLink).toHaveAttribute("href", "https://github.com/apps/clevis/installations/new");
  });

  it("shows a 'Connect account' heading instead of 'Switch account' when there's nothing to switch between", async () => {
    vi.stubEnv("NEXT_PUBLIC_GITHUB_APP_SLUG", "clevis");
    orgMemberships = [];
    installations = [];
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /user/i }));

    await screen.findByRole("link", { name: /connect your personal github account/i });
    expect(screen.getByText("Connect account")).toBeInTheDocument();
    expect(screen.queryByText("Switch account")).not.toBeInTheDocument();
  });

  it("offers 'add another account or org' even when a personal installation already exists", async () => {
    vi.stubEnv("NEXT_PUBLIC_GITHUB_APP_SLUG", "clevis");
    installations = [
      { id: 1, account_login: "octocat", account_type: "User", installation_id: 5, created_at: "2026-01-01T00:00:00Z" },
    ];
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /user/i }));

    const addLink = await screen.findByRole("link", { name: /add another account or org/i });
    expect(addLink).toHaveAttribute("href", "https://github.com/apps/clevis/installations/new");
    // A switchable option (the personal account) exists here, so the original heading holds.
    expect(screen.getByText("Switch account")).toBeInTheDocument();
  });

  it("exposes the profile menu state to assistive tech and closes it on Escape, returning focus", async () => {
    renderSidebar();

    const toggle = screen.getByRole("button", { name: /user/i });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).not.toHaveAttribute("aria-controls");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByText("Sign out")).toBeInTheDocument();
    // aria-controls points at the open panel
    const panel = document.getElementById(toggle.getAttribute("aria-controls")!);
    expect(panel).toContainElement(screen.getByText("Sign out"));

    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(toggle).toHaveAttribute("aria-expanded", "false"));
    expect(screen.queryByText("Sign out")).not.toBeInTheDocument();
    expect(toggle).toHaveFocus();
  });

  it("leaves the menu open when another handler already consumed Escape", async () => {
    renderSidebar();
    const toggle = screen.getByRole("button", { name: /user/i });
    fireEvent.click(toggle);

    const event = new KeyboardEvent("keydown", { key: "Escape", cancelable: true });
    event.preventDefault();
    document.dispatchEvent(event);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
  });

  it("ignores other keys while the profile menu is open", async () => {
    renderSidebar();
    const toggle = screen.getByRole("button", { name: /user/i });
    fireEvent.click(toggle);

    fireEvent.keyDown(document, { key: "a" });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
  });

  it("marks the current account in the switcher and the current page in the nav", async () => {
    orgMemberships = [
      { org_login: "acme", role: "admin" },
      { org_login: "globex", role: "member" },
    ];
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    renderSidebar();

    // usePathname is mocked to "/", so Overview is the current page and nothing else is.
    const overview = await screen.findByRole("link", { name: "Overview" });
    expect(overview).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Health & Security" })).not.toHaveAttribute("aria-current");

    fireEvent.click(screen.getByRole("button", { name: /user/i }));
    // Scoped to the switcher list: the profile toggle's own label also mentions the active org.
    const switcher = (await screen.findByText("Switch account")).parentElement!;
    const options = Array.from(switcher.querySelectorAll("button"));
    const acme = options.find((b) => b.textContent?.includes("acme"))!;
    const globex = options.find((b) => b.textContent?.includes("globex"))!;
    expect(acme).toHaveAttribute("aria-current", "true");
    expect(globex).not.toHaveAttribute("aria-current");
  });

  it("auto-selects the sole org membership as the active scope when nothing is persisted", async () => {
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    installations = [];
    expect(localStorage.getItem("active_scope")).toBeNull();
    renderSidebar();

    await waitFor(() =>
      expect(localStorage.getItem("active_scope")).toBe(
        JSON.stringify({ kind: "org", login: "acme" }),
      ),
    );
  });

  it("auto-selects the first scope for a multi-org user, so no page shows the empty state", async () => {
    orgMemberships = [
      { org_login: "acme", role: "admin" },
      { org_login: "globex", role: "member" },
    ];
    installations = [];
    renderSidebar();

    await waitFor(() =>
      expect(localStorage.getItem("active_scope")).toBe(
        JSON.stringify({ kind: "org", login: "acme" }),
      ),
    );
  });

  it("does not override an already-persisted explicit scope choice", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "globex" }));
    orgMemberships = [
      { org_login: "acme", role: "admin" },
      { org_login: "globex", role: "member" },
    ];
    installations = [];
    renderSidebar();

    // Wait until both scope options render, so the auto-select effect has had its chance.
    fireEvent.click(screen.getByRole("button", { name: /user/i }));
    await waitFor(() => expect(screen.getAllByText(/globex/i).length).toBeGreaterThan(0));
    expect(localStorage.getItem("active_scope")).toBe(
      JSON.stringify({ kind: "org", login: "globex" }),
    );
  });

  it("replaces a stored org scope the user no longer belongs to with the first available one (#903)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "foo" }));
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    installations = [];
    renderSidebar();

    await waitFor(() =>
      expect(localStorage.getItem("active_scope")).toBe(JSON.stringify({ kind: "org", login: "acme" })),
    );
  });

  it("clears a stale stored scope when no scope is available at all (#903)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "foo" }));
    orgMemberships = [];
    installations = [];
    renderSidebar();

    await waitFor(() => expect(localStorage.getItem("active_scope")).toBeNull());
  });

  it("keeps a stored scope whose login differs from the membership only by case (#903)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "Acme" }));
    orgMemberships = [
      { org_login: "globex", role: "member" },
      { org_login: "acme", role: "admin" },
    ];
    installations = [];
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /user/i }));
    await waitFor(() => expect(screen.getAllByText(/globex/i).length).toBeGreaterThan(0));
    expect(localStorage.getItem("active_scope")).toBe(JSON.stringify({ kind: "org", login: "Acme" }));
  });

  it("marks the active scope even when its login differs from the option only by case (#903)", async () => {
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "Acme" }));
    renderSidebar();

    fireEvent.click(await screen.findByRole("button", { name: /user/i }));
    const switcher = (await screen.findByText("Switch account")).parentElement!;
    const acme = Array.from(switcher.querySelectorAll("button")).find((b) => b.textContent?.includes("acme"))!;
    expect(acme).toHaveAttribute("aria-current", "true");
  });

  it("keeps a selected personal installation when the user has several (#903)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "bob" }));
    orgMemberships = [];
    installations = [
      { id: 1, account_login: "alice", account_type: "User", installation_id: 1, created_at: "2026-01-01T00:00:00Z" },
      { id: 2, account_login: "bob", account_type: "User", installation_id: 2, created_at: "2026-01-01T00:00:00Z" },
    ];
    renderSidebar();

    fireEvent.click(await screen.findByRole("button", { name: /user|alice|bob/i }));
    await screen.findByText("Switch account");
    expect(localStorage.getItem("active_scope")).toBe(JSON.stringify({ kind: "personal", login: "bob" }));
  });

  it("keeps an org the workspace admin reaches only through a saved token (#903)", async () => {
    localStorage.setItem(TOKEN_KEY, makeJwt(true));
    meIsAdmin = true;
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "legacy" }));
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    savedTokens = [{ org: "legacy", label: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" }];
    renderSidebar();

    fireEvent.click(await screen.findByRole("button", { name: /user|legacy/i }));
    await screen.findByText("Organization · saved token, not a member");
    expect(localStorage.getItem("active_scope")).toBe(JSON.stringify({ kind: "org", login: "legacy" }));
  });

  it("leaves out the org-only pages for someone with only a personal account (#1025)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "bob" }));
    orgMemberships = [];
    installations = [{ id: 1, account_login: "bob", account_type: "User", installation_id: 5, created_at: "2026-01-01T00:00:00Z" }];
    renderSidebar();

    await waitFor(() => expect(screen.queryByRole("link", { name: "Pull Requests" })).not.toBeInTheDocument());
    expect(screen.queryByRole("link", { name: "Collaborators" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Releases" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Overview" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Repositories" })).toBeInTheDocument();
  });

  it("keeps the org-only pages for a personal scope when the user also belongs to an org (#1025)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "bob" }));
    orgMemberships = [{ org_login: "acme", role: "member" }];
    installations = [{ id: 1, account_login: "bob", account_type: "User", installation_id: 5, created_at: "2026-01-01T00:00:00Z" }];
    renderSidebar();

    expect(await screen.findByRole("link", { name: "Pull Requests" })).toBeInTheDocument();
  });

  it("shows a newly saved token's org in the scope list without a reload (#1109)", async () => {
    localStorage.setItem(TOKEN_KEY, makeJwt(true));
    meIsAdmin = true;
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    savedTokens = [];
    const { queryClient } = renderSidebar();

    fireEvent.click(await screen.findByRole("button", { name: /user/i }));
    await screen.findByText("Switch account");
    expect(screen.queryByText("Organization · saved token, not a member")).not.toBeInTheDocument();

    // What Settings does after PUT /tokens/legacy succeeds.
    savedTokens = [{ org: "legacy", label: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" }];
    invalidateTokens(queryClient);

    await screen.findByText("Organization · saved token, not a member");
  });

  it("offers only the pages that work for an org held through a saved token alone (#1038)", async () => {
    localStorage.setItem(TOKEN_KEY, makeJwt(true));
    meIsAdmin = true;
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "legacy" }));
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    savedTokens = [{ org: "legacy", label: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" }];
    renderSidebar();

    await waitFor(() => expect(screen.queryByRole("link", { name: "Pull Requests" })).not.toBeInTheDocument());
    expect(screen.getByRole("link", { name: "Overview" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Health & Security/ })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Collaborators" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Notifications" })).not.toBeInTheDocument();
  });

  it("refetches memberships before replacing a scope another tab just joined (#903)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "newco" }));
    let orgCalls = 0;
    const base = (globalThis.fetch as ReturnType<typeof vi.fn>).getMockImplementation() as (i: RequestInfo | URL, o?: RequestInit) => Promise<Response>;
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/me/orgs")) {
        orgCalls += 1;
        return Promise.resolve(
          jsonResponse(
            orgCalls === 1
              ? [{ org_login: "acme", role: "admin" }]
              : [
                  { org_login: "acme", role: "admin" },
                  { org_login: "newco", role: "admin" },
                ],
          ),
        );
      }
      return base(input, init);
    });
    renderSidebar();

    await waitFor(() => expect(orgCalls).toBeGreaterThanOrEqual(2));
    fireEvent.click(await screen.findByRole("button", { name: /user/i }));
    const switcher = (await screen.findByText("Switch account")).parentElement!;
    await waitFor(() => {
      const newco = Array.from(switcher.querySelectorAll("button")).find((b) => b.textContent?.includes("newco"));
      expect(newco).toHaveAttribute("aria-current", "true");
    });
    expect(localStorage.getItem("active_scope")).toBe(JSON.stringify({ kind: "org", login: "newco" }));
  });

  it("does not auto-select when the org query fails", async () => {
    orgMemberships = [{ org_login: "acme", role: "admin" }];
    installations = [];
    (globalThis.fetch as ReturnType<typeof vi.fn>).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/me")) {
        return Promise.resolve(
          jsonResponse({ id: 1, email: "user@example.com", name: "User", is_workspace_admin: false }),
        );
      }
      if (url.endsWith("/me/orgs")) return Promise.resolve(jsonResponse({ detail: "boom" }, 500));
      if (url.endsWith("/me/installations")) return Promise.resolve(jsonResponse([]));
      if (url.endsWith("/tokens/resolve")) return Promise.resolve(jsonResponse({}, 404));
      return Promise.reject(new Error(`Unexpected fetch: ${url}`));
    });
    renderSidebar();

    await screen.findByRole("button", { name: /user/i });
    await waitFor(() =>
      expect(globalThis.fetch).toHaveBeenCalledWith(expect.stringContaining("/me/orgs"), expect.anything()),
    );
    expect(localStorage.getItem("active_scope")).toBeNull();
  });
  it("shows the Audit Log nav item only to workspace admins", async () => {
    renderSidebar();
    await screen.findByRole("link", { name: /Overview/ });
    expect(screen.queryByRole("link", { name: /Audit Log/ })).not.toBeInTheDocument();

    cleanup();
    localStorage.setItem(TOKEN_KEY, makeJwt(true));
    renderSidebar();
    const link = await screen.findByRole("link", { name: /Audit Log/ });
    expect(link).not.toHaveTextContent("Soon");
  });

  it("links to the Notifications page for every signed-in user", async () => {
    renderSidebar();
    const link = await screen.findByRole("link", { name: /Notifications/ });
    expect(link).toHaveAttribute("href", "/notifications");
  });
});


describe("AppSidebar mobile sheet", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPathname = "/";
    localStorage.setItem(TOKEN_KEY, makeJwt());
    orgMemberships = [];
    installations = [];
    vi.stubGlobal(
      "matchMedia",
      vi.fn().mockImplementation((query: string) => ({
        matches: false, media: query, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
        addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
      })),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(jsonResponse([]))),
    );
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("closes the mobile nav sheet when the route changes (#1108)", async () => {
    let sidebar!: ReturnType<typeof useSidebar>;
    function Probe() {
      sidebar = useSidebar();
      return <span data-testid="mobile-open">{String(sidebar.openMobile)}</span>;
    }
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (
      <QueryClientProvider client={queryClient}>
        <AuthProvider>
          <SidebarProvider>
            <AppSidebar />
            <Probe />
          </SidebarProvider>
        </AuthProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(tree);

    act(() => sidebar.setOpenMobile(true));
    expect(screen.getByTestId("mobile-open")).toHaveTextContent("true");

    mockPathname = "/repos";
    rerender(tree);

    await waitFor(() => expect(screen.getByTestId("mobile-open")).toHaveTextContent("false"));
  });
});
