/** Keyboard shortcuts: `g` then a letter jumps to a page, `/` focuses the page's search, `?` lists them. */
export const GO_TO: Record<string, { href: string; label: string }> = {
  o: { href: "/", label: "Overview" },
  s: { href: "/security", label: "Health & Security" },
  r: { href: "/repos", label: "Repositories" },
  p: { href: "/pulls", label: "Pull Requests" },
  n: { href: "/notifications", label: "Notifications" },
}

export const SHORTCUTS_STORAGE_KEY = "clevis.shortcuts.disabled"

/** The chord that opens a page, for hints ("g r"), or null. */
export function chordFor(href: string): string | null {
  const key = Object.keys(GO_TO).find((k) => GO_TO[k].href === href)
  return key ? `g ${key}` : null
}

/** True when a key press belongs to a field the user is typing in (or a control with its own key handling). */
export function isTypingTarget(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false
  if (el.isContentEditable) return true
  return ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName) || el.getAttribute("role") === "combobox"
}

export function shortcutsDisabled(): boolean {
  try {
    return window.localStorage.getItem(SHORTCUTS_STORAGE_KEY) === "1"
  } catch {
    return false
  }
}
