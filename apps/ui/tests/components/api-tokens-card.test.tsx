import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const listMock = vi.fn()
const createMock = vi.fn()
const revokeMock = vi.fn()
const policyMock = vi.fn()
const setPolicyMock = vi.fn()
let searchParams = new URLSearchParams()

vi.mock("next/navigation", () => ({ useSearchParams: () => searchParams }))

vi.mock("@/lib/api/client", () => ({
  api: {
    apiTokens: {
      list: (...a: unknown[]) => listMock(...a),
      create: (...a: unknown[]) => createMock(...a),
      revoke: (...a: unknown[]) => revokeMock(...a),
      policy: (...a: unknown[]) => policyMock(...a),
      setPolicy: (...a: unknown[]) => setPolicyMock(...a),
    },
  },
}))

import { ApiTokensCard } from "@/components/api-tokens-card"

const token = (over: Record<string, unknown> = {}) => ({
  id: 1,
  name: "ci",
  prefix: "clv_ab12",
  scope: "read",
  created_by: "a@e.com",
  created_at: new Date(Date.now() - 86_400_000).toISOString(),
  last_used_at: null,
  revoked_at: null,
  expires_at: null,
  ...over,
})

function renderCard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <ApiTokensCard orgLogin="acme" />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  listMock.mockReset()
  createMock.mockReset()
  revokeMock.mockReset()
  policyMock.mockReset()
  setPolicyMock.mockReset()
  policyMock.mockResolvedValue({ revoke_on_creator_leave: false })
  searchParams = new URLSearchParams()
})
afterEach(cleanup)

describe("ApiTokensCard bulk actions (#1126)", () => {
  const inDays = (d: number) => new Date(Date.now() + d * 86_400_000).toISOString()

  it("filters by expiry and revokes the selected active tokens after one confirm", async () => {
    listMock.mockResolvedValue([
      token({ id: 1, name: "soon", expires_at: inDays(3) }),
      token({ id: 2, name: "later", expires_at: inDays(60) }),
      token({ id: 3, name: "never" }),
      token({ id: 4, name: "gone", revoked_at: new Date().toISOString() }),
    ])
    revokeMock.mockResolvedValue(undefined)
    renderCard()
    await screen.findByLabelText("Select token soon")
    expect(screen.queryByLabelText("Select token gone")).not.toBeInTheDocument() // a revoked token has nothing to revoke

    fireEvent.change(screen.getByLabelText("Filter tokens by expiry"), { target: { value: "7" } });
    expect(screen.queryByText("later")).not.toBeInTheDocument();
    expect(screen.queryByText("never")).not.toBeInTheDocument();

    fireEvent.click(screen.getByLabelText("Select all shown active tokens"))
    fireEvent.click(screen.getByRole("button", { name: "Revoke selected (1)" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Revoke" }))
    await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("acme", 1))
    expect(revokeMock).toHaveBeenCalledTimes(1)
  })
})

describe("ApiTokensCard", () => {
  it("warns about an active token whose creator left the org", async () => {
    listMock.mockResolvedValue([token({ creator_left: true }), token({ id: 2, name: "fine" })])
    renderCard()
    expect(await screen.findByText(/is no longer a member of this org/)).toBeInTheDocument()
    expect(screen.getAllByText(/is no longer a member of this org/)).toHaveLength(1)
  })

  it("toggles the revoke-on-leave policy", async () => {
    listMock.mockResolvedValue([])
    setPolicyMock.mockResolvedValue({ revoke_on_creator_leave: true })
    renderCard()
    const box = await screen.findByLabelText(/Revoke a member's tokens when they leave/)
    expect(box).not.toBeChecked()
    fireEvent.click(box)
    await waitFor(() => expect(setPolicyMock).toHaveBeenCalledWith("acme", true))
    await waitFor(() => expect(box).toBeChecked())
  })

  it("shows a retryable error when the policy fails to load", async () => {
    listMock.mockResolvedValue([])
    policyMock.mockRejectedValueOnce(new Error("boom"))
    renderCard()
    expect(await screen.findByText(/Couldn't load the token policy: boom/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByLabelText(/Revoke a member's tokens when they leave/)).toBeInTheDocument()
  })

  it("shows an error when saving the revoke-on-leave policy fails", async () => {
    listMock.mockResolvedValue([])
    setPolicyMock.mockRejectedValue(new Error("nope"))
    renderCard()
    fireEvent.click(await screen.findByLabelText(/Revoke a member's tokens when they leave/))
    expect(await screen.findByText(/Couldn't save: nope/)).toBeInTheDocument()
  })

  it("lists tokens with prefix, scope and last used, flagging revoked ones", async () => {
    listMock.mockResolvedValue([
      token(),
      token({ id: 2, name: "old", last_used_at: new Date().toISOString(), revoked_at: new Date().toISOString() }),
    ])
    renderCard()
    expect(await screen.findByText("ci")).toBeInTheDocument()
    expect(screen.getByText(/never used/)).toBeInTheDocument()
    expect(screen.getByText("revoked")).toBeInTheDocument()
    // Only the active token can be revoked.
    expect(screen.getAllByRole("button", { name: /^Revoke token/ })).toHaveLength(1)
  })

  it("explains an empty list and the button takes you to the create form (#993)", async () => {
    listMock.mockResolvedValue([])
    renderCard()
    await screen.findByText(/No API tokens yet/)
    fireEvent.click(screen.getByRole("button", { name: "Create a token" }))
    expect(screen.getByLabelText("Name")).toHaveFocus()
  })

  it("shows a copyable workflow snippet with the org filled in and never the secret (#993)", async () => {
    listMock.mockResolvedValue([])
    createMock.mockResolvedValue({ ...token({ name: "deploy" }), token: "clv_secret_value" })
    renderCard()
    await screen.findByText(/No API tokens yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "deploy" } })
    fireEvent.click(screen.getByRole("button", { name: "Create token" }))
    await screen.findByText("clv_secret_value")

    const snippet = screen.getByText(/uses: nazarli-shabnam\/clevis\/actions\/clevis-score@/).textContent!
    expect(snippet).toContain("uses: nazarli-shabnam/clevis/actions/clevis-score@")
    expect(snippet).toContain("org: acme")
    expect(snippet).toContain("token: ${{ secrets.CLEVIS_API_TOKEN }}")
    expect(snippet).not.toContain("clv_secret_value")
    expect(screen.getByRole("button", { name: "Copy workflow snippet" })).toBeInTheDocument()
  })

  it("creates a token and shows the secret once with a copy button", async () => {
    listMock.mockResolvedValue([])
    createMock.mockResolvedValue({ ...token({ name: "deploy" }), token: "clv_secret_value" })
    renderCard()
    await screen.findByText(/No API tokens yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: " deploy " } })
    fireEvent.change(screen.getByLabelText("Expires"), { target: { value: "1" } })
    fireEvent.click(screen.getByRole("button", { name: "Create token" }))
    expect(await screen.findByText("clv_secret_value")).toBeInTheDocument()
    expect(createMock).toHaveBeenCalledWith("acme", "deploy", 30)
    expect(screen.getByRole("button", { name: "Copy token deploy" })).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "I've saved it" }))
    expect(screen.queryByText("clv_secret_value")).not.toBeInTheDocument()
  })

  it("defaults to a 90 day expiry and never lets the secret reach the mutation cache (#1690)", async () => {
    listMock.mockResolvedValue([])
    createMock.mockResolvedValue({ ...token({ name: "deploy" }), token: "clv_secret_value" })
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    render(
      <QueryClientProvider client={queryClient}>
        <ApiTokensCard orgLogin="acme" />
      </QueryClientProvider>,
    )
    await screen.findByText(/No API tokens yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "deploy" } })
    fireEvent.click(screen.getByRole("button", { name: "Create token" }))
    expect(await screen.findByText("clv_secret_value")).toBeInTheDocument()
    expect(createMock).toHaveBeenCalledWith("acme", "deploy", 90)

    const holdsSecret = () =>
      JSON.stringify(queryClient.getMutationCache().getAll().map((m) => m.state.data ?? null)).includes("clv_secret_value")
    // Not while it is on screen, and not after it is dismissed (even if the dismissal came during the refetch).
    expect(holdsSecret()).toBe(false)
    fireEvent.click(screen.getByRole("button", { name: "I've saved it" }))
    expect(holdsSecret()).toBe(false)
    expect(screen.queryByText("clv_secret_value")).not.toBeInTheDocument()
  })

  it("says why Create and Rotate are off while the secret is on screen, and stops once it is dismissed (#1284)", async () => {
    listMock.mockResolvedValue([token({ name: "ci-gate" })])
    createMock.mockResolvedValue({ ...token({ id: 9, name: "deploy" }), token: "clv_secret_value" })
    renderCard()
    await screen.findByRole("button", { name: "Rotate token ci-gate" })
    // Nothing to explain yet: both are usable (Create waits only for a name).
    expect(screen.queryByText(/to create or rotate another/)).not.toBeInTheDocument()
    expect(screen.queryByText("Save the new token first")).not.toBeInTheDocument()

    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "deploy" } })
    fireEvent.click(screen.getByRole("button", { name: "Create token" }))
    await screen.findByText("clv_secret_value")

    const hint = screen.getByText(/Copy the new token and click "I've saved it" to create or rotate another\./)
    expect(screen.getByRole("button", { name: "Create token" })).toBeDisabled()
    expect(screen.getByRole("button", { name: "Create token" })).toHaveAttribute("aria-describedby", hint.id)
    const rotate = screen.getByRole("button", { name: "Rotate token ci-gate" })
    expect(rotate).toBeDisabled()
    expect(rotate).toHaveAttribute("aria-describedby", hint.id)
    // A disabled button shows no tooltip, so the reason is also written next to it.
    expect(screen.getByText("Save the new token first")).toBeInTheDocument()
    expect(hint).toHaveAttribute("role", "status")

    fireEvent.click(screen.getByRole("button", { name: "I've saved it" }))
    expect(screen.queryByText(/to create or rotate another/)).not.toBeInTheDocument()
    expect(screen.queryByText("Save the new token first")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Rotate token ci-gate" })).toBeEnabled()
    expect(screen.getByRole("button", { name: "Rotate token ci-gate" })).not.toHaveAttribute("aria-describedby")
  })

  it("revokes only after confirming, and a failure is shown on that row alone", async () => {
    listMock.mockResolvedValue([token(), token({ id: 2, name: "other" })])
    revokeMock.mockRejectedValue(new Error("boom"))
    renderCard()
    await screen.findByText("ci")
    fireEvent.click(screen.getByRole("button", { name: "Revoke token ci" }))
    expect(revokeMock).not.toHaveBeenCalled()
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Revoke" }))
    await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("acme", 1))
    expect(await screen.findByText(/Couldn't revoke: boom/)).toBeInTheDocument()
    expect(screen.getAllByRole("alert")).toHaveLength(1)
    expect(screen.getByRole("button", { name: "Revoke token other" })).toBeEnabled()
  })

  it("revokes a token after confirming and refreshes the list", async () => {
    listMock.mockResolvedValueOnce([token()]).mockResolvedValue([token({ revoked_at: new Date().toISOString() })])
    revokeMock.mockResolvedValue(undefined)
    renderCard()
    await screen.findByText("ci")
    fireEvent.click(screen.getByRole("button", { name: "Revoke token ci" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Revoke" }))
    await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("acme", 1))
    await waitFor(() => expect(screen.queryByRole("button", { name: "Revoke token ci" })).not.toBeInTheDocument())
    expect(listMock).toHaveBeenCalledTimes(2)
  })

  it("shows when an active token expires", async () => {
    listMock.mockResolvedValue([token({ expires_at: new Date(Date.now() + 5 * 86_400_000).toISOString() })])
    renderCard()
    expect(await screen.findByText(/expires/)).toBeInTheDocument()
  })

  it("shows a load error and retries it", async () => {
    listMock.mockRejectedValueOnce(new Error("boom")).mockResolvedValue([token()])
    renderCard()
    expect(await screen.findByText(/Couldn't load API tokens: boom/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("ci")).toBeInTheDocument()
  })

  it("shows why a token could not be created", async () => {
    listMock.mockResolvedValue([])
    createMock.mockRejectedValue(new Error("Name already used"))
    renderCard()
    await screen.findByText(/No API tokens yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "ci" } })
    fireEvent.click(screen.getByRole("button", { name: "Create token" }))
    expect(await screen.findByText(/Couldn't create the token: Name already used/)).toBeInTheDocument()
  })

  it("won't create another token while the new secret is still showing", async () => {
    listMock.mockResolvedValue([])
    createMock.mockResolvedValue({ ...token({ name: "deploy" }), token: "clv_secret_value" })
    renderCard()
    await screen.findByText(/No API tokens yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "deploy" } })
    fireEvent.click(screen.getByRole("button", { name: "Create token" }))
    await screen.findByText("clv_secret_value")
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "second" } })
    expect(screen.getByRole("button", { name: "Create token" })).toBeDisabled()
    fireEvent.click(screen.getByRole("button", { name: "I've saved it" }))
    expect(screen.getByRole("button", { name: "Create token" })).toBeEnabled()
  })

  describe("expiry warning and rotation (#954)", () => {
    const DAY = 86_400_000
    const expiring = (over: Record<string, unknown> = {}) =>
      token({
        name: "ci-gate",
        created_at: new Date(Date.now() - 76 * DAY).toISOString(),
        expires_at: new Date(Date.now() + 14 * DAY - 3_600_000).toISOString(),
        ...over,
      })

    it("flags a token expiring within 14 days, and not one further out, never-expiring or revoked", async () => {
      listMock.mockResolvedValue([
        expiring(),
        token({ id: 2, name: "far", expires_at: new Date(Date.now() + 40 * DAY).toISOString() }),
        token({ id: 3, name: "never" }),
        expiring({ id: 4, name: "gone", revoked_at: new Date().toISOString() }),
      ])
      renderCard()
      expect(await screen.findByText("expires in 14 days")).toBeInTheDocument()
      expect(screen.getAllByText(/^expires in \d+ days?$/)).toHaveLength(1)
    })

    it("rotates into a same-name, same-lifetime token, shows the secret once and keeps the old one working", async () => {
      listMock.mockResolvedValue([expiring()])
      createMock.mockResolvedValue({ ...token({ id: 9, name: "ci-gate", prefix: "clv_new1" }), token: "clv_newsecret" })
      renderCard()
      fireEvent.click(await screen.findByRole("button", { name: "Rotate token ci-gate" }))
      expect(await screen.findByText("clv_newsecret")).toBeInTheDocument()
      // 90-day original lifetime (created 76 days ago, expires in ~14).
      expect(createMock).toHaveBeenCalledWith("acme", "ci-gate", 90)
      expect(revokeMock).not.toHaveBeenCalled()
      // A second rotation would overwrite the secret still on screen.
      expect(screen.getByRole("button", { name: "Rotate token ci-gate" })).toBeDisabled()
    })

    it("rotates a legacy blank-named token under a valid replacement name", async () => {
      // Blank names are rejected on create now, but a token stored before that rule can
      // still have one; Rotate must not send it back and fail validation.
      listMock.mockResolvedValue([token({ name: " \u0085 " })])
      createMock.mockResolvedValue({ ...token({ id: 9, name: "rotated-token" }), token: "clv_x" })
      renderCard()
      fireEvent.click(await screen.findByRole("button", { name: /Rotate token/ }))
      await waitFor(() => expect(createMock).toHaveBeenCalledWith("acme", "rotated-token", undefined))
      expect(revokeMock).not.toHaveBeenCalled()
    })

    it("keeps a legacy name the API accepts when rotating", async () => {
      // U+FEFF and U+001C are not stripped by the API, so such a stored name is
      // valid as-is and Rotate must preserve it instead of renaming the token.
      listMock.mockResolvedValue([token({ name: "\ufeff\u001c" })])
      createMock.mockResolvedValue({ ...token({ id: 9, name: "\ufeff\u001c" }), token: "clv_x" })
      renderCard()
      fireEvent.click(await screen.findByRole("button", { name: /Rotate token/ }))
      await waitFor(() =>
        expect(createMock).toHaveBeenCalledWith("acme", "\ufeff\u001c", undefined),
      )
      expect(revokeMock).not.toHaveBeenCalled()
    })

    it("rotates a never-expiring token into another one that never expires", async () => {
      listMock.mockResolvedValue([token({ name: "forever" })])
      createMock.mockResolvedValue({ ...token({ id: 9, name: "forever" }), token: "clv_x" })
      renderCard()
      fireEvent.click(await screen.findByRole("button", { name: "Rotate token forever" }))
      await waitFor(() => expect(createMock).toHaveBeenCalledWith("acme", "forever", undefined))
    })

    it("revokes the old token only after confirmation", async () => {
      listMock.mockResolvedValue([expiring({ id: 5 })])
      createMock.mockResolvedValue({ ...token({ id: 9, name: "ci-gate" }), token: "clv_newsecret" })
      revokeMock.mockResolvedValue(undefined)
      renderCard()
      fireEvent.click(await screen.findByRole("button", { name: "Rotate token ci-gate" }))
      fireEvent.click(await screen.findByRole("button", { name: "Revoke old token" }))
      expect(revokeMock).not.toHaveBeenCalled()
      const dialog = await screen.findByRole("alertdialog")
      fireEvent.click(within(dialog).getByRole("button", { name: "Revoke" }))
      await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("acme", 5))
      await waitFor(() => expect(screen.queryByRole("button", { name: "Revoke old token" })).not.toBeInTheDocument())
      // The new secret is still on screen until it is acknowledged.
      expect(screen.getByText("clv_newsecret")).toBeInTheDocument()
    })

    it("does not let Create and Rotate run at the same time, so one secret cannot replace another (#954)", async () => {
      listMock.mockResolvedValue([expiring()])
      createMock.mockReturnValue(new Promise(() => {}))
      renderCard()
      fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "other" } })

      // A pending rotation blocks Create...
      fireEvent.click(screen.getByRole("button", { name: "Rotate token ci-gate" }))
      await waitFor(() => expect(screen.getByRole("button", { name: "Rotate token ci-gate" })).toBeDisabled())
      expect(screen.getByRole("button", { name: /Create token|Creating/ })).toBeDisabled()
      cleanup()

      // ...and a pending create blocks Rotate.
      createMock.mockClear()
      renderCard()
      fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "other" } })
      fireEvent.click(screen.getByRole("button", { name: "Create token" }))
      await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1))
      expect(screen.getByRole("button", { name: "Rotate token ci-gate" })).toBeDisabled()
    })

    it("reports a failed rotation and creates nothing to revoke", async () => {
      listMock.mockResolvedValue([expiring()])
      createMock.mockRejectedValue(new Error("At most 20 active tokens per organization"))
      renderCard()
      fireEvent.click(await screen.findByRole("button", { name: "Rotate token ci-gate" }))
      expect(await screen.findByRole("alert")).toHaveTextContent("At most 20 active tokens per organization")
      expect(screen.queryByRole("button", { name: "Revoke old token" })).not.toBeInTheDocument()
    })

    it("marks the token a notification links to with ?token=", async () => {
      searchParams = new URLSearchParams("token=2")
      listMock.mockResolvedValue([token(), token({ id: 2, name: "linked" })])
      renderCard()
      const row = (await screen.findByText("linked")).closest("li")
      expect(row).toHaveAttribute("aria-current", "true")
      expect(screen.getByText("ci").closest("li")).not.toHaveAttribute("aria-current")
    })

    it("clears an expiry filter that would hide the token a notification links to", async () => {
      listMock.mockResolvedValue([token({ id: 1, name: "soon", expires_at: new Date(Date.now() + 3 * 86_400_000).toISOString() }), token({ id: 2, name: "never" })])
      const view = renderCard()
      await screen.findByText("never")
      fireEvent.change(screen.getByLabelText("Filter tokens by expiry"), { target: { value: "7" } })
      expect(screen.queryByText("never")).not.toBeInTheDocument()

      searchParams = new URLSearchParams("token=2")
      view.rerender(
        <QueryClientProvider client={new QueryClient()}>
          <ApiTokensCard orgLogin="acme" />
        </QueryClientProvider>,
      )

      expect((await screen.findByText("never")).closest("li")).toHaveAttribute("aria-current", "true")
    })
  })
})
