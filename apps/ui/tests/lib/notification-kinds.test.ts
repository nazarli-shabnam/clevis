import { describe, expect, it } from "vitest";

import { NAV_GROUPS } from "@/lib/nav-items";
import { KIND_HINT, KIND_LABEL, KIND_ORDER } from "@/lib/notification-kinds";

describe("notification kinds", () => {
  it("lists every KIND_LABEL and KIND_HINT key exactly once in KIND_ORDER", () => {
    expect(new Set(KIND_ORDER).size).toBe(KIND_ORDER.length);
    expect([...KIND_ORDER].sort()).toEqual(Object.keys(KIND_LABEL).sort());
    expect([...KIND_ORDER].sort()).toEqual(Object.keys(KIND_HINT).sort());
  });

  it("provides a non-empty label and hint for every kind in KIND_ORDER", () => {
    for (const kind of KIND_ORDER) {
      expect(KIND_LABEL[kind]).toBeTruthy();
      expect(KIND_HINT[kind]).toBeTruthy();
    }
  });
});

describe("NAV_GROUPS", () => {
  it("gives every nav item a unique href starting with '/'", () => {
    const hrefs = NAV_GROUPS.flatMap((group) => group.map((item) => item.href));

    expect(hrefs.length).toBeGreaterThan(0);
    expect(new Set(hrefs).size).toBe(hrefs.length);
    for (const href of hrefs) {
      expect(href.startsWith("/")).toBe(true);
    }
  });
});
