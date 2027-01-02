import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, expect, it, vi } from "vitest"
import { AdminOrganizationsCard } from "@/components/admin-organizations-card"

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

function showCard() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AdminOrganizationsCard />
    </QueryClientProvider>,
  )
  expect(fetch).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole("button", { name: "Show organizations" }))
  expect(screen.getByRole("status")).toHaveTextContent("Loading organizations")
}

it("loads on demand and distinguishes role counts, admin availability and missing activity", async () => {
  const scan = "2026-05-02T12:00:00Z"
  const webhook = "2026-05-03T12:00:00Z"
  const rows = [
    { login: "alpha", admin_count: 1, member_count: 4, has_enabled_admin: false, has_installation: true, last_scan_at: scan, last_webhook_at: webhook },
    { login: "beta", admin_count: 2, member_count: 0, has_enabled_admin: true, has_installation: false, last_scan_at: null, last_webhook_at: null },
  ]
  const request = vi.fn().mockResolvedValue(new Response(JSON.stringify(rows)))
  vi.stubGlobal("fetch", request)
  showCard()
  const [alpha, beta] = await screen.findAllByRole("listitem")
  expect(request.mock.calls[0][0]).toMatch(/\/admin\/organizations$/)
  expect(request.mock.calls[0][1]?.method ?? "GET").toBe("GET")
  expect(alpha).toHaveTextContent("alpha")
  expect(alpha).toHaveTextContent("No enabled admin")
  expect(alpha).toHaveTextContent("Installed")
  expect(within(alpha).getByText("1")).toBeInTheDocument()
  expect(within(alpha).getByText("4")).toBeInTheDocument()
  expect(Array.from(alpha.querySelectorAll("time"), (t) => t.dateTime)).toEqual([scan, webhook])
  expect(beta).not.toHaveTextContent("No enabled admin")
  expect(beta).toHaveTextContent("No installation")
  expect(within(beta).getAllByText("None recorded")).toHaveLength(2)
  fireEvent.click(screen.getByRole("button", { name: "Hide organizations" }))
  expect(screen.queryByText("alpha")).not.toBeInTheDocument()
})

it("retries a failed request and shows an empty inventory only after a successful response", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response("{}", { status: 403 })).mockResolvedValueOnce(new Response("[]")))
  showCard()
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load organizations")
  fireEvent.click(screen.getByRole("button", { name: "Retry" }))
  expect(await screen.findByText("No organizations are connected.")).toBeInTheDocument()
})
