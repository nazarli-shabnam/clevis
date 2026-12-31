"use client"

import { useState } from "react"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { api } from "@/lib/api/client"
import { invalidateAutomationRepos } from "@/lib/query-invalidation"
import type { AutomationName, AutomationSchedules } from "@/lib/api/types"

const LABELS: Record<AutomationName, string> = {
  pr_nudges: "Stale-PR nudges",
  dependabot_triage: "Dependabot triage",
  stale_cache_clear: "Idle-cache clearing",
}
const NAMES = Object.keys(LABELS) as AutomationName[]

/** Opt repositories in by name, so new ones are covered without an admin adding each. A per-repo exclusion wins. */
export function AutomationPatterns({
  orgLogin,
  data,
}: {
  orgLogin: string
  data: AutomationSchedules
}) {
  const queryClient = useQueryClient()
  const [automation, setAutomation] = useState<AutomationName>("pr_nudges")
  const [name, setName] = useState("")
  const [idleDays, setIdleDays] = useState("7")
  const days = Number(idleDays)
  const value = name.trim()
  const isPattern = /[*?]/.test(value)
  const daysOk = Number.isInteger(days) && days >= 1 && days <= 90

  const done = () => {
    setName("")
    return invalidateAutomationRepos(queryClient, orgLogin)
  }
  const pattern = useMutation({
    mutationFn: (body: { automation: AutomationName; pattern: string; enabled: boolean; idle_days?: number }) =>
      api.orgs.setAutomationPattern(orgLogin, body),
    onSuccess: done,
  })
  const exclude = useMutation({
    mutationFn: ({ automation, repo }: { automation: AutomationName; repo: string }) => {
      const [owner, short, extra] = repo.includes("/") ? repo.split("/") : [orgLogin, repo]
      // Dropping a third segment would exclude a different repository than the one typed.
      if (!owner || !short || extra !== undefined) return Promise.reject(new Error(`Not a repository name: ${repo}`))
      if (automation === "pr_nudges") return api.orgs.setPrNudgeRepo(orgLogin, owner, short, false)
      if (automation === "stale_cache_clear") return api.orgs.setStaleCacheRepo(orgLogin, owner, short, false, 7)
      return api.dependabotTriage.setRepo(orgLogin, owner, short, { enabled: false })
    },
    onSuccess: done,
  })

  const restore = useMutation({
    mutationFn: ({ automation, repo }: { automation: AutomationName; repo: string }) => {
      const [owner, short] = repo.split("/")
      return api.orgs.removeAutomationExclusion(orgLogin, owner, short, automation)
    },
    onSuccess: () => invalidateAutomationRepos(queryClient, orgLogin),
  })

  return (
    <div className="flex flex-col gap-1.5">
      <span className="text-xs font-medium text-foreground">Name patterns</span>
      <p className="text-xs text-muted-foreground">
        A pattern such as <code>svc-*</code> covers every matching repository, including ones created later. An excluded
        repository is left out even when it matches.
      </p>
      <ul className="flex flex-col gap-1">
        {NAMES.flatMap((key) => [
          ...data.patterns[key].map((full) => (
            <li key={`${key}:${full}`} className="flex items-center gap-2 text-xs">
              <span>{LABELS[key]}:</span>
              <span className="font-mono">{full}</span>
              {key === "stale_cache_clear" && (
                <span className="text-muted-foreground">idle for {data.stale_cache_patterns[full]}+ days</span>
              )}
              <button
                type="button"
                className="text-muted-foreground hover:text-foreground"
                disabled={pattern.isPending}
                onClick={() =>
                  pattern.mutate({
                    automation: key,
                    pattern: full.slice(full.indexOf("/") + 1),
                    enabled: false,
                    idle_days: data.stale_cache_patterns[full],
                  })
                }
                aria-label={`Remove pattern ${full} from ${LABELS[key]}`}
              >
                Remove
              </button>
            </li>
          )),
          ...data.excluded_repos[key].map((repo) => (
            <li key={`${key}:!${repo}`} className="text-xs text-muted-foreground">
              {LABELS[key]}: <span className="font-mono">{repo}</span> excluded{" "}
              <button
                type="button"
                className="hover:text-foreground"
                disabled={restore.isPending}
                onClick={() => restore.mutate({ automation: key, repo })}
                aria-label={`Stop excluding ${repo} from ${LABELS[key]}`}
              >
                Stop excluding
              </button>
            </li>
          )),
        ])}
      </ul>
      <form
        className="flex items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault()
          if (!value) return
          if (!isPattern) return exclude.mutate({ automation, repo: value })
          if (automation !== "stale_cache_clear") return pattern.mutate({ automation, pattern: value, enabled: true })
          if (daysOk) pattern.mutate({ automation, pattern: value, enabled: true, idle_days: days })
        }}
      >
        <select
          value={automation}
          onChange={(e) => setAutomation(e.target.value as AutomationName)}
          aria-label="Automation for the pattern"
          className="h-7 rounded-md border border-border bg-background px-2 text-xs"
        >
          {NAMES.map((key) => (
            <option key={key} value={key}>
              {LABELS[key]}
            </option>
          ))}
        </select>
        <Input
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="svc-* or a repo to exclude"
          aria-label="Name pattern or repository to exclude"
          className="h-7 text-xs max-w-60"
        />
        {automation === "stale_cache_clear" && isPattern && (
          <Input
            type="number"
            min={1}
            max={90}
            value={idleDays}
            onChange={(e) => setIdleDays(e.target.value)}
            aria-label="Idle days for the pattern"
            className="h-7 text-xs w-16"
          />
        )}
        <Button type="submit" size="sm" variant="outline" disabled={!value || pattern.isPending || exclude.isPending}>
          {isPattern || !value ? "Add pattern" : "Exclude"}
        </Button>
      </form>
      {[pattern, exclude, restore].map(
        (mutation, i) =>
          mutation.isError && (
            <p key={i} role="alert" className="text-xs text-destructive">
              {mutation.error?.message}
            </p>
          ),
      )}
    </div>
  )
}
