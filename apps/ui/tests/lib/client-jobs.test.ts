import { afterEach, expect, it, vi } from "vitest"

import { api } from "@/lib/api/client"

afterEach(() => vi.unstubAllGlobals())

it("cancels, retries and lists paused syncs through the org's job routes (#1406)", async () => {
  const fetchMock = vi.fn(() => Promise.resolve(new Response("{}", { status: 200 })))
  vi.stubGlobal("fetch", fetchMock)
  await api.jobs.cancel("a b", 3)
  await api.jobs.retry("a b", 4)
  await api.jobs.syncStatus("a b")
  const calls = fetchMock.mock.calls as unknown as [string, RequestInit][]
  expect(calls.map(([url, init]) => [url.replace(/^https?:\/\/[^/]+/, ""), init.method ?? "GET"])).toEqual([
    ["/orgs/a%20b/jobs/3/cancel", "POST"],
    ["/orgs/a%20b/jobs/4/retry", "POST"],
    ["/orgs/a%20b/sync-status", "GET"],
  ])
})
