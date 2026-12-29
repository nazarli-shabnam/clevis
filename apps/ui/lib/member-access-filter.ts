import type { OrgMembership } from "@/lib/api/types"

export type MemberRoleFilter = "all" | "member" | "admin"
/** "pat" is a token-connected row an admin can still change; once it cannot be, GitHub manages it. */
export type MemberAccessKind = "invite" | "pat" | "github"
export type MemberSourceFilter = "all" | MemberAccessKind

export function memberAccessKind(m: OrgMembership): MemberAccessKind {
  if (m.source === "invite") return "invite"
  return m.editable ? "pat" : "github"
}

export interface MemberAccessFilters {
  query: string
  role: MemberRoleFilter
  source: MemberSourceFilter
}

export const NO_MEMBER_ACCESS_FILTERS: MemberAccessFilters = { query: "", role: "all", source: "all" }

/** Client side filtering of the already loaded Clevis access list: search matches login, email or name. */
export function filterMembers(members: readonly OrgMembership[], filters: MemberAccessFilters): OrgMembership[] {
  const q = filters.query.trim().toLowerCase()
  return members.filter((m) => {
    if (filters.role !== "all" && m.role !== filters.role) return false
    if (filters.source !== "all" && memberAccessKind(m) !== filters.source) return false
    if (!q) return true
    return [m.github_login, m.email, m.name].some((field) => field?.toLowerCase().includes(q))
  })
}
