"use client"

import { useEffect, useState } from "react"

export interface NavSection {
  id: string
  label: string
  // When set, the nav shows the section under this heading; sections without one are listed plainly.
  group?: string
}

/** The section id named by the address bar's #fragment, or null (none, malformed, or not one of these). */
function hashTarget(ids: readonly string[]): string | null {
  let id: string
  try {
    id = decodeURIComponent(window.location.hash.slice(1))
  } catch {
    return null // a hand-edited or truncated escape such as #%E0%A4
  }
  return ids.includes(id) ? id : null
}

// The section last in view on this page, kept for the browser session so coming back to a long page lands where you were.
const rememberKey = () => `clevis.section:${window.location.pathname}`

function remembered(ids: readonly string[]): string | null {
  try {
    const id = window.sessionStorage.getItem(rememberKey())
    return id !== null && ids.includes(id) ? id : null
  } catch {
    return null // storage blocked
  }
}

// The first section is the top of the page, where a visit starts anyway: remember nothing rather than scroll back to it.
function remember(id: string, first: boolean) {
  try {
    if (first) window.sessionStorage.removeItem(rememberKey())
    else window.sessionStorage.setItem(rememberKey(), id)
  } catch {
    // storage blocked or full: remembering is a convenience only
  }
}

// How long a deep link keeps following the section while the cards above it load and grow.
const SETTLE_MS = 4000

/** A sticky row of in-page links, one per section; the ids are the anchors (`/settings#sessions`). */
export function SectionNav({ sections, label = "Settings sections" }: { sections: readonly NavSection[]; label?: string }) {
  const idsKey = sections.map((s) => s.id).join(",")
  const [active, setActive] = useState<string | null>(null)

  // The anchors are in the first render, but the cards above them fill in later, and the browser's own jump on load
  // ran before there was anything to land on. So scroll to the section named in the URL, then keep it in view
  // while the page's height changes, until it has settled or the person scrolls themselves.
  useEffect(() => {
    // The address bar's #fragment wins over the remembered section.
    const ids = idsKey.split(",")
    const id = hashTarget(ids) ?? remembered(ids)
    const el = id ? document.getElementById(id) : null
    if (!el) return
    let following = true
    const scroll = () => {
      if (following) el.scrollIntoView?.()
    }
    scroll()
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(scroll)
    observer?.observe(document.body)
    const stop = () => {
      following = false
      observer?.disconnect()
    }
    const timer = window.setTimeout(stop, SETTLE_MS)
    const takeOver = ["wheel", "touchstart", "keydown", "pointerdown"] as const
    for (const type of takeOver) window.addEventListener(type, stop, { passive: true })
    return () => {
      window.clearTimeout(timer)
      for (const type of takeOver) window.removeEventListener(type, stop)
      stop()
    }
  }, [idsKey])

  // Highlight the section in view: the first one (in nav order) crossing a band near the top of the viewport.
  useEffect(() => {
    if (typeof IntersectionObserver === "undefined") return
    const ids = idsKey.split(",")
    const inView = new Set<string>()
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) inView.add(entry.target.id)
          else inView.delete(entry.target.id)
        }
        const current = ids.find((id) => inView.has(id))
        if (current) {
          setActive(current)
          remember(current, current === ids[0])
        }
      },
      { rootMargin: "-15% 0px -70% 0px" },
    )
    for (const id of ids) {
      const el = document.getElementById(id)
      if (el) observer.observe(el)
    }
    return () => observer.disconnect()
  }, [idsKey])

  const linkClass =
    "text-xs font-medium px-2.5 py-1 rounded-md border border-transparent text-muted-foreground hover:bg-elevated hover:text-foreground transition-colors"
  const link = (s: NavSection) => (
    <a
      key={s.id}
      href={`#${s.id}`}
      aria-current={active === s.id ? "location" : undefined}
      className={active === s.id ? `${linkClass} bg-elevated text-foreground` : linkClass}
    >
      {s.label}
    </a>
  )

  // Group headings, in the order each group first appears; a group with no section is not shown at all.
  const groups = [...new Set(sections.map((s) => s.group).filter((g): g is string => g !== undefined))]
  if (groups.length === 0) {
    return (
      <nav aria-label={label} className="sticky top-0 z-10 -mx-1 mb-4 flex flex-wrap gap-1.5 bg-background/90 px-1 py-2 backdrop-blur">
        {sections.map(link)}
      </nav>
    )
  }
  return (
    <nav aria-label={label} className="sticky top-0 z-10 -mx-1 mb-4 flex flex-wrap gap-x-4 gap-y-1 bg-background/90 px-1 py-2 backdrop-blur">
      {groups.map((group) => (
        <div key={group} role="group" aria-label={group} className="flex flex-wrap items-center gap-1.5">
          <span aria-hidden="true" className="section-label pr-1">{group}</span>
          {sections.filter((s) => s.group === group).map(link)}
        </div>
      ))}
    </nav>
  )
}

/** The target of one nav link: the section's cards (which carry their own headings), with room above them for the
 * sticky nav, which wraps to several rows on a narrow screen. */
export function SectionAnchor({ id, children }: { id: string; children: React.ReactNode }) {
  return (
    <div id={id} className="scroll-mt-32 sm:scroll-mt-20 flex flex-col gap-4">
      {children}
    </div>
  )
}
