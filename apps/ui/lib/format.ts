/** Pure formatting utilities — no React deps, no side effects. */

/** "just now" | "3 minutes ago" | "2 days ago" | "1 month ago" */
export function relativeTime(iso: string): string {
  const now = Date.now()
  const then = new Date(iso).getTime()
  if (isNaN(then)) return "unknown"
  const diffMs = now - then
  // Future timestamps — treat as "just now" rather than crashing
  if (diffMs < 0) return "just now"
  const sec = Math.floor(diffMs / 1000)
  if (sec < 60)    return "just now"
  const min = Math.floor(sec / 60)
  if (min < 60)    return `${min} minute${min === 1 ? "" : "s"} ago`
  const hr = Math.floor(min / 60)
  if (hr < 24)     return `${hr} hour${hr === 1 ? "" : "s"} ago`
  const day = Math.floor(hr / 24)
  if (day < 30)    return `${day} day${day === 1 ? "" : "s"} ago`
  const month = Math.floor(day / 30)
  if (month < 12)  return `${month} month${month === 1 ? "" : "s"} ago`
  const year = Math.floor(month / 12)
  return `${year} year${year === 1 ? "" : "s"} ago`
}

/**
 * For a due date, either side of now: "in 3 days" | "tomorrow" | "in 2 hours" | "3 days ago".
 * relativeTime() treats every future timestamp as "just now", which reads as overdue.
 */
export function dueTime(iso: string): string {
  const diffMs = new Date(iso).getTime() - Date.now()
  if (isNaN(diffMs)) return "unknown"
  if (diffMs <= 0) return relativeTime(iso)
  const min = Math.floor(diffMs / 60_000)
  if (min < 1) return "in under a minute"
  if (min < 60) return `in ${min} minute${min === 1 ? "" : "s"}`
  const hr = Math.floor(min / 60)
  if (hr < 24) return `in ${hr} hour${hr === 1 ? "" : "s"}`
  const day = Math.floor(hr / 24)
  if (day === 1) return "tomorrow"
  if (day < 30) return `in ${day} days`
  const month = Math.floor(day / 30)
  if (month < 12) return `in ${month} month${month === 1 ? "" : "s"}`
  const year = Math.floor(month / 12)
  return `in ${year} year${year === 1 ? "" : "s"}`
}

/** "May 24, 2026 at 14:33 UTC" (24-hour clock, UTC) */
export function exactTime(iso: string): string {
  const d = new Date(iso)
  if (isNaN(d.getTime())) return iso
  return d.toLocaleString("en-US", {
    month: "long",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    timeZone: "UTC",
    timeZoneName: "short",
  })
}

/** "512 B" | "1.4 KB" | "2.3 MB" | "1.1 GB" */
export function formatBytes(n: number): string {
  if (n === 0) return "0 B"
  if (n < 1024) return `${n} B`
  const units = ["KB", "MB", "GB"] as const
  let value = n / 1024
  let unitIndex = 0
  while (unitIndex < units.length - 1 && Number(value.toFixed(1)) >= 1024) {
    value /= 1024
    unitIndex++
  }
  return `${value.toFixed(1)} ${units[unitIndex]}`
}

/**
 * "github.clear_actions_cache" → "Clear Actions Cache"
 * Falls back to title-casing the last dot-segment.
 */
export function jobTypeLabel(slug: string): string {
  const map: Record<string, string> = {
    "github.clear_actions_cache": "Clear Actions Cache",
  }
  if (map[slug]) return map[slug]
  const last = slug.split(".").slice(-1)[0] ?? slug
  return last
    .replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase())
}

export type Staleness = "fresh" | "stale" | "old"

/** Classify a last-accessed timestamp: < 7 days "fresh", 7–30 "stale", > 30 "old". */
export function classifyStaleness(iso: string): Staleness {
  const diffMs = Date.now() - new Date(iso).getTime()
  if (isNaN(diffMs)) return "old"
  const days = diffMs / (1000 * 60 * 60 * 24)
  if (days < 7)  return "fresh"
  if (days < 30) return "stale"
  return "old"
}

export const stalenessColor: Record<Staleness, { text: string; dot: string }> = {
  fresh: { text: "text-green-400",  dot: "bg-green-400"  },
  stale: { text: "text-yellow-400", dot: "bg-yellow-400" },
  old:   { text: "text-red-400",    dot: "bg-red-400"    },
}
