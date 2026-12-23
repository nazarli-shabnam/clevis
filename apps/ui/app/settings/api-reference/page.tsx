"use client"

import Link from "next/link"
import { useQuery } from "@tanstack/react-query"
import { PageHeader } from "@/components/page-header"
import { CopyButton } from "@/components/copy-button"
import { SectionError } from "@/components/section-error"
import { api } from "@/lib/api/client"
import { useActiveScope } from "@/lib/active-scope"
import { apiReferenceRoutes, curlExample } from "@/lib/api-reference"

/** What an API token can call, rendered from the API's trimmed OpenAPI document (only the token routes). */
export default function ApiReferencePage() {
  const { scope } = useActiveScope()
  const org = scope?.kind === "org" ? scope.login : "YOUR_ORG"
  const query = useQuery({ queryKey: ["api-reference"], queryFn: () => api.apiTokens.reference() })
  const routes = query.data ? apiReferenceRoutes(query.data) : []
  const apiBase = process.env.NEXT_PUBLIC_API_BASE || "http://localhost:8080"

  return (
    <>
      <PageHeader
        title="API reference"
        description="The routes an API token can call. Create a token under Settings, in the org's API tokens card."
      />
      <div className="space-y-4">
        <p className="text-xs text-muted-foreground">
          Send the token as <code className="font-mono">Authorization: Bearer &lt;token&gt;</code>. A token only works for its own
          organization. The machine-readable schema is at{" "}
          <a className="text-primary underline" href={`${apiBase}/api/v1/openapi.json`}>
            /api/v1/openapi.json
          </a>
          .{" "}
          <Link href="/settings" className="text-primary underline">Back to settings</Link>
        </p>
        {query.isError && <SectionError message={`Couldn't load the reference: ${query.error.message}`} onRetry={() => query.refetch()} />}
        {query.isLoading && <p className="text-xs text-muted-foreground">Loading…</p>}
        {routes.map((r) => {
          const curl = curlExample(apiBase, r, org)
          return (
            <section key={`${r.method} ${r.path}`} className="card">
              <div className="px-4 py-3 border-b border-border flex flex-wrap items-center gap-2">
                <span className="stat-chip font-mono">{r.method}</span>
                <code className="font-mono text-xs">{r.path}</code>
                <span className="stat-chip ml-auto">scope: {r.scope}</span>
              </div>
              <div className="px-4 py-3 space-y-2 text-xs">
                <p className="font-medium text-foreground">{r.summary}</p>
                <p className="text-muted-foreground">{r.description}</p>
                <div className="flex items-start gap-2">
                  <pre className="flex-1 overflow-x-auto rounded border border-border bg-elevated p-2 font-mono">{curl}</pre>
                  <CopyButton value={curl} ariaLabel={`Copy the curl example for ${r.summary}`} />
                </div>
              </div>
            </section>
          )
        })}
      </div>
    </>
  )
}
