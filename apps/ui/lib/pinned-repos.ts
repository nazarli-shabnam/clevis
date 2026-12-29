import { safeStorage } from "@/lib/safe-storage"

/** Pinned (favourite) repositories, kept in local storage per organization so one org's pins never
 * show up in another. Names are stored lowercased: GitHub repository names are case-insensitive. */

export function pinnedReposKey(org: string): string {
  return `clevis.pinned-repos.${org.trim().toLowerCase()}`
}

export function readPinnedRepos(org: string): ReadonlySet<string> {
  if (!org.trim()) return new Set()
  try {
    const raw = safeStorage.getItem(pinnedReposKey(org))
    const parsed: unknown = raw ? JSON.parse(raw) : []
    if (!Array.isArray(parsed)) return new Set()
    return new Set(parsed.filter((n): n is string => typeof n === "string").map((n) => n.toLowerCase()))
  } catch {
    return new Set()
  }
}

export function isPinned(pinned: ReadonlySet<string>, name: string): boolean {
  return pinned.has(name.toLowerCase())
}

/** Flip one repository's pin, persist the new set for the org, and return it. */
export function togglePinnedRepo(org: string, name: string): ReadonlySet<string> {
  const next = new Set(readPinnedRepos(org))
  const key = name.toLowerCase()
  if (!next.delete(key)) next.add(key)
  if (org.trim()) safeStorage.setItem(pinnedReposKey(org), JSON.stringify([...next].sort()))
  return next
}

/** Pinned items first, each group keeping its incoming order (so search, filters and sort still apply). */
export function pinnedFirst<T>(items: readonly T[], pinned: ReadonlySet<string>, nameOf: (item: T) => string): T[] {
  if (pinned.size === 0) return [...items]
  const first: T[] = []
  const rest: T[] = []
  for (const item of items) (isPinned(pinned, nameOf(item)) ? first : rest).push(item)
  return [...first, ...rest]
}
