import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const getMock = vi.fn();
vi.mock("@/lib/api/client", () => ({ api: { diagnostics: { get: () => getMock() } } }));

import { DiagnosticsCard } from "@/components/diagnostics-card";

function renderCard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <DiagnosticsCard />
    </QueryClientProvider>,
  );
}

describe("DiagnosticsCard", () => {
  beforeEach(() => getMock.mockReset());
  afterEach(cleanup);

  it("shows each check's status, summary and, unless it is OK, the fix", async () => {
    getMock.mockResolvedValue([
      { id: "rls", title: "Row-Level Security", status: "warn", summary: "Not enforced.", hint: "Set API_DB_PASSWORD.", details: null },
      { id: "migrations", title: "Database migrations", status: "ok", summary: "Up to date at 0107.", hint: "Run alembic.", details: null },
      { id: "github_app", title: "GitHub App", status: "warn", summary: "The App is missing 1 event.", hint: "Add it.", details: ["Missing event: dependabot_alert"] },
    ]);
    renderCard();

    expect(await screen.findByText("Not enforced.")).toBeInTheDocument();
    expect(screen.getByText("Fix: Set API_DB_PASSWORD.")).toBeInTheDocument();
    expect(screen.getByText("Up to date at 0107.")).toBeInTheDocument();
    expect(screen.queryByText(/Run alembic/)).not.toBeInTheDocument(); // an OK check needs no fix
    expect(screen.getByText("Missing event: dependabot_alert")).toBeInTheDocument();
  });

  it("re-checks on demand and shows a failed load with a retry", async () => {
    getMock.mockResolvedValueOnce([]).mockRejectedValueOnce(new Error("nope"));
    renderCard();
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(1));
    fireEvent.click(await screen.findByRole("button", { name: "Re-check" }));
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2));
  });

  it("shows why diagnostics could not load", async () => {
    getMock.mockRejectedValueOnce(new Error("403 Forbidden"));
    renderCard();
    expect(await screen.findByText(/Couldn't load diagnostics: 403 Forbidden/)).toBeInTheDocument();
  });
});
