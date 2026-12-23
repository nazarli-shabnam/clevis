import { describe, expect, it } from "vitest";

import { activityWeekCodec } from "@/lib/list-views";
import { HEATMAP_WEEKS, heatmapWeekStart, validHeatmapWeek, weekLabel, weekWindow } from "@/lib/heatmap-weeks";

// Wednesday 2026-12-16: its week starts on Sunday 2026-12-13.
const NOW = new Date("2026-12-16T15:00:00Z");

describe("heatmap weeks (#1286)", () => {
  it("puts the current week last and counts back a week per cell", () => {
    expect(heatmapWeekStart(HEATMAP_WEEKS - 1, HEATMAP_WEEKS, NOW)).toBe("2026-12-13");
    expect(heatmapWeekStart(HEATMAP_WEEKS - 2, HEATMAP_WEEKS, NOW)).toBe("2026-12-06");
    expect(heatmapWeekStart(0, HEATMAP_WEEKS, NOW)).toBe("2025-12-21");
  });

  it("starts the week on Sunday in UTC, even late on a Saturday", () => {
    expect(heatmapWeekStart(51, 52, new Date("2026-12-19T23:59:00Z"))).toBe("2026-12-13");
    expect(heatmapWeekStart(51, 52, new Date("2026-12-20T00:00:00Z"))).toBe("2026-12-20");
  });

  it("covers Sunday to Saturday inclusive", () => {
    expect(weekWindow("2026-11-08")).toEqual({ since: "2026-11-08", until: "2026-11-14" });
    expect(weekWindow("2026-12-27")).toEqual({ since: "2026-12-27", until: "2027-01-02" });
  });

  it("labels a week with its days and year", () => {
    expect(weekLabel("2026-11-08")).toBe("Nov 8 – Nov 14, 2026");
  });

  it("accepts only a week that is one of the heatmap's cells", () => {
    expect(validHeatmapWeek("2026-12-06", 52, NOW)).toBe("2026-12-06");
    expect(validHeatmapWeek("2026-12-07", 52, NOW)).toBe(""); // a Monday
    expect(validHeatmapWeek("2020-01-05", 52, NOW)).toBe(""); // a Sunday, but long ago
    expect(validHeatmapWeek("2026-12-20", 52, NOW)).toBe(""); // next week
    expect(validHeatmapWeek("soon", 52, NOW)).toBe("");
    expect(validHeatmapWeek(null, 52, NOW)).toBe("");
  });

  it("keeps ?week out of the URL when there is none and leaves other keys alone", () => {
    expect(activityWeekCodec.toParams({ week: "" }).toString()).toBe("");
    expect(activityWeekCodec.toParams({ week: "2026-11-08" }).toString()).toBe("week=2026-11-08");
    expect(activityWeekCodec.keys).toEqual(["week"]);
    expect(activityWeekCodec.fromParams(new URLSearchParams("week=garbage&days=30"))).toEqual({ week: "" });
  });
});
