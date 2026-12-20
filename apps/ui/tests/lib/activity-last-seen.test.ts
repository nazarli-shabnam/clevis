import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  activityLastSeenKey,
  clearActivityLastSeen,
  readActivityLastSeen,
  writeActivityLastSeen,
} from "@/lib/activity-last-seen";

const LEGACY_KEY = "activity_last_seen_at";

beforeEach(() => localStorage.clear());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("activityLastSeenKey", () => {
  it("prefixes the kind and lowercases the login", () => {
    expect(activityLastSeenKey("org", "Acme")).toBe("activity_last_seen_at:org:acme");
    expect(activityLastSeenKey("user", "OctoCat")).toBe("activity_last_seen_at:user:octocat");
  });
});

describe("activity stamps", () => {
  it("round-trips a stamp through the account-scoped key", () => {
    writeActivityLastSeen("org", "Acme");

    const stamp = readActivityLastSeen("org", "acme");
    expect(stamp).not.toBeNull();
    expect(Number.isNaN(Date.parse(stamp!))).toBe(false);
  });

  it("keeps one account's stamp away from another account", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-20T12:00:00.000Z"));
    writeActivityLastSeen("org", "acme");
    const first = readActivityLastSeen("org", "acme");

    vi.setSystemTime(new Date("2026-12-20T12:00:01.000Z"));
    writeActivityLastSeen("org", "other");

    expect(readActivityLastSeen("org", "other")).not.toBe(first);
    expect(readActivityLastSeen("org", "acme")).toBe(first);
    expect(readActivityLastSeen("user", "acme")).toBeNull();
  });

  it("clears the legacy key and every prefixed key but leaves unrelated storage", () => {
    localStorage.setItem(LEGACY_KEY, "old");
    writeActivityLastSeen("org", "acme");
    writeActivityLastSeen("user", "octocat");
    localStorage.setItem("theme", "dark");

    clearActivityLastSeen();

    expect(localStorage.getItem(LEGACY_KEY)).toBeNull();
    expect(localStorage.getItem(activityLastSeenKey("org", "acme"))).toBeNull();
    expect(localStorage.getItem(activityLastSeenKey("user", "octocat"))).toBeNull();
    expect(localStorage.getItem("theme")).toBe("dark");
  });
});

describe("blocked storage", () => {
  it("reads null instead of throwing", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });

    expect(readActivityLastSeen("org", "acme")).toBeNull();
  });

  it("writes without throwing", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });

    expect(() => writeActivityLastSeen("org", "acme")).not.toThrow();
  });

  it("clears without throwing", () => {
    localStorage.setItem(LEGACY_KEY, "old");
    vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });

    expect(() => clearActivityLastSeen()).not.toThrow();
  });
});
