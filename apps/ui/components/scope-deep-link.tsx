"use client"

import { useEffect, useRef } from "react"
import { useSearchParams } from "next/navigation"
import { useQuery } from "@tanstack/react-query"
import { api } from "@/lib/api/client"
import { setActiveScope, useActiveScope } from "@/lib/active-scope"
import { Button } from "@/components/ui/button"
import type { MyOrgMembership } from "@/lib/api/types"

function useMyOrgs(enabled = true) {
  // Same ["my-orgs"] key as the sidebar, so this adds no request.
  return useQuery<MyOrgMembership[]>({ queryKey: ["my-orgs"], queryFn: () => api.orgs.mine(), retry: false, enabled })
}

const sameLogin = (a: string, b: string) => a.toLowerCase() === b.toLowerCase()

/** Honours `?org=<login>` on any page: an alert email, a Slack message or a shared URL opens the right scope
 * instead of whichever one this browser last used. Only an org the caller belongs to is switched to (anything else
 * is ignored, so the parameter cannot point the UI at an org the caller cannot see), and once per value, so the
 * scope picker still works afterwards. */
export function ScopeDeepLink() {
  const org = useSearchParams().get("org")?.trim() ?? ""
  const { scope } = useActiveScope()
  const mine = useMyOrgs(org !== "")
  const handled = useRef("")
  const active = scope?.login ?? ""
  const previous = useRef(active)

  // Once the scope changes, a kept `?org=` must follow it, or a copied link opens the org the user just left.
  useEffect(() => {
    const before = previous.current
    previous.current = active
    if (!before || before === active) return
    const url = new URL(window.location.href)
    const linked = url.searchParams.get("org")
    if (linked === null) return
    if (scope?.kind !== "org") url.searchParams.delete("org")
    else if (!sameLogin(linked.trim(), active)) url.searchParams.set("org", active)
    else return
    window.history.replaceState(null, "", url)
  }, [active, scope])

  useEffect(() => {
    if (!org || !mine.data || handled.current === org) return
    handled.current = org
    const match = mine.data.find((m) => sameLogin(m.org_login, org))
    if (match && !(scope?.kind === "org" && sameLogin(scope.login, match.org_login))) {
      setActiveScope({ kind: "org", login: match.org_login })
    }
  }, [org, mine.data, scope])

  return null
}

/** On a page about one repository: when its owner is an org the caller belongs to but another scope is active,
 * offers the switch (the page's data follows the active scope, so a shared repo link would otherwise show the
 * wrong org's view). */
export function OrgScopePrompt({ owner }: { owner: string }) {
  const { scope } = useActiveScope()
  const mine = useMyOrgs(owner !== "")
  const match = mine.data?.find((m) => sameLogin(m.org_login, owner))
  if (!match || (scope?.kind === "org" && sameLogin(scope.login, match.org_login))) return null
  return (
    <div role="note" className="card mb-4 flex items-center justify-between gap-3 px-4 py-3 text-sm text-muted-foreground">
      <span>
        This repository belongs to {match.org_login}, but you are viewing {scope ? scope.login : "no organization"}.
      </span>
      <Button size="sm" variant="outline" onClick={() => setActiveScope({ kind: "org", login: match.org_login })}>
        Switch to {match.org_login}
      </Button>
    </div>
  )
}
