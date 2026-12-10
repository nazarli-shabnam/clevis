import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const previewMock = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: { orgs: { scoringPreview: (...a: unknown[]) => previewMock(...a) } },
}))

import { ScoringPreviewCard } from "@/components/scoring-preview-card"

function renderCard() {
  const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <ScoringPreviewCard orgLogin="acme" />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  previewMock.mockReset()
})
afterEach(cleanup)

describe("ScoringPreviewCard", () => {
  it("previews the current setting with an empty request and shows before and after", async () => {
    previewMock.mockResolvedValue({
      scanned_at: "2026-12-01T00:00:00Z",
      before: { score: 67, scored_checks: 3, failed_checks: 1 },
      after: { score: 100, scored_checks: 2, failed_checks: 0 },
      exact: true,
      reasons: [],
    })
    renderCard()
    fireEvent.click(screen.getByRole("button", { name: "Preview" }))

    await waitFor(() => expect(previewMock).toHaveBeenCalledWith("acme", {}))
    const status = await screen.findByRole("status")
    expect(status).toHaveTextContent("Score 67 → 100")
    expect(status).toHaveTextContent("0 of 2 scored checks failing")
  })

  it("sends the proposed hygiene choice and exclusion patterns", async () => {
    previewMock.mockResolvedValue({
      scanned_at: "2026-12-01T00:00:00Z",
      before: { score: 50, scored_checks: 2, failed_checks: 1 },
      after: null,
      exact: false,
      reasons: ["A different exclusion list changes which repositories the checks inspect, so it needs a rescan to score."],
    })
    renderCard()
    fireEvent.change(screen.getByLabelText("Repo hygiene checks"), { target: { value: "off" } })
    fireEvent.change(screen.getByLabelText(/Excluded repositories/), { target: { value: "legacy-*, sandbox" } })
    fireEvent.click(screen.getByRole("button", { name: "Preview" }))

    await waitFor(() =>
      expect(previewMock).toHaveBeenCalledWith("acme", { hygiene: "off", exclusions: { patterns: ["legacy-*", "sandbox"] } }),
    )
    expect(await screen.findByText(/Can.t be previewed exactly/)).toBeInTheDocument()
    expect(screen.getByText(/needs a rescan to score/)).toBeInTheDocument()
  })

  it("shows an error when there is no scan yet", async () => {
    previewMock.mockRejectedValue(new Error("No scan yet"))
    renderCard()
    fireEvent.click(screen.getByRole("button", { name: "Preview" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("No scan yet")
  })

  const result = {
    scanned_at: "2026-12-01T00:00:00Z",
    before: { score: 50, scored_checks: 2, failed_checks: 1 },
    after: { score: 100, scored_checks: 1, failed_checks: 0 },
    exact: true,
    reasons: [],
  }

  it("sends an explicit empty list when the exclusions field is cleared, and omits it when untouched", async () => {
    previewMock.mockResolvedValue(result)
    renderCard()
    const field = screen.getByLabelText(/Excluded repositories/)
    fireEvent.change(field, { target: { value: "legacy-*" } })
    fireEvent.change(field, { target: { value: "" } })
    fireEvent.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() => expect(previewMock).toHaveBeenCalledWith("acme", { exclusions: { patterns: [] } }))
  })

  it("hides a result once the selection no longer matches the policy it was computed for", async () => {
    previewMock.mockResolvedValue(result)
    renderCard()
    fireEvent.change(screen.getByLabelText("Repo hygiene checks"), { target: { value: "on" } })
    fireEvent.click(screen.getByRole("button", { name: "Preview" }))
    expect(await screen.findByRole("status")).toHaveTextContent("Score 50 → 100")
    fireEvent.change(screen.getByLabelText("Repo hygiene checks"), { target: { value: "off" } })
    expect(screen.queryByRole("status")).toBeNull()
    fireEvent.change(screen.getByLabelText("Repo hygiene checks"), { target: { value: "on" } })
    expect(screen.getByRole("status")).toBeInTheDocument()
  })
})
