"use client"

import { Button } from "@/components/ui/button"

const DAY_MS = 86_400_000
const DEFAULT_STALE_DAYS = 7

/** Whole days since `scannedAt`, or null when it is missing or unparseable. */
export function scanAgeDays(scannedAt: string | null | undefined, now: number = Date.now()): number | null {
  if (!scannedAt) return null
  const at = new Date(scannedAt).getTime()
  return Number.isNaN(at) ? null : Math.max(0, Math.floor((now - at) / DAY_MS))
}

/** Warns that the shown score is only as fresh as the last scan, once that is older than `staleAfterDays`. Nothing
 * while it is fresh or when there is no scan to age. `onScanNow` renders the button; without it the banner only
 * explains (Overview, which does not run scans itself, links to the Security page instead). */
export function StaleScanBanner({
  scannedAt,
  staleAfterDays = DEFAULT_STALE_DAYS,
  onScanNow,
  scanning = false,
  scanHref,
  now,
}: {
  scannedAt: string | null | undefined
  staleAfterDays?: number
  onScanNow?: () => void
  scanning?: boolean
  scanHref?: string
  now?: number
}) {
  const days = scanAgeDays(scannedAt, now)
  if (days === null || days < staleAfterDays) return null
  return (
    <div role="status" className="mb-3 flex flex-wrap items-center gap-3 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-foreground">
      <span className="flex-1">
        Last scanned {days} day{days === 1 ? "" : "s"} ago, so this score may be out of date.
      </span>
      {onScanNow && (
        <Button size="sm" variant="outline" onClick={onScanNow} disabled={scanning}>
          {scanning ? "Scanning…" : "Scan now"}
        </Button>
      )}
      {!onScanNow && scanHref && (
        <a href={scanHref} className="underline underline-offset-2">
          Scan now on the Security page
        </a>
      )}
    </div>
  )
}
