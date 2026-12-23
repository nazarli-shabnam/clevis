import { act, cleanup, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { CardSkeleton } from "@/components/card-skeleton"
import { SectionNav } from "@/components/section-nav"

const SECTIONS = [
  { id: "a", label: "Alpha" },
  { id: "b", label: "Beta" },
  { id: "c", label: "Gamma" },
]

class FakeObserver {
  static instances: FakeObserver[] = []
  observed: Element[] = []
  constructor(public callback: IntersectionObserverCallback) {
    FakeObserver.instances.push(this)
  }
  observe(el: Element) {
    this.observed.push(el)
  }
  disconnect() {
    this.observed = []
  }
  unobserve() {}
  takeRecords() {
    return []
  }
  /** Report these ids as crossing (true) or leaving (false) the observed band. */
  report(changes: Record<string, boolean>) {
    const entries = Object.entries(changes).map(
      ([id, isIntersecting]) => ({ target: document.getElementById(id)!, isIntersecting }) as unknown as IntersectionObserverEntry,
    )
    this.callback(entries, this as unknown as IntersectionObserver)
  }
}

let scrollIntoView: ReturnType<typeof vi.fn>

beforeEach(() => {
  FakeObserver.instances = []
  vi.stubGlobal("IntersectionObserver", FakeObserver)
  scrollIntoView = vi.fn()
  Element.prototype.scrollIntoView = scrollIntoView as unknown as typeof Element.prototype.scrollIntoView
  window.sessionStorage.clear()
  window.location.hash = ""
  for (const s of SECTIONS) {
    const d = document.createElement("div")
    d.id = s.id
    document.body.appendChild(d)
  }
})

afterEach(() => {
  cleanup()
  document.body.innerHTML = ""
  vi.unstubAllGlobals()
})

const link = (name: string) => screen.getByRole("link", { name })

describe("SectionNav scroll sync and memory (#2056)", () => {
  it("marks the section in view, the first one in nav order, with aria-current", () => {
    render(<SectionNav sections={SECTIONS} />)
    const observer = FakeObserver.instances[0]
    expect(observer.observed.map((e) => e.id)).toEqual(["a", "b", "c"])
    expect(screen.getAllByRole("link").some((l) => l.hasAttribute("aria-current"))).toBe(false)

    act(() => observer.report({ b: true, c: true }))
    expect(link("Beta")).toHaveAttribute("aria-current", "location")
    expect(link("Gamma")).not.toHaveAttribute("aria-current")

    act(() => observer.report({ b: false }))
    expect(link("Gamma")).toHaveAttribute("aria-current", "location")
    expect(link("Beta")).not.toHaveAttribute("aria-current")
  })

  it("keeps the last highlight when nothing is in the band, and does not need IntersectionObserver", () => {
    render(<SectionNav sections={SECTIONS} />)
    const observer = FakeObserver.instances[0]
    act(() => observer.report({ a: true }))
    act(() => observer.report({ a: false }))
    expect(link("Alpha")).toHaveAttribute("aria-current", "location")

    cleanup()
    vi.stubGlobal("IntersectionObserver", undefined)
    render(<SectionNav sections={SECTIONS} />)
    expect(screen.getAllByRole("link")).toHaveLength(3)
  })

  it("remembers the section in view per page, and returns to it when there is no hash", () => {
    render(<SectionNav sections={SECTIONS} />)
    act(() => FakeObserver.instances[0].report({ c: true }))
    expect(window.sessionStorage.getItem(`clevis.section:${window.location.pathname}`)).toBe("c")
    expect(scrollIntoView).not.toHaveBeenCalled()
    cleanup()

    render(<SectionNav sections={SECTIONS} />)
    expect(scrollIntoView).toHaveBeenCalledTimes(1)
    expect(scrollIntoView.mock.contexts[0]).toBe(document.getElementById("c"))
  })

  it("forgets the section when the first one is back in view, so a visit from the top stays at the top", () => {
    window.sessionStorage.setItem(`clevis.section:${window.location.pathname}`, "c")
    render(<SectionNav sections={SECTIONS} />)
    scrollIntoView.mockClear()
    act(() => FakeObserver.instances[0].report({ a: true }))
    expect(window.sessionStorage.getItem(`clevis.section:${window.location.pathname}`)).toBeNull()
    cleanup()
    render(<SectionNav sections={SECTIONS} />)
    expect(scrollIntoView).not.toHaveBeenCalled()
  })

  it("lets a hash link win over the remembered section", () => {
    window.sessionStorage.setItem(`clevis.section:${window.location.pathname}`, "c")
    window.location.hash = "#b"
    render(<SectionNav sections={SECTIONS} />)
    expect(scrollIntoView.mock.contexts[0]).toBe(document.getElementById("b"))
  })

  it("ignores a remembered id that is no longer a section, and survives blocked storage", () => {
    window.sessionStorage.setItem(`clevis.section:${window.location.pathname}`, "gone")
    render(<SectionNav sections={SECTIONS} />)
    expect(scrollIntoView).not.toHaveBeenCalled()

    cleanup()
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked")
    })
    expect(() => render(<SectionNav sections={SECTIONS} />)).not.toThrow()
    vi.restoreAllMocks()
  })
})

describe("CardSkeleton (#2056)", () => {
  it("announces one loading status and shows the requested rows, pulse off for reduced motion", () => {
    const { container } = render(<CardSkeleton rows={4} />)
    expect(screen.getByRole("status")).toHaveTextContent("Loading…")
    const rows = container.querySelectorAll('[data-slot="skeleton"]')
    expect(rows).toHaveLength(4)
    expect(rows[0].className).toContain("motion-reduce:animate-none")
  })
})
