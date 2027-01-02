import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const tokensListMock = vi.fn();
const reposListMock = vi.fn();
const reposOwnersMock = vi.fn();
const installationsListMock = vi.fn();
const installationsListForOrgMock = vi.fn();
const securityMock = vi.fn();
const matrixMock = vi.fn();

vi.mock("next/navigation", () => ({
  useParams: () => ({}),
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

const downloadTextFileMock = vi.fn();
vi.mock("@/lib/download", () => ({
  downloadTextFile: (...args: unknown[]) => downloadTextFileMock(...args),
}));

// Workspace admin by default (saved tokens are admin-only); member tests flip it.
let mockIsWorkspaceAdmin = true
vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({ user: { is_workspace_admin: mockIsWorkspaceAdmin } }),
}))

vi.mock("@/lib/api/client", () => ({
  api: {
    tokens: { list: (...args: unknown[]) => tokensListMock(...args), upsert: vi.fn() },
    repos: {
      list: (...args: unknown[]) => reposListMock(...args),
      owners: (...args: unknown[]) => reposOwnersMock(...args),
      stats: vi.fn().mockResolvedValue({ commit_activity: [], latest_release: null }),
      pulls: vi.fn().mockResolvedValue({ total: 0, pulls: [] }),
      security: (...args: unknown[]) => securityMock(...args),
    },
    security: { matrix: (...args: unknown[]) => matrixMock(...args) },
    installations: {
      list: (...args: unknown[]) => installationsListMock(...args),
      listForOrg: (...args: unknown[]) => installationsListForOrgMock(...args),
    },
  },
}));

import ReposPage from "@/app/repos/page";

function repo(name: string, over: Record<string, unknown> = {}) {
  return {
    name,
    full_name: `acme/${name}`,
    private: false,
    description: null,
    language: null,
    stargazers_count: 0,
    forks_count: 0,
    watchers_count: 0,
    open_issues_count: 0,
    pushed_at: new Date().toISOString(),
    default_branch: "main",
    html_url: `https://github.com/acme/${name}`,
    ...over,
  };
}

const LONG_AGO = "2020-01-01T00:00:00Z";
const REPOS = [
  repo("api", { language: "Python", private: true }),
  repo("web", { language: "TypeScript" }),
  repo("legacy", { language: "Python", archived: true, pushed_at: LONG_AGO }),
];

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <ReposPage />
    </QueryClientProvider>,
  );
}

async function loadReposByHand() {
  fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
  fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));
  await screen.findByLabelText("Filter repositories by name");
}

const visibleNames = () => ["api", "web", "legacy"].filter((n) => screen.queryByRole("link", { name: n }));

describe("ReposPage filters", () => {
  beforeEach(() => {
    downloadTextFileMock.mockReset();
    mockIsWorkspaceAdmin = true;
    localStorage.clear();
    window.history.replaceState(null, "", "/repos");
    tokensListMock.mockReset();
    tokensListMock.mockResolvedValue([]);
    reposListMock.mockReset();
    reposOwnersMock.mockReset();
    reposOwnersMock.mockResolvedValue({});
    reposListMock.mockResolvedValue({ org: "acme", total: 3, repos: REPOS });
    installationsListMock.mockReset();
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockReset();
    installationsListForOrgMock.mockResolvedValue([]);
  });

  afterEach(() => cleanup());

  it("offers only the languages present in the loaded org and filters by one", async () => {
    renderPage();
    await loadReposByHand();

    const language = screen.getByLabelText("Filter by language");
    expect(Array.from(language.querySelectorAll("option")).map((o) => o.textContent)).toEqual([
      "Any language",
      "Python",
      "TypeScript",
    ]);

    fireEvent.change(language, { target: { value: "TypeScript" } });
    await waitFor(() => expect(visibleNames()).toEqual(["web"]));
  });

  it("shows each repo's CODEOWNERS owners and filters by one (#1351)", async () => {
    reposOwnersMock.mockResolvedValue({ api: ["@acme/platform"], web: ["@acme/web", "@carol"] });
    renderPage();
    await loadReposByHand();

    expect(await screen.findByText("@acme/web, @carol")).toBeInTheDocument();
    const owner = screen.getByLabelText("Filter by owner");
    expect(Array.from(owner.querySelectorAll("option")).map((o) => o.textContent)).toEqual([
      "Any owner",
      "@acme/platform",
      "@acme/web",
      "@carol",
    ]);
    fireEvent.change(owner, { target: { value: "@carol" } });
    await waitFor(() => expect(visibleNames()).toEqual(["web"]));
  });

  it("checks protection only for the selected owner and clears the owner with the other filters (#2079)", async () => {
    reposOwnersMock.mockResolvedValue({ api: ["@acme/platform"], web: ["@acme/web", "@carol"] });
    securityMock.mockReset();
    securityMock.mockResolvedValue({ branch_protection: "protected" });
    renderPage();
    await loadReposByHand();
    const owner = await screen.findByLabelText("Filter by owner");
    fireEvent.change(owner, { target: { value: "@acme/web" } });
    expect(visibleNames()).toEqual(["web"]);

    fireEvent.click(screen.getByRole("button", { name: "Check protection" }));
    await waitFor(() => expect(screen.getByLabelText("Filter by branch protection")).toBeEnabled());
    expect(securityMock.mock.calls.map((call) => call[1])).toEqual(["web"]);
    expect(new URLSearchParams(window.location.search).get("owner")).toBe("@acme/web");

    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(owner).toHaveValue("");
    expect(visibleNames()).toEqual(["api", "web", "legacy"]);
    expect(new URLSearchParams(window.location.search).has("owner")).toBe(false);
  });

  it("clears a missing owner after the next org's owners load (#2079)", async () => {
    reposOwnersMock.mockResolvedValueOnce({ web: ["@acme/web"] });
    renderPage();
    await loadReposByHand();
    fireEvent.change(await screen.findByLabelText("Filter by owner"), { target: { value: "@acme/web" } });
    await waitFor(() => expect(visibleNames()).toEqual(["web"]));

    let resolveOwners!: (owners: Record<string, string[]>) => void;
    reposOwnersMock.mockReturnValue(new Promise((resolve) => { resolveOwners = resolve; }));
    reposListMock.mockResolvedValue({ org: "other", total: 1, repos: [repo("solo")] });
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "other" } });
    fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));
    await waitFor(() => expect(reposOwnersMock).toHaveBeenCalledWith("other"));
    const check = screen.getByRole("button", { name: "Check protection" });
    expect(check).toBeDisabled();
    expect(new URLSearchParams(window.location.search).get("owner")).toBe("@acme/web");

    resolveOwners({ solo: ["@other/team"] });
    await waitFor(() => expect(check).toBeEnabled());
    expect(screen.getByLabelText("Filter by owner")).toHaveValue("");
    expect(new URLSearchParams(window.location.search).has("owner")).toBe(false);
  });

  it("clears an absent owner once every non-archived repository has been scanned", async () => {
    window.history.replaceState(null, "", "/repos?owner=%40former");
    reposOwnersMock.mockResolvedValue({ api: ["@other/team"], web: [] });
    renderPage();
    await loadReposByHand();
    await waitFor(() => expect(visibleNames()).toEqual(["api", "web", "legacy"]));
    expect(screen.getByRole("button", { name: "Check protection" })).toBeEnabled();
    expect(new URLSearchParams(window.location.search).has("owner")).toBe(false);
  });

  it("drops the previous org's owner when switching to a personal account", async () => {
    reposOwnersMock.mockResolvedValueOnce({ web: ["@acme/web"] });
    renderPage();
    await loadReposByHand();
    fireEvent.change(await screen.findByLabelText("Filter by owner"), { target: { value: "@acme/web" } });
    expect(visibleNames()).toEqual(["web"]);

    reposListMock.mockResolvedValue({ org: "octocat", account_type: "User", total: 1, repos: [repo("dotfiles")] });
    reposOwnersMock.mockRejectedValue(new Error("no organization"));
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "octocat" } });
    fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));
    expect(await screen.findByRole("link", { name: "dotfiles" })).toBeInTheDocument();
    expect(reposOwnersMock).not.toHaveBeenCalledWith("octocat");
    expect(screen.getByRole("button", { name: "Check protection" })).toBeEnabled();
    expect(new URLSearchParams(window.location.search).has("owner")).toBe(false);
  });

  it("preserves an owner from a shared URL on first load of a personal account", async () => {
    window.history.replaceState(null, "", "/repos?owner=%40acme%2Fweb");
    reposListMock.mockResolvedValue({ org: "acme", account_type: "User", total: 1, repos: [repo("api")] });
    renderPage();
    await loadReposByHand();
    expect(reposOwnersMock).not.toHaveBeenCalled();
    expect(visibleNames()).toEqual([]);
    expect(screen.getByRole("button", { name: "Check protection" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Check protection" })).toHaveAttribute(
      "title",
      "Owner filtering isn't available for personal accounts. Clear filters to check protection.",
    );
    expect(
      screen.getByText("Owner filtering isn't available for personal accounts. Clear the owner filter to see repositories."),
    ).toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get("owner")).toBe("@acme/web");
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(visibleNames()).toEqual(["api"]));
  });

  it("retains the owner when the loaded list is shorter than the reported total", async () => {
    window.history.replaceState(null, "", "/repos?owner=%40acme%2Fweb");
    reposListMock.mockResolvedValue({ org: "acme", total: 4, repos: REPOS });
    reposOwnersMock.mockResolvedValue({ api: ["@other/team"], web: [] });
    renderPage();
    await loadReposByHand();
    await screen.findByRole("option", { name: "@other/team" });
    expect(new URLSearchParams(window.location.search).get("owner")).toBe("@acme/web");
    expect(visibleNames()).toEqual([]);
    expect(screen.getByRole("button", { name: "Check protection" })).toBeDisabled();
  });

  it("keeps the shared owner when a successful scan only covers some repositories", async () => {
    window.history.replaceState(null, "", "/repos?owner=%40acme%2Fweb");
    reposOwnersMock.mockResolvedValue({ api: ["@other/team"], legacy: [] });
    renderPage();
    await loadReposByHand();
    await screen.findByRole("option", { name: "@other/team" });
    expect(new URLSearchParams(window.location.search).get("owner")).toBe("@acme/web");
    expect(screen.getByRole("button", { name: "Check protection" })).toBeDisabled();
    expect(visibleNames()).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(visibleNames()).toHaveLength(3));
  });

  it.each(["pending", "failed"])("prevents exports and selection while a shared owner lookup is %s", async (state) => {
    window.history.replaceState(null, "", "/repos?owner=%40acme%2Fweb");
    if (state === "pending") reposOwnersMock.mockReturnValue(new Promise(() => {}));
    else reposOwnersMock.mockRejectedValue(new Error("owners unavailable"));
    renderPage();
    await loadReposByHand();
    await waitFor(() => expect(reposOwnersMock).toHaveBeenCalledWith("acme"));
    fireEvent.click(screen.getByRole("button", { name: /export csv/i }));
    expect(downloadTextFileMock).not.toHaveBeenCalled();
    expect(screen.queryByLabelText("Select all visible repositories")).toBeNull();
    expect(screen.queryByLabelText("Select api")).toBeNull();
    expect(new URLSearchParams(window.location.search).get("owner")).toBe("@acme/web");
  });

  it("restores the owner from a shared URL once the owner list arrives (#2079)", async () => {
    window.history.replaceState(null, "", "/repos?owner=%40acme%2Fweb");
    let resolveOwners!: (owners: Record<string, string[]>) => void;
    reposOwnersMock.mockReturnValue(new Promise((resolve) => { resolveOwners = resolve; }));
    renderPage();
    await loadReposByHand();
    const check = screen.getByRole("button", { name: "Check protection" });
    expect(check).toBeDisabled();
    resolveOwners({ web: ["@acme/web"] });
    await waitFor(() => expect(check).toBeEnabled());
    expect(screen.getByLabelText("Filter by owner")).toHaveValue("@acme/web");
    expect(visibleNames()).toEqual(["web"]);
  });

  it("offers no owner filter when nothing is known about owners yet (#1351)", async () => {
    renderPage();
    await loadReposByHand();
    expect(screen.queryByLabelText("Filter by owner")).toBeNull();
  });

  it("filters by visibility, status and recent activity, and clears them again", async () => {
    renderPage();
    await loadReposByHand();
    expect(screen.queryByRole("button", { name: "Clear filters" })).toBeNull();

    fireEvent.change(screen.getByLabelText("Filter by visibility"), { target: { value: "private" } });
    await waitFor(() => expect(visibleNames()).toEqual(["api"]));

    fireEvent.change(screen.getByLabelText("Filter by visibility"), { target: { value: "all" } });
    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "archived" } });
    await waitFor(() => expect(visibleNames()).toEqual(["legacy"]));
    expect(screen.getByText("archived")).toBeInTheDocument(); // the row badge

    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "all" } });
    fireEvent.click(screen.getByLabelText(/No push in 90\+ days/));
    await waitFor(() => expect(visibleNames()).toEqual(["legacy"]));

    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(visibleNames().sort()).toEqual(["api", "legacy", "web"]));
  });

  it("checks protection on request, then filters to unprotected repos", async () => {
    securityMock.mockReset();
    securityMock.mockImplementation((_w: string, name: string) =>
      Promise.resolve({ repository: name, branch_protection: name === "web" ? "unprotected" : "protected", secret_scanning: "unknown" }),
    );
    renderPage();
    await loadReposByHand();

    const select = screen.getByLabelText("Filter by branch protection");
    expect(select).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Check protection" }));
    await waitFor(() => expect(select).not.toBeDisabled());
    expect(securityMock).toHaveBeenCalledTimes(3);

    fireEvent.change(select, { target: { value: "unprotected" } });
    await waitFor(() => expect(visibleNames()).toEqual(["web"]));
  });

  it("loads security scores on request, adds a Score column and sorts the worst first (#1287)", async () => {
    matrixMock.mockReset();
    const row = (repo: string, score: number, unknown_dimensions: string[] = []) => ({ repo, score, unknown_dimensions });
    matrixMock.mockResolvedValue({
      owner: "acme", repos: [row("api", 80), row("web", 40, ["code_scanning"])], summary: {}, repos_total: 3, repos_scanned: 2,
    });
    renderPage();
    await loadReposByHand();

    // Nothing is scored, and the sort offers no score option, until the matrix is loaded.
    expect(screen.queryByRole("columnheader", { name: "Score" })).not.toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /Score/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load security scores" }));

    expect(await screen.findByRole("columnheader", { name: "Score" })).toBeInTheDocument();
    expect(matrixMock).toHaveBeenCalledWith("acme", "");
    expect(screen.getByText("Scored 2 of 3 repositories")).toBeInTheDocument();
    expect(screen.getByText("80")).toBeInTheDocument();
    expect(screen.getByText("40*")).toHaveAttribute("title", expect.stringContaining("code_scanning"));

    fireEvent.change(screen.getByLabelText("Sort repositories"), { target: { value: "score" } });
    const order = () => screen.getAllByRole("link", { name: /^(api|web|legacy)$/ }).map((a) => a.textContent);
    await waitFor(() => expect(order()).toEqual(["web", "api", "legacy"])); // lowest first, the unscored one last
    expect(screen.getByTitle("Not part of the scored repositories")).toBeInTheDocument();
    expect(window.location.search).not.toContain("sort=score"); // needs the scan, so not shareable

    fireEvent.click(screen.getByLabelText("Worst 10 by score"));
    await waitFor(() => expect(order()).toEqual(["web", "api"])); // unscored repos are not candidates
  });

  it("adds the score to the CSV export only once scores are loaded (#1287)", async () => {
    matrixMock.mockReset();
    matrixMock.mockResolvedValue({
      owner: "acme", repos: [{ repo: "api", score: 90, unknown_dimensions: [] }], summary: {}, repos_total: 3, repos_scanned: 1,
    });
    renderPage();
    await loadReposByHand();
    fireEvent.click(screen.getByRole("button", { name: /export csv/i }));
    expect(downloadTextFileMock.mock.calls[0][1]).not.toContain("Security score");

    fireEvent.click(screen.getByRole("button", { name: "Load security scores" }));
    await screen.findByRole("columnheader", { name: "Score" });
    fireEvent.click(screen.getByRole("button", { name: /export csv/i }));
    const csv = downloadTextFileMock.mock.calls[1][1] as string;
    expect(csv).toContain("Security score");
    expect(csv).toMatch(/acme\/api,.*,90,/);
  });

  it("says why scores could not be loaded (#1287)", async () => {
    matrixMock.mockReset();
    matrixMock.mockRejectedValue(new Error("GitHub rate limit reached"));
    renderPage();
    await loadReposByHand();
    fireEvent.click(screen.getByRole("button", { name: "Load security scores" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load scores: GitHub rate limit reached");
  });

  it("keeps the latest scores if the same owner's earlier request finishes last (#2631)", async () => {
    const matrix = (score: number) => ({
      owner: "acme", repos: [{ repo: "api", score, unknown_dimensions: [] }], repos_scanned: 1, repos_total: 3,
    });
    let finishFirst!: (data: unknown) => void;
    matrixMock.mockReset();
    matrixMock.mockReturnValueOnce(new Promise((resolve) => { finishFirst = resolve; }));
    matrixMock.mockResolvedValueOnce(matrix(90));
    renderPage();
    await loadReposByHand();
    fireEvent.click(screen.getByRole("button", { name: "Load security scores" }));
    expect(await screen.findByRole("button", { name: "Scoring…" })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Load security scores" }));
    await screen.findByText("90");
    await act(async () => finishFirst(matrix(10)));
    expect(screen.getByText("90")).toBeInTheDocument();
    expect(screen.queryByText("10")).not.toBeInTheDocument();
  });

  it.each(["failed", "pending"])("clears a %s score request when another owner's repos load (#2631)", async (state) => {
    let failScore: (error: Error) => void = () => {};
    matrixMock.mockReset();
    matrixMock.mockImplementationOnce(() => new Promise((_, reject) => { failScore = reject; }));
    renderPage();
    await loadReposByHand();
    fireEvent.click(screen.getByRole("button", { name: "Load security scores" }));
    expect(await screen.findByRole("button", { name: "Scoring…" })).toBeDisabled();
    if (state === "failed") {
      failScore(new Error("acme limit"));
      expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load scores: acme limit");
    }

    reposListMock.mockResolvedValueOnce({ org: "globex", total: 1, repos: [repo("globex-svc")] });
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "globex" } });
    fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));
    await screen.findByText("globex-svc");
    expect(screen.queryByText(/Couldn't load scores/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Load security scores" })).toBeEnabled();

    if (state === "pending") await act(async () => failScore(new Error("late acme failure")));
    matrixMock.mockResolvedValueOnce({ repos: [], repos_scanned: 0, repos_total: 1 });
    fireEvent.click(screen.getByRole("button", { name: "Load security scores" }));
    await screen.findByRole("button", { name: "Reload scores" });
    expect(matrixMock).toHaveBeenLastCalledWith("globex", "");
    expect(screen.queryByText(/Couldn't load scores/)).not.toBeInTheDocument();
  });

  it("drops the protection filter when repos are reloaded, so the list is not left empty", async () => {
    securityMock.mockReset();
    securityMock.mockResolvedValue({ repository: "x", branch_protection: "protected", secret_scanning: "unknown" });
    renderPage();
    await loadReposByHand();

    fireEvent.click(screen.getByRole("button", { name: "Check protection" }));
    const select = screen.getByLabelText("Filter by branch protection");
    await waitFor(() => expect(select).not.toBeDisabled());
    fireEvent.change(select, { target: { value: "unprotected" } });
    await waitFor(() => expect(visibleNames()).toEqual([]));

    fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));
    await waitFor(() => expect(visibleNames().sort()).toEqual(["api", "legacy", "web"]));
    expect(screen.getByLabelText("Filter by branch protection")).toHaveValue("all");
  });

  it("retries repos whose protection check failed on the next click", async () => {
    securityMock.mockReset();
    securityMock.mockRejectedValue(new Error("boom"));
    renderPage();
    await loadReposByHand();

    const button = screen.getByRole("button", { name: "Check protection" });
    fireEvent.click(button);
    await waitFor(() => expect(securityMock).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(button).not.toBeDisabled());

    securityMock.mockResolvedValue({ repository: "x", branch_protection: "protected", secret_scanning: "unknown" });
    fireEvent.click(button);
    await waitFor(() => expect(securityMock).toHaveBeenCalledTimes(6));
  });

  it("selects repos (individually or all visible)", async () => {
    renderPage();
    await loadReposByHand();

    fireEvent.click(screen.getByLabelText("Select api"));
    expect(screen.getByText("1 selected")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Filter by visibility"), { target: { value: "public" } });
    await waitFor(() => expect(visibleNames().sort()).toEqual(["legacy", "web"]));
    fireEvent.click(screen.getByLabelText("Select all visible repositories"));
    expect(screen.getByText("2 selected")).toBeInTheDocument(); // "api" is hidden by the filter, so it is not counted (#1241)
  });

  it("counts and sends only the selected repos still on screen (#1241)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" })); // the Automation link needs a matching scope
    renderPage();
    await loadReposByHand();

    fireEvent.click(screen.getByLabelText("Select all visible repositories"));
    expect(screen.getByText("3 selected")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "archived" } });
    await waitFor(() => expect(visibleNames()).toEqual(["legacy"]));
    expect(screen.getByText("1 selected")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open in Automation" }).getAttribute("href")).toMatch(/repos=legacy$/);

    // Clearing the filter brings the earlier selection back.
    fireEvent.change(screen.getByLabelText("Filter by status"), { target: { value: "all" } });
    await waitFor(() => expect(screen.getByText("3 selected")).toBeInTheDocument());
    localStorage.removeItem("active_scope");
  });

  it("explains an empty result caused by the filters and counts matches against the total", async () => {
    renderPage();
    await loadReposByHand();

    fireEvent.change(screen.getByLabelText("Filter by language"), { target: { value: "TypeScript" } });
    fireEvent.change(screen.getByLabelText("Filter by visibility"), { target: { value: "private" } });

    expect(await screen.findByText(/No repositories match your filters/)).toBeInTheDocument();
    expect(screen.getByText("0 of 3")).toBeInTheDocument();
  });

  it("falls back to any language when a different org's list no longer has the chosen one", async () => {
    renderPage();
    await loadReposByHand();
    fireEvent.change(screen.getByLabelText("Filter by language"), { target: { value: "TypeScript" } });
    await waitFor(() => expect(visibleNames()).toEqual(["web"]));

    reposListMock.mockResolvedValue({ org: "other", total: 1, repos: [repo("solo", { language: "Go" })] });
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "other" } });
    fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));

    await screen.findByText("solo");
    expect(screen.getByLabelText("Filter by language")).toHaveValue("");
  });

  it("forgets a language filter that the next org doesn't have, so it can't come back later", async () => {
    renderPage();
    await loadReposByHand();
    fireEvent.change(screen.getByLabelText("Filter by language"), { target: { value: "TypeScript" } });
    await waitFor(() => expect(visibleNames()).toEqual(["web"]));

    reposListMock.mockResolvedValue({ org: "other", total: 1, repos: [repo("solo", { language: "Go" })] });
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "other" } });
    fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));
    await screen.findByText("solo");

    // back to an org that does have TypeScript: the old choice must not silently narrow the list
    reposListMock.mockResolvedValue({ org: "acme", total: 3, repos: REPOS });
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));
    await screen.findByText("api");

    expect(screen.getByLabelText("Filter by language")).toHaveValue("");
    expect(visibleNames().sort()).toEqual(["api", "legacy", "web"]);
  });
});

describe("ReposPage auto-load", () => {
  beforeEach(() => {
    localStorage.clear();
    window.history.replaceState(null, "", "/repos");
    tokensListMock.mockReset();
    tokensListMock.mockResolvedValue([]);
    reposListMock.mockReset();
    reposListMock.mockResolvedValue({ org: "acme", total: 3, repos: REPOS });
    installationsListMock.mockReset();
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockReset();
    installationsListForOrgMock.mockResolvedValue([]);
  });

  afterEach(() => cleanup());

  function setScope(login: string) {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login }));
  }

  it("loads the active org's repositories on its own when the GitHub App covers it", async () => {
    setScope("acme");
    installationsListForOrgMock.mockResolvedValue([
      { id: 2, account_login: "acme", account_type: "Organization", installation_id: 99, created_at: "2026-07-20T00:00:00Z" },
    ]);

    renderPage();

    expect(await screen.findByText("api")).toBeInTheDocument();
    expect(reposListMock).toHaveBeenCalledTimes(1);
    expect(reposListMock).toHaveBeenCalledWith("acme", "");
  });

  it("loads when there is a saved token and no installation", async () => {
    setScope("acme");
    tokensListMock.mockResolvedValue([{ org: "acme" }]);

    renderPage();

    expect(await screen.findByText("api")).toBeInTheDocument();
    expect(reposListMock).toHaveBeenCalledWith("acme", "");
  });

  it("does not guess: with neither an installation nor a saved token the user still clicks Load", async () => {
    setScope("acme");

    renderPage();

    await waitFor(() => expect(tokensListMock).toHaveBeenCalled());
    await waitFor(() => expect(installationsListForOrgMock).toHaveBeenCalled());
    expect(reposListMock).not.toHaveBeenCalled();
  });

  it("never auto-loads for a name the user types, only for the active scope's org", async () => {
    installationsListForOrgMock.mockResolvedValue([
      { id: 2, account_login: "acme", account_type: "Organization", installation_id: 99, created_at: "2026-07-20T00:00:00Z" },
    ]);

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });

    await waitFor(() => expect(installationsListForOrgMock).toHaveBeenCalledWith("acme"));
    await waitFor(() => expect(screen.queryByText("GitHub Token")).not.toBeInTheDocument());
    expect(reposListMock).not.toHaveBeenCalled();
  });

  it("prefers the installation over a saved token that resolved first", async () => {
    setScope("acme");
    tokensListMock.mockResolvedValue([{ org: "acme" }]);
    let resolveInstalls: (v: unknown) => void = () => {};
    installationsListForOrgMock.mockReturnValue(new Promise((resolve) => (resolveInstalls = resolve)));

    renderPage();
    await waitFor(() => expect(tokensListMock).toHaveBeenCalled());
    // the saved token is in hand, but the installation lookup hasn't answered: don't decide yet
    expect(reposListMock).not.toHaveBeenCalled();

    await act(async () => {
      resolveInstalls([{ id: 2, account_login: "acme", account_type: "Organization", installation_id: 99, created_at: "2026-07-20T00:00:00Z" }]);
    });

    await screen.findByText("api");
    expect(reposListMock).toHaveBeenCalledTimes(1);
    expect(reposListMock).toHaveBeenCalledWith("acme", "");
  });

  it("loads the next org as soon as the one still in flight finishes", async () => {
    setScope("acme");
    installationsListForOrgMock.mockImplementation((login: string) =>
      Promise.resolve([{ id: 2, account_login: login, account_type: "Organization", installation_id: 99, created_at: "2026-07-20T00:00:00Z" }]),
    );
    let finishAcme: (v: unknown) => void = () => {};
    reposListMock.mockImplementation((org: string) =>
      org === "acme"
        ? new Promise((resolve) => (finishAcme = resolve))
        : Promise.resolve({ org, total: 1, repos: [repo("globex-svc")] }),
    );

    renderPage();
    await waitFor(() => expect(reposListMock).toHaveBeenCalledWith("acme", ""));

    // switch accounts while acme's request is still pending
    act(() => {
      localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "globex" }));
      window.dispatchEvent(new Event("clevis:active-scope-changed"));
    });
    expect(reposListMock).toHaveBeenCalledTimes(1);

    await act(async () => {
      finishAcme({ org: "acme", total: 1, repos: [repo("acme-svc")] });
    });

    await waitFor(() => expect(reposListMock).toHaveBeenCalledWith("globex", ""));
    expect(await screen.findByText("globex-svc")).toBeInTheDocument();
  });

  it("loads once per org: editing the box or clicking Load again doesn't re-trigger it", async () => {
    setScope("acme");
    installationsListForOrgMock.mockResolvedValue([
      { id: 2, account_login: "acme", account_type: "Organization", installation_id: 99, created_at: "2026-07-20T00:00:00Z" },
    ]);

    renderPage();
    await screen.findByText("api");
    expect(reposListMock).toHaveBeenCalledTimes(1);

    fireEvent.change(screen.getByPlaceholderText("Filter by name…"), { target: { value: "w" } });
    await waitFor(() => expect(screen.queryByText("api")).not.toBeInTheDocument());
    expect(reposListMock).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /load repositories/i }));
    await waitFor(() => expect(reposListMock).toHaveBeenCalledTimes(2));
  });

  it("exports exactly the filtered rows, with 'unknown' protection for repos that were not checked", async () => {
    renderPage();
    await loadReposByHand();

    fireEvent.change(screen.getByLabelText("Filter by language"), { target: { value: "Python" } });
    await waitFor(() => expect(visibleNames().sort()).toEqual(["api", "legacy"]));
    fireEvent.click(screen.getByRole("button", { name: /export csv/i }));

    const [filename, csv, mime] = downloadTextFileMock.mock.calls[0];
    expect(filename).toMatch(/^clevis-repos-acme-\d{4}-\d{2}-\d{2}\.csv$/);
    expect(mime).toBe("text/csv");
    const lines = csv.split(String.fromCharCode(13, 10));
    expect(lines[0]).toContain("Repository,Visibility,Archived,Language,Stars");
    expect(lines).toHaveLength(3); // header + api + legacy, not web
    const legacy = lines.find((l: string) => l.startsWith("acme/legacy"));
    expect(legacy).toContain("public,yes,Python");
    expect(legacy).toContain(",unknown,"); // protection never checked
    expect(legacy).toContain("2020-01-01T00:00:00Z,yes"); // archived long ago: no push in 90+ days
    expect(csv).not.toContain("acme/web");
  });
});
