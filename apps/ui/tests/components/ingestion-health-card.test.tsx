import { exactTime } from "@/lib/format"
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const healthMock = vi.fn()
const droppedMock = vi.fn()
const reprocessMock = vi.fn()
const loopsMock = vi.fn()
const rejectionsMock = vi.fn()
vi.mock("@/lib/api/client", () => ({
  api: {
    ingestionHealth: (...a: unknown[]) => healthMock(...a),
    droppedDeliveries: (...a: unknown[]) => droppedMock(...a),
    reprocessDelivery: (...a: unknown[]) => reprocessMock(...a),
    backgroundLoops: () => loopsMock(),
    webhookRejections: () => rejectionsMock(),
  },
}))

import { IngestionHealthCard } from "@/components/ingestion-health-card"

const ago = (ms: number) => new Date(Date.now() - ms).toISOString()
const health = (over: Record<string, unknown> = {}) => ({
  has_deliveries: true,
  has_webhook_deliveries: true,
  last_received_at: ago(5 * 60_000),
  last_processed_at: ago(6 * 60_000),
  window_hours: 24,
  received: 40,
  queue_failed: 0,
  queue_abandoned: 0,
  dropped: 0,
  pending: 1,
  backlog: 1,
  oldest_backlog_at: ago(2 * 60_000),
  loss_lookback_days: 30,
  lost_recent: 0,
  last_backfill_at: ago(3 * 3_600_000),
  last_membership_reconcile_at: ago(3_600_000),
  ...over,
})

function renderCard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <IngestionHealthCard orgLogin="acme" />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  healthMock.mockReset()
  droppedMock.mockReset().mockResolvedValue([])
  reprocessMock.mockReset()
  // A non-admin: the endpoint answers 403 and the loops section stays out of the card.
  loopsMock.mockReset().mockRejectedValue(Object.assign(new Error("Workspace admin access required"), { status: 403 }))
  rejectionsMock.mockReset().mockRejectedValue(Object.assign(new Error("Workspace admin access required"), { status: 403 }))
})
afterEach(cleanup)

describe("IngestionHealthCard", () => {
  it("shows GitHub API quota for each installation", async () => {
    healthMock.mockResolvedValue(
      health({
        github_api_quota: [
          {
            account_login: "acme",
            status: "available",
            remaining: 417,
            limit: 5000,
            reset_at: "2027-01-01T12:00:00Z",
          },
          {
            account_login: "beta",
            status: "no_limit",
            remaining: null,
            limit: null,
            reset_at: null,
          },
          {
            account_login: "gamma",
            status: "not_available",
            remaining: null,
            limit: null,
            reset_at: null,
          },
        ],
      }),
    )

    renderCard()

    expect(await screen.findByText("GitHub API quota")).toBeInTheDocument()
    expect(screen.getByText("acme:")).toBeInTheDocument()
    expect(screen.getByText("417 / 5000 remaining")).toBeInTheDocument()
    expect(screen.getByText("No API rate limit")).toBeInTheDocument()
    expect(screen.getByText("gamma:")).toBeInTheDocument()
  })

  it("shows unavailable when no GitHub API quota is returned", async () => {
    healthMock.mockResolvedValue(
      health({ github_api_quota: [] }),
    )

    renderCard()

    expect(await screen.findByText("Not available")).toBeInTheDocument()
  })


  it("shows retained webhook times without another request", async () => {
    const fixedNow = Date.parse("2027-01-02T12:00:00Z")
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(fixedNow)
    const pushReceivedAt = new Date(fixedNow - 17 * 60_000).toISOString()
    const memberReceivedAt = new Date(fixedNow - 23 * 60_000).toISOString()

    healthMock.mockResolvedValue(health({
      last_received_by_event_type: {
        push: pushReceivedAt,
        member: memberReceivedAt,
      },
    }))
    renderCard()

    expect(await screen.findByText(/retained webhook history/)).toBeInTheDocument()
    expect(screen.getByText("push").nextElementSibling).toHaveTextContent("17 minutes ago")
    expect(screen.getByText("member").nextElementSibling).toHaveTextContent("23 minutes ago")
    expect(healthMock).toHaveBeenCalledTimes(1)
    expect(droppedMock).not.toHaveBeenCalled()
    nowSpy.mockRestore()
  })

  it.each([undefined, {}])("handles absent or empty event history (%j)", async (history) => {
    healthMock.mockResolvedValue(health({ last_received_by_event_type: history }))
    renderCard()

    await screen.findByText("Last webhook received")
    expect(screen.queryByText(/retained webhook history/)).toBeNull()
  })

  it("shows a healthy org's times and counts", async () => {
    healthMock.mockResolvedValue(health())
    renderCard()

    expect(await screen.findByText("Webhook deliveries are arriving and being processed.")).toBeInTheDocument()
    expect(healthMock).toHaveBeenCalledWith("acme")
    expect(screen.getByText("5 minutes ago")).toBeInTheDocument()
    expect(screen.getByText(/40 received · 1 waiting · 0 failed to queue · 0 abandoned · 0 dropped/)).toBeInTheDocument()
    expect(screen.getByText("3 hours ago")).toBeInTheDocument()
  })

  it("says history may be incomplete when the last backfill was capped (#1092)", async () => {
    healthMock.mockResolvedValue(health({ backfill_incomplete_reason: "private repositories beyond the 50 most recently pushed were not read" }));
    renderCard();

    expect(await screen.findByText(/History may be incomplete: private repositories beyond the 50/)).toBeInTheDocument();
  });

  it("hints that the webhook may not be configured when nothing has ever arrived", async () => {
    healthMock.mockResolvedValue(
      health({ has_deliveries: false, has_webhook_deliveries: false, last_received_at: null, last_processed_at: null, received: 0, pending: 0, last_backfill_at: null, last_membership_reconcile_at: null }),
    )
    renderCard()

    expect(await screen.findByText(/No webhook delivery has ever arrived/)).toBeInTheDocument()
    expect(screen.getByText(/webhook URL and secret/)).toBeInTheDocument()
    expect(screen.getAllByText("never").length).toBeGreaterThanOrEqual(2)
  })

  it("does not call rollup-only activity a webhook delivery", async () => {
    healthMock.mockResolvedValue(health({ has_webhook_deliveries: false }))
    renderCard()

    expect(await screen.findByText(/no webhook delivery is on record/)).toBeInTheDocument()
    expect(screen.getByText("Last event data")).toBeInTheDocument()
    expect(screen.queryByText("Last webhook received")).not.toBeInTheDocument()
    expect(screen.queryByText("Webhook deliveries are arriving and being processed.")).not.toBeInTheDocument()
  })

  it("warns when deliveries were lost in the window", async () => {
    healthMock.mockResolvedValue(health({ queue_failed: 2, dropped: 1 }))
    renderCard()

    expect(await screen.findByText(/3 webhook deliveries were lost in the last 24 hours/)).toBeInTheDocument()
  })

  it("singular wording for one lost delivery", async () => {
    healthMock.mockResolvedValue(health({ dropped: 1 }))
    renderCard()
    expect(await screen.findByText(/1 webhook delivery was lost/)).toBeInTheDocument()
  })

  it("flags a backlog the worker has not touched for over 15 minutes, even past the 24h window", async () => {
    healthMock.mockResolvedValue(health({ pending: 0, backlog: 4, oldest_backlog_at: ago(3 * 86_400_000) }))
    renderCard()
    expect(await screen.findByText(/4 webhook deliveries have been waiting for the worker since 3 days ago/)).toBeInTheDocument()
  })

  it("singular wording for a single stale delivery", async () => {
    healthMock.mockResolvedValue(health({ backlog: 1, oldest_backlog_at: ago(3_600_000) }))
    renderCard()
    expect(await screen.findByText(/1 webhook delivery has been waiting/)).toBeInTheDocument()
  })

  it("keeps reporting permanent losses for the longer lookback", async () => {
    healthMock.mockResolvedValue(health({ lost_recent: 2 }))
    renderCard()
    expect(await screen.findByText(/2 webhook deliveries were permanently lost in the last 30 days/)).toBeInTheDocument()
  })

  it("keeps reporting a permanent loss next to a stale backlog", async () => {
    healthMock.mockResolvedValue(health({ backlog: 1, oldest_backlog_at: ago(3_600_000), lost_recent: 2 }))
    renderCard()
    const status = await screen.findByRole("status")
    expect(status).toHaveTextContent(/1 webhook delivery has been waiting/)
    expect(status).toHaveTextContent(/2 webhook deliveries were permanently lost in the last 30 days/)
  })

  it("singular wording for one permanent loss", async () => {
    healthMock.mockResolvedValue(health({ lost_recent: 1 }))
    renderCard()
    expect(await screen.findByText(/1 webhook delivery was permanently lost/)).toBeInTheDocument()
  })

  it("shows a load error with a retry", async () => {
    healthMock.mockRejectedValueOnce(new Error("nope")).mockResolvedValue(health())
    renderCard()

    expect(await screen.findByText(/Couldn't load ingestion health: nope/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: /retry/i }))
    expect(await screen.findByText("Webhook deliveries are arriving and being processed.")).toBeInTheDocument()
  })

  it("lists why each delivery was dropped and reprocesses one on request (#1415)", async () => {
    healthMock.mockResolvedValue(health({ dropped: 2, lost_recent: 2 }))
    droppedMock.mockResolvedValue([
      { id: 7, event_type: "push", received_at: ago(3_600_000), drop_reason: "missing_fields", drop_error: "No repository.full_name", reprocessable: true },
      { id: 6, event_type: "member", received_at: ago(7_200_000), drop_reason: null, drop_error: null, reprocessable: false },
    ])
    reprocessMock.mockResolvedValue({})
    renderCard()

    expect(await screen.findByText("Missing required fields: No repository.full_name")).toBeInTheDocument()
    expect(screen.getByText("Reason not recorded")).toBeInTheDocument()
    expect(droppedMock).toHaveBeenCalledWith("acme")

    expect(screen.queryByRole("button", { name: "Reprocess member delivery 6" })).toBeNull() // no reason recorded: not offered
    fireEvent.click(screen.getByRole("button", { name: "Reprocess push delivery 7" }))
    await vi.waitFor(() => expect(reprocessMock).toHaveBeenCalledWith("acme", 7))
  })

  it("does not ask for dropped deliveries when none were lost", async () => {
    healthMock.mockResolvedValue(health())
    renderCard()
    await screen.findByText("Webhook deliveries are arriving and being processed.")
    expect(droppedMock).not.toHaveBeenCalled()
    expect(screen.queryByText("Dropped deliveries")).toBeNull()
  })

  it("shows why a reprocess failed", async () => {
    healthMock.mockResolvedValue(health({ dropped: 1, lost_recent: 1 }))
    droppedMock.mockResolvedValue([{ id: 7, event_type: "push", received_at: ago(60_000), drop_reason: "too_many_failures", drop_error: "boom", reprocessable: true }])
    reprocessMock.mockRejectedValueOnce(new Error("The queue is unavailable; try again shortly"))
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Reprocess push delivery 7" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("The queue is unavailable; try again shortly")
  })

  it("says so when the dropped deliveries cannot be loaded", async () => {
    healthMock.mockResolvedValue(health({ dropped: 1, lost_recent: 1 }))
    droppedMock.mockRejectedValue(new Error("boom"))
    renderCard()
    expect(await screen.findByText(/Couldn.t load the dropped deliveries: boom/)).toBeInTheDocument()
  })

  it("names a delivery with no recorded reason and shows Queuing while a reprocess runs", async () => {
    healthMock.mockResolvedValue(health({ dropped: 1, lost_recent: 1 }))
    droppedMock.mockResolvedValue([{ id: 9, event_type: "push", received_at: ago(60_000), drop_reason: null, drop_error: null, reprocessable: true }])
    reprocessMock.mockReturnValue(new Promise(() => {}))
    renderCard()
    expect(await screen.findByText("Reason not recorded")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Reprocess push delivery 9" }))
    expect(await screen.findByText("Queuing…")).toBeInTheDocument()
  })

  it("lists the background loops for a workspace admin and flags a stale or failing one (#1600)", async () => {
    healthMock.mockResolvedValue(health())
    loopsMock.mockResolvedValue([
      { label: "gap-heal", last_tick_at: ago(60_000), last_ok_at: ago(60_000), last_error: null, interval_seconds: 900, stale: false },
      { label: "retention", last_tick_at: ago(5 * 3_600_000), last_ok_at: ago(5 * 3_600_000), last_error: null, interval_seconds: 900, stale: true },
      { label: "security-alert", last_tick_at: ago(30_000), last_ok_at: null, last_error: "RuntimeError: boom", interval_seconds: 300, stale: false },
    ])
    renderCard()

    expect(await screen.findByText("2 background loops need attention.")).toBeInTheDocument()
    expect(screen.getByText("gap-heal")).toBeInTheDocument()
    expect(screen.getByText("stale")).toBeInTheDocument()
    expect(screen.getByText(/Failing since its first tick: RuntimeError: boom/)).toBeInTheDocument()
  })

  it("says the loops are ticking when none is stale or failing", async () => {
    healthMock.mockResolvedValue(health())
    loopsMock.mockResolvedValue([
      { label: "gap-heal", last_tick_at: ago(60_000), last_ok_at: ago(60_000), last_error: null, interval_seconds: 900, stale: false },
    ])
    renderCard()

    expect(await screen.findByText("Background loops are ticking.")).toBeInTheDocument()
  })

  it("shows a failed diagnostics request with a retry instead of hiding the section", async () => {
    loopsMock.mockRejectedValue(Object.assign(new Error("boom"), { status: 500 }));
    rejectionsMock.mockRejectedValue(new Error("offline"));
    renderCard();
    expect(await screen.findByText(/Couldn't load background loop status: boom/)).toBeInTheDocument();
    expect(screen.getByText(/Couldn't load rejected webhook deliveries: offline/)).toBeInTheDocument();
    const calls = loopsMock.mock.calls.length;
    fireEvent.click(within(screen.getByText(/Couldn.t load background loop status/).parentElement!).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(loopsMock.mock.calls.length).toBeGreaterThan(calls));
  });

  it("shows no loops section to someone who is not a workspace admin", async () => {
    healthMock.mockResolvedValue(health())
    renderCard()

    await screen.findByText("Webhook deliveries are arriving and being processed.")
    await waitFor(() => expect(loopsMock).toHaveBeenCalled())
    expect(screen.queryByText(/background loop/i)).not.toBeInTheDocument()
  })

  it("tells a workspace admin how many deliveries failed signature verification (#1602)", async () => {
    healthMock.mockResolvedValue(health())
    rejectionsMock.mockResolvedValue({ window_hours: 24, rejected: 12, by_hour: [], last_accepted_at: ago(3 * 3_600_000) })
    renderCard()

    expect(await screen.findByText(/12 webhook deliveries were rejected by signature in the last 24 hours/)).toBeInTheDocument()
    expect(screen.getByText(/webhook secret in Clevis matches/)).toBeInTheDocument()
    expect(screen.getByText(/Last accepted delivery:/)).toBeInTheDocument()
  })

  it("says nothing was rejected when the count is zero, and that it is unknown when it could not be read", async () => {
    healthMock.mockResolvedValue(health())
    rejectionsMock.mockResolvedValue({ window_hours: 24, rejected: 0, by_hour: [], last_accepted_at: null })
    renderCard()
    expect(await screen.findByText("No webhook delivery was rejected by signature in the last 24 hours.")).toBeInTheDocument()
    cleanup()

    rejectionsMock.mockResolvedValue({ window_hours: 24, rejected: null, by_hour: null, last_accepted_at: null })
    renderCard()
    expect(await screen.findByText("Rejected webhook deliveries could not be counted right now.")).toBeInTheDocument()
  })

  it("shows no rejections line to someone who is not a workspace admin", async () => {
    healthMock.mockResolvedValue(health())
    renderCard()

    await screen.findByText("Webhook deliveries are arriving and being processed.")
    await waitFor(() => expect(rejectionsMock).toHaveBeenCalled())
    expect(screen.queryByText(/rejected by signature/)).not.toBeInTheDocument()
  })

  it("handles no loops yet, one failing loop that had succeeded before, and a single rejected delivery", async () => {
    healthMock.mockResolvedValue(health())
    loopsMock.mockResolvedValue([])
    rejectionsMock.mockResolvedValue({ window_hours: 24, rejected: 1, by_hour: [], last_accepted_at: null })
    renderCard()
    expect(await screen.findByText("No background loop has reported yet.")).toBeInTheDocument()
    expect(await screen.findByText(/1 webhook delivery was rejected by signature/)).toBeInTheDocument()
    cleanup()

    loopsMock.mockResolvedValue([
      { label: "retention", last_tick_at: ago(30_000), last_ok_at: ago(3_600_000), last_error: "boom", interval_seconds: 900, stale: false },
    ])
    renderCard()
    expect(await screen.findByText("1 background loop needs attention.")).toBeInTheDocument()
    expect(screen.getByText(/Failing since last success 1 hour ago: boom/)).toBeInTheDocument()
  })
  it("displays available GitHub API quota", async () => {
  healthMock.mockResolvedValue(
    health({
      github_api_quota: [
        {
          account_login: "acme",
          status: "available",
          remaining: 417,
          limit: 5000,
          reset_at: "2027-01-02T12:34:00Z",
        },
      ],
    }),
  )

  renderCard()

  expect(await screen.findByText("GitHub API quota")).toBeInTheDocument()
  expect(screen.getByText("acme:")).toBeInTheDocument()
  expect(screen.getByText(/417 \/ 5000 remaining/)).toBeInTheDocument()
  const resetTimestamp = screen.getByText(exactTime("2027-01-02T12:34:00Z"), {
    selector: "time",
  })
  expect(resetTimestamp).toBeInTheDocument()
  expect(resetTimestamp.parentElement).toHaveTextContent(/^Resets /)
})


it("displays no-limit quota state", async () => {
  healthMock.mockResolvedValue(
    health({
      github_api_quota: [
        {
          account_login: "acme",
          status: "no_limit",
          remaining: null,
          limit: null,
          reset_at: null,
        },
      ],
    }),
  )

  renderCard()

  expect(
    await screen.findByText("No API rate limit"),
  ).toBeInTheDocument()
})


it("displays unavailable quota state", async () => {
  healthMock.mockResolvedValue(
    health({
      github_api_quota: [
        {
          account_login: "acme",
          status: "not_available",
          remaining: null,
          limit: null,
          reset_at: null,
        },
      ],
    }),
  )

  renderCard()

  expect(await screen.findByText("acme:")).toBeInTheDocument()
  expect(screen.getAllByText("Not available").length).toBeGreaterThan(0)

  const retry = Promise.withResolvers<ReturnType<typeof health>>()
  healthMock.mockReturnValueOnce(retry.promise)
  fireEvent.click(screen.getByRole("button", { name: "Refresh quota" }))
  expect(await screen.findByRole("button", { name: "Refreshing…" })).toBeDisabled()
  expect(healthMock).toHaveBeenCalledTimes(2)

  retry.resolve(health({
    github_api_quota: [{
      account_login: "acme",
      status: "available",
      remaining: 417,
      limit: 5000,
      reset_at: "2027-01-02T12:34:00Z",
    }],
  }))

  expect(await screen.findByText("417 / 5000 remaining")).toBeInTheDocument()
  expect(screen.queryByRole("button", { name: "Refresh quota" })).toBeNull()
})


it.each([
  undefined,
  [],
])("handles missing or empty GitHub quota records", async (quota) => {
  healthMock.mockResolvedValue(
    health({
      github_api_quota: quota,
    }),
  )

  renderCard()

  expect(await screen.findByText("GitHub API quota")).toBeInTheDocument()
  expect(screen.getByText("Not available")).toBeInTheDocument()
})


it("renders quota details for multiple installations", async () => {
  healthMock.mockResolvedValue(
    health({
      github_api_quota: [
        {
          account_login: "acme",
          status: "available",
          remaining: 417,
          limit: 5000,
          reset_at: null,
        },
        {
          account_login: "globex",
          status: "no_limit",
          remaining: null,
          limit: null,
          reset_at: null,
        },
      ],
    }),
  )

  renderCard()

  expect(await screen.findByText("acme:")).toBeInTheDocument()
  expect(screen.getByText(/417 \/ 5000 remaining/)).toBeInTheDocument()
  expect(screen.getByText("globex:")).toBeInTheDocument()
  expect(screen.getByText("No API rate limit")).toBeInTheDocument()
})

it("offers a retry when the GitHub API quota list is empty", async () => {
  healthMock
    .mockResolvedValueOnce(health({ github_api_quota: [] }))
    .mockResolvedValueOnce(health({
      github_api_quota: [{
        account_login: "acme",
        status: "available",
        remaining: 417,
        limit: 5000,
        reset_at: null,
      }],
    }))

  renderCard()

  expect(await screen.findByText("GitHub API quota")).toBeInTheDocument()
  fireEvent.click(screen.getByRole("button", { name: "Refresh quota" }))
  expect(await screen.findByText("417 / 5000 remaining")).toBeInTheDocument()
  expect(healthMock).toHaveBeenCalledTimes(2)
})

})
