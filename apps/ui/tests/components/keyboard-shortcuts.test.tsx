import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen } from "@testing-library/react"

const push = vi.fn()
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }))

import { KeyboardShortcuts } from "@/components/keyboard-shortcuts"
import { SHORTCUTS_STORAGE_KEY } from "@/lib/shortcuts"

const press = (key: string, target: Element | Window = window) => fireEvent.keyDown(target, { key })

describe("KeyboardShortcuts", () => {
  beforeEach(() => {
    push.mockReset()
    window.localStorage.clear()
  })
  afterEach(cleanup)

  it("goes to a page on g then its letter", () => {
    render(<KeyboardShortcuts />)
    press("g")
    press("s")
    expect(push).toHaveBeenCalledWith("/security")
  })

  it("needs the g first, and forgets it after one use", () => {
    render(<KeyboardShortcuts />)
    press("s")
    expect(push).not.toHaveBeenCalled()
    press("g")
    press("r")
    press("p")
    expect(push).toHaveBeenCalledTimes(1)
    expect(push).toHaveBeenCalledWith("/repos")
  })

  it("ignores keys typed in a field or with a modifier held", () => {
    render(
      <>
        <KeyboardShortcuts />
        <input aria-label="name" />
      </>,
    )
    const input = screen.getByLabelText("name")
    press("g", input)
    press("s", input)
    fireEvent.keyDown(window, { key: "g" })
    fireEvent.keyDown(window, { key: "s", ctrlKey: true })
    expect(push).not.toHaveBeenCalled()
  })

  it("focuses the page search on /", () => {
    render(
      <>
        <KeyboardShortcuts />
        <input type="search" aria-label="find" />
      </>,
    )
    press("/")
    expect(screen.getByLabelText("find")).toHaveFocus()
  })

  it("opens the cheat sheet on ?", async () => {
    render(<KeyboardShortcuts />)
    press("?")
    expect(await screen.findByText("Keyboard shortcuts")).toBeInTheDocument()
    expect(screen.getByText("Go to Repositories")).toBeInTheDocument()
  })

  it("can be turned off, but ? still opens the list so it can be turned back on", async () => {
    window.localStorage.setItem(SHORTCUTS_STORAGE_KEY, "1")
    render(<KeyboardShortcuts />)
    press("g")
    press("s")
    expect(push).not.toHaveBeenCalled()
    press("?")
    const toggle = await screen.findByRole("checkbox")
    expect(toggle).not.toBeChecked()
    fireEvent.click(toggle)
    expect(window.localStorage.getItem(SHORTCUTS_STORAGE_KEY)).toBeNull()
  })
})
