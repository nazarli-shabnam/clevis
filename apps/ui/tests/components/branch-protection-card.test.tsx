import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const mockBulk = vi.fn()
const mockSavedPreset = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: {
    branchProtection: {
      bulk: (...args: unknown[]) => mockBulk(...args),
      savedPreset: (...args: unknown[]) => mockSavedPreset(...args),
    },
  },
}))

import { BranchProtectionCard } from "@/components/automation/branch-protection-card"
import type { RepoSummary } from "@/lib/api/types"

function repo(name: string): RepoSummary {
  return {
    name,
    full_name: `acme/${name}`,
    private: false,
    description: null,
    language: null,
    stargazers_count: 0,
    forks_count: 0,
    watchers_count: 0,
    open_issues_count: 0,
    pushed_at: null,
    default_branch: "main",
    html_url: `https://github.com/acme/${name}`,
  }
}

const DRY_RUN_RESP = {
  dry_run: true,
  diffs: [
    {
      repo: "api",
      branch: "main",
      currently_protected: false,
      would_change: true,
      changes: { enforce_admins: { from: null, to: false } },
      error: null,
    },
  ],
}

function renderCard(repos: RepoSummary[] = [repo("api"), repo("web")], initialSelected: string[] = []) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={qc}>
      <BranchProtectionCard org="acme" token="" repos={repos} initialSelected={initialSelected} />
    </QueryClientProvider>,
  )
}

describe("BranchProtectionCard", () => {
  beforeEach(() => {
    mockBulk.mockReset()
    mockSavedPreset.mockReset()
    mockSavedPreset.mockResolvedValue({ preset: null })
  })
  afterEach(cleanup)

  it("starts with the handed-over repos selected", () => {
    renderCard([repo("api"), repo("web")], ["web"])
    expect(screen.getByLabelText("web")).toBeChecked()
    expect(screen.getByLabelText("api")).not.toBeChecked()
  })

  it("prompts for an org when there are no repos", () => {
    renderCard([])
    expect(screen.getByText(/Enter an organization above/)).toBeInTheDocument()
  })

  it("previews a dry-run diff for the selected repos, then applies with a two-step confirm", async () => {
    mockBulk
      .mockResolvedValueOnce(DRY_RUN_RESP)
      .mockResolvedValueOnce({ dry_run: false, results: [{ repo: "api", applied: true, error: null }] })
    renderCard()

    fireEvent.click(screen.getByLabelText("api"))
    fireEvent.click(screen.getByRole("button", { name: /Preview changes \(1\)/ }))

    await waitFor(() => expect(screen.getByText("enforce_admins")).toBeInTheDocument())
    expect(mockBulk).toHaveBeenCalledWith("acme", expect.objectContaining({ repos: ["api"], dry_run: true }))

    fireEvent.click(screen.getByRole("button", { name: "Apply to 1 repo" }))
    fireEvent.click(await screen.findByRole("button", { name: "Apply protection" }))

    await waitFor(() =>
      expect(screen.getByText(/Applied branch protection to 1 repository\./)).toBeInTheDocument(),
    )
    expect(mockBulk).toHaveBeenLastCalledWith("acme", expect.objectContaining({ dry_run: false }))
  })

  it("names the repos in the confirmation and writes nothing when it is cancelled", async () => {
    mockBulk.mockResolvedValueOnce(DRY_RUN_RESP)
    renderCard()
    fireEvent.click(screen.getByLabelText("api"))
    fireEvent.click(screen.getByRole("button", { name: /Preview changes \(1\)/ }))
    fireEvent.click(await screen.findByRole("button", { name: "Apply to 1 repo" }))

    expect(await screen.findByText(/Rewrites the default-branch protection of api:/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }))

    await waitFor(() => expect(screen.queryByRole("button", { name: "Apply protection" })).toBeNull())
    expect(mockBulk).toHaveBeenCalledTimes(1) // the dry run only
  })

  it("disables Apply once it succeeded, so the same preview can't repeat the bulk write", async () => {
    mockBulk
      .mockResolvedValueOnce(DRY_RUN_RESP)
      .mockResolvedValueOnce({ dry_run: false, results: [{ repo: "api", applied: true, error: null }] })
      .mockResolvedValueOnce(DRY_RUN_RESP)
    renderCard()
    fireEvent.click(screen.getByLabelText("api"))
    fireEvent.click(screen.getByRole("button", { name: /Preview changes \(1\)/ }))
    fireEvent.click(await screen.findByRole("button", { name: "Apply to 1 repo" }))
    fireEvent.click(await screen.findByRole("button", { name: "Apply protection" }))
    await screen.findByText(/Applied branch protection to 1 repository\./)

    expect(screen.getByRole("button", { name: "Apply to 1 repo" })).toBeDisabled()

    // A fresh preview re-arms it.
    fireEvent.click(screen.getByRole("button", { name: /Preview changes \(1\)/ }))
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply to 1 repo" })).toBeEnabled())
  })

  it("disables Apply after the selection changes until a fresh preview runs", async () => {
    mockBulk.mockResolvedValue(DRY_RUN_RESP)
    renderCard()

    fireEvent.click(screen.getByLabelText("api"))
    fireEvent.click(screen.getByRole("button", { name: /Preview changes \(1\)/ }))
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply to 1 repo" })).toBeEnabled())

    // add another repo -> the previous preview no longer covers the selection
    fireEvent.click(screen.getByLabelText("web"))
    expect(screen.getByRole("button", { name: "Apply to 2 repos" })).toBeDisabled()

    // re-preview -> Apply is available again
    fireEvent.click(screen.getByRole("button", { name: /Preview changes \(2\)/ }))
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply to 2 repos" })).toBeEnabled())
  })

  it("says so when every selected repo already matches the preset, and edits the preset", async () => {
    mockBulk.mockResolvedValueOnce({
      dry_run: true,
      diffs: [{ repo: "api", branch: "main", currently_protected: true, would_change: false, changes: {}, error: null }],
    })
    renderCard()
    fireEvent.click(screen.getByLabelText("api"))
    // tweak the preset controls (covers the input handlers)
    fireEvent.change(screen.getByLabelText(/Required approvals/), { target: { value: "3" } })
    fireEvent.click(screen.getByLabelText("Enforce on admins"))
    fireEvent.click(screen.getByLabelText("Block force-pushes"))
    fireEvent.click(screen.getByLabelText("Save preset per repo"))
    fireEvent.click(screen.getByRole("button", { name: /Preview changes/ }))

    await waitFor(() => expect(screen.getByText(/already matches this preset/)).toBeInTheDocument())
    expect(mockBulk).toHaveBeenCalledWith(
      "acme",
      expect.objectContaining({
        preset: expect.objectContaining({
          required_pull_request_reviews: { required_approving_review_count: 3 },
          enforce_admins: true,
          allow_force_pushes: true,
        }),
      }),
    )
  })

  it("says what 0 approvals does, next to the input and before writing", async () => {
    mockBulk.mockResolvedValueOnce(DRY_RUN_RESP)
    renderCard()
    fireEvent.click(screen.getByLabelText("api"))
    fireEvent.change(screen.getByLabelText(/Required approvals/), { target: { value: "0" } })
    expect(screen.getByText("0 = no new pull-request requirement")).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: /Preview changes/ }))
    await waitFor(() => expect(screen.getByRole("button", { name: /Apply to 1 repo/ })).toBeEnabled())
    fireEvent.click(screen.getByRole("button", { name: /Apply to 1 repo/ }))
    expect(screen.getByRole("alertdialog")).toHaveTextContent("no new pull-request requirement")
  })

  it("drops a selected repo that disappears from the list", () => {
    const { rerender } = renderCard([repo("api"), repo("web")])
    fireEvent.click(screen.getByLabelText("web"))
    expect(screen.getByRole("button", { name: /Preview changes \(1\)/ })).toBeInTheDocument()
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <BranchProtectionCard org="acme" token="" repos={[repo("api")]} />
      </QueryClientProvider>,
    )
    expect(screen.getByRole("button", { name: /Preview changes \(0\)/ })).toBeInTheDocument()
  })

  it("reports partial apply failures", async () => {
    mockBulk.mockResolvedValueOnce(DRY_RUN_RESP).mockResolvedValueOnce({
      dry_run: false,
      results: [
        { repo: "api", applied: true, error: null },
        { repo: "web", applied: false, error: "GitHub API error: 403" },
      ],
    })
    renderCard()
    fireEvent.click(screen.getByLabelText("api"))
    fireEvent.click(screen.getByLabelText("web"))
    fireEvent.click(screen.getByRole("button", { name: /Preview changes/ }))
    await screen.findByRole("button", { name: "Apply to 2 repos" })
    fireEvent.click(screen.getByRole("button", { name: "Apply to 2 repos" }))
    fireEvent.click(await screen.findByRole("button", { name: "Apply protection" }))
    await waitFor(() => expect(screen.getByText(/1 failed: web \(GitHub API error: 403\)\./)).toBeInTheDocument())
  })
  it("prefills the knobs from the last saved preset and sends block-deletion", async () => {
    mockSavedPreset.mockResolvedValue({
      preset: { required_approving_review_count: 3, enforce_admins: true, allow_force_pushes: false, allow_deletions: true },
    })
    mockBulk.mockResolvedValue(DRY_RUN_RESP)
    renderCard()
    await waitFor(() => expect(screen.getByLabelText("Enforce on admins")).toBeChecked())
    expect(screen.getByLabelText("Block deletion")).not.toBeChecked()

    fireEvent.click(screen.getByLabelText("api"))
    fireEvent.click(screen.getByRole("button", { name: /Preview changes/ }))
    await waitFor(() => expect(mockBulk).toHaveBeenCalled())
    const body = mockBulk.mock.calls[0][1]
    expect(body.preset.allow_deletions).toBe(true)
    expect(body.preset.required_pull_request_reviews.required_approving_review_count).toBe(3)
  })
  it("refetches the saved preset after applying with Save preset (issue #985)", async () => {
    mockBulk.mockResolvedValue(DRY_RUN_RESP)
    renderCard()
    await waitFor(() => expect(mockSavedPreset).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByLabelText("api"))
    fireEvent.click(screen.getByRole("button", { name: /Preview changes/ }))
    await waitFor(() => expect(screen.getByText("enforce_admins")).toBeInTheDocument())

    mockBulk.mockResolvedValue({ dry_run: false, results: [{ repo: "api", applied: true, error: null }] })
    fireEvent.click(screen.getByLabelText(/Save preset/))
    fireEvent.click(screen.getByRole("button", { name: "Apply to 1 repo" }))
    fireEvent.click(await screen.findByRole("button", { name: "Apply protection" }))

    await waitFor(() => expect(mockSavedPreset).toHaveBeenCalledTimes(2))
  })
  it("sends allow_deletions when block-deletion is unticked", async () => {
    mockBulk.mockResolvedValue(DRY_RUN_RESP)
    renderCard()
    fireEvent.click(screen.getByLabelText("Block deletion"))
    fireEvent.click(screen.getByLabelText("api"))
    fireEvent.click(screen.getByRole("button", { name: /Preview changes/ }))
    await waitFor(() => expect(mockBulk).toHaveBeenCalled())
    expect(mockBulk.mock.calls[0][1].preset.allow_deletions).toBe(true)
  })
})
