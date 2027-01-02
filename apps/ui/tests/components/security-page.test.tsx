import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSyncExternalStore } from "react";

const tokensListMock = vi.fn();
const tokensUpsertMock = vi.fn();
const analyticsOverviewMock = vi.fn();
const analyticsHistoryMock = vi.fn();
const analyticsExportMock = vi.fn();
const analyticsChangesMock = vi.fn();
const analyticsLatestScanMock = vi.fn();
const downloadTextFileMock = vi.fn();
const complianceControlsMock = vi.fn();
const targetScoreMock = vi.fn();

vi.mock("@/lib/download", () => ({
  downloadTextFile: (...args: unknown[]) => downloadTextFileMock(...args),
}));
const securityMatrixMock = vi.fn();
const secretScanningMock = vi.fn();
const remediateMock = vi.fn();
const installationsListMock = vi.fn();
const installationsListForOrgMock = vi.fn();

// Minimal reactive store standing in for searchParams so router.replace() re-renders.
let mockSearchParams = new URLSearchParams();
const searchParamsListeners = new Set<() => void>();
const routerReplaceMock = vi.fn((url: string) => {
  mockSearchParams = new URLSearchParams(url.split("?")[1] ?? "");
  searchParamsListeners.forEach((listener) => listener());
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: routerReplaceMock }),
  useSearchParams: () =>
    useSyncExternalStore(
      (listener) => {
        searchParamsListeners.add(listener);
        return () => searchParamsListeners.delete(listener);
      },
      () => mockSearchParams,
    ),
}));

const orgsMineMock = vi.fn().mockResolvedValue([]);
const scheduledScanStatusMock = vi.fn().mockRejectedValue(new Error("not an admin"));
// Workspace admin by default (saved tokens are admin-only); member tests flip it.
let mockIsWorkspaceAdmin = true
vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({ user: { is_workspace_admin: mockIsWorkspaceAdmin } }),
}))

vi.mock("@/lib/api/client", async (importOriginal) => ({
  normalizeCheckValue: (await importOriginal<typeof import("@/lib/api/client")>()).normalizeCheckValue,
  describeProgress: (p: { done: number; total: number; unit?: string }) => `${p.done} of ${p.total} ${p.unit ?? "repos"}`,
  api: {
    tokens: {
      list: (...args: unknown[]) => tokensListMock(...args),
      upsert: (...args: unknown[]) => tokensUpsertMock(...args),
    },
    analytics: {
      overview: (...args: unknown[]) => analyticsOverviewMock(...args),
      history: (...args: unknown[]) => analyticsHistoryMock(...args),
      exportHistory: (...args: unknown[]) => analyticsExportMock(...args),
      changes: (...args: unknown[]) => analyticsChangesMock(...args),
      latestScan: (...args: unknown[]) => analyticsLatestScanMock(...args),
    },
    orgs: {
      mine: (...args: unknown[]) => orgsMineMock(...args),
      targetScore: (...args: unknown[]) => targetScoreMock(...args),
      scheduledScanStatus: (...args: unknown[]) => scheduledScanStatusMock(...args),
    },
    compliance: { controls: (...args: unknown[]) => complianceControlsMock(...args) },
    security: {
      matrix: (...args: unknown[]) => securityMatrixMock(...args),
      secretScanning: (...args: unknown[]) => secretScanningMock(...args),
      remediate: (...args: unknown[]) => remediateMock(...args),
    },
    installations: {
      list: (...args: unknown[]) => installationsListMock(...args),
      listForOrg: (...args: unknown[]) => installationsListForOrgMock(...args),
    },
  },
}));

// Recharts can't be clicked meaningfully in jsdom; expose the point-click hook as a button instead.
vi.mock("@/components/charts/area-time-chart", () => ({
  AreaTimeChart: ({ onPointClick }: { onPointClick?: (i: number) => void }) =>
    onPointClick ? (
      <button type="button" onClick={() => onPointClick(0)}>
        trend-point
      </button>
    ) : null,
}));

// The note has its own tests; here only whether the page mounts it, and with what the scan skipped, matters.
vi.mock("@/components/scoring-exclusions-note", () => ({
  ScoringExclusionsNote: ({ orgLogin, matched }: { orgLogin: string; matched?: string[] }) => (
    <p>{`exclusions-note ${orgLogin} ${(matched ?? []).join(",")}`}</p>
  ),
}));

// Keeps the real panel and adds a button that fires its onApplied hook, so the page's reaction to a
// finished bulk fix can be checked without driving the panel's whole preview/apply flow.
vi.mock("@/components/bulk-fix-panel", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/bulk-fix-panel")>();
  return {
    ...actual,
    BulkFixPanel: (props: React.ComponentProps<typeof actual.BulkFixPanel>) => (
      <>
        <actual.BulkFixPanel {...props} />
        <button type="button" onClick={() => props.onApplied?.()}>
          bulk-applied
        </button>
      </>
    ),
  };
});

import SecurityPage from "@/app/security/page";

function renderPage(queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
})) {
  return render(
    <QueryClientProvider client={queryClient}>
      <SecurityPage />
    </QueryClientProvider>,
  );
}

describe("SecurityPage", () => {
  beforeEach(() => {
    mockIsWorkspaceAdmin = true;
    tokensListMock.mockReset();
    tokensUpsertMock.mockReset();
    analyticsOverviewMock.mockReset();
    complianceControlsMock.mockReset();
    targetScoreMock.mockReset();
    analyticsHistoryMock.mockReset();
    securityMatrixMock.mockReset();
    secretScanningMock.mockReset();
    remediateMock.mockReset();
    routerReplaceMock.mockClear();
    analyticsExportMock.mockReset();
    downloadTextFileMock.mockReset();
    tokensListMock.mockResolvedValue([]);
    analyticsHistoryMock.mockResolvedValue([]);
    analyticsChangesMock.mockReset();
    analyticsLatestScanMock.mockReset();
    analyticsLatestScanMock.mockRejectedValue(new Error("No scan yet"));
    analyticsChangesMock.mockResolvedValue({ org: "acme", has_previous: false, scanned_at: null, score: null, comparable: true, changes: [] });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    secretScanningMock.mockResolvedValue({ repository: "acme/demo", alerts: [] });
    installationsListMock.mockReset();
    installationsListMock.mockResolvedValue([]);
    installationsListForOrgMock.mockReset();
    installationsListForOrgMock.mockResolvedValue([]);
    mockSearchParams = new URLSearchParams();
    localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("looks the org up once after typing pauses, not once per keystroke", async () => {
    renderPage();
    const box = screen.getByLabelText("Organization");
    for (const value of ["a", "ac", "acm", "acme"]) fireEvent.change(box, { target: { value } });

    await waitFor(() => expect(tokensListMock).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(installationsListForOrgMock).toHaveBeenCalledWith("acme"));
    expect(installationsListForOrgMock).toHaveBeenCalledTimes(1);
    expect(analyticsHistoryMock).toHaveBeenCalledTimes(1);
    expect(analyticsHistoryMock).toHaveBeenCalledWith("acme");
  });

  it("scans the org it looked up when the name has a trailing space (#2165)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 90, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [{
        repo: "acme-repo", branch_protection: true, secret_scanning: true, dependabot_enabled: true,
        dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false,
        score: 100, unknown_dimensions: [], alerts_source: "github",
      }],
      summary: { fully_compliant_count: 1, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    renderPage();
    const box = screen.getByLabelText("Organization");
    fireEvent.change(box, { target: { value: "acme " } });
    await waitFor(() => expect(installationsListForOrgMock).toHaveBeenCalledWith("acme"));

    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await waitFor(() => expect(analyticsOverviewMock).toHaveBeenCalled());
    expect(analyticsOverviewMock.mock.calls[0][0]).toBe("acme");
    await waitFor(() => expect(securityMatrixMock).toHaveBeenCalled());
    expect(securityMatrixMock.mock.calls[0][0]).toBe("acme");
    // The matrix came back for the same (trimmed) owner, so its first repo is applied and its alerts load.
    await waitFor(() => expect(secretScanningMock).toHaveBeenCalledWith("acme", "acme-repo", ""));
    // The results belong to the same name, so the page keeps them instead of treating them as stale.
    expect(await screen.findByText("90")).toBeInTheDocument();
  });

  it("shows the changed-since-last-scan panel for the active org scope", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    renderPage();
    await waitFor(() => expect(screen.getByText("Changed since the last scan")).toBeInTheDocument());
    expect(analyticsChangesMock).toHaveBeenCalledWith("acme");
  });

  it("shows how many checks are done on the Scan button while the scan runs (#1414)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    let finish: (v: unknown) => void = () => {};
    analyticsOverviewMock.mockImplementation(
      (_owner: string, _token: string, onProgress?: (p: { done: number; total: number; unit: string }) => void) => {
        onProgress?.({ done: 4, total: 13, unit: "checks" });
        return new Promise((resolve) => {
          finish = resolve;
        });
      },
    );
    renderPage();
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    expect(await screen.findByRole("button", { name: "Scanning, 4 of 13 checks…" })).toBeDisabled();
    finish({ owner: "acme", score: 90, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });
    expect(await screen.findByRole("button", { name: /run scan|rescan/i })).not.toBeDisabled();
  });

  it.each([
    [90, "var(--score-good)"],
    [50, "var(--score-mid)"],
    [20, "var(--score-low)"],
    [null, "var(--muted-foreground)"],
  ] as const)("uses theme-aware CSS variable for score %s gauge ring and number (#2404)", async (score, expectedColor) => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score, total_checks: score === null ? 0 : 10, failed_checks: 0, repo_count: 1, checks: [] });
    renderPage();
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    const label = score === null ? "n/a" : String(score);
    const valueEl = await screen.findByText(label);
    expect(valueEl.getAttribute("style")).toContain(`color: ${expectedColor}`);
    const gaugeSvg = screen.getByRole("img", {
      name: score === null ? "Security score: not available" : `Security score: ${score} out of 100`,
    });
    const progressCircle = gaugeSvg.querySelectorAll("circle")[1];
    expect(progressCircle?.getAttribute("stroke")).toBe(expectedColor);
  });

  it("shows the score's change since the previous scan under the gauge (#1285)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 85, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });
    analyticsChangesMock.mockResolvedValue({
      org: "acme", has_previous: true, previous_scanned_at: "2026-11-26T00:00:00Z", scanned_at: "2026-11-27T00:00:00Z",
      previous_score: 90, score: 85, comparable: true, changes: [],
    });
    renderPage();
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    expect(await screen.findByText("-5 vs last scan")).toBeInTheDocument();
  });

  it("leaves the change out when the gauge shows a different scan than the comparison ends at", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 60, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });
    analyticsChangesMock.mockResolvedValue({
      org: "acme", has_previous: true, previous_scanned_at: "2026-11-26T00:00:00Z", scanned_at: "2026-11-27T00:00:00Z",
      previous_score: 90, score: 85, comparable: true, changes: [],
    });
    renderPage();
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await screen.findByText(/Results — acme/);
    expect(screen.queryByText(/vs last scan/)).not.toBeInTheDocument();
  });

  it("does not show the changed-since-last-scan panel without an org scope", async () => {
    renderPage();
    await waitFor(() => expect(analyticsHistoryMock).not.toHaveBeenCalled());
    expect(screen.queryByText("Changed since the last scan")).not.toBeInTheDocument();
    expect(analyticsChangesMock).not.toHaveBeenCalled();
  });

  it("hides the GitHub Token field when an installation covers the entered org", async () => {
    installationsListMock.mockResolvedValue([
      { id: 1, account_login: "acme", account_type: "Organization", installation_id: 42, created_at: "2026-07-20T00:00:00Z" },
    ]);
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    await waitFor(() => {
      expect(screen.queryByText("GitHub Token")).not.toBeInTheDocument();
    });
  });

  it("hides the GitHub Token field when an installation covers the entered org with trailing whitespace", async () => {
    // "acme " (untrimmed) must still match an "acme" installation and hide the token field.
    installationsListMock.mockResolvedValue([
      { id: 1, account_login: "acme", account_type: "Organization", installation_id: 42, created_at: "2026-07-20T00:00:00Z" },
    ]);
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme " } });
    await waitFor(() => {
      expect(screen.queryByText("GitHub Token")).not.toBeInTheDocument();
    });
  });

  it("hides the GitHub Token field when an org-level installation covers the entered org", async () => {
    // installations.list() is personal-only; org installs need the org-scoped endpoint.
    installationsListForOrgMock.mockResolvedValue([
      { id: 2, account_login: "acme", account_type: "Organization", installation_id: 99, created_at: "2026-07-20T00:00:00Z" },
    ]);
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    await waitFor(() => {
      expect(installationsListForOrgMock).toHaveBeenCalledWith("acme");
      expect(screen.queryByText("GitHub Token")).not.toBeInTheDocument();
    });
  });

  it("still shows the GitHub Token field when the org-installation lookup errors (e.g. not a recognized org member)", async () => {
    installationsListForOrgMock.mockRejectedValue(new Error("403"));
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    await waitFor(() => {
      expect(screen.getByText("GitHub Token")).toBeInTheDocument();
    });
  });

  it("offers 'Save token for this org' to a workspace admin who typed a token (#660)", async () => {
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.change(await screen.findByPlaceholderText(/leave blank to use the connected GitHub App/i), { target: { value: "ghp_typed" } });

    expect(await screen.findByText("Save token for this org")).toBeInTheDocument();
  });

  it("hides 'Save token for this org' from a non-admin, since saved tokens are admin-only (#660)", async () => {
    mockIsWorkspaceAdmin = false;
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.change(await screen.findByPlaceholderText(/leave blank to use the connected GitHub App/i), { target: { value: "ghp_typed" } });

    await screen.findByDisplayValue("ghp_typed");
    expect(screen.queryByText("Save token for this org")).not.toBeInTheDocument();
  });

  it("shows n/a, not a perfect score, for a scan that scored no checks", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: null, total_checks: 0, failed_checks: 0, repo_count: 0,
      checks: [{
        id: "repository_license_present", title: "License present", severity: "low", remediation: "",
        status: "pass", scored: false, informational: true, value: null,
      }],
    });
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    expect(await screen.findByLabelText("Security score: not available")).toBeInTheDocument();
    expect(screen.getByText("n/a")).toBeInTheDocument();
    expect(screen.getByText("No checks were scored")).toBeInTheDocument();
  });

  it("tells a member of the org which repositories the scan left out of scoring (#1276)", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, excluded_repos: ["sandbox-1"],
      checks: [],
    });
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    expect(await screen.findByText("exclusions-note acme sandbox-1")).toBeInTheDocument();
  });

  it("does not show the exclusions note for a login the caller is not a member of", async () => {
    orgsMineMock.mockResolvedValue([]);
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await screen.findByText(/Results — acme/);
    expect(screen.queryByText(/exclusions-note/)).not.toBeInTheDocument();
  });

  it("shows a banner when a member's org score is under its target (#1278)", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    targetScoreMock.mockResolvedValue({ target: 85 });
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 72, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    expect(await screen.findByText(/Score 72 is 13 points below the organization/)).toBeInTheDocument();
    expect(targetScoreMock).toHaveBeenCalledWith("acme");
  });

  it("does not read the target for an org the caller is not in", async () => {
    orgsMineMock.mockResolvedValue([]);
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 72, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await screen.findByText(/Results — acme/);
    expect(targetScoreMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("allows running a scan with no token entered (GitHub App fallback)", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme",
      score: 100,
      total_checks: 0,
      failed_checks: 0,
      repo_count: 0,
      checks: [],
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });

    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());

    fireEvent.click(scanButton);

    await waitFor(() => expect(analyticsOverviewMock).toHaveBeenCalledWith("acme", "", expect.any(Function)));
  });

  it("counts errored checks in the donut so its total matches the gauge's check count (#666)", async () => {
    const check = (id: string, status: string, severity = "high") => ({
      id, title: id, severity, remediation: "", status, value: { type: "boolean", enabled: false },
    });
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 33, total_checks: 3, failed_checks: 2, repo_count: 1,
      checks: [check("a", "pass"), check("b", "fail"), check("c", "error")],
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    // The donut's centre is the sum of its slices: pass + fail + error = all 3 checks.
    await waitFor(() => expect(screen.getByText("checks").previousElementSibling).toHaveTextContent("3"));
  });

  const STORED_SCAN = {
    owner: "acme", score: 67, total_checks: 3, failed_checks: 1,
    scanned_at: new Date(Date.now() - 3 * 3_600_000).toISOString(),
    checks: [{ id: "c1", title: "Stored failing check", severity: "high", remediation: "", status: "fail", value: { type: "boolean", enabled: false } }],
  };

  it("shows the org's last stored scan on load, with when it ran and a Rescan button", async () => {
    analyticsLatestScanMock.mockResolvedValue(STORED_SCAN);
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });

    expect(await screen.findByText("Stored failing check")).toBeInTheDocument();
    expect(screen.getByText(/Last scanned/)).toBeInTheDocument();
    expect(screen.getByText("3 hours ago")).toBeInTheDocument();
    expect(analyticsLatestScanMock).toHaveBeenCalledWith("acme");
    expect(analyticsOverviewMock).not.toHaveBeenCalled(); // no GitHub calls just to look
    expect(screen.getByRole("button", { name: "Rescan" })).toBeInTheDocument();
  });

  it("warns that a stored scan is old and offers to scan now (#1413)", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    analyticsLatestScanMock.mockResolvedValue({ ...STORED_SCAN, scanned_at: new Date(Date.now() - 9 * 86_400_000).toISOString(), stale_after_days: 7 });
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 100, total_checks: 1, failed_checks: 0, repo_count: 1, checks: [] });
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });

    expect(await screen.findByText(/so this score may be out of date/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Scan now" }));
    await waitFor(() => expect(analyticsOverviewMock).toHaveBeenCalled());
    orgsMineMock.mockResolvedValue([]); // the mock is shared; later tests expect no memberships
  });

  it("replaces the stored results with the fresh ones when a rescan finishes", async () => {
    analyticsLatestScanMock.mockResolvedValue(STORED_SCAN);
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 1, failed_checks: 0, repo_count: 1,
      checks: [{ id: "c2", title: "Fresh passing check", severity: "low", remediation: "", status: "pass", value: null }],
    });
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    await screen.findByText("Stored failing check");

    fireEvent.click(screen.getByRole("button", { name: "Rescan" }));

    expect(await screen.findByText("Fresh passing check")).toBeInTheDocument();
    expect(screen.queryByText("Stored failing check")).not.toBeInTheDocument();
    expect(screen.queryByText(/Last scanned/)).not.toBeInTheDocument();
  });

  it("keeps the stored results visible while a rescan runs", async () => {
    analyticsLatestScanMock.mockResolvedValue(STORED_SCAN);
    analyticsOverviewMock.mockReturnValue(new Promise(() => {}));
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    await screen.findByText("Stored failing check");

    fireEvent.click(screen.getByRole("button", { name: "Rescan" }));

    expect(await screen.findByText(/Rescanning…/)).toBeInTheDocument();
    expect(screen.getByText("Stored failing check")).toBeInTheDocument();
  });

  it("shows no results area, and still offers Run scan, when nothing is stored", async () => {
    renderPage(); // latestScan rejects: never scanned, or not an org the caller belongs to
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    await waitFor(() => expect(analyticsLatestScanMock).toHaveBeenCalled());

    expect(screen.queryByText(/Results —/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run scan" })).toBeInTheDocument();
  });

  it("drops the previous owner's scan results and stops querying for them when the owner changes (#549)", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 50, total_checks: 1, failed_checks: 1, repo_count: 1,
      checks: [{ id: "c1", title: "Acme-only check", severity: "high", remediation: "", status: "fail", value: { type: "boolean", enabled: false } }],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [{
        repo: "acme-repo", branch_protection: true, secret_scanning: true, dependabot_enabled: true,
        dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false,
        score: 100, unknown_dimensions: [], alerts_source: "github",
      }],
      summary: { fully_compliant_count: 1, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });

    renderPage();
    const ownerInput = screen.getByPlaceholderText("e.g. octocat");
    fireEvent.change(ownerInput, { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);
    expect(await screen.findByText("Acme-only check")).toBeInTheDocument();
    await waitFor(() => expect(secretScanningMock).toHaveBeenCalledWith("acme", "acme-repo", ""));

    secretScanningMock.mockClear();
    fireEvent.change(ownerInput, { target: { value: "beta" } });

    await waitFor(() => expect(screen.queryByText("Acme-only check")).not.toBeInTheDocument());
    expect(secretScanningMock).not.toHaveBeenCalled();
  });

  it("tells a plain member the secret scanning alerts are for admins, without asking for them", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [{
        repo: "acme-repo", branch_protection: true, secret_scanning: true, dependabot_enabled: true,
        dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false,
        score: 100, unknown_dimensions: [], alerts_source: "github",
      }],
      summary: { fully_compliant_count: 1, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    expect(await screen.findByText(/Only organization admins can see secret scanning alerts/)).toBeInTheDocument();
    expect(secretScanningMock).not.toHaveBeenCalled();
    orgsMineMock.mockResolvedValue([]); // the mock is shared; later tests expect no memberships
  });

  it("rescans the matrix and score after a bulk fix is applied (#986)", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 1, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [{
        repo: "acme-repo", branch_protection: false, secret_scanning: true, dependabot_enabled: true,
        dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false,
        score: 80, unknown_dimensions: [], alerts_source: "github",
      }],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);
    fireEvent.click(await screen.findByRole("button", { name: "bulk-applied" }));

    await waitFor(() => expect(analyticsOverviewMock).toHaveBeenCalledTimes(2));
    expect(securityMatrixMock).toHaveBeenCalledTimes(2);
  });

  it("keeps the bulk fixer mounted while the re-scan after an apply is pending (#1156)", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 1, checks: [],
    });
    const matrix = {
      owner: "acme",
      repos: [{
        repo: "acme-repo", branch_protection: false, secret_scanning: true, dependabot_enabled: true,
        dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false,
        score: 80, unknown_dimensions: [], alerts_source: "github",
      }],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    };
    securityMatrixMock.mockResolvedValueOnce(matrix).mockReturnValueOnce(new Promise(() => {})); // the re-scan never settles

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);
    fireEvent.click(await screen.findByRole("button", { name: "bulk-applied" }));

    await waitFor(() => expect(securityMatrixMock).toHaveBeenCalledTimes(2));
    expect(screen.getByText("Fix many repos at once")).toBeInTheDocument();
  });

  it("adds a controls-at-risk column to the matrix from the control mapping (#1277)", async () => {
    complianceControlsMock.mockResolvedValue({
      frameworks: [{ id: "soc2", name: "SOC 2", version: "2017" }],
      checks: { repository_default_branch_protection_enabled: [{ framework: "soc2", id: "CC8.1", name: "Change management" }] },
    });
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 1, checks: [] });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [{
        repo: "acme-repo", branch_protection: false, secret_scanning: true, dependabot_enabled: true,
        dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false,
        score: 80, unknown_dimensions: [], alerts_source: "github",
      }],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    expect(await screen.findByText("Controls at risk")).toBeInTheDocument();
    expect(screen.getByText("CC8.1")).toBeInTheDocument();
  });

  it("refreshes the cockpit (Overview score, sidebar dot) when a scan finishes", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme", repos: [],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");

    renderPage(queryClient);
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["analytics.cockpit", "acme"] }));
  });

  it("says when the matrix covers only some of the org's repositories (#897)", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 150, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [{
        repo: "acme-repo", branch_protection: true, secret_scanning: true, dependabot_enabled: true,
        dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false,
        score: 100, unknown_dimensions: [], alerts_source: "github",
      }],
      summary: { fully_compliant_count: 1, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
      repos_total: 150,
      repos_scanned: 20,
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    expect(await screen.findByText(/Showing 20 of 150 repositories/)).toBeInTheDocument();
  });

  it("shows a scan failure for the owner it was run for, and drops it once the owner changes (#549)", async () => {
    analyticsOverviewMock.mockRejectedValue(new Error("scan exploded"));

    renderPage();
    const ownerInput = screen.getByPlaceholderText("e.g. octocat");
    fireEvent.change(ownerInput, { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    expect(await screen.findByTestId("scan-error")).toHaveTextContent("scan exploded");

    fireEvent.change(ownerInput, { target: { value: "beta" } });
    await waitFor(() => expect(screen.queryByTestId("scan-error")).not.toBeInTheDocument());
  });

  it("shows the results card with a pending state while a scan is running (#549)", async () => {
    analyticsOverviewMock.mockReturnValue(new Promise(() => {})); // never settles

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await waitFor(() => expect(screen.getByRole("button", { name: /scanning/i })).toBeInTheDocument());
    expect(analyticsOverviewMock).toHaveBeenCalledWith("acme", "", expect.any(Function));
  });

  it("runs a scan on Enter in the organization field with no token entered", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme",
      score: 100,
      total_checks: 0,
      failed_checks: 0,
      repo_count: 0,
      checks: [],
    });

    renderPage();

    const orgInput = screen.getByPlaceholderText("e.g. octocat");
    fireEvent.change(orgInput, { target: { value: "acme" } });
    await waitFor(() => expect(screen.getByRole("button", { name: /run scan/i })).not.toBeDisabled());

    fireEvent.keyDown(orgInput, { key: "Enter" });
    await waitFor(() => expect(analyticsOverviewMock).toHaveBeenCalledWith("acme", "", expect.any(Function)));
  });

  it("runs a scan on Enter in the token field", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme",
      score: 100,
      total_checks: 0,
      failed_checks: 0,
      repo_count: 0,
      checks: [],
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const tokenInput = screen.getByPlaceholderText(/leave blank to use the connected GitHub App/i);
    fireEvent.change(tokenInput, { target: { value: "ghp_test" } });

    fireEvent.keyDown(tokenInput, { key: "Enter" });
    await waitFor(() => expect(analyticsOverviewMock).toHaveBeenCalledWith("acme", "ghp_test", expect.any(Function)));
  });

  it("shows an error when saving the token fails", async () => {
    tokensUpsertMock.mockRejectedValue(new Error("Invalid token format"));

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.change(screen.getByPlaceholderText(/leave blank to use the connected GitHub App/i), {
      target: { value: "ghp_test" },
    });
    fireEvent.click(await screen.findByText("Save token for this org"));

    await waitFor(() => expect(screen.getByTestId("save-token-error")).toHaveTextContent("Invalid token format"));
  });

  it("renders the score trend chart once 2+ history points are available", async () => {
    analyticsHistoryMock.mockResolvedValue([
      { id: 2, owner: "acme", score: 90, total_checks: 3, failed_checks: 0, created_at: "2026-07-17T00:00:00Z" },
      { id: 1, owner: "acme", score: 70, total_checks: 3, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ]);
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme",
      score: 90,
      total_checks: 0,
      failed_checks: 0,
      repo_count: 0,
      checks: [],
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await waitFor(() => expect(screen.getByText(/Score trend \(last 2 scans\)/)).toBeInTheDocument());
  });

  it("loads a day-bucketed trend for the range picked in the trend selector", async () => {
    const history = [
      { id: 2, owner: "acme", score: 90, total_checks: 3, failed_checks: 0, created_at: "2026-07-17T00:00:00Z" },
      { id: 1, owner: "acme", score: 70, total_checks: 3, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ];
    analyticsHistoryMock.mockResolvedValue(history);
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 90, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    fireEvent.change(await screen.findByLabelText("Score trend range"), { target: { value: "90d" } });

    await waitFor(() => expect(analyticsHistoryMock).toHaveBeenCalledWith("acme", "90d"));
    expect(await screen.findByText(/Score trend \(90 days, last scan of each day\)/)).toBeInTheDocument();
  });

  it("shows the trend error with Retry when the range request fails (#2293)", async () => {
    const history = [
      { id: 2, owner: "acme", score: 90, total_checks: 3, failed_checks: 0, created_at: "2026-07-17T00:00:00Z" },
      { id: 1, owner: "acme", score: 70, total_checks: 3, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ];
    analyticsHistoryMock.mockResolvedValueOnce(history);
    analyticsHistoryMock.mockRejectedValueOnce(new Error("gateway timeout"));
    analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 90, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    fireEvent.change(await screen.findByLabelText("Score trend range"), { target: { value: "90d" } });
    await waitFor(() => expect(analyticsHistoryMock).toHaveBeenCalledWith("acme", "90d"));

    expect(await screen.findByText(/Couldn't load the score trend: gateway timeout/)).toBeInTheDocument();
    expect(screen.queryByText(/Not enough scans in this range/)).not.toBeInTheDocument();

    analyticsHistoryMock.mockResolvedValueOnce(history);
    // The page has more than one retry affordance; the trend's is the last one rendered.
    fireEvent.click(screen.getAllByRole("button", { name: "Retry" }).at(-1)!);
    await waitFor(() => expect(analyticsHistoryMock).toHaveBeenCalledTimes(3));
    expect(await screen.findByText(/Score trend \(90 days/)).toBeInTheDocument();
    expect(screen.queryByText(/Couldn't load the score trend/)).not.toBeInTheDocument();
    // The heading renders before the error/chart branch, so it alone would also pass if Retry dropped the
    // returned points: the chart's point button and the absence of the empty-state text show the two
    // history points reached it.
    expect(await screen.findByRole("button", { name: "trend-point" })).toBeInTheDocument();
    expect(screen.queryByText(/Not enough scans in this range/)).not.toBeInTheDocument();
  });

  it("opens a stored scan from the history list and from a score-trend point, keeping it in the URL", async () => {
    const history = [
      { id: 2, owner: "acme", score: 90, total_checks: 3, failed_checks: 0, created_at: "2026-07-17T00:00:00Z" },
      { id: 1, owner: "acme", score: 70, total_checks: 3, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ];
    analyticsHistoryMock.mockResolvedValue(history);
    analyticsExportMock.mockResolvedValue({ truncated: false, row_count: 2, entries: history.map((h) => ({ ...h, checks: [] })) });
    renderPage();
    await runScan();

    const views = await screen.findAllByRole("button", { name: /View scan from/ });
    fireEvent.click(views[0]);
    expect(routerReplaceMock).toHaveBeenLastCalledWith("?scan=2&owner=acme", { scroll: false });

    fireEvent.click(await screen.findByRole("button", { name: "trend-point" }));
    expect(routerReplaceMock).toHaveBeenLastCalledWith("?scan=1&owner=acme", { scroll: false });
  });

  it("follows a scan link's owner when client-side navigation changes it, but not unrelated URL changes", async () => {
    renderPage();
    const box = screen.getByPlaceholderText("e.g. octocat") as HTMLInputElement;
    const navigate = (qs: string) =>
      act(() => {
        mockSearchParams = new URLSearchParams(qs);
        searchParamsListeners.forEach((l) => l());
      });

    navigate("scan=42&owner=beta");
    await waitFor(() => expect(box.value).toBe("beta"));

    fireEvent.change(box, { target: { value: "manual" } });
    navigate("scan=42&owner=beta&tab=fail");
    expect(box.value).toBe("manual");

    navigate("scan=43&owner=gamma");
    await waitFor(() => expect(box.value).toBe("gamma"));
  });

  it("re-applies the linked owner when only the scan id changes", async () => {
    renderPage();
    const box = screen.getByPlaceholderText("e.g. octocat") as HTMLInputElement;
    const navigate = (qs: string) =>
      act(() => {
        mockSearchParams = new URLSearchParams(qs);
        searchParamsListeners.forEach((l) => l());
      });

    navigate("scan=42&owner=beta");
    await waitFor(() => expect(box.value).toBe("beta"));
    fireEvent.change(box, { target: { value: "manual" } });
    navigate("scan=43&owner=beta");
    await waitFor(() => expect(box.value).toBe("beta"));
  });

  async function runScan() {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 90, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);
  }

  it("shows an error with Retry when the scan history fails to load, instead of silently dropping it", async () => {
    analyticsHistoryMock.mockRejectedValue(new Error("history unavailable"));
    renderPage();
    await runScan();

    // Once next to the export controls, once in place of the Remediation Trend chart.
    await waitFor(() =>
      expect(screen.getAllByText(/Couldn't load scan history: history unavailable/)).toHaveLength(2),
    );
    expect(screen.queryByText("Run more scans to see a trend")).not.toBeInTheDocument();

    analyticsHistoryMock.mockResolvedValue([
      { id: 2, owner: "acme", score: 90, total_checks: 3, failed_checks: 0, created_at: "2026-07-17T00:00:00Z" },
      { id: 1, owner: "acme", score: 70, total_checks: 3, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ]);
    fireEvent.click(screen.getAllByRole("button", { name: "Retry" })[0]);

    await waitFor(() => expect(screen.queryByText(/Couldn't load scan history/)).not.toBeInTheDocument());
    expect(await screen.findByRole("button", { name: /export history/i })).toBeInTheDocument();
  });

  it("still says 'Run more scans' (no error) when history simply has too few points", async () => {
    renderPage();
    await runScan();

    expect(await screen.findByText("Run more scans to see a trend")).toBeInTheDocument();
    expect(screen.queryByText(/Couldn't load scan history/)).not.toBeInTheDocument();
  });

  it("only offers the CSV export once scan history exists", async () => {
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    // History mock defaults to [] -> no export button.
    await waitFor(() => expect(analyticsHistoryMock).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: /export history/i })).not.toBeInTheDocument();
  });

  it("distinguishes waived and scored failures in the scan history CSV", async () => {
    analyticsHistoryMock.mockResolvedValue([
      { id: 1, owner: "acme", score: 70, total_checks: 2, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ]);
    analyticsExportMock.mockResolvedValue({
      truncated: false,
      row_count: 1,
      entries: [
        {
          id: 1,
          owner: "acme",
          score: 70,
          total_checks: 2,
          failed_checks: 1,
          created_at: "2026-07-10T00:00:00Z",
          excluded_repos: ["sandbox-1", "sandbox-2"],
          checks: [
            { id: "organization_members_mfa_required", title: "Org 2FA", severity: "high", status: "fail", scored: true },
            {
              id: "branch_protection", title: "Protected branches", severity: "medium", status: "fail", scored: false,
              value: { protected: 0, checked: 2, repos: ["api", "web"] },
              waived: { waiver_ids: [1], until: "2026-08-01T00:00:00Z", reason: "=pending, review", owner: "ops", repos: null },
            },
          ],
        },
      ],
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });

    const exportButton = await screen.findByRole("button", { name: /export history/i });
    fireEvent.click(exportButton);

    await waitFor(() => expect(analyticsExportMock).toHaveBeenCalledWith("acme", undefined, undefined));
    await waitFor(() => expect(downloadTextFileMock).toHaveBeenCalled());
    const [filename, csv, mime] = downloadTextFileMock.mock.calls[0];
    expect(filename).toMatch(/^clevis-scan-history-acme-\d{4}-\d{2}-\d{2}\.csv$/);
    expect(mime).toBe("text/csv");
    expect(csv.split("\r\n")).toEqual([
      "scanned_at,owner,score,total_checks,failed_checks,check_id,check_title,severity,status,scored,waived,waived_until,waived_reason,repos,repos_may_be_partial,excluded_repos",
      '2026-07-10T00:00:00Z,acme,70,2,1,organization_members_mfa_required,Org 2FA,high,fail,true,false,,,,false,"sandbox-1; sandbox-2"',
      `2026-07-10T00:00:00Z,acme,70,2,1,branch_protection,Protected branches,medium,fail,false,true,2026-08-01T00:00:00Z,"'=pending, review","api; web",false,"sandbox-1; sandbox-2"`,
    ]);
  });

  const cappedRepos = Array.from({ length: 25 }, (_, i) => `r${i}`);
  it.each([
    { scenario: "legacy list at the cap", value: { repos: cappedRepos }, partial: true },
    { scenario: "invalid count at the cap", value: { repos: cappedRepos, affected_repo_count: "25" }, partial: true },
    { scenario: "complete list at the cap", value: { repos: cappedRepos, affected_repo_count: 25 }, partial: false },
    { scenario: "short list with missing names", value: { repos: cappedRepos.slice(0, 24), affected_repo_count: 26 }, partial: true },
    { scenario: "duplicate names", value: { repos: ["api", "API"], affected_repo_count: 2 }, partial: true },
    { scenario: "complete short list", value: { repos: ["api", "web"], affected_repo_count: 2 }, partial: false },
  ])("exports the scan history CSV partial flag for $scenario", async ({ value, partial }) => {
    analyticsHistoryMock.mockResolvedValue([
      { id: 1, owner: "acme", score: 70, total_checks: 1, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ]);
    analyticsExportMock.mockResolvedValue({
      truncated: false,
      row_count: 1,
      entries: [
        {
          id: 1, owner: "acme", score: 70, total_checks: 1, failed_checks: 1, created_at: "2026-07-10T00:00:00Z",
          checks: [{ id: "branch_protection", title: "Protected", severity: "high", status: "fail", value }],
        },
      ],
    });
    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });

    fireEvent.click(await screen.findByRole("button", { name: /export history/i }));

    await waitFor(() => expect(downloadTextFileMock).toHaveBeenCalled());
    const row = downloadTextFileMock.mock.calls[0][1].split("\r\n")[1];
    expect(row).toBe(`2026-07-10T00:00:00Z,acme,70,1,1,branch_protection,Protected,high,fail,,false,,,"${value.repos.join("; ")}",${partial},`);
  });

  it("passes the chosen date window to the export and tolerates entries without checks", async () => {
    analyticsHistoryMock.mockResolvedValue([
      { id: 1, owner: "acme", score: 70, total_checks: 2, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ]);
    analyticsExportMock.mockResolvedValue({
      truncated: false,
      row_count: 1,
      entries: [
        // no `checks` key -> the page must fall back to a single summary row
        { id: 1, owner: "acme", score: 70, total_checks: 2, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
      ],
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    await screen.findByRole("button", { name: /export history/i });

    fireEvent.change(screen.getByLabelText("Export from date"), { target: { value: "2026-01-01" } });
    fireEvent.change(screen.getByLabelText("Export to date"), { target: { value: "2026-06-30" } });
    fireEvent.click(screen.getByRole("button", { name: /export history/i }));

    await waitFor(() =>
      expect(analyticsExportMock).toHaveBeenCalledWith("acme", "2026-01-01", "2026-06-30"),
    );
    const [, csv] = downloadTextFileMock.mock.calls[0];
    // One data row, all check columns empty.
    expect(csv.trim().split("\r\n")).toHaveLength(2);
    expect(csv.split("\r\n")[1]).toBe("2026-07-10T00:00:00Z,acme,70,2,1,,,,,,,,,,,");
  });

  it("shows an inline error when the export request fails", async () => {
    analyticsHistoryMock.mockResolvedValue([
      { id: 1, owner: "acme", score: 70, total_checks: 2, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ]);
    analyticsExportMock.mockRejectedValue(new Error("export blew up"));

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(await screen.findByRole("button", { name: /export history/i }));

    expect(await screen.findByText("export blew up")).toBeInTheDocument();
    expect(downloadTextFileMock).not.toHaveBeenCalled();
  });

  it("warns when the export was truncated at the row cap", async () => {
    analyticsHistoryMock.mockResolvedValue([
      { id: 1, owner: "acme", score: 70, total_checks: 2, failed_checks: 1, created_at: "2026-07-10T00:00:00Z" },
    ]);
    analyticsExportMock.mockResolvedValue({ truncated: true, row_count: 5000, entries: [] });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(await screen.findByRole("button", { name: /export history/i }));

    expect(await screen.findByText(/capped at 5000 scans/i)).toBeInTheDocument();
  });

  it("lists failed checks first, then errored ones, then passing, whatever order the API returns", async () => {
    const check = (id: string, status: string) => ({
      id, title: `Title ${id}`, severity: "medium", remediation: "n/a", status, value: null,
    });
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 50, total_checks: 6, failed_checks: 3, repo_count: 1,
      checks: [
        check("p1", "pass"), check("e1", "error"), check("p2", "pass"),
        check("f1", "fail"), check("e2", "error"), check("p3", "pass"),
      ],
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await screen.findByText("Title f1");
    const order = screen.getAllByText(/^Title [fpe]\d$/).map((el) => el.textContent);
    expect(order).toEqual(["Title f1", "Title e1", "Title e2", "Title p1", "Title p2", "Title p3"]);
  });

  it("filters checks down to failed only via the Failed tab", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme",
      score: 50,
      total_checks: 2,
      failed_checks: 1,
      repo_count: 1,
      checks: [
        {
          id: "check-a",
          title: "Passing check",
          severity: "low",
          remediation: "n/a",
          status: "pass",
          value: null,
        },
        {
          id: "check-b",
          title: "Failing check",
          severity: "high",
          remediation: "n/a",
          status: "fail",
          value: null,
        },
      ],
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await waitFor(() => expect(screen.getByText("Passing check")).toBeInTheDocument());
    expect(screen.getByText("Failing check")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Failed" }));

    await waitFor(() => expect(screen.queryByText("Passing check")).not.toBeInTheDocument());
    expect(screen.getByText("Failing check")).toBeInTheDocument();
  });

  describe("bulk fix panel", () => {
    const MATRIX = {
      owner: "acme",
      repos: [
        {
          repo: "api",
          branch_protection: true,
          secret_scanning: false,
          dependabot_enabled: true,
          dependabot_critical_count: 0,
          dependabot_high_count: 0,
          code_scanning: true,
          force_push_allowed: false,
          score: 80,
          unknown_dimensions: [],
          alerts_source: "github",
        },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    };

    async function scanAcme() {
      analyticsOverviewMock.mockResolvedValue({ owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [] });
      securityMatrixMock.mockResolvedValue(MATRIX);
      renderPage();
      fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
      await waitFor(() => expect(orgsMineMock).toHaveBeenCalled());
      fireEvent.click(screen.getByRole("button", { name: /run scan/i }));
      await waitFor(() => expect(screen.getByText("Compliance Matrix")).toBeInTheDocument());
    }

    it("is offered to an org admin once the matrix has loaded, scoped to that org's repos", async () => {
      orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "admin" }]);
      try {
        await scanAcme();

        expect(await screen.findByText("Fix many repos at once")).toBeInTheDocument();
        expect(screen.getByRole("checkbox", { name: "api" })).toBeInTheDocument();
      } finally {
        orgsMineMock.mockResolvedValue([]);
      }
    });

    it("tells an org admin when the last scheduled scan failed after the newest stored scan (#1598)", async () => {
      orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "admin" }]);
      scheduledScanStatusMock.mockResolvedValue({
        state: "retrying", cadence: "daily", last_scan_at: "2026-12-18T00:00:00Z",
        last_failure_at: "2026-12-19T00:00:00Z", last_failure_reason: "missing permission", next_due_at: null,
      });
      try {
        await scanAcme();

        expect(await screen.findByText(/The last scheduled scan failed/)).toBeInTheDocument();
      } finally {
        orgsMineMock.mockResolvedValue([]);
        scheduledScanStatusMock.mockRejectedValue(new Error("not an admin"));
      }
    });

    it("is hidden from a plain member, who would only get a 403", async () => {
      orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
      try {
        await scanAcme();

        expect(screen.queryByText("Fix many repos at once")).not.toBeInTheDocument();
      } finally {
        orgsMineMock.mockResolvedValue([]);
      }
    });
  });

  it("hides org-admin actions from a plain member of the scanned org", async () => {
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme",
      score: 40,
      total_checks: 1,
      failed_checks: 1,
      repo_count: 1,
      checks: [
        {
          id: "repository_secret_scanning_enabled",
          title: "Secret scanning enabled",
          severity: "high",
          remediation: "Enable secret scanning.",
          status: "fail",
          value: null,
        },
      ],
    });
    try {
      renderPage();
      fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
      const scanButton = screen.getByRole("button", { name: /run scan/i });
      await waitFor(() => expect(scanButton).not.toBeDisabled());
      await waitFor(() => expect(orgsMineMock).toHaveBeenCalled());
      fireEvent.click(scanButton);

      await waitFor(() => expect(screen.getByText("Secret scanning enabled")).toBeInTheDocument());
      expect(screen.queryByRole("button", { name: /fix this/i })).not.toBeInTheDocument();
      expect(screen.queryByText("File as issue")).not.toBeInTheDocument();
    } finally {
      orgsMineMock.mockResolvedValue([]);
    }
  });

  it("applies a 'Fix this' remediation from a failing check and re-runs the scan", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme",
      score: 40,
      total_checks: 1,
      failed_checks: 1,
      repo_count: 1,
      checks: [
        {
          id: "repository_secret_scanning_enabled",
          title: "Secret scanning enabled",
          severity: "high",
          remediation: "Enable secret scanning.",
          status: "fail",
          value: null,
        },
      ],
    });
    remediateMock.mockResolvedValue({ check_id: "repository_secret_scanning_enabled", repo: "api", remediated: true });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await waitFor(() => expect(screen.getByText("Secret scanning enabled")).toBeInTheDocument());
    expect(analyticsOverviewMock).toHaveBeenCalledTimes(1);

    fireEvent.change(screen.getByLabelText("Repository to fix"), { target: { value: "api" } });
    fireEvent.click(screen.getByRole("button", { name: /fix this/i }));
    fireEvent.click(screen.getByRole("button", { name: /confirm — apply the fix/i }));

    await waitFor(() =>
      expect(remediateMock).toHaveBeenCalledWith("acme", "api", "repository_secret_scanning_enabled", ""),
    );
    // onRemediated -> runScan() fires a fresh scan.
    await waitFor(() => expect(analyticsOverviewMock).toHaveBeenCalledTimes(2));
  });

  it("narrows to a single severity via the By Severity tab's inline select", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme",
      score: 50,
      total_checks: 2,
      failed_checks: 2,
      repo_count: 1,
      checks: [
        { id: "check-a", title: "High severity check", severity: "high", remediation: "n/a", status: "fail", value: null },
        { id: "check-b", title: "Low severity check", severity: "low", remediation: "n/a", status: "fail", value: null },
      ],
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    const scanButton = screen.getByRole("button", { name: /run scan/i });
    await waitFor(() => expect(scanButton).not.toBeDisabled());
    fireEvent.click(scanButton);

    await waitFor(() => expect(screen.getByText("High severity check")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "By Severity" }));
    const severitySelect = await screen.findByDisplayValue("All severities");
    fireEvent.change(severitySelect, { target: { value: "high" } });

    await waitFor(() => expect(screen.queryByText("Low severity check")).not.toBeInTheDocument());
    expect(screen.getByText("High severity check")).toBeInTheDocument();
  });

  it("loads the compliance matrix alongside a scan and renders repo rows", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        {
          repo: "api",
          branch_protection: true,
          secret_scanning: true,
          dependabot_enabled: true,
          dependabot_critical_count: 1,
          dependabot_high_count: 0,
          code_scanning: true,
          force_push_allowed: false,
          score: 80,
          unknown_dimensions: [],
        },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 1, secret_hits_count: 0, vuln_by_severity: { critical: 1, high: 0, medium: 0, low: 0 } },
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => expect(securityMatrixMock).toHaveBeenCalledWith("acme", ""));
    await waitFor(() => expect(screen.getByText("Compliance Matrix")).toBeInTheDocument());
    expect(screen.getAllByText("api").length).toBeGreaterThan(0);
    expect(secretScanningMock).toHaveBeenCalledWith("acme", "api", "");
  });

  it("gives the scan inputs accessible names", () => {
    renderPage();
    expect(screen.getByLabelText("Organization")).toBe(screen.getByPlaceholderText("e.g. octocat"));
    const token = screen.getByLabelText("GitHub Token");
    expect(token).toHaveAttribute("type", "password");
    // the optional-token guidance stays announced with the field
    expect(token).toHaveAccessibleDescription(/optional if the GitHub App is connected/);
  });

  it("lets keyboard users pick a matrix row through a real button", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    const row = (repo: string) => ({
      repo,
      branch_protection: true,
      secret_scanning: true,
      dependabot_enabled: true,
      dependabot_critical_count: 0,
      dependabot_high_count: 0,
      code_scanning: true,
      force_push_allowed: false,
      score: 100,
      unknown_dimensions: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [row("api"), row("web")],
      summary: { fully_compliant_count: 2, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    const api = await screen.findByRole("button", { name: "api" });
    const web = screen.getByRole("button", { name: "web" });
    expect(api).toHaveAttribute("aria-current", "true");
    expect(web).not.toHaveAttribute("aria-current");

    fireEvent.click(web);
    await waitFor(() => expect(web).toHaveAttribute("aria-current", "true"));
    expect(api).not.toHaveAttribute("aria-current");
  });

  it("shows a '?' for dimensions the token couldn't evaluate, not a false pass", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        {
          repo: "api",
          branch_protection: true,
          secret_scanning: true,
          dependabot_enabled: false,
          dependabot_critical_count: 0,
          dependabot_high_count: 0,
          code_scanning: true,
          force_push_allowed: false,
          score: 100,
          unknown_dimensions: ["dependabot"],
        },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => expect(screen.getByText("Compliance Matrix")).toBeInTheDocument());
    expect(screen.getByTitle("unknown — token can't see this")).toHaveTextContent("?");
  });

  it("shows a loading skeleton, then a distinguishable error, when the compliance matrix fails", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    let rejectMatrix: (err: unknown) => void = () => {};
    securityMatrixMock.mockImplementation(() => new Promise((_, rej) => { rejectMatrix = rej; }));

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => expect(screen.getByText("Compliance Matrix")).toBeInTheDocument());

    rejectMatrix(new Error("No GitHub App installation found for 'acme'"));

    await waitFor(() => {
      expect(screen.getByText(/Compliance matrix unavailable:/)).toBeInTheDocument();
    });
  });

  it("marks all dimensions unknown when the token can't see any of them, and lets the user click a row and switch repos", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        {
          repo: "api",
          branch_protection: false,
          secret_scanning: false,
          dependabot_enabled: false,
          dependabot_critical_count: 0,
          dependabot_high_count: 0,
          code_scanning: false,
          force_push_allowed: false,
          score: 0,
          unknown_dimensions: ["branch_protection", "dependabot", "code_scanning", "force_push"],
        },
        {
          repo: "worker",
          branch_protection: true,
          secret_scanning: true,
          dependabot_enabled: true,
          dependabot_critical_count: 0,
          dependabot_high_count: 0,
          code_scanning: true,
          force_push_allowed: false,
          score: 100,
          unknown_dimensions: [],
        },
      ],
      summary: { fully_compliant_count: 1, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => expect(screen.getByText("Compliance Matrix")).toBeInTheDocument());
    expect(screen.getAllByTitle("unknown — token can't see this").length).toBeGreaterThanOrEqual(3);

    fireEvent.click(screen.getAllByText("worker")[0]);
    await waitFor(() => expect(secretScanningMock).toHaveBeenCalledWith("acme", "worker", ""));

    const repoSelect = screen.getByDisplayValue("worker");
    fireEvent.change(repoSelect, { target: { value: "api" } });
    await waitFor(() => expect(secretScanningMock).toHaveBeenCalledWith("acme", "api", ""));
  });

  it("surfaces an error instead of crashing when secret scanning fails", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        { repo: "api", branch_protection: true, secret_scanning: false, dependabot_enabled: true, dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false, score: 80, unknown_dimensions: [] },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    secretScanningMock.mockRejectedValue(new Error("GitHub API error: 403"));

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => {
      expect(screen.getByText("GitHub API error: 403")).toBeInTheDocument();
    });
  });

  it("renders a resolved secret alert without the open-state styling", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        { repo: "api", branch_protection: true, secret_scanning: false, dependabot_enabled: true, dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false, score: 80, unknown_dimensions: [] },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 1, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    secretScanningMock.mockResolvedValue({
      repository: "acme/api",
      alerts: [
        {
          number: 2,
          state: "resolved",
          secret_type: "github_personal_access_token",
          secret_type_display: "GitHub Personal Access Token",
          resolved_reason: "revoked",
          created_at: "2026-07-01T00:00:00Z",
          resolved_at: "2026-07-02T00:00:00Z",
          repo: "acme/api",
          url: "https://github.com/acme/api/security/secret-scanning/2",
        },
      ],
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => {
      expect(screen.getByText("resolved")).toBeInTheDocument();
    });
  });

  it("says when the secret-scanning list was capped", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        { repo: "api", branch_protection: true, secret_scanning: false, dependabot_enabled: true, dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false, score: 80, unknown_dimensions: [] },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 1, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    secretScanningMock.mockResolvedValue({ repository: "acme/api", alerts: [], truncated: true });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    expect(await screen.findByText(/Showing the newest 0 alerts; this repo has more\./)).toBeInTheDocument();
  });

  it("never renders a raw secret value in the alerts list", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        { repo: "api", branch_protection: true, secret_scanning: false, dependabot_enabled: true, dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false, score: 80, unknown_dimensions: [] },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 1, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    secretScanningMock.mockResolvedValue({
      repository: "acme/api",
      alerts: [
        {
          number: 1,
          state: "open",
          secret_type: "github_personal_access_token",
          secret_type_display: "GitHub Personal Access Token",
          resolved_reason: null,
          created_at: "2026-07-01T00:00:00Z",
          resolved_at: null,
          repo: "acme/api",
          url: "https://github.com/acme/api/security/secret-scanning/1",
        },
      ],
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => expect(screen.getByText("GitHub Personal Access Token")).toBeInTheDocument());
    expect(screen.getByText("Secret values are never shown here — metadata only.")).toBeInTheDocument();
  });

  it("labels the matrix and secret-scanning panels as estimated when aggregate-sourced", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        { repo: "api", branch_protection: true, secret_scanning: false, dependabot_enabled: true, dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false, score: 80, unknown_dimensions: [], alerts_source: "aggregate" },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    secretScanningMock.mockResolvedValue({ repository: "acme/api", alerts: [], source: "aggregate" });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => expect(secretScanningMock).toHaveBeenCalled());
    const captions = screen.getAllByText("(estimated)");
    expect(captions).toHaveLength(2);
  });

  it("does not label the panels as estimated when github-sourced", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        { repo: "api", branch_protection: true, secret_scanning: false, dependabot_enabled: true, dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false, score: 80, unknown_dimensions: [], alerts_source: "github" },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    secretScanningMock.mockResolvedValue({ repository: "acme/api", alerts: [], source: "github" });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => expect(secretScanningMock).toHaveBeenCalled());
    expect(screen.queryByText("(estimated)")).not.toBeInTheDocument();
  });

  it("renders an aggregate-sourced alert with no url as a non-link row", async () => {
    analyticsOverviewMock.mockResolvedValue({
      owner: "acme", score: 100, total_checks: 0, failed_checks: 0, repo_count: 0, checks: [],
    });
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [
        { repo: "api", branch_protection: true, secret_scanning: false, dependabot_enabled: true, dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false, score: 80, unknown_dimensions: [], alerts_source: "aggregate" },
      ],
      summary: { fully_compliant_count: 0, critical_risk_count: 0, secret_hits_count: 1, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });
    secretScanningMock.mockResolvedValue({
      repository: "acme/api",
      source: "aggregate",
      alerts: [
        {
          number: 1,
          state: "open",
          secret_type: "github_personal_access_token",
          secret_type_display: "GitHub Personal Access Token",
          resolved_reason: null,
          created_at: "2026-07-01T00:00:00Z",
          resolved_at: null,
          repo: "acme/api",
          url: null,
        },
      ],
    });

    renderPage();

    fireEvent.change(screen.getByPlaceholderText("e.g. octocat"), { target: { value: "acme" } });
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => expect(screen.getByText("GitHub Personal Access Token")).toBeInTheDocument());
    expect(screen.queryByRole("link", { name: /GitHub Personal Access Token/i })).not.toBeInTheDocument();
  });

  it("opens one repo's secret alerts from ?secrets= without running the matrix (#2086)", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    mockSearchParams = new URLSearchParams("secrets=acme%2Fapi");

    renderPage();

    await waitFor(() => expect(secretScanningMock).toHaveBeenCalledWith("acme", "api", ""));
    expect(await screen.findByText("No secret scanning alerts for this repo")).toBeInTheDocument();
    expect(securityMatrixMock).not.toHaveBeenCalled();
  });

  it("keeps the linked repo selected after the matrix is run", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    mockSearchParams = new URLSearchParams("secrets=acme%2Fapi");
    securityMatrixMock.mockResolvedValue({
      owner: "acme",
      repos: [{
        repo: "other", branch_protection: true, secret_scanning: true, dependabot_enabled: true,
        dependabot_critical_count: 0, dependabot_high_count: 0, code_scanning: true, force_push_allowed: false,
        score: 100, unknown_dimensions: [], alerts_source: "github",
      }],
      summary: { fully_compliant_count: 1, critical_risk_count: 0, secret_hits_count: 0, vuln_by_severity: { critical: 0, high: 0, medium: 0, low: 0 } },
    });

    renderPage();
    fireEvent.click(screen.getByRole("button", { name: /run scan/i }));

    await waitFor(() => expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("api"));
  });

  it("ignores a ?secrets= link for another org", async () => {
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }));
    mockSearchParams = new URLSearchParams("secrets=globex%2Fapi");

    renderPage();

    await waitFor(() => expect(analyticsHistoryMock).toHaveBeenCalledWith("acme"));
    expect(screen.queryByText("Secret Scanning Alerts")).not.toBeInTheDocument();
    expect(secretScanningMock).not.toHaveBeenCalled();
  });
});
