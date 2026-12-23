import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const referenceMock = vi.fn();
vi.mock("@/lib/active-scope", () => ({ useActiveScope: () => ({ scope: { kind: "org", login: "acme" } }) }));
vi.mock("@/lib/api/client", () => ({ api: { apiTokens: { reference: (...a: unknown[]) => referenceMock(...a) } } }));

import ApiReferencePage from "@/app/settings/api-reference/page";

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ApiReferencePage />
    </QueryClientProvider>,
  );
}

describe("API reference page (#1345)", () => {
  beforeEach(() => referenceMock.mockReset());
  afterEach(() => cleanup());

  it("shows each token route with its scope and a curl example for the active org", async () => {
    referenceMock.mockResolvedValue({
      paths: { "/api/v1/orgs/{org_login}/score": { get: { summary: "Latest security score", description: "Newest scan.", "x-required-scope": "read" } } },
    });
    renderPage();
    expect(await screen.findByText("Latest security score")).toBeInTheDocument();
    expect(screen.getByText("scope: read")).toBeInTheDocument();
    expect(screen.getByText(/curl -s -H "Authorization: Bearer \$CLEVIS_TOKEN" .*\/api\/v1\/orgs\/acme\/score/)).toBeInTheDocument();
  });

  it("says so when the reference cannot be loaded, and retries", async () => {
    referenceMock
      .mockRejectedValueOnce(new Error("down"))
      .mockResolvedValue({ paths: { "/api/v1/orgs/{org_login}/score": { get: { summary: "Latest security score" } } } });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Latest security score")).toBeInTheDocument();
  });
});
