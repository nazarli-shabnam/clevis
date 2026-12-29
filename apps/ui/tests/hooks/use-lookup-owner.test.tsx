import { afterEach, describe, expect, it, vi } from "vitest"
import { act, renderHook } from "@testing-library/react"
import { OWNER_LOOKUP_DEBOUNCE_MS, useLookupOwner } from "@/lib/use-lookup-owner"

const props = (owner: string) => ({ initialProps: { owner } })

describe("useLookupOwner", () => {
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it("publishes the trimmed owner only once typing pauses", () => {
    vi.useFakeTimers()
    const { result, rerender } = renderHook(({ owner }) => useLookupOwner(owner), props(""))

    rerender({ owner: "  acme " })
    expect(result.current).toBe("")

    act(() => vi.advanceTimersByTime(OWNER_LOOKUP_DEBOUNCE_MS - 1))
    expect(result.current).toBe("")

    act(() => vi.advanceTimersByTime(1))
    expect(result.current).toBe("acme")
  })

  it("keeps only the last keystroke of a burst", () => {
    vi.useFakeTimers()
    const { result, rerender } = renderHook(({ owner }) => useLookupOwner(owner), props(""))

    rerender({ owner: "a" })
    act(() => vi.advanceTimersByTime(OWNER_LOOKUP_DEBOUNCE_MS - 100))
    rerender({ owner: "ac" })
    act(() => vi.advanceTimersByTime(OWNER_LOOKUP_DEBOUNCE_MS - 100))
    expect(result.current).toBe("")

    rerender({ owner: "acme" })
    act(() => vi.advanceTimersByTime(OWNER_LOOKUP_DEBOUNCE_MS))
    expect(result.current).toBe("acme")
  })

  it("clears the pending lookup when it unmounts", () => {
    vi.useFakeTimers()
    const { rerender, unmount } = renderHook(({ owner }) => useLookupOwner(owner), props(""))

    rerender({ owner: "acme" })
    expect(vi.getTimerCount()).toBe(1)

    unmount()
    expect(vi.getTimerCount()).toBe(0)
    act(() => vi.advanceTimersByTime(OWNER_LOOKUP_DEBOUNCE_MS))
    expect(vi.getTimerCount()).toBe(0)
  })
})
