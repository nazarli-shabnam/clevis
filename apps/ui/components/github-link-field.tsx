"use client"

import { useState } from "react"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { CircleNotch, GithubLogo } from "@phosphor-icons/react"
import { Button } from "@/components/ui/button"
import { Field, FieldDescription, FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { ME_QUERY_KEY, useMe } from "@/hooks/use-me"
import { api } from "@/lib/api/client"
import { useAuth } from "@/lib/auth-context"
import { isHttpUrl } from "@/lib/safe-url"

/** What each `?github_link_error=` code from the API's link callback means for the person who just came back. */
export const GITHUB_LINK_ERRORS: Record<string, string> = {
  session: "Linking couldn't be matched to your sign-in (you may have signed out or switched accounts since you started). Try again.",
  unverified: "Verify your email address before linking a GitHub account.",
  taken: "That GitHub account is already linked to another Clevis account.",
  other_account: "This account is already linked to a different GitHub account.",
  oauth: "GitHub didn't complete the request. Try again.",
  not_configured: "GitHub sign-in isn't set up on this server yet.",
}

export function githubLinkErrorMessage(code: string): string {
  return GITHUB_LINK_ERRORS[code] ?? "Linking your GitHub account failed. Try again."
}

/**
* Profile row that shows the GitHub account linked to this Clevis account, or starts linking one. A password
* account needs a linked GitHub account to connect an organization or a personal installation. The API starts
* the flow with the caller's own credentials and answers with GitHub's authorize URL, which this opens.
 */
export function GithubLinkField() {
  const { setSession } = useAuth()
  const queryClient = useQueryClient()
  const [confirming, setConfirming] = useState(false)
  const [password, setPassword] = useState("")
  const [linking, setLinking] = useState(false)
  const [code, setCode] = useState("")
  const me = useMe({ retry: false })
  const unlink = useMutation({
    mutationFn: () => api.auth.unlinkGithub(password),
    onSuccess: (data) => {
      // Other sessions were signed out and this one replaced; the GitHub-granted org memberships are gone too.
      setSession(data.access_token, data.user, data.pending_invitations)
      setConfirming(false)
      setPassword("")
      queryClient.invalidateQueries({ queryKey: ME_QUERY_KEY })
      queryClient.invalidateQueries({ queryKey: ["my-orgs"] })
      queryClient.invalidateQueries({ queryKey: ["auth.sessions"] })
    },
  })
  const link = useMutation({
    mutationFn: async () => {
      const res = await api.auth.linkGithub(password, code.trim() || undefined)
      if (!isHttpUrl(res.url)) throw new Error("The server returned an invalid GitHub address.")
      return res
    },
    onSuccess: ({ url }) => {
      window.location.href = url
    },
  })

  // Not known yet (or the lookup failed): show nothing rather than offering a link that may be wrong.
  if (!me.data) return null
  const login = me.data.github_login

  return (
    <Field>
      <FieldLabel>GitHub account</FieldLabel>
      {login ? (
        <>
          <p className="text-xs text-foreground/80">
            Linked as <span className="font-mono">@{login}</span>
          </p>
          {me.data.has_password === false ? (
            <FieldDescription>Set a password (see Password and email below) to be able to unlink GitHub.</FieldDescription>
          ) : confirming ? (
            <form
              className="flex flex-col gap-2"
              onSubmit={(e) => {
                e.preventDefault()
                unlink.mutate()
              }}
            >
              <FieldDescription>
                Unlinking signs you out of your other sessions and removes the organization access GitHub gave you. Enter
                your password to confirm.
              </FieldDescription>
              <Input
                type="password"
                autoComplete="current-password"
                aria-label="Password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
              />
              <div className="flex gap-2">
                <Button type="submit" variant="destructive" disabled={unlink.isPending || !password}>
                  {unlink.isPending ? "Unlinking…" : "Unlink GitHub account"}
                </Button>
                <Button type="button" variant="outline" onClick={() => { setConfirming(false); setPassword(""); unlink.reset() }}>
                  Cancel
                </Button>
              </div>
              {unlink.isError && (
                <p role="alert" className="text-xs text-destructive">
                  {unlink.error.message}
                </p>
              )}
            </form>
          ) : (
            <Button type="button" variant="outline" className="w-fit" onClick={() => setConfirming(true)}>
              Unlink GitHub account
            </Button>
          )}
        </>
      ) : (
        <>
          {me.data.has_password === false ? (
            <FieldDescription>Set a password (see Password and email below) to be able to link GitHub.</FieldDescription>
          ) : linking ? (
            <form
              className="flex flex-col gap-2"
              onSubmit={(e) => {
                e.preventDefault()
                link.mutate()
              }}
            >
              <FieldDescription>A linked GitHub account can sign in to Clevis, so confirm it is you.</FieldDescription>
              <Input
                type="password"
                autoComplete="current-password"
                aria-label="Password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
              />
              {me.data.mfa_enabled && (
                <Input
                  autoComplete="one-time-code"
                  aria-label="Two-factor code"
                  placeholder="Authenticator or recovery code"
                  value={code}
                  onChange={(e) => setCode(e.target.value)}
                  required
                />
              )}
              <div className="flex gap-2">
                <Button type="submit" disabled={link.isPending || link.isSuccess || !password}>
                  {link.isPending || link.isSuccess ? (
                    <><CircleNotch className="size-3.5 animate-spin" />Opening GitHub…</>
                  ) : (
                    "Continue to GitHub"
                  )}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  // Once sent, the redirect still happens, so Cancel could not keep its promise.
                  disabled={link.isPending || link.isSuccess}
                  onClick={() => { setLinking(false); setPassword(""); setCode(""); link.reset() }}
                >
                  Cancel
                </Button>
              </div>
            </form>
          ) : (
            <Button type="button" variant="outline" className="w-fit" onClick={() => setLinking(true)}>
              <GithubLogo className="size-3.5" />Link GitHub account
            </Button>
          )}
          <FieldDescription>
            Needed to connect an organization or a personal GitHub App installation. Your email and password stay
            as they are.
          </FieldDescription>
          {link.isError && (
            <p role="alert" className="text-xs text-destructive">
              {link.error.message}
            </p>
          )}
        </>
      )}
    </Field>
  )
}