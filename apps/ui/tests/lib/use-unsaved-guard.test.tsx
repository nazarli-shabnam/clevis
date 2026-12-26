import { cleanup, renderHook } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { UNSAVED_MESSAGE, confirmLeave, useUnsavedGuard } from "@/lib/use-unsaved-guard"

function link(href: string, attrs: Record<string, string> = {}) {
  const a = document.createElement("a")
  a.href = href
  for (const [k, v] of Object.entries(attrs)) a.setAttribute(k, v)
  document.body.appendChild(a)
  return a
}

function click(a: HTMLAnchorElement, init: MouseEventInit = {}) {
  const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init })
  a.dispatchEvent(event)
  return event
}

afterEach(() => {
  cleanup()
  document.body.innerHTML = ""
  vi.restoreAllMocks()
})

describe("useUnsavedGuard (#2049)", () => {
  it("does nothing while there is nothing unsaved", () => {
    const confirm = vi.spyOn(window, "confirm")
    renderHook(() => useUnsavedGuard(false))
    expect(click(link("/security")).defaultPrevented).toBe(false)
    expect(confirm).not.toHaveBeenCalled()
  })

  it("asks before an in-app link navigates away, and cancels the click when declined", () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false)
    renderHook(() => useUnsavedGuard(true))
    const event = click(link("/security"))
    expect(confirm).toHaveBeenCalledWith(UNSAVED_MESSAGE)
    expect(event.defaultPrevented).toBe(true)
  })

  it("lets the click through when the user confirms", () => {
    vi.spyOn(window, "confirm").mockReturnValue(true)
    renderHook(() => useUnsavedGuard(true))
    expect(click(link("/security")).defaultPrevented).toBe(false)
  })

  it("ignores same-page, new-tab, modified and cross-origin links", () => {
    const confirm = vi.spyOn(window, "confirm")
    renderHook(() => useUnsavedGuard(true))
    click(link(window.location.pathname + "#section"))
    click(link("/security", { target: "_blank" }))
    click(link("/security"), { ctrlKey: true })
    click(link("https://example.com/x"))
    expect(confirm).not.toHaveBeenCalled()
  })

  it("warns on tab close only while dirty, and stops listening afterwards", () => {
    const { rerender } = renderHook(({ dirty }) => useUnsavedGuard(dirty), { initialProps: { dirty: true } })
    const during = new Event("beforeunload", { cancelable: true })
    window.dispatchEvent(during)
    expect(during.defaultPrevented).toBe(true)
    rerender({ dirty: false })
    const after = new Event("beforeunload", { cancelable: true })
    window.dispatchEvent(after)
    expect(after.defaultPrevented).toBe(false)
  })
})

describe("navigation without a link click", () => {
  const navigation = new EventTarget()
  beforeEach(() => { Object.defineProperty(window, "navigation", { value: navigation, configurable: true }) })
  afterEach(() => { Reflect.deleteProperty(window, "navigation") })

  const go = (navigationType: string) => {
    const event = Object.assign(new Event("navigate", { cancelable: true }), { navigationType })
    navigation.dispatchEvent(event)
    return event.defaultPrevented
  }

  it("cancels Back/Forward and router.push only while dirty and declined", () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false)
    const { unmount } = renderHook(() => useUnsavedGuard(true))
    expect(go("traverse")).toBe(true)
    expect(go("replace")).toBe(false)
    expect(confirmLeave()).toBe(false)
    unmount()
    expect(go("traverse")).toBe(false)
    expect(confirmLeave()).toBe(true)
    confirm.mockRestore()
  })
})
