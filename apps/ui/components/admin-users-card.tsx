"use client"

import { useState } from "react"
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { Time } from "@/components/time"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Skeleton } from "@/components/ui/skeleton"
import { SectionError } from "@/components/section-error"
import { api } from "@/lib/api/client"
import { useAuth } from "@/lib/auth-context"
import type { AdminUserOut } from "@/lib/api/types"

const PAGE_SIZE = 50
type Action = "revoke" | "disable" | "enable" | "remove" | "makeAdmin" | "handOver" | "revokeAdmin" | "verifyEmail"
// Granting or taking the instance-wide role asks for the acting admin's password.
const NEEDS_PASSWORD: Action[] = ["makeAdmin", "handOver", "revokeAdmin"]

const CONFIRM: Record<Action, (u: AdminUserOut) => string> = {
  revoke: (u) => `Sign ${u.email} out of every device?`,
  disable: (u) => `Disable ${u.email}? They are signed out and cannot sign in until you enable the account again.`,
  enable: (u) => `Enable ${u.email}?`,
  remove: (u) => `Delete ${u.email}? This unverified account and everything stored under it is removed.`,
  makeAdmin: (u) => `Make ${u.email} a workspace admin as well? They get full control of instance settings. Enter your password to confirm.`,
  handOver: (u) => `Hand the workspace admin role over to ${u.email}? You stop being a workspace admin. Enter your password to confirm.`,
  revokeAdmin: (u) => `Remove ${u.email} as a workspace admin? Enter your password to confirm.`,
  verifyEmail: (u) =>
    `Mark ${u.email} as verified? Only do this after confirming they own that address: it lets them sign in (the way out on a server without email delivery).`,
}

/** Workspace-admin account list: who is registered, whether their email is verified, when they were last active,
 * with the actions that need no shell access (sign out everywhere, disable/enable, delete an unverified row). */
export function AdminUsersCard() {
  const queryClient = useQueryClient()
  const { user: me, updateUser } = useAuth()
  const [password, setPassword] = useState("")
  const [search, setSearch] = useState("")
  const [state, setState] = useState<"" | "unverified" | "disabled" | "admin">("")
  const [pending, setPending] = useState<{ user: AdminUserOut; action: Action } | null>(null)
  const query = useInfiniteQuery({
    queryKey: ["admin-users", search, state],
    queryFn: ({ pageParam }) => api.adminUsers.list(search.trim(), pageParam, state || undefined),
    initialPageParam: undefined as number | undefined,
    getNextPageParam: (last: AdminUserOut[]) => (last.length === PAGE_SIZE ? last[last.length - 1].id : undefined),
    retry: false,
  })
  const run = useMutation({
    mutationFn: async ({ user, action }: { user: AdminUserOut; action: Action }): Promise<void> => {
      if (action === "revoke") await api.adminUsers.revokeSessions(user.id)
      else if (action === "disable") await api.adminUsers.disable(user.id)
      else if (action === "enable") await api.adminUsers.enable(user.id)
      else if (action === "makeAdmin") await api.adminUsers.makeAdmin(user.id, password, false)
      else if (action === "handOver") await api.adminUsers.makeAdmin(user.id, password, true)
      else if (action === "revokeAdmin") await api.adminUsers.revokeAdmin(user.id, password)
      else if (action === "verifyEmail") await api.auth.adminVerifyEmail(user.email)
      else await api.adminUsers.remove(user.id)
    },
    onSuccess: (_data, { action }) => {
      setPending(null)
      setPassword("")
      // Handing the role over ends this account's admin rights; the page must stop offering admin tools.
      if (action === "handOver") updateUser({ is_workspace_admin: false })
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["admin-users"] }),
  })
  const rows = query.data?.pages.flat() ?? []

  return (
    <div className="card">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-label">Users</span>
        <p className="text-xs text-muted-foreground mt-0.5">
          Every account on this instance. Admin accounts can&apos;t be disabled or deleted here, and only an
          unverified account can be deleted. Add a second workspace admin so the role is never held by one person.
        </p>
      </div>
      <div className="px-4 pt-3 flex gap-2">
        <Input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search by email" aria-label="Search users by email" />
        {/* Filtered server-side, so a state further down the list is not missed by paging. */}
        <select
          aria-label="Filter by account state"
          value={state}
          onChange={(e) => setState(e.currentTarget.value as typeof state)}
          className="text-xs card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
        >
          <option value="">All states</option>
          <option value="unverified">Unverified</option>
          <option value="disabled">Disabled</option>
          <option value="admin">Admin</option>
        </select>
      </div>
      {query.isError ? (
        <SectionError message={query.error.message} onRetry={() => query.refetch()} retrying={query.isFetching} />
      ) : query.isLoading ? (
        <div className="p-4 flex flex-col gap-2">
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-10 w-full" />
        </div>
      ) : rows.length === 0 ? (
        <p className="px-4 py-4 text-sm text-muted-foreground">No accounts match.</p>
      ) : (
        <ul className="divide-y divide-border mt-3">
          {rows.map((u) => (
            <li key={u.id} className="flex flex-wrap items-center gap-3 px-4 py-3">
              <div className="min-w-0 flex-1 text-xs">
                <p className="font-medium text-foreground break-all">
                  {u.email}
                  {u.is_workspace_admin && <span className="ml-2 text-primary">Admin</span>}
                  {u.disabled && <span className="ml-2 text-destructive">Disabled</span>}
                </p>
                <p className="text-muted-foreground">
                  {u.email_verified ? "Verified" : "Unverified"}
                  {u.github_login ? ` · GitHub @${u.github_login}` : ""} · last active{" "}
                  {u.last_seen_at ? <Time iso={u.last_seen_at} /> : "never"} · two-factor {u.two_factor ? "on" : "off"}
                </p>
                <p className="text-muted-foreground">
                  {u.orgs.length ? u.orgs.map((o) => `${o.org} (${o.role})`).join(", ") : "No organizations"}
                </p>
              </div>
              <div className="flex gap-2">
                <Button size="sm" variant="outline" aria-label={`Sign out ${u.email} everywhere`} onClick={() => setPending({ user: u, action: "revoke" })}>
                  Sign out
                </Button>
                {!u.is_workspace_admin && (
                  <Button
                    size="sm"
                    variant="outline"
                    aria-label={`${u.disabled ? "Enable" : "Disable"} ${u.email}`}
                    onClick={() => setPending({ user: u, action: u.disabled ? "enable" : "disable" })}
                  >
                    {u.disabled ? "Enable" : "Disable"}
                  </Button>
                )}
                {u.id !== me?.id && u.email_verified && !u.disabled && (
                  <>
                    {!u.is_workspace_admin && (
                      <Button size="sm" variant="outline" aria-label={`Make ${u.email} a workspace admin`} onClick={() => setPending({ user: u, action: "makeAdmin" })}>
                        Make admin
                      </Button>
                    )}
                    <Button size="sm" variant="outline" aria-label={`Hand the admin role over to ${u.email}`} onClick={() => setPending({ user: u, action: "handOver" })}>
                      Hand over
                    </Button>
                  </>
                )}
                {u.is_workspace_admin && u.id !== me?.id && (
                  <Button size="sm" variant="outline" aria-label={`Remove ${u.email} as workspace admin`} onClick={() => setPending({ user: u, action: "revokeAdmin" })}>
                    Remove admin
                  </Button>
                )}
                {!u.email_verified && (
                  <Button size="sm" variant="outline" aria-label={`Mark ${u.email} as verified`} onClick={() => setPending({ user: u, action: "verifyEmail" })}>
                    Mark verified
                  </Button>
                )}
                {!u.is_workspace_admin && !u.email_verified && (
                  <Button size="sm" variant="outline" aria-label={`Delete ${u.email}`} onClick={() => setPending({ user: u, action: "remove" })}>
                    Delete
                  </Button>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
      {query.hasNextPage && (
        <div className="px-4 py-3 border-t border-border">
          <Button size="sm" variant="outline" onClick={() => query.fetchNextPage()} disabled={query.isFetchingNextPage}>
            {query.isFetchingNextPage ? "Loading…" : "Show more"}
          </Button>
        </div>
      )}
      {pending && (
        <div role="alertdialog" aria-label="Confirm" className="border-t border-border px-4 py-3 flex flex-col gap-2 text-xs">
          <p>{CONFIRM[pending.action](pending.user)}</p>
          {NEEDS_PASSWORD.includes(pending.action) && (
            <Input
              type="password"
              autoComplete="current-password"
              aria-label="Your password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          )}
          {run.isError && <p role="alert" className="text-destructive">{run.error.message}</p>}
          <div className="flex gap-2">
            <Button
              size="sm"
              disabled={run.isPending || (NEEDS_PASSWORD.includes(pending.action) && !password)}
              onClick={() => run.mutate(pending)}
            >
              Confirm
            </Button>
            <Button size="sm" variant="outline" disabled={run.isPending} onClick={() => { run.reset(); setPending(null); setPassword("") }}>
              Cancel
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}
