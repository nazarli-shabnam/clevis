import { useEffect } from "react"

export const UNSAVED_MESSAGE = "You have unsaved changes. Leave without saving?"

let dirtyGuards = 0
// Clicks and traversals already asked about, so two dirty consumers on one page ask once.
const asked = new WeakSet<Event>()

/** A destination on this page (only the #section differs) keeps the unsaved state. */
function staysOnPage(href: string) {
  const url = new URL(href, window.location.href)
  return url.origin === window.location.origin && url.pathname === window.location.pathname && url.search === window.location.search
}

/** For navigation that is not a link click (`router.push`): true when nothing is unsaved or the user agrees to leave. */
export function confirmLeave(href: string): boolean {
  return dirtyGuards === 0 || staysOnPage(href) || window.confirm(UNSAVED_MESSAGE)
}

/** While `dirty`, warn before the tab closes or reloads, and ask before an in-app link or Back/Forward navigates away
 * (Back/Forward only where the browser has the Navigation API and allows cancelling).
 * Hash-only links on the same page, new-tab clicks and modified clicks are left alone. */
export function useUnsavedGuard(dirty: boolean) {
  useEffect(() => {
    if (!dirty) return
    dirtyGuards++
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      e.returnValue = ""
    }
    const onClick = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
      const link = (e.target as Element | null)?.closest?.("a[href]") as HTMLAnchorElement | null
      if (!link || (link.target && link.target !== "_self") || link.hasAttribute("download")) return
      const url = new URL(link.href, window.location.href)
      if (url.origin !== window.location.origin || staysOnPage(url.href) || asked.has(e)) return
      asked.add(e)
      if (!window.confirm(UNSAVED_MESSAGE)) {
        e.preventDefault()
        e.stopPropagation()
      }
    }
    const onTraverse = (e: Event) => {
      const { navigationType, destination } = e as Event & { navigationType?: string; destination?: { url: string } }
      if (navigationType !== "traverse" || !e.cancelable || e.defaultPrevented || asked.has(e)) return
      if (destination && staysOnPage(destination.url)) return
      asked.add(e)
      if (!window.confirm(UNSAVED_MESSAGE)) e.preventDefault()
    }
    const navigation = (window as Window & { navigation?: EventTarget }).navigation
    navigation?.addEventListener("navigate", onTraverse)
    window.addEventListener("beforeunload", onBeforeUnload)
    document.addEventListener("click", onClick, true)
    return () => {
      dirtyGuards--
      navigation?.removeEventListener("navigate", onTraverse)
      window.removeEventListener("beforeunload", onBeforeUnload)
      document.removeEventListener("click", onClick, true)
    }
  }, [dirty])
}
