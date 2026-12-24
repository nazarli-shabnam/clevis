import { cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

const changesMock = vi.fn();
vi.mock("@/lib/api/client", () => ({ api: { analytics: { changes: (...a: unknown[]) => changesMock(...a) } } }));

import { ScanChangesCard } from "@/components/scan-changes-card";

const daysAgo = (n: number) => new Date(Date.now() - n * 86_400_000 - 3_600_000).toISOString();
const change = (id: string, over: Record<string, unknown> = {}) => ({
  id, title: `Check ${id}`, severity: "high", change: "still_failing", previous_status: "fail", status: "fail", repos: [], ...over,
});

function renderCard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ScanChangesCard org="acme" />
    </QueryClientProvider>,
  );
}

describe("ScanChangesCard failing streaks (#1597)", () => {
  afterEach(cleanup);

  it("shows how long a check has been failing, with a + when the streak reaches the oldest scan read", async () => {
    changesMock.mockResolvedValue({
      org: "acme", has_previous: true, previous_scanned_at: daysAgo(1), scanned_at: daysAgo(0),
      previous_score: 80, score: 80, comparable: true,
      changes: [
        change("a", { failing_since: daysAgo(41) }),
        change("b", { failing_since: daysAgo(30), failing_since_capped: true }),
        change("c", { failing_since: daysAgo(0) }),
        change("d"),
      ],
    });
    renderCard();
    expect(await screen.findByText("failing for 41 days")).toBeInTheDocument();
    expect(screen.getByText("failing for 30+ days")).toBeInTheDocument();
    expect(screen.queryAllByText(/failing for/)).toHaveLength(2);
  });
});
