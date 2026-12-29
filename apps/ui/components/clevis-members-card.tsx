"use client"

import { useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { CircleNotch, DownloadSimple } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { SectionError } from "@/components/section-error"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"
import { downloadBlob } from "@/lib/download"
import { useAuth } from "@/lib/auth-context"
import {
  filterMembers,
  memberAccessKind,
  NO_MEMBER_ACCESS_FILTERS,
  type MemberAccessFilters,
  type MemberAccessKind,
  type MemberRoleFilter,
  type MemberSourceFilter,
} from "@/lib/member-access-filter"
import type { OrgMembership } from "@/lib/api/types"

type Role = "member" | "admin"

const ACCESS_KIND_LABELS: Record<MemberAccessKind, string> = {
  invite: "Invited",
  pat: "Connected with a token",
  github: "Managed by GitHub",
}

/** Who has Clevis access to the org. Members that mirror GitHub are read-only (the next GitHub sync would
 * undo a manual change); invite-sourced ones, e.g. contractors, can be re-roled or removed by an org admin. */
export function ClevisMembersCard({ orgLogin }: { orgLogin: string }) {
  const queryClient = useQueryClient()
  const { user: me } = useAuth()
  const queryKey = ["org-memberships", orgLogin]
  const query = useQuery<OrgMembership[]>({ queryKey, queryFn: () => api.orgMemberships.list(orgLogin), retry: false })
  const [removing, setRemoving] = useState<OrgMembership | null>(null)
  // A role picked in the select waits here until confirmed; the select is controlled, so cancelling leaves it unchanged.
  const [pendingRole, setPendingRole] = useState<{ member: OrgMembership; role: Role } | null>(null)
  const [filters, setFilters] = useState<MemberAccessFilters>(NO_MEMBER_ACCESS_FILTERS)
  const visible = query.data ? filterMembers(query.data, filters) : []

  // The caller may be the member they just changed (an admin demoting or removing themselves while another admin
  // remains), and ["my-orgs"] is where every page reads the caller's own role for admin gating; leaving it stale
  // keeps the admin UI up until a reload, and the next admin action then 403s.
  const refresh = () =>
    Promise.all([queryClient.invalidateQueries({ queryKey }), queryClient.invalidateQueries({ queryKey: ["my-orgs"] })])

  const setRole = useMutation({
    mutationFn: ({ userId, role }: { userId: number; role: Role }) => api.orgMemberships.setRole(orgLogin, userId, role),
    onSettled: () => {
      setPendingRole(null)
      return refresh()
    },
  })

  const roleDialog = (() => {
    if (!pendingRole) return { title: "", description: "" }
    const { member, role } = pendingRole
    const name = member.email
    if (role === "admin") {
      return {
        title: `Make ${name} an admin?`,
        description: "Admins can change the roles of invited members, remove them and change organization settings.",
      }
    }
    if (me?.id === member.user_id) {
      return {
        title: "Demote yourself to member?",
        description: `You will lose access to these settings for ${orgLogin} immediately. Only another admin can make you an admin again.`,
      }
    }
    return {
      title: `Change ${name} to member?`,
      description: `They lose admin rights to ${orgLogin} immediately and can no longer change these settings.`,
    }
  })()
  const remove = useMutation({
    mutationFn: (userId: number) => api.orgMemberships.remove(orgLogin, userId),
    onSettled: () => {
      setRemoving(null)
      return refresh()
    },
  })

  // The access review for an auditor: role, source, joined, last sign-in and 2FA for everyone, not just this list.
  const exportCsv = useMutation({
    mutationFn: () => api.orgMemberships.exportCsv(orgLogin),
    onSuccess: ({ blob, filename }) => downloadBlob(filename, blob),
  })

  return (
    <div className="card mb-4">
      <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
        <span className="section-title">Clevis access</span>
        <Button size="sm" variant="outline" onClick={() => exportCsv.mutate()} disabled={exportCsv.isPending}>
          <DownloadSimple className="size-3.5" /> {exportCsv.isPending ? "Preparing…" : "Export CSV"}
        </Button>
      </div>
      {exportCsv.isError && (
        <p role="alert" className="px-4 pt-3 text-xs text-destructive">
          Couldn&apos;t export: {exportCsv.error instanceof Error ? exportCsv.error.message : "unknown error"}
        </p>
      )}
      <p className="px-4 pt-3 text-xs text-muted-foreground">
        Everyone with access to {orgLogin} in Clevis. Members managed by GitHub follow their GitHub organization role;
        invited members (and, without an App installation, token-connected ones) can be changed or removed here. An organization always keeps at least one admin.
      </p>
      {query.isLoading ? (
        <div className="px-4 py-4 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Loading…
        </div>
      ) : query.isError || !query.data ? (
        <SectionError
          message={`Couldn't load members: ${query.error instanceof Error ? query.error.message : "unknown error"}`}
          onRetry={() => query.refetch()}
          retrying={query.isFetching}
        />
      ) : (
        <>
        <div className="px-4 pt-3 flex flex-wrap items-center gap-2">
          <Input
            aria-label="Search Clevis access"
            placeholder="Search login, email or name…"
            value={filters.query}
            onChange={(e) => setFilters((f) => ({ ...f, query: e.target.value }))}
            className="h-7 w-56 text-xs"
          />
          <select
            aria-label="Filter by role"
            value={filters.role}
            onChange={(e) => setFilters((f) => ({ ...f, role: e.target.value as MemberRoleFilter }))}
            className="text-xs card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
          >
            <option value="all">All roles</option>
            <option value="member">Member</option>
            <option value="admin">Admin</option>
          </select>
          <select
            aria-label="Filter by source"
            value={filters.source}
            onChange={(e) => setFilters((f) => ({ ...f, source: e.target.value as MemberSourceFilter }))}
            className="text-xs card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
          >
            <option value="all">All sources</option>
            {Object.entries(ACCESS_KIND_LABELS).map(([value, label]) => (
              <option key={value} value={value}>{label}</option>
            ))}
          </select>
          <span className="text-xs text-muted-foreground">{visible.length} of {query.data.length}</span>
        </div>
        {visible.length === 0 ? (
          <p role="status" className="px-4 py-4 text-xs text-muted-foreground">No members match your search.</p>
        ) : (
        <ul className="divide-y divide-border">
          {visible.map((m) => (
            <li key={m.user_id} className="px-4 py-2 flex items-center justify-between gap-3 text-xs">
              <div className="min-w-0">
                <p className="font-medium text-foreground truncate">
                  {m.name ?? m.email}
                  {m.github_login && <span className="ml-2 font-mono font-normal text-muted-foreground">@{m.github_login}</span>}
                </p>
                <p className="text-muted-foreground truncate">{m.name ? `${m.email} · ` : ""}{ACCESS_KIND_LABELS[memberAccessKind(m)]}</p>
              </div>
              {m.editable ? (
                <div className="flex shrink-0 items-center gap-2">
                  <select
                    aria-label={`Role of ${m.email}`}
                    value={m.role}
                    disabled={setRole.isPending}
                    onChange={(e) => setPendingRole({ member: m, role: e.target.value as Role })}
                    className="text-xs card text-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
                  >
                    <option value="member">Member</option>
                    <option value="admin">Admin</option>
                  </select>
                  <Button variant="outline" size="sm" onClick={() => setRemoving(m)} aria-label={`Remove ${m.email}`}>
                    Remove
                  </Button>
                </div>
              ) : (
                <span className="shrink-0 text-muted-foreground capitalize">{m.role}</span>
              )}
            </li>
          ))}
        </ul>
        )}
        </>
      )}
      {setRole.isError && (
        <p role="alert" className="px-4 pb-2 text-xs text-destructive">
          Couldn&apos;t change the role: {setRole.error.message}
        </p>
      )}
      {remove.isError && (
        <p role="alert" className="px-4 pb-2 text-xs text-destructive">
          Couldn&apos;t remove the member: {remove.error.message}
        </p>
      )}
      <ConfirmDialog
        open={pendingRole !== null}
        onOpenChange={(open) => !open && setPendingRole(null)}
        title={roleDialog.title}
        description={roleDialog.description}
        confirmLabel="Change role"
        variant="default"
        pending={setRole.isPending}
        onConfirm={() => pendingRole && setRole.mutate({ userId: pendingRole.member.user_id, role: pendingRole.role })}
      />
      <ConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => !open && setRemoving(null)}
        title={`Remove ${removing?.email ?? "member"}?`}
        description={`They lose their Clevis access to ${orgLogin} immediately. They can be invited again later.`}
        confirmLabel="Remove"
        pending={remove.isPending}
        onConfirm={() => removing && remove.mutate(removing.user_id)}
      />
    </div>
  )
}
