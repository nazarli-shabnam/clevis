import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const mockGetRepo = vi.fn()
const mockSetRepo = vi.fn()
const mockRun = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: {
    dependabotTriage: {
      getRepo: (...a: unknown[]) => mockGetRepo(...a),
      setRepo: (...a: unknown[]) => mockSetRepo(...a),
      run: (...a: unknown[]) => mockRun(...a),
    },
  },
}))

import { DependabotTriageCard } from "@/components/automation/dependabot-triage-card"

function renderCard(qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })) {
  return render(
    <QueryClientProvider client={qc}>
      <DependabotTriageCard org="acme" owner="acme" repo="api" token="" />
    </QueryClientProvider>,
  )
}

describe("DependabotTriageCard", () => {
  beforeEach(() => {
    mockGetRepo.mockReset()
    mockSetRepo.mockReset()
    mockRun.mockReset()
    mockGetRepo.mockResolvedValue({ enabled: false, mode: "approve_only", merge_method: "squash" })
  })
  afterEach(cleanup)

  it("hydrates the form from the persisted setting", async () => {
    mockGetRepo.mockResolvedValueOnce({ enabled: true, mode: "approve_and_merge", merge_method: "rebase" })
    renderCard()
    await waitFor(() => expect(screen.getByLabelText(/Enabled for api/)).toBeChecked())
    expect(screen.getByLabelText("Mode")).toHaveValue("approve_and_merge")
    expect(screen.getByLabelText("Merge")).toHaveValue("rebase")
    expect(mockGetRepo).toHaveBeenCalledWith("acme", "acme", "api")
  })

  it("saves the per-repo setting with the chosen mode and merge method", async () => {
    mockSetRepo.mockResolvedValueOnce({ enabled: true, mode: "approve_and_merge", merge_method: "rebase" })
    renderCard()
    // let the initial hydration settle before the user edits, so it can't clobber the edit
    await waitFor(() => expect(screen.getByLabelText(/Enabled for api/)).not.toBeChecked())
    await new Promise((r) => setTimeout(r, 0))

    fireEvent.click(screen.getByLabelText(/Enabled for api/))
    fireEvent.change(screen.getByLabelText("Mode"), { target: { value: "approve_and_merge" } })
    fireEvent.change(screen.getByLabelText("Merge"), { target: { value: "rebase" } })
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }))

    await waitFor(() => expect(screen.getByText("Settings saved.")).toBeInTheDocument())
    expect(mockSetRepo).toHaveBeenCalledWith("acme", "acme", "api", {
      enabled: true,
      mode: "approve_and_merge",
      merge_method: "rebase",
      blocked_packages: [],
      allow_dev_minor: false,
    })
  })

  it("loads and saves the blocked packages and the dev-dependency option (#2098)", async () => {
    mockGetRepo.mockResolvedValue({
      enabled: true,
      mode: "approve_only",
      merge_method: "squash",
      blocked_packages: ["react"],
      allow_dev_minor: true,
    })
    mockSetRepo.mockResolvedValue({})
    renderCard()
    const blocked = await screen.findByLabelText(/Blocked packages/)
    await waitFor(() => expect(blocked).toHaveValue("react"))
    expect(screen.getByLabelText(/minor bumps of development/)).toBeChecked()
    expect(screen.queryByRole("button", { name: "Save settings first" })).not.toBeInTheDocument()

    fireEvent.change(blocked, { target: { value: "React, @types/*" } })
    expect(screen.getByRole("button", { name: "Save settings first" })).toBeDisabled()
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }))
    await waitFor(() =>
      expect(mockSetRepo).toHaveBeenCalledWith("acme", "acme", "api", {
        enabled: true,
        mode: "approve_only",
        merge_method: "squash",
        blocked_packages: ["@types/*", "react"],
        allow_dev_minor: true,
      }),
    )
  })

  it("names an invalid blocked-package pattern and blocks saving it", async () => {
    renderCard()
    const blocked = await screen.findByLabelText(/Blocked packages/)
    fireEvent.change(blocked, { target: { value: "react!" } })
    expect(screen.getByRole("alert")).toHaveTextContent("Not a package name or pattern: react!")
    expect(screen.getByRole("button", { name: "Save settings" })).toBeDisabled()

    fireEvent.change(blocked, { target: { value: Array.from({ length: 101 }, (_, i) => `p${i}`).join(",") } })
    expect(screen.getByRole("alert")).toHaveTextContent("At most 100")

    fireEvent.change(blocked, { target: { value: "react, @types/*" } })
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Save settings" })).toBeEnabled()
  })

  it("treats a changed merge method or minor-bump option as unsaved", async () => {
    mockGetRepo.mockResolvedValue({ enabled: true, mode: "approve_and_merge", merge_method: "squash" })
    renderCard()
    await waitFor(() => expect(screen.getByRole("button", { name: "Approve & merge eligible PRs" })).toBeEnabled())

    fireEvent.change(screen.getByLabelText("Merge"), { target: { value: "rebase" } })
    expect(screen.getByRole("button", { name: "Save settings first" })).toBeDisabled()
    fireEvent.change(screen.getByLabelText("Merge"), { target: { value: "squash" } })
    fireEvent.click(screen.getByLabelText(/minor bumps of development/))
    expect(screen.getByRole("button", { name: "Save settings first" })).toBeDisabled()
  })

  it("refreshes the automation-schedules card's repo count after saving (#1159)", async () => {
    mockSetRepo.mockResolvedValueOnce({ enabled: true, mode: "approve_only", merge_method: "squash" })
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const invalidate = vi.spyOn(qc, "invalidateQueries")
    renderCard(qc)
    await waitFor(() => expect(screen.getByLabelText(/Enabled for api/)).not.toBeChecked())
    await new Promise((r) => setTimeout(r, 0))
    fireEvent.click(screen.getByLabelText(/Enabled for api/))
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }))
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["automation-schedules", "acme"] }))
  })

  it("offers an approve button in approve_only mode (the safer mode isn't dead in the UI)", async () => {
    mockGetRepo.mockResolvedValueOnce({ enabled: true, mode: "approve_only", merge_method: "squash" })
    mockRun.mockResolvedValueOnce({
      decisions: [{ repo: "acme/api", number: 12, title: "Bump lodash", action: "approved", reason: "" }],
    })
    renderCard()
    // wait for the persisted setting to hydrate, else a late hydration can reset the confirm step
    await waitFor(() => expect(screen.getByLabelText(/Enabled for api/)).toBeChecked())
    await waitFor(() => expect(screen.getByRole("button", { name: "Approve eligible PRs" })).toBeEnabled())

    fireEvent.click(screen.getByRole("button", { name: "Approve eligible PRs" }))
    expect(mockRun).not.toHaveBeenCalled() // asks first
    fireEvent.click(screen.getByRole("button", { name: "Approve" }))
    await waitFor(() => expect(mockRun).toHaveBeenCalledWith("acme", { repos: ["acme/api"], dry_run: false }, ""))
  })

  it("labels the run button for merge mode and shows the dry-run decisions", async () => {
    mockGetRepo.mockResolvedValueOnce({ enabled: true, mode: "approve_and_merge", merge_method: "squash" })
    mockRun.mockResolvedValueOnce({
      decisions: [
        { repo: "acme/api", number: 12, title: "Bump lodash", action: "would_merge", reason: "" },
        { repo: "acme/api", number: 13, title: "Bump x", action: "skipped", reason: "not a patch-level bump" },
      ],
    })
    renderCard()
    await waitFor(() => expect(screen.getByRole("button", { name: "Approve & merge eligible PRs" })).toBeInTheDocument())

    fireEvent.click(screen.getByRole("button", { name: "Dry run" }))
    await waitFor(() => expect(screen.getByText("would_merge")).toBeInTheDocument())
    expect(screen.getByText("not a patch-level bump")).toBeInTheDocument()
    expect(mockRun).toHaveBeenCalledWith("acme", { repos: ["acme/api"], dry_run: true }, "")
  })

  it("disables the approve button until the repo is enabled", async () => {
    renderCard()
    expect(await screen.findByRole("button", { name: "Approve eligible PRs" })).toBeDisabled()
  })

  it("blocks a real run while the form differs from the saved setting", async () => {
    mockGetRepo.mockResolvedValue({ enabled: true, mode: "approve_only", merge_method: "squash" })
    renderCard()
    await waitFor(() => expect(screen.getByRole("button", { name: "Approve eligible PRs" })).toBeEnabled())

    fireEvent.change(screen.getByLabelText("Mode"), { target: { value: "approve_and_merge" } })
    expect(screen.getByRole("button", { name: "Save settings first" })).toBeDisabled()
    expect(screen.queryByRole("button", { name: "Approve & merge eligible PRs" })).not.toBeInTheDocument()
  })

  it("surfaces a permission error from the run", async () => {
    mockRun.mockRejectedValueOnce(new Error("GitHub returned 403 ... 'Pull requests' ... See docs/self-hosting.md."))
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: "Dry run" }))
    await waitFor(() => expect(screen.getByText(/Pull requests/)).toBeInTheDocument())
  })

  it("shows an error with Retry, and no controls, when the saved setting can't be read", async () => {
    // A non-admin's 403 (or any failed read) must not render the defaults as if they were the real
    // setting -- "disabled / approve_only" would read as "auto-merge is off".
    mockGetRepo.mockRejectedValueOnce(new Error("Org admin access required"))
    renderCard()

    expect(await screen.findByText(/Couldn't load the saved setting: Org admin access required/)).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Save settings" })).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Dry run" })).not.toBeInTheDocument()
    expect(screen.queryByLabelText(/Enabled for api/)).not.toBeInTheDocument()
    expect(mockSetRepo).not.toHaveBeenCalled()
    expect(mockRun).not.toHaveBeenCalled()
  })

  it("loads the real setting after Retry succeeds", async () => {
    mockGetRepo
      .mockRejectedValueOnce(new Error("temporarily unavailable"))
      .mockResolvedValue({ enabled: true, mode: "approve_and_merge", merge_method: "rebase" })
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Retry" }))

    await waitFor(() => expect(screen.getByLabelText(/Enabled for api/)).toBeChecked())
    expect(screen.getByLabelText("Mode")).toHaveValue("approve_and_merge")
    expect(screen.queryByText(/Couldn't load the saved setting/)).not.toBeInTheDocument()
  })

  it("shows a loading state instead of editable defaults while the saved setting loads", async () => {
    let resolveRead!: (value: unknown) => void
    mockGetRepo.mockReturnValueOnce(new Promise((resolve) => { resolveRead = resolve }))
    renderCard()

    expect(await screen.findByText("Loading the saved setting…")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Save settings" })).not.toBeInTheDocument()

    resolveRead({ enabled: true, mode: "approve_only", merge_method: "squash" })
    await waitFor(() => expect(screen.getByLabelText(/Enabled for api/)).toBeChecked())
    expect(screen.queryByText("Loading the saved setting…")).not.toBeInTheDocument()
  })

  it("keeps the form hidden while the first read is paused (offline), not just while it is fetching", async () => {
    // A paused query is pending but not fetching, so `isLoading` is false there and the form with
    // invented defaults used to show; `isPending` covers it.
    onlineManager.setOnline(false)
    try {
      renderCard()

      expect(await screen.findByText("Loading the saved setting…")).toBeInTheDocument()
      expect(screen.queryByRole("button", { name: "Save settings" })).not.toBeInTheDocument()
      expect(screen.queryByRole("button", { name: "Dry run" })).not.toBeInTheDocument()
    } finally {
      onlineManager.setOnline(true)
    }
  })
})
