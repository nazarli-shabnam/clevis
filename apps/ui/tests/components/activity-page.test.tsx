import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const jobsListMock = vi.fn();
const jobsMineMock = vi.fn();
const tokensResolveMock = vi.fn();
const githubEventsMock = vi.fn();
const githubFailedRunsMock = vi.fn();
const githubReleaseTimelineMock = vi.fn();
const analyticsCockpitMock = vi.fn();
const reposListMock = vi.fn();
const reposPullsMock = vi.fn();
const activitySummaryMock = vi.fn();

// Workspace admin by default; individual tests flip it to cover the member view.
let mockIsWorkspaceAdmin = true
vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({ user: { is_workspace_admin: mockIsWorkspaceAdmin } }),
}))

vi.mock("@/lib/api/client", () => ({
  api: {
    jobs: {
      list: (...args: unknown[]) => jobsListMock(...args),
      mine: (...args: unknown[]) => jobsMineMock(...args),
    },
    tokens: {
      resolve: (...args: unknown[]) => tokensResolveMock(...args),
    },
    github: {
      activitySummary: (...args: unknown[]) => activitySummaryMock(...args),
      events: (...args: unknown[]) => githubEventsMock(...args),
      failedRuns: (...args: unknown[]) => githubFailedRunsMock(...args),
      releaseTimeline: (...args: unknown[]) => githubReleaseTimelineMock(...args),
    },
    analytics: {
      cockpit: (...args: unknown[]) => analyticsCockpitMock(...args),
    },
    repos: {
      list: (...args: unknown[]) => reposListMock(...args),
      pulls: (...args: unknown[]) => reposPullsMock(...args),
    },
  },
}));

vi.mock("@/lib/use-activity-stream", async (orig) => ({
  ...(await orig<typeof import("@/lib/use-activity-stream")>()),
  useActivityStream: () => "live",
}));

import ActivityPage from "@/app/activity/page";

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return {
    queryClient,
    ...render(
      <QueryClientProvider client={queryClient}>
        <ActivityPage />
      </QueryClientProvider>,
    ),
  };
}

describe("ActivityPage", () => {
  beforeEach(() => {
    localStorage.clear();
    jobsListMock.mockReset();
    jobsMineMock.mockReset();
    tokensResolveMock.mockReset();
    githubEventsMock.mockReset();
    githubFailedRunsMock.mockReset();
    githubReleaseTimelineMock.mockReset();
    analyticsCockpitMock.mockReset();
    reposListMock.mockReset();
    reposPullsMock.mockReset();
    activitySummaryMock.mockReset();
    activitySummaryMock.mockResolvedValue({ org: "acme", days: 7, connected: false, generated_at: "2026-01-01T00:00:00Z", totals: [] });
    jobsListMock.mockResolvedValue([]);
    jobsMineMock.mockResolvedValue([]);
    tokensResolveMock.mockRejectedValue(new Error("no saved token"));
    githubFailedRunsMock.mockResolvedValue({ org: "acme", runs: [] });
    githubReleaseTimelineMock.mockResolvedValue({ org: "acme", releases: [] });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 0, member_count: 0, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0, commit_heatmap_52w: [],
    });
    reposListMock.mockResolvedValue({ org: "acme", total: 0, repos: [] });
    reposPullsMock.mockResolvedValue({ repository: "acme/api", total: 0, pulls: [] });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("re-stamps the last-seen time when the page is left, so events seen while open are not unread", async () => {
    localStorage.setItem("default_org", "acme");
    const { unmount } = renderPage();
    const onOpen = localStorage.getItem("activity_last_seen_at:org:acme");
    expect(onOpen).not.toBeNull();

    await new Promise((r) => setTimeout(r, 5));
    unmount();

    expect(localStorage.getItem("activity_last_seen_at:org:acme")! > onOpen!).toBe(true);
  });

  it("shows a configure prompt when no org is set", async () => {
    renderPage();

    expect(await screen.findByText(/No account selected yet/)).toBeInTheDocument();
  });

  it("renders the event feed and the jobs side panel when an org is configured", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({
      org: "acme",
      events: [
        {
          id: "1",
          type: "PushEvent",
          actor: "alice",
          actor_avatar: "https://avatars/alice.png",
          repo: "acme/api",
          summary: "pushed 3 commits to main",
          created_at: new Date().toISOString(),
        },
      ],
    });
    jobsListMock.mockResolvedValue([
      { id: 1, job_type: "clear_actions_cache", status: "done", result: null, created_at: new Date().toISOString(), updated_at: new Date().toISOString() },
    ]);

    renderPage();

    expect(await screen.findByText(/pushed 3 commits to main/)).toBeInTheDocument();
    expect(await screen.findByText("#1")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText("auto-refreshes every 30s")).toBeInTheDocument());
  });

  it("shows a failed jobs request as an error with Retry, and 'no jobs yet' only for an empty success (#2521)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    jobsListMock.mockRejectedValueOnce(new Error("jobs unavailable")).mockResolvedValueOnce([]);

    renderPage();

    const retry = await screen.findByRole("button", { name: /retry/i });
    expect(screen.getByText(/jobs unavailable/)).toBeInTheDocument();
    expect(screen.queryByText(/no jobs yet/)).toBeNull();

    fireEvent.click(retry);
    expect(await screen.findByText(/no jobs yet/)).toBeInTheDocument();
    expect(screen.queryByText(/jobs unavailable/)).toBeNull();
  });

  it("resolves a short (1-2 character) org login instead of getting stuck unconfigured", async () => {
    localStorage.setItem("default_org", "hp");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "hp", events: [] });

    renderPage();

    await waitFor(() => expect(githubEventsMock).toHaveBeenCalledWith("hp", ""));
    expect(tokensResolveMock).not.toHaveBeenCalled(); // the secret is never fetched for a routine read
    expect(await screen.findByText(/no events yet/)).toBeInTheDocument();
  });

  it("shows loading, not 'no events yet', while the events request is still pending (#796)", async () => {
    localStorage.setItem("default_org", "acme");
    githubEventsMock.mockReturnValue(new Promise(() => {})); // never settles

    renderPage();

    await waitFor(() => expect(githubEventsMock).toHaveBeenCalledWith("acme", ""));
    expect(tokensResolveMock).not.toHaveBeenCalled();
    expect(screen.queryByText(/no events yet/)).not.toBeInTheDocument();
  });

  it("still queries events when no PAT is saved, relying on the API's installation-token fallback (#251)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });

    renderPage();

    // An App-only org resolves to an empty token; the feed must still query (the API mints an
    // installation token) rather than show the "not configured" prompt.
    await waitFor(() => expect(githubEventsMock).toHaveBeenCalledWith("acme", ""));
    expect(screen.queryByText(/No account selected yet/)).not.toBeInTheDocument();
    expect(await screen.findByText(/no events yet/)).toBeInTheDocument();
  });

  it("shows a retryable error when the events query fails with no working token available", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "" });
    githubEventsMock.mockRejectedValue(new Error("No GitHub token available for this organization"));

    renderPage();

    expect(await screen.findByText("No GitHub token available for this organization")).toBeInTheDocument();
    const retryButton = screen.getByRole("button", { name: "Retry" });

    githubEventsMock.mockResolvedValueOnce({ org: "acme", events: [] });
    fireEvent.click(retryButton);

    await waitFor(() => expect(githubEventsMock).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(/no events yet/)).toBeInTheDocument();
  });

  it("keeps the event feed on screen when a background refresh fails (#1107)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValueOnce({
      org: "acme",
      events: [
        { id: "1", type: "PushEvent", actor: "alice", actor_avatar: "", repo: "acme/api", summary: "pushed 3 commits to main", created_at: new Date().toISOString() },
      ],
    });

    const { queryClient } = renderPage();
    expect(await screen.findByText(/pushed 3 commits to main/)).toBeInTheDocument();

    githubEventsMock.mockRejectedValue(new Error("502 Bad Gateway"));
    await queryClient.refetchQueries({ queryKey: ["github.events", "acme", ""] });

    await waitFor(() => expect(queryClient.getQueryState(["github.events", "acme", ""])?.status).toBe("error"));
    expect(screen.getByText(/pushed 3 commits to main/)).toBeInTheDocument();
    expect(screen.queryByText("502 Bad Gateway")).not.toBeInTheDocument();
  });

  it("does not show an all-clear when none of the repositories' runs could be read (#2519)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubFailedRunsMock.mockResolvedValue({ org: "acme", runs: [], repos_failed: 3 });

    renderPage();

    expect(await screen.findByText("Couldn't read 3 repositories.")).toBeInTheDocument();
    expect(screen.queryByText("No repeated CI failures")).not.toBeInTheDocument();
  });

  it("keeps the rows it could read and notes the repositories it could not (#2519)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubFailedRunsMock.mockResolvedValue({
      org: "acme",
      runs: [{
        repo: "acme/api", workflow_name: "CI", branch: "main", run_id: 7,
        started_at: "2026-07-20T00:00:00Z", duration_seconds: 60,
        url: "https://github.com/acme/api/actions/runs/7", actor: "alice", consecutive_failures: 3,
      }],
      repos_failed: 1,
    });

    renderPage();

    expect(await screen.findByText("acme/api · CI")).toBeInTheDocument();
    expect(screen.getByText("Couldn't read 1 repository.")).toBeInTheDocument();
  });

  it("says the feed covers only the 20 most recently pushed repositories (#2519)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubFailedRunsMock.mockResolvedValue({ org: "acme", runs: [], repos_truncated: true });
    githubReleaseTimelineMock.mockResolvedValue({ org: "acme", releases: [], repos_failed: 2 });

    renderPage();

    // The empty state also renders while the query is loading, so wait for a note that needs data.
    expect(await screen.findByText("Covers the 20 most recently pushed repositories.")).toBeInTheDocument();
    expect(screen.getByText("No repeated CI failures")).toBeInTheDocument();
    // The release card gets the same read-failure note.
    expect(screen.getByText("Nothing to show from the repositories that could be read.")).toBeInTheDocument();
    expect(screen.getByText("Couldn't read 2 repositories.")).toBeInTheDocument();
  });

  it("shows retryable errors, not empty states, when the CI, release and heatmap queries fail", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    githubFailedRunsMock.mockRejectedValue(new Error("runs boom"));
    githubReleaseTimelineMock.mockRejectedValue(new Error("releases boom"));
    analyticsCockpitMock.mockRejectedValue(new Error("cockpit boom"));

    renderPage();

    expect(await screen.findByText("runs boom")).toBeInTheDocument();
    expect(await screen.findByText("releases boom")).toBeInTheDocument();
    expect(await screen.findByText("cockpit boom")).toBeInTheDocument();
    expect(screen.queryByText("No repeated CI failures")).not.toBeInTheDocument();
    expect(screen.queryByText(/No releases in the last 90 days/)).not.toBeInTheDocument();
    expect(screen.queryByText(/No commit activity in the last year/)).not.toBeInTheDocument();

    // Each section retries its own query: heatmap, CI log, releases (DOM order).
    const retries = screen.getAllByRole("button", { name: "Retry" });
    expect(retries).toHaveLength(3);
    fireEvent.click(retries[0]);
    await waitFor(() => expect(analyticsCockpitMock).toHaveBeenCalledTimes(2));
    fireEvent.click(retries[1]);
    await waitFor(() => expect(githubFailedRunsMock).toHaveBeenCalledTimes(2));
    fireEvent.click(retries[2]);
    await waitFor(() => expect(githubReleaseTimelineMock).toHaveBeenCalledTimes(2));
  });

  it("renders the CI failure log and release timeline", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    githubFailedRunsMock.mockResolvedValue({
      org: "acme",
      runs: [
        {
          repo: "acme/api", workflow_name: "CI", branch: "main", run_id: 1,
          started_at: new Date().toISOString(), duration_seconds: 60,
          url: "https://github.com/acme/api/actions/runs/1", actor: "alice", consecutive_failures: 3,
        },
      ],
    });
    githubReleaseTimelineMock.mockResolvedValue({
      org: "acme",
      releases: [
        {
          repo: "acme/api", tag_name: "v1.0.0", name: "v1.0.0", published_at: new Date().toISOString(),
          is_prerelease: false, body_preview: "Initial release", url: "https://github.com/acme/api/releases/v1.0.0",
        },
      ],
    });

    renderPage();

    await waitFor(() => expect(githubFailedRunsMock).toHaveBeenCalledWith("acme", ""));
    expect(await screen.findByText(/acme\/api · CI/)).toBeInTheDocument();
    expect(screen.getByText("×3")).toBeInTheDocument();
    expect(await screen.findByText(/acme\/api · v1.0.0/)).toBeInTheDocument();
  });

  it("drills a heatmap week down to that week's events, in the URL, and back (#1286)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 1, member_count: 1, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0, commit_heatmap_52w: Array.from({ length: 52 }, (_, i) => (i === 51 ? 5 : 0)),
    });
    Element.prototype.scrollIntoView = vi.fn();

    renderPage();

    // The last cell is the current week; click the one before it.
    const cells = await screen.findAllByRole("button", { name: /^Week of .*: \d+$/ });
    expect(cells).toHaveLength(52);
    fireEvent.click(cells[50]);

    await waitFor(() => expect(githubEventsMock).toHaveBeenCalledWith("acme", "", 100, expect.objectContaining({ since: expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/) })));
    const [, , , window_] = githubEventsMock.mock.calls.at(-1)!;
    expect(new Date(`${window_.until}T00:00:00Z`).getTime() - new Date(`${window_.since}T00:00:00Z`).getTime()).toBe(6 * 86_400_000);
    expect(new URLSearchParams(location.search).get("week")).toBe(window_.since);
    expect(await screen.findByText("— no events in that week")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /^Week of .*: \d+$/ })[50]).toHaveAttribute("aria-pressed", "true");

    fireEvent.click(screen.getByRole("button", { name: /Show the latest events again/ }));
    await waitFor(() => expect(new URLSearchParams(location.search).has("week")).toBe(false));
    expect(screen.queryByText("— no events in that week")).not.toBeInTheDocument();
  });

  it("explains a bot-only week instead of saying no events (#2217)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [], window_note: "bots_only" });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 1, member_count: 1, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0, commit_heatmap_52w: Array.from({ length: 52 }, (_, i) => (i === 50 ? 3 : 0)),
    });
    Element.prototype.scrollIntoView = vi.fn();

    renderPage();

    const cells = await screen.findAllByRole("button", { name: /^Week of .*: \d+$/ });
    fireEvent.click(cells[50]);

    // The note is separate from the empty message: both show for an empty week.
    expect(await screen.findByText("— only bot activity that week, which this list hides")).toBeInTheDocument();
    expect(screen.getByText("— no events in that week")).toBeInTheDocument();
  });

  it.each([
    ["capped", "— showing the newest events that week; there are more"],
    ["partial_live_history", "— GitHub only returned part of that week; earlier events may be missing"],
  ])("shows the %s note under a non-empty week list (#2217)", async (window_note, message) => {
    window.history.replaceState(null, "", "/activity");
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({
      org: "acme",
      events: [
        { id: "1", type: "PushEvent", actor: "alice", actor_avatar: "https://avatars/alice.png", repo: "acme/api", summary: "pushed 3 commits to main", created_at: new Date().toISOString() },
      ],
      window_note,
    });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 1, member_count: 1, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0, commit_heatmap_52w: Array.from({ length: 52 }, (_, i) => (i === 50 ? 3 : 0)),
    });
    Element.prototype.scrollIntoView = vi.fn();

    renderPage();

    const cells = await screen.findAllByRole("button", { name: /^Week of .*: \d+$/ });
    fireEvent.click(cells[50]);

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.getByText(/pushed 3 commits to main/)).toBeInTheDocument();
  });

  it("keeps the week note separate from the filter-empty state (#2217)", async () => {
    window.history.replaceState(null, "", "/activity");
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({
      org: "acme",
      events: [
        { id: "1", type: "PushEvent", actor: "alice", actor_avatar: "https://avatars/alice.png", repo: "acme/api", summary: "pushed 3 commits to main", created_at: new Date().toISOString() },
      ],
      window_note: "capped",
    });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 1, member_count: 1, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0, commit_heatmap_52w: Array.from({ length: 52 }, (_, i) => (i === 50 ? 3 : 0)),
    });
    Element.prototype.scrollIntoView = vi.fn();

    renderPage();

    const cells = await screen.findAllByRole("button", { name: /^Week of .*: \d+$/ });
    fireEvent.click(cells[50]);
    expect(await screen.findByText("— showing the newest events that week; there are more")).toBeInTheDocument();

    // Filtering to a type with no events is its own state; the note stays put.
    fireEvent.click(screen.getByRole("button", { name: "Pull Requests" }));
    expect(await screen.findByText("— no events match this filter")).toBeInTheDocument();
    expect(screen.getByText("— showing the newest events that week; there are more")).toBeInTheDocument();
    expect(screen.queryByText("— no events in that week")).not.toBeInTheDocument();
  });

  it("opens straight on a week from the URL, and ignores a week that is not on the heatmap (#1286)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 1, member_count: 1, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0, commit_heatmap_52w: Array.from({ length: 52 }, (_, i) => (i === 51 ? 5 : 0)),
    });
    window.history.replaceState(null, "", "/activity?week=2001-01-07");

    renderPage();

    await waitFor(() => expect(githubEventsMock).toHaveBeenCalled());
    expect(githubEventsMock).toHaveBeenCalledWith("acme", "");
    expect(githubEventsMock.mock.calls.every((c) => c.length === 2)).toBe(true);
    window.history.replaceState(null, "", "/activity");
  });

  it("lists the member's own recent jobs with the reason a failed one failed (#1418)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    jobsMineMock.mockResolvedValue([
      { id: 9, job_type: "api.analytics_overview", status: "failed", target: "acme", error: "GitHub rate limit reached", created_at: "2026-12-19T10:00:00Z", updated_at: "2026-12-19T10:01:00Z" },
      { id: 8, job_type: "github.clear_actions_cache", status: "done", target: "acme/api", error: null, created_at: "2026-12-18T10:00:00Z", updated_at: "2026-12-18T10:01:00Z" },
    ]);

    renderPage();

    expect(await screen.findByText("My recent jobs")).toBeInTheDocument();
    expect(await screen.findByText("Security scan")).toBeInTheDocument();
    expect(screen.getByText("GitHub rate limit reached")).toBeInTheDocument();
    expect(screen.getByText(/Cache clear/)).toBeInTheDocument();
    expect(screen.getByText(/acme\/api/)).toBeInTheDocument();
    expect(jobsMineMock).toHaveBeenCalledWith("acme");
  });

  it("says so when the member has not started any job lately (#1418)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });

    renderPage();

    expect(await screen.findByText(/haven't started any scans, fixes or cache clears/)).toBeInTheDocument();
  });

  it("renders the commit heatmap from the cockpit endpoint", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 1, member_count: 1, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0, commit_heatmap_52w: Array.from({ length: 52 }, (_, i) => (i === 51 ? 5 : 0)),
    });

    renderPage();

    await waitFor(() => expect(analyticsCockpitMock).toHaveBeenCalledWith("acme", ""));
    expect(await screen.findByText("Commit Heatmap (52w)")).toBeInTheDocument();
    expect(screen.queryByText("No commit activity in the last year")).not.toBeInTheDocument();
  });

  it("labels the commit heatmap as estimated when the cockpit source is an aggregate", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 1, member_count: 1, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0, commit_heatmap_52w: Array.from({ length: 52 }, (_, i) => (i === 51 ? 5 : 0)),
      commit_activity_source: "aggregate" as const,
    });

    renderPage();

    expect(await screen.findByText("(estimated)")).toBeInTheDocument();
  });

  it("can show the commit heatmap without bot pushes (#1416)", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 1, member_count: 1, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0,
      commit_heatmap_52w: Array.from({ length: 52 }, (_, i) => (i === 51 ? 7 : 0)),
      commit_heatmap_52w_human: Array.from({ length: 52 }, (_, i) => (i === 51 ? 2 : 0)),
      commit_activity_source: "aggregate" as const,
    });

    renderPage();

    expect(await screen.findByRole("group", { name: /52 weeks, 7 in total/ })).toBeInTheDocument();
    fireEvent.click(await screen.findByLabelText("Human activity only"));
    expect(await screen.findByRole("group", { name: /52 weeks, 2 in total/ })).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Human activity only"));
    expect(await screen.findByRole("group", { name: /52 weeks, 7 in total/ })).toBeInTheDocument();
  });

  it("does not offer the human-only toggle when the heatmap is live GitHub data", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    analyticsCockpitMock.mockResolvedValue({
      repo_count: 1, member_count: 1, latest_score: null, score_trend: [], recent_events: [],
      open_pr_count: 0, pr_merge_rate_4w: [], commit_activity_4w: [], total_cache_size_bytes: 0,
      cache_job_success_rate: 0, commit_heatmap_52w: Array.from({ length: 52 }, (_, i) => (i === 51 ? 5 : 0)),
    });

    renderPage();

    await screen.findByText("Commit Heatmap (52w)");
    expect(screen.queryByLabelText("Human activity only")).not.toBeInTheDocument();
  });

  // The PR Board view is a toggle on /pulls; Activity just links there.
  it("has no PR Board tab and links to the Pull Requests page instead", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });

    renderPage();

    expect(screen.queryByRole("button", { name: "PR Board" })).not.toBeInTheDocument();
    const link = await screen.findByRole("link", { name: /open pull requests/i });
    expect(link).toHaveAttribute("href", "/pulls");
    expect(reposPullsMock).not.toHaveBeenCalled();
  });

  it("marks a pre-release in the release timeline", async () => {
    localStorage.setItem("default_org", "acme");
    tokensResolveMock.mockResolvedValue({ token: "ghp_test" });
    githubEventsMock.mockResolvedValue({ org: "acme", events: [] });
    githubReleaseTimelineMock.mockResolvedValue({
      org: "acme",
      releases: [
        {
          repo: "acme/api",
          name: "v2.0.0-beta",
          is_prerelease: true,
          body_preview: "Beta release",
          url: "https://github.com/acme/api/releases/v2.0.0-beta",
          published_at: new Date().toISOString(),
        },
      ],
    });

    renderPage();

    expect(await screen.findByText("pre-release")).toBeInTheDocument();
  });
  it("doesn't poll the admin-only jobs endpoint for a non-admin", async () => {
    mockIsWorkspaceAdmin = false
    try {
      localStorage.setItem("default_org", "acme");
      tokensResolveMock.mockResolvedValue({ token: "" });
      renderPage();
      await waitFor(() => expect(githubEventsMock).toHaveBeenCalled());
      expect(jobsListMock).not.toHaveBeenCalled();
      expect(screen.queryByText("Jobs")).not.toBeInTheDocument();
    } finally {
      mockIsWorkspaceAdmin = true
    }
  });

  it("skips org-only endpoints for a personal account scope", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "octocat" }));
    tokensResolveMock.mockResolvedValue({ token: "" });
    renderPage();
    expect(await screen.findByText(/available for organizations/)).toBeInTheDocument();
    await waitFor(() => expect(analyticsCockpitMock).toHaveBeenCalled());
    expect(githubEventsMock).not.toHaveBeenCalled();
    expect(githubFailedRunsMock).not.toHaveBeenCalled();
  });
});
