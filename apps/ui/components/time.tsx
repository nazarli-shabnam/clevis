import { dueTime, exactTime, relativeTime } from "@/lib/format"

/** A relative time ("3d ago", or "in 3 days" with `due`) whose exact timestamp shows on hover. */
export function Time({ iso, due, exact }: { iso: string; due?: boolean; exact?: boolean }) {
  return (
    <time dateTime={iso} title={exactTime(iso)}>
      {exact ? exactTime(iso) : due ? dueTime(iso) : relativeTime(iso)}
    </time>
  )
}
