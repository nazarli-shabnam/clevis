import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

// One saved setting, as the server holds it, behind the two cards that write it (#2078).
const { server, setRepo } = vi.hoisted(() => {
  const server = { enabled: false, mode: "approve_only", merge_method: "squash", blocked_packages: [] as string[] }
  return {
    server,
    setRepo: vi.fn(async (_org: string, _owner: string, _repo: string, body: Partial<typeof server>) => {
      Object.assign(server, body)
      return { ...server }
    }),
  }
})

vi.mock("@/lib/api/client", () => {
  const off = { enabled: null, effective: false, cadence: "off", instance_cadence: "off" }
  const none = { pr_nudges: [], dependabot_triage: [], stale_cache_clear: [] }
  return {
    api: {
      orgs: {
        automationSchedules: async () => ({
          pr_nudges: off,
          dependabot_triage: off,
          stale_cache_clear: off,
          pr_nudge_repos: [],
          triage_repos: server.enabled ? ["acme/api"] : [],
          stale_cache_repos: {},
          patterns: none,
          excluded_repos: none,
          stale_cache_patterns: {},
        }),
      },
      dependabotTriage: { getRepo: async () => ({ ...server }), setRepo, run: vi.fn() },
    },
  }
})

import { AutomationSchedulesCard } from "@/components/automation-schedules-card"
import { DependabotTriageCard } from "@/components/automation/dependabot-triage-card"

const KEY = ["dependabotTriage.setting"]
let qc: QueryClient

function show(card: React.ReactNode) {
  return render(<QueryClientProvider client={qc}>{card}</QueryClientProvider>)
}
const showTriage = () => show(<DependabotTriageCard org="acme" owner="acme" repo="api" token="" />)
const enabledBox = () => screen.findByLabelText(/Enabled for api/)
const refetch = () => act(() => qc.invalidateQueries({ queryKey: KEY }))

describe("the saved Dependabot triage setting across cards", () => {
  beforeEach(() => {
    Object.assign(server, { enabled: false, mode: "approve_only", merge_method: "squash", blocked_packages: [] })
    setRepo.mockClear()
    // The app's own staleTime (query-provider.tsx): without an invalidation a second visit does not refetch.
    qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 }, mutations: { retry: false } } })
  })
  afterEach(cleanup)

  it("shows a repository opted in on the org settings page as enabled, and Save keeps it enabled", async () => {
    const first = showTriage()
    expect(await enabledBox()).not.toBeChecked()
    first.unmount()

    const settings = show(<AutomationSchedulesCard orgLogin="acme" />)
    fireEvent.change(await screen.findByLabelText("Repository to triage"), { target: { value: "api" } })
    fireEvent.click(screen.getByRole("button", { name: "Add triage repository" }))
    expect(await screen.findByRole("button", { name: "Stop triaging acme/api" })).toBeInTheDocument()
    settings.unmount()

    showTriage()
    await waitFor(async () => expect(await enabledBox()).toBeChecked())
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }))
    await screen.findByText("Settings saved.")
    expect(setRepo).toHaveBeenLastCalledWith("acme", "acme", "api", expect.objectContaining({ enabled: true }))
  })

  it("never overwrites an edited form with a refetch", async () => {
    showTriage()
    fireEvent.change(await screen.findByLabelText(/Blocked packages/), { target: { value: "react, " } })
    Object.assign(server, { enabled: true, mode: "approve_and_merge" })
    await refetch()

    // The refetch arrived: the form now differs from the saved setting in more than the edit.
    await waitFor(() => expect(qc.getQueryData([...KEY, "acme", "acme", "api"])).toMatchObject({ enabled: true }))
    expect(screen.getByLabelText(/Blocked packages/)).toHaveValue("react, ")
    expect(await enabledBox()).not.toBeChecked()
    expect(screen.getByLabelText("Mode")).toHaveValue("approve_only")
    expect(screen.getByRole("button", { name: "Save settings first" })).toBeDisabled()
  })

  it("follows the server again once the edit is saved", async () => {
    showTriage()
    fireEvent.click(await enabledBox())
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }))
    await screen.findByText("Settings saved.")
    await waitFor(() => expect(screen.getByRole("button", { name: "Approve eligible PRs" })).toBeEnabled())

    server.enabled = false
    await refetch()
    await waitFor(async () => expect(await enabledBox()).not.toBeChecked())
  })

  it("keeps an edit made while a save is still running, also one back to the earlier value", async () => {
    showTriage()
    fireEvent.click(await enabledBox())
    let finish!: () => void
    setRepo.mockImplementationOnce(async (_org, _owner, _repo, body) => {
      await new Promise<void>((resolve) => { finish = resolve })
      Object.assign(server, body)
      return { ...server }
    })
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }))
    await waitFor(() => expect(setRepo).toHaveBeenCalled())
    fireEvent.click(await enabledBox())
    await act(async () => finish())

    await screen.findByText("Settings saved.")
    await waitFor(() => expect(qc.getQueryData([...KEY, "acme", "acme", "api"])).toMatchObject({ enabled: true }))
    expect(await enabledBox()).not.toBeChecked()
    expect(screen.getByRole("button", { name: "Save settings first" })).toBeDisabled()
  })

  it("follows the server after a save that changed only the spelling of the blocked packages", async () => {
    server.blocked_packages = ["react"]
    showTriage()
    fireEvent.change(await screen.findByLabelText(/Blocked packages/), { target: { value: "REACT, " } })
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }))
    await screen.findByText("Settings saved.")

    server.enabled = true
    await refetch()
    await waitFor(async () => expect(await enabledBox()).toBeChecked())
  })
})
