"use client"

import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react"
import type { PendingInvitationSummary } from "@/lib/api/types"
import { clearActiveScope } from "@/lib/active-scope"
import { clearActivityLastSeen } from "@/lib/activity-last-seen"
import { clearDismissals } from "@/lib/first-run-dismissal"
import { errorDetail, fetchWithTimeout } from "@/lib/api/client"
import { clearTrackedJobs } from "@/lib/running-jobs"
import { safeStorage } from "@/lib/safe-storage"

export interface AuthUser {
  id: number
  email: string
  name: string | null
  is_workspace_admin: boolean
  /** From /auth/me. False for a GitHub-only account (no password to change); absent until /auth/me has answered. */
  has_password?: boolean
}

interface AuthContextValue {
  user: AuthUser | null
  token: string | null
  isLoading: boolean
  logoutWarning: string | null
  /** True when the JWT-derived user couldn't be confirmed by the server after a retry;
   *  `user` may be stale until the next successful check. */
  authUnconfirmed: boolean
  /** True when there was no stored token and /auth/me could not be reached after a retry: a cookie (GitHub OAuth)
   *  session may still be valid, so the guard should not treat the visitor as signed out. */
  sessionCheckFailed: boolean
  pendingInvitations: PendingInvitationSummary[]
  /** `code`: an authenticator or recovery code, for an account with two-factor on (the server answers "mfa_required" without it). */
  login(email: string, password: string, code?: string): Promise<void>
  logout(): void
  /** Forget this browser's identity without calling the server: for when the server has already ended the session
   *  (verifying an email revokes every session), so a logout request would only come back 401 and warn. */
  clearLocalSession(): void
  clearLogoutWarning(): void
  updateUser(u: Partial<AuthUser>): void
  setSession(jwtToken: string, authUser: AuthUser, pendingInvitations?: PendingInvitationSummary[]): void
  dismissPendingInvitations(): void
  /** Drop the pending invite for one org (GitHub logins are case-insensitive), e.g. once it is accepted. */
  removePendingInvitation(orgLogin: string): void
}

const AuthContext = createContext<AuthContextValue | null>(null)

export const _TOKEN_KEY = "clevis:token"
const BASE = process.env.NEXT_PUBLIC_API_BASE || "http://localhost:8080"
const _LOGOUT_WARNING =
  "Logged out locally, but the server session may still be active. Avoid shared devices until you can retry."

// Per-user browser state that must not survive an identity change on this tab. Cleared on
// logout AND login/setSession (when the user id changes), since /register calls setSession() without going through logout().
function clearPerUserBrowserState(): void {
  clearActiveScope()
  clearTrackedJobs()
  clearDismissals()
  clearActivityLastSeen()
}

function parseJwtPayload(token: string): AuthUser | null {
  try {
    const segment = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")
    const padded = segment.padEnd(Math.ceil(segment.length / 4) * 4, "=")
    const payload = JSON.parse(atob(padded))
    const id = Number(payload.sub)
    if (!id || !payload.email) return null
    if (payload.exp && payload.exp * 1000 < Date.now()) return null
    return {
      id,
      email: payload.email,
      name: payload.name ?? null,
      is_workspace_admin: Boolean(payload.is_workspace_admin),
    }
  } catch {
    return null
  }
}

/** Manage browser session state and synchronize authentication with the API. */
export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [token, setToken] = useState<string | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [logoutWarning, setLogoutWarning] = useState<string | null>(null)
  const [authUnconfirmed, setAuthUnconfirmed] = useState(false)
  const [sessionCheckFailed, setSessionCheckFailed] = useState(false)
  const [pendingInvitations, setPendingInvitations] = useState<PendingInvitationSummary[]>([])
  const sessionEpochRef = useRef(0)
  // Latest reconnect check wins: an older response must not overrule a newer one (a 200 still reading its body
  // when a later 401 clears the user would otherwise restore the revoked session).
  const reconnectSeqRef = useRef(0)
  // An `online` event that arrived while the initial check was still in flight, before the failure state
  // (and so the listener below) existed. Replayed once that state is entered.
  const missedOnlineRef = useRef(false)

  const dismissPendingInvitations = useCallback(() => {
    setPendingInvitations([])
  }, [])

  const removePendingInvitation = useCallback((orgLogin: string) => {
    const login = orgLogin.toLowerCase()
    setPendingInvitations((prev) => prev.filter((inv) => inv.org_login.toLowerCase() !== login))
  }, [])

  const bumpSessionEpoch = useCallback(() => {
    sessionEpochRef.current += 1
  }, [])

  const clearLogoutWarning = useCallback(() => {
    setLogoutWarning(null)
  }, [])

  /** Revoke the presented sessions and clear the current browser identity. */
  const logout = useCallback(() => {
    bumpSessionEpoch()
    // Present the bearer token so the server can revoke this session's JWT (the cookie, if any,
    // is sent by credentials: "include"). Read before it's removed from storage below.
    const stored = safeStorage.getItem(_TOKEN_KEY)
    fetch(`${BASE}/auth/logout`, {
      method: "POST",
      credentials: "include",
      headers: stored ? { Authorization: `Bearer ${stored}` } : undefined,
    })
      .then((res) => {
        if (!res.ok) setLogoutWarning(_LOGOUT_WARNING)
      })
      .catch(() => setLogoutWarning(_LOGOUT_WARNING))
    safeStorage.removeItem(_TOKEN_KEY)
    // The React Query cache is cleared separately by QueryAuthSync on the user-id change.
    clearPerUserBrowserState()
    setToken(null)
    setUser(null)
    setAuthUnconfirmed(false)
    setSessionCheckFailed(false)
    setPendingInvitations([])
  }, [bumpSessionEpoch])

  useEffect(() => {
    const epochAtStart = sessionEpochRef.current
    const stored = safeStorage.getItem(_TOKEN_KEY)
    let retryTimer: ReturnType<typeof setTimeout> | undefined
    // Stops a fetch in flight at cleanup (unmount, StrictMode remount) from retrying or setting state;
    // clearing retryTimer alone can't, since it's only assigned in the catch handler.
    let cancelled = false

    if (stored) {
      const optimistic = parseJwtPayload(stored)
      if (optimistic) {
        setToken(stored)
        setUser(optimistic)
        setIsLoading(false)
      }
    }

    function stale() {
      return cancelled || sessionEpochRef.current !== epochAtStart
    }

    function checkMe(attempt: number) {
      if (attempt === 0) missedOnlineRef.current = false
      const controller = new AbortController()
      const timer = setTimeout(() => controller.abort(), 15000)
      let willRetry = false

      fetch(`${BASE}/auth/me`, {
        headers: stored ? { Authorization: `Bearer ${stored}` } : {},
        credentials: "include",
        signal: controller.signal,
      })
        .then(async (res) => {
          if (stale()) return
          if (res.status === 401) {
            if (stored) logout()
            return
          }
          if (!res.ok) throw new Error(`auth/me responded ${res.status}`)
          const data = (await res.json()) as AuthUser
          // Re-check after the await: a concurrent login()/logout() may have bumped the epoch, making this stale.
          if (stale()) return
          if (stored) setToken(stored)
          setUser(data)
          setAuthUnconfirmed(false)
          setSessionCheckFailed(false)
        })
        .catch(() => {
          if (stale()) return
          // One retry for a transient blip before marking the user unconfirmed.
          if (attempt === 0) {
            willRetry = true
            retryTimer = setTimeout(() => checkMe(1), 2000)
            return
          }
          if (stored) setAuthUnconfirmed(true)
          // Without a stored token the session can only be the cookie, and it is unknown rather than absent.
          else setSessionCheckFailed(true)
        })
        .finally(() => {
          clearTimeout(timer)
          // Keep isLoading true while a retry is pending; any other outcome ends the initial loading phase.
          if (!willRetry) setIsLoading(false)
        })
    }

    checkMe(0)

    return () => {
      cancelled = true
      clearTimeout(retryTimer)
    }
  }, [logout])

  // Re-check on reconnect; the mount effect has no periodic re-check of its own.
  const recheckSession = useCallback(() => {
    const epochAtStart = sessionEpochRef.current
    const seq = ++reconnectSeqRef.current
    const stored = safeStorage.getItem(_TOKEN_KEY)
    const stale = () => sessionEpochRef.current !== epochAtStart || reconnectSeqRef.current !== seq
    fetch(`${BASE}/auth/me`, {
      headers: stored ? { Authorization: `Bearer ${stored}` } : {},
      credentials: "include",
    })
      .then(async (res) => {
        if (stale()) return
        if (res.status === 401) {
          if (stored) logout()
          else {
            // The server says there is no session, so clear a user an earlier check may have set from a 200.
            setUser(null)
            setSessionCheckFailed(false)
          }
          return
        }
        if (!res.ok) return
        const data = (await res.json()) as AuthUser
        // Re-check after the await: a login()/logout() or a newer reconnect check may have made this stale.
        if (stale()) return
        if (stored) setToken(stored)
        setUser(data)
        setAuthUnconfirmed(false)
        setSessionCheckFailed(false)
      })
      .catch(() => {})
  }, [logout])

  const sessionCheckFailedRef = useRef(false)
  sessionCheckFailedRef.current = sessionCheckFailed

  /** Forget the browser's identity without a logout round trip (the server already ended that session). */
  const clearLocalSession = useCallback(() => {
    bumpSessionEpoch()
    safeStorage.removeItem(_TOKEN_KEY)
    clearPerUserBrowserState()
    setToken(null)
    setUser(null)
    setAuthUnconfirmed(false)
    setPendingInvitations([])
    // After a failed check the cookie session is unknown, and the caller may have revoked a different account's
    // sessions than the cookie's. Ask the server instead of assuming it is gone: a 401 clears the failure (the
    // login redirect applies, as after logout), a 200 restores the cookie's user, and no answer keeps Retry.
    if (sessionCheckFailedRef.current) recheckSession()
  }, [bumpSessionEpoch, recheckSession])

  const needsRecheck = authUnconfirmed || sessionCheckFailed
  useEffect(() => {
    function handleOnline() {
      if (needsRecheck) recheckSession()
      else missedOnlineRef.current = true
    }
    window.addEventListener("online", handleOnline)
    if (needsRecheck && missedOnlineRef.current) {
      missedOnlineRef.current = false
      recheckSession()
    }
    return () => window.removeEventListener("online", handleOnline)
  }, [needsRecheck, recheckSession])

  // Another tab signing in, out or switching accounts rewrites the shared token. This tab's requests already
  // carry that token, so without this it would keep showing the old user's name, role gating and cached data
  // over the new user's responses until its next 401. Adopt whatever the token now says; the user-id change
  // remounts the app tree and QueryAuthSync clears the query cache. The other tab already cleared the shared
  // per-user localStorage state and (for a logout) revoked the session server-side.
  useEffect(() => {
    function onStorage(e: StorageEvent) {
      if (e.key !== null && e.key !== _TOKEN_KEY) return
      const next = safeStorage.getItem(_TOKEN_KEY)
      const parsed = next ? parseJwtPayload(next) : null
      bumpSessionEpoch()
      setToken(parsed ? next : null)
      setUser(parsed)
      setAuthUnconfirmed(false)
      setSessionCheckFailed(false)
      setPendingInvitations([])
      setIsLoading(false)
    }
    window.addEventListener("storage", onStorage)
    return () => window.removeEventListener("storage", onStorage)
  }, [bumpSessionEpoch])

  const login = useCallback(async (email: string, password: string, code?: string) => {
    // Bounded like every other API call, and tolerant of a non-JSON body (a proxy's 502 HTML page):
    // either would otherwise leave the button on "Signing in…" or surface a SyntaxError.
    const res = await fetchWithTimeout(`${BASE}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(code ? { email, password, code } : { email, password }),
    })
    const data = await res.json().catch(() => null)
    if (!res.ok) throw new Error(errorDetail(data, "Login failed"))
    if (!data?.access_token) throw new Error("Login failed")
    const { access_token, user: u, pending_invitations } = data as {
      access_token: string
      user: AuthUser
      pending_invitations?: PendingInvitationSummary[]
    }
    bumpSessionEpoch()
    clearLogoutWarning()
    clearPerUserBrowserState()
    safeStorage.setItem(_TOKEN_KEY, access_token)
    setToken(access_token)
    setUser(u)
    setPendingInvitations(pending_invitations ?? [])
    setAuthUnconfirmed(false)
    setSessionCheckFailed(false)
    setIsLoading(false)
  }, [bumpSessionEpoch, clearLogoutWarning])

  const updateUser = useCallback((patch: Partial<AuthUser>) => {
    setUser((prev) => (prev ? { ...prev, ...patch } : prev))
  }, [])

  // Read inside setSession so it can tell a new identity from a fresh token for the same user.
  const userIdRef = useRef<number | null>(null)
  userIdRef.current = user?.id ?? null

  const setSession = useCallback(
    (jwtToken: string, authUser: AuthUser, invitations: PendingInvitationSummary[] = []) => {
      bumpSessionEpoch()
      clearLogoutWarning()
      // A password change hands this tab a new token for the same user (#1342): keep that user's scope,
      // dismissals and activity stamps. Register/setup run signed out or as someone else, so they still clear.
      // userIdRef only moves on render, so another tab may have stored a different user's token since: the stored
      // token's identity counts too, or that user's scope and activity markers would be kept for this one.
      const storedToken = safeStorage.getItem(_TOKEN_KEY)
      const storedId = storedToken ? (parseJwtPayload(storedToken)?.id ?? null) : null
      if (userIdRef.current !== authUser.id || (storedId !== null && storedId !== authUser.id)) {
        clearPerUserBrowserState()
      }
      safeStorage.setItem(_TOKEN_KEY, jwtToken)
      setToken(jwtToken)
      setUser(authUser)
      // Same user, new token (a password change): the pending-invite banner is still theirs. The response's
      // pending_invitations is [] there, so replacing it would silently drop the banner (#1342).
      if (userIdRef.current !== authUser.id || invitations.length > 0) setPendingInvitations(invitations)
      setAuthUnconfirmed(false)
      setSessionCheckFailed(false)
      setIsLoading(false)
    },
    [bumpSessionEpoch, clearLogoutWarning],
  )

  return (
    <AuthContext.Provider
      value={{
        user,
        token,
        isLoading,
        logoutWarning,
        authUnconfirmed,
        sessionCheckFailed,
        pendingInvitations,
        login,
        logout,
        clearLocalSession,
        clearLogoutWarning,
        updateUser,
        setSession,
        dismissPendingInvitations,
        removePendingInvitation,
      }}
    >
      {children}
    </AuthContext.Provider>
  )
}

/** The auth state, or null outside an AuthProvider, for a component that only adds an optional control. */
export function useOptionalAuth(): AuthContextValue | null {
  return useContext(AuthContext)
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error("useAuth must be used within AuthProvider")
  return ctx
}
