import { describe, expect, it } from "vitest";

import type { PullSummary } from "@/lib/api/types";
import { ageDays, isStale, sortPulls } from "@/lib/pull-triage";

const NOW = Date.parse("2026-12-20T12:00:00.000Z");
const DAY = 86_400_000;
const at = (offsetMs: number) => new Date(NOW + offsetMs).toISOString();

function makePull(overrides: Partial<PullSummary> & Pick<PullSummary, "number" | "created_at">): PullSummary {
  return {
    title: `PR #${overrides.number}`,
    user: "octocat",
    html_url: `https://github.com/acme/web/pull/${overrides.number}`,
    updated_at: overrides.created_at,
    draft: false,
    ...overrides,
  };
}

describe("sortPulls", () => {
  it("orders pulls by created_at descending for newest and ascending for oldest", () => {
    const oldest = makePull({ number: 1, created_at: at(-10 * DAY), updated_at: at(-1 * DAY) });
    const middle = makePull({ number: 2, created_at: at(-5 * DAY), updated_at: at(-4 * DAY) });
    const newest = makePull({ number: 3, created_at: at(-2 * DAY), updated_at: at(-2 * DAY) });

    expect(sortPulls([oldest, newest, middle], "newest").map((p) => p.number)).toEqual([3, 2, 1]);
    expect(sortPulls([newest, oldest, middle], "oldest").map((p) => p.number)).toEqual([1, 2, 3]);
  });

  it("orders pulls by updated_at descending for updated", () => {
    const oldButActive = makePull({ number: 1, created_at: at(-10 * DAY), updated_at: at(-1 * DAY) });
    const recentQuiet = makePull({ number: 2, created_at: at(-2 * DAY), updated_at: at(-2 * DAY) });
    const midActive = makePull({ number: 3, created_at: at(-6 * DAY), updated_at: at(-3 * DAY) });

    expect(sortPulls([recentQuiet, midActive, oldButActive], "updated").map((p) => p.number)).toEqual([1, 2, 3]);
  });

  it("falls back to created_at when updated_at is null or absent", () => {
    const nullUpdated = makePull({ number: 1, created_at: at(-4 * DAY), updated_at: null });
    const undefinedUpdated = makePull({ number: 2, created_at: at(-2 * DAY), updated_at: undefined });
    const olderUpdated = makePull({ number: 3, created_at: at(-10 * DAY), updated_at: at(-5 * DAY) });
    const newestUpdated = makePull({ number: 4, created_at: at(-9 * DAY), updated_at: at(-1 * DAY) });

    expect(sortPulls([olderUpdated, nullUpdated, newestUpdated, undefinedUpdated], "updated").map((p) => p.number)).toEqual([4, 2, 1, 3]);
  });

  it("returns a new array without mutating the input", () => {
    const input = [
      makePull({ number: 2, created_at: at(-2 * DAY) }),
      makePull({ number: 1, created_at: at(-10 * DAY) }),
      makePull({ number: 3, created_at: at(-5 * DAY) }),
    ];
    const originalOrder = input.map((p) => p.number);

    const sorted = sortPulls(input, "oldest");

    expect(sorted).not.toBe(input);
    expect(sorted.map((p) => p.number)).toEqual([1, 3, 2]);
    expect(input.map((p) => p.number)).toEqual(originalOrder);
  });
});

describe("isStale", () => {
  const staleDays = 3;
  const cutoff = -staleDays * DAY;

  it("never marks a draft as stale even when created and updated before the cutoff", () => {
    const draft = makePull({
      number: 1,
      draft: true,
      created_at: at(cutoff - 10 * DAY),
      updated_at: at(cutoff - 5 * DAY),
    });

    expect(isStale(draft, staleDays, NOW)).toBe(false);
  });

  it("treats a PR as stale when created_at and updated_at are both at or before the cutoff", () => {
    const atCutoff = makePull({ number: 1, created_at: at(cutoff), updated_at: at(cutoff) });
    const beforeCutoff = makePull({ number: 2, created_at: at(cutoff - 1), updated_at: at(cutoff - 1) });
    const updatedAfter = makePull({ number: 3, created_at: at(cutoff - DAY), updated_at: at(cutoff + 1) });
    const createdAfter = makePull({ number: 4, created_at: at(cutoff + 1), updated_at: at(cutoff + 1) });

    expect(isStale(atCutoff, staleDays, NOW)).toBe(true);
    expect(isStale(beforeCutoff, staleDays, NOW)).toBe(true);
    expect(isStale(updatedAfter, staleDays, NOW)).toBe(false);
    expect(isStale(createdAfter, staleDays, NOW)).toBe(false);
  });

  it("falls back to created_at when updated_at is null or absent", () => {
    const staleNull = makePull({ number: 1, created_at: at(cutoff), updated_at: null });
    const freshNull = makePull({ number: 2, created_at: at(cutoff + 1), updated_at: null });
    const staleAbsent = makePull({ number: 3, created_at: at(cutoff - DAY), updated_at: undefined });
    const freshAbsent = makePull({ number: 4, created_at: at(cutoff + DAY), updated_at: undefined });

    expect(isStale(staleNull, staleDays, NOW)).toBe(true);
    expect(isStale(freshNull, staleDays, NOW)).toBe(false);
    expect(isStale(staleAbsent, staleDays, NOW)).toBe(true);
    expect(isStale(freshAbsent, staleDays, NOW)).toBe(false);
  });
});

describe("ageDays", () => {
  it("returns floored whole days for past and current timestamps", () => {
    expect(ageDays(at(0), NOW)).toBe(0);
    expect(ageDays(at(-(DAY - 1)), NOW)).toBe(0);
    expect(ageDays(at(-DAY), NOW)).toBe(1);
    expect(ageDays(at(-3.9 * DAY), NOW)).toBe(3);
  });

  it("clamps future dates to 0", () => {
    expect(ageDays(at(1), NOW)).toBe(0);
    expect(ageDays(at(5 * DAY), NOW)).toBe(0);
  });
});
