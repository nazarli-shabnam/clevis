import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const downloadMock = vi.fn();
vi.mock("@/lib/download", () => ({ downloadTextFile: (...a: unknown[]) => downloadMock(...a) }));
const feedMock = vi.fn();
const markReadMock = vi.fn();
const dismissMock = vi.fn();
const markKindMock = vi.fn();
const prefsMock = vi.fn();
const minesMock = vi.fn();
let scope: { kind: "org" | "personal"; login: string } | null = { kind: "org", login: "acme" };

vi.mock("@/lib/active-scope", () => ({ useActiveScope: () => ({ scope }) }));
vi.mock("@/lib/api/client", () => ({
  api: {
    orgs: { mine: (...a: unknown[]) => minesMock(...a) },
    notifications: {
      feed: (...a: unknown[]) => feedMock(...a),
      markRead: (...a: unknown[]) => markReadMock(...a),
      dismiss: (...a: unknown[]) => dismissMock(...a),
      markKindRead: (...a: unknown[]) => markKindMock(...a),
      preferences: (...a: unknown[]) => prefsMock(...a),
    },
  },
}));

import NotificationsPage from "@/app/notifications/page";

const item = (id: string, kind: string, read = false, over: Record<string, unknown> = {}) => ({
  id, kind, at: "2026-01-01T00:00:00Z", title: `title ${id}`, detail: "", href: "/security", read, ...over,
});
const feed = (items: ReturnType<typeof item>[]) => ({
  org: "acme", items, unread_count: items.filter((i) => !i.read).length, last_read_at: null,
});

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <NotificationsPage />
    </QueryClientProvider>,
  );
}

describe("NotificationsPage", () => {
  beforeEach(() => {
    // The filters live in the URL now, and jsdom keeps it between tests.
    window.history.replaceState(null, "", "/notifications");
    [feedMock, markReadMock, dismissMock, markKindMock, prefsMock, minesMock].forEach((m) => m.mockReset());
    markReadMock.mockResolvedValue(null);
    dismissMock.mockResolvedValue(null);
    markKindMock.mockResolvedValue(null);
    minesMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    scope = { kind: "org", login: "acme" };
  });
  afterEach(cleanup);

  it("explains a saved-token-only scope instead of calling the feed", async () => {
    minesMock.mockResolvedValue([{ org_login: "other", role: "admin" }]);
    renderPage();

    expect(await screen.findByText(/You are not a member of acme/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "More" })).not.toBeInTheDocument();
    expect(feedMock).not.toHaveBeenCalled();
  });

  it("shows loading, not an empty feed, while the membership lookup is still pending", async () => {
    let resolveMine: (v: unknown) => void = () => {};
    minesMock.mockReturnValue(new Promise((resolve) => { resolveMine = resolve; }));
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    renderPage();

    expect(screen.queryByText(/Nothing in the last/)).not.toBeInTheDocument();
    expect(feedMock).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("Loading filters");
    expect(screen.queryByRole("button", { name: "More" })).not.toBeInTheDocument();
    resolveMine([{ org_login: "acme", role: "member" }]);
    expect(await screen.findByText("title a")).toBeInTheDocument();
  });

  it("asks the API for the long window, not the bell's default one", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    renderPage();

    await screen.findByText("title a");
    expect(feedMock).toHaveBeenCalledWith("acme", { days: 90, limit: 50 });
  });

  it("shows a bookmarked filter without a count until the feed loads", async () => {
    window.history.replaceState(null, "", "/notifications?org=acme&kind=sla_breach");
    let resolveFeed: (value: ReturnType<typeof feed>) => void = () => {};
    feedMock.mockReturnValue(new Promise((resolve) => { resolveFeed = resolve; }));
    renderPage();
    await waitFor(() => expect(feedMock).toHaveBeenCalled());

    expect(screen.getByRole("status")).toHaveTextContent("Loading filters");
    const chip = screen.getByRole("button", { name: "SLA breach", pressed: true });
    chip.focus();

    resolveFeed(feed([]));
    expect(await screen.findByRole("button", { name: "SLA breach (0)", pressed: true })).toBe(chip);
    expect(chip).toHaveFocus();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("counts loaded notifications and hides empty kinds behind More", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop"), item("b", "score_drop", true)]));
    renderPage();
    await screen.findByText("title a");

    expect(screen.getByRole("button", { name: "Score drop (2)" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^SLA breach/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "More", expanded: false }));
    expect(screen.getByRole("button", { name: "SLA breach (0)" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Less", expanded: true }));
    expect(screen.queryByRole("button", { name: /^SLA breach/ })).not.toBeInTheDocument();
  });

  it("keeps empty kinds collapsed after reloading a view with a kind switched off", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    const page = renderPage();
    await screen.findByText("title a");

    fireEvent.click(screen.getByRole("button", { name: "Score drop (1)" }));

    expect(screen.getByRole("button", { name: "Score drop (1)", pressed: false })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^SLA breach/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "More", expanded: false })).toBeInTheDocument();

    page.unmount();
    renderPage();
    await screen.findByText(/every kind that has items is switched off/);

    expect(screen.getByRole("button", { name: "Score drop (1)", pressed: false })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "SLA breach (0)" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "More", expanded: false })).toBeInTheDocument();
  });

  it("keeps a bookmarked empty kind visible and focused when switched off", async () => {
    window.history.replaceState(null, "", "/notifications?org=acme&kind=sla_breach");
    feedMock.mockResolvedValue(feed([]));
    const page = renderPage();
    await screen.findByText(/Nothing in the last/);
    const chip = screen.getByRole("button", { name: "SLA breach (0)", pressed: true });

    chip.focus();
    fireEvent.click(chip);

    expect(chip).toHaveFocus();
    expect(chip).toHaveAttribute("aria-pressed", "false");
    page.unmount();
    renderPage();
    await screen.findByText(/Nothing in the last/);
    expect(screen.getByRole("button", { name: "SLA breach (0)", pressed: false })).toBeInTheDocument();
  });

  it("counts only unread items while the unread filter is on", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop"), item("b", "score_drop", true), item("c", "job_failed", true)]));
    renderPage();
    await screen.findByText("title a");

    fireEvent.click(screen.getByLabelText("Unread only"));
    expect(screen.getByRole("button", { name: "Score drop (1)" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Job failed (0)" })).toBeInTheDocument();
  });

  it("lets the filter and action controls wrap on narrow screens (#2402)", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    renderPage();

    await screen.findByText("title a");
    expect(screen.getByRole("button", { name: "Mark all read" }).parentElement).toHaveClass("flex-wrap");
  });

  it("offers the SLA breach kind as a filter and lists its items (#834)", async () => {
    feedMock.mockResolvedValue(feed([item("a", "sla_breach", false, { title: "Critical Dependabot alert past its 7-day SLA in acme/api" }), item("b", "score_drop")]));
    renderPage();
    await screen.findByText(/past its 7-day SLA/);

    fireEvent.click(screen.getByRole("button", { name: "SLA breach (1)" }));
    expect(screen.queryByText(/past its 7-day SLA/)).not.toBeInTheDocument();
    expect(screen.getByText("title b")).toBeInTheDocument();
  });

  it("opens pre-filtered from the URL and writes later changes back (#1419)", async () => {
    window.history.replaceState(null, "", "/notifications?org=acme&kind=sla_breach&unread=1");
    feedMock.mockResolvedValue(
      feed([item("a", "sla_breach"), item("b", "sla_breach", true), item("c", "score_drop")]),
    );
    renderPage();

    expect(await screen.findByText("title a")).toBeInTheDocument();
    expect(screen.queryByText("title b")).not.toBeInTheDocument(); // read
    expect(screen.queryByText("title c")).not.toBeInTheDocument(); // another kind
    expect(screen.getByLabelText("Unread only")).toBeChecked();

    fireEvent.click(screen.getByLabelText("Unread only"));
    await waitFor(() => expect(window.location.search).toBe("?org=acme&kind=sla_breach"));
    fireEvent.click(screen.getByRole("button", { name: "Score drop (1)" }));
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("kind")).toBe("score_drop,sla_breach"));
    expect(new URLSearchParams(window.location.search).get("org")).toBe("acme");
  });

  it("announces unread items with text a screen reader reads, not an aria-label on an empty span", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop"), item("b", "score_drop", true)]));
    renderPage();
    await screen.findByText("title a");

    expect(screen.getAllByText("Unread")).toHaveLength(1);
    expect(screen.getByText("Unread").className).toContain("sr-only");
  });

  it("filters by kind and by unread, and says so when nothing matches", async () => {
    feedMock.mockResolvedValue(
      feed([item("a", "critical_alert"), item("b", "score_drop", true), item("c", "job_failed")]),
    );
    renderPage();
    await screen.findByText("title a");

    fireEvent.click(screen.getByRole("button", { name: "Score drop (1)" }));
    expect(screen.queryByText("title b")).not.toBeInTheDocument();
    expect(screen.getByText("title a")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Score drop (1)" }));
    fireEvent.click(screen.getByLabelText("Unread only"));
    expect(screen.queryByText("title b")).not.toBeInTheDocument(); // read
    expect(screen.getByText("title c")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Critical alert (1)" }));
    fireEvent.click(screen.getByRole("button", { name: "Job failed (1)" }));
    expect(screen.getByText(/No notifications match these filters/)).toBeInTheDocument();
  });

  it("marks an unread item read when it is middle-clicked open, and ignores other buttons", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert")]));
    renderPage();
    const link = await screen.findByRole("link", { name: /title a/ });

    fireEvent(link, new MouseEvent("auxclick", { bubbles: true, button: 2 }));
    expect(dismissMock).not.toHaveBeenCalled();

    fireEvent(link, new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    await waitFor(() => expect(dismissMock).toHaveBeenCalledWith("acme", "a"));
  });

  it("marks one item read without marking the others, and refetches", async () => {
    feedMock.mockResolvedValueOnce(feed([item("a", "critical_alert"), item("b", "score_drop")]));
    feedMock.mockResolvedValue(feed([item("a", "critical_alert", true), item("b", "score_drop")]));
    renderPage();
    await screen.findByText("title a");

    fireEvent.click(screen.getByRole("button", { name: 'Mark "title a" as read' }));

    await waitFor(() => expect(dismissMock).toHaveBeenCalledWith("acme", "a"));
    expect(markReadMock).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole("button", { name: 'Mark "title a" as read' })).not.toBeInTheDocument());
    // The other item still offers its own button.
    expect(screen.getByRole("button", { name: 'Mark "title b" as read' })).toBeInTheDocument();
  });

  it("marks everything read up to the newest item shown", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert", false, { at: "2026-02-02T00:00:00Z" })]));
    renderPage();
    await screen.findByText("title a");

    fireEvent.click(screen.getByRole("button", { name: "Mark all read" }));

    await waitFor(() => expect(markReadMock).toHaveBeenCalledWith("acme", "2026-02-02T00:00:00Z"));
  });

  it("shows an error when a single mark-read fails, and keeps the item unread", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert")]));
    dismissMock.mockRejectedValue(new Error("boom"));
    renderPage();
    await screen.findByText("title a");

    fireEvent.click(screen.getByRole("button", { name: 'Mark "title a" as read' }));

    expect(await screen.findByText(/Couldn't mark .title a. as read: boom/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: 'Mark "title a" as read' })).toBeInTheDocument();
  });

  it("disables only the Mark read button of the item being dismissed", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert"), item("b", "score_drop")]));
    dismissMock.mockReturnValue(new Promise(() => {})); // never settles: stays pending
    renderPage();
    await screen.findByText("title a");

    fireEvent.click(screen.getByRole("button", { name: 'Mark "title a" as read' }));

    await waitFor(() => expect(screen.getByRole("button", { name: 'Mark "title a" as read' })).toBeDisabled());
    expect(screen.getByRole("button", { name: 'Mark "title b" as read' })).toBeEnabled();
  });

  it("shows a retryable error when the feed fails, not an empty state", async () => {
    window.history.replaceState(null, "", "/notifications?org=acme&kind=score_drop");
    feedMock.mockRejectedValueOnce(new Error("feed down"));
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    renderPage();

    expect(await screen.findByText("feed down")).toBeInTheDocument();
    expect(screen.queryByText(/Nothing in the last/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Score drop", pressed: true })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "More" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("title a")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Score drop (1)" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "More" })).toBeInTheDocument();
  });

  it("keeps loaded filter counts when a background refresh fails", async () => {
    feedMock.mockResolvedValueOnce(feed([item("a", "score_drop")])).mockRejectedValue(new Error("offline"));
    renderPage();
    await screen.findByText("title a");

    fireEvent.click(screen.getByRole("button", { name: "Mark all read" }));
    expect(await screen.findByText(/Couldn't refresh notifications/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Score drop (1)" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "More" })).toBeInTheDocument();
  });

  it("loads older notifications with the last item's time as the cursor, and stops on a short page", async () => {
    const full = Array.from({ length: 50 }, (_, i) =>
      item(`n${i}`, "score_drop", true, { at: `2026-02-${String(28 - (i % 27)).padStart(2, "0")}T00:00:00Z` }),
    );
    feedMock.mockResolvedValueOnce(feed(full));
    renderPage();

    const loadMore = await screen.findByRole("button", { name: "Load more" });
    expect(screen.getByRole("button", { name: "Score drop (50 loaded)" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Job failed/ })).not.toBeInTheDocument();
    feedMock.mockResolvedValueOnce(feed([item("older", "job_failed", true, { at: "2025-12-01T00:00:00Z" })]));
    fireEvent.click(loadMore);
    await waitFor(() =>
      expect(feedMock).toHaveBeenLastCalledWith("acme", { days: 90, limit: 50, before: full[49].at, before_id: full[49].id }),
    );
    expect(await screen.findByText("title older")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Job failed (1)" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Score drop (50)" })).toBeInTheDocument();
    expect(screen.getByText("title n0")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("does not claim every kind is switched off while older pages are unloaded (#2218)", async () => {
    window.history.replaceState(null, "", "/notifications?org=acme&kind=sla_breach");
    const full = Array.from({ length: 50 }, (_, i) => item(`n${i}`, "job_failed"));
    feedMock.mockResolvedValue(feed(full));
    renderPage();

    expect(
      await screen.findByText("None in the notifications loaded so far. Load more to look further back."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "SLA breach (0 loaded)", pressed: true })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Job failed (50 loaded)" })).toBeInTheDocument();
    expect(screen.queryByText(/every kind that has items is switched off/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();
  });

  it("shows no Load more when the first page is short", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    renderPage();

    await screen.findByText("title a");
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("opens the same per-kind preferences as the bell, so a muted kind can be shown again", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    prefsMock.mockResolvedValue({ muted_kinds: ["job_failed"] });
    renderPage();

    await screen.findByText("title a");
    fireEvent.click(screen.getByRole("button", { name: "Preferences" }));
    expect(await screen.findByText("Show these in your notifications:")).toBeInTheDocument();
    await waitFor(() => expect(prefsMock).toHaveBeenCalledWith("acme"));
  });

  it("exports only the filtered rows as CSV", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop"), item("b", "job_failed")]));
    renderPage();

    await screen.findByText("title a");
    fireEvent.click(screen.getByRole("button", { name: "Job failed (1)" }));
    fireEvent.click(screen.getByRole("button", { name: "Export CSV" }));

    expect(downloadMock).toHaveBeenCalledOnce();
    const [name, csv, mime] = downloadMock.mock.calls[0];
    expect(name).toMatch(/^clevis-notifications-acme-\d{4}-\d{2}-\d{2}\.csv$/);
    expect(mime).toBe("text/csv");
    expect(csv).toContain("title a");
    expect(csv).not.toContain("title b");
  });

  it("marks an unread item read when it is opened", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop"), item("b", "score_drop", true)]));
    renderPage();

    fireEvent.click(await screen.findByRole("link", { name: /title b/ }));
    expect(dismissMock).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("link", { name: /title a/ }));
    await waitFor(() => expect(dismissMock).toHaveBeenCalledWith("acme", "a"));
  });

  it("marks every unread item of one kind read, offering the button only for kinds with unread items", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop"), item("b", "score_drop"), item("c", "job_failed", true)]));
    renderPage();

    await screen.findByText("title a");
    expect(screen.queryByRole("button", { name: /Mark Failed jobs? read|Mark Job failed read/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Mark Score drop read (2)" }));
    await waitFor(() => expect(markKindMock).toHaveBeenCalledWith("acme", "score_drop"));
  });

  it("shows why marking a kind read failed", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    markKindMock.mockRejectedValue(new Error("boom"));
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Mark Score drop read (1)" }));
    expect(await screen.findByText(/Couldn't mark them as read: boom/)).toBeInTheDocument();
  });

  it("makes no request for a personal scope and explains why", async () => {
    scope = { kind: "personal", login: "octocat" };
    renderPage();

    expect(await screen.findByText(/belong to an organization/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "More" })).not.toBeInTheDocument();
    expect(feedMock).not.toHaveBeenCalled();
  });

  it("asks to pick an account when no scope is selected", async () => {
    scope = null;
    renderPage();

    expect(await screen.findByText(/No account selected yet/)).toBeInTheDocument();
    expect(feedMock).not.toHaveBeenCalled();
  });
});
