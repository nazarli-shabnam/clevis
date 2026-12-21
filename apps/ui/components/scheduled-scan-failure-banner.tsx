"use client"

import { useQuery } from "@tanstack/react-query"
import { Button } from "@/components/ui/button"
import { Time } from "@/components/time"
import { api } from "@/lib/api/client"

/** Says so when the last scheduled scan failed after the newest stored scan (a failed scan is never stored, so
 * the shown score looks healthy). Org admins only: the status route is admin-only. Nothing while it is fine. */
export function ScheduledScanFailureBanner({
  orgLogin,
  onScanNow,
  scanning = false,
}: {
  orgLogin: string
  onScanNow: () => void
  scanning?: boolean
}) {
  const { data } = useQuery({
    // Prefix invalidated by invalidateScanData, so a successful scan clears the banner at once.
    queryKey: ["analytics.scheduled-scan-status", orgLogin],
    queryFn: () => api.orgs.scheduledScanStatus(orgLogin),
    retry: false,
  })
  if (!data?.last_failure_at) return null
  if (data.last_scan_at && Date.parse(data.last_failure_at) <= Date.parse(data.last_scan_at)) return null
  return (
    <div role="status" className="mb-3 flex flex-wrap items-center gap-3 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-foreground">
      <span className="flex-1">
        The last scheduled scan failed <Time iso={data.last_failure_at} />
        {data.last_failure_reason ? ` (${data.last_failure_reason})` : ""}, so this score may be out of date.
        {data.next_due_at ? <> It will be retried <Time iso={data.next_due_at} due />.</> : null}
      </span>
      <Button size="sm" variant="outline" onClick={onScanNow} disabled={scanning}>
        {scanning ? "Scanning…" : "Scan now"}
      </Button>
    </div>
  )
}
