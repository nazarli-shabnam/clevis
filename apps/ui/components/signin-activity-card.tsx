"use client"

import { useInfiniteQuery } from "@tanstack/react-query"
import { Time } from "@/components/time"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { SectionError } from "@/components/section-error"
import { api } from "@/lib/api/client"
import { describeDevice } from "@/lib/user-agent"
import type { SignInActivityOut } from "@/lib/api/types"

const PAGE_SIZE = 20

export const EVENT_LABELS: Record<string, string> = {
  "auth.login": "Signed in",
  "auth.login_failed": "Failed sign-in attempt",
  "auth.mfa_failed": "Failed two-factor attempt",
  "auth.mfa_enabled": "Two-factor authentication turned on",
  "auth.mfa_disabled": "Two-factor authentication turned off",
  "auth.password_set": "Password set",
  "auth.password_changed": "Password changed",
  "auth.password_reset": "Password reset",
  "auth.email_changed": "Email changed",
  "auth.email_verified": "Email verified",
  "auth.github_linked": "GitHub account linked",
  "auth.github_unlinked": "GitHub account unlinked",
  "auth.session_revoked": "A session was signed out",
  "auth.sessions_revoked_others": "Signed out of other devices",
  "auth.sessions_revoked_all": "Signed out of all devices",
  "auth.unverified_registration_replaced": "An unverified account was replaced",
}

export function eventLabel(event: string): string {
  return EVENT_LABELS[event] ?? event.replace(/^auth\./, "").replace(/_/g, " ")
}

/** The account's own security events (sign-ins, failed attempts, changes to how it signs in, ended sessions), so a
 * compromise can be noticed by its owner. Newest first; older entries load on request. */
export function SignInActivityCard() {
  const query = useInfiniteQuery({
    queryKey: ["auth.activity"],
    queryFn: ({ pageParam }) => api.auth.activity(PAGE_SIZE, pageParam),
    initialPageParam: undefined as number | undefined,
    // A full page means there may be older rows; the next page starts below the last id seen.
    getNextPageParam: (last: SignInActivityOut[]) => (last.length === PAGE_SIZE ? last[last.length - 1].id : undefined),
    retry: false,
  })
  const rows = query.data?.pages.flat() ?? []

  return (
    <div className="card">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-label">Recent sign-in activity</span>
      </div>
      <p className="px-4 pt-3 text-xs text-muted-foreground max-w-xl">
        Sign-ins, failed attempts, signed-out sessions and changes to your password, email, two-factor authentication
        or linked GitHub account, with where they came from. If something here is not you, change your password and use &ldquo;Sign out of all devices&rdquo;.
      </p>
      {query.isError && rows.length === 0 ? (
        <SectionError message={query.error.message} onRetry={() => query.refetch()} retrying={query.isFetching} />
      ) : query.isLoading ? (
        <div className="p-4 flex flex-col gap-2">
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-full" />
        </div>
      ) : rows.length === 0 ? (
        <p className="px-4 py-4 text-sm text-muted-foreground">No activity is recorded.</p>
      ) : (
        <ul className="divide-y divide-border">
          {rows.map((r) => (
            <li key={r.id} className="px-4 py-2 text-xs">
              <p className={r.event === "auth.login_failed" || r.event === "auth.mfa_failed" ? "font-medium text-destructive" : "font-medium text-foreground"}>
                {eventLabel(r.event)}
              </p>
              <p className="text-muted-foreground">
                {r.created_at ? <Time iso={r.created_at} /> : "Unknown time"} · {r.ip ?? "Unknown IP"}
                {r.user_agent ? ` · ${describeDevice(r.user_agent)}` : ""}
              </p>
            </li>
          ))}
        </ul>
      )}
      {query.isError && rows.length > 0 && (
        <p role="alert" className="px-4 py-2 text-xs text-destructive">
          Older activity could not be loaded: {query.error.message}
        </p>
      )}
      {query.hasNextPage && (
        <div className="px-4 py-3 border-t border-border">
          <Button size="sm" variant="outline" onClick={() => query.fetchNextPage()} disabled={query.isFetchingNextPage}>
            {query.isFetchingNextPage ? "Loading…" : "Show older"}
          </Button>
        </div>
      )}
    </div>
  )
}
