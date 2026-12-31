"use client"

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Time } from "@/components/time"
import { CircleNotch } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { relativeTime } from "@/lib/format"
import { SectionError } from "@/components/section-error"
import { Button } from "@/components/ui/button"
import type { BackgroundLoopStatus, DroppedDelivery, IngestionHealth, WebhookRejections } from "@/lib/api/types"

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

function DiagnosticError({ what, query }: { what: string; query: { error: Error | null; isFetching: boolean; refetch: () => unknown } }) {
  return (
    <SectionError
      message={`Couldn't load ${what}: ${query.error?.message ?? "unknown error"}`}
      onRetry={() => query.refetch()}
      retrying={query.isFetching}
    />
  )
}

/** The API's own background loops, for a workspace admin. Renders nothing for anyone else (the endpoint answers 403). */
function BackgroundLoops() {
  const query = useQuery<BackgroundLoopStatus[]>({
    queryKey: ["background-loops"],
    queryFn: () => api.backgroundLoops(),
    retry: false,
  })
  const status = (query.error as { status?: number } | null)?.status
  if (query.isLoading || status === 401 || status === 403) return null
  if (query.isError || !query.data) return <DiagnosticError what="background loop status" query={query} />
  const loops = query.data
  const failing = (l: BackgroundLoopStatus) => l.last_error !== null
  const problems = loops.filter((l) => l.stale || failing(l)).length

  return (
    <div className="border-t border-border p-4 flex flex-col gap-2 text-xs">
      <p role="status" className={problems ? "text-warning" : "text-muted-foreground"}>
        {loops.length === 0
          ? "No background loop has reported yet."
          : problems
            ? `${problems} background loop${problems === 1 ? " needs" : "s need"} attention.`
            : "Background loops are ticking."}
      </p>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1">
        {loops.map((l) => (
          <div key={l.label} className="contents">
            <dt className="text-muted-foreground">{l.label}</dt>
            <dd>
              Last tick {when(l.last_tick_at)}
              {l.stale && <span className="ml-2 text-warning">stale</span>}
              {failing(l) && (
                <span className="block text-warning">
                  Failing since {l.last_ok_at ? `last success ${relativeTime(l.last_ok_at)}` : "its first tick"}: {l.last_error}
                </span>
              )}
            </dd>
          </div>
        ))}
      </dl>
    </div>
  )
}

/** Deliveries GitHub sent that failed signature verification, for a workspace admin (the secret is instance-wide, so
 * this is not per org). Renders nothing for anyone else: the endpoint answers 403. */
function SignatureRejections() {
  const query = useQuery<WebhookRejections>({
    queryKey: ["webhook-rejections"],
    queryFn: () => api.webhookRejections(),
    retry: false,
  })
  const status = (query.error as { status?: number } | null)?.status
  if (query.isLoading || status === 401 || status === 403) return null
  if (query.isError || !query.data) return <DiagnosticError what="rejected webhook deliveries" query={query} />
  const r = query.data

  return (
    <div className="border-t border-border p-4 flex flex-col gap-1 text-xs">
      <p role="status" className={r.rejected ? "text-warning" : "text-muted-foreground"}>
        {r.rejected === null
          ? "Rejected webhook deliveries could not be counted right now."
          : r.rejected > 0
            ? `${r.rejected} webhook deliver${r.rejected === 1 ? "y was" : "ies were"} rejected by signature in the last ${r.window_hours} hours. Check that the webhook secret in Clevis matches the GitHub App's.`
            : `No webhook delivery was rejected by signature in the last ${r.window_hours} hours.`}
      </p>
      <p className="text-muted-foreground">Last accepted delivery: {when(r.last_accepted_at)}</p>
    </div>
  )
}

/** Is GitHub data reaching Clevis? Lets an admin tell a quiet org from broken ingestion when a
 * webhook-backed view says "No events recorded". */
export function IngestionHealthCard({ orgLogin }: { orgLogin: string }) {
  const query = useQuery<IngestionHealth>({
    queryKey: ["ingestion-health", orgLogin],
    queryFn: () => api.ingestionHealth(orgLogin),
    retry: false,
    staleTime: 60_000,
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
            <dt className="text-muted-foreground">GitHub API quota</dt>
            <dd className="space-y-1">
              {!(h.github_api_quota ?? []) || (h.github_api_quota ?? []).length === 0 ? (
                "Not available"
              ) : (
                (h.github_api_quota ?? []).map((quota, index) => (
                  <div key={`${quota.account_login}-${index}`}>
                    <span className="font-medium">{quota.account_login}:</span>{" "}
                    {quota.status === "not_available"
                      ? "Not available"
                      : quota.status === "no_limit"
                        ? "No API rate limit"
                        : `${quota.remaining} / ${quota.limit} remaining`}
                    {quota.status === "available" && quota.reset_at && (
                      <span className="block text-muted-foreground">Resets <Time iso={quota.reset_at} exact /></span>
                    )}
                  </div>
                ))
              )}
              {(h.github_api_quota ?? []).some((quota) => quota.status === "not_available") && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={query.isFetching}
                  onClick={() => void query.refetch()}
                >
                  {query.isFetching ? "Refreshing…" : "Refresh quota"}
                </Button>
              )}
              {(h.github_api_quota ?? []).some((quota) => quota.status === "not_available") && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={query.isFetching}
                  onClick={() => void query.refetch()}
                >
                  {query.isFetching ? "Refreshing…" : "Refresh quota"}
                </Button>
              )}
            </dd>
            <dt className="text-muted-foreground">Last membership reconcile</dt>
            <dd>{when(h.last_membership_reconcile_at)}</dd>
          </dl>
          {h.last_received_by_event_type && Object.keys(h.last_received_by_event_type).length > 0 && (
            <div>
              <p className="mb-1 text-muted-foreground">Last received by event type (retained webhook history)</p>
              <dl className="grid grid-cols-[minmax(0,max-content)_1fr] gap-x-6 gap-y-1">
                {Object.entries(h.last_received_by_event_type).sort(([a], [b]) => a.localeCompare(b)).map(([type, iso]) => (
                  <div key={type} className="contents">
                    <dt className="break-all text-muted-foreground">{type}</dt>
                    <dd>{when(iso)}</dd>
                  </div>
                ))}
              </dl>
            </div>
          )}
          {h.lost_recent > 0 && <DroppedDeliveries orgLogin={orgLogin} />}
        </div>
      )}
      <BackgroundLoops />
      <SignatureRejections />
    </div>
  )
}
