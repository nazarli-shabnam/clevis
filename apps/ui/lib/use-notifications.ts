"use client"

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { api } from "@/lib/api/client"
import { useActiveScope } from "@/lib/active-scope"
import type { MyOrgMembership, NotificationFeed, NotificationKind, NotificationPreferences, NotificationSnooze } from "@/lib/api/types"

// GitHub logins are case-insensitive; lowercase so every producer and invalidator lands on the same key.
export const notificationsKey = (org: string) => ["notifications", org.toLowerCase()] as const
export const notificationPrefsKey = (org: string) => ["notification-preferences", org] as const

const REFRESH_MS = 60_000
/** The full feed is an infinite query, and a refetch interval re-requests every loaded page one after another. So it
 * polls only while a single page is loaded; once the reader has paged back through older items it stops, rather than
 * costing one request per page per minute (the Audit page does the same, #1117). */
export const fullFeedRefetchInterval = (pageCount: number) => (pageCount > 1 ? false : REFRESH_MS)
// What the /notifications page asks for: the API's widest window, one page at a time. Older pages are
// fetched with the `before` cursor (the `at` of the last item already loaded).
export const FULL_FEED_PAGE = 50
const FULL_FEED = { days: 90, limit: FULL_FEED_PAGE }

/** The active org's notification feed, a mark-all-read action and a mark-one-read action. Org scopes
 * only: notifications are an org feature, so a personal scope gets an idle result. The bell and Overview
 * share the default feed; `full` asks for the long window the /notifications page lists, paged with
 * `loadMore`. */
export function useNotifications({ full = false }: { full?: boolean } = {}) {
  const { scope } = useActiveScope()
  const org = scope?.kind === "org" ? scope.login : ""
  const queryClient = useQueryClient()
  // A workspace admin can keep an org scope through a saved token alone; the notification routes need a
  // membership and answer 403, so do not call them for such an org. A failed lookup assumes membership.
  const mine = useQuery<MyOrgMembership[]>({ queryKey: ["my-orgs"], queryFn: () => api.orgs.mine(), retry: false, enabled: org !== "" })
  const notMember = org !== "" && mine.isSuccess && !mine.data.some((m) => m.org_login.toLowerCase() === org.toLowerCase())
  // Wait for the membership answer so a not-a-member scope never fires the 403ing request even once.
  const feedReady = org !== "" && !mine.isPending && !notMember

  const short = useQuery<NotificationFeed>({
    queryKey: notificationsKey(org),
    queryFn: () => api.notifications.feed(org),
    enabled: feedReady && !full,
    retry: false,
    refetchInterval: REFRESH_MS,
  })
  const long = useInfiniteQuery({
    queryKey: [...notificationsKey(org), "full"],
    queryFn: ({ pageParam }) => api.notifications.feed(org, { ...FULL_FEED, ...pageParam }),
    initialPageParam: undefined as { before: string; before_id: string } | undefined,
    // A full page means there may be older items; the next page starts before the last one shown.
    getNextPageParam: (last) => {
      const tail = last.items[last.items.length - 1]
      return last.items.length === FULL_FEED_PAGE ? { before: tail.at, before_id: tail.id } : undefined
    },
    enabled: feedReady && full,
    retry: false,
    refetchInterval: (query) => fullFeedRefetchInterval(query.state.data?.pages.length ?? 0),
  })
  const pages = long.data?.pages
  // Only the first page carries the unread count (later pages are older items).
  const items = full ? (pages?.flatMap((p) => p.items) ?? []) : (short.data?.items ?? [])
  const unread = full ? (pages?.[0]?.unread_count ?? 0) : (short.data?.unread_count ?? 0)
  const { isError, error, isFetching, refetch, dataUpdatedAt } = full ? long : short
  // The feed queries stay disabled until the membership answer arrives, and a disabled query is not "loading", so
  // count that wait as loading or an empty cache shows "nothing yet" before the feed is even requested.
  const isLoading = (full ? long : short).isLoading || (org !== "" && mine.isPending)
  // A failed "Load more" keeps the loaded list on screen; it is reported separately from a failed first load.
  const loadMoreFailed = full && long.isFetchNextPageError
  // A failed background refresh with a list already loaded keeps the list on screen (`refreshFailed`);
  // only a failure with nothing to show replaces it.
  const refreshFailed = isError && !loadMoreFailed && items.length > 0
  const query = { isError: isError && !loadMoreFailed && items.length === 0, error: error as Error, isLoading, isFetching, refetch, dataUpdatedAt }

  const markRead = useMutation({
    // Items are newest first; mark up to the newest one this feed actually showed.
    mutationFn: () => api.notifications.markRead(org, items[0]?.at),
    // Prefix match: refreshes the bell's feed and the full page's together.
    onSuccess: () => queryClient.invalidateQueries({ queryKey: notificationsKey(org) }),
  })

  const dismiss = useMutation({
    mutationFn: (itemId: string) => api.notifications.dismiss(org, itemId),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: notificationsKey(org) }),
  })

  const markKindRead = useMutation({
    mutationFn: (kind: NotificationKind) => api.notifications.markKindRead(org, kind),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: notificationsKey(org) }),
  })

  const more = { hasMore: !!long.hasNextPage, loadingMore: long.isFetchingNextPage, loadMoreFailed, refreshFailed, loadMore: () => long.fetchNextPage() }
  return { org, notMember, query, markRead, dismiss, markKindRead, items, unread, ...more }
}

export const notificationSnoozesKey = (org: string) => ["notification-snoozes", org] as const

/** The caller's active snoozes for `org`; snoozing or cancelling refreshes the feed and the bell badge. */
export function useNotificationSnoozes(org: string) {
  const queryClient = useQueryClient()
  const query = useQuery<NotificationSnooze[]>({
    queryKey: notificationSnoozesKey(org),
    queryFn: () => api.notifications.snoozes(org),
    enabled: org !== "",
    retry: false,
  })
  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: notificationSnoozesKey(org) }),
      queryClient.invalidateQueries({ queryKey: notificationsKey(org) }),
    ])
  const snooze = useMutation({
    mutationFn: (v: { scope: NotificationSnooze["scope"]; target: string; days: number }) =>
      api.notifications.snooze(org, v.scope, v.target, v.days),
    onSuccess: refresh,
  })
  const cancel = useMutation({
    mutationFn: (v: { scope: NotificationSnooze["scope"]; target: string }) =>
      api.notifications.cancelSnooze(org, v.scope, v.target),
    onSuccess: refresh,
  })
  return { query, snooze, cancel, snoozes: query.data ?? [] }
}

/** The caller's muted notification kinds for `org`. Loaded only while `enabled` (the settings panel is
 * open), and changing them refreshes the feed so the list and the unread badge drop or regain the kind. */
export function useNotificationPreferences(org: string, enabled: boolean) {
  const queryClient = useQueryClient()
  const query = useQuery<NotificationPreferences>({
    queryKey: notificationPrefsKey(org),
    queryFn: () => api.notifications.preferences(org),
    enabled: enabled && org !== "",
    retry: false,
  })
  const save = useMutation({
    mutationFn: (muted: NotificationKind[]) => api.notifications.setPreferences(org, muted),
    onSuccess: (data) => {
      queryClient.setQueryData(notificationPrefsKey(org), data)
      return queryClient.invalidateQueries({ queryKey: notificationsKey(org) })
    },
  })
  return { query, save, muted: query.data?.muted_kinds ?? [] }
}
