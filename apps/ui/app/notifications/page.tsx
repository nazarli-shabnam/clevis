"use client"

import Link from "next/link"
import { Time } from "@/components/time"
import { Suspense, useState } from "react"
import { DownloadSimple } from "@phosphor-icons/react"
import { PageHeader } from "@/components/page-header"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { SectionError } from "@/components/section-error"
import { EmptyStateNoAccount } from "@/components/empty-state"
import { useActiveScope } from "@/lib/active-scope"
import { toCsv } from "@/lib/csv"
import { downloadTextFile } from "@/lib/download"
import { KIND_LABEL, KIND_ORDER } from "@/lib/notification-kinds"
import { PreferencesPanel } from "@/components/notification-bell"
import { useNotifications } from "@/lib/use-notifications"
import { notificationsViewCodec } from "@/lib/list-views"
import { useUrlView } from "@/lib/use-url-view"
import type { NotificationKind } from "@/lib/api/types"

// Mirrors the API's window for the full feed (`days`).
const FULL_FEED_DAYS = 90

function NotificationsView() {
  const { scope } = useActiveScope()
  const { org, notMember, query, markRead, dismiss, markKindRead, items, unread, hasMore, loadingMore, loadMoreFailed, refreshFailed, loadMore } = useNotifications({ full: true })
  const [showEmptyKinds, setShowEmptyKinds] = useState(false)
  const [customizing, setCustomizing] = useState(false)
  // Kinds shown; all by default. Client-side: the feed is already one bounded request, and the per-user
  // mute preferences (in the bell) are what hide a kind server-side.
  const [shown, setShown] = useState<Set<NotificationKind>>(new Set(KIND_ORDER))
  const [pinnedKinds, setPinnedKinds] = useState<NotificationKind[]>([])
  const [unreadOnly, setUnreadOnly] = useState(false)
  // The filters live in the URL (?kind=sla_breach&unread=1) so a view can be bookmarked and a bell item, digest or
  // alert email can open it filtered.
  useUrlView({ kinds: KIND_ORDER.filter((k) => shown.has(k)), pinnedKinds, unreadOnly }, notificationsViewCodec, (v) => {
    setShown(new Set(v.kinds))
    setPinnedKinds(v.pinnedKinds)
    setUnreadOnly(v.unreadOnly)
  })

  const toggle = (kind: NotificationKind) =>
    setShown((prev) => {
      const next = new Set(prev)
      if (next.has(kind)) next.delete(kind)
      else next.add(kind)
      return next
    })

  const visible = items.filter((n) => shown.has(n.kind) && (!unreadOnly || !n.read))
  const countByKind = new Map<NotificationKind, number>()
  for (const { kind, read } of items) {
    // Keep a loaded kind's chip visible when Unread only takes its count to zero.
    countByKind.set(kind, (countByKind.get(kind) ?? 0) + (unreadOnly && read ? 0 : 1))
  }
  const primaryKinds = KIND_ORDER.filter((kind) => countByKind.has(kind) || pinnedKinds.includes(kind))
  const hasEmptyKinds = primaryKinds.length < KIND_ORDER.length
  const hasLoadedFeed = query.dataUpdatedAt > 0
  // Unread loaded items per shown kind, for the "mark this kind read" buttons.
  const unreadByKind = KIND_ORDER.filter((k) => shown.has(k)).map((kind) => ({ kind, count: items.filter((n) => n.kind === kind && !n.read).length })).filter((k) => k.count > 0)

  function exportCsv() {
    const csv = toCsv(visible, [
      { header: "Time", value: (n) => n.at },
      { header: "Kind", value: (n) => KIND_LABEL[n.kind] },
      { header: "Title", value: (n) => n.title },
      { header: "Detail", value: (n) => n.detail },
      { header: "Link", value: (n) => n.href },
      { header: "Read", value: (n) => (n.read ? "yes" : "no") },
    ])
    downloadTextFile(`clevis-notifications-${org}-${new Date().toISOString().slice(0, 10)}.csv`, csv, "text/csv")
  }

  return (
    <>
      <PageHeader title="Notifications" description={`Everything that changed${org ? ` in ${org}` : ""} in the last ${FULL_FEED_DAYS} days.`} />
      <div className="card">
        <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3 flex-wrap">
          <div className="flex items-center gap-3 flex-wrap" role="group" aria-label="Filter by kind">
            {(showEmptyKinds ? KIND_ORDER : primaryKinds).map((kind) => (
              <button
                key={kind}
                type="button"
                aria-pressed={shown.has(kind)}
                onClick={() => toggle(kind)}
                className={`text-xs font-medium px-2.5 py-1 rounded-md border transition-colors ${
                  shown.has(kind) ? "border-border bg-elevated text-foreground" : "border-transparent text-muted-foreground hover:bg-elevated"
                }`}
              >
                {KIND_LABEL[kind]}
                {hasLoadedFeed && ` (${countByKind.get(kind) ?? 0}${hasMore ? " loaded" : ""})`}
              </button>
            ))}
            {query.isLoading && (
              <span role="status" className="text-xs text-muted-foreground">Loading filters…</span>
            )}
            {hasEmptyKinds && hasLoadedFeed && (
              <Button size="sm" variant="ghost" aria-expanded={showEmptyKinds} onClick={() => setShowEmptyKinds((value) => !value)}>
                {showEmptyKinds ? "Less" : "More"}
              </Button>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <input type="checkbox" checked={unreadOnly} onChange={(e) => setUnreadOnly(e.target.checked)} />
              Unread only
            </label>
            {org && (
              <Button size="sm" variant="ghost" aria-expanded={customizing} onClick={() => setCustomizing((v) => !v)}>
                Preferences
              </Button>
            )}
            <Button size="sm" variant="outline" disabled={visible.length === 0} onClick={exportCsv}>
              <DownloadSimple className="size-3.5" /> {hasMore ? `Export CSV (${visible.length} loaded)` : "Export CSV"}
            </Button>
            <Button size="sm" variant="outline" disabled={unread === 0 || items.length === 0 || markRead.isPending} onClick={() => markRead.mutate()}>
              Mark all read
            </Button>
          </div>
        </div>
        {unreadByKind.length > 0 && (
          <div className="px-4 py-2 border-b border-border flex items-center gap-2 flex-wrap" role="group" aria-label="Mark a kind read">
            {unreadByKind.map(({ kind, count }) => (
              <Button key={kind} size="sm" variant="ghost" disabled={markKindRead.isPending} onClick={() => markKindRead.mutate(kind)}>
                Mark {KIND_LABEL[kind]} read ({count})
              </Button>
            ))}
          </div>
        )}
        {markKindRead.isError && (
          <p role="alert" className="px-4 py-2 text-xs text-destructive border-b border-border">
            Couldn&apos;t mark them as read: {markKindRead.error.message}
          </p>
        )}
        {customizing && org && <PreferencesPanel org={org} />}
        {markRead.isError && (
          <p role="alert" className="px-4 py-2 text-xs text-destructive border-b border-border">
            Couldn&apos;t mark as read: {markRead.error.message}
          </p>
        )}
        {dismiss.isError && (
          <p role="alert" className="px-4 py-2 text-xs text-destructive border-b border-border">
            Couldn&apos;t mark &ldquo;{items.find((n) => n.id === dismiss.variables)?.title ?? "that notification"}&rdquo; as read: {dismiss.error.message}
          </p>
        )}
        {notMember ? (
          <p role="status" className="px-4 py-8 text-sm text-muted-foreground">
            You are not a member of {org}; this scope only works through its saved token. Ask an org admin to add you, or pick another scope.
          </p>
        ) : !org ? (
          <EmptyStateNoAccount bare orgOnly={scope?.kind === "personal"} message={scope?.kind === "personal" ? "Notifications belong to an organization. Install the Clevis GitHub App on an organization, or pick one from the profile menu if you already have." : undefined} />
        ) : query.isError ? (
          <SectionError message={query.error.message} onRetry={() => query.refetch()} retrying={query.isFetching} />
        ) : query.isLoading ? (
          <div className="p-4 flex flex-col gap-2">
            {Array.from({ length: 5 }).map((_, i) => (
              <Skeleton key={i} className="h-10 w-full" />
            ))}
          </div>
        ) : items.length === 0 ? (
          <p className="px-4 py-8 text-sm text-muted-foreground">Nothing in the last {FULL_FEED_DAYS} days.</p>
        ) : visible.length === 0 ? (
          <p className="px-4 py-8 text-sm text-muted-foreground">
            {hasMore ? (
              "None in the notifications loaded so far. Load more to look further back."
            ) : (
              <>
                No notifications match these filters
                {[...countByKind.keys()].every((k) => !shown.has(k)) ? ": every kind that has items is switched off." : "."}
              </>
            )}
          </p>
        ) : (
          <ul className="divide-y divide-border">
            {visible.map((n) => (
              <li key={n.id} className="flex items-start gap-3 px-4 py-2.5">
                <Link
                  href={n.href}
                  onClick={() => {
                    // Opening an item counts as having seen it.
                    if (!n.read) dismiss.mutate(n.id)
                  }}
                  // A middle click opens the link in a new tab through auxclick, not click.
                  onAuxClick={(e) => {
                    if (e.button === 1 && !n.read) dismiss.mutate(n.id)
                  }}
                  className={`flex min-w-0 flex-1 flex-col gap-0.5 text-xs ${n.read ? "text-muted-foreground" : "text-foreground"}`}>
                  <span className="flex items-center gap-2">
                    {!n.read && (
                      <>
                        <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-primary" />
                        <span className="sr-only">Unread</span>
                      </>
                    )}
                    <span className="font-medium">{n.title}</span>
                  </span>
                  {n.detail && <span className="truncate text-muted-foreground">{n.detail}</span>}
                  <span className="text-[0.6875rem] text-muted-foreground">
                    {KIND_LABEL[n.kind]} · <Time iso={n.at} />
                  </span>
                </Link>
                {!n.read && (
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Mark "${n.title}" as read`}
                    disabled={dismiss.isPending && dismiss.variables === n.id}
                    onClick={() => dismiss.mutate(n.id)}
                  >
                    Mark read
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
        {refreshFailed && (
          <div className="px-4 py-3 border-t border-border flex items-center gap-3">
            <p role="alert" className="text-xs text-destructive">
              Couldn&apos;t refresh notifications.
            </p>
            <Button size="sm" variant="outline" disabled={query.isFetching} onClick={() => query.refetch()}>
              Retry
            </Button>
          </div>
        )}
        {hasMore && (
          <div className="px-4 py-3 border-t border-border flex items-center gap-3">
            {/* Disabled while a mark-read refetch is in flight so the next page is read after it. */}
            <Button size="sm" variant="outline" disabled={loadingMore || markRead.isPending || dismiss.isPending} onClick={loadMore}>
              {loadingMore ? "Loading…" : loadMoreFailed ? "Retry" : "Load more"}
            </Button>
            {loadMoreFailed && (
              <p role="alert" className="text-xs text-destructive">
                Couldn&apos;t load more notifications.
              </p>
            )}
          </div>
        )}
      </div>
    </>
  )
}

// useSearchParams (via useUrlView) must sit under a Suspense boundary or static prerendering bails out.
export default function NotificationsPage() {
  return (
    <Suspense fallback={null}>
      <NotificationsView />
    </Suspense>
  )
}

