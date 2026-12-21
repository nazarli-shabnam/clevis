import { describe, expect, it } from "vitest";

import { EXPIRY_FILTER_LABELS, matchesExpiry, type ExpiryFilter } from "@/lib/expiry-filter";

const NOW = Date.parse("2026-12-20T12:00:00.000Z");
const DAY = 86_400_000;
const at = (offsetMs: number) => new Date(NOW + offsetMs).toISOString();

describe("EXPIRY_FILTER_LABELS", () => {
  it("labels every filter", () => {
    const filters: ExpiryFilter[] = ["any", "expired", "7", "14", "30"];

    expect(Object.keys(EXPIRY_FILTER_LABELS).sort()).toEqual([...filters].sort());
    for (const filter of filters) expect(EXPIRY_FILTER_LABELS[filter]).toBeTruthy();
  });
});

describe("matchesExpiry", () => {
  it("matches every row, including missing and malformed expiries, for any", () => {
    for (const value of [null, undefined, "", "not-a-date", at(-DAY), at(DAY)]) {
      expect(matchesExpiry(value, "any", NOW)).toBe(true);
    }
  });

  it("treats an expiry exactly now as expired", () => {
    expect(matchesExpiry(at(0), "expired", NOW)).toBe(true);
    expect(matchesExpiry(at(-1), "expired", NOW)).toBe(true);
    expect(matchesExpiry(at(1), "expired", NOW)).toBe(false);
  });

  it("rejects missing or malformed expiries outside any", () => {
    for (const filter of ["expired", "7", "14", "30"] as const) {
      for (const value of [null, undefined, "", "not-a-date"]) {
        expect(matchesExpiry(value, filter, NOW)).toBe(false);
      }
    }
  });

  it.each(["7", "14", "30"] as const)("includes the %s-day boundary but not the next millisecond", (filter) => {
    const days = Number(filter);

    expect(matchesExpiry(at(1), filter, NOW)).toBe(true);
    expect(matchesExpiry(at(days * DAY), filter, NOW)).toBe(true);
    expect(matchesExpiry(at(days * DAY + 1), filter, NOW)).toBe(false);
  });

  it.each(["7", "14", "30"] as const)("excludes rows that are already expired for the %s-day window", (filter) => {
    expect(matchesExpiry(at(0), filter, NOW)).toBe(false);
    expect(matchesExpiry(at(-1), filter, NOW)).toBe(false);
  });
});
