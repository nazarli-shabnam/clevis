import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const tokensResolveMock = vi.fn();
const cockpitMock = vi.fn();
const myViewMock = vi.fn();
const actionsUsageMock = vi.fn();
const cacheHistoryMock = vi.fn();
const orgsMineMock = vi.fn();
const installationsListForOrgMock = vi.fn();
const installationsListMock = vi.fn();
const activitySummaryMock = vi.fn();
const latestScanMock = vi.fn();
const changesMock = vi.fn();
const targetScoreMock = vi.fn();

let authUser: { id: number } | null = { id: 1 };
vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({ user: authUser }),
}));

vi.mock("@/lib/api/client", () => ({
  api: {
    tokens: {
      resolve: (...args: unknown[]) => tokensResolveMock(...args),
    },
    analytics: {
      cockpit: (...args: unknown[]) => cockpitMock(...args),
      myView: (...args: unknown[]) => myViewMock(...args),
      actionsUsage: (...args: unknown[]) => actionsUsageMock(...args),
      cacheHistory: (...args: unknown[]) => cacheHistoryMock(...args),
      latestScan: (...args: unknown[]) => latestScanMock(...args),
      changes: (...args: unknown[]) => changesMock(...args),
    },
    orgs: {
      mine: (...args: unknown[]) => orgsMineMock(...args),
      targetScore: (...args: unknown[]) => targetScoreMock(...args),
    },
    installations: {
      list: (...args: unknown[]) => installationsListMock(...args),
      listForOrg: (...args: unknown[]) => installationsListForOrgMock(...args),
    },
    invitations: { list: vi.fn().mockResolvedValue([]) },
    github: { activitySummary: (...args: unknown[]) => activitySummaryMock(...args) },
  },
  openActivityStream: () => new Promise(() => {}),
}));

import OverviewPage from "@/app/page";

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <QueryClientProvider client={queryClient}>
      <OverviewPage />
    </QueryClientProvider>,
  );
  return { ...result, queryClient };
}

const EMPTY_COCKPIT = {
  repo_count: 0,
  member_count: 0,
  latest_score: null,
  score_trend: [],
  recent_events: [],
  open_pr_count: 0,
  pr_merge_rate_4w: [],
  commit_activity_4w: [],
  total_cache_size_bytes: 0,
  cache_job_success_rate: 0,
  at_risk_repos: [],
  milestones: [],
  pr_cycle_time_8w: [],
  release_cadence_4w: [],
  commit_activity_source: "github" as const,
  recent_events_source: "github" as const,
  recent_events_stale: false,
  degraded: false,
};

const EMPTY_MY_VIEW = {
  my_open_prs: [],
  review_requests: [],
  assigned_issues: [],
  identity_unresolved: false,
  my_open_prs_total: 0,
  review_requests_total: 0,
  assigned_issues_total: 0,
};

describe("OverviewPage cockpit", () => {
  beforeEach(() => {
    tokensResolveMock.mockReset();
    activitySummaryMock.mockReset();
    activitySummaryMock.mockResolvedValue({ org: "acme", days: 7, connected: false, generated_at: "2026-01-01T00:00:00Z", totals: [] });
    cockpitMock.mockReset();
    latestScanMock.mockReset();
    latestScanMock.mockRejectedValue(new Error("none"));
    changesMock.mockReset();
    targetScoreMock.mockReset();
    targetScoreMock.mockResolvedValue({ target: null });
    changesMock.mockRejectedValue(new Error("none"));
    myViewMock.mockReset();
    actionsUsageMock.mockReset();
    cacheHistoryMock.mockReset();
    cacheHistoryMock.mockRejectedValue(new Error("no history"));
    orgsMineMock.mockReset();
    orgsMineMock.mockResolvedValue([]);
    installationsListMock.mockReset();
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockReset();
    installationsListForOrgMock.mockResolvedValue([
      { id: 1, account_login: "acme", account_type: "Organization", installation_id: 42, created_at: "2026-01-01T00:00:00Z", permissions_synced_at: "2026-09-01T00:00:00Z", blocked_features: [] },
    ]);
    myViewMock.mockResolvedValue(EMPTY_MY_VIEW);
    // Default: Actions-usage fails (App lacks billing permission), so the card is absent.
    actionsUsageMock.mockRejectedValue(new Error("GitHub API error: 400"));
    authUser = { id: 1 };
    localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("shows Configure links for all 4 stat cards when no org is configured", async () => {
    renderPage();

    await waitFor(() => {
      expect(screen.getAllByText("Configure →")).toHaveLength(4);
    });

    expect(tokensResolveMock).not.toHaveBeenCalled();
    expect(cockpitMock).not.toHaveBeenCalled();

    // Each card's "Configure →" must route to the page it represents, not all to /security.
    const expectedHrefs: Record<string, string> = {
      Repositories: "/repos",
      "Open PRs": "/pulls",
      "Security Score": "/security",
      // No org configured + no admin membership resolves to /settings.
      "Team Members": "/settings",
    };
    for (const [label, href] of Object.entries(expectedHrefs)) {
      // getByRole, since "Security Score" also appears as a plain chart heading.
      const card = screen.getByRole("link", { name: new RegExp(label) });
      expect(card).toHaveAttribute("href", href);
    }
  });

  it("does not show 'Nothing here right now' while My View is still pending (#796)", async () => {
    localStorage.setItem("default_org", "acme");
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);
    myViewMock.mockReturnValue(new Promise(() => {})); // never settles

    renderPage();

    await waitFor(() => expect(myViewMock).toHaveBeenCalledWith("acme"));
    expect(tokensResolveMock).not.toHaveBeenCalled();
    expect(screen.queryByText(/Nothing here right now/)).not.toBeInTheDocument();
  });

  it("fires a single cockpit call (no waterfall) and renders real values for all 4 cards", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      repo_count: 12,
      open_pr_count: 5,
      latest_score: 87,
      score_trend: [70, 80, 87],
      member_count: 9,
    });

    renderPage();

    await waitFor(() => {
      expect(cockpitMock).toHaveBeenCalledWith("acme");
    });

    await waitFor(() => {
      expect(screen.getByText("12")).toBeInTheDocument();
      expect(screen.getByText("5")).toBeInTheDocument();
      expect(screen.getByText("87")).toBeInTheDocument();
      expect(screen.getByText("9")).toBeInTheDocument();
    });

    expect(screen.queryAllByText("Configure →")).toHaveLength(0);
    // A single cockpit call once token-resolve settles, not a second waterfalled fetch.
    expect(cockpitMock).toHaveBeenCalledTimes(1);
  });

  it("shows the Actions cache size and clear success rate, both linking to the /caches page", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, total_cache_size_bytes: 3 * 1024 * 1024, cache_job_success_rate: 0.75 });

    renderPage();

    expect(await screen.findByText("3.0 MB")).toBeInTheDocument();
    expect(screen.getByText("Actions cache in use")).toBeInTheDocument();
    expect(screen.getByText("Cache clears succeeded")).toBeInTheDocument();
    expect(screen.getByText("75%")).toBeInTheDocument();
    expect(screen.getByText("Actions cache in use").closest("a")).toHaveAttribute("href", "/caches");
    expect(screen.getByText("Cache clears succeeded").closest("a")).toHaveAttribute("href", "/caches");
  });

  it("hides the clear success-rate card when there are no finished clear jobs (null rate)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, total_cache_size_bytes: 1024, cache_job_success_rate: null });

    renderPage();

    expect(await screen.findByText("1.0 KB")).toBeInTheDocument();
    expect(screen.queryByText("Cache clears succeeded")).not.toBeInTheDocument();
  });

  it("shows real values, not Configure, for an org with no saved PAT when the cockpit still loads (GitHub App / member)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockRejectedValue(new Error("No saved token for this org"));
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, repo_count: 12, open_pr_count: 5, latest_score: 87, member_count: 9 });

    renderPage();

    await waitFor(() => expect(screen.getByText("12")).toBeInTheDocument());
    expect(screen.getByText("87")).toBeInTheDocument();
    expect(screen.queryAllByText("Configure →")).toHaveLength(0);
    expect(cockpitMock).toHaveBeenCalledWith("acme");
  });

  it("still asks to configure when there is no PAT and the cockpit fails too", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockRejectedValue(new Error("No saved token for this org"));
    cockpitMock.mockRejectedValue(new Error("No GitHub token available for this organization"));

    renderPage();

    await waitFor(() => expect(screen.getAllByText("Configure →")).toHaveLength(4));
  });

  it("keeps the loaded cards and shows only a hint when a background refetch fails (#1107)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockRejectedValue(new Error("No saved token for this org"));
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, repo_count: 12, open_pr_count: 5, latest_score: 87, member_count: 9 });

    const { queryClient } = renderPage();
    await waitFor(() => expect(screen.getByText("12")).toBeInTheDocument());

    // One blip on the 30 s poll: the query goes to status "error" but still holds the previous data.
    cockpitMock.mockRejectedValue(new Error("502 Bad Gateway"));
    await queryClient.refetchQueries({ queryKey: ["analytics.cockpit", "acme"] });

    await waitFor(() => expect(queryClient.getQueryState(["analytics.cockpit", "acme"])?.status).toBe("error"));
    expect(screen.getByText("12")).toBeInTheDocument();
    expect(screen.queryAllByText("Configure →")).toHaveLength(0);
    expect(screen.queryByText("502 Bad Gateway")).not.toBeInTheDocument();
    expect(screen.getByText(/Couldn.t refresh just now/)).toBeInTheDocument();
  });

  it("shows how old the score is and when the numbers were last refreshed (#1094)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockRejectedValue(new Error("No saved token for this org"));
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, latest_score: 87 });
    latestScanMock.mockResolvedValue({
      owner: "acme", score: 87, total_checks: 1, failed_checks: 0, checks: [],
      scanned_at: new Date(Date.now() - 3 * 3600_000).toISOString(),
    });

    renderPage();

    expect(await screen.findByText(/Security score from a scan 3 hours ago\./)).toBeInTheDocument();
    expect(screen.getByText(/Numbers refreshed just now\./)).toBeInTheDocument();
  });

  it("tells an org member the score is below the org's target, and says nothing once it is reached (#1278)", async () => {
    localStorage.setItem("default_org", "acme");
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, latest_score: 70 });
    targetScoreMock.mockResolvedValue({ target: 85 });

    renderPage();

    expect(await screen.findByText(/Score 70 is 15 points below the organization.s target of 85/)).toBeInTheDocument();
    expect(targetScoreMock).toHaveBeenCalledWith("acme");
  });

  it("shows no target banner when the score has reached the target (#1278)", async () => {
    localStorage.setItem("default_org", "acme");
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, latest_score: 90 });
    targetScoreMock.mockResolvedValue({ target: 85 });

    renderPage();

    await waitFor(() => expect(targetScoreMock).toHaveBeenCalled());
    expect(screen.queryByText(/below the organization/)).not.toBeInTheDocument();
  });

  it("still says when the numbers were refreshed when the org has no scan yet (#1094)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockRejectedValue(new Error("No saved token for this org"));
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });
    latestScanMock.mockRejectedValue(new Error("No scans yet"));

    renderPage();

    expect(await screen.findByText(/Numbers refreshed just now\./)).toBeInTheDocument();
    expect(screen.queryByText(/Security score from a scan/)).not.toBeInTheDocument();
  });

  it("labels commit activity as estimated when the cockpit source is an aggregate", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      commit_activity_4w: [1, 2, 3, 4],
      commit_activity_source: "aggregate" as const,
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("(estimated)")).toBeInTheDocument();
    });
  });

  it("does not show the estimated caption when the cockpit source is github", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      commit_activity_4w: [1, 2, 3, 4],
    });

    const { queryClient } = renderPage();

    await waitFor(() => {
      expect(queryClient.getQueryState(["analytics.cockpit", "acme"])?.status).toBe("success");
    });
    expect(screen.queryByText("(estimated)")).not.toBeInTheDocument();
  });

  it("shows a data-may-be-incomplete banner when the cockpit response is degraded", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, degraded: true });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/Some data below may be incomplete/i)).toBeInTheDocument();
    });
  });

  it("notes that the aggregates cover only the first repositories when the org is larger than the cap", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, repo_count: 80, aggregate_repo_limit: 30 });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/cover the first 30 of 80 repositories/i)).toBeInTheDocument();
    });
  });

  it("does not show the degraded banner when the cockpit response is not degraded", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);

    const { queryClient } = renderPage();

    await waitFor(() => {
      expect(queryClient.getQueryState(["analytics.cockpit", "acme"])?.status).toBe("success");
    });
    expect(screen.queryByText(/Some data below may be incomplete/i)).not.toBeInTheDocument();
  });

  it("labels recent activity as stale when the cockpit says the ingestion cursor is stale", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      recent_events_source: "aggregate" as const,
      recent_events_stale: true,
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("(stale)")).toBeInTheDocument();
    });
  });

  it("warns that activity history may be incomplete when the last backfill hit a cap (#1092)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      activity_history_incomplete: "private repositories beyond the 50 most recently pushed were not read",
    });

    renderPage();

    expect(
      await screen.findByText("(history may be incomplete: private repositories beyond the 50 most recently pushed were not read)"),
    ).toBeInTheDocument();
  });

  it("does not label recent activity as stale when the cockpit says it's current", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      recent_events_source: "aggregate" as const,
      recent_events_stale: false,
    });

    const { queryClient } = renderPage();

    await waitFor(() => {
      expect(queryClient.getQueryState(["analytics.cockpit", "acme"])?.status).toBe("success");
    });
    expect(screen.queryByText("(stale)")).not.toBeInTheDocument();
  });

  it("renders empty states for charts and activity when the org has no data yet", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);

    renderPage();

    await waitFor(() => {
      expect(cockpitMock).toHaveBeenCalled();
    });
    await waitFor(() => {
      expect(screen.getByText("— no recent activity")).toBeInTheDocument();
    });
    expect(screen.getByText("No commit activity yet")).toBeInTheDocument();
    expect(screen.getByText("Run more scans to see a trend")).toBeInTheDocument();
    expect(screen.getByText("No pull request activity yet")).toBeInTheDocument();
  });

  it("shows webhook-backed activity by repo only when the org has webhook data", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);
    activitySummaryMock.mockResolvedValue({
      org: "acme",
      days: 7,
      connected: true,
      generated_at: "2026-01-01T00:00:00Z",
      totals: [{ repo: "api", event_type: "push", count: 4 }],
    });

    renderPage();

    expect(await screen.findByText(/Activity by repo/)).toBeInTheDocument();
    expect(screen.getByText("api")).toBeInTheDocument();
  });

  it("omits the activity-by-repo card when the org has no webhook data", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);

    renderPage();

    await waitFor(() => expect(activitySummaryMock).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByText(/Live activity needs/)).toBeNull());
    expect(screen.queryByText(/Activity by repo/)).toBeNull();
  });

  it("renders recent events in the activity panel", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      recent_events: [
        {
          id: "1",
          type: "PushEvent",
          actor: "alice",
          actor_avatar: "",
          repo: "acme/api",
          summary: "pushed 3 commits to main",
          created_at: "2026-07-18T00:00:00Z",
        },
      ],
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("alice")).toBeInTheDocument();
    });
    expect(screen.getByText("pushed 3 commits to main")).toBeInTheDocument();
  });

  it("renders the Actions Usage card from the billing usage summary (issue #294)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });
    actionsUsageMock.mockResolvedValue({
      total_minutes_used: 1250,
      included_minutes_used: 900,
      paid_minutes_used: 350,
      minutes_used_breakdown: { actions_linux: 1000, actions_macos: 250 },
    });

    renderPage();

    expect(await screen.findByText("Actions Usage (this month)")).toBeInTheDocument();
    expect(screen.getByText(/1,250 min/)).toBeInTheDocument();
    expect(screen.getByText(/900 included · 350 billable/)).toBeInTheDocument();
    expect(screen.getByText("actions_linux")).toBeInTheDocument();
  });

  it("charts the recorded Actions cache size once there are at least two daily points", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });
    cacheHistoryMock.mockResolvedValue([
      { day: "2026-11-21", total_bytes: 500_000_000 },
      { day: "2026-11-22", total_bytes: 900_000_000 },
    ]);

    renderPage();

    expect(await screen.findByText("Actions Cache Size (30d)")).toBeInTheDocument();
    expect(cacheHistoryMock).toHaveBeenCalledWith("acme", 30);
  });

  it("hides the cache size chart while there is a single point or the history cannot be read", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });
    cacheHistoryMock.mockResolvedValue([{ day: "2026-11-22", total_bytes: 900_000_000 }]);

    renderPage();

    await waitFor(() => expect(cacheHistoryMock).toHaveBeenCalled());
    expect(screen.queryByText("Actions Cache Size (30d)")).not.toBeInTheDocument();
  });

  it("hides the cache size chart when a later history read fails and shows it again on recovery", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });
    const points = [
      { day: "2026-11-21", total_bytes: 500_000_000 },
      { day: "2026-11-22", total_bytes: 900_000_000 },
    ];
    cacheHistoryMock.mockResolvedValue(points);

    const { queryClient } = renderPage();
    expect(await screen.findByText("Actions Cache Size (30d)")).toBeInTheDocument();

    // The failed refetch keeps the last data, but the chart must not keep showing it.
    cacheHistoryMock.mockRejectedValue(new Error("history down"));
    await queryClient.refetchQueries({ queryKey: ["analytics.cache-history", "acme"] });
    await waitFor(() => expect(screen.queryByText("Actions Cache Size (30d)")).not.toBeInTheDocument());

    cacheHistoryMock.mockResolvedValue(points);
    await queryClient.refetchQueries({ queryKey: ["analytics.cache-history", "acme"] });
    expect(await screen.findByText("Actions Cache Size (30d)")).toBeInTheDocument();
  });

  it("omits the billable clause when nothing was billed on top of the allowance", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });
    actionsUsageMock.mockResolvedValue({
      total_minutes_used: 42,
      included_minutes_used: 42,
      paid_minutes_used: 0,
      minutes_used_breakdown: {},
    });

    renderPage();

    expect(await screen.findByText(/42 min/)).toBeInTheDocument();
    expect(screen.getByText("42 included")).toBeInTheDocument();
    expect(screen.queryByText(/billable/)).not.toBeInTheDocument();
  });

  it("omits the Actions Usage card when no Actions minutes were used this month", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });
    actionsUsageMock.mockResolvedValue({
      total_minutes_used: 0,
      included_minutes_used: 0,
      paid_minutes_used: 0,
      minutes_used_breakdown: {},
    });

    renderPage();

    await waitFor(() => expect(actionsUsageMock).toHaveBeenCalled());
    expect(screen.queryByText("Actions Usage (this month)")).not.toBeInTheDocument();
  });

  it("omits the Actions Usage card when the billing query fails (missing permission)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });
    // actionsUsageMock rejects by default (see beforeEach)

    const { queryClient } = renderPage();

    await waitFor(() =>
      expect(queryClient.getQueryState(["analytics.actions-usage", "acme", 1])?.status).toBe("error"),
    );
    expect(screen.queryByText("Actions Usage (this month)")).not.toBeInTheDocument();
  });

  it("does not serve one user's cached Actions usage to a different session (CWE-200)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });
    actionsUsageMock.mockResolvedValue({
      total_minutes_used: 999,
      included_minutes_used: 999,
      paid_minutes_used: 0,
      minutes_used_breakdown: {},
    });

    // Admin (id 1) loads the page and the usage lands in the shared QueryClient.
    const { queryClient, unmount } = renderPage();
    expect(await screen.findByText(/999 min/)).toBeInTheDocument();
    unmount();

    // A member (id 2) signs in on the same tab; their query key differs, and billing now 403s.
    authUser = { id: 2 };
    actionsUsageMock.mockRejectedValue(new Error("GitHub API error: 400"));
    render(
      <QueryClientProvider client={queryClient}>
        <OverviewPage />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(queryClient.getQueryState(["analytics.actions-usage", "acme", 2])?.status).toBe("error"),
    );
    expect(screen.queryByText(/999 min/)).not.toBeInTheDocument();
  });

  it("titles the card 'Recent Highlights' and links to the full activity feed (issue #285)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT });

    renderPage();

    expect(await screen.findByText("Recent Highlights")).toBeInTheDocument();
    expect(screen.queryByText("Recent Activity")).not.toBeInTheDocument();
    const link = screen.getByRole("link", { name: /view full activity feed/i });
    expect(link).toHaveAttribute("href", "/activity");
  });

  it("hides the Needs Attention card when there are no at-risk repos", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);

    renderPage();

    await waitFor(() => expect(cockpitMock).toHaveBeenCalled());
    expect(screen.queryByText("Needs Attention")).not.toBeInTheDocument();
  });

  it("renders at-risk repos with their reasons and severity", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      at_risk_repos: [{ repo: "acme/api", reasons: ["Milestone 'v2' overdue"], severity: "critical" }],
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("Needs Attention")).toBeInTheDocument();
    });
    expect(screen.getByText("acme/api")).toBeInTheDocument();
    expect(screen.getByText("Milestone 'v2' overdue")).toBeInTheDocument();
  });

  it("renders at-risk repos with warning severity styling (not just critical)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      at_risk_repos: [{ repo: "acme/worker", reasons: ["Milestone 'v3' due soon at 40% complete"], severity: "warning" }],
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("acme/worker")).toBeInTheDocument();
    });
    expect(screen.getByText("Milestone 'v3' due soon at 40% complete")).toBeInTheDocument();
  });

  it("renders milestone burndown rows", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      milestones: [
        {
          repo: "acme/api",
          title: "v2",
          due_on: new Date(Date.now() + 3 * 86400_000 + 60_000).toISOString(),
          open_issues: 2,
          closed_issues: 8,
          progress_pct: 80,
          state: "on_track",
        },
      ],
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/v2/)).toBeInTheDocument();
    });
    expect(screen.getByText((_, el) => el?.textContent === "8/10 closed · due in 3 days")).toBeInTheDocument();
  });

  it("renders overdue and at-risk milestone chips with their own styling", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue({
      ...EMPTY_COCKPIT,
      milestones: [
        {
          repo: "acme/api",
          title: "v1",
          due_on: "2020-01-01T00:00:00Z",
          open_issues: 3,
          closed_issues: 1,
          progress_pct: 25,
          state: "overdue",
        },
        {
          repo: "acme/worker",
          title: "v3",
          due_on: "2026-08-01T00:00:00Z",
          open_issues: 6,
          closed_issues: 4,
          progress_pct: 40,
          state: "at_risk",
        },
      ],
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("overdue")).toBeInTheDocument();
    });
    expect(screen.getByText("at risk")).toBeInTheDocument();
  });

  it("fetches My View data and switches tabs", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);
    myViewMock.mockResolvedValue({
      my_open_prs: [
        { number: 1, title: "Fix bug", repository: "acme/api", html_url: "https://github.com/acme/api/pull/1", updated_at: "2026-07-20T00:00:00Z" },
      ],
      review_requests: [],
      assigned_issues: [
        { number: 2, title: "Investigate flake", repository: "acme/worker", html_url: "https://github.com/acme/worker/issues/2", updated_at: "2026-07-19T00:00:00Z" },
      ],
    });

    renderPage();

    await waitFor(() => {
      expect(myViewMock).toHaveBeenCalledWith("acme");
    });
    await waitFor(() => {
      expect(screen.getByText("Fix bug")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText("Assigned Issues"));
    expect(screen.getByText("Investigate flake")).toBeInTheDocument();
    expect(screen.queryByText("Fix bug")).not.toBeInTheDocument();
  });

  it("links to the full My View lists when a tab shows fewer rows than its total (#2295)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);
    myViewMock.mockResolvedValue({
      my_open_prs: [
        { number: 1, title: "Fix bug", repository: "acme/api", html_url: "https://github.com/acme/api/pull/1", updated_at: "2026-07-20T00:00:00Z" },
      ],
      review_requests: [
        { number: 3, title: "Review the parser", repository: "acme/api", html_url: "https://github.com/acme/api/pull/3", updated_at: "2026-07-18T00:00:00Z" },
      ],
      assigned_issues: [],
      identity_unresolved: false,
      my_open_prs_total: 12,
      review_requests_total: 4,
      assigned_issues_total: 0,
    });

    renderPage();

    // 12 open PRs but one row: say where the other 11 are.
    expect(await screen.findByRole("link", { name: "View all 12 →" })).toHaveAttribute("href", "/my");

    fireEvent.click(screen.getByText("Review Queue"));
    expect(await screen.findByRole("link", { name: "View all 4 →" })).toHaveAttribute("href", "/my?tab=reviews");

    // Zero issues means no rows and no link; "Nothing here right now" says it all.
    fireEvent.click(screen.getByText("Assigned Issues"));
    expect(screen.getByText("Nothing here right now")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /View all/ })).not.toBeInTheDocument();
  });

  it("shows a distinct message (not 'Nothing here right now') when My View's identity is unresolved", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);
    myViewMock.mockResolvedValue({ ...EMPTY_MY_VIEW, identity_unresolved: true });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/can’t tell who you are on GitHub/)).toBeInTheDocument();
    });
    expect(screen.queryByText("Nothing here right now")).not.toBeInTheDocument();
  });

  it("shows empty states for release cadence and PR cycle time when all values are zero", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockResolvedValue(EMPTY_COCKPIT);

    renderPage();

    await waitFor(() => expect(cockpitMock).toHaveBeenCalled());
    expect(screen.getByText("No releases in the last 4 weeks")).toBeInTheDocument();
    expect(screen.getByText("No merged pull requests yet")).toBeInTheDocument();
  });

  it("shows a distinct 'no default org' banner (not a blank empty state) when nothing is configured", async () => {
    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/No account selected yet/)).toBeInTheDocument();
    });
    const settingsLink = screen.getByRole("link", { name: "Connect a GitHub account" });
    expect(settingsLink).toHaveAttribute("href", "/settings");
    expect(cockpitMock).not.toHaveBeenCalled();
  });

  it("shows a retryable error banner (not a blank empty state) when the cockpit query fails", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    cockpitMock.mockRejectedValue(new Error("org access required"));

    renderPage();

    await waitFor(() => {
      expect(screen.getByText("org access required")).toBeInTheDocument();
    });
    const retryButton = screen.getByRole("button", { name: "Retry" });
    fireEvent.click(retryButton);
    // Retry re-fires both queries that feed the shared error banner.
    await waitFor(() => expect(cockpitMock).toHaveBeenCalledTimes(2));
    expect(myViewMock).toHaveBeenCalledTimes(2);
  });

  describe("getting-started checklist wiring", () => {
    const MEMBERSHIP = { org_login: "acme", role: "admin" };

    function setUpOrg(cockpit: Record<string, unknown>) {
      localStorage.setItem("default_org", "acme");
      tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
      orgsMineMock.mockResolvedValue([MEMBERSHIP]);
      cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, latest_score: 87, ...cockpit });
    }

    it("lists the first-automation step from the cockpit's has_automation_run flag", async () => {
      setUpOrg({ has_automation_run: false });
      renderPage();

      expect(await screen.findByRole("link", { name: /Run your first automation/ })).toBeInTheDocument();
      expect(screen.queryByRole("link", { name: /Connect an organization/ })).toBeNull();
    });

    it("hides the first-automation step once one has run", async () => {
      setUpOrg({ has_automation_run: true });
      renderPage();

      await waitFor(() => expect(installationsListForOrgMock).toHaveBeenCalled());
      await waitFor(() => expect(screen.queryByLabelText("Getting started")).toBeNull());
    });

    it("offers to connect an org when the user belongs to none", async () => {
      localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "me" }));
      tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
      cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, latest_score: 87 });
      installationsListMock.mockResolvedValue([
        { id: 1, account_login: "me", account_type: "User", installation_id: 7, created_at: "2026-01-01T00:00:00Z", permissions_synced_at: "2026-09-01T00:00:00Z", blocked_features: [] },
      ]);
      renderPage();

      expect(await screen.findByRole("link", { name: /Connect an organization/ })).toHaveAttribute("href", "/settings");
    });

    it("does not offer to connect an org when the membership lookup itself failed", async () => {
      localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "me" }));
      tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
      orgsMineMock.mockRejectedValue(new Error("memberships down"));
      cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, latest_score: 87 });
      installationsListMock.mockResolvedValue([
        { id: 1, account_login: "me", account_type: "User", installation_id: 7, created_at: "2026-01-01T00:00:00Z", permissions_synced_at: "2026-09-01T00:00:00Z", blocked_features: [] },
      ]);
      renderPage();

      await waitFor(() => expect(installationsListMock).toHaveBeenCalled());
      await waitFor(() => expect(orgsMineMock).toHaveBeenCalled());
      expect(screen.queryByRole("link", { name: /Connect an organization/ })).toBeNull();
    });

    it("tells the user why the checklist is missing when the cockpit failed", async () => {
      localStorage.setItem("default_org", "acme");
      tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
      orgsMineMock.mockResolvedValue([MEMBERSHIP]);
      cockpitMock.mockRejectedValue(new Error("GitHub API error: 502"));
      renderPage();

      expect(await screen.findByText(/checklist will appear once the Overview data loads/)).toBeInTheDocument();
      // the page's own error banner keeps the single Retry
      expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
    });

    it("remembers a dismissal per signed-in user", async () => {
      setUpOrg({ has_automation_run: false });
      const first = renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Dismiss getting started" }));
      first.unmount();

      authUser = { id: 2 };
      const second = renderPage();
      expect(await screen.findByRole("link", { name: /Run your first automation/ })).toBeInTheDocument();
      second.unmount();

      authUser = { id: 1 };
      renderPage();
      await waitFor(() => expect(cockpitMock).toHaveBeenCalledTimes(3));
      expect(screen.queryByLabelText("Getting started")).toBeNull();
    });

    it("skips the checklist, and its member-only installations read, for a scope without membership (#1495)", async () => {
      setUpOrg({ has_automation_run: false });
      orgsMineMock.mockResolvedValue([{ org_login: "other", role: "admin" }]);
      installationsListForOrgMock.mockRejectedValue(new Error("403"));
      renderPage();

      await waitFor(() => expect(orgsMineMock).toHaveBeenCalled());
      await waitFor(() => expect(cockpitMock).toHaveBeenCalled());
      expect(installationsListForOrgMock).not.toHaveBeenCalled();
      expect(screen.queryByLabelText("Getting started")).toBeNull();
      expect(screen.queryByText(/Couldn.t load your setup progress/)).toBeNull();
    });
  });

  it("shows the score's change since the previous scan on its card (#1285)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    tokensResolveMock.mockRejectedValue(new Error("No saved token for this org"));
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, latest_score: 85, score_trend: [70, 80, 85] });
    changesMock.mockResolvedValue({
      org: "acme", has_previous: true, previous_scanned_at: "2026-11-26T00:00:00Z", scanned_at: "2026-11-27T00:00:00Z",
      previous_score: 80, score: 85, comparable: true, changes: [],
    });

    renderPage();

    expect(await screen.findByText("+5 vs last scan")).toBeInTheDocument();
    expect(changesMock).toHaveBeenCalledWith("acme");
  });

  it("does not guess a change when the scan comparison is not available, or for a personal scope", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "octocat" }));
    tokensResolveMock.mockRejectedValue(new Error("No saved token for this org"));
    cockpitMock.mockResolvedValue({ ...EMPTY_COCKPIT, latest_score: 85, score_trend: [70, 80, 85] });

    renderPage();

    await screen.findByText("85");
    expect(screen.queryByText(/vs last scan/)).not.toBeInTheDocument();
    expect(changesMock).not.toHaveBeenCalled();
  });
});
