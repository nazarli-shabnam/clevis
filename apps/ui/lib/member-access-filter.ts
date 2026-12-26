import type { OrgMembership } from "@/lib/api/types"

export type MemberRoleFilter = "all" | "member" | "admin"
/** "invite" rows are the editable ones; everything else mirrors GitHub and is shown as managed by GitHub. */
export type MemberSourceFilter = "all" | "invite" | "github"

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
    if (filters.source === "invite" && !m.editable) return false
    if (filters.source === "github" && m.editable) return false
    if (!q) return true
    return [m.github_login, m.email, m.name].some((field) => field?.toLowerCase().includes(q))
  })
}
