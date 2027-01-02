import { readdirSync, readFileSync } from "node:fs"
import { join } from "node:path"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const activityMock = vi.fn()

vi.mock("@/lib/api/client", () => ({ api: { auth: { activity: (...a: unknown[]) => activityMock(...a) } } }))

import { EVENT_LABELS, SignInActivityCard, eventLabel } from "@/components/signin-activity-card"

const CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0 Safari/537.36"
const row = (id: number, event: string, over: Record<string, unknown> = {}) => ({
  id, created_at: "2026-12-01T10:00:00Z", event, ip: "203.0.113.7", user_agent: CHROME, ...over,
})

function renderCard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <SignInActivityCard />
    </QueryClientProvider>,
  )
}

beforeEach(() => activityMock.mockReset())
afterEach(cleanup)

describe("SignInActivityCard (#1511)", () => {
  it("lists events with their IP and device, and flags a failed attempt", async () => {
    activityMock.mockResolvedValue([row(2, "auth.login_failed", { ip: "198.51.100.9", user_agent: null }), row(1, "auth.login")])
    renderCard()

    expect(await screen.findByText("Failed sign-in attempt")).toBeInTheDocument()
    expect(screen.getByText(/198\.51\.100\.9/)).toBeInTheDocument()
    expect(screen.getByText("Signed in")).toBeInTheDocument()
    expect(screen.getByText(/Chrome on Windows/)).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Show older" })).toBeNull() // fewer rows than a page
  })

  it("loads older entries from the last id seen when a full page came back", async () => {
    const full = Array.from({ length: 20 }, (_, i) => row(100 - i, "auth.login"))
    activityMock.mockResolvedValueOnce(full).mockResolvedValueOnce([row(5, "auth.password_changed")])
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Show older" }))

    expect(await screen.findByText("Password changed")).toBeInTheDocument()
    await waitFor(() => expect(activityMock).toHaveBeenLastCalledWith(20, 81))
  })

  it("says so when nothing is recorded, and names unknown events readably", async () => {
    activityMock.mockResolvedValue([])
    renderCard()
    expect(await screen.findByText("No activity is recorded.")).toBeInTheDocument()
    expect(eventLabel("auth.something_new")).toBe("something new")
  })

  it("has a label for every event the API records (#2640)", () => {
    const api = join(process.cwd(), "../api/src")
    const sources = readdirSync(api, { recursive: true, encoding: "utf8" })
      .filter((file) => file.endsWith(".py"))
      .map((file) => readFileSync(join(api, file), "utf8"))
      .filter((source) => source.includes("auth_audit.record("))
    const recorded = new Set(sources.flatMap((source) => source.match(/(?<=["'])auth\.[a-z_]+(?=["'])/g) ?? []))

    expect(recorded).toContain("auth.mfa_failed") // the scan finds the API's events
    expect([...recorded].filter((event) => !(event in EVENT_LABELS))).toEqual([])
  })

  it("offers a retry when the history cannot be read, and shows unknowns for sparse rows", async () => {
    activityMock.mockRejectedValueOnce(new Error("boom")).mockResolvedValueOnce([row(1, "auth.login", { created_at: null, ip: null, user_agent: null })])
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: /retry/i }))

    expect(await screen.findByText(/Unknown time · Unknown IP/)).toBeInTheDocument()
  })

  it("keeps the loaded rows and says so when an older page fails, and flags a failed second factor", async () => {
    const full = [row(101, "auth.mfa_failed"), ...Array.from({ length: 19 }, (_, i) => row(100 - i, "auth.login"))]
    activityMock.mockResolvedValueOnce(full).mockRejectedValueOnce(new Error("Server unavailable"))
    renderCard()

    expect(await screen.findByText("Failed two-factor attempt")).toHaveClass("text-destructive")
    fireEvent.click(await screen.findByRole("button", { name: "Show older" }))

    expect(await screen.findByText(/Older activity could not be loaded: Server unavailable/)).toBeInTheDocument()
    expect(screen.getAllByText("Signed in").length).toBeGreaterThan(0)
  })

  it("shows Loading while the next page is fetched", async () => {
    const full = Array.from({ length: 20 }, (_, i) => row(100 - i, "auth.login"))
    activityMock.mockResolvedValueOnce(full).mockReturnValueOnce(new Promise(() => {}))
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Show older" }))

    expect(await screen.findByRole("button", { name: "Loading…" })).toBeDisabled()
  })
})
