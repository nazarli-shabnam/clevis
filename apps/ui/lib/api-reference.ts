export interface TokenRoute {
  method: string
  path: string
  summary: string
  description: string
  scope: string
}

interface OpenApiDoc {
  paths: Record<string, Record<string, { summary?: string; description?: string; "x-required-scope"?: string }>>
}

/** The token-callable routes in an OpenAPI document, in path order. */
export function apiReferenceRoutes(doc: OpenApiDoc): TokenRoute[] {
  return Object.entries(doc.paths)
    .sort(([a], [b]) => a.localeCompare(b))
    .flatMap(([path, methods]) =>
      Object.entries(methods).map(([method, op]) => ({
        method: method.toUpperCase(),
        path,
        summary: op.summary ?? "",
        description: op.description ?? "",
        scope: op["x-required-scope"] ?? "read",
      })),
    )
}

/** A curl line for a route with the org filled in; the token is left as an environment variable. */
export function curlExample(apiBase: string, route: TokenRoute, org: string): string {
  const url = `${apiBase}${route.path.replace("{org_login}", encodeURIComponent(org))}`
  const method = route.method === "GET" ? "" : ` -X ${route.method}`
  return `curl -s${method} -H "Authorization: Bearer $CLEVIS_TOKEN" ${url}`
}
