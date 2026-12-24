import { CHART_COLORS } from "@/lib/charts/theme"
import { ChartA11y } from "./chart-a11y"

interface HeatmapCalendarProps {
  data: number[] // weekly counts (e.g. 52 values)
  colorScale: string[] // low → high intensity buckets
  /** Makes each cell a button that reports its index (e.g. to drill down to that week). */
  onSelect?: (index: number) => void
  /** The cell currently drilled into, shown pressed. */
  selectedIndex?: number | null
  /** What a cell stands for ("Nov 8 – Nov 14, 2026"), for its tooltip and accessible name. */
  cellLabel?: (index: number) => string
}

/** GitHub-style intensity calendar. One cell per value, colored by bucket. */
export function HeatmapCalendar({ data, colorScale, onSelect, selectedIndex, cellLabel }: HeatmapCalendarProps) {
  const scale = colorScale.length > 0 ? colorScale : [CHART_COLORS.grid]
  const max = Math.max(1, ...data)

  function colorFor(value: number): string {
    if (value <= 0) return scale[0]
    const idx = Math.min(scale.length - 1, Math.ceil((value / max) * (scale.length - 1)))
    return scale[idx]
  }

  const peakIndex = data.indexOf(Math.max(...data))
  const total = data.reduce((sum, v) => sum + v, 0)
  const summary =
    data.length === 0 || total === 0
      ? "Activity heatmap: no activity."
      : `Activity heatmap: ${data.length} weeks, ${total} in total, peak ${data[peakIndex]} in week ${peakIndex + 1} (week ${data.length} is the most recent).`

  const cells = (
    <div className="flex flex-wrap gap-1">
      {data.map((value, i) => {
        const text = cellLabel ? `${cellLabel(i)}: ${value}` : `${value}`
        const style = { backgroundColor: colorFor(value) }
        if (!onSelect) return <div key={i} title={text} className="size-3 rounded-[2px]" style={style} />
        return (
          <button
            key={i}
            type="button"
            title={text}
            aria-label={text}
            aria-pressed={selectedIndex === i}
            onClick={() => onSelect(i)}
            className={`size-3 rounded-[2px] cursor-pointer hover:ring-1 hover:ring-foreground/40 focus-visible:ring-2 focus-visible:ring-ring ${
              selectedIndex === i ? "ring-2 ring-primary" : ""
            }`}
            style={style}
          />
        )
      })}
    </div>
  )

  // Buttons inside an image would be hidden from assistive tech, so a clickable heatmap is a labelled group instead.
  return onSelect ? (
    <div role="group" aria-label={summary}>
      {cells}
    </div>
  ) : (
    <ChartA11y summary={summary}>{cells}</ChartA11y>
  )
}
