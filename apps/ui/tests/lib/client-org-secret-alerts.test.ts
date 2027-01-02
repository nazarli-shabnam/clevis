import { afterEach, expect, it, vi } from "vitest"

import { api } from "@/lib/api/client"

function stubFetch() {
  const fetchMock = vi.fn(() => Promise.resolve(new Response("{}", { status: 200 })))
  vi.stubGlobal("fetch", fetchMock)
  return fetchMock
}
const urlOf = (m: ReturnType<typeof stubFetch>) => (m.mock.calls[0] as unknown as [string, RequestInit])[0].replace(/^https?:\/\/[^/]+/, "")

afterEach(() => vi.unstubAllGlobals())

// The card tests mock the api module, so the request itself is pinned here (diff coverage needs it).
it("requests the org's open secret alerts with the page it asks for", async () => {
  const m = stubFetch()
  await api.security.orgSecretAlerts("acme", 25, 50)
  expect(urlOf(m)).toBe("/orgs/acme/security/secret-alerts?limit=25&offset=50")
  expect(((m.mock.calls[0] as unknown as [string, RequestInit])[1].method ?? "GET")).toBe("GET")
})

it("starts at the first page by default", async () => {
  const m = stubFetch()
  await api.security.orgSecretAlerts("acme")
  expect(urlOf(m)).toBe("/orgs/acme/security/secret-alerts?limit=50&offset=0")
})
