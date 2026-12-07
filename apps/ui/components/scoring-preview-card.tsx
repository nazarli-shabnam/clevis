"use client"

import { useMutation } from "@tanstack/react-query"
import { CircleNotch } from "@phosphor-icons/react"
import { useState } from "react"
import { api } from "@/lib/api/client"
import type { ScoreSummary, ScoringPreviewRequest } from "@/lib/api/types"

type Hygiene = "current" | "on" | "off" | "follow"

const show = (s: ScoreSummary) => (s.score === null ? "no score" : `${s.score}`)

/** Org admins see what the newest stored scan would score under a proposed policy, without rescanning or saving. */
export function ScoringPreviewCard({ orgLogin }: { orgLogin: string }) {
  const [hygiene, setHygiene] = useState<Hygiene>("current")
  const [exclusions, setExclusions] = useState("")
  const preview = useMutation({
    mutationFn: () => {
      const body: ScoringPreviewRequest = {}
      if (hygiene !== "current") body.hygiene = hygiene
      const patterns = exclusions.split(/[\s,]+/).filter(Boolean)
      if (patterns.length > 0) body.exclusions = { patterns }
      return api.orgs.scoringPreview(orgLogin, body)
    },
  })
  const data = preview.data

  return (
    <div className="card mb-4">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-title">Preview a scoring change</span>
      </div>
      <div className="p-4 flex flex-col gap-3">
        <p className="text-xs text-muted-foreground">
          Re-scores the latest stored scan under a proposed policy and your current waivers, without rescanning. Nothing is saved.
        </p>
        <div className="flex flex-col gap-1">
          <label htmlFor="preview-hygiene" className="text-xs font-medium text-foreground">
            Repo hygiene checks
          </label>
          <select
            id="preview-hygiene"
            value={hygiene}
            onChange={(e) => setHygiene(e.target.value as Hygiene)}
            className="text-xs card text-foreground px-2 py-1.5 max-w-72 focus:outline-none focus:ring-1 focus:ring-ring"
          >
            <option value="current">Keep the current setting</option>
            <option value="on">Count them</option>
            <option value="off">Leave them out</option>
            <option value="follow">Follow the instance setting</option>
          </select>
        </div>
        <div className="flex flex-col gap-1">
          <label htmlFor="preview-exclusions" className="text-xs font-medium text-foreground">
            Excluded repositories (optional)
          </label>
          <input
            id="preview-exclusions"
            value={exclusions}
            onChange={(e) => setExclusions(e.target.value)}
            placeholder="legacy-*, sandbox"
            className="text-xs card text-foreground px-2 py-1.5 max-w-72 focus:outline-none focus:ring-1 focus:ring-ring"
          />
        </div>
        <div>
          <button
            type="button"
            disabled={preview.isPending}
            onClick={() => preview.mutate()}
            className="text-xs card px-3 py-1.5 text-foreground hover:bg-accent disabled:opacity-50"
          >
            {preview.isPending ? <CircleNotch className="size-3.5 animate-spin" /> : "Preview"}
          </button>
        </div>
        {preview.isError && (
          <p role="alert" className="text-xs text-destructive">
            {preview.error instanceof Error ? preview.error.message : "Couldn't preview the change."}
          </p>
        )}
        {data && (
          <div role="status" className="text-xs text-foreground flex flex-col gap-1">
            {data.after ? (
              <p>
                Score {show(data.before)} &rarr; <strong>{show(data.after)}</strong> ({data.after.failed_checks} of{" "}
                {data.after.scored_checks} scored checks failing, from {data.before.failed_checks} of {data.before.scored_checks}).
              </p>
            ) : (
              <>
                <p>
                  Can&rsquo;t be previewed exactly. The latest scan scored {show(data.before)}.
                </p>
                {data.reasons.map((r) => (
                  <p key={r} className="text-muted-foreground">
                    {r}
                  </p>
                ))}
              </>
            )}
            <p className="text-muted-foreground">Based on the scan from {new Date(data.scanned_at).toLocaleString()}.</p>
          </div>
        )}
      </div>
    </div>
  )
}
