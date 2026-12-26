import { afterEach, expect, it, vi } from "vitest"

import { api } from "@/lib/api/client"

afterEach(() => vi.unstubAllGlobals())

it("posts a digest send to the org's digest/send route (#1409)", async () => {
  const fetchMock = vi.fn(() => Promise.resolve(new Response(JSON.stringify({ sent_to: [], failed: [] }), { status: 200 })))
  vi.stubGlobal("fetch", fetchMock)
  await api.orgs.sendDigestNow("a b")
  const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
  expect(url).toMatch(/\/orgs\/a%20b\/digest\/send$/)
  expect(init.method).toBe("POST")
})
