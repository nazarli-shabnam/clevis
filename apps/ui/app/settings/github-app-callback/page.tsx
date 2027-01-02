"use client"

import { Suspense, useEffect, useRef, useState } from "react"
import { useRouter, useSearchParams } from "next/navigation"
import { useQueryClient } from "@tanstack/react-query"
import { CircleNotch, CheckCircle, Warning } from "@phosphor-icons/react"
import { PageHeader } from "@/components/page-header"
import { Button } from "@/components/ui/button"
import { api } from "@/lib/api/client"
import { githubWebUrl } from "@/lib/github-web"

// GitHub redirects here (the manifest's redirect_url) after the admin clicks Create. The one-time `code` is
// exchanged by the API, which says which App it got; nothing is stored until the admin confirms it, because a
// link to this page can be made by someone else. Nothing readable and secret reaches the browser.
type Status = "working" | "confirm" | "success" | "error"
// owner_type is optional: a setup page left open across a deploy may still hold a record written before the API
// sent it.
type PendingApp = { slug: string; name: string | null; owner_login: string | null; owner_type?: string | null; pending: string }

/** The App is private (#2288): GitHub installs it only on the account that owns it, so the next step must match
 * the owner GitHub reports instead of promising an organization install. */
function NextStep({ app }: { app: PendingApp | null }) {
  if (app?.owner_type === "Organization") {
    return <>Next, install it on <strong>{app.owner_login ?? "the organization"}</strong> from Settings.</>
  }
  return (
    <>
      Next, install it on {app?.owner_type === "User" ? "your personal account" : "the account that owns it"} from
      Settings. It is private, and GitHub installs a private App only on its owner, so an organization cannot install
      it until you{" "}
      {app?.slug ? (
        <a
          href={githubWebUrl(`settings/apps/${encodeURIComponent(app.slug)}/advanced`)}
          target="_blank"
          rel="noreferrer"
          className="text-primary hover:underline"
        >
          make it public on its Advanced page
        </a>
      ) : (
        "make it public on its Advanced page"
      )}
      .
    </>
  )
}

// The code is single-use and nothing is stored server-side yet, so a reload must not lose what it returned.
// `pending` is encrypted by the API.
const storageKey = (state: string) => `clevis.github-app-setup:${state}`

// Best effort: a browser that blocks storage must still finish the setup.
function storage<T>(access: (s: Storage) => T): T | null {
  try {
    return access(window.sessionStorage)
  } catch {
    return null
  }
}

function GithubAppCallbackContent() {
  const router = useRouter()
  const queryClient = useQueryClient()
  const searchParams = useSearchParams()
  const [status, setStatus] = useState<Status>("working")
  const [message, setMessage] = useState("")
  const [app, setApp] = useState<PendingApp | null>(null)
  const ranRef = useRef(false)
  const mountedRef = useRef(false)

  // Mounted flag rather than a cancel flag: under StrictMode the effect runs, cleans up and runs again, and a
  // cancel flag set by that simulated cleanup would swallow the single real result.
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  useEffect(() => {
    if (ranRef.current) return
    ranRef.current = true // the code is single-use: exchange it exactly once

    const code = searchParams.get("code")
    const state = searchParams.get("state")
    if (!code || !state) {
      setStatus("error")
      setMessage("GitHub didn't send a setup code. Start again from Settings.")
      return
    }
    const kept = storage((s) => JSON.parse(s.getItem(storageKey(state)) ?? "null") as PendingApp | null)
    if (kept) {
      setApp(kept)
      setStatus("confirm")
      return
    }
    api.githubApp
      .convert({ code, state })
      .then((res) => {
        storage((s) => s.setItem(storageKey(state), JSON.stringify(res)))
        if (!mountedRef.current) return
        setApp(res)
        setStatus("confirm")
      })
      .catch((err) => {
        if (!mountedRef.current) return
        setStatus("error")
        setMessage(err instanceof Error ? err.message : "Couldn't finish creating the GitHub App.")
      })
  }, [searchParams])

  function forget() {
    storage((s) => s.removeItem(storageKey(searchParams.get("state") ?? "")))
  }

  function store() {
    if (!app) return
    setStatus("working")
    api.githubApp
      .confirm(app.pending)
      .then(() => {
        forget()
        // The cached slug and rejection belong to the App this one replaces.
        void queryClient.invalidateQueries({ queryKey: ["github-app-slug"] })
        if (mountedRef.current) setStatus("success")
      })
      .catch((err) => {
        if (!mountedRef.current) return
        setStatus("error")
        setMessage(err instanceof Error ? err.message : "Couldn't finish creating the GitHub App.")
      })
  }

  return (
    <div className="max-w-md mx-auto mt-16">
      <PageHeader title="Creating your GitHub App" description="Finishing the setup GitHub just completed." />
      <div className="card">
        <div className="p-4 flex flex-col gap-3">
          {status === "working" && (
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <CircleNotch className="size-3.5 animate-spin" /> Finishing the App&apos;s setup…
            </div>
          )}
          {status === "confirm" && app && (
            <>
              <p className="text-sm">
                Use the GitHub App <strong>{app.name ?? app.slug}</strong> (<code>{app.slug}</code>), owned by{" "}
                <strong>{app.owner_login ?? "an unknown account"}</strong>?
              </p>
              <p className="text-xs text-muted-foreground">
                Continue only if you just created this App and that account is yours or your organization&apos;s.
              </p>
              <div className="flex gap-2">
                <Button size="sm" onClick={store}>
                  Use this App
                </Button>
                <Button size="sm" variant="outline" onClick={() => {
                  forget()
                  router.replace("/settings")
                }}>
                  Cancel
                </Button>
              </div>
            </>
          )}
          {status === "success" && (
            <>
              <p className="text-sm text-primary flex items-center gap-1.5">
                <CheckCircle className="size-3.5" /> Created <strong>{app?.slug}</strong>. Clevis is using it now, with no restart.
              </p>
              <p className="text-xs text-muted-foreground">
                <NextStep app={app} />
              </p>
              <Button size="sm" onClick={() => router.replace("/settings")}>
                Back to Settings
              </Button>
            </>
          )}
          {status === "error" && (
            <>
              <p className="text-sm text-destructive flex items-center gap-1.5">
                <Warning className="size-3.5" /> {message}
              </p>
              <Button size="sm" variant="outline" onClick={() => router.replace("/settings")}>
                Back to Settings
              </Button>
            </>
          )}
        </div>
      </div>
    </div>
  )
}

// useSearchParams needs a Suspense boundary or `next build` cannot prerender this route.
export default function GithubAppCallbackPage() {
  return (
    <Suspense fallback={null}>
      <GithubAppCallbackContent />
    </Suspense>
  )
}
