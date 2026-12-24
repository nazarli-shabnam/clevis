"use client"

import { Suspense, useEffect, useState } from "react"
import Link from "next/link"
import { useSearchParams } from "next/navigation"
import { useMutation } from "@tanstack/react-query"
import { CheckCircle, Warning } from "@phosphor-icons/react"
import { PageHeader } from "@/components/page-header"
import { Button } from "@/components/ui/button"
import { Field, FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { api } from "@/lib/api/client"
import { _TOKEN_KEY, useOptionalAuth } from "@/lib/auth-context"
import { safeStorage } from "@/lib/safe-storage"

function ConfirmEmailChange() {
  const token = useSearchParams().get("token")
  const [password, setPassword] = useState("")
  const auth = useOptionalAuth()
  // Nothing is sent on load: whoever opens the link must prove they are the account that asked.
  const confirm = useMutation({ mutationFn: () => api.auth.confirmEmailChange(token ?? "", password) })

  // Confirming an email change revokes every session of that account server-side. Re-check the current
  // session and clear it locally only on 401, unless another tab has already replaced it with a new session.
  const clearLocalSession = auth?.clearLocalSession
  const currentToken = auth?.token ?? null
  useEffect(() => {
    if (!confirm.isSuccess || !clearLocalSession) return
    const checkedToken = currentToken
    api.auth.me().catch((e: unknown) => {
      if ((e as { status?: unknown } | null)?.status !== 401) return
      const storedToken = safeStorage.getItem(_TOKEN_KEY)
      if (storedToken === null || storedToken === checkedToken) {
        clearLocalSession()
      }
    })
  }, [confirm.isSuccess, clearLocalSession, currentToken])

  return (
    <main className="max-w-md mx-auto mt-16 px-4">
      <PageHeader title="Confirm your new email" description="Changing the email address on your Clevis account." />
      <div className="card">
        <div className="p-4 flex flex-col gap-3">
          {!token ? (
            <p role="alert" className="text-sm text-destructive flex items-center gap-1.5">
              <Warning className="size-3.5" /> This confirmation link is missing its token.
            </p>
          ) : confirm.isSuccess ? (
            <>
              <p role="status" className="text-sm text-primary flex items-center gap-1.5">
                <CheckCircle className="size-3.5" /> Your email is changed. Sign in again with the new address.
              </p>
              <Link href="/login" className="text-sm text-primary hover:underline">Sign in</Link>
            </>
          ) : (
            <form
              className="flex flex-col gap-3"
              onSubmit={(e) => {
                e.preventDefault()
                confirm.mutate()
              }}
            >
              <p className="text-sm text-muted-foreground">
                Enter the password of the account that asked for this change. If you didn&apos;t ask for it, close
                this page: nothing changes.
              </p>
              <Field>
                <FieldLabel htmlFor="confirm-email-password">Password</FieldLabel>
                <Input
                  id="confirm-email-password"
                  type="password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  required
                  autoComplete="current-password"
                />
              </Field>
              {confirm.isError && (
                <p role="alert" className="text-xs text-destructive">
                  {confirm.error.message}
                </p>
              )}
              <Button type="submit" disabled={confirm.isPending}>
                {confirm.isPending ? "Confirming…" : "Confirm new email"}
              </Button>
              <Link href="/settings" className="text-sm text-primary hover:underline">Back to settings</Link>
            </form>
          )}
        </div>
      </div>
    </main>
  )
}

export default function ConfirmEmailChangePage() {
  return (
    <Suspense>
      <ConfirmEmailChange />
    </Suspense>
  )
}