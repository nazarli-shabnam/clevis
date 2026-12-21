import { cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useParams: () => ({ login: "acme" }),
  useRouter: () => ({ replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams("roster=outside"),
}));

const outsideMock = vi.fn();

vi.mock("@/lib/api/client", () => ({
  api: {
    invitations: { list: vi.fn().mockResolvedValue([]), revoke: vi.fn(), create: vi.fn() },
    collab: {
      members: vi.fn().mockResolvedValue({ org: "acme", two_factor_overlay_available: true, members: [] }),
      outsideCollaborators: (...a: unknown[]) => outsideMock(...a),
      invitations: vi.fn().mockResolvedValue({ org: "acme", invitations: [] }),
      permissionAudit: vi.fn(),
      inactiveMembers: vi.fn(),
    },
    tokens: { resolve: vi.fn().mockRejectedValue(new Error("no saved token")) },
    orgs: { mine: () => Promise.resolve([{ org_login: "acme", role: "admin" }]) },
  },
}));

import OrgMembersPage from "@/app/settings/org/[login]/members/page";

const partial = {
  org: "acme",
  collaborators: [{ login: "contractor", avatar_url: "", repos: ["acme/api"] }],
  repos_scanned: 2,
  repos_total: 3,
  repos_failed: ["acme/web"],
};

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <OrgMembersPage />
    </QueryClientProvider>,
  );
}

describe("outside collaborators with unreadable repos (#1493)", () => {
  afterEach(cleanup);

  it("still says which repos could not be scanned when none of the readable ones had an outside collaborator", async () => {
    outsideMock.mockResolvedValue({ ...partial, collaborators: [] });
    renderPage();
    expect(await screen.findByText("No outside collaborators")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(/1 repos could not be scanned \(acme\/web\)/);
  });

  it("says which repos could not be scanned so the list is not mistaken for complete", async () => {
    outsideMock.mockResolvedValue(partial);
    renderPage();
    expect(await screen.findByText("contractor")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(/1 repos could not be scanned \(acme\/web\)/);
  });
});
