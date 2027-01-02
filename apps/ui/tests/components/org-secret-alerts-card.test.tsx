import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

const orgSecretAlertsMock = vi.fn()
vi.mock("@/lib/api/client", () => ({
  api: { security: { orgSecretAlerts: (...a: unknown[]) => orgSecretAlertsMock(...a) } },
}))

import { OrgSecretAlertsCard } from "@/components/org-secret-alerts-card"

function renderCard(org = "acme") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <OrgSecretAlertsCard orgLogin={org} />
    </QueryClientProvider>,
  )
}

const alert = (number: number, over: Record<string, unknown> = {}) => ({
  repo: "acme/api",
  number,
  secret_type: "github_pat",
  secret_type_display: "GitHub Personal Access Token",
  created_at: "2026-12-01T00:00:00Z",
  age_days: 30,
  url: `https://github.com/acme/api/security/secret-scanning/${number}`,
  ...over,
})

beforeEach(() => orgSecretAlertsMock.mockReset())
afterEach(cleanup)

it("lists the open secrets oldest first, each linking to its GitHub alert", async () => {
  orgSecretAlertsMock.mockResolvedValue({
    org: "acme",
    alerts: [alert(1), alert(2, { age_days: 1 })],
    total: 2,
    unsynced_repos: [],
  })
  renderCard()

  const links = await screen.findAllByRole("link")
  expect(links.map((l) => l.getAttribute("href"))).toEqual([
    "https://github.com/acme/api/security/secret-scanning/1",
    "https://github.com/acme/api/security/secret-scanning/2",
  ])
  expect(screen.getByText(/30 days old/)).toBeInTheDocument()
  expect(screen.getByText(/1 day old/)).toBeInTheDocument()
  expect(screen.getByText("2 open")).toBeInTheDocument()
  expect(orgSecretAlertsMock).toHaveBeenCalledWith("acme")
})

it("falls back to the raw secret type when GitHub sent no display name", async () => {
  orgSecretAlertsMock.mockResolvedValue({
    org: "acme",
    alerts: [alert(3, { secret_type: "github_pat", secret_type_display: "" })],
    total: 1,
    unsynced_repos: [],
  })
  renderCard()

  expect(await screen.findByText("github_pat")).toBeInTheDocument()
})

it("says there are none in the synced repositories", async () => {
  orgSecretAlertsMock.mockResolvedValue({ org: "acme", alerts: [], total: 0, unsynced_repos: [] })
  renderCard()

  expect(await screen.findByText("No open secret-scanning alerts in the synced repositories.")).toBeInTheDocument()
})

it("names the repos whose alerts were not read in full", async () => {
  orgSecretAlertsMock.mockResolvedValue({ org: "acme", alerts: [], total: 0, unsynced_repos: ["acme/web", "acme/api"] })
  renderCard()

  expect(await screen.findByText(/Not read in full yet: acme\/web, acme\/api/)).toBeInTheDocument()
  expect(screen.getByText(/unknown, not clean/)).toBeInTheDocument()
})

it("says how many open alerts the page leaves out", async () => {
  orgSecretAlertsMock.mockResolvedValue({ org: "acme", alerts: [alert(1), alert(2)], total: 5, unsynced_repos: [] })
  renderCard()

  expect(await screen.findByText("Showing the oldest 2 of 5 open alerts.")).toBeInTheDocument()
})

it("shows the failure with a retry", async () => {
  orgSecretAlertsMock
    .mockRejectedValueOnce(new Error("Only organization admins can see secret scanning alerts"))
    .mockResolvedValueOnce({ org: "acme", alerts: [alert(7)], total: 1, unsynced_repos: [] })
  renderCard()

  expect(await screen.findByText(/Only organization admins/)).toBeInTheDocument()
  fireEvent.click(screen.getByRole("button", { name: /retry/i }))
  expect(await screen.findByRole("link")).toHaveAttribute(
    "href",
    "https://github.com/acme/api/security/secret-scanning/7",
  )
})
