import { describe, expect, it } from "vitest"

import { filterMembers, memberAccessKind, NO_MEMBER_ACCESS_FILTERS } from "@/lib/member-access-filter"
import type { OrgMembership } from "@/lib/api/types"

const member = (over: Partial<OrgMembership> = {}): OrgMembership => ({
  user_id: 1,
  email: "gh@example.com",
  name: "Grace Hopper",
  github_login: "gh-user",
  role: "admin",
  source: "github",
  editable: false,
  ...over,
})
const contractor = member({
  user_id: 2,
  email: "contractor@example.com",
  name: null,
  github_login: null,
  role: "member",
  source: "invite",
  editable: true,
})
const all = [member(), contractor]
const emails = (rows: OrgMembership[]) => rows.map((m) => m.email)

describe("filterMembers (#2321)", () => {
  it("searches login, email and name, ignoring case", () => {
    expect(emails(filterMembers(all, { ...NO_MEMBER_ACCESS_FILTERS, query: "GH-USER" }))).toEqual(["gh@example.com"])
    expect(emails(filterMembers(all, { ...NO_MEMBER_ACCESS_FILTERS, query: "contractor@" }))).toEqual(["contractor@example.com"])
    expect(emails(filterMembers(all, { ...NO_MEMBER_ACCESS_FILTERS, query: "hopper" }))).toEqual(["gh@example.com"])
  })

  it("filters by role and by source", () => {
    expect(emails(filterMembers(all, { ...NO_MEMBER_ACCESS_FILTERS, role: "member" }))).toEqual(["contractor@example.com"])
    expect(emails(filterMembers(all, { ...NO_MEMBER_ACCESS_FILTERS, source: "github" }))).toEqual(["gh@example.com"])
    expect(emails(filterMembers(all, { ...NO_MEMBER_ACCESS_FILTERS, source: "invite" }))).toEqual(["contractor@example.com"])
  })

  it("keeps token-connected members out of the invited filter", () => {
    const token = { ...all[0], email: "pat@example.com", source: "pat" as const, editable: true }
    const invited = filterMembers([...all, token], { ...NO_MEMBER_ACCESS_FILTERS, source: "invite" })
    expect(emails(invited)).toEqual(["contractor@example.com"])
    expect(emails(filterMembers([...all, token], { ...NO_MEMBER_ACCESS_FILTERS, source: "pat" }))).toEqual(["pat@example.com"])
    expect(memberAccessKind({ ...token, editable: false })).toBe("github")
  })

  it("combines filters and can match nobody", () => {
    expect(filterMembers(all, { query: "example.com", role: "admin", source: "invite" })).toEqual([])
    expect(emails(filterMembers(all, NO_MEMBER_ACCESS_FILTERS))).toEqual(["gh@example.com", "contractor@example.com"])
  })
})
