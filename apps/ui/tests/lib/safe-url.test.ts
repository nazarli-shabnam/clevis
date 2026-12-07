import { describe, expect, it } from "vitest"

import { isHttpUrl } from "@/lib/safe-url"

describe("isHttpUrl", () => {
  it("accepts absolute http and https URLs", () => {
    expect(isHttpUrl("https://github.com/login/oauth/authorize?state=s")).toBe(true)
    expect(isHttpUrl("http://ghe.internal/settings/apps/new")).toBe(true)
  })

  it("rejects other schemes, relative paths and non-strings", () => {
    for (const bad of ["javascript:alert(1)", "data:text/html,x", "/settings", "not a url", "", null, undefined, 42]) {
      expect(isHttpUrl(bad)).toBe(false)
    }
  })
})
