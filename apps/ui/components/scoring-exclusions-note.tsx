"use client"

import Link from "next/link"
import { useQuery } from "@tanstack/react-query"
import { api } from "@/lib/api/client"

/** Says which repositories the org's score leaves out, so an excluded repo is marked rather than just absent.
 * Renders nothing when there are none, or when the setting cannot be read (a non-member scanning a login). */
export function ScoringExclusionsNote({ orgLogin, matched }: { orgLogin: string; matched?: string[] | null }) {
  const query = useQuery({
    queryKey: ["scoring-exclusions", orgLogin],
    queryFn: () => api.orgs.scoringExclusions(orgLogin),
    enabled: orgLogin.length > 0,
    retry: false,
  })
  const patterns = query.data?.patterns ?? []
  const skipped = matched ?? []
  if (patterns.length === 0 && skipped.length === 0) return null
  return (
    <p className="mb-4 text-xs text-muted-foreground" role="note">
      {patterns.length > 0 && (
        <>
          The organization currently leaves these out of scoring:{" "}
          <span className="font-mono">{patterns.join(", ")}</span>.{" "}
        </>
      )}
      {skipped.length > 0 && (
        <>
          This scan skipped {skipped.length}:{" "}
          <span className="font-mono">
            {skipped.slice(0, 10).join(", ")}
            {skipped.length > 10 ? ", …" : ""}
          </span>
          .{" "}
        </>
      )}
      Archived repositories are always left out.{" "}
      <Link href={`/settings/org/${encodeURIComponent(orgLogin)}/settings#scanning`} className="text-primary hover:underline">
        Change in settings
      </Link>
    </p>
  )
}
