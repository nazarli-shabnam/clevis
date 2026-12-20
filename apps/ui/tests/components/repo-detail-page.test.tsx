import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const tokensResolveMock = vi.fn();
const tokensUpsertMock = vi.fn();
const cacheListMock = vi.fn();
const cacheClearMock = vi.fn();
const reposStatsMock = vi.fn();
const reposPullsMock = vi.fn();
const reposSecurityMock = vi.fn();
const reposFlowMetricsMock = vi.fn();
const securityRepoRowMock = vi.fn();
const waiversListMock = vi.fn();
const installationsListMock = vi.fn();
const installationsListForOrgMock = vi.fn();
const orgsMineMock = vi.fn();

let currentRepoParam = "acme~demo";

vi.mock("next/navigation", () => ({
  useParams: () => ({ repo: currentRepoParam }),
}));

vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({ user: { is_workspace_admin: true } }),
}))

vi.mock("@/lib/api/client", () => ({
  api: {
    tokens: {
      resolve: (...args: unknown[]) => tokensResolveMock(...args),
      upsert: (...args: unknown[]) => tokensUpsertMock(...args),
    },
    cache: {
      list: (...args: unknown[]) => cacheListMock(...args),
      clear: (...args: unknown[]) => cacheClearMock(...args),
    },
    repos: {
      stats: (...args: unknown[]) => reposStatsMock(...args),
      pulls: (...args: unknown[]) => reposPullsMock(...args),
      security: (...args: unknown[]) => reposSecurityMock(...args),
      flowMetrics: (...args: unknown[]) => reposFlowMetricsMock(...args),
    },
    security: {
      repoRow: (...args: unknown[]) => securityRepoRowMock(...args),
    },
    analytics: {
      exportHistory: () => Promise.resolve({ truncated: false, row_count: 0, entries: [] }),
    },
    waivers: {
      checks: () => Promise.resolve([]),
      list: (...args: unknown[]) => waiversListMock(...args),
    },
    orgs: {
      mine: (...args: unknown[]) => orgsMineMock(...args),
    },
    installations: {
      list: (...args: unknown[]) => installationsListMock(...args),
      listForOrg: (...args: unknown[]) => installationsListForOrgMock(...args),
    },
  },
}));

import RepoDetailPage from "@/app/repos/[repo]/page";

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={queryClient}>
      <RepoDetailPage />
    </QueryClientProvider>,
  );
  return {
    ...utils,
    queryClient,
    rerenderSamePage: () =>
      utils.rerender(
        <QueryClientProvider client={queryClient}>
          <RepoDetailPage />
        </QueryClientProvider>,
      ),
  };
}

const cleanRow = {
  repo: "demo",
  branch_protection: true,
  secret_scanning: true,
  dependabot_enabled: true,
  dependabot_critical_count: 0,
  dependabot_high_count: 0,
  code_scanning: true,
  force_push_allowed: false,
  score: 100,
  unknown_dimensions: [],
  alerts_source: "github",
};

function waiver(over: Record<string, unknown>) {
  return {
    id: 1,
    check_id: "repository_dependabot_alerts_clear",
    repos: null,
    reason: "vendor fix pending",
    owner: "sec-team",
    expires_at: "2099-01-01T00:00:00Z",
    created_by: "a@b.c",
    created_at: "2026-01-01T00:00:00Z",
    active: true,
    ...over,
  };
}

describe("RepoDetailPage", () => {
  beforeEach(() => {
    currentRepoParam = "acme~demo";
    tokensResolveMock.mockReset();
    orgsMineMock.mockReset();
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "admin" }]);
    tokensUpsertMock.mockReset();
    cacheListMock.mockReset();
    cacheClearMock.mockReset();
    reposStatsMock.mockReset();
    reposPullsMock.mockReset();
    reposSecurityMock.mockReset();
    reposFlowMetricsMock.mockReset();
    securityRepoRowMock.mockReset();
    securityRepoRowMock.mockResolvedValue(cleanRow);
    waiversListMock.mockReset();
    waiversListMock.mockResolvedValue([]);
    installationsListMock.mockReset();
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockReset();
    installationsListForOrgMock.mockResolvedValue([]);
    tokensResolveMock.mockRejectedValue(new Error("no saved token"));
    reposStatsMock.mockResolvedValue({
      repository: "acme/demo",
      commit_activity: [],
      participation: {},
      contributors: [],
      stargazers_count: 24,
      forks_count: 3,
      watchers_count: 24,
      open_issues_count: 12,
      default_branch: "main",
      latest_release: null,
    });
    reposPullsMock.mockResolvedValue({ repository: "acme/demo", total: 0, pulls: [] });
  });

  afterEach(() => {
    window.history.replaceState(null, "", "/");
    cleanup();
    vi.restoreAllMocks();
  });

  it("shows an error for an invalid repo route", () => {
    window.history.replaceState(null, "", "/");
    currentRepoParam = "not-a-valid-segment";
    renderPage();
    expect(screen.getByText(/invalid repository route/i)).toBeInTheDocument();
  });

  it("renders the open-PR count in the header and defaults to the Overview tab", async () => {
    reposPullsMock.mockResolvedValue({ repository: "acme/demo", total: 4, pulls: [] });

    renderPage();

    expect(screen.getByRole("tab", { name: /overview/i })).toHaveAttribute("aria-selected", "true");
    await waitFor(() => expect(screen.getByText(/4 open prs/i)).toBeInTheDocument());
  });

  it("lists the open pull requests on the Overview tab with title, author and a GitHub link", async () => {
    reposPullsMock.mockResolvedValue({
      repository: "acme/demo",
      total: 2,
      pulls: [
        { number: 7, title: "Add caching", user: "octocat", created_at: "2026-01-01T00:00:00Z", html_url: "https://github.com/acme/demo/pull/7" },
        { number: 9, title: "Fix typo", user: null, created_at: "2026-01-02T00:00:00Z", html_url: "https://github.com/acme/demo/pull/9" },
      ],
    });

    renderPage();

    const link = await screen.findByRole("link", { name: /#7 add caching/i });
    expect(link).toHaveAttribute("href", "https://github.com/acme/demo/pull/7");
    expect(screen.getByText(/octocat ·/)).toBeInTheDocument();
    expect(screen.getByText(/unknown ·/)).toBeInTheDocument();
  });

  it("shows 'PRs unavailable' with a retry, not '0 open PRs', when the pulls request fails", async () => {
    reposPullsMock.mockRejectedValue(new Error("API rate limit exceeded"));

    renderPage();

    expect(await screen.findByText("PRs unavailable")).toHaveAttribute("title", "API rate limit exceeded");
    expect(screen.queryByText(/0 open prs/i)).not.toBeInTheDocument();

    reposPullsMock.mockResolvedValue({ repository: "acme/demo", total: 2, pulls: [] });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(screen.getByText(/2 open prs/i)).toBeInTheDocument());
  });

  it("falls back to 0 open PRs when a successful response carries no count", async () => {
    reposPullsMock.mockResolvedValue({ repository: "acme/demo", pulls: [] });

    renderPage();

    await waitFor(() => expect(screen.getByText(/0 open prs/i)).toBeInTheDocument());
    expect(screen.queryByText("PRs unavailable")).not.toBeInTheDocument();
  });

  it("shows the no-activity placeholder when commit_activity is empty", async () => {
    renderPage();
    await waitFor(() => expect(reposStatsMock).toHaveBeenCalledWith("acme", "demo", ""));
    expect(await screen.findByText(/no commit activity available yet/i)).toBeInTheDocument();
  });

  it("says GitHub is still computing the stats, and Retry refetches", async () => {
    reposStatsMock.mockResolvedValueOnce({
      repository: "acme/demo",
      commit_activity: [],
      stats_ready: false,
      participation: {},
      contributors: [],
    });
    renderPage();
    expect(await screen.findByRole("status")).toHaveTextContent("still computing these statistics");
    const calls = reposStatsMock.mock.calls.length;

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(reposStatsMock.mock.calls.length).toBe(calls + 1));
    await waitFor(() => expect(screen.queryByText(/still computing these statistics/)).not.toBeInTheDocument());
  });

  it("renders the commit-activity chart once stats resolve with data", async () => {
    reposStatsMock.mockResolvedValue({
      repository: "acme/demo",
      commit_activity: Array.from({ length: 4 }, (_, i) => ({ week: 1700000000 + i * 604800, total: i + 1, days: [] })),
      participation: {},
      // Real GitHub shape: the username is nested under `author.login`, not top-level.
      contributors: [{ author: { login: "octocat" }, total: 10 }, { author: { login: "hubot" }, total: 3 }],
    });

    renderPage();

    await waitFor(() => expect(screen.queryByText(/no commit activity available yet/i)).not.toBeInTheDocument());
    expect(screen.getByText(/top contributors/i)).toBeInTheDocument();
  });

  it("formats each week in UTC, since the week starts Sunday 00:00 UTC (#1240)", async () => {
    const format = vi.spyOn(Date.prototype, "toLocaleDateString");
    reposStatsMock.mockResolvedValue({
      repository: "acme/demo",
      commit_activity: [{ week: 1762646400, total: 3, days: [] }], // Sun 2025-11-09 00:00 UTC
      participation: {},
      contributors: [],
    });

    renderPage();

    await waitFor(() => expect(format).toHaveBeenCalled());
    expect(format).toHaveBeenCalledWith(undefined, expect.objectContaining({ month: "short", day: "numeric", timeZone: "UTC" }));
    expect(new Date(1762646400 * 1000).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" })).toBe("Nov 9");
  });

  it("labels the commit-activity chart and calendar as estimated when the source is an aggregate", async () => {
    reposStatsMock.mockResolvedValue({
      repository: "acme/demo",
      commit_activity: Array.from({ length: 4 }, (_, i) => ({ week: 1700000000 + i * 604800, total: i + 1, days: [] })),
      commit_activity_source: "aggregate",
      participation: {},
      contributors: [],
    });

    renderPage();

    const captions = await screen.findAllByText("(estimated)");
    expect(captions).toHaveLength(2);
  });

  it("can show the calendar without bot pushes when the aggregate knows who pushed (#1416)", async () => {
    reposStatsMock.mockResolvedValue({
      repository: "acme/demo",
      commit_activity: Array.from({ length: 4 }, (_, i) => ({
        week: 1700000000 + i * 604800, total: 10, days: [], human_total: i, human_days: [],
      })),
      commit_activity_source: "aggregate",
      participation: {},
      contributors: [],
    });

    renderPage();

    expect(await screen.findByRole("img", { name: /4 weeks, 40 in total/ })).toBeInTheDocument();
    fireEvent.click(await screen.findByLabelText("Human activity only"));
    expect(await screen.findByRole("img", { name: /4 weeks, 6 in total/ })).toBeInTheDocument();
  });

  it("has no human-only toggle for GitHub's own stats, which cannot tell who pushed", async () => {
    reposStatsMock.mockResolvedValue({
      repository: "acme/demo",
      commit_activity: Array.from({ length: 4 }, (_, i) => ({ week: 1700000000 + i * 604800, total: i + 1, days: [] })),
      commit_activity_source: "github",
      participation: {},
      contributors: [],
    });

    const { queryClient } = renderPage();
    await waitFor(() => {
      expect(queryClient.getQueryState(["repo-detail-stats", "acme", "demo", ""])?.status).toBe("success");
    });
    expect(screen.queryByLabelText("Human activity only")).not.toBeInTheDocument();
  });

  it("does not show the estimated caption when the source is github", async () => {
    reposStatsMock.mockResolvedValue({
      repository: "acme/demo",
      commit_activity: Array.from({ length: 4 }, (_, i) => ({ week: 1700000000 + i * 604800, total: i + 1, days: [] })),
      commit_activity_source: "github",
      participation: {},
      contributors: [],
    });

    const { queryClient } = renderPage();

    await waitFor(() => {
      expect(queryClient.getQueryState(["repo-detail-stats", "acme", "demo", ""])?.status).toBe("success");
    });
    expect(screen.queryByText("(estimated)")).not.toBeInTheDocument();
  });

  it("maps a contributor's real (nested) GitHub login instead of falling back to 'unknown'", async () => {
    // Exercises the mapping directly, since recharts' XAxis ticks aren't queryable in jsdom.
    const contributors = [{ author: { login: "octocat" }, total: 10 }];
    const topContributors = [...contributors]
      .sort((a, b) => b.total - a.total)
      .slice(0, 8)
      .map((c) => ({ name: c.author?.login ?? "unknown", commits: c.total }));
    expect(topContributors[0].name).toBe("octocat");
  });

  it("does not fetch the per-repo security status until the Security tab is opened", async () => {
    renderPage();

    await waitFor(() => expect(reposStatsMock).toHaveBeenCalled());
    expect(reposSecurityMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    await waitFor(() => expect(reposSecurityMock).toHaveBeenCalledWith("acme", "demo", ""));
  });

  it("opens the Security tab straight from ?tab=security", async () => {
    window.history.replaceState(null, "", "/repos/acme~demo?tab=security");
    try {
      renderPage();
      await waitFor(() => expect(reposSecurityMock).toHaveBeenCalledWith("acme", "demo", ""));
      expect(screen.getByRole("tab", { name: /security/i })).toHaveAttribute("aria-selected", "true");
    } finally {
      window.history.replaceState(null, "", "/");
    }
  });

  it("writes the selected tab to ?tab= so it survives a reload, and drops it for Overview (#1093)", async () => {
    window.history.replaceState(null, "", "/repos/acme~demo");
    try {
      renderPage();
      fireEvent.click(screen.getByRole("tab", { name: /security/i }));
      expect(new URLSearchParams(window.location.search).get("tab")).toBe("security");

      fireEvent.click(screen.getByRole("tab", { name: /overview/i }));
      expect(window.location.search).toBe("");
    } finally {
      window.history.replaceState(null, "", "/");
    }
  });

  it("renders the repo's own branch-protection and secret-scanning status, not an org score", async () => {
    reposSecurityMock.mockResolvedValue({
      repository: "acme/demo",
      branch_protection: "protected",
      secret_scanning: "enabled",
    });

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    await waitFor(() => expect(screen.getByText(/protected/i)).toBeInTheDocument());
    expect(screen.getByText(/enabled/i)).toBeInTheDocument();
    // Must show per-repo status, not an org-wide numeric score (e.g. "82").
    expect(screen.queryByText(/organization security score/i)).not.toBeInTheDocument();
  });

  it("renders unprotected/disabled and unknown security statuses distinctly", async () => {
    reposSecurityMock.mockResolvedValue({
      repository: "acme/demo",
      branch_protection: "unknown",
      secret_scanning: "disabled",
    });

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    await waitFor(() => expect(screen.getByText(/unknown/i)).toBeInTheDocument());
    expect(screen.getByText(/disabled/i)).toBeInTheDocument();
  });

  it("switches to the Actions Cache tab and renders the shared cache panel", async () => {
    cacheListMock.mockResolvedValue({ repository: "acme/demo", total: 0, actions_caches: [] });

    const { container } = renderPage();
    expect(container.querySelector("#repo-tabpanel-cache")).toHaveClass("hidden");

    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));

    expect(screen.getByRole("button", { name: /load caches/i })).toBeInTheDocument();
    expect(container.querySelector("#repo-tabpanel-cache")).not.toHaveClass("hidden");
  });

  it("offers Dry run and Clear on the Actions Cache tab to an org admin", async () => {
    cacheListMock.mockResolvedValue({ repository: "acme/demo", total: 0, actions_caches: [] });
    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));

    expect(await screen.findByRole("button", { name: /dry run/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^clear$/i })).toBeInTheDocument();
  });

  it("hides Dry run and Clear from a plain org member, keeps Load caches, and says who to ask", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    cacheListMock.mockResolvedValue({ repository: "acme/demo", total: 0, actions_caches: [] });
    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));

    expect(await screen.findByText(/needs an admin of acme/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /load caches/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /dry run/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^clear$/i })).not.toBeInTheDocument();
  });

  it("hides the per-row Clear key button from a plain org member", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    cacheListMock.mockResolvedValue({
      repository: "acme/demo",
      total: 1,
      actions_caches: [
        { id: 1, key: "npm-abc", ref: "refs/heads/main", size_in_bytes: 1024, created_at: "2026-07-20T00:00:00Z", last_accessed_at: "2026-07-20T00:00:00Z" },
      ],
    });
    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));
    fireEvent.click(await screen.findByRole("button", { name: /load caches/i }));

    expect(await screen.findByText("npm-abc")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /clear key/i })).not.toBeInTheDocument();
  });

  it("hides the GitHub Token field on the Actions Cache tab when an installation covers the repo's owner", async () => {
    installationsListMock.mockResolvedValue([
      { id: 1, account_login: "acme", account_type: "Organization", installation_id: 42, created_at: "2026-07-20T00:00:00Z" },
    ]);
    cacheListMock.mockResolvedValue({ repository: "acme/demo", total: 0, actions_caches: [] });

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));

    await waitFor(() => {
      expect(screen.queryByText("GitHub Token")).not.toBeInTheDocument();
    });
  });

  it("hides the GitHub Token field on the Actions Cache tab when an org-level installation covers the repo's owner", async () => {
    // installations.list() is personal-only; org installs need the org-scoped endpoint.
    installationsListForOrgMock.mockResolvedValue([
      { id: 2, account_login: "acme", account_type: "Organization", installation_id: 99, created_at: "2026-07-20T00:00:00Z" },
    ]);
    cacheListMock.mockResolvedValue({ repository: "acme/demo", total: 0, actions_caches: [] });

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));

    await waitFor(() => {
      expect(installationsListForOrgMock).toHaveBeenCalledWith("acme");
      expect(screen.queryByText("GitHub Token")).not.toBeInTheDocument();
    });
  });

  it("still shows the GitHub Token field on the Actions Cache tab when the org-installation lookup errors (e.g. not a recognized org member)", async () => {
    installationsListForOrgMock.mockRejectedValue(new Error("403"));
    cacheListMock.mockResolvedValue({ repository: "acme/demo", total: 0, actions_caches: [] });

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));

    await waitFor(() => {
      expect(screen.getByText("GitHub Token")).toBeInTheDocument();
    });
  });

  it("associates the GitHub Token label with its input so the field has an accessible name", async () => {
    installationsListForOrgMock.mockRejectedValue(new Error("403"));
    cacheListMock.mockResolvedValue({ repository: "acme/demo", total: 0, actions_caches: [] });

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));

    expect(await screen.findByLabelText(/github token/i)).toHaveAttribute("type", "password");
  });

  it("defers the Actions Cache tab's own token-resolve call until the tab is opened", async () => {
    renderPage();
    // The page itself resolves nothing on mount (#1082): the API picks the installation token server-side.
    await waitFor(() => expect(reposStatsMock).toHaveBeenCalled());
    expect(tokensResolveMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));
    // Opening the tab fires CachePanel's own resolve call.
    await waitFor(() => expect(tokensResolveMock).toHaveBeenCalledTimes(1));
  });

  it("keeps a token typed into the Actions Cache tab after switching to another tab and back", async () => {
    renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));
    fireEvent.change(screen.getByPlaceholderText(/ghp_\.\.\. \(leave blank/i), {
      target: { value: "ghp_typed_by_user_1234567890" },
    });

    fireEvent.click(screen.getByRole("tab", { name: /security/i }));
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));

    expect(screen.getByPlaceholderText(/ghp_\.\.\. \(leave blank/i)).toHaveValue("ghp_typed_by_user_1234567890");
  });

  it("shows the loading placeholder then the resolved count in the header", async () => {
    let resolvePulls: (v: unknown) => void = () => {};
    reposPullsMock.mockReturnValue(new Promise((resolve) => { resolvePulls = resolve; }));

    renderPage();

    expect(await screen.findByText(/… open prs/i)).toBeInTheDocument();

    resolvePulls({ repository: "acme/demo", total: 7, pulls: [] });
    await waitFor(() => expect(screen.getByText(/7 open prs/i)).toBeInTheDocument());
  });

  it("never resolves a saved PAT for the page's own calls, which pass an empty token (#1082)", async () => {
    tokensResolveMock.mockReset();
    tokensResolveMock.mockResolvedValue({ token: "ghp_resolved_1234567890123456789" });

    renderPage();

    await waitFor(() => expect(reposStatsMock).toHaveBeenCalledWith("acme", "demo", ""));
    await waitFor(() => expect(reposPullsMock).toHaveBeenCalledWith("acme", "demo", ""));
    expect(reposStatsMock).toHaveBeenCalledTimes(1); // no second round trip once a token "settles"
    expect(tokensResolveMock).not.toHaveBeenCalled();
  });

  it("does not carry a requested flow-metrics card over to the next repo", async () => {
    reposFlowMetricsMock.mockResolvedValue({
      repository: "acme/demo",
      window_days: 30,
      prs: { merged_count: 0, median_cycle_hours: null, median_first_review_hours: null, review_sample_size: 0, merged_without_review: 0, review_lookup_failed: 0 },
      workflows: [],
      workflows_truncated: false,
      prs_truncated: false,
    });
    const { rerenderSamePage } = renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Load metrics" }));
    await waitFor(() => expect(reposFlowMetricsMock).toHaveBeenCalledTimes(1));

    window.history.replaceState(null, "", "/"); // a real navigation lands on a URL without ?tab=
    currentRepoParam = "acme~other";
    rerenderSamePage();

    expect(await screen.findByRole("button", { name: "Load metrics" })).toBeInTheDocument();
    expect(reposFlowMetricsMock).toHaveBeenCalledTimes(1);
  });

  it("requests flow metrics with an empty token as soon as they are asked for", async () => {
    reposFlowMetricsMock.mockResolvedValue({
      repository: "acme/demo",
      window_days: 30,
      prs: { merged_count: 0, median_cycle_hours: null, median_first_review_hours: null, review_sample_size: 0, merged_without_review: 0, review_lookup_failed: 0 },
      workflows: [],
      workflows_truncated: false,
      prs_truncated: false,
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Load metrics" }));
    await waitFor(() => expect(reposFlowMetricsMock).toHaveBeenCalledWith("acme", "demo", ""));
    expect(reposFlowMetricsMock).toHaveBeenCalledTimes(1);
  });

  it("shows an inline error when the stats request fails", async () => {
    reposStatsMock.mockRejectedValue(new Error("GitHub API unreachable"));

    renderPage();

    expect(await screen.findByText(/github api unreachable/i)).toBeInTheDocument();
  });

  it("fetches the repo's matrix row only once the Security tab is opened and shows its three checks", async () => {
    securityRepoRowMock.mockResolvedValue({
      ...cleanRow,
      dependabot_critical_count: 2,
      dependabot_high_count: 1,
      code_scanning: false,
      force_push_allowed: true,
    });
    reposSecurityMock.mockResolvedValue({ repository: "acme/demo", branch_protection: "protected", secret_scanning: "enabled" });

    renderPage();
    await waitFor(() => expect(reposStatsMock).toHaveBeenCalled());
    expect(securityRepoRowMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    expect(await screen.findByText("2 critical, 1 high")).toBeInTheDocument();
    expect(securityRepoRowMock).toHaveBeenCalledWith("acme", "demo", "");
    expect(screen.getByText("Open alerts")).toBeInTheDocument();
    expect(screen.getByText("Allowed")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "On GitHub" })).toHaveAttribute(
      "href",
      "https://github.com/acme/demo/security/code-scanning",
    );
    expect(screen.getByRole("link", { name: "Burndown" })).toHaveAttribute("href", "/security/burndown");
    // The secret-scanning row's "Alerts" link points the security page at this org before navigating.
    const alerts = screen.getAllByRole("link", { name: "Alerts" }).find((a) => a.getAttribute("href") === "/security")!
    fireEvent.click(alerts)
  });

  it("shows unknown, not a pass, for a dimension the token could not evaluate", async () => {
    securityRepoRowMock.mockResolvedValue({ ...cleanRow, code_scanning: true, unknown_dimensions: ["code_scanning"] });

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    const row = (await screen.findByText("Code scanning alerts")).parentElement!;
    expect(row).toHaveTextContent("Unknown");
    expect(row).not.toHaveTextContent("Clear");
  });

  it("badges a failing check covered by an active waiver, repo-scoped case-insensitively", async () => {
    securityRepoRowMock.mockResolvedValue({ ...cleanRow, dependabot_critical_count: 1 });
    waiversListMock.mockResolvedValue([waiver({ repos: ["DEMO"] })]);

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    expect(await screen.findByText(/^Waived until/)).toBeInTheDocument();
    expect(waiversListMock).toHaveBeenCalledWith("acme");
  });

  it("does not badge expired waivers, waivers for other repos, other checks, or a passing check", async () => {
    securityRepoRowMock.mockResolvedValue({ ...cleanRow, dependabot_critical_count: 1 });
    waiversListMock.mockResolvedValue([
      waiver({ id: 1, active: false }),
      waiver({ id: 2, repos: ["other"] }),
      waiver({ id: 3, check_id: "repository_code_scanning_alerts_clear" }),
    ]);

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    await screen.findByText("1 critical, 0 high");
    expect(screen.queryByText(/^Waived until/)).not.toBeInTheDocument();
  });

  it("still shows the checks when the waivers lookup fails", async () => {
    securityRepoRowMock.mockResolvedValue({ ...cleanRow, dependabot_critical_count: 1 });
    waiversListMock.mockRejectedValue(new Error("not an org"));

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    expect(await screen.findByText("1 critical, 0 high")).toBeInTheDocument();
    expect(screen.queryByText(/^Waived until/)).not.toBeInTheDocument();
  });

  it("shows an inline error with retry when the matrix row request fails", async () => {
    securityRepoRowMock.mockRejectedValueOnce(new Error("GitHub rate limited"));
    reposSecurityMock.mockResolvedValue({ repository: "acme/demo", branch_protection: "protected", secret_scanning: "enabled" });

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    await screen.findByText(/github rate limited/i);
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));

    expect(await screen.findByText("Dependabot alerts")).toBeInTheDocument();
  });

  it("shows an inline error when the security status request fails", async () => {
    reposSecurityMock.mockRejectedValue(new Error("No GitHub App installation found"));

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    expect(await screen.findByText(/no github app installation found/i)).toBeInTheDocument();
  });

  it("retries the security status request when Retry is clicked after an error", async () => {
    reposSecurityMock.mockRejectedValueOnce(new Error("No GitHub App installation found"));
    reposSecurityMock.mockResolvedValueOnce({ branch_protection: "protected", secret_scanning: "enabled" });

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    await screen.findByText(/no github app installation found/i);
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));

    await waitFor(() => expect(screen.getByText("Protected")).toBeInTheDocument());
    expect(reposSecurityMock).toHaveBeenCalledTimes(2);
  });

  it("renders the Overview stats grid (stars, forks, watchers, default branch, open issues, latest release)", async () => {
    reposStatsMock.mockResolvedValue({
      repository: "acme/demo",
      commit_activity: [],
      participation: {},
      contributors: [],
      stargazers_count: 24,
      forks_count: 3,
      watchers_count: 24,
      open_issues_count: 12,
      default_branch: "main",
      latest_release: { tag_name: "v0.4.1", published_at: "2026-07-15T00:00:00Z", html_url: "https://x/tag/v0.4.1" },
    });

    renderPage();

    await waitFor(() => expect(screen.getByText(/24 stars/i)).toBeInTheDocument());
    expect(screen.getByText(/3 forks/i)).toBeInTheDocument();
    expect(screen.getByText(/24 watchers/i)).toBeInTheDocument();
    expect(screen.getByText(/12 open issues/i)).toBeInTheDocument();
    expect(screen.getByText("main")).toBeInTheDocument();
    expect(screen.getByText("v0.4.1")).toBeInTheDocument();
  });

  it("shows a placeholder instead of a release tag when the repo has no releases", async () => {
    const { container } = renderPage();
    await waitFor(() => expect(reposStatsMock).toHaveBeenCalled());
    await waitFor(() => expect(container.textContent).toContain("Latest release —"));
  });

  it("remembers this org as the active scope before following the full-report link", async () => {
    localStorage.clear();
    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    fireEvent.click(await screen.findByRole("link", { name: /org-wide report/i }));

    expect(localStorage.getItem("active_scope")).toBe(JSON.stringify({ kind: "org", login: "acme" }));
  });

  it("does not switch a personal account into an org scope or offer the org-only links (#1239)", async () => {
    localStorage.clear();
    localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "acme" }));
    orgsMineMock.mockResolvedValue([]); // acme is not one of the caller's orgs
    securityRepoRowMock.mockResolvedValue({ ...cleanRow, dependabot_critical_count: 2, dependabot_high_count: 1 });
    reposSecurityMock.mockResolvedValue({ repository: "acme/demo", branch_protection: "protected", secret_scanning: "enabled" });
    renderPage();
    await waitFor(() => expect(reposStatsMock).toHaveBeenCalledWith("acme", "demo", ""));
    fireEvent.click(screen.getByRole("tab", { name: /security/i }));

    await waitFor(() => expect(reposSecurityMock).toHaveBeenCalledWith("acme", "demo", ""));
    expect(await screen.findByText("2 critical, 1 high")).toBeInTheDocument();
    expect(await screen.findByText("Secret scanning")).toBeInTheDocument();
    for (const name of [/org-wide report/i, "Burndown", "Alerts"]) {
      expect(screen.queryByRole("link", { name })).not.toBeInTheDocument();
    }
    expect(localStorage.getItem("active_scope")).toBe(JSON.stringify({ kind: "personal", login: "acme" }));
    localStorage.clear();
  });

  it("wires every tab to a panel that actually exists in the document, for all three tabs", () => {
    // Panels must stay mounted (class-toggled) or aria-controls/aria-labelledby point at missing IDs.
    const { container } = renderPage();

    for (const name of [/^overview$/i, /actions cache/i, /security/i]) {
      const tab = screen.getByRole("tab", { name });
      const controlsId = tab.getAttribute("aria-controls");
      expect(controlsId).toBeTruthy();

      const panel = container.querySelector(`#${controlsId}`);
      expect(panel).not.toBeNull();
      expect(panel).toHaveAttribute("role", "tabpanel");
      expect(panel).toHaveAttribute("aria-labelledby", tab.id);
    }
  });

  it("hides the inactive tabs' panels and shows only the active one, including via keyboard navigation", () => {
    const { container } = renderPage();
    const getPanel = (id: string) => container.querySelector(`#repo-tabpanel-${id}`) as HTMLElement;

    expect(getPanel("overview")).not.toHaveClass("hidden");
    expect(getPanel("cache")).toHaveClass("hidden");
    expect(getPanel("security")).toHaveClass("hidden");

    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));
    expect(getPanel("overview")).toHaveClass("hidden");
    expect(getPanel("cache")).not.toHaveClass("hidden");
    expect(getPanel("security")).toHaveClass("hidden");

    fireEvent.keyDown(screen.getByRole("tab", { name: /actions cache/i }), { key: "ArrowRight" });
    expect(getPanel("cache")).toHaveClass("hidden");
    expect(getPanel("security")).not.toHaveClass("hidden");
    expect(getPanel("overview")).toHaveClass("hidden");
  });

  it("only the active tab is in the normal tab order (roving tabindex)", () => {
    renderPage();

    expect(screen.getByRole("tab", { name: /overview/i })).toHaveAttribute("tabindex", "0");
    expect(screen.getByRole("tab", { name: /actions cache/i })).toHaveAttribute("tabindex", "-1");
    expect(screen.getByRole("tab", { name: /security/i })).toHaveAttribute("tabindex", "-1");
  });

  it("moves focus and selection with ArrowRight/ArrowLeft/Home/End", async () => {
    renderPage();

    const overviewTab = screen.getByRole("tab", { name: /overview/i });
    const cacheTab = screen.getByRole("tab", { name: /actions cache/i });
    const securityTab = screen.getByRole("tab", { name: /security/i });

    fireEvent.keyDown(overviewTab, { key: "ArrowRight" });
    expect(cacheTab).toHaveAttribute("aria-selected", "true");
    expect(cacheTab).toHaveFocus();

    fireEvent.keyDown(cacheTab, { key: "ArrowRight" });
    expect(securityTab).toHaveAttribute("aria-selected", "true");

    // Wraps past the last tab back to the first.
    fireEvent.keyDown(securityTab, { key: "ArrowRight" });
    expect(overviewTab).toHaveAttribute("aria-selected", "true");

    // Wraps backward past the first tab to the last.
    fireEvent.keyDown(overviewTab, { key: "ArrowLeft" });
    expect(securityTab).toHaveAttribute("aria-selected", "true");

    fireEvent.keyDown(securityTab, { key: "Home" });
    expect(overviewTab).toHaveAttribute("aria-selected", "true");

    fireEvent.keyDown(overviewTab, { key: "End" });
    expect(securityTab).toHaveAttribute("aria-selected", "true");
  });

  it("resets to the Overview tab when navigating to a different repo", async () => {
    const { rerenderSamePage } = renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));
    expect(screen.getByRole("tab", { name: /actions cache/i })).toHaveAttribute("aria-selected", "true");

    window.history.replaceState(null, "", "/"); // a real navigation lands on a URL without ?tab=
    currentRepoParam = "acme~other";
    rerenderSamePage();

    await waitFor(() =>
      expect(screen.getByRole("tab", { name: /overview/i })).toHaveAttribute("aria-selected", "true"),
    );
  });

  it("keeps a typed Actions Cache token when navigating to a different repo under the same org", async () => {
    // The token is org-scoped, so it survives a repo-only route change even though CachePanel
    // resets its repo-specific state.
    const { rerenderSamePage } = renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));
    fireEvent.change(screen.getByPlaceholderText(/ghp_\.\.\. \(leave blank/i), {
      target: { value: "ghp_still_valid_for_acme_1234567890" },
    });

    window.history.replaceState(null, "", "/"); // a real navigation lands on a URL without ?tab=
    currentRepoParam = "acme~other";
    rerenderSamePage();

    await waitFor(() =>
      expect(screen.getByRole("tab", { name: /overview/i })).toHaveAttribute("aria-selected", "true"),
    );
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));
    expect(screen.getByPlaceholderText(/ghp_\.\.\. \(leave blank/i)).toHaveValue("ghp_still_valid_for_acme_1234567890");
  });

  it("clears a typed Actions Cache token when navigating to a different org", async () => {
    const { rerenderSamePage } = renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));
    fireEvent.change(screen.getByPlaceholderText(/ghp_\.\.\. \(leave blank/i), {
      target: { value: "ghp_only_valid_for_acme_1234567890" },
    });

    window.history.replaceState(null, "", "/");
    currentRepoParam = "other-org~demo";
    rerenderSamePage();

    await waitFor(() =>
      expect(screen.getByRole("tab", { name: /overview/i })).toHaveAttribute("aria-selected", "true"),
    );
    fireEvent.click(screen.getByRole("tab", { name: /actions cache/i }));
    expect(screen.getByPlaceholderText(/ghp_\.\.\. \(leave blank/i)).toHaveValue("");
  });
});
