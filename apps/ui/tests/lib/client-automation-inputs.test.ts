import { afterEach, expect, it, vi } from "vitest"

import { api } from "@/lib/api/client"

function stubFetch() {
  const fetchMock = vi.fn(() => Promise.resolve(new Response("{}", { status: 200 })))
  vi.stubGlobal("fetch", fetchMock)
  return fetchMock
}

afterEach(() => vi.unstubAllGlobals())

// The page tests mock the api module, so the request itself is pinned here (diff coverage needs it).
it("asks for a workflow's dispatch inputs at the ref, encoding the branch", async () => {
  const m = stubFetch()
  await api.automation.inputs("acme", "demo", 7, "feature/x")
  const [url, init] = m.mock.calls[0] as unknown as [string, RequestInit]
  expect(url.replace(/^https?:\/\/[^/]+/, "")).toBe("/me/repos/acme/demo/workflows/7/inputs?ref=feature%2Fx")
  expect(init.method ?? "GET").toBe("GET")
})
