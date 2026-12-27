import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const feedMock = vi.fn();
const markReadMock = vi.fn();
const dismissMock = vi.fn();
const prefsMock = vi.fn();
const setPrefsMock = vi.fn();
const minesMock = vi.fn();
const snoozesMock = vi.fn();
const snoozeMock = vi.fn();
const cancelSnoozeMock = vi.fn();
let scope: { kind: "org" | "personal"; login: string } | null = { kind: "org", login: "acme" };

vi.mock("@/lib/active-scope", () => ({ useActiveScope: () => ({ scope }) }));
vi.mock("@/lib/api/client", () => ({
  api: {
    orgs: { mine: (...a: unknown[]) => minesMock(...a) },
    notifications: {
      feed: (...a: unknown[]) => feedMock(...a),
      markRead: (...a: unknown[]) => markReadMock(...a),
      dismiss: (...a: unknown[]) => dismissMock(...a),
      preferences: (...a: unknown[]) => prefsMock(...a),
      setPreferences: (...a: unknown[]) => setPrefsMock(...a),
      snoozes: (...a: unknown[]) => snoozesMock(...a),
      snooze: (...a: unknown[]) => snoozeMock(...a),
      cancelSnooze: (...a: unknown[]) => cancelSnoozeMock(...a),
    },
  },
}));

import { NotificationBell } from "@/components/notification-bell";
import { SinceLastVisitCard } from "@/components/since-last-visit-card";

const item = (id: string, kind: string, read = false, over: Record<string, unknown> = {}) => ({
  id, kind, at: "2026-01-01T00:00:00Z", title: `title ${id}`, detail: "", href: "/security", read, ...over,
});
const feed = (items: ReturnType<typeof item>[]) => ({
  org: "acme", items, unread_count: items.filter((i) => !i.read).length, last_read_at: null,
});

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("NotificationBell", () => {
  beforeEach(() => {
    feedMock.mockReset();
    markReadMock.mockReset();
    dismissMock.mockReset();
    dismissMock.mockResolvedValue(null);
    markReadMock.mockResolvedValue(null);
    prefsMock.mockReset();
    snoozesMock.mockReset();
    snoozesMock.mockResolvedValue([]);
    snoozeMock.mockReset();
    cancelSnoozeMock.mockReset();
    setPrefsMock.mockReset();
    prefsMock.mockResolvedValue({ muted_kinds: [] });
    minesMock.mockReset();
    minesMock.mockResolvedValue([{ org_login: "acme", role: "member" }]);
    scope = { kind: "org", login: "acme" };
  });
  afterEach(cleanup);

  it("hides the bell and skips the feed for an org scope held only through a saved token", async () => {
    minesMock.mockResolvedValue([{ org_login: "other", role: "admin" }]);
    wrap(<NotificationBell />);

    await waitFor(() => expect(minesMock).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByRole("button", { name: /notifications/i })).not.toBeInTheDocument());
    expect(feedMock).not.toHaveBeenCalled();
  });

  it("shows the unread count on the bell and lists items when opened", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert"), item("b", "score_drop", true)]));
    wrap(<NotificationBell />);
    const bell = await screen.findByRole("button", { name: "Notifications, 1 unread" });
    fireEvent.click(bell);
    await waitFor(() => expect(screen.getByText("title a")).toBeInTheDocument());
    expect(screen.getByText("title b")).toBeInTheDocument();
    expect(screen.getByText(/Critical alert ·/)).toBeInTheDocument();
     expect(screen.getByRole("link", { name: "View all notifications" })).toHaveAttribute("href", "/notifications?unread=1");
  });

  it("says how fresh the feed is when opened (#1094)", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert")]));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    expect(await screen.findByText(/Updated just now/)).toBeInTheDocument();
  });

  it("keeps the list and says the refresh failed when a later fetch errors (#1094)", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert")]));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationBell />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    expect(await screen.findByText("title a")).toBeInTheDocument();

    feedMock.mockRejectedValue(new Error("boom"));
    await qc.invalidateQueries()

    expect(await screen.findByText(/Couldn't refresh; last updated/)).toBeInTheDocument();
    expect(screen.getByText("title a")).toBeInTheDocument();
  });

  it("says the refresh failed when a later fetch errors on an empty feed (#1094)", async () => {
    feedMock.mockResolvedValue(feed([]));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <NotificationBell />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: /^Notifications/ }));
    expect(await screen.findByText(/Updated just now/)).toBeInTheDocument();

    feedMock.mockRejectedValue(new Error("boom"));
    await qc.invalidateQueries();

    expect(await screen.findByText(/Couldn't refresh; last updated/)).toBeInTheDocument();
  });

  it("marks an unread item read when it is opened, and leaves a read one alone", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert"), item("b", "score_drop", true)]));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: "Notifications, 1 unread" }));

    fireEvent.click(await screen.findByRole("link", { name: /title b/ }));
    expect(dismissMock).not.toHaveBeenCalled();

    fireEvent.click(await screen.findByRole("button", { name: "Notifications, 1 unread" }));
    fireEvent.click(await screen.findByRole("link", { name: /title a/ }));
    await waitFor(() => expect(dismissMock).toHaveBeenCalledWith("acme", "a"));
  });

  it("marks an unread item read on a middle click, but not on a right click or for a read item", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert"), item("b", "score_drop", true)]));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: "Notifications, 1 unread" }));

    fireEvent(await screen.findByRole("link", { name: /title a/ }), new MouseEvent("auxclick", { bubbles: true, button: 2 }));
    fireEvent(screen.getByRole("link", { name: /title b/ }), new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    expect(dismissMock).not.toHaveBeenCalled();

    fireEvent(screen.getByRole("link", { name: /title a/ }), new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    await waitFor(() => expect(dismissMock).toHaveBeenCalledWith("acme", "a"));
  });

  it("closes the popover when the View all notifications link is followed", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert")]));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    const link = await screen.findByRole("link", { name: "View all notifications" });
    link.addEventListener("click", (e) => e.preventDefault());

    fireEvent.click(link);

    await waitFor(() => expect(screen.queryByRole("link", { name: "View all notifications" })).not.toBeInTheDocument());
  });

  it("exposes unread items to assistive tech as text, not an aria-label on a plain span", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert"), item("b", "score_drop", true)]));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: "Notifications, 1 unread" }));
    const link = (await screen.findByText("title a")).closest("a")!;
    expect(link).toHaveTextContent(/Unread/);
    expect(screen.getByText("title b").closest("a")).not.toHaveTextContent(/Unread/);
  });

  it("mutes a kind from the settings panel and refetches the feed", async () => {
    // Once the kind is muted the server drops it: the first load has the item, every later one is empty.
    feedMock.mockResolvedValueOnce(feed([item("a", "score_drop")])).mockResolvedValue(feed([]));
    setPrefsMock.mockResolvedValue({ muted_kinds: ["score_drop"] });
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    expect(prefsMock).not.toHaveBeenCalled(); // preferences load only once the panel is opened
    fireEvent.click(await screen.findByRole("button", { name: "Notification settings" }));
    const box = await screen.findByRole("checkbox", { name: "Security score drops" });
    await waitFor(() => expect(box).toBeEnabled());
    expect(box).toBeChecked();
    fireEvent.click(box);
    await waitFor(() => expect(setPrefsMock).toHaveBeenCalledWith("acme", ["score_drop"]));
    await waitFor(() => expect(feedMock.mock.calls.length).toBeGreaterThan(1)); // badge and list reload
    await waitFor(() => expect(screen.getByRole("checkbox", { name: "Security score drops" })).not.toBeChecked());
    await waitFor(() => expect(screen.queryByText("title a")).not.toBeInTheDocument());
    expect(screen.getByText(/Nothing new in the last 14 days/)).toBeInTheDocument();
  });

  it("snoozes a kind and a repository from the settings panel, lists them and cancels one (#1289)", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    prefsMock.mockResolvedValue({ muted_kinds: [] });
    snoozesMock.mockResolvedValue([{ scope: "repo", target: "acme/noisy", until: "2026-12-30T00:00:00Z" }]);
    snoozeMock.mockResolvedValue({ scope: "kind", target: "critical_alert", until: "2026-12-27T00:00:00Z" });
    cancelSnoozeMock.mockResolvedValue(undefined);
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Notification settings" }));

    expect(await screen.findByText("acme/noisy")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Kind to snooze"), { target: { value: "critical_alert" } });
    fireEvent.change(screen.getByLabelText("Snooze days"), { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "Snooze" }));
    await waitFor(() => expect(snoozeMock).toHaveBeenCalledWith("acme", "kind", "critical_alert", 3));

    fireEvent.change(screen.getByLabelText("Snooze what"), { target: { value: "repo" } });
    fireEvent.change(screen.getByLabelText("Repository to snooze"), { target: { value: " acme/api " } });
    fireEvent.click(screen.getByRole("button", { name: "Snooze" }));
    await waitFor(() => expect(snoozeMock).toHaveBeenCalledWith("acme", "repo", "acme/api", 3));

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(cancelSnoozeMock).toHaveBeenCalledWith("acme", "repo", "acme/noisy"));
  });

  it("says so when the preferences can't be loaded, and when saving them fails", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop")]));
    prefsMock.mockRejectedValueOnce(new Error("prefs down"));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Notification settings" }));
    expect(await screen.findByText(/Couldn't load your settings: prefs down/)).toBeInTheDocument();
    cleanup();

    prefsMock.mockResolvedValue({ muted_kinds: [] });
    setPrefsMock.mockRejectedValue(new Error("save down"));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Notification settings" }));
    const box = await screen.findByRole("checkbox", { name: "Security score drops" });
    await waitFor(() => expect(box).toBeEnabled());
    fireEvent.click(box);
    expect(await screen.findByText(/Couldn't save: save down/)).toBeInTheDocument();
    expect(box).toBeChecked();
  });

  it("closes the popover when an item is followed", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert")]));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    const link = await screen.findByRole("link", { name: /title a/ });
    link.addEventListener("click", (e) => e.preventDefault());
    fireEvent.click(link);
    await waitFor(() => expect(screen.queryByRole("link", { name: /title a/ })).not.toBeInTheDocument());
  });

  it("marks everything read and refetches", async () => {
    feedMock.mockResolvedValueOnce(feed([item("a", "job_failed")])).mockResolvedValue(feed([item("a", "job_failed", true)]));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Mark all read" }));
    await waitFor(() => expect(markReadMock).toHaveBeenCalledWith("acme", "2026-01-01T00:00:00Z"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Notifications" })).toBeInTheDocument());
  });

  it("says so when there is nothing new, and disables mark-all-read", async () => {
    feedMock.mockResolvedValue(feed([]));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: "Notifications" }));
    await waitFor(() => expect(screen.getByText(/Nothing new in the last 14 days/)).toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Mark all read" })).toBeDisabled();
  });

  it("shows an error instead of an empty list when the feed fails", async () => {
    feedMock.mockRejectedValue(new Error("boom"));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: "Notifications" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("boom"));
    expect(screen.queryByText(/Nothing new/)).not.toBeInTheDocument();
  });

  it("caps the badge at 9+ and shows each item's detail", async () => {
    const many = Array.from({ length: 12 }, (_, i) => item(`n${i}`, "score_drop", false, { detail: `detail n${i}` }));
    feedMock.mockResolvedValue(feed(many));
    wrap(<NotificationBell />);
    const bell = await screen.findByRole("button", { name: "Notifications, 12 unread" });
    expect(bell).toHaveTextContent("9+");
    fireEvent.click(bell);
    await waitFor(() => expect(screen.getByText("detail n0")).toBeInTheDocument());
  });

  it("closes the popover when an item is followed", async () => {
    feedMock.mockResolvedValue(feed([item("a", "critical_alert")]));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    fireEvent.click(await screen.findByRole("link", { name: /title a/ }));
    await waitFor(() => expect(screen.queryByText("title a")).not.toBeInTheDocument());
  });

  it("shows an error when marking as read fails", async () => {
    feedMock.mockResolvedValue(feed([item("a", "job_failed")]));
    markReadMock.mockRejectedValue(new Error("nope"));
    wrap(<NotificationBell />);
    fireEvent.click(await screen.findByRole("button", { name: /Notifications, 1 unread/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Mark all read" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Couldn't mark as read: nope"));
  });

  it("renders nothing and fetches nothing for a personal scope", () => {
    scope = { kind: "personal", login: "octocat" };
    const { container } = wrap(<NotificationBell />);
    expect(container).toBeEmptyDOMElement();
    expect(feedMock).not.toHaveBeenCalled();
  });
});

describe("SinceLastVisitCard", () => {
  beforeEach(() => {
    feedMock.mockReset();
    scope = { kind: "org", login: "acme" };
  });
  afterEach(cleanup);

  it("summarises unread items by kind and ignores read ones", async () => {
    feedMock.mockResolvedValue(
      feed([item("a", "critical_alert"), item("b", "critical_alert"), item("c", "score_drop"), item("d", "job_failed", true)]),
    );
    wrap(<SinceLastVisitCard />);
    await waitFor(() => expect(screen.getByText("2 new critical alerts, 1 score drop")).toBeInTheDocument());
  });

  it("says how many unread notifications are beyond the loaded page", async () => {
    const items = Array.from({ length: 50 }, (_, i) => item(`j${i}`, "job_failed"));
    feedMock.mockResolvedValue({ ...feed(items), unread_count: 137 });
    wrap(<SinceLastVisitCard />);
    expect(await screen.findByText("50 failed jobs and 87 more")).toBeInTheDocument();
  });

  it("shows the total when no unread item is on the loaded page", async () => {
    feedMock.mockResolvedValue({ ...feed([item("a", "job_failed", true)]), unread_count: 3 });
    wrap(<SinceLastVisitCard />);
    expect(await screen.findByText("3 unread notifications")).toBeInTheDocument();
  });

  it("keeps the summary when a newer API returns an unfamiliar notification kind", async () => {
    feedMock.mockResolvedValue({ ...feed([item("a", "repo_made_public"), item("b", "future_kind"), item("c", "score_drop")]), unread_count: 5 });
    wrap(<SinceLastVisitCard />);
    expect(await screen.findByText("1 repository made public, 1 notification, 1 score drop and 2 more")).toBeInTheDocument();
  });

  it("links to the first unread item rather than always to Security", async () => {
    feedMock.mockResolvedValue(feed([item("a", "job_failed", false, { href: "/settings/org/acme/activity" })]));
    wrap(<SinceLastVisitCard />);
    const link = await screen.findByRole("link", { name: "Review" });
    expect(link).toHaveAttribute("href", "/settings/org/acme/activity");
  });

  it("renders nothing when everything is read", async () => {
    feedMock.mockResolvedValue(feed([item("a", "score_drop", true)]));
    const { container } = wrap(<SinceLastVisitCard />);
    await waitFor(() => expect(feedMock).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
