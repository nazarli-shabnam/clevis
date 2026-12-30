import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const getMock = vi.fn();
vi.mock("@/lib/api/client", () => ({ api: { instanceStatus: { get: (...a: unknown[]) => getMock(...a) } } }));

import { InstanceStatusCard } from "@/components/instance-status-card";

const row = (id: string, label: string, status: string, detail: string) => ({ id, label, status, detail, doc: "docs/self-hosting.md#observability" });

function renderCard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <InstanceStatusCard />
    </QueryClientProvider>,
  );
}

describe("InstanceStatusCard (#1346)", () => {
  beforeEach(() => getMock.mockReset());
  afterEach(() => cleanup());

  it("lists each row, links only the ones that are not green, and shows the latest failed jobs", async () => {
    getMock.mockResolvedValue({
      checked_at: 1,
      rows: [row("database", "Database", "ok", "Reachable"), row("queue", "Job queue", "error", "3 queued, oldest waiting 40m")],
      recent_failures: ["github.clear_actions_caches: GitHub said 502"],
    });
    renderCard();
    expect(await screen.findByText("3 queued, oldest waiting 40m")).toBeInTheDocument();
    expect(screen.getByLabelText("Problem")).toBeInTheDocument();
    expect(screen.getByLabelText("OK")).toBeInTheDocument();
    const links = screen.getAllByRole("link", { name: "Troubleshooting" });
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute(
      "href",
      "https://github.com/nazarli-shabnam/clevis/blob/main/docs/self-hosting.md#observability",
    );
    expect(links[0].closest("li")).toHaveClass("flex-wrap");
    expect(screen.getByText("github.clear_actions_caches: GitHub said 502")).toBeInTheDocument();
  });

  it("says so when the status cannot be loaded, and retries", async () => {
    getMock.mockRejectedValueOnce(new Error("403")).mockResolvedValue({ checked_at: 1, rows: [row("database", "Database", "ok", "Reachable")], recent_failures: [] });
    renderCard();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Reachable")).toBeInTheDocument();
  });
});
