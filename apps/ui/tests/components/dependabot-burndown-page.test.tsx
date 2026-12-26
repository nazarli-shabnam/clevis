import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const burndownMock = vi.fn()
const downloadMock = vi.fn()
// What Next's useSearchParams would report: the router's view of the URL, which lags replaceState.
let routerSearch = ""

vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(routerSearch) }))

vi.mock("@/lib/api/client", () => ({
  api: { security: { dependabotBurndown: (...a: unknown[]) => burndownMock(...a) } },
}))
vi.mock("@/lib/download", () => ({ downloadTextFile: (...a: unknown[]) => downloadMock(...a) }))
vi.mock("@/components/charts/area-time-chart", () => ({
  AreaTimeChart: ({ data }: { data: unknown[] }) => <div data-testid="chart">{data.length} points</div>,
}))

import DependabotBurndownPage from "@/app/security/burndown/page"
import type { DependabotBurndown } from "@/lib/api/types"

const DATA: DependabotBurndown = {
  window_days: 30,
  forecast_days: 7,
  severities: [
    { severity: "critical", open: 3, median_age_days: 4, oldest_age_days: 10, sla_days: 7, breaches: 1, at_risk: 2, fixed_count: 1, mttr_days: 12.5 },
    { severity: "high", open: 1, median_age_days: 20, oldest_age_days: 20, sla_days: 30, breaches: 0, at_risk: 0, fixed_count: 0, mttr_days: null },
    { severity: "medium", open: 0, median_age_days: null, oldest_age_days: null, sla_days: null, breaches: 0, at_risk: 0, fixed_count: 0, mttr_days: null },
    { severity: "low", open: 2, median_age_days: 90, oldest_age_days: 120, sla_days: null, breaches: 0, at_risk: 0, fixed_count: 0, mttr_days: null },
  ],
  repos: [
    { repo: "acme/api", open: { critical: 3, high: 1, medium: 0, low: 0 }, breaches: 1, oldest_age_days: 10, oldest_alert_number: 42, oldest_alert_kind: "dependabot" },
  ],
  repos_total: 1,
  trend: [
    { date: "2026-10-03", critical: 2, high: 1, medium: 0, low: 0 },
    { date: "2026-10-04", critical: 3, high: 1, medium: 0, low: 2 },
  ],
}

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <DependabotBurndownPage />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  burndownMock.mockReset()
  downloadMock.mockReset()
  routerSearch = ""
  localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" }))
})
afterEach(() => {
  cleanup()
  localStorage.clear()
  window.history.replaceState(null, "", "/")
})

describe("DependabotBurndownPage", () => {
  it("keeps the ?org= of a shared link, which ScopeDeepLink still has to read (#2202)", async () => {
    window.history.replaceState(null, "", "/security/burndown?org=acme&kind=all")
    burndownMock.mockResolvedValue(DATA)
    renderPage()

    await waitFor(() => expect(burndownMock).toHaveBeenCalledWith("acme", 30, "all"))
    fireEvent.change(screen.getByLabelText(/window/i), { target: { value: "60" } })
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("days")).toBe("60"))
    expect(new URLSearchParams(window.location.search).get("org")).toBe("acme")
  })

  it("keeps wide severity columns scrollable and lets repository details wrap", async () => {
    const repo = "acme/" + "long-repository-name".repeat(4)
    burndownMock.mockResolvedValue({ ...DATA, repos: [{ ...DATA.repos[0], repo }] })
    renderPage()

    expect((await screen.findByRole("table")).parentElement).toHaveClass("overflow-x-auto")
    const name = screen.getByRole("link", { name: repo })
    expect(name).toHaveClass("break-all")
    expect(name.closest("li")).toHaveClass("flex-wrap")
    expect(screen.getByText(/3 critical · 1 high/)).not.toHaveClass("whitespace-nowrap")
  })

  it("shows severity stats, SLA breaches, the trend and a link to the oldest alert", async () => {
    burndownMock.mockResolvedValue(DATA)
    renderPage()

    await waitFor(() => expect(screen.getByText("1 SLA breach")).toBeInTheDocument())
    expect(burndownMock).toHaveBeenCalledWith("acme", 30, "dependabot")
    expect(screen.getByTestId("chart")).toHaveTextContent("2 points")
    expect(screen.getByRole("link", { name: "acme/api" })).toHaveAttribute("href", "/repos/acme~api?tab=security")
    expect(screen.getByRole("link", { name: "Open the oldest alert of acme/api on GitHub" })).toHaveAttribute(
      "href",
      expect.stringContaining("/acme/api/security/dependabot/42"),
    )
    expect(screen.getByText(/1 breaching SLA/)).toBeInTheDocument()
  })

  it("shows the mean time to fix and the alerts about to breach (#1288)", async () => {
    burndownMock.mockResolvedValue(DATA)
    renderPage()
    expect(await screen.findByText("Breach within 7d")).toBeInTheDocument()
    expect(screen.getByText("12.5d")).toBeInTheDocument()
    expect(screen.getByTitle("1 fixed")).toBeInTheDocument()
  })

  it("keeps the breach and forecast counts when the kinds' windows differ, and dashes only severities nothing measures", async () => {
    // "Both" kinds with different critical windows has no single SLA to show (sla_days null), yet the API still judged
    // each alert against its own kind's window.
    const severities = DATA.severities.map((s) => (s.severity === "critical" ? { ...s, sla_days: null, breaches: 2, at_risk: 1 } : s))
    burndownMock.mockResolvedValue({ ...DATA, severities })
    renderPage()
    const row = (await screen.findByText("critical")).closest("tr") as HTMLElement
    const cells = Array.from(row.querySelectorAll("td")).map((td) => td.textContent)
    expect(cells.slice(4, 7)).toEqual(["—", "2", "1"])
    const low = screen.getByText("low").closest("tr") as HTMLElement
    expect(Array.from(low.querySelectorAll("td")).map((td) => td.textContent).slice(4, 7)).toEqual(["—", "—", "—"])
  })

  it("says how many repositories the table leaves out", async () => {
    burndownMock.mockResolvedValue({ ...DATA, repos_total: 80 })
    renderPage()
    expect(await screen.findByText(/The 1 repositories with the most breaches were returned, of 80/)).toBeInTheDocument()
  })

  it("shows an empty state when there are no open alerts", async () => {
    burndownMock.mockResolvedValue({ ...DATA, repos: [] })
    renderPage()

    expect(await screen.findByText("No open Dependabot alerts.")).toBeInTheDocument()
  })

  it("shows the error and does not fetch without an org scope", async () => {
    burndownMock.mockRejectedValue(new Error("Forbidden"))
    renderPage()
    expect(await screen.findByText("Forbidden")).toBeInTheDocument()

    cleanup()
    burndownMock.mockClear()
    localStorage.setItem("active_scope", JSON.stringify({ kind: "personal", login: "me" }))
    renderPage()
    expect(screen.getByText(/Select an organization/)).toBeInTheDocument()
    expect(burndownMock).not.toHaveBeenCalled()
  })

  it("retries a failed load", async () => {
    burndownMock.mockRejectedValueOnce(new Error("Forbidden")).mockResolvedValue(DATA)
    renderPage()

    fireEvent.click(await screen.findByRole("button", { name: "Retry" }))

    expect(await screen.findByText("1 SLA breach")).toBeInTheDocument()
  })

  it("pluralises the breach count", async () => {
    burndownMock.mockResolvedValue({
      ...DATA,
      severities: DATA.severities.map((s) => ({ ...s, breaches: 0 })),
    })
    renderPage()

    expect(await screen.findByText("0 SLA breaches")).toBeInTheDocument()
  })

  it("refetches for the chosen window and keeps it in the URL", async () => {
    burndownMock.mockResolvedValue(DATA)
    renderPage()
    await screen.findByText("1 SLA breach")

    fireEvent.change(screen.getByLabelText("Window"), { target: { value: "90" } })

    await waitFor(() => expect(burndownMock).toHaveBeenLastCalledWith("acme", 90, "dependabot"))
    expect(window.location.search).toBe("?days=90")
  })

  it("switches to code scanning alerts and keeps the kind in the URL", async () => {
    burndownMock.mockResolvedValue(DATA)
    renderPage()
    await screen.findByText("1 SLA breach")

    fireEvent.change(screen.getByLabelText("Alerts"), { target: { value: "code_scanning" } })

    await waitFor(() => expect(burndownMock).toHaveBeenLastCalledWith("acme", 30, "code_scanning"))
    expect(window.location.search).toBe("?kind=code_scanning")
    expect(await screen.findByRole("heading", { name: "Code scanning burn-down" })).toBeInTheDocument()
  })

  it("links the oldest alert to the page of its own kind, not always Dependabot", async () => {
    burndownMock.mockResolvedValue({
      ...DATA,
      repos: [{ ...DATA.repos[0], oldest_alert_number: 9, oldest_alert_kind: "code_scanning" }],
    })
    renderPage()
    const link = await screen.findByRole("link", { name: "Open the oldest alert of acme/api on GitHub" })
    expect(link.getAttribute("href")).toMatch(/\/acme\/api\/security\/code-scanning\/9$/)
  })

  it("restores the view from the URL and narrows to a deep-linked repo", async () => {
    window.history.replaceState(null, "", "/security/burndown?days=60&repo=acme%2Fweb")
    burndownMock.mockResolvedValue({
      ...DATA,
      repos: [
        ...DATA.repos,
        { repo: "acme/web", open: { critical: 0, high: 2 }, breaches: 0, oldest_age_days: 5, oldest_alert_number: 7, oldest_alert_kind: "dependabot" },
      ],
    })
    renderPage()

    expect(await screen.findByRole("link", { name: "acme/web" })).toBeInTheDocument()
    expect(burndownMock).toHaveBeenCalledWith("acme", 60, "dependabot")
    expect(screen.queryByRole("link", { name: "acme/api" })).not.toBeInTheDocument()

    fireEvent.click(screen.getByTitle("Show all repositories"))
    expect(await screen.findByRole("link", { name: "acme/api" })).toBeInTheDocument()
  })

  it("applies a notification deep link when the page is already open (#1237)", async () => {
    burndownMock.mockResolvedValue({
      ...DATA,
      repos: [
        ...DATA.repos,
        { repo: "acme/web", open: { critical: 0, high: 1, medium: 0, low: 0 }, breaches: 0, oldest_age_days: 3, oldest_alert_number: 7, oldest_alert_kind: "dependabot" },
      ],
    })
    const { rerender } = renderPage()
    expect(await screen.findByRole("link", { name: "acme/web" })).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "acme/api" })).toBeInTheDocument()

    // The bell navigates to ?repo=... while this page stays mounted: only the router's search params change.
    window.history.replaceState(null, "", "/security/burndown?repo=acme%2Fapi")
    routerSearch = "repo=acme%2Fapi"
    rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <DependabotBurndownPage />
      </QueryClientProvider>,
    )

    await waitFor(() => expect(screen.queryByRole("link", { name: "acme/web" })).not.toBeInTheDocument())
    expect(screen.getByRole("link", { name: "acme/api" })).toBeInTheDocument()
  })

  it("filters by severity and sorts from the controls, and says when nothing matches", async () => {
    burndownMock.mockResolvedValue({
      ...DATA,
      repos: [
        ...DATA.repos,
        { repo: "acme/web", open: { critical: 0, high: 2 }, breaches: 0, oldest_age_days: 50, oldest_alert_number: 7, oldest_alert_kind: "dependabot" },
        { repo: "weird", open: { critical: 0, high: 1 }, breaches: 0, oldest_age_days: 1, oldest_alert_number: 8, oldest_alert_kind: "dependabot" },
      ],
    })
    renderPage()
    await screen.findByRole("link", { name: "acme/api" })
    // A repo name that isn't owner/name has no in-app page, so it renders as plain text.
    expect(screen.queryByRole("link", { name: "weird" })).not.toBeInTheDocument()
    expect(screen.getByText("weird")).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText("Sort"), { target: { value: "breaches" } })
    await waitFor(() => expect(window.location.search).toContain("sort=breaches"))

    fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "critical" } })
    await waitFor(() => expect(screen.queryByRole("link", { name: "acme/web" })).not.toBeInTheDocument())
    expect(screen.getByRole("link", { name: "acme/api" })).toBeInTheDocument()
    expect(window.location.search).toContain("severity=critical")
  })

  it("explains an empty result caused by the filters", async () => {
    burndownMock.mockResolvedValue({
      ...DATA,
      repos: [{ repo: "acme/web", open: { critical: 0, high: 2 }, breaches: 0, oldest_age_days: 5, oldest_alert_number: 7, oldest_alert_kind: "dependabot" }],
    })
    renderPage()
    await screen.findByRole("link", { name: "acme/web" })

    fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "critical" } })

    expect(await screen.findByText("No repositories match these filters.")).toBeInTheDocument()
  })

  it("downloads the repositories as currently filtered and sorted as a CSV (#1170)", async () => {
    burndownMock.mockResolvedValue({
      ...DATA,
      repos: [
        { repo: "acme/api", open: { critical: 3, high: 1 }, breaches: 1, oldest_age_days: 10, oldest_alert_number: 42, oldest_alert_kind: "dependabot" },
        { repo: "acme/web", open: { critical: 0, high: 2 }, breaches: 0, oldest_age_days: 25, oldest_alert_number: 7, oldest_alert_kind: "dependabot" },
      ],
    })
    renderPage()

    fireEvent.click(await screen.findByRole("button", { name: "Download CSV" }))
    const [name, csv, mime] = downloadMock.mock.calls[0]
    expect(name).toMatch(/^clevis-dependabot-burndown-acme-30d-\d{4}-\d{2}-\d{2}\.csv$/)
    expect(mime).toBe("text/csv")
    expect(csv.split(/\r?\n/)).toEqual([
      "repository,open_critical,open_high,sla_breaches,oldest_age_days,oldest_alert_number",
      "acme/web,0,2,0,25,7",
      "acme/api,3,1,1,10,42",
    ])

    // Narrowing to critical drops the repo with none, and the export follows the view.
    fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "critical" } })
    fireEvent.click(screen.getByRole("button", { name: "Download CSV" }))
    expect(downloadMock.mock.calls[1][1].split(/\r?\n/).slice(1)).toEqual(["acme/api,3,1,1,10,42"])
  })

  it("offers no download when there is nothing to export", async () => {
    burndownMock.mockResolvedValue({ ...DATA, repos: [] })
    renderPage()

    await screen.findByText("No open Dependabot alerts.")
    expect(screen.queryByRole("button", { name: "Download CSV" })).not.toBeInTheDocument()
  })
})
