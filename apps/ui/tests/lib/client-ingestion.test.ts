import { afterEach, describe, expect, it, vi } from "vitest"

import { api } from "@/lib/api/client"

afterEach(() => vi.unstubAllGlobals())

describe("dropped webhook deliveries (#1415)", () => {
  it("lists the dropped ones and posts a reprocess", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response("[]", { status: 200 })))
    vi.stubGlobal("fetch", fetchMock)
    await api.droppedDeliveries("a b")
    await api.reprocessDelivery("a b", 7)
    const calls = fetchMock.mock.calls as unknown as [string, RequestInit][]
    expect(calls[0][0]).toMatch(/\/orgs\/a%20b\/webhook-deliveries\/dropped$/)
    expect(calls[1][0]).toMatch(/\/orgs\/a%20b\/webhook-deliveries\/7\/reprocess$/)
    expect(calls[1][1].method).toBe("POST")
  })
})
