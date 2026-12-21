import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const dismissMock = vi.fn();
let feed: unknown[] = [];
vi.mock("@/lib/use-notifications", () => ({
  useNotifications: () => ({ items: feed, dismiss: { mutate: dismissMock, isPending: false } }),
}));

import { NeedsAttentionCard } from "@/components/needs-attention-card";
import type { AtRiskRepo } from "@/lib/api/types";

const item = (over: Record<string, unknown>) => ({
  id: "x:1",
  kind: "critical_alert",
  at: "2026-12-20T00:00:00Z",
  title: "A critical alert",
  detail: "acme/api",
  href: "/security",
  read: false,
  ...over,
});
const repo = (over: Partial<AtRiskRepo> = {}): AtRiskRepo => ({ repo: "acme/web", severity: "warning", reasons: ["Stale PRs"], ...over });

afterEach(() => {
  cleanup();
  dismissMock.mockReset();
  feed = [];
});

describe("NeedsAttentionCard (#1521)", () => {
  it("renders nothing when there are no at-risk repos and no unread items", () => {
    feed = [item({ read: true })];
    const { container } = render(<NeedsAttentionCard atRiskRepos={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("lists at-risk repos and unread items in one list, critical first", () => {
    feed = [
      item({ id: "token:1", kind: "api_token_expiring", title: "A token expires soon" }),
      item({ id: "alert:1", kind: "critical_alert", title: "A critical alert" }),
      item({ id: "old:1", kind: "score_drop", title: "Already read", read: true }),
    ];
    render(<NeedsAttentionCard atRiskRepos={[repo(), repo({ repo: "acme/api", severity: "critical", reasons: ["Failing checks"] })]} />);

    const text = screen.getByText("Needs Attention").closest("div.card")!.textContent!;
    const order = ["A critical alert", "acme/api", "acme/web", "A token expires soon"].map((s) => text.indexOf(s));
    expect(order.every((i) => i >= 0)).toBe(true);
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect(screen.queryByText("Already read")).toBeNull();
    expect(screen.getByRole("link", { name: /A critical alert/ })).toHaveAttribute("href", "/security");
  });

  it("dismisses a notification item from the card", () => {
    feed = [item({ id: "alert:7", title: "Dismiss me" })];
    render(<NeedsAttentionCard atRiskRepos={[]} />);

    fireEvent.click(screen.getByRole("button", { name: "Dismiss: Dismiss me" }));

    expect(dismissMock).toHaveBeenCalledWith("alert:7");
  });

  it("shows at most five notification items and points to the rest", () => {
    feed = Array.from({ length: 7 }, (_, i) => item({ id: `a:${i}`, title: `Alert ${i}`, at: `2026-12-2${i}T00:00:00Z` }));
    render(<NeedsAttentionCard atRiskRepos={[]} />);

    expect(screen.getAllByRole("button", { name: /^Dismiss:/ })).toHaveLength(5);
    expect(screen.getByRole("link", { name: "2 more in notifications" })).toHaveAttribute("href", "/notifications");
  });
});
