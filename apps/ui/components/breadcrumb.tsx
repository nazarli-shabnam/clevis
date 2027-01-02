"use client"

import { usePathname } from "next/navigation"

const ROUTE_LABELS: Record<string, string> = {
  "/":              "overview",
  "/activity":      "activity",
  "/repos":         "repositories",
  "/security":      "health & security",
  "/automation":    "automation",
  "/pulls":         "pull requests",
  "/releases":      "releases",
  "/audit":         "audit log",
  "/notifications": "notifications",
  "/caches":        "actions cache",
  "/settings":      "settings",
  "/my":            "my work",
}

function segmentsFrom(pathname: string): string[] {
  // /repos/acme~api/cache → ["repositories", "acme/api", "cache"]
  const parts = pathname.split("/").filter(Boolean)
  if (parts.length === 0) return ["overview"]

  const exact = ROUTE_LABELS[pathname]
  if (exact) return [exact]

  return parts.map((part, i) => {
    const prefix = "/" + parts.slice(0, i + 1).join("/")
    return ROUTE_LABELS[prefix] ?? part.replace("~", "/")
  })
}

export function Breadcrumb() {
  const pathname = usePathname()
  const segments = segmentsFrom(pathname)

  return (
    <nav aria-label="breadcrumb" className="min-w-0">
      <ol className="flex min-w-0 items-center gap-1.5 text-[0.75rem] text-muted-foreground">
        <li className="shrink-0 text-subtle-foreground">clevis</li>
        {segments.map((seg, i) => (
          <li key={i} className="flex min-w-0 items-center gap-1.5">
            <span className="shrink-0 text-subtle-foreground opacity-40">/</span>
            <span
              className={`truncate ${i === segments.length - 1 ? "text-foreground" : "text-subtle-foreground"}`}
              title={seg}
            >
              {seg}
            </span>
          </li>
        ))}
      </ol>
    </nav>
  )
}
