// @vitest-environment node
import { NextRequest } from "next/server"
import { afterEach, describe, expect, it, vi } from "vitest"

import { proxy } from "@/proxy"

const policy = () => proxy(new NextRequest("http://localhost:3000/")).headers.get("Content-Security-Policy")!
const directive = (csp: string, name: string) => csp.split("; ").find((d) => d.startsWith(`${name} `))!

afterEach(() => vi.unstubAllEnvs())

describe("content security policy", () => {
  it("runs only scripts with this request's nonce", () => {
    const first = directive(policy(), "script-src")
    expect(first).not.toContain("unsafe-inline")
    expect(first).toMatch(/'nonce-[A-Za-z0-9+/=]+' 'strict-dynamic'/)
    expect(directive(policy(), "script-src")).not.toBe(first)
  })

  it("allows the API origin, and nothing extra for a relative API base", () => {
    expect(directive(policy(), "connect-src")).toBe("connect-src 'self' http://localhost:8080")
    vi.stubEnv("NEXT_PUBLIC_API_BASE", "/api")
    expect(directive(policy(), "connect-src").trim()).toBe("connect-src 'self'")
  })
})
