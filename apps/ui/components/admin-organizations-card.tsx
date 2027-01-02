"use client"

import { useState } from "react"
import { useQuery } from "@tanstack/react-query"
import { SectionError } from "@/components/section-error"
import { Button } from "@/components/ui/button"
import { api } from "@/lib/api/client"
import { Time } from "@/components/time"

function activity(iso: string | null) {
  return iso ? <Time iso={iso} /> : "None recorded"
}

export function AdminOrganizationsCard() {
  // Listing every tenant is more expensive than loading the caller's own memberships.
  const [open, setOpen] = useState(false)
  const query = useQuery({
    queryKey: ["admin-organizations"],
    queryFn: () => api.adminOrganizations.list(),
    enabled: open,
    retry: false,
  })

  return (
    <div className="card">
      <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
        <h2 className="section-title">All organizations</h2>
        <Button size="sm" variant="outline" aria-expanded={open} aria-controls="workspace-org-list" onClick={() => setOpen(!open)}>
          {open ? "Hide organizations" : "Show organizations"}
        </Button>
      </div>
      <div id="workspace-org-list" hidden={!open}>
        {open && (query.isError ? (
          <SectionError message={`Couldn't load organizations: ${query.error.message}`} onRetry={() => query.refetch()} retrying={query.isFetching} />
        ) : query.isPending ? (
          <p role="status" className="px-4 py-3 text-sm text-muted-foreground">Loading organizations…</p>
        ) : query.data.length === 0 ? (
          <p className="px-4 py-3 text-sm text-muted-foreground">No organizations are connected.</p>
        ) : (
          <ul className="divide-y divide-border border-t border-border">
            {query.data.map((org) => (
              <li key={org.login} className="px-4 py-3">
                <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
                  <span className="break-all">{org.login}</span>
                  {!org.has_enabled_admin && <span className="text-amber-500">No enabled admin</span>}
                </div>
                <dl className="mt-2 grid grid-cols-2 gap-3 text-xs sm:grid-cols-3 lg:grid-cols-5">
                  <div><dt className="text-muted-foreground">Admins</dt><dd>{org.admin_count}</dd></div>
                  <div><dt className="text-muted-foreground">Members</dt><dd>{org.member_count}</dd></div>
                  <div><dt className="text-muted-foreground">GitHub App</dt><dd>{org.has_installation ? "Installed" : "No installation"}</dd></div>
                  <div><dt className="text-muted-foreground">Last scan</dt><dd>{activity(org.last_scan_at)}</dd></div>
                  <div><dt className="text-muted-foreground">Last webhook</dt><dd>{activity(org.last_webhook_at)}</dd></div>
                </dl>
              </li>
            ))}
          </ul>
        ))}
      </div>
    </div>
  )
}
