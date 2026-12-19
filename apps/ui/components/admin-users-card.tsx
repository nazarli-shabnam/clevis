"use client"

import { useState } from "react"
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { Time } from "@/components/time"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Skeleton } from "@/components/ui/skeleton"
import { SectionError } from "@/components/section-error"
import { api } from "@/lib/api/client"
import type { AdminUserOut } from "@/lib/api/types"

const PAGE_SIZE = 50
type Action = "revoke" | "disable" | "enable" | "remove"

const CONFIRM: Record<Action, (u: AdminUserOut) => string> = {
  revoke: (u) => `Sign ${u.email} out of every device?`,
  disable: (u) => `Disable ${u.email}? They are signed out and cannot sign in until you enable the account again.`,
  enable: (u) => `Enable ${u.email}?`,
  remove: (u) => `Delete ${u.email}? This unverified account and everything stored under it is removed.`,
}

/** Workspace-admin account list: who is registered, whether their email is verified, when they were last active,
 * with the actions that need no shell access (sign out everywhere, disable/enable, delete an unverified row). */
export function AdminUsersCard() {
  const queryClient = useQueryClient()
  const [search, setSearch] = useState("")
  const [pending, setPending] = useState<{ user: AdminUserOut; action: Action } | null>(null)
  const query = useInfiniteQuery({
    queryKey: ["admin-users", search],
    queryFn: ({ pageParam }) => api.adminUsers.list(search.trim(), pageParam),
    initialPageParam: undefined as number | undefined,
    getNextPageParam: (last: AdminUserOut[]) => (last.length === PAGE_SIZE ? last[last.length - 1].id : undefined),
    retry: false,
  })
  const run = useMutation({
    mutationFn: async ({ user, action }: { user: AdminUserOut; action: Action }): Promise<void> => {
      if (action === "revoke") await api.adminUsers.revokeSessions(user.id)
      else if (action === "disable") await api.adminUsers.disable(user.id)
      else if (action === "enable") await api.adminUsers.enable(user.id)
      else await api.adminUsers.remove(user.id)
    },
    onSuccess: () => setPending(null),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["admin-users"] }),
  })
  const rows = query.data?.pages.flat() ?? []

  return (
    <div className="card">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-label">Users</span>
        <p className="text-xs text-muted-foreground mt-0.5">
          Every account on this instance. Admin accounts can&apos;t be disabled or deleted here, and only an
          unverified account can be deleted.
        </p>
      </div>
      <div className="px-4 pt-3">
        <Input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search by email" aria-label="Search users by email" />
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
                  {u.last_seen_at ? <Time iso={u.last_seen_at} /> : "never"}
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
          {run.isError && <p role="alert" className="text-destructive">{run.error.message}</p>}
          <div className="flex gap-2">
            <Button size="sm" disabled={run.isPending} onClick={() => run.mutate(pending)}>
              Confirm
            </Button>
            <Button size="sm" variant="outline" disabled={run.isPending} onClick={() => { run.reset(); setPending(null) }}>
              Cancel
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}
