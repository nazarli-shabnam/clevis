"use client"

import { useQuery } from "@tanstack/react-query"
import { api } from "@/lib/api/client"
import { SectionError } from "@/components/section-error"
import { Time } from "@/components/time"
import { useWaivableChecks } from "@/lib/use-waivable-checks"
import type { CheckWaiver, WaiverRequest } from "@/lib/api/types"

const STATUS_CLASS: Record<WaiverRequest["status"], string> = {
  pending: "text-warning",
  approved: "text-success",
  denied: "text-destructive",
}

const scopeOf = (repos: string[] | null) => (repos ? repos.join(", ") : "whole organization")

/** For a member who is not an org admin: what happened to the waivers they asked for, and which waivers apply to the
 * org now. Read-only (deciding and revoking are admin actions on the org settings page). Renders nothing when there is
 * neither. For an admin the API would return everyone's requests, so only render it for members. */
export function MemberWaiversCard({ orgLogin }: { orgLogin: string }) {
  const { titleOf } = useWaivableChecks(orgLogin)
  const requests = useQuery<WaiverRequest[]>({
    queryKey: ["waiver-requests", orgLogin, "mine"],
    queryFn: () => api.waiverRequests.list(orgLogin),
    retry: false,
    // An admin decides or revokes while this page stays open.
    refetchInterval: 60_000,
  })
  const waivers = useQuery<CheckWaiver[]>({ queryKey: ["waivers", orgLogin], queryFn: () => api.waivers.list(orgLogin),
    retry: false,
    // `active` is computed by the API, so an expired waiver only leaves the list on a refetch.
    refetchInterval: 60_000,
  })

  const mine = requests.data ?? []
  const active = (waivers.data ?? []).filter((w) => w.active)
  // Also when a refresh fails: the rows kept from the last good load may be out of date.
  const error = requests.error || waivers.error
  if (!error && mine.length === 0 && active.length === 0) return null

  /** When the waiver an approval created ends. The admin may have changed the requested date, or revoked it since. */
  function outcome(r: WaiverRequest) {
    if (r.status === "pending") return <>· requested expiry <Time iso={r.requested_expires_at} due /></>
    const by = <>by {r.decided_by ?? "an admin"}</>
    if (r.status === "denied") return <>{by}{r.decision_note ? `: ${r.decision_note}` : ""}</>
    const waiver = waivers.data?.find((w) => w.id === r.waiver_id)
    // Revoking clears waiver_id. An id that is not in the list just means the two lists were read at different moments.
    if (!waiver) return <>{by}{r.waiver_id === null && " · waiver since revoked"}</>
    // A server that keeps revoked waivers says so; the browser's clock cannot tell revoked from expired.
    if (waiver.revoked_at) return <>{by} · waiver since revoked</>
    return <>{by} · {waiver.active ? "expires" : "expired"} <Time iso={waiver.expires_at} due /></>
  }

  return (
    <div className="card mt-6">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-title">Waivers</span>
      </div>
      {error && (
        <SectionError
          message={`Couldn't load waivers: ${error.message}`}
          onRetry={() => Promise.all([requests.refetch(), waivers.refetch()])}
          retrying={requests.isFetching || waivers.isFetching}
        />
      )}
      {mine.length > 0 && (
        <>
          <h3 className="px-4 pt-3 text-xs font-medium">Your requests</h3>
          <ul aria-label="Your waiver requests" className="divide-y divide-border">
            {mine.map((r) => (
              <li key={r.id} className="px-4 py-2 text-xs">
                <p className="font-medium text-foreground">
                  {titleOf(r.check_id)}
                  <span className="ml-2 text-muted-foreground font-normal">{scopeOf(r.repos)}</span>
                </p>
                <p className="text-muted-foreground">
                  <span className={`font-medium ${STATUS_CLASS[r.status]}`}>{r.status}</span> {outcome(r)}
                </p>
              </li>
            ))}
          </ul>
        </>
      )}
      {active.length > 0 && (
        <>
          <h3 className="px-4 pt-3 text-xs font-medium">Active waivers</h3>
          <ul aria-label="Active waivers" className="divide-y divide-border">
            {active.map((w) => (
              <li key={w.id} className="px-4 py-2 text-xs">
                <p className="font-medium text-foreground">
                  {titleOf(w.check_id)}
                  <span className="ml-2 text-muted-foreground font-normal">{scopeOf(w.repos)}</span>
                </p>
                <p className="text-muted-foreground">
                  {w.reason} · owner {w.owner} · expires <Time iso={w.expires_at} due />
                </p>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  )
}
