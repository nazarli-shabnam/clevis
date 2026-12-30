"use client"

import { useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Skeleton } from "@/components/ui/skeleton"
import { SectionError } from "@/components/section-error"
import { ME_QUERY_KEY } from "@/hooks/use-me"
import { api } from "@/lib/api/client"
import { useAuth } from "@/lib/auth-context"
import { useUnsavedGuard } from "@/lib/use-unsaved-guard"

const KEY = ["auth.mfa"] as const

/** Opt-in TOTP two-factor: enrol with an authenticator app (secret and link, no QR), confirm a code, keep the ten
 * single-use recovery codes. Turning it off needs the password and a code. */
export function MfaCard() {
  const queryClient = useQueryClient()
  const { setSession } = useAuth()
  const status = useQuery({ queryKey: KEY, queryFn: () => api.auth.mfaStatus(), retry: false })
  const [password, setPassword] = useState("")
  const [code, setCode] = useState("")
  const [enrolment, setEnrolment] = useState<{ secret: string; otpauth_uri: string } | null>(null)
  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null)
  const [turningOff, setTurningOff] = useState(false)
  // Recovery codes live only in state and are shown once, so warn before leaving while they are on screen.
  useUnsavedGuard(recoveryCodes !== null)

  const done = () => {
    setPassword("")
    setCode("")
    queryClient.invalidateQueries({ queryKey: KEY })
    // Turning it on ends every other session and turning it off changes what they are worth, so the
    // lists beside this card refetch instead of showing sessions the server has already ended.
    queryClient.invalidateQueries({ queryKey: ["auth.sessions"] })
    queryClient.invalidateQueries({ queryKey: ["auth.activity"] })
    // The GitHub link form asks for a code only when the cached profile says two-factor is on.
    queryClient.invalidateQueries({ queryKey: ME_QUERY_KEY })
  }
  const start = useMutation({
    mutationFn: () => api.auth.mfaSetup(password),
    onSuccess: (r) => { setEnrolment(r); setPassword("") },
  })
  const enable = useMutation({
    mutationFn: () => api.auth.mfaEnable(code),
    // Turning it on ended every session, this one included: the server hands back a fresh token to keep.
    onSuccess: (r) => { setSession(r.access_token, r.user); setRecoveryCodes(r.recovery_codes); setEnrolment(null); done() },
  })
  const disable = useMutation({
    mutationFn: () => api.auth.mfaDisable(password, code),
    onSuccess: () => { setTurningOff(false); done() },
  })
  const cancel = () => { setEnrolment(null); setTurningOff(false); setPassword(""); setCode(""); start.reset(); enable.reset(); disable.reset() }

  return (
    <div className="card">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-label">Two-factor authentication</span>
        <p className="text-xs text-muted-foreground mt-0.5">
          Ask for a code from an authenticator app when you sign in with your password. GitHub sign-in is not asked: GitHub has its own.
        </p>
      </div>
      {status.isError ? (
        <SectionError message={status.error.message} onRetry={() => status.refetch()} retrying={status.isFetching} />
      ) : status.isLoading ? (
        <div className="p-4"><Skeleton className="h-8 w-full" /></div>
      ) : (
        <div className="p-4 flex flex-col gap-3 text-xs">
          {recoveryCodes && (
            <div role="alert" className="border border-warning/30 bg-warning/5 px-3 py-2.5 flex flex-col gap-2">
              <p className="font-medium text-warning">
                Two-factor is on. Save these recovery codes now: each works once, and they are not shown again.
              </p>
              <ul className="font-mono grid grid-cols-2 gap-x-6">
                {recoveryCodes.map((c) => <li key={c}>{c}</li>)}
              </ul>
              <Button size="sm" variant="outline" className="self-start" onClick={() => setRecoveryCodes(null)}>
                I saved them
              </Button>
            </div>
          )}

          {enrolment ? (
            <form className="flex flex-col gap-2" onSubmit={(e) => { e.preventDefault(); enable.mutate() }}>
              <p>
                Add this key to your authenticator app (or <a className="text-primary hover:underline" href={enrolment.otpauth_uri}>open it in the app</a>), then enter the 6-digit code it shows.
              </p>
              <p className="font-mono break-all select-all" aria-label="Setup key">{enrolment.secret}</p>
              <Input value={code} onChange={(e) => setCode(e.target.value)} inputMode="numeric" placeholder="123456" aria-label="Authentication code" autoComplete="one-time-code" required />
              {enable.isError && <p role="alert" className="text-destructive">{enable.error.message}</p>}
              <div className="flex gap-2">
                <Button size="sm" type="submit" disabled={enable.isPending}>Turn on</Button>
                <Button size="sm" type="button" variant="outline" onClick={cancel}>Cancel</Button>
              </div>
            </form>
          ) : status.data?.enabled ? (
            turningOff ? (
              <form className="flex flex-col gap-2" onSubmit={(e) => { e.preventDefault(); disable.mutate() }}>
                <Input type="password" value={password} onChange={(e) => setPassword(e.target.value)} placeholder="Password" aria-label="Password" autoComplete="current-password" required />
                <Input value={code} onChange={(e) => setCode(e.target.value)} placeholder="Authentication or recovery code" aria-label="Authentication code" autoComplete="one-time-code" required />
                {disable.isError && <p role="alert" className="text-destructive">{disable.error.message}</p>}
                <div className="flex gap-2">
                  <Button size="sm" type="submit" disabled={disable.isPending}>Turn off</Button>
                  <Button size="sm" type="button" variant="outline" onClick={cancel}>Cancel</Button>
                </div>
              </form>
            ) : (
              <div className="flex items-center justify-between gap-3">
                <p role="status">On. {status.data.recovery_codes_remaining} recovery code{status.data.recovery_codes_remaining === 1 ? "" : "s"} left.</p>
                <Button size="sm" variant="outline" onClick={() => setTurningOff(true)}>Turn off</Button>
              </div>
            )
          ) : (
            <form className="flex flex-col gap-2" onSubmit={(e) => { e.preventDefault(); start.mutate() }}>
              <p role="status">Off.</p>
              <Input type="password" value={password} onChange={(e) => setPassword(e.target.value)} placeholder="Current password" aria-label="Password" autoComplete="current-password" required />
              {start.isError && <p role="alert" className="text-destructive">{start.error.message}</p>}
              <Button size="sm" type="submit" className="self-start" disabled={start.isPending}>Set up</Button>
            </form>
          )}
        </div>
      )}
    </div>
  )
}
