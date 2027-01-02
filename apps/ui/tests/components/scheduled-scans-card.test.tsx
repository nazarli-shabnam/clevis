import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const getMock = vi.fn()
const setMock = vi.fn()
const changesMock = vi.fn()
const statusMock = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: {
    orgs: {
      scheduledScans: (...a: unknown[]) => getMock(...a),
      scheduledScanStatus: (...a: unknown[]) => statusMock(...a),
      setScheduledScans: (...a: unknown[]) => setMock(...a),
    },
    analytics: { changes: (...a: unknown[]) => changesMock(...a) },
  },
}))

import { ScheduledScansCard } from "@/components/scheduled-scans-card"
import { ScanChangesCard } from "@/components/scan-changes-card"

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>)
}

beforeEach(() => {
  getMock.mockReset()
  setMock.mockReset()
  changesMock.mockReset()
  statusMock.mockReset()
  statusMock.mockResolvedValue({ state: "off", cadence: null, last_scan_at: null, last_failure_at: null, last_failure_reason: null, next_due_at: null })
})
afterEach(cleanup)

describe("ScheduledScansCard", () => {
  it("shows the instance cadence and whether the org is scanned", async () => {
    getMock.mockResolvedValue({ enabled: null, effective: false, cadence: null, instance_cadence: "off" })
    wrap(<ScheduledScansCard orgLogin="acme" />)
    expect(await screen.findByRole("option", { name: "Follow the instance setting (off)" })).toBeInTheDocument()
    expect(screen.getByLabelText(/Scan this organization automatically/)).toHaveValue("follow")
    expect(screen.getByText(/Not scanned automatically/)).toBeInTheDocument()
  })

  it("saves 'always' as true, 'never' as false and 'follow' as null", async () => {
    getMock.mockResolvedValue({ enabled: null, effective: false, cadence: null, instance_cadence: "off" })
    setMock.mockResolvedValue({ enabled: true, effective: true, cadence: "weekly", instance_cadence: "off" })
    wrap(<ScheduledScansCard orgLogin="acme" />)
    const select = await screen.findByLabelText(/Scan this organization automatically/)

    fireEvent.change(select, { target: { value: "on" } })
    await waitFor(() => expect(setMock).toHaveBeenCalledWith("acme", true))
    await waitFor(() => expect(screen.getByText(/Re-scanned weekly/)).toBeInTheDocument())

    setMock.mockResolvedValue({ enabled: false, effective: false, cadence: null, instance_cadence: "off" })
    fireEvent.change(select, { target: { value: "off" } })
    await waitFor(() => expect(setMock).toHaveBeenLastCalledWith("acme", false))

    fireEvent.change(select, { target: { value: "follow" } })
    await waitFor(() => expect(setMock).toHaveBeenLastCalledWith("acme", null))
  })

  it("shows a retry instead of controls when settings fail to load, and Retry refetches", async () => {
    getMock.mockRejectedValue(new Error("forbidden"))
    wrap(<ScheduledScansCard orgLogin="acme" />)
    await waitFor(() => expect(screen.getByText(/Couldn't load the scheduled-scan settings: forbidden/)).toBeInTheDocument())
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument()
    getMock.mockResolvedValue({ enabled: null, effective: false, cadence: null, instance_cadence: "off" })
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    await waitFor(() => expect(screen.getByLabelText(/Scan this organization automatically/)).toBeInTheDocument())
  })

  it("shows a generic message when the settings failure is not an Error", async () => {
    getMock.mockRejectedValue("nope")
    wrap(<ScheduledScansCard orgLogin="acme" />)
    await waitFor(() => expect(screen.getByText(/unknown error/)).toBeInTheDocument())
  })

  it("shows the error when saving the choice fails", async () => {
    getMock.mockResolvedValue({ enabled: null, effective: false, cadence: null, instance_cadence: "off" })
    setMock.mockRejectedValue(new Error("not an admin"))
    wrap(<ScheduledScansCard orgLogin="acme" />)
    fireEvent.change(await screen.findByLabelText(/Scan this organization automatically/), { target: { value: "on" } })
    expect(await screen.findByRole("alert")).toHaveTextContent("not an admin")
  })
})

const changes = (over: Record<string, unknown> = {}) => ({
  org: "acme",
  has_previous: true,
  previous_scanned_at: "2026-01-01T00:00:00Z",
  scanned_at: "2026-01-02T00:00:00Z",
  previous_score: 80,
  score: 60,
  comparable: true,
  changes: [
    { id: "a", title: "Branch protection", severity: "high", change: "newly_failing", previous_status: "pass", status: "fail", repos: ["api", "web", "r3", "r4", "r5", "r6", "r7"] },
    { id: "b", title: "Secret scanning", severity: "medium", change: "newly_passing", previous_status: "fail", status: "pass", repos: [] },
  ],
  ...over,
})

describe("ScanChangesCard", () => {
  it("lists what changed with the score move and the affected repos, capped", async () => {
    changesMock.mockResolvedValue(changes())
    wrap(<ScanChangesCard org="acme" />)
    expect(await screen.findByText("Branch protection")).toBeInTheDocument()
    expect(screen.getByText("80 → 60")).toBeInTheDocument()
    expect(screen.getByText("api, web, r3, r4, r5 and 2 more")).toBeInTheDocument()
    expect(screen.getByText("Now failing")).toBeInTheDocument()
    expect(screen.getByText("Fixed")).toBeInTheDocument()
  })

  it("warns when the two scans are not comparable", async () => {
    changesMock.mockResolvedValue(changes({ comparable: false }))
    wrap(<ScanChangesCard org="acme" />)
    expect(await screen.findByText("80 → 60 (not comparable)")).toBeInTheDocument()
    expect(screen.getByText(/may not reflect a real change/)).toBeInTheDocument()
  })

  it("says so when nothing changed, and when there is no earlier scan", async () => {
    changesMock.mockResolvedValue(changes({ changes: [] }))
    const { unmount } = wrap(<ScanChangesCard org="acme" />)
    expect(await screen.findByText("No check changed status.")).toBeInTheDocument()
    unmount()

    changesMock.mockResolvedValue({ org: "acme", has_previous: false, scanned_at: "2026-01-02T00:00:00Z", score: 90, changes: [], comparable: true })
    wrap(<ScanChangesCard org="acme" />)
    expect(await screen.findByText(/Only one scan so far/)).toBeInTheDocument()
  })

  it("shows an error with retry when the comparison fails, and Retry refetches", async () => {
    changesMock.mockRejectedValue(new Error("boom"))
    wrap(<ScanChangesCard org="acme" />)
    await waitFor(() => expect(screen.getByText("boom")).toBeInTheDocument())
    changesMock.mockResolvedValue(changes())
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    await waitFor(() => expect(screen.getByText("Branch protection")).toBeInTheDocument())
  })

  it("falls back to generic wording for a non-Error rejection and for missing timestamps", async () => {
    changesMock.mockRejectedValue("nope")
    const { unmount } = wrap(<ScanChangesCard org="acme" />)
    expect(await screen.findByText("Failed to load scan changes.")).toBeInTheDocument()
    unmount()

    changesMock.mockResolvedValue(changes({ scanned_at: null, previous_scanned_at: null, changes: [
      { id: "c", title: "Code scanning", severity: "medium", change: "still_failing", previous_status: "fail", status: "fail", repos: ["only-one", "two"] },
    ] }))
    wrap(<ScanChangesCard org="acme" />)
    expect(await screen.findByText("only-one, two")).toBeInTheDocument()
    expect(screen.getByText("Still failing")).toBeInTheDocument()
    expect(screen.getByText(/compared with the one before/)).toBeInTheDocument()
  })

  it("says there are no scans at all when none exist", async () => {
    changesMock.mockResolvedValue({ org: "acme", has_previous: false, scanned_at: null, score: null, changes: [], comparable: true })
    wrap(<ScanChangesCard org="acme" />)
    expect(await screen.findByText("No scans yet.")).toBeInTheDocument()
  })
})


describe("scheduled scan status", () => {
  const settings = { enabled: true, effective: true, cadence: "daily", instance_cadence: "off" }

  it("explains a failed scan and when it retries", async () => {
    getMock.mockResolvedValue(settings)
    statusMock.mockResolvedValue({
      state: "retrying", cadence: "daily", last_scan_at: null, last_failure_at: "2026-12-01T10:00:00Z",
      last_failure_reason: "GitHub said no", next_due_at: "2026-12-01T16:00:00Z",
    })
    wrap(<ScheduledScansCard orgLogin="acme" />)
    expect(await screen.findByTestId("scan-status")).toHaveTextContent(/failed \(GitHub said no\)\. It will be retried after/)
  })

  it("explains that a missing or suspended installation pauses scans", async () => {
    getMock.mockResolvedValue(settings)
    statusMock.mockResolvedValue({
      state: "no_installation", cadence: "daily", last_scan_at: null, last_failure_at: null, last_failure_reason: null, next_due_at: null,
    })
    wrap(<ScheduledScansCard orgLogin="acme" />)
    const status = await screen.findByTestId("scan-status")
    expect(status).toHaveTextContent(/active GitHub App installation/)
    expect(status).toHaveTextContent(/suspended/)
  })

  it("covers the idle, running and due states and a failed attempt that is not being retried", async () => {
    const base = { cadence: "daily", last_scan_at: "2026-12-01T09:00:00Z", last_failure_at: null, last_failure_reason: null, next_due_at: "2026-12-02T09:00:00Z" }
    getMock.mockResolvedValue(settings)

    statusMock.mockResolvedValue({ ...base, state: "off" })
    const first = wrap(<ScheduledScansCard orgLogin="acme" />)
    expect(await screen.findByTestId("scan-status")).toHaveTextContent("Not scheduled.")
    first.unmount()

    statusMock.mockResolvedValue({ ...base, state: "running" })
    const second = wrap(<ScheduledScansCard orgLogin="acme" />)
    expect(await screen.findByTestId("scan-status")).toHaveTextContent("A scheduled scan is running now.")
    second.unmount()

    statusMock.mockResolvedValue({ ...base, state: "due", last_failure_at: "2026-11-30T09:00:00Z", last_failure_reason: "boom" })
    wrap(<ScheduledScansCard orgLogin="acme" />)
    const text = await screen.findByTestId("scan-status")
    expect(text).toHaveTextContent(/Next scan is due/)
    expect(text).toHaveTextContent(/Last failed attempt: .* \(boom\)\./)
  })

  it("shows a status error with a Retry that refetches, while the settings stay usable", async () => {
    getMock.mockResolvedValue(settings)
    statusMock.mockRejectedValueOnce(new Error("status down"))
    wrap(<ScheduledScansCard orgLogin="acme" />)
    expect(await screen.findByText(/Couldn't load the scan status: status down/)).toBeInTheDocument()
    expect(screen.getByLabelText(/Scan this organization automatically/)).toBeInTheDocument()
    statusMock.mockResolvedValue({ state: "running", cadence: "daily", last_scan_at: null, last_failure_at: null, last_failure_reason: null, next_due_at: null })
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByTestId("scan-status")).toHaveTextContent("running now")
  })

  it("says 'never' for a missing date and refetches the status after a change", async () => {
    getMock.mockResolvedValue(settings)
    setMock.mockResolvedValue({ ...settings, enabled: false })
    statusMock.mockResolvedValue({ state: "due", cadence: "daily", last_scan_at: null, last_failure_at: null, last_failure_reason: null, next_due_at: null })
    wrap(<ScheduledScansCard orgLogin="acme" />)
    expect(await screen.findByTestId("scan-status")).toHaveTextContent("Next scan is due never. Last scan: never.")
    fireEvent.change(await screen.findByLabelText(/Scan this organization automatically/), { target: { value: "off" } })
    await waitFor(() => expect(statusMock).toHaveBeenCalledTimes(2))
  })
})
