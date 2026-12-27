import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const listMock = vi.fn()
const createMock = vi.fn()
const updateMock = vi.fn()
const removeMock = vi.fn()
const testMock = vi.fn()
const announceMock = vi.fn()

const deliveriesMock = vi.fn()
const resendMock = vi.fn()
const digestMock = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: {
    orgs: { digest: (...a: unknown[]) => digestMock(...a) },
    notificationDestinations: {
      list: (...a: unknown[]) => listMock(...a),
      create: (...a: unknown[]) => createMock(...a),
      update: (...a: unknown[]) => updateMock(...a),
      remove: (...a: unknown[]) => removeMock(...a),
      test: (...a: unknown[]) => testMock(...a),
      announceOpenAlerts: (...a: unknown[]) => announceMock(...a),
      deliveries: (...a: unknown[]) => deliveriesMock(...a),
      resendDelivery: (...a: unknown[]) => resendMock(...a),
    },
  },
}))

import { NotificationDestinationsCard } from "@/components/notification-destinations-card"

const dest = (over: Record<string, unknown> = {}) => ({
  id: 1,
  kind: "slack",
  name: "#alerts",
  events: ["score_drop"],
  min_score_drop: 10,
  enabled: true,
  created_at: new Date().toISOString(),
  signed: false,
  recipients: null,
  ...over,
})

function renderCard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <NotificationDestinationsCard orgLogin="acme" />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  for (const m of [listMock, createMock, updateMock, removeMock, testMock, announceMock]) m.mockReset()
})
afterEach(cleanup)

describe("NotificationDestinationsCard", () => {
  it("lists destinations with kind, state and threshold, never a URL", async () => {
    listMock.mockResolvedValue([dest(), dest({ id: 2, name: "ops", kind: "generic", signed: true, enabled: false })])
    renderCard()
    expect(await screen.findByText("#alerts")).toBeInTheDocument()
    expect(screen.getByText(/Webhook · signed · paused/)).toBeInTheDocument()
    expect(screen.getAllByText(/fire at 10\+ points/)).toHaveLength(2)
  })

  it("explains why an auto-paused destination is off", async () => {
    listMock.mockResolvedValue([dest({ enabled: false, last_status: "paused", consecutive_failures: 10, last_error: "HTTP 404" })])
    renderCard()
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Paused after 10 failed sends in a row: HTTP 404. Fix the destination, then switch it back on.",
    )
  })

  it("explains a pause even when the failure count and reason were not recorded", async () => {
    listMock.mockResolvedValue([dest({ enabled: false, last_status: "paused", consecutive_failures: null, last_error: null })])
    renderCard()
    expect(await screen.findByRole("status")).toHaveTextContent("Paused after repeated failed sends in a row. Fix the destination")
  })

  it.each([
    ["! sandbox-*", "in all repositories except those matching sandbox-*"],
    ["!sandbox-*", "in all repositories except those matching sandbox-*"],
    [" !svc-legacy, svc-*, !svc-test ", "in repositories matching svc-* except those matching svc-legacy, svc-test"],
  ])("explains the saved repository filter %s", async (repo_glob, summary) => {
    listMock.mockResolvedValue([dest({ events: ["sla_breach"], repo_glob })])
    renderCard()
    expect((await screen.findByText(/Security alerts here are limited/)).textContent).toContain(summary)
  })

  it("says which security alerts a filtered destination is limited to", async () => {
    listMock.mockResolvedValue([dest({ events: ["new_critical_alert"], min_severity: "high", repo_glob: "api-*" })])
    renderCard()
    expect(await screen.findByText(/limited to high and above/)).toHaveTextContent("in repositories matching api-*")
    cleanup()
    listMock.mockResolvedValue([dest({ events: ["sla_breach"], min_severity: "critical" })])
    renderCard()
    expect(await screen.findByText(/limited to critical/)).toBeInTheDocument()
  })

  it("flags a destination whose last delivery failed, with the reason", async () => {
    listMock.mockResolvedValue([
      dest({ last_status: "failed", last_error: "HTTP 404", consecutive_failures: 3 }),
      dest({ id: 2, name: "healthy", last_status: "ok", consecutive_failures: 0 }),
    ])
    renderCard()
    await screen.findByText("#alerts")
    const badges = screen.getAllByRole("status")
    expect(badges).toHaveLength(1)
    expect(badges[0]).toHaveTextContent("Failing (3 in a row): HTTP 404")
  })

  it("flags a failing destination even without a failure count or reason", async () => {
    listMock.mockResolvedValue([dest({ last_status: "failed", last_error: null, consecutive_failures: 0 })])
    renderCard()
    await screen.findByText("#alerts")
    expect(screen.getByRole("status")).toHaveTextContent("Failing. Alerts to this destination are not being delivered.")
  })

  it("starts the form from a preset: sets the kind, focuses the name, and says what it needs (#2053)", async () => {
    listMock.mockResolvedValue([])
    digestMock.mockResolvedValue({ smtp_configured: true })
    renderCard()
    await screen.findByText(/No destinations yet/)
    const presets = within(screen.getByRole("group", { name: "Start from a preset" }))
    expect(presets.getAllByRole("button").map((b) => b.textContent)).toEqual(["Slack", "Microsoft Teams", "Email", "Generic webhook"])

    fireEvent.click(presets.getByRole("button", { name: "Microsoft Teams" }))
    expect(screen.getByLabelText("Type")).toHaveValue("teams")
    expect(screen.getByLabelText("Name")).toHaveFocus()
    expect(screen.getByText("Needs a Microsoft Teams incoming-webhook URL.")).toBeInTheDocument()

    await waitFor(() => expect(presets.getByRole("button", { name: "Email" })).toBeEnabled())
    fireEvent.click(presets.getByRole("button", { name: "Email" }))
    expect(screen.getByLabelText("Recipients")).toBeInTheDocument()
  })

  it("holds the Email preset back, and says why, only when the server has no SMTP (#2053)", async () => {
    listMock.mockResolvedValue([])
    digestMock.mockResolvedValue({ smtp_configured: false })
    renderCard()
    await screen.findByText(/No destinations yet/)
    await waitFor(() => expect(screen.getByRole("button", { name: "Email" })).toBeDisabled())
    expect(screen.getByText(/Email is off until an instance admin configures SMTP/)).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Slack" })).toBeEnabled()
  })

  it("leaves the Email preset available when SMTP status is unknown (#2053)", async () => {
    listMock.mockResolvedValue([])
    digestMock.mockRejectedValue(new Error("no digest"))
    renderCard()
    await screen.findByText(/No destinations yet/)
    expect(screen.getByRole("button", { name: "Email" })).toBeEnabled()
  })

  it("labels the row action as sending a real message (#2053)", async () => {
    listMock.mockResolvedValue([dest()])
    renderCard()
    const button = await screen.findByRole("button", { name: "Send a test to #alerts" })
    expect(button).toHaveTextContent("Send test message")
    expect(button).toHaveAttribute("title", "Posts a real message to this destination now")
  })

  it("adds a destination, then clears the credential fields", async () => {
    listMock.mockResolvedValue([])
    createMock.mockResolvedValue(dest())
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.click(screen.getByRole("button", { name: "Add a destination" }))
    expect(screen.getByLabelText("Name")).toHaveFocus()
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: " #sec " } })
    fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: " https://hooks.slack.com/x " } })
    fireEvent.click(screen.getByLabelText("New critical/high alert"))
    fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
    await waitFor(() => expect(createMock).toHaveBeenCalled())
    expect(createMock).toHaveBeenCalledWith("acme", {
      kind: "slack",
      name: "#sec",
      url: "https://hooks.slack.com/x",
      events: ["score_drop", "new_critical_alert"],
      min_score_drop: 10,
    })
    await waitFor(() => expect(screen.getByLabelText("Webhook URL")).toHaveValue(""))
  })

  it("offers to announce the open critical alerts after the first destination that listens for them", async () => {
    listMock.mockResolvedValue([])
    createMock.mockResolvedValue(dest())
    announceMock.mockResolvedValue({ announced: 3, truncated: false })
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "#sec" } })
    fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://hooks.slack.com/x" } })
    fireEvent.click(screen.getByLabelText("New critical/high alert"))
    fireEvent.click(screen.getByRole("button", { name: "Add destination" }))

    fireEvent.click(await screen.findByRole("button", { name: "Announce open alerts" }))

    await waitFor(() => expect(announceMock).toHaveBeenCalledWith("acme"))
    expect(await screen.findByText("Sent 3 open alerts.")).toBeInTheDocument()
  })

  it("refreshes this org's activity log after announcing, not only the workspace audit log (#1690)", async () => {
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries")
    try {
      listMock.mockResolvedValue([])
      createMock.mockResolvedValue(dest())
      announceMock.mockResolvedValue({ announced: 1, truncated: false })
      renderCard()
      await screen.findByText(/No destinations yet/)
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "#sec" } })
      fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://hooks.slack.com/x" } })
      fireEvent.click(screen.getByLabelText("New critical/high alert"))
      fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
      fireEvent.click(await screen.findByRole("button", { name: "Announce open alerts" }))
      await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["org-audit", "acme"] }))
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["audit"] })
    } finally {
      invalidate.mockRestore()
    }
  })

  it("words the announce result for one alert and for a truncated batch, and for none", async () => {
    const addFirst = async () => {
      listMock.mockResolvedValue([])
      createMock.mockResolvedValue(dest())
      renderCard()
      await screen.findByText(/No destinations yet/)
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "#sec" } })
      fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://hooks.slack.com/x" } })
      fireEvent.click(screen.getByLabelText("New critical/high alert"))
      fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
      fireEvent.click(await screen.findByRole("button", { name: "Announce open alerts" }))
    }
    announceMock.mockResolvedValue({ announced: 1, truncated: true })
    await addFirst()
    expect(await screen.findByText("Sent 1 open alert (the oldest; more are open).")).toBeInTheDocument()
    cleanup()
    announceMock.mockResolvedValue({ announced: 0, truncated: false })
    await addFirst()
    expect(await screen.findByText("No critical or high alerts are open right now.")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Done" }))
    expect(screen.queryByRole("status")).not.toBeInTheDocument()
  })

  it("shows why the announce failed and lets the offer be dismissed", async () => {
    listMock.mockResolvedValue([])
    createMock.mockResolvedValue(dest())
    announceMock.mockRejectedValue(new Error("GitHub API error: 403"))
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "#sec" } })
    fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://hooks.slack.com/x" } })
    fireEvent.click(screen.getByLabelText("New critical/high alert"))
    fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
    fireEvent.click(await screen.findByRole("button", { name: "Announce open alerts" }))
    expect(await screen.findByText(/Couldn.t send: GitHub API error: 403/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "No thanks" }))
    expect(screen.queryByRole("button", { name: "Announce open alerts" })).not.toBeInTheDocument()
  })

  it("does not offer it while the destination list has not loaded, since existing ones are unknown", async () => {
    listMock.mockReturnValue(new Promise(() => {}))
    createMock.mockResolvedValue(dest())
    renderCard()
    fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "#sec" } })
    fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://hooks.slack.com/x" } })
    fireEvent.click(screen.getByLabelText("New critical/high alert"))
    fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
    await waitFor(() => expect(createMock).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByLabelText("Webhook URL")).toHaveValue(""))
    expect(screen.queryByRole("button", { name: "Announce open alerts" })).not.toBeInTheDocument()
  })

  it("does not offer it when the destination ignores new critical alerts, or is not the first", async () => {
    listMock.mockResolvedValue([])
    createMock.mockResolvedValue(dest())
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "#sec" } })
    fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://hooks.slack.com/x" } })
    fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
    await waitFor(() => expect(createMock).toHaveBeenCalled())
    expect(screen.queryByRole("button", { name: "Announce open alerts" })).not.toBeInTheDocument()
    cleanup()

    listMock.mockResolvedValue([dest()])
    renderCard()
    await screen.findByText("#alerts")
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "#second" } })
    fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://hooks.slack.com/y" } })
    fireEvent.click(within(screen.getByLabelText("Name").closest("form")!).getByLabelText("New critical/high alert"))
    fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(2))
    expect(screen.queryByRole("button", { name: "Announce open alerts" })).not.toBeInTheDocument()
  })

  it("won't add a destination with no events selected", async () => {
    listMock.mockResolvedValue([])
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "#sec" } })
    fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://hooks.slack.com/x" } })
    expect(screen.getByRole("button", { name: "Add destination" })).toBeEnabled()
    fireEvent.click(screen.getByLabelText("Security score drops"))
    expect(screen.getByRole("button", { name: "Add destination" })).toBeDisabled()
  })

  it("blocks an email destination with more than 10 recipients", async () => {
    listMock.mockResolvedValue([])
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "email" } })
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "mail" } })
    const many = (n: number) => Array.from({ length: n }, (_, i) => `u${i}@e.com`).join(", ")
    fireEvent.change(screen.getByLabelText("Recipients"), { target: { value: many(10) } })
    expect(screen.getByRole("button", { name: "Add destination" })).toBeEnabled()
    fireEvent.change(screen.getByLabelText("Recipients"), { target: { value: many(11) } })
    expect(screen.getByRole("button", { name: "Add destination" })).toBeDisabled()
    expect(screen.getByRole("alert")).toHaveTextContent("At most 10 recipients")
  })

  it("sends recipients for an email destination and shows the API's validation message", async () => {
    listMock.mockResolvedValue([])
    createMock.mockRejectedValue(new Error("Recipients must be verified members of this organization: x@e.com"))
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "email" } })
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "mail" } })
    fireEvent.change(screen.getByLabelText("Recipients"), { target: { value: "x@e.com, y@e.com" } })
    fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
    expect(await screen.findByText(/Recipients must be verified members/)).toBeInTheDocument()
    expect(createMock.mock.calls[0][1].recipients).toEqual(["x@e.com", "y@e.com"])
  })

  it("toggles enabled and events through update", async () => {
    listMock.mockResolvedValue([dest()])
    updateMock.mockResolvedValue(dest({ enabled: false }))
    renderCard()
    await screen.findByText("#alerts")
    fireEvent.click(screen.getByLabelText("Enabled: #alerts"))
    await waitFor(() => expect(updateMock).toHaveBeenCalledWith("acme", 1, { enabled: false }))
    const events = screen.getByRole("group", { name: "Events for #alerts" })
    fireEvent.click(within(events).getByLabelText("Automation failed"))
    await waitFor(() => expect(updateMock).toHaveBeenCalledWith("acme", 1, { add_events: ["automation_failed"] }))
  })

  it("shows the test-send result on its own row", async () => {
    listMock.mockResolvedValue([dest(), dest({ id: 2, name: "other" })])
    testMock.mockResolvedValue({ ok: false, detail: "Delivery failed; see the audit log" })
    renderCard()
    await screen.findByText("#alerts")
    fireEvent.click(screen.getByRole("button", { name: "Send a test to #alerts" }))
    expect(await screen.findByText(/Delivery failed; see the audit log/)).toBeInTheDocument()
    expect(testMock).toHaveBeenCalledWith("acme", 1)
    expect(screen.getAllByRole("status")).toHaveLength(1)
  })

  it("deletes only after confirming", async () => {
    listMock.mockResolvedValue([dest()])
    removeMock.mockResolvedValue(undefined)
    renderCard()
    await screen.findByText("#alerts")
    fireEvent.click(screen.getByRole("button", { name: "Delete #alerts" }))
    expect(removeMock).not.toHaveBeenCalled()
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Delete" }))
    await waitFor(() => expect(removeMock).toHaveBeenCalledWith("acme", 1))
  })

  it("shows a load error and retries it", async () => {
    listMock.mockRejectedValueOnce(new Error("boom"))
    listMock.mockResolvedValue([dest()])
    renderCard()
    expect(await screen.findByText(/Couldn't load destinations: boom/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("#alerts")).toBeInTheDocument()
  })

  it("lists an email destination's recipients", async () => {
    listMock.mockResolvedValue([dest({ kind: "email", recipients: ["a@e.com", "b@e.com"] })])
    renderCard()
    expect(await screen.findByText("a@e.com, b@e.com")).toBeInTheDocument()
  })

  it("sends the signing secret only for a generic webhook", async () => {
    listMock.mockResolvedValue([])
    createMock.mockResolvedValue(dest({ kind: "generic" }))
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "generic" } })
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "hook" } })
    fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://example.com/h" } })
    fireEvent.change(screen.getByLabelText("Signing secret (optional)"), { target: { value: "s3cret" } })
    fireEvent.change(screen.getByLabelText("Score-drop threshold (points)"), { target: { value: "20" } })
    fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
    await waitFor(() => expect(createMock).toHaveBeenCalled())
    expect(createMock.mock.calls[0][1]).toMatchObject({ kind: "generic", url: "https://example.com/h", secret: "s3cret", min_score_drop: 20 })
    await waitFor(() => expect(screen.getByLabelText("Signing secret (optional)")).toHaveValue(""))
  })

  it("reports a failed update, test-send and delete on the row", async () => {
    listMock.mockResolvedValue([dest()])
    updateMock.mockRejectedValue(new Error("nope"))
    testMock.mockRejectedValue(new Error("unreachable"))
    removeMock.mockRejectedValue(new Error("locked"))
    renderCard()
    await screen.findByText("#alerts")
    fireEvent.click(screen.getByLabelText("Enabled: #alerts"))
    expect(await screen.findByText(/Couldn't update: nope/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Send a test to #alerts" }))
    expect(await screen.findByText(/Test failed: unreachable/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Delete #alerts" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Delete" }))
    expect(await screen.findByText(/Couldn't delete: locked/)).toBeInTheDocument()
  })

  it("shows a successful test-send result", async () => {
    listMock.mockResolvedValue([dest()])
    testMock.mockResolvedValue({ ok: true, detail: "Delivered" })
    renderCard()
    await screen.findByText("#alerts")
    fireEvent.click(screen.getByRole("button", { name: "Send a test to #alerts" }))
    expect(await screen.findByText(/Delivered/)).toBeInTheDocument()
  })

  it("keeps the rows when a background refetch fails", async () => {
    listMock.mockResolvedValueOnce([dest()]).mockRejectedValue(new Error("later"))
    updateMock.mockResolvedValue(dest({ enabled: false }))
    renderCard()
    await screen.findByText("#alerts")
    fireEvent.click(screen.getByLabelText("Enabled: #alerts"))
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2))
    expect(screen.getByText("#alerts")).toBeInTheDocument()
    expect(screen.queryByText(/Couldn't load destinations/)).not.toBeInTheDocument()
  })

  it("reloads the list after a failed update or delete, so the row never shows stale state", async () => {
    listMock.mockResolvedValue([dest()])
    updateMock.mockRejectedValue(new Error("lost"))
    removeMock.mockRejectedValue(new Error("lost"))
    renderCard()
    await screen.findByText("#alerts")
    fireEvent.click(screen.getByLabelText("Enabled: #alerts"))
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2))
    fireEvent.click(screen.getByRole("button", { name: "Delete #alerts" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Delete" }))
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(3))
  })

  it("keeps Add disabled for an email destination whose recipients parse to nothing", async () => {
    listMock.mockResolvedValue([])
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.change(screen.getByLabelText("Type"), { target: { value: "email" } })
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "mail" } })
    fireEvent.change(screen.getByLabelText("Recipients"), { target: { value: " , ," } })
    expect(screen.getByRole("button", { name: "Add destination" })).toBeDisabled()
    fireEvent.change(screen.getByLabelText("Recipients"), { target: { value: "a@e.com" } })
    expect(screen.getByRole("button", { name: "Add destination" })).toBeEnabled()
  })

  it("reloads the list after a failed create, so a create whose response was lost shows up before a retry", async () => {
    listMock.mockResolvedValueOnce([]).mockResolvedValue([dest({ name: "#sec" })])
    createMock.mockRejectedValue(new Error("network"))
    renderCard()
    await screen.findByText(/No destinations yet/)
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "#sec" } })
    fireEvent.change(screen.getByLabelText("Webhook URL"), { target: { value: "https://hooks.slack.com/x" } })
    fireEvent.click(screen.getByRole("button", { name: "Add destination" }))
    expect(await screen.findByText("#sec", { selector: "p, span" })).toBeInTheDocument()
    expect(listMock).toHaveBeenCalledTimes(2)
  })

  describe("editing in place (#950)", () => {
    const openEdit = async (d: Record<string, unknown> = {}) => {
      listMock.mockResolvedValue([dest(d)])
      renderCard()
      fireEvent.click(await screen.findByRole("button", { name: /^Edit / }))
      return screen.getByRole("form", { name: /^Edit / })
    }

    it("sends only the changed fields and leaves the write-only URL alone when blank", async () => {
      updateMock.mockResolvedValue(dest())
      const form = await openEdit()
      const save = within(form).getByRole("button", { name: "Save changes" })
      expect(save).toBeDisabled()
      fireEvent.change(within(form).getByLabelText("Name"), { target: { value: " #renamed " } })
      fireEvent.change(within(form).getByLabelText("Score-drop threshold (points)"), { target: { value: "25" } })
      fireEvent.click(save)
      await waitFor(() => expect(updateMock).toHaveBeenCalledWith("acme", 1, { name: "#renamed", min_score_drop: 25 }))
      await waitFor(() => expect(screen.queryByRole("form", { name: /^Edit / })).not.toBeInTheDocument())
    })

    it("explains exclusions and saves a mixed repository filter", async () => {
      updateMock.mockResolvedValue(dest())
      const form = await openEdit({ events: ["sla_breach"] })
      const input = within(form).getByLabelText("Only these repositories")
      expect(input).toHaveAccessibleDescription(/!sandbox-.*all other repositories/i)
      fireEvent.change(input, { target: { value: "svc-*,!svc-legacy" } })
      fireEvent.click(within(form).getByRole("button", { name: "Save changes" }))
      await waitFor(() => expect(updateMock).toHaveBeenCalledWith("acme", 1, { repo_glob: "svc-*,!svc-legacy" }))
    })

    it("subscribes to repository visibility changes", async () => {
      listMock.mockResolvedValue([dest()])
      updateMock.mockResolvedValue(dest({ events: ["score_drop", "repo_made_public"] }))
      renderCard()
      const events = await screen.findByRole("group", { name: "Events for #alerts" })
      fireEvent.click(within(events).getByLabelText("Repository made public"))
      await waitFor(() => expect(updateMock).toHaveBeenCalledWith("acme", 1, { add_events: ["repo_made_public"] }))
    })

    it("sets and clears the alert filters, sending null to clear (#1350)", async () => {
      updateMock.mockResolvedValue(dest())
      const form = await openEdit({ events: ["new_critical_alert"] })
      fireEvent.change(within(form).getByLabelText("Minimum alert severity"), { target: { value: "critical" } })
      fireEvent.change(within(form).getByLabelText("Only these repositories"), { target: { value: " api-* " } })
      fireEvent.click(within(form).getByRole("button", { name: "Save changes" }))
      await waitFor(() => expect(updateMock).toHaveBeenCalledWith("acme", 1, { min_severity: "critical", repo_glob: "api-*" }))
    })

    it("clears a stored filter with null and explains an active one on the row (#1350)", async () => {
      updateMock.mockResolvedValue(dest())
      const form = await openEdit({ events: ["sla_breach"], min_severity: "high", repo_glob: "api-*" })
      fireEvent.change(within(form).getByLabelText("Minimum alert severity"), { target: { value: "" } })
      fireEvent.change(within(form).getByLabelText("Only these repositories"), { target: { value: "" } })
      fireEvent.click(within(form).getByRole("button", { name: "Save changes" }))
      await waitFor(() => expect(updateMock).toHaveBeenCalledWith("acme", 1, { min_severity: null, repo_glob: null }))
    })

    it("tells the admin what an active filter drops (#1350)", async () => {
      listMock.mockResolvedValue([dest({ events: ["new_critical_alert"], min_severity: "high", repo_glob: "api-*" })])
      renderCard()
      expect(await screen.findByText(/limited to high and above in repositories matching api-\*/)).toBeInTheDocument()
    })

    it("rotates the URL and the signing secret of a webhook, never prefilled", async () => {
      updateMock.mockResolvedValue(dest())
      const form = await openEdit({ kind: "generic", signed: true })
      expect(within(form).getByLabelText("New webhook URL")).toHaveValue("")
      expect(within(form).getByLabelText("New signing secret")).toHaveValue("")
      fireEvent.change(within(form).getByLabelText("New webhook URL"), { target: { value: " https://hooks.example/new " } })
      fireEvent.change(within(form).getByLabelText("New signing secret"), { target: { value: "s3cret" } })
      fireEvent.click(within(form).getByRole("button", { name: "Save changes" }))
      await waitFor(() =>
        expect(updateMock).toHaveBeenCalledWith("acme", 1, { url: "https://hooks.example/new", secret: "s3cret" }),
      )
    })

    it("removes a webhook's signing secret only through the explicit checkbox", async () => {
      updateMock.mockResolvedValue(dest())
      const form = await openEdit({ kind: "generic", signed: true })
      expect(within(form).getByRole("button", { name: "Save changes" })).toBeDisabled()
      fireEvent.click(within(form).getByLabelText("Remove the signing secret (send unsigned)"))
      expect(within(form).getByLabelText("New signing secret")).toBeDisabled()
      fireEvent.click(within(form).getByRole("button", { name: "Save changes" }))
      await waitFor(() => expect(updateMock).toHaveBeenCalledWith("acme", 1, { remove_secret: true }))
    })

    it("offers no remove-secret option for an unsigned webhook", async () => {
      const form = await openEdit({ kind: "generic", signed: false })
      expect(within(form).queryByLabelText("Remove the signing secret (send unsigned)")).not.toBeInTheDocument()
    })

    it("edits an email destination's recipients and rejects an empty list", async () => {
      updateMock.mockResolvedValue(dest())
      const form = await openEdit({ kind: "email", recipients: ["a@e.com", "b@e.com"] })
      const recipients = within(form).getByLabelText("Recipients")
      expect(recipients).toHaveValue("a@e.com, b@e.com")
      expect(within(form).queryByLabelText("New webhook URL")).not.toBeInTheDocument()
      fireEvent.change(recipients, { target: { value: " , " } })
      expect(within(form).getByRole("button", { name: "Save changes" })).toBeDisabled()
      fireEvent.change(recipients, { target: { value: "a@e.com c@e.com" } })
      fireEvent.click(within(form).getByRole("button", { name: "Save changes" }))
      await waitFor(() => expect(updateMock).toHaveBeenCalledWith("acme", 1, { recipients: ["a@e.com", "c@e.com"] }))
    })

    it("blocks saving an email destination with more than 10 recipients", async () => {
      const form = await openEdit({ kind: "email", recipients: ["a@e.com"] })
      const many = Array.from({ length: 11 }, (_, i) => `u${i}@e.com`).join(", ")
      fireEvent.change(within(form).getByLabelText("Recipients"), { target: { value: many } })
      expect(within(form).getByRole("button", { name: "Save changes" })).toBeDisabled()
      expect(within(form).getByRole("alert")).toHaveTextContent("At most 10 recipients")
    })

    it("blocks an out-of-range threshold or empty name", async () => {
      const form = await openEdit()
      const save = within(form).getByRole("button", { name: "Save changes" })
      fireEvent.change(within(form).getByLabelText("Score-drop threshold (points)"), { target: { value: "0" } })
      expect(save).toBeDisabled()
      fireEvent.change(within(form).getByLabelText("Score-drop threshold (points)"), { target: { value: "20" } })
      expect(save).toBeEnabled()
      fireEvent.change(within(form).getByLabelText("Name"), { target: { value: "  " } })
      expect(save).toBeDisabled()
    })

    it("keeps the form open with the server's error when the save fails, and Cancel closes it", async () => {
      updateMock.mockRejectedValue(new Error("Recipient x@e.com is not a verified member"))
      const form = await openEdit()
      fireEvent.change(within(form).getByLabelText("Name"), { target: { value: "other" } })
      fireEvent.click(within(form).getByRole("button", { name: "Save changes" }))
      expect(await within(form).findByRole("alert")).toHaveTextContent("not a verified member")
      expect(screen.getAllByRole("alert")).toHaveLength(1)
      fireEvent.click(within(form).getByRole("button", { name: "Cancel" }))
      expect(screen.queryByRole("form", { name: /^Edit / })).not.toBeInTheDocument()
    })
  })
})

describe("NotificationDestinationsCard bulk delete (#1126)", () => {
  it("deletes the selected destinations after one confirm", async () => {
    listMock.mockResolvedValue([dest({ id: 1, name: "#a" }), dest({ id: 2, name: "#b" }), dest({ id: 3, name: "#c" })])
    removeMock.mockResolvedValue(undefined)
    renderCard()
    fireEvent.click(await screen.findByLabelText("Select destination #a"))
    fireEvent.click(screen.getByLabelText("Select destination #c"))
    fireEvent.click(screen.getByRole("button", { name: "Delete selected (2)" }))
    expect(removeMock).not.toHaveBeenCalled()
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Delete" }))

    await waitFor(() => expect(removeMock).toHaveBeenCalledTimes(2))
    expect(removeMock.mock.calls.map((c) => c[1]).sort()).toEqual([1, 3])
  })
})


describe("delivery history", () => {
  const failed = { id: 7, at: "2026-12-01T10:00:00Z", event: "score_drop", ok: false, detail: "HTTP 500", can_resend: true, resend_of: null }

  it("lists attempts and resends a failed one", async () => {
    listMock.mockResolvedValue([dest()])
    deliveriesMock.mockResolvedValue([failed, { ...failed, id: 6, ok: true, detail: "HTTP 200", can_resend: false }])
    resendMock.mockResolvedValue({ ok: true, detail: "Delivered" })
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: "Delivery history" }))
    expect(await screen.findByText("failed (HTTP 500)")).toBeInTheDocument()
    expect(screen.getAllByRole("button", { name: /^Resend/ })).toHaveLength(1)
    fireEvent.click(screen.getByRole("button", { name: /^Resend/ }))
    await waitFor(() => expect(resendMock).toHaveBeenCalledWith("acme", 1, 7))
    expect(await screen.findByText("Resend: Delivered")).toBeInTheDocument()
  })

  it("offers no resend for a message that was not kept", async () => {
    listMock.mockResolvedValue([dest()])
    deliveriesMock.mockResolvedValue([{ ...failed, can_resend: false }])
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: "Delivery history" }))
    await screen.findByText("failed (HTTP 500)")
    expect(screen.queryByRole("button", { name: /^Resend/ })).toBeNull()
  })

  it("shows an error, then an empty state, and marks a resend in the history", async () => {
    listMock.mockResolvedValue([dest()])
    deliveriesMock.mockRejectedValueOnce(new Error("history down"))
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: "Delivery history" }))
    expect(await screen.findByText(/Couldn't load the history: history down/)).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: "Hide delivery history" }))
    deliveriesMock.mockResolvedValue([])
    fireEvent.click(screen.getByRole("button", { name: "Delivery history" }))
    expect(await screen.findByText("Nothing has been sent to this destination yet.")).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: "Hide delivery history" }))
    deliveriesMock.mockResolvedValue([{ ...failed, resend_of: 3 }])
    fireEvent.click(screen.getByRole("button", { name: "Delivery history" }))
    expect(await screen.findByText("resend")).toBeInTheDocument()
  })

  it("refreshes the history after a test send and the destination list after a resend", async () => {
    listMock.mockResolvedValue([dest()])
    deliveriesMock.mockResolvedValue([failed])
    testMock.mockResolvedValue({ ok: true, detail: "ok" })
    resendMock.mockResolvedValue({ ok: true, detail: "Delivered" })
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: "Delivery history" }))
    await screen.findByText("failed (HTTP 500)")
    const listBeforeTest = listMock.mock.calls.length
    const historyCalls = deliveriesMock.mock.calls.length
    fireEvent.click(screen.getByRole("button", { name: /^Send a test/ }))
    await waitFor(() => expect(deliveriesMock.mock.calls.length).toBeGreaterThan(historyCalls))
    // The test send refreshes the list too; let that settle so the resend is measured on its own.
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(listBeforeTest))
    await waitFor(() => expect(screen.getByRole("button", { name: /^Send a test/ })).not.toBeDisabled())
    const listBeforeResend = listMock.mock.calls.length
    fireEvent.click(screen.getByRole("button", { name: /^Resend/ }))
    await waitFor(() => expect(resendMock).toHaveBeenCalled())
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(listBeforeResend))
  })

  it("shows a failed resend, whether the destination refused it or the request failed", async () => {
    listMock.mockResolvedValue([dest()])
    deliveriesMock.mockResolvedValue([failed])
    resendMock.mockResolvedValueOnce({ ok: false, detail: "HTTP 500" })
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: "Delivery history" }))
    fireEvent.click(await screen.findByRole("button", { name: /^Resend/ }))
    expect(await screen.findByText("Resend: HTTP 500")).toBeInTheDocument()

    resendMock.mockRejectedValueOnce(new Error("offline"))
    fireEvent.click(screen.getByRole("button", { name: /^Resend/ }))
    expect(await screen.findByText("Resend failed: offline")).toBeInTheDocument()
  })
})
