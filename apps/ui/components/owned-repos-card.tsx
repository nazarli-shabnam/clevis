"use client"

import Link from "next/link"
import { useQuery } from "@tanstack/react-query"
import { api } from "@/lib/api/client"
import { SectionError } from "@/components/section-error"

/** "Repos I own": the repositories whose CODEOWNERS name the signed-in user, with their open critical and high
 * alerts. Teams are not resolved, so a repo owned only through a team is not listed. */
export function OwnedReposCard({ org }: { org: string }) {
  const query = useQuery({ queryKey: ["owned-repos", org], queryFn: () => api.repos.ownedByMe(org), retry: false })
  const data = query.data
  return (
    <section className="card mb-5">
      <div className="px-4 py-3 border-b border-border flex items-center justify-between">
        <span className="section-label">Repos I own</span>
        {data && <span className="stat-chip">{data.repos.length}</span>}
      </div>
      {query.isError ? (
        <SectionError message={`Couldn't load your repositories: ${query.error.message}`} onRetry={() => query.refetch()} />
      ) : !data ? (
        <p className="px-4 py-4 text-sm text-muted-foreground">Loading…</p>
      ) : data.github_login === null ? (
        <p className="px-4 py-4 text-sm text-muted-foreground">
          Link your GitHub account in Settings to see the repositories whose CODEOWNERS name you.
        </p>
      ) : data.repos.length === 0 ? (
        <p className="px-4 py-4 text-sm text-muted-foreground">
          No repository names @{data.github_login} in its CODEOWNERS (repositories owned only through a team are not listed).
        </p>
      ) : (
        <ul className="divide-y divide-border">
          {data.repos.map((r) => (
            <li key={r.repo} className="flex items-center gap-3 px-4 py-2 text-xs">
              <Link href={`/repos/${encodeURIComponent(org)}~${encodeURIComponent(r.repo)}?tab=security`} className="font-medium hover:underline">
                {r.repo}
              </Link>
              <Link
                href={`/security/burndown?kind=all&repo=${encodeURIComponent(`${org}/${r.repo}`)}`}
                className={`ml-auto font-mono ${r.critical > 0 ? "text-destructive" : r.high > 0 ? "text-warning" : "text-muted-foreground"}`}
              >
                {r.critical} critical · {r.high} high
              </Link>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
