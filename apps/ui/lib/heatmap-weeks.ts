/** The weeks of the Activity page heatmap: 52 weekly totals, oldest first, the last being the current week. The API
 * buckets them by UTC week starting on Sunday, so a cell's week is found from its position. */
export const HEATMAP_WEEKS = 52

const DAY_MS = 86_400_000

const iso = (ms: number) => new Date(ms).toISOString().slice(0, 10)

function sundayOf(now: Date): number {
  const midnight = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate())
  return midnight - now.getUTCDay() * DAY_MS
}

/** The Sunday (yyyy-mm-dd, UTC) that starts cell `index` of a `count`-week heatmap. */
export function heatmapWeekStart(index: number, count = HEATMAP_WEEKS, now = new Date()): string {
  return iso(sundayOf(now) - (count - 1 - index) * 7 * DAY_MS)
}

/** `week` if it starts one of the heatmap's weeks, else "": a bookmarked or edited URL cannot ask for anything else. */
export function validHeatmapWeek(week: string | null, count = HEATMAP_WEEKS, now = new Date()): string {
  if (!week || !/^\d{4}-\d{2}-\d{2}$/.test(week)) return ""
  for (let i = 0; i < count; i++) if (heatmapWeekStart(i, count, now) === week) return week
  return ""
}

/** The inclusive UTC days a week covers: Sunday to Saturday. */
export function weekWindow(start: string): { since: string; until: string } {
  return { since: start, until: iso(Date.parse(`${start}T00:00:00Z`) + 6 * DAY_MS) }
}

/** "Nov 8 – Nov 14, 2026". */
export function weekLabel(start: string): string {
  const fmt = (ms: number, withYear: boolean) =>
    new Date(ms).toLocaleDateString("en-US", { month: "short", day: "numeric", ...(withYear ? { year: "numeric" } : {}), timeZone: "UTC" })
  const from = Date.parse(`${start}T00:00:00Z`)
  return `${fmt(from, false)} – ${fmt(from + 6 * DAY_MS, true)}`
}
