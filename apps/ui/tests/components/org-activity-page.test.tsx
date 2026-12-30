import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const auditMock = vi.fn();
const jobsMock = vi.fn();
const syncMock = vi.fn();
const cancelMock = vi.fn();
const retryMock = vi.fn();
const mineMock = vi.fn();
const downloadMock = vi.fn();
const downloadBlobMock = vi.fn();
const exportMock = vi.fn();

let searchParams = new URLSearchParams();
let orgLoginParam = "acme";
vi.mock("next/navigation", () => ({
  useParams: () => ({ login: orgLoginParam }),
  useSearchParams: () => searchParams,
}));

vi.mock("@/lib/download", () => ({
  downloadTextFile: (...args: unknown[]) => downloadMock(...args),
  downloadBlob: (...args: unknown[]) => downloadBlobMock(...args),
}));

vi.mock("@/lib/api/client", () => ({
  api: {
    orgs: { mine: () => mineMock() },
    audit: {
      listForOrg: (...args: unknown[]) => auditMock(...args),
      exportForOrg: (...args: unknown[]) => exportMock(...args),
    },
    jobs: {
      listForOrg: (...args: unknown[]) => jobsMock(...args),
      syncStatus: (...args: unknown[]) => syncMock(...args),
      cancel: (...args: unknown[]) => cancelMock(...args),
      retry: (...args: unknown[]) => retryMock(...args),
    },
  },
}));

import OrgActivityPage from "@/app/settings/org/[login]/activity/page";
import { toAuditFilters } from "@/lib/audit-filters";

function row(id: number, action = "token.saved") {
  return { id, actor: "a@e.com", action, target: "acme", payload: "{}", created_at: "2026-01-01T00:00:00Z" };
}

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <OrgActivityPage />
    </QueryClientProvider>,
  );
}

describe("toAuditFilters", () => {
  it("omits blanks, trims text and makes `to` an inclusive UTC day", () => {
    expect(toAuditFilters({ actionPrefix: " ", actor: "", target: "", from: "", to: "" })).toEqual({});
    expect(
      toAuditFilters({ actionPrefix: " token. ", actor: "a@e.com", target: "x", from: "2026-01-02", to: "2026-01-31" }),
    ).toEqual({
      action_prefix: "token.",
      actor: "a@e.com",
      target: "x",
      since: "2026-01-02T00:00:00Z",
      until: "2026-02-01T00:00:00.000Z",
    });
  });
});

describe("OrgActivityPage", () => {
  beforeEach(() => {
    searchParams = new URLSearchParams();
    orgLoginParam = "acme";
    auditMock.mockReset();
    jobsMock.mockReset();
    syncMock.mockReset();
    syncMock.mockResolvedValue([]);
    cancelMock.mockReset();
    retryMock.mockReset();
    mineMock.mockReset();
    downloadMock.mockReset();
    downloadBlobMock.mockReset();
    exportMock.mockReset();
    mineMock.mockResolvedValue([{ org_login: "acme", role: "admin" }]);
    auditMock.mockResolvedValue([row(2), row(1, "job.enqueued")]);
    jobsMock.mockResolvedValue([
      { id: 9, job_type: "github.backfill_repo_events", status: "failed", result: "boom", updated_at: "2026-01-01T00:00:00Z" },
    ]);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("marks the job a notification linked to, and says when it isn't in the loaded rows (#955)", async () => {
    searchParams = new URLSearchParams({ job: "9" });
    renderPage();
    const row9 = (await screen.findByText("#9")).closest("tr");
    expect(row9).toHaveAttribute("aria-current", "true");
    expect(row9).toHaveAttribute("id", "job-9");
    cleanup();

    searchParams = new URLSearchParams({ job: "404" });
    renderPage();
    expect(await screen.findByText(/Job #404 isn't in the rows loaded so far/)).toBeInTheDocument();
  });

  it("shows audit rows and jobs to an admin", async () => {
    renderPage();
    await waitFor(() => expect(screen.getByText("job.enqueued")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByText("github.backfill_repo_events")).toBeInTheDocument());
    expect(screen.getByText("boom")).toBeInTheDocument();
  });

  it("keeps the jobs table's screen-reader header inside its horizontal scroll box (#2400)", async () => {
    renderPage();
    const jobsTable = (await screen.findByText("#9")).closest("table")!;
    expect(within(jobsTable).getByText("Actions")).toBeInTheDocument();
    expect(jobsTable.parentElement).toHaveClass("overflow-x-auto", "relative");

    const auditTable = screen.getByText("token.saved").closest("table")!;
    expect(auditTable.parentElement).toHaveClass("overflow-x-auto");
  });

  it("explains instead of querying when the caller is only a member", async () => {
    mineMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    renderPage();
    await waitFor(() => expect(screen.getByText(/limited to organization admins/)).toBeInTheDocument());
    expect(auditMock).not.toHaveBeenCalled();
    expect(jobsMock).not.toHaveBeenCalled();
  });

  it("explains when the caller has no membership in the org", async () => {
    mineMock.mockResolvedValue([]);
    renderPage();
    await waitFor(() => expect(screen.getByText(/needs an admin membership/)).toBeInTheDocument());
    expect(auditMock).not.toHaveBeenCalled();
  });

  it("applies filters only on submit", async () => {
    renderPage();
    await waitFor(() => expect(auditMock).toHaveBeenCalledTimes(1));
    fireEvent.change(screen.getByLabelText("Action starts with"), { target: { value: "token." } });
    expect(auditMock).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() =>
      expect(auditMock).toHaveBeenLastCalledWith("acme", expect.objectContaining({ action_prefix: "token." })),
    );
  });

  it("pages older rows with before_id when a full page came back", async () => {
    const full = Array.from({ length: 100 }, (_, i) => row(500 - i));
    auditMock.mockResolvedValueOnce(full).mockResolvedValueOnce([row(400)]);
    renderPage();
    const buttons = await screen.findAllByRole("button", { name: "Load more" });
    fireEvent.click(buttons[0]);
    await waitFor(() => expect(auditMock).toHaveBeenCalledTimes(2));
    expect(auditMock.mock.calls[1][1]).toEqual(expect.objectContaining({ before_id: 401 }));
  });

  it("exports the loaded rows as CSV", async () => {
    renderPage();
    await waitFor(() => expect(screen.getByText("job.enqueued")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: /Export CSV/ }));
    expect(downloadMock).toHaveBeenCalledTimes(1);
    const [name, csv] = downloadMock.mock.calls[0];
    expect(name).toMatch(/^clevis-activity-acme-/);
    expect(csv).toContain("job.enqueued");
  });

  it("does not carry one org's filters over to another org on a client-side org switch (#1549)", async () => {
    mineMock.mockResolvedValue([
      { org_login: "acme", role: "admin" },
      { org_login: "globex", role: "admin" },
    ]);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // A new element each time: re-rendering the same element object would be skipped by React.
    const tree = () => (
      <QueryClientProvider client={queryClient}>
        <OrgActivityPage />
      </QueryClientProvider>
    );
    const { rerender } = render(tree());
    await screen.findByText("job.enqueued");
    fireEvent.change(screen.getByLabelText("Actor"), { target: { value: "a@e.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(auditMock).toHaveBeenLastCalledWith("acme", expect.objectContaining({ actor: "a@e.com" })));

    orgLoginParam = "globex";
    rerender(tree());

    await waitFor(() => expect(auditMock.mock.lastCall?.[0]).toBe("globex"));
    expect(auditMock.mock.lastCall?.[1]).not.toHaveProperty("actor");
    expect(screen.getByLabelText("Actor")).toHaveValue("");
  });

  it("exports every matching event from the server with the applied filters (#952)", async () => {
    const blob = new Blob(["csv"]);
    exportMock.mockResolvedValue({ blob, filename: "clevis-audit-acme-1.csv", truncated: false });
    renderPage();
    await screen.findByText("job.enqueued");
    fireEvent.change(screen.getByLabelText("Actor"), { target: { value: "a@e.com" } });
    // Filters in the form but not yet applied are not what the export covers.
    fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(auditMock).toHaveBeenLastCalledWith("acme", expect.objectContaining({ actor: "a@e.com" })));
    fireEvent.click(screen.getByRole("button", { name: "Export all matching" }));
    await waitFor(() => expect(downloadBlobMock).toHaveBeenCalledWith("clevis-audit-acme-1.csv", blob));
    expect(exportMock).toHaveBeenCalledWith("acme", { actor: "a@e.com" });
    expect(await screen.findByRole("status")).toHaveTextContent(/every matching event, with its payload/);
  });

  it("warns that a capped export is incomplete, and shows a failed one", async () => {
    exportMock.mockResolvedValueOnce({ blob: new Blob(["x"]), filename: "a.csv", truncated: true });
    renderPage();
    await screen.findByText("job.enqueued");
    fireEvent.click(screen.getByRole("button", { name: "Export all matching" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/hit its row cap and is incomplete/);

    exportMock.mockRejectedValueOnce(new Error("Too many requests"));
    fireEvent.click(screen.getByRole("button", { name: "Export all matching" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't export: Too many requests");
  });

  it("says the CSV holds only the loaded rows while older events remain", async () => {
    auditMock.mockResolvedValueOnce(Array.from({ length: 100 }, (_, i) => row(500 - i)));
    renderPage();
    expect(await screen.findByRole("button", { name: "Export CSV (100 loaded)" })).toBeInTheDocument();
  });

  it("shows a retry state when the audit query fails", async () => {
    auditMock.mockRejectedValue(new Error("nope"));
    renderPage();
    await waitFor(() => expect(screen.getByText(/Couldn't load the audit log: nope/)).toBeInTheDocument());
  });

  it("clears applied filters and reports an empty filtered result", async () => {
    auditMock.mockResolvedValueOnce([row(1)]).mockResolvedValue([]);
    renderPage();
    await screen.findByText("token.saved");
    fireEvent.change(screen.getByLabelText("Actor"), { target: { value: "nobody@e.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(screen.getByText(/matching these filters/)).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(auditMock).toHaveBeenLastCalledWith("acme", expect.not.objectContaining({ actor: "nobody@e.com" })));
    expect(screen.queryByRole("button", { name: "Clear" })).not.toBeInTheDocument();
  });

  it("keeps loaded rows and shows an alert when loading more fails", async () => {
    const full = Array.from({ length: 100 }, (_, i) => row(500 - i));
    auditMock.mockResolvedValueOnce(full).mockRejectedValueOnce(new Error("later"));
    renderPage();
    const buttons = await screen.findAllByRole("button", { name: "Load more" });
    fireEvent.click(buttons[0]);
    await waitFor(() => expect(screen.getByText(/Couldn't load more: later/)).toBeInTheDocument());
  });

  it("refreshes jobs on demand", async () => {
    renderPage();
    await screen.findByText("github.backfill_repo_events");
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(jobsMock).toHaveBeenCalledTimes(2));
  });

  it("pages older jobs with before_id", async () => {
    const full = Array.from({ length: 50 }, (_, i) => ({
      id: 100 - i, job_type: "github.clear_actions_cache", status: "done", result: null, updated_at: "2026-01-01T00:00:00Z",
    }));
    jobsMock.mockResolvedValueOnce(full).mockResolvedValueOnce([]);
    renderPage();
    await screen.findAllByText("github.clear_actions_cache");
    const buttons = screen.getAllByRole("button", { name: "Load more" });
    fireEvent.click(buttons[buttons.length - 1]);
    await waitFor(() => expect(jobsMock).toHaveBeenCalledTimes(2));
    expect(jobsMock.mock.calls[1][1]).toEqual(expect.objectContaining({ before_id: 51 }));
  });

  it("shows empty and error states for jobs", async () => {
    jobsMock.mockResolvedValueOnce([]);
    const first = renderPage();
    await waitFor(() => expect(screen.getByText(/background jobs/i, { selector: "p, div, span" })).toBeInTheDocument());
    first.unmount();
    jobsMock.mockReset();
    jobsMock.mockRejectedValue(new Error("jobs down"));
    renderPage();
    await waitFor(() => expect(screen.getByText(/Couldn't load jobs: jobs down/)).toBeInTheDocument());
  });

  it("shows a requeued job's attempt and next try, and cancels a queued job", async () => {
    jobsMock.mockResolvedValue([
      {
        id: 12, job_type: "github.clear_actions_cache", status: "queued", result: "502", updated_at: "2026-01-01T00:00:00Z",
        retry_count: 2, max_retries: 5, next_attempt_at: "2026-01-01T14:02:00Z", can_cancel: true, can_retry: false,
      },
    ]);
    cancelMock.mockResolvedValue({});
    renderPage();
    expect(await screen.findByText(/retry 2 of 5, next attempt/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel job 12" }));
    await waitFor(() => expect(cancelMock).toHaveBeenCalledWith("acme", 12));
  });

  it("retries a failed backfill now and explains the paused sync", async () => {
    jobsMock.mockResolvedValue([
      { id: 9, job_type: "github.backfill_repo_events", status: "failed", result: "boom", updated_at: "2026-01-01T00:00:00Z", retry_count: 5, max_retries: 5, can_retry: true },
    ]);
    syncMock.mockResolvedValue([
      { job_id: 9, job_type: "github.backfill_repo_events", failed_at: "2026-01-01T00:00:00Z", error: "boom", next_automatic_retry_at: "2026-01-01T06:00:00Z", can_retry: true },
    ]);
    retryMock.mockResolvedValue({ id: 10 });
    renderPage();
    expect(await screen.findByText(/Automatic retry not before/)).toBeInTheDocument();
    expect(screen.getByText(/gave up after 5 retries/)).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("button", { name: "Retry now" })[0]);
    await waitFor(() => expect(retryMock).toHaveBeenCalledWith("acme", 9));
  });

  it("says when the sync status could not be loaded", async () => {
    jobsMock.mockResolvedValue([]);
    syncMock.mockRejectedValue(new Error("status down"));
    renderPage();
    expect(await screen.findByText(/Couldn't load the sync status: status down/)).toBeInTheDocument();
  });

  it("shows why a retry was refused", async () => {
    jobsMock.mockResolvedValue([
      { id: 9, job_type: "github.backfill_repo_events", status: "failed", result: "boom", updated_at: "2026-01-01T00:00:00Z", can_retry: true },
    ]);
    retryMock.mockRejectedValue(new Error("A job of this kind is already queued or running"));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Retry job 9 now" }));
    expect(await screen.findByText(/already queued or running/)).toBeInTheDocument();
  });

  it("shows a paused sync without a recorded error, and why its Retry now was refused", async () => {
    jobsMock.mockResolvedValue([]);
    syncMock.mockResolvedValue([
      { job_id: 9, job_type: "github.backfill_repo_events", failed_at: "2026-01-01T00:00:00Z", error: null, next_automatic_retry_at: "2026-01-01T06:00:00Z", can_retry: true },
      { job_id: 8, job_type: "github.reconcile_org_membership", failed_at: "2026-01-01T00:00:00Z", error: "boom", next_automatic_retry_at: "2026-01-01T06:00:00Z", can_retry: false },
    ]);
    retryMock.mockRejectedValue(new Error("Already queued"));
    renderPage();
    expect(await screen.findByText(/boom/)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Retry now" })).toHaveLength(1); // only the retryable one
    fireEvent.click(screen.getByRole("button", { name: "Retry now" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Already queued");
  });
});

