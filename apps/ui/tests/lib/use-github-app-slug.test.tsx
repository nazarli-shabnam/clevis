import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { renderHook, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { useGithubAppSlug } from "@/lib/use-github-app-slug"

const setupRequired = vi.fn()
vi.mock("@/lib/api/client", () => ({ api: { auth: { setupRequired: () => setupRequired() } } }))

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
)

describe("useGithubAppSlug", () => {
  afterEach(() => vi.unstubAllEnvs())

  it("offers no slug, not even the build-time one, once GitHub rejected the App", async () => {
    vi.stubEnv("NEXT_PUBLIC_GITHUB_APP_SLUG", "stale-app")
    setupRequired.mockResolvedValue({ github_app_configured: true, github_app_slug: null, github_app_rejected: true })
    const { result } = renderHook(() => useGithubAppSlug(), { wrapper })
    await waitFor(() => expect(result.current.rejected).toBe(true))
    expect(result.current.slug).toBeNull()
  })

  it("asks again while the API is still checking the App with GitHub", async () => {
    setupRequired
      .mockResolvedValueOnce({ github_app_configured: true, github_app_slug: "old-app", github_app_checking: true })
      .mockResolvedValue({ github_app_configured: true, github_app_slug: null, github_app_rejected: true })
    const { result } = renderHook(() => useGithubAppSlug(), { wrapper })
    await waitFor(() => expect(result.current.rejected).toBe(true), { timeout: 5_000 })
  }, 10_000)
})
