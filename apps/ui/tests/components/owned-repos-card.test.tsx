import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const ownedMock = vi.fn();
vi.mock("@/lib/api/client", () => ({ api: { repos: { ownedByMe: (...a: unknown[]) => ownedMock(...a) } } }));

import { OwnedReposCard } from "@/components/owned-repos-card";

function renderCard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <OwnedReposCard org="acme" />
    </QueryClientProvider>,
  );
}

describe("OwnedReposCard (#1351)", () => {
  beforeEach(() => ownedMock.mockReset());
  afterEach(() => cleanup());

  it("lists owned repos with their open critical and high alerts, linking to the burn-down", async () => {
    ownedMock.mockResolvedValue({ github_login: "alice", repos: [{ repo: "api", critical: 2, high: 1 }, { repo: "docs", critical: 0, high: 0 }] });
    renderCard();
    const link = await screen.findByRole("link", { name: "2 critical · 1 high" });
    expect(link).toHaveAttribute("href", "/security/burndown?kind=all&repo=acme%2Fapi");
    expect(screen.getByRole("link", { name: "api" })).toHaveAttribute("href", "/repos/acme~api?tab=security");
    expect(screen.getByText("0 critical · 0 high")).toBeInTheDocument();
  });

  it("explains an unlinked GitHub account and an empty result differently", async () => {
    ownedMock.mockResolvedValueOnce({ github_login: null, repos: [] });
    renderCard();
    expect(await screen.findByText(/Link your GitHub account/)).toBeInTheDocument();
    cleanup();
    ownedMock.mockResolvedValueOnce({ github_login: "alice", repos: [] });
    renderCard();
    expect(await screen.findByText(/No repository names @alice/)).toBeInTheDocument();
  });

  it("retries a failed load", async () => {
    ownedMock.mockRejectedValueOnce(new Error("boom")).mockResolvedValue({ github_login: "alice", repos: [{ repo: "api", critical: 0, high: 1 }] });
    renderCard();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText("0 critical · 1 high")).toBeInTheDocument();
  });
});
