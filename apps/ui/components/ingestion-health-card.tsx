"use client"

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Time } from "@/components/time"
import { CircleNotch } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { relativeTime } from "@/lib/format"
import { SectionError } from "@/components/section-error"
import { Button } from "@/components/ui/button"
import type { DroppedDelivery, IngestionHealth } from "@/lib/api/types"

const BACKLOG_STALE_MS = 15 * 60_000

const when = (iso: string | null) => (iso ? <Time iso={iso} /> : "never")

const DROP_REASONS: Record<string, string> = {
  malformed_payload: "Malformed payload",
  missing_fields: "Missing required fields",
  too_many_failures: "Failed too many times",
  delivery_attempts_exceeded: "Not acknowledged after repeated deliveries",
}

/** Which deliveries the consumer gave up on and why, each with a Reprocess action for an org admin (the
 * ones dropped by a since-fixed bug or a transient failure). */
function DroppedDeliveries({ orgLogin }: { orgLogin: string }) {
  const queryClient = useQueryClient()
  const queryKey = ["dropped-deliveries", orgLogin]
  const query = useQuery<DroppedDelivery[]>({ queryKey, queryFn: () => api.droppedDeliveries(orgLogin), retry: false })
  const reprocess = useMutation({
    mutationFn: (id: number) => api.reprocessDelivery(orgLogin, id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey })
      void queryClient.invalidateQueries({ queryKey: ["ingestion-health", orgLogin] })
    },
  })
  if (query.isError) {
    return <p className="text-destructive">Couldn&rsquo;t load the dropped deliveries: {query.error.message}</p>
  }
  const rows = query.data ?? []
  if (rows.length === 0) return null
  return (
    <div className="flex flex-col gap-1.5">
      <p className="font-medium text-foreground">Dropped deliveries</p>
      <ul className="flex flex-col gap-2">
        {rows.map((d) => (
          <li key={d.id} className="flex items-start justify-between gap-3 border border-border rounded-md p-2">
            <div className="min-w-0">
              <p>
                <span className="font-medium">{d.event_type}</span> · <Time iso={d.received_at} />
              </p>
              <p className="text-muted-foreground">
                {d.drop_reason ? (DROP_REASONS[d.drop_reason] ?? d.drop_reason) : "Reason not recorded"}
                {d.drop_error ? `: ${d.drop_error}` : ""}
              </p>
            </div>
            {d.reprocessable && (
              <Button
                size="sm"
                variant="outline"
                disabled={reprocess.isPending}
                onClick={() => reprocess.mutate(d.id)}
                aria-label={`Reprocess ${d.event_type} delivery ${d.id}`}
              >
                {reprocess.isPending && reprocess.variables === d.id ? "Queuing…" : "Reprocess"}
              </Button>
            )}
          </li>
        ))}
      </ul>
      {reprocess.isError && (
        <p role="alert" className="text-destructive">
          {reprocess.error.message}
        </p>
      )}
    </div>
  )
}

/** What is wrong with ingestion, if anything, in one sentence; null when it looks healthy. */
export function ingestionProblem(h: IngestionHealth): string | null {
  if (!h.has_deliveries) {
    return "No webhook delivery has ever arrived for this organization. Check that the GitHub App's webhook URL and secret are configured (see docs/self-hosting.md)."
  }
  if (!h.has_webhook_deliveries) {
    return "Event data is present, but no webhook delivery is on record (it may come from backfill, or old deliveries were purged). Check that the GitHub App's webhook URL and secret are configured (see docs/self-hosting.md)."
  }
  // The backlog and a loss are independent problems, so both are reported when both exist.
  const problems: string[] = []
  if (h.backlog > 0 && h.oldest_backlog_at && Date.now() - new Date(h.oldest_backlog_at).getTime() > BACKLOG_STALE_MS) {
    problems.push(
      `${h.backlog} webhook deliver${h.backlog === 1 ? "y has" : "ies have"} been waiting for the worker since ${relativeTime(h.oldest_backlog_at)}. Check that the worker and Redis are running.`,
    )
  }
  const lost = h.queue_failed + h.queue_abandoned + h.dropped
  if (lost > 0) {
    problems.push(
      `${lost} webhook deliver${lost === 1 ? "y was" : "ies were"} lost in the last ${h.window_hours} hours, so some activity and alert data may be missing.`,
    )
  } else if (h.lost_recent > 0) {
    problems.push(
      `${h.lost_recent} webhook deliver${h.lost_recent === 1 ? "y was" : "ies were"} permanently lost in the last ${h.loss_lookback_days} days, so some activity and alert data may be missing.`,
    )
  }
  if (problems.length > 0) return problems.join(" ")
  return null
}

/** Is GitHub data reaching Clevis? Lets an admin tell a quiet org from broken ingestion when a
 * webhook-backed view says "No events recorded". */
export function IngestionHealthCard({ orgLogin }: { orgLogin: string }) {
  const query = useQuery<IngestionHealth>({
    queryKey: ["ingestion-health", orgLogin],
    queryFn: () => api.ingestionHealth(orgLogin),
    retry: false,
  })
  const h = query.data
  const problem = h ? ingestionProblem(h) : null

  return (
    <div className="card mb-4">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-title">Ingestion health</span>
      </div>
      {query.isLoading ? (
        <div className="px-4 py-4 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Loading…
        </div>
      ) : query.isError || !h ? (
        <SectionError
          message={`Couldn't load ingestion health: ${query.error instanceof Error ? query.error.message : "unknown error"}`}
          onRetry={() => query.refetch()}
          retrying={query.isFetching}
        />
      ) : (
        <div className="p-4 flex flex-col gap-3 text-xs">
          <p
            role="status"
            className={problem ? "text-warning" : "text-muted-foreground"}
          >
            {problem ?? "Webhook deliveries are arriving and being processed."}
          </p>
          <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1">
            <dt className="text-muted-foreground">{h.has_webhook_deliveries ? "Last webhook received" : "Last event data"}</dt>
            <dd>{when(h.last_received_at)}</dd>
            <dt className="text-muted-foreground">Last webhook processed</dt>
            <dd>{when(h.last_processed_at)}</dd>
            <dt className="text-muted-foreground">Last {h.window_hours} hours</dt>
            <dd>
              {h.received} received · {h.pending} waiting · {h.queue_failed} failed to queue · {h.queue_abandoned} abandoned · {h.dropped} dropped
            </dd>
            <dt className="text-muted-foreground">Last event backfill</dt>
            <dd>
              {when(h.last_backfill_at)}
              {h.backfill_incomplete_reason && (
                <span className="block text-warning">
                  History may be incomplete: {h.backfill_incomplete_reason}.
                </span>
              )}
            </dd>
            <dt className="text-muted-foreground">Last membership reconcile</dt>
            <dd>{when(h.last_membership_reconcile_at)}</dd>
          </dl>
          {h.lost_recent > 0 && <DroppedDeliveries orgLogin={orgLogin} />}
        </div>
      )}
    </div>
  )
}
