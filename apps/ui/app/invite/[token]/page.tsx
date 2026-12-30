"use client"

import { useState } from "react"
import Link from "next/link"
import { useParams, useRouter } from "next/navigation"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { PageHeader } from "@/components/page-header"
import { Button } from "@/components/ui/button"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"
import { Warning, CheckCircle, CircleNotch } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { useAuth } from "@/lib/auth-context"
import { setActiveScope } from "@/lib/active-scope"
import { matchesMaskedEmail } from "@/lib/masked-email"
import { forgetMyInvitation } from "@/lib/use-my-invitations"
import type { InvitationPreview } from "@/lib/api/types"

const INACTIVE_COPY: Record<Exclude<InvitationPreview["status"], "pending">, string> = {
  expired: "This invitation has expired. Ask an org admin to resend it.",
  revoked: "This invitation is no longer open: it was withdrawn or declined.",
  accepted: "This invitation has already been accepted.",
}

export default function InviteAcceptPage() {
  const params = useParams<{ token: string }>()
  const router = useRouter()
  const queryClient = useQueryClient()
  const { user, isLoading: authLoading, removePendingInvitation, logout } = useAuth()
  const token = params.token

  const { data: preview, isLoading, isError, error } = useQuery({
    queryKey: ["invitation-preview", token],
    queryFn: () => api.invitations.preview(token),
  })

  const accept = useMutation({
    mutationFn: () => api.invitations.accept(token),
    onSuccess: (accepted) => {
      // The new membership must show up in the sidebar/Overview immediately, not after the 30 s staleTime.
      queryClient.invalidateQueries({ queryKey: ["my-orgs"] })
      // The auth guard's "pending invite" banner is fed by the list captured at login/register; it
      // would otherwise keep telling the now-member to use an invite link they just accepted. Only
      // this org's entry goes: invites to other orgs are still pending.
      removePendingInvitation(accepted.org_login)
      // The invitation is the moment this member is looking for that org: land on it, not on the scope they had.
      setActiveScope({ kind: "org", login: accepted.org_login })
      router.push("/")
    },
  })

  const [confirmDecline, setConfirmDecline] = useState(false)
  const decline = useMutation({
    mutationFn: () => api.invitations.decline(token),
    onSuccess: () => {
      if (preview) {
        removePendingInvitation(preview.org_login)
        forgetMyInvitation(preview.org_login)
      }
      // Coming back to this page within the stale time must not offer Accept and Decline again.
      queryClient.setQueryData<InvitationPreview>(["invitation-preview", token], (old) =>
        old ? { ...old, status: "revoked" } : old
      )
    },
    onSettled: () => setConfirmDecline(false),
  })

  // Known before accepting, so someone signed in with another address is told now rather than by a 403.
  const wrongAccount = !!user && !!preview?.email && !matchesMaskedEmail(preview.email, user.email)

  // The backend answers an unverified email with a 403 carrying code "email_unverified", distinct from an
  // account mismatch (also 403), so only this case gets a resend affordance. Never decided from the message
  // text: the mismatch message embeds the signed-in address, which may itself contain "verify".
  const needsVerification = [accept.error, decline.error].some(
    (e) => (e as { code?: string } | null)?.code === "email_unverified"
  )
  const [resendState, setResendState] = useState<"idle" | "sending" | "sent" | "error">("idle")
  const [resendError, setResendError] = useState("")

  async function resendVerification() {
    setResendState("sending")
    try {
      await api.auth.resendVerification()
      setResendState("sent")
    } catch (e) {
      setResendError(e instanceof Error ? e.message : "")
      setResendState("error")
    }
  }

  return (
    // Public route: rendered outside the app shell, so the page owns its <main> landmark.
    <main className="max-w-md mx-auto mt-16 px-4">
      <PageHeader title="Org invitation" description="Accept an invitation to join an organization on Clevis." />

      <div className="card">
        <div className="p-4 flex flex-col gap-3">
          {isLoading || authLoading ? (
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <CircleNotch className="size-3.5 animate-spin" /> Loading…
            </div>
          ) : isError || !preview ? (
            <>
            <p className="text-sm text-destructive flex items-center gap-1.5">
              <Warning className="size-3.5" />
              {error instanceof Error ? error.message : "Invitation not found"}
            </p>
            <Link href="/" className="text-sm text-primary hover:underline">
              Back to Clevis
            </Link>
            </>
          ) : decline.isSuccess ? (
            <>
              <p role="status" className="text-sm text-muted-foreground">
                You declined the invitation to join {preview.org_login}.
              </p>
              <Link href="/" className="text-sm text-primary hover:underline">
                Back to Clevis
              </Link>
            </>
          ) : preview.status !== "pending" ? (
            <>
              <p className="text-sm text-muted-foreground">{INACTIVE_COPY[preview.status]}</p>
              <Link
                href={preview.status === "accepted" && !user ? "/login" : "/"}
                className="text-sm text-primary hover:underline"
              >
                {preview.status === "accepted" ? (user ? "Open Clevis" : "Sign in") : "Back to Clevis"}
              </Link>
            </>
          ) : (
            <>
              <p className="text-sm text-foreground">
                You&rsquo;ve been invited to join <span className="font-semibold">{preview.org_login}</span> as a
                member.
              </p>
              {preview.email && (
                <p className="text-xs text-muted-foreground">
                  Invitation for <span className="font-medium text-foreground">{preview.email}</span>
                </p>
              )}
              {!user ? (
                <p className="text-xs text-muted-foreground">
                  Sign in with the account this invite was sent to, and you&rsquo;ll be brought back here to accept.
                  {" "}
                  <a
                    href={`/login?next=${encodeURIComponent(`/invite/${token}`)}`}
                    className="text-primary hover:underline"
                  >
                    Sign in
                  </a>
                  , with either your password or GitHub.
                </p>
              ) : accept.isSuccess ? (
                <p className="text-sm text-primary flex items-center gap-1.5">
                  <CheckCircle className="size-3.5" /> Joined {preview.org_login} — redirecting…
                </p>
              ) : (
                <div className="flex flex-col gap-2">
                  <Button onClick={() => accept.mutate()} disabled={accept.isPending || decline.isPending}>
                    {accept.isPending ? "Joining…" : "Accept invitation"}
                  </Button>
                  {!wrongAccount && (
                    <Button
                      variant="outline"
                      onClick={() => setConfirmDecline(true)}
                      disabled={accept.isPending || decline.isPending}
                    >
                      Decline
                    </Button>
                  )}
                  {decline.isError && (
                    <p role="alert" className="text-xs text-destructive">{decline.error.message}</p>
                  )}
                  <ConfirmDialog
                    open={confirmDecline}
                    onOpenChange={setConfirmDecline}
                    title={`Decline the invitation to ${preview.org_login}?`}
                    description="The link stops working. An org admin can invite you again."
                    confirmLabel="Decline invitation"
                    pending={decline.isPending}
                    onConfirm={() => decline.mutate()}
                  />
                </div>
              )}
              {user && !accept.isSuccess && (
                <p className={wrongAccount ? "text-xs text-destructive" : "text-xs text-muted-foreground"}>
                  {wrongAccount && "This invitation isn’t for the account you’re signed in with. "}
                  Signed in as <span className="font-medium text-foreground">{user.email}</span>.{" "}
                  <button
                    type="button"
                    className="text-primary hover:underline"
                    onClick={() => {
                      // Back to this invite after signing in as the invited address.
                      logout()
                      router.push(`/login?next=${encodeURIComponent(`/invite/${token}`)}`)
                    }}
                  >
                    Use another account
                  </button>
                </p>
              )}
              {(accept.isError || needsVerification) && (
                <div className="flex flex-col gap-1.5">
                  {accept.isError && <p className="text-xs text-destructive">{accept.error.message}</p>}
                  {needsVerification && (
                    resendState === "sent" ? (
                      <p className="text-xs text-primary">Verification email sent — check your inbox, then try again.</p>
                    ) : (
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={resendVerification}
                        disabled={resendState === "sending"}
                      >
                        {resendState === "sending" ? "Sending…" : "Resend verification email"}
                      </Button>
                    )
                  )}
                  {resendState === "error" && (
                    <p role="alert" className="text-xs text-destructive">
                      Couldn&rsquo;t resend the verification email{resendError ? `: ${resendError}` : ". Try again shortly."}
                    </p>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </main>
  )
}
