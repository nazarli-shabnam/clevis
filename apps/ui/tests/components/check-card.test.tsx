import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const createIssueMock = vi.fn();
const remediateMock = vi.fn();
const waiverCreateMock = vi.fn();
const waiverRequestMock = vi.fn();
const catalog = [
  { id: "organization_members_mfa_required", title: "Organization requires 2FA/MFA", org_wide_only: true },
  { id: "repository_default_branch_protection_enabled", title: "Default branch has protection rules", org_wide_only: false },
  { id: "repository_secret_scanning_enabled", title: "Secret scanning enabled", org_wide_only: false },
  { id: "organization_members_2fa_enabled", title: "All organization members have 2FA enabled", org_wide_only: true },
  { id: "repository_no_outside_collaborator_admins", title: "No outside collaborators have admin access", org_wide_only: true },
];
vi.mock("@/lib/api/client", () => ({
  api: {
    waivers: { checks: () => Promise.resolve(catalog), create: (...a: unknown[]) => waiverCreateMock(...a) },
    waiverRequests: { create: (...a: unknown[]) => waiverRequestMock(...a) },
    issues: { create: (...a: unknown[]) => createIssueMock(...a) },
    security: { remediate: (...a: unknown[]) => remediateMock(...a) },
  },
}));

import { CheckCard } from "@/components/check-card";
import { waiverCoverage } from "@/components/waiver-form";
import type { CheckResult } from "@/lib/api/types";

function renderWithClient(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

const baseCheck: CheckResult = {
  id: "mfa",
  title: "MFA enforced",
  severity: "high",
  remediation: "Require two-factor authentication for all members.",
  status: "pass",
  value: { type: "boolean", enabled: true },
};

describe("CheckCard", () => {
  afterEach(() => {
    cleanup();
  });

  const failingWithRepos = (repos: string[], denominator = 40): CheckResult => ({
    id: "repository_default_branch_protection_enabled",
    title: "Branch protection",
    severity: "high",
    remediation: "Protect the default branch.",
    status: "fail",
    value: { type: "ratio", numerator: 7, denominator, repos },
  });

  it("lists the repos a failing check names, each linking to its detail page (#832)", () => {
    renderWithClient(<CheckCard check={failingWithRepos(["api", "web"], 9)} owner="acme" />);

    expect(screen.getByText("2 repositories affected")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "api" })).toHaveAttribute("href", "/repos/acme~api");
    expect(screen.queryByText(/more repositories are affected/)).not.toBeInTheDocument();
  });

  it("shows a How to fix panel with steps, role, docs and a deep link to the first affected repo's settings (#1348)", () => {
    const guide = {
      steps: ["Open the repository's Settings -> Branches.", "Add a rule."],
      docs_url: "https://docs.github.com/en/x",
      role: "Repository admin",
      scope: "repo" as const,
      settings_path: "{owner}/{repo}/settings/branches",
    };
    renderWithClient(<CheckCard check={{ ...failingWithRepos(["api", "web"], 9), guide }} owner="acme" />);

    expect(screen.getByText("How to fix")).toBeInTheDocument();
    expect(screen.getByText("Add a rule.")).toBeInTheDocument();
    expect(screen.getByText(/Needs: Repository admin \(done per repository\)/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Open in GitHub \(api\)/ })).toHaveAttribute("href", "https://github.com/acme/api/settings/branches");
    expect(screen.getByRole("link", { name: /GitHub docs/ })).toHaveAttribute("href", guide.docs_url);
  });

  it("offers no settings link for a repo-level check that names no repo, and no panel without guidance (#1348)", () => {
    const guide = { steps: ["Do it."], docs_url: "https://docs.github.com/en/x", role: "Write access", scope: "repo" as const, settings_path: "{owner}/{repo}/settings/branches" };
    renderWithClient(<CheckCard check={{ ...failingWithRepos([], 9), guide }} owner="acme" />);
    expect(screen.queryByRole("link", { name: /Open in GitHub/ })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /GitHub docs/ })).toBeInTheDocument();
    cleanup();
    renderWithClient(<CheckCard check={failingWithRepos(["api"], 9)} owner="acme" />);
    expect(screen.queryByText("How to fix")).not.toBeInTheDocument();
  });

  it("says when the server-side cap hid some of the failing repos (#832)", () => {
    const names = Array.from({ length: 25 }, (_, i) => `repo-${String(i).padStart(2, "0")}`);
    renderWithClient(<CheckCard check={failingWithRepos(names, 100)} owner="acme" />);

    expect(screen.getByText(/Showing the first 25; more repositories are affected/)).toBeInTheDocument();
  });

  it("only says there may be more when a severity-count list fills the cap (#832)", () => {
    const names = Array.from({ length: 25 }, (_, i) => `repo-${String(i).padStart(2, "0")}`);
    const check: CheckResult = {
      ...failingWithRepos([]),
      value: { type: "severity_counts", critical: 1, high: 2, medium: 0, low: 0, repos: names },
    };
    renderWithClient(<CheckCard check={check} owner="acme" />);

    expect(screen.getByText(/Showing the first 25; there may be more/)).toBeInTheDocument();
    expect(screen.queryByText(/more repositories are affected/)).not.toBeInTheDocument();
  });

  it("shows no repo list for a passing check or one that names none (#832)", () => {
    renderWithClient(<CheckCard check={{ ...failingWithRepos(["api"]), status: "pass" }} owner="acme" />);
    expect(screen.queryByText(/affected/)).not.toBeInTheDocument();
    cleanup();

    renderWithClient(<CheckCard check={failingWithRepos([])} owner="acme" />);
    expect(screen.queryByText(/affected/)).not.toBeInTheDocument();
  });

  it("prefills the waiver form with the listed repos (#832)", async () => {
    renderWithClient(<CheckCard check={failingWithRepos(["api", "web"])} waiveOrg="acme" />);

    fireEvent.click(await screen.findByRole("button", { name: "Waive…" }));
    expect(screen.getByLabelText(/Repositories/)).toHaveValue("api, web");
  });

  it("warns when a repo list would not cover every failing repo, and says so after saving (#1157)", async () => {
    waiverCreateMock.mockResolvedValue({});
    renderWithClient(<CheckCard check={failingWithRepos(["api", "web", "docs"])} waiveOrg="acme" />);

    fireEvent.click(await screen.findByRole("button", { name: "Waive…" }));
    expect(screen.queryByText(/will not take effect/)).not.toBeInTheDocument(); // prefilled list covers all
    fireEvent.change(screen.getByLabelText(/Repositories/), { target: { value: "api" } });
    expect(screen.getByText("This waiver will not take effect until it also names: web, docs.")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "legacy" } });
    fireEvent.change(screen.getByLabelText("Owner"), { target: { value: "team" } });
    fireEvent.click(screen.getByRole("button", { name: "Add waiver" }));
    expect(await screen.findByText(/does not cover every repository/)).toBeInTheDocument();
    expect(screen.queryByText(/It applies from the next scan/)).not.toBeInTheDocument();
  });

  it("does not prefill a repo list when the scan's list is cut off, and suggests an org-wide waiver (#1157)", async () => {
    const names = Array.from({ length: 25 }, (_, i) => `repo-${String(i).padStart(2, "0")}`);
    renderWithClient(<CheckCard check={failingWithRepos(names, 100)} waiveOrg="acme" />);

    fireEvent.click(await screen.findByRole("button", { name: "Waive…" }));
    expect(screen.getByLabelText(/Repositories/)).toHaveValue("");
    expect(screen.queryByText(/will not take effect/)).not.toBeInTheDocument(); // blank = org-wide, applies
    fireEvent.change(screen.getByLabelText(/Repositories/), { target: { value: names.join(", ") } });
    expect(screen.getByText(/a repository list will not take effect/)).toBeInTheDocument();
  });

  it("waiverCoverage mirrors the API: blank is org-wide, a list must name every failing repo (#1157)", () => {
    const failing = { names: ["api", "web"], truncated: false };
    expect(waiverCoverage([], failing).covers).toBe(true);
    expect(waiverCoverage(["API", "web"], failing)).toEqual({ covers: true, missing: [] });
    expect(waiverCoverage(["api"], failing)).toEqual({ covers: false, missing: ["web"] });
    expect(waiverCoverage(["api", "web"], { ...failing, truncated: true }).covers).toBe(false);
    expect(waiverCoverage(["api"], { names: [], truncated: false }).covers).toBe(false); // nothing named: the API skips it
  });

  it("lets a member of the org ask for a waiver instead of waiving (#1274)", async () => {
    waiverCreateMock.mockClear();
    waiverRequestMock.mockResolvedValue({});
    renderWithClient(<CheckCard check={failingWithRepos(["api"])} requestWaiverOrg="acme" />);

    fireEvent.click(await screen.findByRole("button", { name: "Request waiver…" }));
    expect(screen.queryByLabelText("Owner")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "legacy" } });
    fireEvent.click(screen.getByRole("button", { name: "Send request" }));

    expect(await screen.findByText(/Request sent/)).toBeInTheDocument();
    expect(waiverRequestMock).toHaveBeenCalledWith("acme", expect.objectContaining({ reason: "legacy", repos: ["api"] }));
    expect(waiverCreateMock).not.toHaveBeenCalled();
  });

  it("offers an admin the direct waiver, not the request", async () => {
    renderWithClient(<CheckCard check={failingWithRepos(["api"])} waiveOrg="acme" requestWaiverOrg="acme" />);

    expect(await screen.findByRole("button", { name: "Waive…" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Request waiver…" })).not.toBeInTheDocument();
  });

  it("offers no waiver for a check the API does not list as waivable", async () => {
    renderWithClient(<CheckCard check={{ ...failingWithRepos(["api"]), id: "not_in_catalog" }} waiveOrg="acme" />);

    await waitFor(() => expect(screen.getByText("Branch protection")).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: "Waive…" })).not.toBeInTheDocument();
  });

  it("renders a severity the UI doesn't know about, as plain text", () => {
    render(<CheckCard check={{ ...baseCheck, severity: "critical" }} />);

    const chip = screen.getByText("critical");
    expect(chip).toBeInTheDocument();
    expect(chip.className).toContain("text-muted-foreground");
  });

  it("renders a passing check with its boolean value", () => {
    render(<CheckCard check={baseCheck} />);

    expect(screen.getByText("MFA enforced")).toBeInTheDocument();
    expect(screen.getByText("✓ Enabled")).toBeInTheDocument();
  });

  it("labels informational checks", () => {
    render(<CheckCard check={{ ...baseCheck, informational: true }} />);

    expect(screen.getByText("Informational")).toBeInTheDocument();
  });

  it("drops the Informational chip once the scan counted the check toward the score", () => {
    render(<CheckCard check={{ ...baseCheck, informational: true, scored: true }} />);

    expect(screen.queryByText("Informational")).not.toBeInTheDocument();
  });

  it("keeps the chip on informational checks the scan left out of the score", () => {
    render(<CheckCard check={{ ...baseCheck, informational: true, scored: false }} />);

    expect(screen.getByText("Informational")).toBeInTheDocument();
  });

  it("renders a failing check with a ratio value", () => {
    render(
      <CheckCard
        check={{
          ...baseCheck,
          status: "fail",
          value: { type: "ratio", numerator: 2, denominator: 10 },
        }}
      />,
    );

    expect(screen.getByText(/2 \/ 10/)).toBeInTheDocument();
  });

  it("shows how many repos a ratio check could not inspect", () => {
    render(
      <CheckCard
        check={{
          ...baseCheck,
          status: "error",
          value: { type: "ratio", numerator: 2, denominator: 2, unknown: 1 },
        }}
      />,
    );

    expect(screen.getByText(/2 \/ 2.*1 unknown/)).toBeInTheDocument();
  });

  it("renders no bar, percentage, or red text when a ratio has denominator 0 (#2406)", () => {
    const { container } = render(
      <CheckCard
        check={{
          ...baseCheck,
          status: "not_applicable",
          value: { type: "ratio", numerator: 0, denominator: 0 },
        }}
      />,
    );

    expect(screen.getByText("Not applicable")).toBeInTheDocument();
    expect(screen.queryByText(/0 \/ 0/)).not.toBeInTheDocument();
    expect(screen.queryByText(/%/)).not.toBeInTheDocument();
    expect(container.querySelector(".bg-muted")).toBeNull();
    expect(container.querySelector(".text-red-400, .bg-red-400")).toBeNull();
    expect(container.querySelector("div.border-t")).toBeNull();
  });

  it("shows only the unknown count in muted text when denominator is 0 and unknown > 0 (#2406)", () => {
    const { container } = render(
      <CheckCard
        check={{
          ...baseCheck,
          status: "error",
          value: { type: "ratio", numerator: 0, denominator: 0, unknown: 12 },
        }}
      />,
    );

    const unknown = screen.getByText("12 unknown");
    expect(unknown).toBeInTheDocument();
    expect(unknown.className).toContain("text-muted-foreground");
    expect(screen.queryByText(/0 \/ 0/)).not.toBeInTheDocument();
    expect(screen.queryByText(/%/)).not.toBeInTheDocument();
    expect(container.querySelector(".bg-muted")).toBeNull();
    expect(container.querySelector(".bg-red-400")).toBeNull();
    const valueDisplay = unknown.closest("div.border-t");
    expect(valueDisplay).not.toBeNull();
    expect(valueDisplay?.querySelector(".text-red-400, .bg-red-400")).toBeNull();
  });

  it("renders a not_applicable check with neutral styling, not failed styling", () => {
    const { container } = render(
      <CheckCard
        check={{
          ...baseCheck,
          status: "not_applicable",
          value: null,
        }}
      />,
    );

    expect(screen.getByText("Not applicable")).toBeInTheDocument();
    expect(screen.queryByText("high")).not.toBeInTheDocument();

    const card = container.firstElementChild;
    expect(card?.className).not.toContain("border-destructive");
    expect(card?.className).not.toContain("border-accent");
  });

  it("renders non-zero severity buckets as chips for a severity_counts value", () => {
    render(
      <CheckCard
        check={{
          ...baseCheck,
          status: "fail",
          value: { type: "severity_counts", critical: 2, high: 0, medium: 1, low: 0 },
        }}
      />,
    );

    expect(screen.getByText(/2 critical/)).toBeInTheDocument();
    expect(screen.getByText(/1 medium/)).toBeInTheDocument();
    expect(screen.queryByText(/\d+ high/)).not.toBeInTheDocument();
    expect(screen.queryByText(/\d+ low/)).not.toBeInTheDocument();
  });

  it("shows a clean-state message when all severity buckets are zero", () => {
    render(
      <CheckCard
        check={{
          ...baseCheck,
          status: "pass",
          value: { type: "severity_counts", critical: 0, high: 0, medium: 0, low: 0 },
        }}
      />,
    );

    expect(screen.getByText("✓ No open alerts")).toBeInTheDocument();
  });

  it("falls back to the neutral color for a severity not present in the label map", () => {
    render(
      <CheckCard
        check={{
          ...baseCheck,
          // Cast through unknown to exercise the runtime fallback for an unmapped severity.
          severity: "critical" as unknown as CheckResult["severity"],
        }}
      />,
    );

    const severitySpan = screen.getByText("critical");
    expect(severitySpan.className).toContain("text-muted-foreground");
    expect(severitySpan.className).not.toContain("text-red-400");
    expect(severitySpan.className).not.toContain("text-yellow-400");
    expect(severitySpan.className).not.toContain("text-blue-400");
  });
});

describe("CheckCard — text value", () => {
  afterEach(cleanup);

  it("shows an errored check's explanation instead of dropping it", () => {
    render(<CheckCard check={{ ...baseCheck, status: "error", value: { type: "text", text: "Check failed: mfa" } }} />);
    expect(screen.getByText("Check failed: mfa")).toBeInTheDocument();
    expect(screen.queryByText("✓ Enabled")).not.toBeInTheDocument();
  });
});

describe("CheckCard — errored check (#795)", () => {
  afterEach(cleanup);

  const errored = (value: CheckResult["value"]): CheckResult => ({ ...baseCheck, status: "error", value });

  it("labels the check as not evaluated instead of drawing it like a failure", () => {
    const { container } = render(<CheckCard check={errored(null)} />);
    expect(screen.getByText("Could not be evaluated")).toBeInTheDocument();
    expect(container.querySelector(".text-destructive")).toBeNull(); // the red failure icon is not used
  });

  it("does not claim 'No open alerts' for zero-filled Dependabot counts", () => {
    render(<CheckCard check={errored({ type: "severity_counts", critical: 0, high: 0, medium: 0, low: 0 })} />);
    expect(screen.queryByText(/No open alerts/)).not.toBeInTheDocument();
    expect(screen.getByText("Could not be evaluated")).toBeInTheDocument();
  });

  it("does not show a 100% bar for a zero-filled code-scanning ratio", () => {
    render(<CheckCard check={errored({ type: "ratio", numerator: 3, denominator: 3 })} />);
    expect(screen.queryByText(/100%/)).not.toBeInTheDocument();
  });

  it("does not offer Fix or File as issue, which only apply to a check that ran and failed", () => {
    renderWithClient(<CheckCard check={errored(null)} owner="acme" />);
    expect(screen.queryByRole("button", { name: /file as issue/i })).not.toBeInTheDocument();
  });

  it("a failed check is still drawn as a failure with no 'not evaluated' chip", () => {
    const { container } = render(<CheckCard check={{ ...baseCheck, status: "fail" }} />);
    expect(screen.queryByText("Could not be evaluated")).not.toBeInTheDocument();
    expect(container.querySelector(".text-destructive")).not.toBeNull();
  });
});

describe("CheckCard — file as issue (#286)", () => {
  beforeEach(() => {
    createIssueMock.mockReset();
  });
  afterEach(() => {
    cleanup();
  });

  const failing: CheckResult = { ...baseCheck, status: "fail", value: null };

  it("shows no 'File as issue' action on a passing check or when owner is absent", () => {
    renderWithClient(<CheckCard check={baseCheck} owner="acme" />);
    expect(screen.queryByRole("button", { name: "File as issue" })).not.toBeInTheDocument();

    cleanup();
    renderWithClient(<CheckCard check={failing} />);
    expect(screen.queryByRole("button", { name: "File as issue" })).not.toBeInTheDocument();
  });

  it("files an issue with the user's edited repo and title, and links to the result", async () => {
    createIssueMock.mockResolvedValue({ number: 7, html_url: "https://github.com/acme/api/issues/7" });
    renderWithClient(<CheckCard check={failing} owner="acme" token="ghp_x" />);

    fireEvent.click(screen.getByRole("button", { name: "File as issue" }));
    expect((screen.getByLabelText("Repository") as HTMLInputElement).value).toBe(".github");
    expect((screen.getByLabelText("Issue title") as HTMLInputElement).value).toBe("MFA enforced");

    fireEvent.change(screen.getByLabelText("Repository"), { target: { value: "api" } });
    fireEvent.change(screen.getByLabelText("Issue title"), { target: { value: "Turn on org MFA" } });
    fireEvent.click(screen.getByRole("button", { name: "Create issue" }));

    await waitFor(() => expect(screen.getByText(/Issue #7 created/)).toBeInTheDocument());
    const [owner, repo, body, token] = createIssueMock.mock.calls[0];
    expect(owner).toBe("acme");
    expect(repo).toBe("api");
    expect(body.title).toBe("Turn on org MFA");
    expect(body.body).toContain("Require two-factor authentication");
    expect(token).toBe("ghp_x");
    // The finding's id goes along, so the API can recognise an issue it already filed (#1601).
    expect(body.check_id).toBe(failing.id);
  });

  it("says an issue was already filed instead of claiming it created one (#1601)", async () => {
    createIssueMock.mockResolvedValue({ number: 9, html_url: "https://github.com/acme/api/issues/9", existing: true });
    renderWithClient(<CheckCard check={failing} owner="acme" token="ghp_x" />);

    fireEvent.click(screen.getByRole("button", { name: "File as issue" }));
    fireEvent.click(screen.getByRole("button", { name: "Create issue" }));

    await waitFor(() => expect(screen.getByText(/Already filed: #9/)).toBeInTheDocument());
    expect(screen.queryByText(/created/)).not.toBeInTheDocument();
  });

  it("closes the form on Cancel without calling the API", () => {
    renderWithClient(<CheckCard check={failing} owner="acme" />);
    fireEvent.click(screen.getByRole("button", { name: "File as issue" }));
    expect(screen.getByLabelText("Repository")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Repository")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "File as issue" })).toBeInTheDocument();
    expect(createIssueMock).not.toHaveBeenCalled();
  });

  it("shows a scope hint when GitHub rejects the write with a 403", async () => {
    createIssueMock.mockRejectedValue(new Error("GitHub API error: 403"));
    renderWithClient(<CheckCard check={failing} owner="acme" />);

    fireEvent.click(screen.getByRole("button", { name: "File as issue" }));
    fireEvent.click(screen.getByRole("button", { name: "Create issue" }));

    await waitFor(() =>
      expect(screen.getByText(/needs the 'Issues: write' permission/)).toBeInTheDocument(),
    );
  });

  it("shows the raw error message for a non-403 failure, and a generic message otherwise", async () => {
    createIssueMock.mockRejectedValue(new Error("GitHub API error: 422"));
    renderWithClient(<CheckCard check={failing} owner="acme" />);
    fireEvent.click(screen.getByRole("button", { name: "File as issue" }));
    fireEvent.click(screen.getByRole("button", { name: "Create issue" }));
    await waitFor(() => expect(screen.getByText("GitHub API error: 422")).toBeInTheDocument());

    cleanup();
    createIssueMock.mockReset();
    createIssueMock.mockRejectedValue("plain string, not an Error");
    renderWithClient(<CheckCard check={failing} owner="acme" />);
    fireEvent.click(screen.getByRole("button", { name: "File as issue" }));
    fireEvent.click(screen.getByRole("button", { name: "Create issue" }));
    await waitFor(() => expect(screen.getByText("Failed to create the issue.")).toBeInTheDocument());
  });
});

describe("CheckCard — fix this (#287)", () => {
  beforeEach(() => {
    remediateMock.mockReset();
  });
  afterEach(() => {
    cleanup();
  });

  const remediable: CheckResult = {
    ...baseCheck,
    id: "repository_secret_scanning_enabled",
    status: "fail",
    value: null,
  };

  it("only offers 'Fix this' for a failing, auto-remediable check with an owner", () => {
    renderWithClient(<CheckCard check={{ ...remediable, status: "pass" }} owner="acme" />);
    expect(screen.queryByRole("button", { name: /fix this/i })).not.toBeInTheDocument();

    cleanup();
    renderWithClient(<CheckCard check={{ ...baseCheck, id: "mfa", status: "fail" }} owner="acme" />);
    expect(screen.queryByRole("button", { name: /fix this/i })).not.toBeInTheDocument();

    cleanup();
    renderWithClient(<CheckCard check={remediable} owner="acme" />);
    expect(screen.getByRole("button", { name: /fix this/i })).toBeInTheDocument();
  });

  it("requires a confirm click, then applies the fix and asks the page to re-scan", async () => {
    remediateMock.mockResolvedValue({ check_id: remediable.id, repo: "api", remediated: true });
    const onRemediated = vi.fn();
    renderWithClient(<CheckCard check={remediable} owner="acme" token="ghp_x" onRemediated={onRemediated} />);

    fireEvent.change(screen.getByLabelText("Repository to fix"), { target: { value: "api" } });
    fireEvent.click(screen.getByRole("button", { name: /fix this/i }));
    expect(remediateMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /confirm — apply the fix/i }));
    await waitFor(() => expect(remediateMock).toHaveBeenCalledWith("acme", "api", remediable.id, "ghp_x"));
    await waitFor(() => expect(screen.getByText(/Applied — re-scanning/)).toBeInTheDocument());
    expect(onRemediated).toHaveBeenCalled();
  });

  it("says the repository already complied instead of 'Applied' when nothing was written (#2356)", async () => {
    remediateMock.mockResolvedValue({
      check_id: remediable.id,
      repo: "api",
      remediated: false,
      detail: "Secret scanning is already enabled.",
    });
    renderWithClient(<CheckCard check={remediable} owner="acme" token="ghp_x" />);

    fireEvent.change(screen.getByLabelText("Repository to fix"), { target: { value: "api" } });
    fireEvent.click(screen.getByRole("button", { name: /fix this/i }));
    fireEvent.click(screen.getByRole("button", { name: /confirm — apply the fix/i }));

    await waitFor(() => expect(screen.getByText("Secret scanning is already enabled.")).toBeInTheDocument());
    expect(screen.queryByText(/Applied/)).not.toBeInTheDocument();
  });

  it("falls back to its own wording when the server sends no detail (#2356)", async () => {
    remediateMock.mockResolvedValue({ check_id: remediable.id, repo: "api", remediated: false });
    renderWithClient(<CheckCard check={remediable} owner="acme" token="ghp_x" />);

    fireEvent.change(screen.getByLabelText("Repository to fix"), { target: { value: "api" } });
    fireEvent.click(screen.getByRole("button", { name: /fix this/i }));
    fireEvent.click(screen.getByRole("button", { name: /confirm — apply the fix/i }));

    await waitFor(() => expect(screen.getByText("Already compliant — nothing to change.")).toBeInTheDocument());
  });

  it("lets the admin fix another repository after a fix succeeded", async () => {
    remediateMock.mockResolvedValue({ check_id: remediable.id, repo: "api", remediated: true });
    renderWithClient(<CheckCard check={remediable} owner="acme" token="ghp_x" />);

    fireEvent.change(screen.getByLabelText("Repository to fix"), { target: { value: "api" } });
    fireEvent.click(screen.getByRole("button", { name: /fix this/i }));
    fireEvent.click(screen.getByRole("button", { name: /confirm — apply the fix/i }));
    await waitFor(() => expect(screen.getByText(/Applied — re-run the scan/)).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Fix another repository" }));
    const input = screen.getByLabelText("Repository to fix") as HTMLInputElement;
    expect(input.value).toBe("");
    fireEvent.change(input, { target: { value: "worker" } });
    fireEvent.click(screen.getByRole("button", { name: /fix this/i }));
    fireEvent.click(screen.getByRole("button", { name: /confirm — apply the fix/i }));
    await waitFor(() => expect(remediateMock).toHaveBeenLastCalledWith("acme", "worker", remediable.id, "ghp_x"));
  });

  it("disarms on Cancel and surfaces a failed fix", async () => {
    renderWithClient(<CheckCard check={remediable} owner="acme" />);
    fireEvent.change(screen.getByLabelText("Repository to fix"), { target: { value: "api" } });
    fireEvent.click(screen.getByRole("button", { name: /fix this/i }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("button", { name: /fix this/i })).toBeInTheDocument();

    remediateMock.mockRejectedValue(new Error("GitHub rejected the change (403)."));
    fireEvent.click(screen.getByRole("button", { name: /fix this/i }));
    fireEvent.click(screen.getByRole("button", { name: /confirm/i }));
    await waitFor(() => expect(screen.getByText("GitHub rejected the change (403).")).toBeInTheDocument());
  });
});
