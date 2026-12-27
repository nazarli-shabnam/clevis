"use client"

import { useEffect, useRef, useState } from "react"
import { useRouter } from "next/navigation"
import { Dialog } from "@base-ui/react/dialog"
import { GO_TO, SHORTCUTS_STORAGE_KEY, isTypingTarget, shortcutsDisabled } from "@/lib/shortcuts"
import { confirmLeave } from "@/lib/use-unsaved-guard"

const CHORD_WINDOW_MS = 1500
const SEARCH_SELECTOR = 'input[type="search"], input[data-shortcut-search], input[placeholder*="earch" i]'

/** Global shortcuts: `?` opens this cheat sheet (always, so they can be turned back on), and unless turned off
 * `g` then `o`/`s`/`r`/`p`/`n` jumps to a page and `/` focuses the page's search. Ignored while typing, with a
 * modifier held (browser and screen-reader shortcuts) or while another dialog is open. */
export function KeyboardShortcuts() {
  const router = useRouter()
  const [open, setOpen] = useState(false)
  const [disabled, setDisabled] = useState(false)
  const chordAt = useRef(0)

  useEffect(() => {
    setDisabled(shortcutsDisabled())
  }, [])

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.metaKey || e.ctrlKey || e.altKey || e.repeat || isTypingTarget(e.target)) return
      if (e.key === "?") {
        e.preventDefault()
        setOpen((v) => !v)
        return
      }
      if (shortcutsDisabled() || document.querySelector('[role="dialog"]')) return
      if (e.key === "/") {
        const search = document.querySelector<HTMLInputElement>(SEARCH_SELECTOR)
        if (search) {
          e.preventDefault()
          search.focus()
        }
        return
      }
      const now = Date.now()
      if (e.key === "g") {
        chordAt.current = now
        return
      }
      const target = GO_TO[e.key]
      if (target && now - chordAt.current < CHORD_WINDOW_MS) {
        e.preventDefault()
        if (confirmLeave(target.href)) router.push(target.href)
      }
      chordAt.current = 0
    }
    window.addEventListener("keydown", onKeyDown)
    return () => window.removeEventListener("keydown", onKeyDown)
  }, [router])

  function toggle(enabled: boolean) {
    setDisabled(!enabled)
    try {
      if (enabled) window.localStorage.removeItem(SHORTCUTS_STORAGE_KEY)
      else window.localStorage.setItem(SHORTCUTS_STORAGE_KEY, "1")
    } catch {
      // Storage blocked: the choice lasts until the page reloads.
    }
  }

  return (
    <Dialog.Root open={open} onOpenChange={setOpen}>
      <Dialog.Portal>
        <Dialog.Backdrop className="fixed inset-0 z-50 bg-black/30 transition-opacity duration-150 data-ending-style:opacity-0 data-starting-style:opacity-0" />
        <Dialog.Popup className="fixed left-1/2 top-[15vh] z-50 w-[min(26rem,calc(100vw-2rem))] -translate-x-1/2 rounded-lg border border-border bg-popover p-4 text-popover-foreground shadow-xl outline-none transition-opacity duration-150 data-ending-style:opacity-0 data-starting-style:opacity-0">
          <Dialog.Title className="text-sm font-semibold">Keyboard shortcuts</Dialog.Title>
          <Dialog.Description className="sr-only">Keys that work anywhere outside a text field.</Dialog.Description>
          <dl className="mt-3 space-y-1.5 text-sm">
            {Object.entries(GO_TO).map(([key, t]) => (
              <div key={key} className="flex items-center justify-between">
                <dt className="text-muted-foreground">Go to {t.label}</dt>
                <dd><kbd className="stat-chip font-mono">g</kbd> <kbd className="stat-chip font-mono">{key}</kbd></dd>
              </div>
            ))}
            <div className="flex items-center justify-between">
              <dt className="text-muted-foreground">Focus the page search</dt>
              <dd><kbd className="stat-chip font-mono">/</kbd></dd>
            </div>
            <div className="flex items-center justify-between">
              <dt className="text-muted-foreground">Command palette</dt>
              <dd><kbd className="stat-chip font-mono">Ctrl/Cmd K</kbd></dd>
            </div>
            <div className="flex items-center justify-between">
              <dt className="text-muted-foreground">This list</dt>
              <dd><kbd className="stat-chip font-mono">?</kbd></dd>
            </div>
          </dl>
          <label className="mt-4 flex items-center gap-2 text-xs text-muted-foreground">
            <input type="checkbox" checked={!disabled} onChange={(e) => toggle(e.target.checked)} />
            Single-key shortcuts on (<kbd className="font-mono">?</kbd> and Ctrl/Cmd K always work)
          </label>
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
