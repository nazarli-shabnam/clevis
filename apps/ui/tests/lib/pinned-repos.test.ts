import { afterEach, describe, expect, it } from "vitest"

import { isPinned, pinnedFirst, pinnedReposKey, readPinnedRepos, togglePinnedRepo } from "@/lib/pinned-repos"

afterEach(() => localStorage.clear())

describe("pinned repositories (#2319)", () => {
  it("stores pins per organization, so one org's pins do not leak into another", () => {
    togglePinnedRepo("acme", "api")
    expect([...readPinnedRepos("acme")]).toEqual(["api"])
    expect(readPinnedRepos("other").size).toBe(0)
    expect(pinnedReposKey("Acme")).toBe(pinnedReposKey("acme"))
  })

  it("survives a reload through local storage and toggles back off", () => {
    togglePinnedRepo("acme", "Api")
    expect(localStorage.getItem(pinnedReposKey("acme"))).toBe(JSON.stringify(["api"]))
    expect(isPinned(readPinnedRepos("acme"), "API")).toBe(true)
    expect(togglePinnedRepo("acme", "api").size).toBe(0)
    expect(readPinnedRepos("acme").size).toBe(0)
  })

  it("ignores a corrupt stored value instead of throwing", () => {
    localStorage.setItem(pinnedReposKey("acme"), "not json")
    expect(readPinnedRepos("acme").size).toBe(0)
    localStorage.setItem(pinnedReposKey("acme"), JSON.stringify({ api: true }))
    expect(readPinnedRepos("acme").size).toBe(0)
    expect(readPinnedRepos("").size).toBe(0)
  })

  it("orders pinned repositories first and keeps each group's existing order", () => {
    const repos = [{ name: "web" }, { name: "api" }, { name: "docs" }, { name: "cli" }]
    const pinned = new Set(["cli", "api"])
    expect(pinnedFirst(repos, pinned, (r) => r.name).map((r) => r.name)).toEqual(["api", "cli", "web", "docs"])
    expect(pinnedFirst(repos, new Set(), (r) => r.name)).toEqual(repos)
  })
})
