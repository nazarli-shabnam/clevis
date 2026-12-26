"use client"

import { useState } from "react"
import { Time } from "@/components/time"
import Link from "next/link"
import { eventItemHref, repoPageHref } from "@/lib/activity-links"
import type { OrgEvent } from "@/lib/api/types"

const FILTERS = [
  { id: "all", label: "All", type: null },
  { id: "pushes", label: "Pushes", type: "PushEvent" },
  { id: "prs", label: "Pull Requests", type: "PullRequestEvent" },
  { id: "issues", label: "Issues", type: "IssuesEvent" },
  { id: "releases", label: "Releases", type: "ReleaseEvent" },
] as const

type FilterId = (typeof FILTERS)[number]["id"]

interface EventFeedProps {
  events: OrgEvent[]
  isLoading: boolean
  /** Shown when there is nothing to list (default "— no events yet"), e.g. for a week with no events. */
  emptyMessage?: string
}

function RepoLink({ repo }: { repo: string }) {
  const href = repoPageHref(repo)
  return href ? (
    <Link href={href} className="hover:text-foreground hover:underline transition-colors">
      {repo}
    </Link>
  ) : (
    <>{repo}</>
  )
}

/** Opens the pull request or issue on GitHub when the event's summary names one. */
function ItemLink({ repo, summary }: { repo: string; summary: string }) {
  const item = eventItemHref(repo, summary)
  if (!item) return null
  return (
    <a
      href={item.href}
      target="_blank"
      rel="noreferrer"
      aria-label={`Open ${item.label} on GitHub`}
      className="ml-2 hover:text-foreground hover:underline transition-colors"
    >
      {item.label} ↗
    </a>
  )
}

export function EventFeed({ events, isLoading, emptyMessage = "— no events yet" }: EventFeedProps) {
  const [filter, setFilter] = useState<FilterId>("all")

  const activeType = FILTERS.find((f) => f.id === filter)?.type ?? null
  const visible = activeType ? events.filter((e) => e.type === activeType) : events

  return (
    <div>
      <div className="px-4 py-2.5 border-b border-border flex items-center gap-1.5 flex-wrap">
        {FILTERS.map((f) => {
          const active = filter === f.id
          return (
            <button
              key={f.id}
              onClick={() => setFilter(f.id)}
              aria-pressed={active}
              className={`text-xs font-mono px-2 py-1 border transition-colors ${
                active
                  ? "border-primary bg-primary/10 text-foreground"
                  : "border-border text-muted-foreground hover:bg-elevated"
              }`}
            >
              {f.label}
            </button>
          )
        })}
      </div>

      {isLoading ? (
        <div className="divide-y divide-border">
          {Array.from({ length: 4 }).map((_, i) => (
            <div key={i} className="px-4 py-3 flex items-center gap-3 animate-pulse">
              <div className="h-6 w-6 bg-muted rounded-full shrink-0" />
              <div className="flex flex-col gap-1.5 flex-1">
                <div className="h-3 w-56 bg-muted rounded-md" />
                <div className="h-2.5 w-28 bg-muted/60 rounded-md" />
              </div>
            </div>
          ))}
        </div>
      ) : visible.length === 0 ? (
        <div className="px-4 py-8">
          <p className="text-sm text-muted-foreground font-mono">
            {events.length > 0 ? "— no events match this filter" : emptyMessage}
          </p>
        </div>
      ) : (
        <div className="divide-y divide-border">
          {visible.map((event, i) => (
            <div
              key={event.id}
              className="stagger-item px-4 py-3 flex items-start gap-3 hover:bg-elevated transition-colors duration-150 ease-(--ease-out)"
              style={{ animationDelay: `${Math.min(i, 6) * 45}ms` }}
            >
              {/* Empty alt: the actor login is visible text next to it, so don't announce it twice. */}
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img src={event.actor_avatar} alt="" className="h-6 w-6 shrink-0 mt-0.5" />
              <div className="min-w-0 flex-1">
                <p className="text-sm text-foreground/90 truncate">
                  <span className="font-medium">{event.actor}</span> {event.summary}
                </p>
                <p className="text-[0.6875rem] text-muted-foreground/60 font-mono mt-0.5 truncate">
                  <RepoLink repo={event.repo} />
                  <ItemLink repo={event.repo} summary={event.summary} />
                </p>
              </div>
              <span className="text-[0.6875rem] text-muted-foreground whitespace-nowrap shrink-0 mt-0.5">
                <Time iso={event.created_at} />
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
