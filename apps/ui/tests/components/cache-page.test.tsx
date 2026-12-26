import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const tokensListMock = vi.fn();
const tokensUpsertMock = vi.fn();
const cacheListMock = vi.fn();
const cacheClearMock = vi.fn();
const jobsGetMock = vi.fn();
const orgsMineMock = vi.fn();

let currentRepoParam = "acme~demo";

vi.mock("next/navigation", () => ({
  useParams: () => ({ repo: currentRepoParam }),
}));

// Workspace admin by default; individual tests flip it to cover the member view.
let mockIsWorkspaceAdmin = true
vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({ user: { is_workspace_admin: mockIsWorkspaceAdmin } }),
}))

vi.mock("@/lib/api/client", () => ({
  api: {
    tokens: {
      list: (...args: unknown[]) => tokensListMock(...args),
      upsert: (...args: unknown[]) => tokensUpsertMock(...args),
    },
    cache: {
      list: (...args: unknown[]) => cacheListMock(...args),
      clear: (...args: unknown[]) => cacheClearMock(...args),
    },
    jobs: {
      get: (...args: unknown[]) => jobsGetMock(...args),
    },
    orgs: {
      mine: (...args: unknown[]) => orgsMineMock(...args),
    },
  },
}));

import CachePage from "@/app/repos/[repo]/cache/page";

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={queryClient}>
      <CachePage />
    </QueryClientProvider>,
  );
  return {
    ...utils,
    rerenderSamePage: () =>
      utils.rerender(
        <QueryClientProvider client={queryClient}>
          <CachePage />
        </QueryClientProvider>,
      ),
  };
}

describe("CachePage", () => {
  beforeEach(() => {
    currentRepoParam = "acme~demo";
    tokensListMock.mockReset();
    tokensUpsertMock.mockReset();
    cacheListMock.mockReset();
    cacheClearMock.mockReset();
    jobsGetMock.mockReset();
    orgsMineMock.mockReset();
    orgsMineMock.mockResolvedValue([{ org_login: "acme", role: "admin" }]);
    tokensListMock.mockResolvedValue([]);
    jobsGetMock.mockResolvedValue({
      id: 42,
      job_type: "github.clear_actions_cache",
      status: "done",
      result: JSON.stringify({ ok: true, deleted: 3 }),
      created_at: "",
      updated_at: "",
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("allows a dry-run clear without a token or an actor field", async () => {
    cacheClearMock.mockResolvedValue({ queued: false, dry_run: true });

    renderPage();

    // No Actor field: the API attributes the action to the signed-in user.
    expect(screen.queryByPlaceholderText("actor")).not.toBeInTheDocument();

    const dryRunButton = await screen.findByRole("button", { name: /dry run/i });
    await waitFor(() => expect(dryRunButton).not.toBeDisabled());

    fireEvent.click(dryRunButton);

    await waitFor(() =>
      expect(cacheClearMock).toHaveBeenCalledWith("acme", "demo", {
        token: "",
        dry_run: true,
      }),
    );
  });

  it("previews how many caches a clear would delete on a dry run", async () => {
    cacheClearMock.mockResolvedValue({ queued: false, dry_run: true });
    cacheListMock.mockResolvedValue({
      repository: "acme/demo",
      total: 2,
      actions_caches: [
        { id: 1, key: "a", ref: "refs/heads/main", size_in_bytes: 1024, last_accessed_at: null, created_at: null },
        { id: 2, key: "b", ref: "refs/heads/main", size_in_bytes: 1024, last_accessed_at: null, created_at: null },
      ],
    });
    renderPage();
    const dryRunButton = await screen.findByRole("button", { name: /dry run/i });
    await waitFor(() => expect(dryRunButton).not.toBeDisabled());
    fireEvent.click(dryRunButton);

    expect(await screen.findByText(/a clear would delete 2 caches/)).toBeInTheDocument();
  });

  it("enables the Clear button without needing an actor entered", async () => {
    renderPage();
    await waitFor(() => expect(screen.getByRole("button", { name: /^clear$/i })).not.toBeDisabled());
  });

  it("requires confirming in a dialog before actually clearing caches", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 7 });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());

    fireEvent.click(clearButton);

    // Clicking Clear only opens the confirm dialog — no request fired yet.
    expect(cacheClearMock).not.toHaveBeenCalled();
    const dialog = await screen.findByRole("alertdialog");
    expect(screen.getByText(/permanently deletes every Actions cache entry/i)).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    await waitFor(() =>
      expect(cacheClearMock).toHaveBeenCalledWith("acme", "demo", {
        token: "",
        dry_run: false,
      }),
    );
    // The dialog closes itself once the clear mutation succeeds.
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());
  });

  it("polls the enqueued job and reports the real terminal outcome", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    await waitFor(() => expect(jobsGetMock).toHaveBeenCalledWith(42));
    expect(await screen.findByText(/cache cleared — 3 entries deleted/i)).toBeInTheDocument();
  });

  it("surfaces a job that fails on GitHub's side", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockResolvedValue({
      id: 42,
      job_type: "github.clear_actions_cache",
      status: "failed",
      result: "GitHub API error: 403 - Resource not accessible by integration",
      created_at: "",
      updated_at: "",
    });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText(/cache clear failed — .*not accessible/i)).toBeInTheDocument();
  });

  it("shows a generic 'Cache cleared.' when the job result has no deleted count", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    // A key-scoped clear's result is {ok, status}, with no `deleted` field.
    jobsGetMock.mockResolvedValue({
      id: 42,
      job_type: "github.clear_actions_cache",
      status: "done",
      result: JSON.stringify({ ok: true, status: 204 }),
      created_at: "",
      updated_at: "",
    });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText("Cache cleared.")).toBeInTheDocument();
  });

  it("tolerates a non-JSON job result", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockResolvedValue({
      id: 42,
      job_type: "github.clear_actions_cache",
      status: "done",
      result: "not json at all",
      created_at: "",
      updated_at: "",
    });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText("Cache cleared.")).toBeInTheDocument();
  });

  it("shows a progress indicator while the job is still running", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockResolvedValue({
      id: 42,
      job_type: "github.clear_actions_cache",
      status: "processing",
      result: null,
      created_at: "",
      updated_at: "",
    });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText(/clearing caches…/i)).toBeInTheDocument();
  });

  it("shows a queued indicator before the worker picks the job up", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockResolvedValue({
      id: 42,
      job_type: "github.clear_actions_cache",
      status: "queued",
      result: null,
      created_at: "",
      updated_at: "",
    });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText(/queued…/i)).toBeInTheDocument();
  });

  it("shows the retry reason while a failed attempt is being retried", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockResolvedValue({
      id: 42,
      job_type: "github.clear_actions_cache",
      status: "queued",
      result: "GitHub returned 502",
      created_at: "",
      updated_at: "",
    });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText(/retrying after: github returned 502/i)).toBeInTheDocument();
  });

  it("says how many retries a failed clear used before giving up", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockResolvedValue({ id: 42, job_type: "github.clear_actions_cache", created_at: "", updated_at: "", status: "failed", result: "GitHub returned 403", retry_count: 3, max_retries: 5 });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText(/cache clear failed — github returned 403/i)).toHaveTextContent("gave up after 3 retries");
  });

  it("shows the attempt and the reason together while a clear is being retried", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockResolvedValue({ id: 42, job_type: "github.clear_actions_cache", created_at: "", updated_at: "", status: "queued", result: "GitHub returned 502", retry_count: 2, max_retries: 5, next_attempt_at: null });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect((await screen.findByText(/retrying after: github returned 502/i)).closest("p")).toHaveTextContent("retry 2 of 5 · Retrying after");
  });

  it("shows only the attempt when a retried clear has no recorded reason", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockResolvedValue({ id: 42, job_type: "github.clear_actions_cache", created_at: "", updated_at: "", status: "queued", result: null, retry_count: 1, max_retries: 5, next_attempt_at: null });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText("retry 1 of 5")).toBeInTheDocument();
  });

  it("warns that the worker may be down once a job stays queued for two minutes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
      jobsGetMock.mockResolvedValue({
        id: 42,
        job_type: "github.clear_actions_cache",
        status: "queued",
        result: null,
        created_at: "",
        updated_at: "",
      });

      renderPage();

      const clearButton = await screen.findByRole("button", { name: /^clear$/i });
      await waitFor(() => expect(clearButton).not.toBeDisabled());
      fireEvent.click(clearButton);
      const dialog = await screen.findByRole("alertdialog");
      fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

      expect(await screen.findByText(/queued…/i)).toBeInTheDocument();
      expect(screen.queryByText(/worker may be down/i)).not.toBeInTheDocument();

      await act(async () => {
        vi.advanceTimersByTime(2 * 60_000);
      });
      expect(await screen.findByText(/worker may be down/i)).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a retryable error when polling the job status fails", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockRejectedValue(new Error("Unknown job"));

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText(/couldn't check job status — unknown job/i)).toBeInTheDocument();

    // Recover on the next attempt when Retry is clicked.
    jobsGetMock.mockResolvedValue({
      id: 42,
      job_type: "github.clear_actions_cache",
      status: "done",
      result: JSON.stringify({ ok: true, deleted: 1 }),
      created_at: "",
      updated_at: "",
    });
    fireEvent.click(screen.getByRole("button", { name: /^retry$/i }));

    expect(await screen.findByText("Cache cleared — 1 entry deleted.")).toBeInTheDocument();
  });

  it("surfaces a job whose failure result is empty", async () => {
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });
    jobsGetMock.mockResolvedValue({
      id: 42,
      job_type: "github.clear_actions_cache",
      status: "failed",
      result: null,
      created_at: "",
      updated_at: "",
    });

    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());
    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText(/cache clear failed — unknown error/i)).toBeInTheDocument();
  });

  it("closes the confirm dialog without clearing when Cancel is clicked", async () => {
    renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());

    fireEvent.click(clearButton);
    const dialog = await screen.findByRole("alertdialog");

    fireEvent.click(within(dialog).getByRole("button", { name: /^cancel$/i }));

    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());
    expect(cacheClearMock).not.toHaveBeenCalled();
  });

  it("closes the confirm dialog when the route's repo param changes", async () => {
    const { rerenderSamePage } = renderPage();

    const clearButton = await screen.findByRole("button", { name: /^clear$/i });
    await waitFor(() => expect(clearButton).not.toBeDisabled());

    fireEvent.click(clearButton);
    await screen.findByRole("alertdialog");

    currentRepoParam = "acme~other";
    rerenderSamePage();

    await waitFor(() => expect(screen.getByText(/acme\/other/i)).toBeInTheDocument());
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(cacheClearMock).not.toHaveBeenCalled();
  });

  it("shows the saved badge for a saved token, without fetching it", async () => {
    tokensListMock.mockReset();
    tokensListMock.mockResolvedValue([{ org: "acme" }]);

    renderPage();

    await waitFor(() => expect(screen.getByText(/saved/i)).toBeInTheDocument());
    expect(screen.getByPlaceholderText(/leave blank/i)).toHaveValue("");
  });

  it("lets the user type and save a token, then shows the saved badge", async () => {
    tokensUpsertMock.mockResolvedValue({ org: "acme", label: null, created_at: "", updated_at: "" });

    tokensListMock.mockResolvedValueOnce([]).mockResolvedValue([{ org: "acme" }]);

    renderPage();
    await waitFor(() => expect(tokensListMock).toHaveBeenCalled());

    fireEvent.change(screen.getByPlaceholderText(/leave blank/i), {
      target: { value: "ghp_manual_1234567890123456789012" },
    });

    const saveButton = await screen.findByRole("button", { name: /save token for this org/i });
    fireEvent.click(saveButton);

    await waitFor(() => expect(tokensUpsertMock).toHaveBeenCalledWith("acme", "ghp_manual_1234567890123456789012"));
    expect(await screen.findByText(/saved/i)).toBeInTheDocument();
  });

  it("hides 'Save token for this org' from a non-admin (#660)", async () => {
    mockIsWorkspaceAdmin = false;
    try {
      renderPage();
      fireEvent.change(screen.getByPlaceholderText(/leave blank/i), {
        target: { value: "ghp_manual_1234567890123456789012" },
      });

      await screen.findByDisplayValue("ghp_manual_1234567890123456789012");
      expect(screen.queryByRole("button", { name: /save token for this org/i })).not.toBeInTheDocument();
    } finally {
      mockIsWorkspaceAdmin = true;
    }
  });

  it("shows an error message if saving the token fails", async () => {
    tokensUpsertMock.mockRejectedValue(new Error("Could not save token"));

    renderPage();
    await waitFor(() => expect(tokensListMock).toHaveBeenCalled());

    fireEvent.change(screen.getByPlaceholderText(/leave blank/i), {
      target: { value: "ghp_manual_1234567890123456789012" },
    });
    fireEvent.click(await screen.findByRole("button", { name: /save token for this org/i }));

    expect(await screen.findByText(/could not save token/i)).toBeInTheDocument();
  });

  it("shows an error message when loading caches fails", async () => {
    cacheListMock.mockRejectedValue(new Error("GitHub API unreachable"));

    renderPage();
    fireEvent.click(screen.getByRole("button", { name: /load caches/i }));

    expect(await screen.findByText(/github api unreachable/i)).toBeInTheDocument();
  });

  it("shows an error message when a clear request fails", async () => {
    cacheClearMock.mockRejectedValue(new Error("Could not clear caches"));

    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /^clear$/i }));
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText(/could not clear caches/i)).toBeInTheDocument();
  });

  it("clears a single row's cache via its own key-scoped Clear key action, without affecting others", async () => {
    cacheListMock.mockResolvedValue({
      actions_caches: [
        {
          id: 1,
          key: "api-cache-key",
          ref: "refs/heads/main",
          size_in_bytes: 1024,
          created_at: "2026-01-01T00:00:00Z",
          last_accessed_at: "2026-01-01T00:00:00Z",
        },
      ],
    });
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 9 });

    renderPage();

    fireEvent.click(screen.getByRole("button", { name: /load caches/i }));
    await waitFor(() => expect(screen.getByText("api-cache-key")).toBeInTheDocument());

    const clearKeyButton = await screen.findByRole("button", { name: /^clear key$/i });
    await waitFor(() => expect(clearKeyButton).not.toBeDisabled());
    fireEvent.click(clearKeyButton);

    expect(cacheClearMock).not.toHaveBeenCalled();
    const dialog = await screen.findByRole("alertdialog");
    expect(within(dialog).getByText(/api-cache-key/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    await waitFor(() =>
      expect(cacheClearMock).toHaveBeenCalledWith("acme", "demo", {
        token: "",
        dry_run: false,
        key: "api-cache-key",
        ref: "refs/heads/main",
      }),
    );

    // The global "Clear" button, not this row's, must remain a plain trigger.
    expect(await screen.findByRole("button", { name: /^clear$/i })).toBeInTheDocument();
  });

  it("does not scope a Dry run to the key of an earlier single-key clear (#1238)", async () => {
    cacheListMock.mockResolvedValue({
      actions_caches: [
        { id: 1, key: "api-cache-key", ref: "refs/heads/main", size_in_bytes: 1024, created_at: "2026-01-01T00:00:00Z", last_accessed_at: "2026-01-01T00:00:00Z" },
      ],
    });
    cacheClearMock
      .mockResolvedValueOnce({ queued: true, dry_run: false, job_id: 9 })
      .mockResolvedValueOnce({ queued: false, dry_run: true });

    renderPage();

    fireEvent.click(screen.getByRole("button", { name: /load caches/i }));
    const clearKeyButton = await screen.findByRole("button", { name: /^clear key$/i });
    await waitFor(() => expect(clearKeyButton).not.toBeDisabled());
    fireEvent.click(clearKeyButton);
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: /^delete$/i }));
    await waitFor(() => expect(cacheClearMock).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());

    const dryRunButton = screen.getByRole("button", { name: /dry run/i });
    await waitFor(() => expect(dryRunButton).not.toBeDisabled());
    fireEvent.click(dryRunButton);

    await waitFor(() => expect(cacheClearMock).toHaveBeenCalledTimes(2));
    expect(cacheClearMock.mock.calls[1][2]).toEqual({ token: "", dry_run: true, key: undefined, ref: undefined });
  });

  it("clears the stale cache table and clear result when navigating to a different repo under the same owner", async () => {
    cacheListMock.mockResolvedValue({
      actions_caches: [
        {
          id: 1,
          key: "api-cache-key",
          ref: "refs/heads/main",
          size_in_bytes: 1024,
          created_at: "2026-01-01T00:00:00Z",
          last_accessed_at: "2026-01-01T00:00:00Z",
        },
      ],
    });
    cacheClearMock.mockResolvedValue({ queued: true, dry_run: false, job_id: 42 });

    const { rerenderSamePage } = renderPage();

    fireEvent.click(screen.getByRole("button", { name: /load caches/i }));
    await waitFor(() => expect(screen.getByText("api-cache-key")).toBeInTheDocument());

    fireEvent.click(await screen.findByRole("button", { name: /^clear$/i }));
    const dialog = await screen.findByRole("alertdialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));
    await waitFor(() => expect(screen.getByText(/cache cleared/i)).toBeInTheDocument());

    currentRepoParam = "acme~other";
    rerenderSamePage();

    await waitFor(() => expect(screen.getByText(/acme\/other/i)).toBeInTheDocument());
    expect(screen.queryByText("api-cache-key")).not.toBeInTheDocument();
    expect(screen.queryByText(/cache cleared/i)).not.toBeInTheDocument();
  });
});
