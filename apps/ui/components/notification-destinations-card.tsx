"use client"

import { useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { CircleNotch } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { EmptyStateAction } from "@/components/empty-state-action"
import { SectionError } from "@/components/section-error"
import { Button } from "@/components/ui/button"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"
import { BulkActionBar } from "@/components/bulk-action-bar"
import { useRowSelection } from "@/lib/bulk"
import { useDigestSettings } from "@/lib/use-digest-settings"
import { Input } from "@/components/ui/input"
import type {
  AlertEvent,
  DestinationKind,
  NotificationDelivery,
  NotificationDestination,
  NotificationDestinationPatch,
} from "@/lib/api/types"

export const EVENT_LABELS: Record<AlertEvent, string> = {
  score_drop: "Security score drops",
  new_critical_alert: "New critical/high alert",
  stale_pr_summary: "Stale PRs nudged",
  automation_failed: "Automation failed",
  waiver_expired: "Waiver expired",
  waiver_expiring: "Waiver about to expire",
  waiver_requested: "Waiver requested",
  sla_breach: "Dependabot SLA breached",
  repo_made_public: "Repository made public",
  app_access_lost: "GitHub App suspended or uninstalled",
  membership_changed: "Membership changes, including refused ones",
}
const ALL_EVENTS = Object.keys(EVENT_LABELS) as AlertEvent[]

// What each kind needs, shown by its empty-state preset so the blank form is not a guessing game.
const KIND_PRESETS: { kind: DestinationKind; label: string; needs: string }[] = [
  { kind: "slack", label: "Slack", needs: "a Slack incoming-webhook URL" },
  { kind: "teams", label: "Microsoft Teams", needs: "a Microsoft Teams incoming-webhook URL" },
  { kind: "email", label: "Email", needs: "recipients who are verified members of this organization" },
  { kind: "generic", label: "Generic webhook", needs: "a URL that accepts a JSON POST, and optionally a signing secret" },
]

const KIND_LABELS: Record<DestinationKind, string> = {
  slack: "Slack",
  teams: "Microsoft Teams",
  generic: "Webhook",
  email: "Email",
}

const splitRecipients = (text: string) => text.split(/[,\s]+/).filter(Boolean)

// The API rejects more than 10 recipients with a 422.
const MAX_RECIPIENTS = 10
const TOO_MANY_RECIPIENTS = `At most ${MAX_RECIPIENTS} recipients.`

/**
 * Edits a destination in place with the existing partial PATCH. The webhook URL and signing secret are
 * write-only (the API never returns them), so leaving them blank keeps the stored value. Only changed
 * fields are sent.
 */
function EditForm({
  dest,
  patch,
  onDone,
}: {
  dest: NotificationDestination
  patch: (body: NotificationDestinationPatch) => Promise<unknown>
  onDone: () => void
}) {
  const isEmail = dest.kind === "email"
  const [name, setName] = useState(dest.name)
  const [minDrop, setMinDrop] = useState(String(dest.min_score_drop))
  // A filter field the admin has not touched (null) follows `dest`, so another admin's change shows up; once edited,
  // it is compared with the refreshed `dest`, so the original value can still be restored.
  const [severityEdit, setMinSeverity] = useState<string | null>(null)
  const [globEdit, setRepoGlob] = useState<string | null>(null)
  const minSeverity = severityEdit ?? dest.min_severity ?? ""
  const repoGlob = globEdit ?? dest.repo_glob ?? ""
  const [recipients, setRecipients] = useState((dest.recipients ?? []).join(", "))
  const [url, setUrl] = useState("")
  const [secret, setSecret] = useState("")
  const [removeSecret, setRemoveSecret] = useState(false)
  const [error, setError] = useState("")
  const [saving, setSaving] = useState(false)

  const dropValid = Number.isInteger(Number(minDrop)) && Number(minDrop) >= 1 && Number(minDrop) <= 100
  const recipientList = splitRecipients(recipients)
  const body: NotificationDestinationPatch = {}
  if (name.trim() !== dest.name) body.name = name.trim()
  if (Number(minDrop) !== dest.min_score_drop) body.min_score_drop = Number(minDrop)
  if (minSeverity !== (dest.min_severity ?? "")) body.min_severity = (minSeverity || null) as NotificationDestinationPatch["min_severity"]
  if (repoGlob.trim() !== (dest.repo_glob ?? "")) body.repo_glob = repoGlob.trim() || null
  if (isEmail) {
    if (recipientList.join(",") !== (dest.recipients ?? []).join(",")) body.recipients = recipientList
  } else {
    if (url.trim()) body.url = url.trim()
    if (dest.kind === "generic" && secret && !removeSecret) body.secret = secret
    if (dest.kind === "generic" && dest.signed && removeSecret) body.remove_secret = true
  }
  const valid = name.trim() !== "" && dropValid && (!isEmail || (recipientList.length > 0 && recipientList.length <= MAX_RECIPIENTS))
  const canSave = valid && Object.keys(body).length > 0 && !saving

  async function save(e: React.FormEvent) {
    e.preventDefault()
    if (!canSave) return
    setSaving(true)
    setError("")
    try {
      await patch(body)
      onDone()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Update failed")
    } finally {
      setSaving(false)
    }
  }

  const id = (field: string) => `dest-${dest.id}-${field}`
  return (
    <form onSubmit={save} className="border border-border p-3 grid gap-3 sm:grid-cols-2" aria-label={`Edit ${dest.name}`}>
      <div>
        <label htmlFor={id("name")} className="font-medium block mb-1.5">Name</label>
        <Input id={id("name")} maxLength={100} value={name} onChange={(e) => setName(e.target.value)} />
      </div>
      <div>
        <label htmlFor={id("drop")} className="font-medium block mb-1.5">Score-drop threshold (points)</label>
        <Input id={id("drop")} type="number" min={1} max={100} value={minDrop} onChange={(e) => setMinDrop(e.target.value)} />
      </div>
      <div>
        <label htmlFor={id("severity")} className="font-medium block mb-1.5">Minimum alert severity</label>
        <select
          id={id("severity")}
          value={minSeverity}
          onChange={(e) => setMinSeverity(e.target.value as typeof minSeverity)}
          className="h-9 w-full rounded-md border border-input bg-transparent px-2 text-sm"
        >
          <option value="">All severities</option>
          <option value="critical">Critical only</option>
          <option value="high">High and above</option>
          <option value="medium">Medium and above</option>
        </select>
      </div>
      <div>
        <label htmlFor={id("repos")} className="font-medium block mb-1.5">Only these repositories</label>
        <Input
          id={id("repos")}
          aria-describedby={id("repos-help")}
          maxLength={300}
          placeholder="e.g. svc-*, !svc-legacy"
          value={repoGlob}
          onChange={(e) => setRepoGlob(e.target.value)}
        />
        <p id={id("repos-help")} className="mt-1 text-xs text-muted-foreground">
          Leave blank for all repositories. Separate patterns with commas. Prefix a pattern with ! to exclude it.
          For example, !sandbox-* keeps all other repositories. Exclusions always win.
        </p>
      </div>
      {isEmail ? (
        <div className="sm:col-span-2">
          <label htmlFor={id("recipients")} className="font-medium block mb-1.5">Recipients</label>
          <Input
            id={id("recipients")}
            placeholder="comma-separated; must be verified members of this organization"
            value={recipients}
            onChange={(e) => setRecipients(e.target.value)}
          />
          {recipientList.length > MAX_RECIPIENTS && <p role="alert" className="text-destructive mt-1">{TOO_MANY_RECIPIENTS}</p>}
        </div>
      ) : (
        <>
          <div className={dest.kind === "generic" ? "" : "sm:col-span-2"}>
            <label htmlFor={id("url")} className="font-medium block mb-1.5">New webhook URL</label>
            <Input
              id={id("url")}
              type="password"
              autoComplete="off"
              placeholder="Leave blank to keep the current URL"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
            />
          </div>
          {dest.kind === "generic" && (
            <div>
              <label htmlFor={id("secret")} className="font-medium block mb-1.5">New signing secret</label>
              <Input
                id={id("secret")}
                type="password"
                autoComplete="off"
                placeholder={dest.signed ? "Leave blank to keep the current secret" : "Leave blank to stay unsigned"}
                value={secret}
                disabled={removeSecret}
                onChange={(e) => setSecret(e.target.value)}
              />
              {dest.signed && (
                <label className="flex items-center gap-1.5 mt-1.5">
                  <input type="checkbox" checked={removeSecret} onChange={(e) => setRemoveSecret(e.target.checked)} />
                  Remove the signing secret (send unsigned)
                </label>
              )}
            </div>
          )}
        </>
      )}
      {error && <p role="alert" className="sm:col-span-2 text-destructive">Couldn&apos;t save: {error}</p>}
      <div className="sm:col-span-2 flex gap-2">
        <Button type="submit" size="sm" disabled={!canSave}>{saving ? "Saving…" : "Save changes"}</Button>
        <Button type="button" variant="outline" size="sm" onClick={onDone}>Cancel</Button>
      </div>
    </form>
  )
}

function repositorySummary(filter: string) {
  const included: string[] = []
  const excluded: string[] = []
  for (const raw of filter.split(",")) {
    const pattern = raw.trim()
    if (pattern.startsWith("!") && pattern.length > 1) excluded.push(pattern.slice(1).trim())
    else if (pattern) included.push(pattern)
  }
  if (!excluded.length) return `in repositories matching ${filter}`
  const scope = included.length ? `repositories matching ${included.join(", ")}` : "all repositories"
  return `in ${scope} except those matching ${excluded.join(", ")}`
}

/** One row owns its mutations, so a slow or failing action on one destination never disables or flags another. */
function DestinationRow({ orgLogin, dest, selected, onToggle }: { orgLogin: string; dest: NotificationDestination; selected: boolean; onToggle: () => void }) {
  const queryClient = useQueryClient()
  const queryKey = ["notification-destinations", orgLogin]
  const [confirming, setConfirming] = useState(false)
  const [editing, setEditing] = useState(false)

  const update = useMutation({
    mutationFn: (patch: NotificationDestinationPatch) =>
      api.notificationDestinations.update(orgLogin, dest.id, patch),
    // Also on error: a PATCH can commit and lose its response, and the next toggle must not start from stale values.
    onSettled: () => queryClient.invalidateQueries({ queryKey }),
  })
  // Separate from `update` so a failed save is reported in the edit form only, not twice.
  const edit = useMutation({
    mutationFn: (patch: NotificationDestinationPatch) => api.notificationDestinations.update(orgLogin, dest.id, patch),
    onSettled: () => queryClient.invalidateQueries({ queryKey }),
  })
  const historyKey = ["notification-deliveries", orgLogin, dest.id]
  const test = useMutation({
    mutationFn: () => api.notificationDestinations.test(orgLogin, dest.id),
    // A test send is recorded as a delivery attempt, and its outcome can flip the destination's failing badge.
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: historyKey })
      queryClient.invalidateQueries({ queryKey })
    },
  })
  const [showHistory, setShowHistory] = useState(false)
  const history = useQuery<NotificationDelivery[]>({
    queryKey: historyKey,
    queryFn: () => api.notificationDestinations.deliveries(orgLogin, dest.id),
    enabled: showHistory,
    retry: false,
  })
  const resend = useMutation({
    mutationFn: (deliveryId: number) => api.notificationDestinations.resendDelivery(orgLogin, dest.id, deliveryId),
    // A delivered resend clears the destination's failure status, so the list needs a refresh too.
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: historyKey })
      queryClient.invalidateQueries({ queryKey })
    },
  })
  const remove = useMutation({
    mutationFn: () => api.notificationDestinations.remove(orgLogin, dest.id),
    onSuccess: () => {
      setConfirming(false)
      return queryClient.invalidateQueries({ queryKey })
    },
    onError: () => {
      setConfirming(false)
      return queryClient.invalidateQueries({ queryKey })
    },
  })
  const busy = update.isPending || edit.isPending || remove.isPending

  function toggleEvent(event: AlertEvent, on: boolean) {
    update.mutate(on ? { add_events: [event] } : { remove_events: [event] })
  }

  return (
    <li className="px-4 py-3 flex flex-col gap-2 text-xs">
      <div className="flex items-start justify-between gap-3">
        <input type="checkbox" className="mt-0.5 shrink-0" aria-label={`Select destination ${dest.name}`} checked={selected} onChange={onToggle} />
        <div className="min-w-0 flex-1">
          <p className="font-medium text-foreground">
            {dest.name}
            <span className="ml-2 text-muted-foreground font-normal">
              {KIND_LABELS[dest.kind]}
              {dest.signed ? " · signed" : ""}
              {!dest.enabled ? " · paused" : ""}
            </span>
          </p>
          {dest.last_status === "paused" && (
            <p role="status" className="text-destructive">
              Paused after {dest.consecutive_failures ?? "repeated"} failed sends in a row
              {dest.last_error ? `: ${dest.last_error}` : ""}. Fix the destination, then switch it back on.
            </p>
          )}
          {dest.last_status === "failed" && (
            <p role="status" className="text-destructive">
              Failing{dest.consecutive_failures ? ` (${dest.consecutive_failures} in a row)` : ""}
              {dest.last_error ? `: ${dest.last_error}` : ""}. Alerts to this destination are not being delivered.
            </p>
          )}
          {dest.recipients && dest.recipients.length > 0 && (
            <p className="text-muted-foreground break-all">{dest.recipients.join(", ")}</p>
          )}
          {(dest.min_severity || dest.repo_glob) && (dest.events.includes("new_critical_alert") || dest.events.includes("sla_breach")) && (
            <p className="text-muted-foreground">
              Security alerts here are limited to{dest.min_severity ? ` ${dest.min_severity === "critical" ? "critical" : `${dest.min_severity} and above`}` : " any severity"}
              {dest.repo_glob ? ` ${repositorySummary(dest.repo_glob)}` : ""}; anything else is not sent to this destination.
            </p>
          )}
          {dest.events.includes("score_drop") && (
            <p className="text-muted-foreground">Score-drop alerts fire at {dest.min_score_drop}+ points.</p>
          )}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <label className="flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={dest.enabled}
              disabled={busy}
              onChange={(e) => update.mutate({ enabled: e.target.checked })}
              aria-label={`Enabled: ${dest.name}`}
            />
            Enabled
          </label>
          <Button
            variant="outline"
            size="sm"
            disabled={test.isPending}
            onClick={() => test.mutate()}
            aria-label={`Send a test to ${dest.name}`}
            title="Posts a real message to this destination now"
          >
            {test.isPending ? "Sending…" : "Send test message"}
          </Button>
          <Button variant="outline" size="sm" disabled={busy || editing} onClick={() => setEditing(true)} aria-label={`Edit ${dest.name}`}>
            Edit
          </Button>
          <Button variant="outline" size="sm" disabled={busy} onClick={() => setConfirming(true)} aria-label={`Delete ${dest.name}`}>
            Delete
          </Button>
        </div>
      </div>

      {editing && <EditForm dest={dest} patch={edit.mutateAsync} onDone={() => setEditing(false)} />}

      <fieldset className="flex flex-wrap gap-x-4 gap-y-1" disabled={busy}>
        <legend className="sr-only">Events for {dest.name}</legend>
        {ALL_EVENTS.map((event) => (
          <label key={event} className="flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={dest.events.includes(event)}
              onChange={(e) => toggleEvent(event, e.target.checked)}
            />
            {EVENT_LABELS[event]}
          </label>
        ))}
      </fieldset>

      {test.isSuccess && (
        <p role="status" className={test.data.ok ? "text-muted-foreground" : "text-destructive"}>
          Test: {test.data.detail}
        </p>
      )}
      {test.isError && <p role="alert" className="text-destructive">Test failed: {test.error.message}</p>}
      <button type="button" className="self-start text-xs text-muted-foreground underline" onClick={() => setShowHistory((v) => !v)}>
        {showHistory ? "Hide delivery history" : "Delivery history"}
      </button>
      {showHistory && (
        <div className="text-xs">
          {history.isLoading && <p className="text-muted-foreground">Loading…</p>}
          {history.isError && <p role="alert" className="text-destructive">Couldn&apos;t load the history: {history.error.message}</p>}
          {history.data?.length === 0 && <p className="text-muted-foreground">Nothing has been sent to this destination yet.</p>}
          <ul className="flex flex-col gap-1">
            {history.data?.map((d) => (
              <li key={d.id} className="flex flex-wrap items-center gap-2">
                <span className="text-muted-foreground">{new Date(d.at).toLocaleString()}</span>
                <span>{d.event}</span>
                <span className={d.ok ? "text-muted-foreground" : "text-destructive"}>{d.ok ? "delivered" : `failed (${d.detail})`}</span>
                {d.resend_of !== null && <span className="text-muted-foreground">resend</span>}
                {!d.ok && d.can_resend && (
                  <Button variant="outline" size="sm" disabled={resend.isPending} onClick={() => resend.mutate(d.id)} aria-label={`Resend the ${d.event} message from ${new Date(d.at).toLocaleString()}`}>
                    Resend
                  </Button>
                )}
              </li>
            ))}
          </ul>
          {resend.isSuccess && (
            <p role="status" className={resend.data.ok ? "text-muted-foreground" : "text-destructive"}>Resend: {resend.data.detail}</p>
          )}
          {resend.isError && <p role="alert" className="text-destructive">Resend failed: {resend.error.message}</p>}
        </div>
      )}
      {update.isError && <p role="alert" className="text-destructive">Couldn&apos;t update: {update.error.message}</p>}
      {remove.isError && <p role="alert" className="text-destructive">Couldn&apos;t delete: {remove.error.message}</p>}

      <ConfirmDialog
        open={confirming}
        onOpenChange={setConfirming}
        title={`Delete "${dest.name}"?`}
        description="Alerts stop going to this destination. Its webhook URL and signing secret are discarded and can't be recovered."
        confirmLabel="Delete"
        pending={remove.isPending}
        onConfirm={() => remove.mutate()}
      />
    </li>
  )
}

/** Org admins route alerts (score drops, new critical alerts, stale PRs, failed automation) to chat, a webhook or email. */
export function NotificationDestinationsCard({ orgLogin }: { orgLogin: string }) {
  const queryClient = useQueryClient()
  const queryKey = ["notification-destinations", orgLogin]
  const query = useQuery<NotificationDestination[]>({
    queryKey,
    queryFn: () => api.notificationDestinations.list(orgLogin),
    retry: false,
  })
  const selection = useRowSelection((query.data ?? []).map((d) => d.id))
  // Shared with the digest card. Only a definite "no SMTP" holds the email preset back; unknown (loading, failed)
  // leaves it available, since the API refuses an email destination itself when it cannot send.
  const smtpOff = useDigestSettings(orgLogin).data?.smtp_configured === false

  const [kind, setKind] = useState<DestinationKind>("slack")
  const [name, setName] = useState("")
  const [url, setUrl] = useState("")
  const [recipients, setRecipients] = useState("")
  const [secret, setSecret] = useState("")
  const [minDrop, setMinDrop] = useState("10")
  const [events, setEvents] = useState<AlertEvent[]>(["score_drop"])

  // Offered once, right after the first destination that listens for new critical alerts is added: alerts that
  // were already open before it existed were never announced (the sweep marks them handled with no destination).
  const [offerAnnounce, setOfferAnnounce] = useState(false)
  const announce = useMutation({
    mutationFn: () => api.notificationDestinations.announceOpenAlerts(orgLogin),
    // The announce run is written to both the workspace audit log and this org's activity log.
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: ["audit"] }),
        queryClient.invalidateQueries({ queryKey: ["org-audit", orgLogin] }),
      ]),
  })

  const create = useMutation({
    mutationFn: () =>
      api.notificationDestinations.create(orgLogin, {
        kind,
        name: name.trim(),
        events,
        min_score_drop: Number(minDrop),
        ...(kind === "email"
          ? { recipients: splitRecipients(recipients) }
          : { url: url.trim(), ...(kind === "generic" && secret ? { secret } : {}) }),
      }),
    onSuccess: () => {
      if (query.isSuccess && query.data.length === 0 && events.includes("new_critical_alert")) {
        announce.reset()
        setOfferAnnounce(true)
      }
      // The URL and secret are credentials: drop them from the form as soon as they are stored.
      setName("")
      setUrl("")
      setSecret("")
      setRecipients("")
      return queryClient.invalidateQueries({ queryKey })
    },
    // A create can commit and lose its response. The form keeps its values for a retry, so reload the list:
    // if the destination is already there, the admin sees it instead of adding a duplicate.
    onError: () => queryClient.invalidateQueries({ queryKey }),
  })

  const recipientCount = splitRecipients(recipients).length
  const hasTarget = kind === "email" ? recipientCount > 0 && recipientCount <= MAX_RECIPIENTS : url.trim() !== ""
  const dropValid = Number.isInteger(Number(minDrop)) && Number(minDrop) >= 1 && Number(minDrop) <= 100
  const canSubmit = name.trim() !== "" && hasTarget && dropValid && events.length > 0 && !create.isPending

  return (
    <div className="card mt-4">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-title">Alert destinations</span>
      </div>
      <p className="px-4 pt-3 text-xs text-muted-foreground">
        Send alerts to Slack, Microsoft Teams, a signed webhook or email. A webhook URL is a credential: it is stored
        encrypted and never shown again. Every change and send is written to the audit log.
      </p>

      {query.isLoading ? (
        <div className="px-4 py-4 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Loading…
        </div>
      ) : !query.data ? (
        <SectionError
          message={`Couldn't load destinations: ${query.error instanceof Error ? query.error.message : "unknown error"}`}
          onRetry={() => query.refetch()}
          retrying={query.isFetching}
        />
      ) : query.data.length === 0 ? (
        <>
          <EmptyStateAction
            message="No destinations yet. Get a Slack, Teams, email or webhook message when the score drops, a critical alert lands or a waiver expires."
            actionLabel="Add a destination"
            focusId="dest-name"
          />
          <div className="px-4 pb-3 flex flex-wrap items-center gap-2" role="group" aria-label="Start from a preset">
            {KIND_PRESETS.map((p) => {
              const unavailable = p.kind === "email" && smtpOff
              return (
                <Button
                  key={p.kind}
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={unavailable}
                  title={unavailable ? "Email needs SMTP, which an instance admin sets up in Settings" : `Needs ${p.needs}`}
                  onClick={() => {
                    setKind(p.kind)
                    document.getElementById("dest-name")?.focus()
                  }}
                >
                  {p.label}
                </Button>
              )
            })}
            {smtpOff && <span className="text-xs text-muted-foreground">Email is off until an instance admin configures SMTP.</span>}
          </div>
        </>
      ) : (
        <>
        <div className="px-4 py-2 flex flex-wrap items-center gap-2 text-xs">
          <label className="flex items-center gap-1.5 text-muted-foreground">
            <input type="checkbox" aria-label="Select all destinations" checked={selection.allSelected} onChange={selection.toggleAll} />
            Select all
          </label>
          <BulkActionBar
            ids={selection.chosen}
            label="Delete selected"
            confirmTitle={`Delete ${selection.chosen.length} destination${selection.chosen.length === 1 ? "" : "s"}?`}
            confirmDescription="Alerts stop going to these destinations. This can't be undone."
            confirmLabel="Delete"
            run={(id) => api.notificationDestinations.remove(orgLogin, id)}
            onDone={(failed) => {
              selection.keepOnly(failed)
              return queryClient.invalidateQueries({ queryKey })
            }}
          />
        </div>
        <ul className="divide-y divide-border">
          {query.data.map((d) => (
            <DestinationRow key={d.id} orgLogin={orgLogin} dest={d} selected={selection.isSelected(d.id)} onToggle={() => selection.toggle(d.id)} />
          ))}
        </ul>
        </>
      )}

      {offerAnnounce && (
        <div role="status" className="border-t border-border px-4 py-3 text-xs flex flex-wrap items-center gap-3">
          {announce.isSuccess ? (
            <>
              <span>
                {announce.data.announced === 0
                  ? "No critical or high alerts are open right now."
                  : `Sent ${announce.data.announced} open alert${announce.data.announced === 1 ? "" : "s"}${announce.data.truncated ? " (the oldest; more are open)" : ""}.`}
              </span>
              <Button type="button" variant="outline" size="sm" onClick={() => setOfferAnnounce(false)}>Done</Button>
            </>
          ) : (
            <>
              <span className="text-muted-foreground">
                Alerts that were already open before this destination existed were never announced. Send the currently
                open critical/high alerts once now?
              </span>
              <Button type="button" size="sm" disabled={announce.isPending} onClick={() => announce.mutate()}>
                {announce.isPending ? "Sending…" : "Announce open alerts"}
              </Button>
              <Button type="button" variant="outline" size="sm" disabled={announce.isPending} onClick={() => setOfferAnnounce(false)}>
                No thanks
              </Button>
              {announce.isError && <span role="alert" className="text-destructive">Couldn&apos;t send: {announce.error.message}</span>}
            </>
          )}
        </div>
      )}

      <form
        className="border-t border-border p-4 grid gap-3 sm:grid-cols-2"
        onSubmit={(e) => {
          e.preventDefault()
          if (canSubmit) create.mutate()
        }}
      >
        <div>
          <label htmlFor="dest-kind" className="text-xs font-medium block mb-1.5">Type</label>
          <select
            id="dest-kind"
            value={kind}
            onChange={(e) => setKind(e.target.value as DestinationKind)}
            className="text-xs card text-foreground px-2 py-1.5 w-full focus:outline-none focus:ring-1 focus:ring-ring"
          >
            {(Object.keys(KIND_LABELS) as DestinationKind[]).map((k) => (
              <option key={k} value={k}>{KIND_LABELS[k]}</option>
            ))}
          </select>
          <p className="text-xs text-muted-foreground mt-1">
            Needs {KIND_PRESETS.find((p) => p.kind === kind)?.needs}.
          </p>
        </div>
        <div>
          <label htmlFor="dest-name" className="text-xs font-medium block mb-1.5">Name</label>
          <Input id="dest-name" maxLength={100} placeholder="e.g. #security-alerts" value={name} onChange={(e) => setName(e.target.value)} />
        </div>
        {kind === "email" ? (
          <div className="sm:col-span-2">
            <label htmlFor="dest-recipients" className="text-xs font-medium block mb-1.5">Recipients</label>
            <Input
              id="dest-recipients"
              placeholder="comma-separated; must be verified members of this organization"
              value={recipients}
              onChange={(e) => setRecipients(e.target.value)}
            />
            {recipientCount > MAX_RECIPIENTS && <p role="alert" className="text-xs text-destructive mt-1">{TOO_MANY_RECIPIENTS}</p>}
          </div>
        ) : (
          <>
            <div className={kind === "generic" ? "" : "sm:col-span-2"}>
              <label htmlFor="dest-url" className="text-xs font-medium block mb-1.5">Webhook URL</label>
              <Input
                id="dest-url"
                type="password"
                autoComplete="off"
                placeholder="https://…"
                value={url}
                onChange={(e) => setUrl(e.target.value)}
              />
            </div>
            {kind === "generic" && (
              <div>
                <label htmlFor="dest-secret" className="text-xs font-medium block mb-1.5">Signing secret (optional)</label>
                <Input
                  id="dest-secret"
                  type="password"
                  autoComplete="off"
                  value={secret}
                  onChange={(e) => setSecret(e.target.value)}
                />
              </div>
            )}
          </>
        )}
        <fieldset className="sm:col-span-2 flex flex-wrap gap-x-4 gap-y-1 text-xs">
          <legend className="text-xs font-medium mb-1.5">Events</legend>
          {ALL_EVENTS.map((event) => (
            <label key={event} className="flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={events.includes(event)}
                onChange={(e) => setEvents((cur) => (e.target.checked ? [...cur, event] : cur.filter((x) => x !== event)))}
              />
              {EVENT_LABELS[event]}
            </label>
          ))}
        </fieldset>
        <div>
          <label htmlFor="dest-drop" className="text-xs font-medium block mb-1.5">Score-drop threshold (points)</label>
          <Input id="dest-drop" type="number" min={1} max={100} value={minDrop} onChange={(e) => setMinDrop(e.target.value)} />
        </div>
        <div className="flex items-end">
          <Button type="submit" disabled={!canSubmit}>
            {create.isPending ? "Adding…" : "Add destination"}
          </Button>
        </div>
        {create.isError && (
          <p role="alert" className="sm:col-span-2 text-xs text-destructive">
            Couldn&apos;t add the destination: {create.error.message}
          </p>
        )}
      </form>
    </div>
  )
}
