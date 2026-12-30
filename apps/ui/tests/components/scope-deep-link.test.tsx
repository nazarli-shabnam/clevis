import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const minesMock = vi.fn()
const setScopeMock = vi.fn()
let search = ""
let scope: { kind: "org" | "personal"; login: string } | null = null

vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(search) }))
vi.mock("@/lib/active-scope", () => ({
  useActiveScope: () => ({ scope }),
  setActiveScope: (...a: unknown[]) => setScopeMock(...a),
}))
vi.mock("@/lib/api/client", () => ({ api: { orgs: { mine: (...a: unknown[]) => minesMock(...a) } } }))

import { OrgScopePrompt, ScopeDeepLink } from "@/components/scope-deep-link"

function renderWith(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>)
}

beforeEach(() => {
  minesMock.mockReset()
  setScopeMock.mockReset()
  search = ""
  scope = { kind: "org", login: "alpha" }
  minesMock.mockResolvedValue([
    { org_login: "alpha", role: "admin" },
    { org_login: "Beta", role: "member" },
  ])
})
afterEach(cleanup)

describe("ScopeDeepLink (#1520)", () => {
  it("switches to the org named in ?org= when the caller belongs to it, using its stored casing", async () => {
    search = "org=beta"
    renderWith(<ScopeDeepLink />)
    await waitFor(() => expect(setScopeMock).toHaveBeenCalledWith({ kind: "org", login: "Beta" }))
    expect(setScopeMock).toHaveBeenCalledTimes(1)
  })

  it("ignores an org the caller does not belong to", async () => {
    search = "org=stranger"
    renderWith(<ScopeDeepLink />)
    await waitFor(() => expect(minesMock).toHaveBeenCalled())
    await new Promise((r) => setTimeout(r, 20))
    expect(setScopeMock).not.toHaveBeenCalled()
  })

  it("does nothing without the parameter, or when that org is already active", async () => {
    renderWith(<ScopeDeepLink />)
    expect(minesMock).not.toHaveBeenCalled()
    cleanup()
    search = "org=ALPHA"
    renderWith(<ScopeDeepLink />)
    await waitFor(() => expect(minesMock).toHaveBeenCalled())
    await new Promise((r) => setTimeout(r, 20))
    expect(setScopeMock).not.toHaveBeenCalled()
  })

  it("rewrites a kept ?org= once the scope changes, so a copied link names the org on screen (#2202)", () => {
    window.history.replaceState(null, "", "/security/burndown?org=alpha&kind=all")
    const qc = new QueryClient()
    const ui = () => (
      <QueryClientProvider client={qc}>
        <ScopeDeepLink />
      </QueryClientProvider>
    )
    const view = render(ui())
    scope = { kind: "org", login: "Beta" }
    view.rerender(ui())
    expect(window.location.search).toBe("?org=Beta&kind=all")
    scope = { kind: "personal", login: "octocat" }
    view.rerender(ui())
    expect(window.location.search).toBe("?kind=all")
  })
})

describe("OrgScopePrompt (#1520)", () => {
  it("offers the switch when the repo's org is not the active scope", async () => {
    renderWith(<OrgScopePrompt owner="beta" />)
    fireEvent.click(await screen.findByRole("button", { name: "Switch to Beta" }))
    expect(setScopeMock).toHaveBeenCalledWith({ kind: "org", login: "Beta" })
  })

  it("stays quiet when the org is already active or the owner is not one of the caller's orgs", async () => {
    renderWith(<OrgScopePrompt owner="alpha" />)
    await waitFor(() => expect(minesMock).toHaveBeenCalled())
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByRole("note")).toBeNull()
    cleanup()
    renderWith(<OrgScopePrompt owner="octocat" />)
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByRole("note")).toBeNull()
  })
})
