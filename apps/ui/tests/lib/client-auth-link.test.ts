import { afterEach, expect, it, vi } from "vitest"

import { api } from "@/lib/api/client"

afterEach(() => vi.unstubAllGlobals())

it("unlinks GitHub with the password and asks for a password-setup email (#1403)", async () => {
  const fetchMock = vi.fn(() => Promise.resolve(new Response("{}", { status: 200 })))
  vi.stubGlobal("fetch", fetchMock)
  await api.auth.unlinkGithub("pw")
  await api.auth.requestPasswordSetup()
  const calls = fetchMock.mock.calls as unknown as [string, RequestInit][]
  expect(calls.map(([url, init]) => [url.replace(/^https?:\/\/[^/]+/, ""), init.method, init.body])).toEqual([
    ["/auth/github/unlink", "POST", JSON.stringify({ password: "pw" })],
    ["/auth/me/password-setup", "POST", "{}"],
  ])
})
