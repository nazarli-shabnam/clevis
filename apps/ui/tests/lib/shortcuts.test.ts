import { afterEach, describe, expect, it, vi } from "vitest";

import { chordFor, isTypingTarget, shortcutsDisabled } from "@/lib/shortcuts";

describe("chordFor", () => {
  it("returns the chord for a known page", () => {
    expect(chordFor("/repos")).toBe("g r");
  });

  it("returns null for an unknown page", () => {
    expect(chordFor("/nope")).toBeNull();
  });
});

describe("isTypingTarget", () => {
  it("is true for form fields", () => {
    expect(isTypingTarget(document.createElement("input"))).toBe(true);
    expect(isTypingTarget(document.createElement("textarea"))).toBe(true);
    expect(isTypingTarget(document.createElement("select"))).toBe(true);
  });

  it("is true for a combobox and a contenteditable element", () => {
    const combobox = document.createElement("div");
    combobox.setAttribute("role", "combobox");
    expect(isTypingTarget(combobox)).toBe(true);

    const editable = document.createElement("div");
    // jsdom does not implement isContentEditable, so set it directly.
    Object.defineProperty(editable, "isContentEditable", { value: true });
    expect(isTypingTarget(editable)).toBe(true);
  });

  it("is false for a button and for null", () => {
    expect(isTypingTarget(document.createElement("button"))).toBe(false);
    expect(isTypingTarget(null)).toBe(false);
  });
});

describe("shortcutsDisabled", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("is true only when the stored value is \"1\"", () => {
    expect(shortcutsDisabled()).toBe(false);

    localStorage.setItem("clevis.shortcuts.disabled", "0");
    expect(shortcutsDisabled()).toBe(false);

    localStorage.setItem("clevis.shortcuts.disabled", "1");
    expect(shortcutsDisabled()).toBe(true);
  });

  it("is false when reading storage throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });

    expect(shortcutsDisabled()).toBe(false);
  });
});
