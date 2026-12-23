"use client"

import { useQuery } from "@tanstack/react-query"
import { Time } from "@/components/time"
import { CircleNotch } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { relativeTime } from "@/lib/format"
import { SectionError } from "@/components/section-error"
import type { BackgroundLoopStatus, IngestionHealth, WebhookRejections } from "@/lib/api/types"

const BACKLOG_STALE_MS = 15 * 60_000

const when = (iso: string | null) => (iso ? <Time iso={iso} /> : "never")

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
  if (!query.data) return <DiagnosticError what="background loop status" query={query} />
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
  if (!query.data) return <DiagnosticError what="rejected webhook deliveries" query={query} />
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
        </div>
      )}
      <BackgroundLoops />
      <SignatureRejections />
    </div>
  )
}
