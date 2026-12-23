import { cleanup, render, screen, within } from "@testing-library/react"
import { afterEach, describe, expect, it } from "vitest"

import { SectionNav } from "@/components/section-nav"

afterEach(cleanup)

describe("SectionNav groups (#2051)", () => {
  it("lists ungrouped sections plainly, with no group landmarks", () => {
    render(<SectionNav sections={[{ id: "a", label: "A" }, { id: "b", label: "B" }]} />)
    const nav = screen.getByRole("navigation", { name: "Settings sections" })
    expect(within(nav).queryAllByRole("group")).toHaveLength(0)
    expect(within(nav).getAllByRole("link").map((l) => l.getAttribute("href"))).toEqual(["#a", "#b"])
  })

  it("puts each section under its group heading, in order of first appearance", () => {
    render(
      <SectionNav
        sections={[
          { id: "p", label: "Profile", group: "You" },
          { id: "o", label: "Orgs", group: "Your organizations" },
          { id: "s", label: "Sessions", group: "You" },
        ]}
      />,
    )
    const groups = screen.getAllByRole("group")
    expect(groups.map((g) => g.getAttribute("aria-label"))).toEqual(["You", "Your organizations"])
    expect(within(groups[0]).getAllByRole("link").map((l) => l.textContent)).toEqual(["Profile", "Sessions"])
    expect(within(groups[1]).getAllByRole("link").map((l) => l.textContent)).toEqual(["Orgs"])
  })
})
