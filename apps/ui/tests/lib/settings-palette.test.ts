import { readFileSync } from "node:fs"
import path from "node:path"

import { describe, expect, it } from "vitest"

import { rankCommands } from "@/lib/command-palette"
import { settingsCommands } from "@/lib/settings-palette"

// Resolved from the vitest root (apps/ui), so the test reads the page the palette is generated for.
const settingsPage = readFileSync(path.resolve(process.cwd(), "app/settings/page.tsx"), "utf8")
/** The ids the page renders as anchors, and the ids its sticky section nav lists. */
const anchorIds = [...settingsPage.matchAll(/<SectionAnchor id="([^"]+)"/g)].map((m) => m[1])
const navIds = [...(settingsPage.match(/const SECTIONS = \[([\s\S]*?)\] as const/)?.[1] ?? "").matchAll(/id: "([^"]+)"/g)].map((m) => m[1])

const hrefs = (cmds: { href?: string }[]) => cmds.map((c) => c.href)

describe("settingsCommands (#2055)", () => {
  it("offers only the caller's own sections to an ordinary user with no admin org", () => {
    const cmds = settingsCommands({ isWorkspaceAdmin: false, org: null })
    expect(hrefs(cmds)).toEqual([
      "/settings#profile",
      "/settings#password-email",
      "/settings#sessions",
      "/settings#appearance",
      "/settings#organizations",
      "/settings#connected",
      "/settings#delete-account",
    ])
  })

  it("adds the instance sections for a workspace admin and nothing else", () => {
    const cmds = settingsCommands({ isWorkspaceAdmin: true, org: null })
    expect(hrefs(cmds).slice(-7)).toEqual([
      "/settings#github-app",
      "/settings#system-status",
      "/settings#diagnostics",
      "/settings#workspace-organizations",
      "/settings#users",
      "/settings#tokens",
      "/settings#instance",
    ])
    expect(hrefs(cmds).some((h) => h?.includes("/org/"))).toBe(false)
  })

  it("adds the active org's sections, anchored on its settings page, only when there is one", () => {
    const cmds = settingsCommands({ isWorkspaceAdmin: false, org: "acme" })
    expect(hrefs(cmds).filter((h) => h?.startsWith("/settings/org/"))).toEqual([
      "/settings/org/acme/settings#access",
      "/settings/org/acme/settings#scanning",
      "/settings/org/acme/settings#notifications",
      "/settings/org/acme/settings#automation",
      "/settings/org/acme/settings#waivers",
      "/settings/org/acme/settings#health",
    ])
    expect(hrefs(cmds)).not.toContain("/settings#instance")
  })

  it("is found by the words people type", () => {
    const cmds = settingsCommands({ isWorkspaceAdmin: true, org: "acme" })
    const top = (q: string) => rankCommands(cmds, q)[0]?.href
    expect(top("2fa")).toBe("/settings#password-email")
    expect(top("slack")).toBe("/settings/org/acme/settings#notifications")
    expect(top("digest")).toBe("/settings/org/acme/settings#notifications")
    expect(top("api tokens")).toBe("/settings/org/acme/settings#access")
    expect(top("dark mode")).toBe("/settings#appearance")
  })

  it("reaches every section anchor from the section nav and from the palette", () => {
    const cmds = settingsCommands({ isWorkspaceAdmin: true, org: null })
    const paletteHrefs = hrefs(cmds)

    expect(anchorIds.length).toBeGreaterThan(0)
    for (const id of anchorIds) {
      expect(navIds, `nav entry for #${id}`).toContain(id)
      expect(paletteHrefs, `palette entry for #${id}`).toContain(`/settings#${id}`)
    }
    // The entries only exist for an admin, which is who can see those sections at all.
    const member = hrefs(settingsCommands({ isWorkspaceAdmin: false, org: null }))
    expect(member).not.toContain("/settings#system-status")
    expect(member).not.toContain("/settings#diagnostics")
  })

  it("gives every entry a unique id", () => {
    const cmds = settingsCommands({ isWorkspaceAdmin: true, org: "acme" })
    expect(new Set(cmds.map((c) => c.id)).size).toBe(cmds.length)
  })
})
