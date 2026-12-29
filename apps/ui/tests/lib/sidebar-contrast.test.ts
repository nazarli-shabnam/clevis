import { readFileSync } from "node:fs"
import { join } from "node:path"
import { describe, expect, it } from "vitest"

const root = join(__dirname, "../..")
const css = readFileSync(join(root, "app/globals.css"), "utf8")
const sidebar = readFileSync(join(root, "components/app-sidebar.tsx"), "utf8")

// :root is the dark theme; [data-theme="light"] overrides it.
const darkStart = css.indexOf(":root,\n[data-theme=\"dark\"] {")
const darkBlock = css.slice(darkStart, css.indexOf("\n}", darkStart))
const lightStart = css.indexOf('[data-theme="light"] {')
const lightBlock = css.slice(lightStart, css.indexOf("\n}", lightStart))

function token(block: string, name: string): string {
  const m = block.match(new RegExp(name + ": *(#[0-9a-fA-F]{6})"))
  if (!m) throw new Error(`${name} not found`)
  return m[1]
}

function rgb(hex: string): number[] {
  return [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16))
}

function luminance(hex: string): number {
  const [r, g, b] = rgb(hex).map((v) => v / 255).map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4))
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x)
  return (hi + 0.05) / (lo + 0.05)
}

// Text with a Tailwind opacity modifier is composited over the surface it sits on.
function composite(fg: string, bg: string, alphaPercent: number): string {
  const a = alphaPercent / 100
  const mixed = rgb(fg).map((c, i) => Math.round(c * a + rgb(bg)[i] * (1 - a)))
  return "#" + mixed.map((v) => v.toString(16).padStart(2, "0")).join("")
}

const themes = { dark: darkBlock, light: lightBlock }

describe("sidebar text contrast", () => {
  it.each(Object.keys(themes))("%s: subtle-foreground reaches WCAG AA (4.5:1) on the sidebar and page surfaces", (theme) => {
    const block = themes[theme as keyof typeof themes]
    for (const surface of ["--background", "--sidebar"]) {
      expect(contrast(token(block, "--subtle-foreground"), token(block, surface)), `subtle-foreground on ${surface} (${theme})`).toBeGreaterThanOrEqual(4.5)
    }
  })

  it.each(Object.keys(themes))("%s: sidebar text at the used opacities reaches WCAG AA (4.5:1)", (theme) => {
    const block = themes[theme as keyof typeof themes]
    const fg = token(block, "--sidebar-foreground")
    const bg = token(block, "--sidebar")
    const lines = sidebar.split("\n").filter((line) => !line.includes("GearSix"))
    const alphas = new Set<number>()
    for (const line of lines) {
      for (const m of line.matchAll(/text-sidebar-foreground\/(\d+)/g)) alphas.add(Number(m[1]))
    }
    expect(alphas.size).toBeGreaterThan(0)
    for (const alpha of alphas) {
      expect(contrast(composite(fg, bg, alpha), bg), `sidebar text at /${alpha} (${theme})`).toBeGreaterThanOrEqual(4.5)
    }
  })

  it.each(Object.keys(themes))("%s: the add-account link icon and the unread badge reach WCAG AA (4.5:1)", (theme) => {
    const block = themes[theme as keyof typeof themes]
    const fg = token(block, "--sidebar-foreground")
    const bg = token(block, "--sidebar")
    const primary = token(block, "--primary")
    const text = token(block, "--foreground")

    // The add-account link: its icon colour must be readable on the sidebar surface.
    const plus = sidebar.match(/<Plus [^>]*text-(sidebar-foreground|primary)\b/)
    expect(plus, "add-account icon colour").not.toBeNull()
    const plusColor = plus![1] === "primary" ? primary : fg
    expect(contrast(plusColor, bg), `add-account icon (${theme})`).toBeGreaterThanOrEqual(4.5)

    // The unread badge: text-foreground on a bg-primary/N tint composited over the sidebar.
    const badge = sidebar.match(/bg-primary\/(\d+) text-foreground/)
    expect(badge, "unread badge classes").not.toBeNull()
    const tint = composite(primary, bg, Number(badge![1]))
    expect(contrast(text, tint), `unread badge (${theme})`).toBeGreaterThanOrEqual(4.5)
  })
})
