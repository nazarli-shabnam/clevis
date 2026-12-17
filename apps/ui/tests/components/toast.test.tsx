import { act, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { Toaster, toast } from "@/components/ui/toast"

describe("toast lifetime", () => {
  beforeEach(() => vi.useFakeTimers())
  afterEach(() => vi.useRealTimers())

  it("keeps an error toast on screen well past the 5 s default, until it is dismissed", () => {
    render(<Toaster />)
    act(() => {
      toast.error("Cache clear failed - repo-a: 403")
    })
    act(() => {
      vi.advanceTimersByTime(60_000)
    })
    expect(screen.getAllByText("Cache clear failed - repo-a: 403").length).toBeGreaterThan(0)
  })

  it("still closes a success toast on its timer", () => {
    render(<Toaster />)
    act(() => {
      toast.success("Saved")
    })
    expect(screen.getAllByText("Saved").length).toBeGreaterThan(0)
    act(() => {
      vi.advanceTimersByTime(10_000)
    })
    expect(screen.queryAllByText("Saved")).toHaveLength(0)
  })
})
