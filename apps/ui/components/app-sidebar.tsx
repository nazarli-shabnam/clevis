"use client"

import { usePathname, useRouter } from "next/navigation"
import { useEffect, useId, useMemo, useRef, useState } from "react"
import Link from "next/link"
import { useQuery } from "@tanstack/react-query"
import { GearSix, Check, SignOut, UserPlus, ArrowSquareOut, Plus } from "@phosphor-icons/react"
import {
  Sidebar,
  SidebarContent,
  SidebarGroup,
  SidebarGroupContent,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarSeparator,
  useSidebar,
} from "@/components/ui/sidebar"
import { useAuth } from "@/lib/auth-context"
import { api } from "@/lib/api/client"
import { clearActiveScope, useActiveScope, type ActiveScope } from "@/lib/active-scope"
import { readActivityLastSeen } from "@/lib/activity-last-seen"
import { inviteMembersHref, membersHref, orgSettingsHref } from "@/lib/members-href"
import type { InstallationMeta, MyOrgMembership, SavedTokenMeta } from "@/lib/api/types"
import { githubWebUrl } from "@/lib/github-web"
import { useGithubAppSlug } from "@/lib/use-github-app-slug"
import { NAV_GROUPS } from "@/lib/nav-items"
import { ORG_ONLY_ROUTES, usePersonalOnly } from "@/lib/use-personal-only"
import { MEMBERSHIP_FREE_ROUTES, useNonMemberOrg } from "@/lib/use-scope-membership"


function healthDotColor(score: number | null | undefined): string | null {
  if (score == null) return null
  if (score >= 80) return "bg-green-400"
  if (score >= 50) return "bg-yellow-400"
  return "bg-red-400"
}

/** The dot's meaning in words, so it is not conveyed by colour alone (WCAG 1.4.1). */
function healthDotLabel(score: number): string {
  const state = score >= 80 ? "healthy" : score >= 50 ? "needs attention" : "at risk"
  return `Security score ${score}, ${state}`
}

interface Profile {
  name: string
  org: string
  email: string
}

interface ScopeOption {
  scope: ActiveScope
  label: string
  sublabel: string
}

function ProfileDropdown({
  profile,
  scopeOptions,
  activeScope,
  onSelectScope,
  addInstallUrl,
  inviteHref,
  onClose,
  onSignOut,
  id,
}: {
  id: string
  profile: Profile
  scopeOptions: ScopeOption[]
  activeScope: ActiveScope | null
  onSelectScope: (scope: ActiveScope) => void
  addInstallUrl: string | null
  inviteHref: string
  onClose: () => void
  onSignOut: () => void
}) {
  const initials = profile.name.charAt(0).toUpperCase()

  return (
    <div
      id={id}
      className="absolute top-full left-0 right-0 z-50 border-b border-sidebar-border bg-sidebar shadow-2xl"
      onClick={(e) => e.stopPropagation()}
    >
      <div className="px-3.5 py-2.5 border-b border-sidebar-border/60">
        <p className="text-[0.75rem] text-sidebar-foreground/70 truncate">
          {profile.email || "no email set"}
        </p>
      </div>

      <div className="p-1.5">
        <div className="flex items-center gap-2.5 px-2 py-2">
          <div className="size-7 rounded-md bg-primary/15 border border-primary/20 flex items-center justify-center shrink-0">
            <span className="text-[0.6875rem] font-semibold text-primary leading-none">
              {initials}
            </span>
          </div>
          <div className="min-w-0 flex-1">
            <p className="text-[0.8125rem] font-medium text-sidebar-foreground leading-none truncate">
              {profile.name}
            </p>
            <p className="text-[0.6875rem] text-sidebar-foreground/70 mt-0.5 leading-none">
              {profile.org || "Members"}
            </p>
          </div>
        </div>
      </div>

      {(scopeOptions.length > 0 || addInstallUrl) && (
        <div className="px-1.5 pb-1.5 border-b border-sidebar-border/60">
          <p className="px-2 pt-1 pb-1.5 text-[0.6875rem] font-medium uppercase tracking-wide text-sidebar-foreground/70">
            {scopeOptions.length > 0 ? "Switch account" : "Connect account"}
          </p>
          {scopeOptions.map((opt) => {
            const isActive =
              activeScope?.kind === opt.scope.kind && activeScope.login.toLowerCase() === opt.scope.login.toLowerCase()
            return (
              <button
                key={`${opt.scope.kind}:${opt.scope.login}`}
                onClick={() => { onSelectScope(opt.scope); onClose() }}
                aria-current={isActive ? "true" : undefined}
                className="flex w-full items-center gap-2 px-2 py-1.5 text-left rounded-md hover:bg-sidebar-accent/60 transition-colors"
              >
                <div className="min-w-0 flex-1">
                  <p className="text-[0.8125rem] text-sidebar-foreground leading-none truncate">{opt.label}</p>
                  <p className="text-[0.6875rem] text-sidebar-foreground/70 mt-0.5 leading-none">{opt.sublabel}</p>
                </div>
                {isActive && <Check className="size-3.5 text-primary shrink-0" />}
              </button>
            )
          })}
          {addInstallUrl && (
            <a
              href={addInstallUrl}
              className="flex items-center gap-2 px-2 py-1.5 text-left rounded-md hover:bg-sidebar-accent/60 transition-colors text-sidebar-foreground font-medium"
            >
              <Plus className="size-3.5 shrink-0 text-sidebar-foreground" weight="bold" />
              <span className="text-[0.8125rem] flex-1">
                {scopeOptions.some((o) => o.scope.kind === "personal")
                  ? "Add another account or org"
                  : "Connect your personal GitHub account"}
              </span>
              <ArrowSquareOut className="size-3 shrink-0" />
            </a>
          )}
        </div>
      )}

      <div className="px-1.5 pb-1.5 flex gap-1.5">
        <Link
          href="/settings"
          onClick={onClose}
          className="flex items-center gap-1.5 px-2.5 py-1.5 text-[0.75rem] font-medium text-sidebar-foreground/70 hover:text-sidebar-foreground bg-sidebar-accent/60 hover:bg-sidebar-accent border border-sidebar-border/60 transition-colors flex-1 justify-center"
        >
          <GearSix className="size-3" />
          Settings
        </Link>
        <Link
          href={inviteHref}
          onClick={onClose}
          title={inviteHref === "/settings" ? "Switch to an organization you admin from the profile menu first" : undefined}
          className="flex items-center gap-1.5 px-2.5 py-1.5 text-[0.75rem] font-medium text-sidebar-foreground/70 hover:text-sidebar-foreground bg-sidebar-accent/60 hover:bg-sidebar-accent border border-sidebar-border/60 transition-colors flex-1 justify-center"
        >
          <UserPlus className="size-3" />
          Invite members
        </Link>
      </div>

      <div className="border-t border-sidebar-border/60 p-1.5">
        <button
          onClick={onSignOut}
          className="flex w-full items-center gap-2 px-2.5 py-1.5 text-[0.8125rem] text-sidebar-foreground/70 hover:text-sidebar-foreground hover:bg-sidebar-accent/60 transition-colors"
        >
          <SignOut className="size-3.5 text-destructive" />
          Sign out
        </button>
      </div>
    </div>
  )
}

export function AppSidebar() {
  const pathname = usePathname()
  const { setOpenMobile } = useSidebar()
  // On a phone the nav lives in a sheet. Its links only change the route, so the sheet would stay open over the
  // new page; close it whenever the route changes.
  useEffect(() => {
    setOpenMobile(false)
  }, [pathname, setOpenMobile])
  const router = useRouter()
  const { user, logout, isLoading: authLoading } = useAuth()
  const [open, setOpen] = useState(false)
  const containerRef = useRef<HTMLDivElement>(null)
  const toggleRef = useRef<HTMLButtonElement>(null)
  const menuId = useId()

  const { scope, setScope } = useActiveScope()
  const personalOnly = usePersonalOnly()
  const nonMemberOrg = useNonMemberOrg()
  // /audit is workspace-admin only (the API 403s everyone else). A scope held only through a saved token has no
  // membership, so its org pages would all 403: offer only the routes that still work, and no empty groups.
  const visibleNavGroups = NAV_GROUPS.map((items) =>
    items.filter(
      (item) =>
        (item.href !== "/audit" || user?.is_workspace_admin) && (!nonMemberOrg || MEMBERSHIP_FREE_ROUTES.has(item.href)) &&
        // Someone with only a personal account has no org for these pages (an "install the App on an organization" empty
        // state, and Collaborators would fall back to /settings): leave them out until an org is connected.
        (!personalOnly || !ORG_ONLY_ROUTES.has(item.href)),
    ),
  ).filter((items) => items.length > 0)
  const scopeLogin = scope?.login ?? ""

  // ["my-orgs"] is shared with the Overview page; TanStack Query dedupes the request.
  const {
    data: memberships = [],
    isLoading: membershipsLoading,
    isSuccess: membershipsReady,
    refetch: membershipsRefetch,
  } = useQuery<MyOrgMembership[]>({
    queryKey: ["my-orgs"],
    queryFn: () => api.orgs.mine(),
  })

  const {
    data: installs = [],
    isSuccess: installsReady,
    refetch: refetchInstalls,
  } = useQuery<InstallationMeta[]>({
    queryKey: ["installations"],
    queryFn: () => api.installations.list(),
  })
  // A workspace admin can run on a saved PAT for an org Clevis has no membership in; keep such orgs
  // selectable so reconciling does not drop a scope that still works. Only they may list saved tokens.
  const isWorkspaceAdmin = Boolean(user?.is_workspace_admin)
  const {
    data: savedTokens = [],
    isSuccess: savedTokensSuccess,
    refetch: refetchSavedTokens,
  } = useQuery<SavedTokenMeta[]>({
    // Same key as Settings' list (same request), so saving or deleting a token there refreshes this scope list.
    queryKey: ["tokens"],
    queryFn: () => api.tokens.list(),
    enabled: isWorkspaceAdmin,
    retry: false,
  })
  const savedTokensReady = !isWorkspaceAdmin || savedTokensSuccess
  const personalInstall = installs.find((i) => i.account_type === "User")
  const { slug } = useGithubAppSlug()
  // Always offer installing on another account/org; there's no cap on how many can be connected.
  const addInstallUrl = slug ? githubWebUrl(`apps/${slug}/installations/new`) : null

  const scopeOptions: ScopeOption[] = useMemo(() => {
    // Legacy migrations can leave several personal installations; offer each login once.
    const seenPersonal = new Set<string>()
    const personal = installs
      .filter((i) => i.account_type === "User")
      .filter((i) => {
        const key = i.account_login.toLowerCase()
        if (seenPersonal.has(key)) return false
        seenPersonal.add(key)
        return true
      })
      .map((i) => ({
        scope: { kind: "personal", login: i.account_login } as ActiveScope,
        label: i.account_login,
        sublabel: "Personal account",
      }))
    const orgs = memberships.map((m) => ({
      scope: { kind: "org", login: m.org_login } as ActiveScope,
      label: m.org_login,
      sublabel: `Organization · ${m.role}`,
    }))
    const known = new Set(memberships.map((m) => m.org_login.toLowerCase()))
    const tokenOrgs = (isWorkspaceAdmin ? savedTokens : [])
      .filter((t) => !known.has(t.org.toLowerCase()))
      .map((t) => ({
        scope: { kind: "org", login: t.org } as ActiveScope,
        label: t.org,
        sublabel: "Organization · saved token, not a member",
      }))
    return [...personal, ...orgs, ...tokenOrgs]
  }, [installs, memberships, savedTokens, isWorkspaceAdmin])

  // Keep the persisted scope valid. With none stored, pick the first available; with one that is no
  // longer offered (removed from the org, personal installation disconnected), fall back to the first
  // available, or clear it so the "connect an organization" state shows instead of every page erroring
  // on a scope the user cannot reach. Gate on isSuccess: a failed query leaves the `= []` fallback,
  // which would look like "no scopes" and wipe a good selection. A scope missing from the cached lists
  // is only replaced after those lists were refetched successfully: another tab may have just accepted
  // an invitation, and the stored scope is shared across tabs, so a stale replacement would stick.
  const scopeKey = scope ? `${scope.kind}:${scope.login.toLowerCase()}` : null
  const [verifiedKey, setVerifiedKey] = useState<string | null>(null)
  const verifyingKey = useRef<string | null>(null)
  const refetchMemberships = membershipsRefetch
  useEffect(() => {
    if (authLoading || !membershipsReady || !installsReady || !savedTokensReady) return
    const stillValid =
      scope !== null &&
      scopeOptions.some(
        (o) => o.scope.kind === scope.kind && o.scope.login.toLowerCase() === scope.login.toLowerCase(),
      )
    if (stillValid) {
      // A later change to a missing scope must be verified afresh, not by this attempt's result.
      if (verifiedKey !== null) setVerifiedKey(null)
      verifyingKey.current = null
      return
    }
    if (scope !== null && verifiedKey !== scopeKey) {
      if (verifyingKey.current === scopeKey) return
      verifyingKey.current = scopeKey
      const refetches = [refetchMemberships(), refetchInstalls(), ...(isWorkspaceAdmin ? [refetchSavedTokens()] : [])]
      void Promise.all(refetches)
        .then((results) => {
          if (results.every((r) => r.isSuccess)) setVerifiedKey(scopeKey)
        })
        .finally(() => {
          // Let a later trigger retry a failed verification; no retry is scheduled from here.
          if (verifyingKey.current === scopeKey) verifyingKey.current = null
        })
      return
    }
    setVerifiedKey(null)
    verifyingKey.current = null
    if (scopeOptions.length >= 1) setScope(scopeOptions[0].scope)
    else if (scope !== null) clearActiveScope()
  }, [
    scope,
    scopeKey,
    verifiedKey,
    membershipsReady,
    installsReady,
    savedTokensReady,
    authLoading,
    scopeOptions,
    setScope,
    refetchMemberships,
    refetchInstalls,
    refetchSavedTokens,
    isWorkspaceAdmin,
  ])

  // Profile identity row reflects the active scope, falling back to real
  // membership/installation data if nothing has been picked yet.
  const displayLogin = scopeLogin || personalInstall?.account_login || memberships[0]?.org_login || ""
  const profile: Profile = {
    name: user?.name || user?.email || "Guest",
    org: displayLogin || "no organization connected",
    email: user?.email || "",
  }

  // Target for the Collaborators item and "Invite members": the resolved org members page.
  // While memberships load, point at /settings rather than flicker between fallbacks.
  const membersNavHref = membershipsLoading ? "/settings" : membersHref(memberships, scope)
  const inviteNavHref = membershipsLoading ? "/settings" : inviteMembersHref(memberships, scope)
  // The active org's settings page, only for an admin of it (a member would just read "limited to admins").
  const orgSettingsNavHref = membershipsLoading ? null : orgSettingsHref(memberships, scope)

  // Same query key as the Overview cockpit query so TanStack Query dedupes the request.
  const { data: cockpit } = useQuery({
    queryKey: ["analytics.cockpit", scopeLogin],
    queryFn: () => api.analytics.cockpit(scopeLogin),
    enabled: scopeLogin.trim().length > 0,
    retry: false,
    refetchInterval: 30_000,
  })

  const healthDot = healthDotColor(cockpit?.latest_score)
  const healthLabel = cockpit?.latest_score != null ? healthDotLabel(cockpit.latest_score) : ""
  // Read after mount (never during render: the server render has no localStorage, and it can throw
  // in private mode) and again on navigation, since the Activity page writes the stamp when opened.
  const [lastSeenAt, setLastSeenAt] = useState<string | null>(null)
  const scopeKind = scope?.kind
  useEffect(() => {
    setLastSeenAt(scopeKind && scopeLogin ? readActivityLastSeen(scopeKind, scopeLogin) : null)
  }, [pathname, scopeKind, scopeLogin])
  // On the Activity page itself everything is being seen right now.
  const unreadCount =
    pathname === "/activity"
      ? 0
      : (cockpit?.recent_events ?? []).filter((e) => !lastSeenAt || e.created_at > lastSeenAt).length

  useEffect(() => {
    if (!open) return
    function handleClickOutside(e: MouseEvent) {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false)
      }
    }
    function handleKeyDown(e: KeyboardEvent) {
      // defaultPrevented: another Escape-dismissible element (a dialog, a select) already took it.
      if (e.key === "Escape" && !e.defaultPrevented) {
        setOpen(false)
        toggleRef.current?.focus()
      }
    }
    document.addEventListener("mousedown", handleClickOutside)
    document.addEventListener("keydown", handleKeyDown)
    return () => {
      document.removeEventListener("mousedown", handleClickOutside)
      document.removeEventListener("keydown", handleKeyDown)
    }
  }, [open])

  const initials = profile.name.charAt(0).toUpperCase()

  function isActive(href: string) {
    if (href === "/") return pathname === "/"
    return pathname === href || pathname.startsWith(href + "/")
  }

  return (
    <Sidebar>
      <SidebarHeader className="border-b border-sidebar-border p-0 relative" ref={containerRef}>
        <button
          ref={toggleRef}
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-controls={open ? menuId : undefined}
          className="flex w-full items-center gap-2.5 px-3.5 py-3 hover:bg-sidebar-accent/60 transition-colors group text-left"
        >
          <div className="size-7 rounded-md bg-primary/15 border border-primary/25 flex items-center justify-center shrink-0">
            <span className="text-[0.6875rem] font-semibold text-primary leading-none">{initials}</span>
          </div>
          <div className="min-w-0 flex-1">
            <p className="text-[0.8125rem] font-medium text-sidebar-foreground leading-none truncate">
              {profile.name}
            </p>
            <p className="text-[0.6875rem] text-sidebar-foreground/70 mt-0.5 leading-none truncate">
              {profile.org}
            </p>
          </div>
          <GearSix className="size-3 text-sidebar-foreground/20 group-hover:text-sidebar-foreground/50 transition-colors shrink-0" />
        </button>

        {open && (
          <ProfileDropdown
            id={menuId}
            profile={profile}
            scopeOptions={scopeOptions}
            activeScope={scope}
            onSelectScope={setScope}
            addInstallUrl={addInstallUrl}
            inviteHref={inviteNavHref}
            onClose={() => setOpen(false)}
            onSignOut={() => { logout(); setOpen(false); router.replace("/login") }}
          />
        )}
      </SidebarHeader>

      <SidebarContent>
        {visibleNavGroups.map((items, groupIndex) => (
          <div key={groupIndex}>
            {groupIndex > 0 && <SidebarSeparator className="my-1 bg-sidebar-border/60" />}
            <SidebarGroup className="py-1">
              <SidebarGroupContent>
                <SidebarMenu>
                  {items.map((item) => {
                    // /audit is workspace-admin only (the API 403s everyone else).
                    const isCollaborators = item.href === "/collaborators"
                    const href = isCollaborators ? membersNavHref : item.href
                    // Match any org's members route, but not sibling /settings/org/<login>/* routes.
                    const active = isCollaborators
                      ? /^\/settings\/org\/[^/]+\/members$/.test(pathname)
                      : isActive(item.href)
                    return (
                      <SidebarMenuItem key={item.title}>
                        <SidebarMenuButton
                          isActive={active}
                          aria-current={active ? "page" : undefined}
                          className={[
                            "flex items-center rounded-md px-3 py-1.5 text-[0.8125rem]",
                            active
                              ? "bg-sidebar-accent text-sidebar-foreground font-medium"
                              : "text-sidebar-foreground/70 hover:text-sidebar-foreground hover:bg-sidebar-accent/60",
                          ].join(" ")}
                          render={<Link href={href} />}
                        >
                          <span>{item.title}</span>
                          {"showHealthDot" in item && item.showHealthDot && healthDot && (
                            <span className="ml-auto flex items-center" title={healthLabel}>
                              <span aria-hidden className={`size-1.5 rounded-full ${healthDot}`} />
                              <span className="sr-only">{" "}{healthLabel}</span>
                            </span>
                          )}
                          {"showUnreadBadge" in item && item.showUnreadBadge && unreadCount > 0 && (
                            <span className="ml-auto text-[0.625rem] font-medium bg-primary/20 text-foreground rounded-full px-1.5 py-0.5 tabular-nums">
                              {unreadCount}
                            </span>
                          )}
                        </SidebarMenuButton>
                      </SidebarMenuItem>
                    )
                  })}
                </SidebarMenu>
              </SidebarGroupContent>
            </SidebarGroup>
          </div>
        ))}
        {orgSettingsNavHref && (
          <div>
            <SidebarSeparator className="my-1 bg-sidebar-border/60" />
            <SidebarGroup className="py-1">
              <SidebarGroupContent>
                <SidebarMenu>
                  <SidebarMenuItem>
                    <SidebarMenuButton
                      isActive={/^\/settings\/org\/[^/]+\/settings$/.test(pathname)}
                      aria-current={/^\/settings\/org\/[^/]+\/settings$/.test(pathname) ? "page" : undefined}
                      className={[
                        "flex items-center rounded-md px-3 py-1.5 text-[0.8125rem]",
                        /^\/settings\/org\/[^/]+\/settings$/.test(pathname)
                          ? "bg-sidebar-accent text-sidebar-foreground font-medium"
                          : "text-sidebar-foreground/70 hover:text-sidebar-foreground hover:bg-sidebar-accent/60",
                      ].join(" ")}
                      render={<Link href={orgSettingsNavHref} />}
                    >
                      <span>Org settings</span>
                    </SidebarMenuButton>
                  </SidebarMenuItem>
                </SidebarMenu>
              </SidebarGroupContent>
            </SidebarGroup>
          </div>
        )}
      </SidebarContent>
    </Sidebar>
  )
}
