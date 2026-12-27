import { describe, it, expect, vi, beforeEach } from "vitest"
import { render, screen, waitFor, act } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { EmailVerificationBanner } from "@/components/email-verification-banner"
import { GithubLinkField } from "@/components/github-link-field"
import { ME_QUERY_KEY } from "@/hooks/use-me"

const mockMe = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: {
    auth: {
      me: () => mockMe(),
      resendVerification: vi.fn(),
      unlinkGithub: vi.fn(),
      linkGithub: vi.fn(),
    },
  },
}))

vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({
    user: { id: "1", name: "Test User", email: "test@example.com" },
    setSession: vi.fn(),
  }),
}))

describe("useMe shared query", () => {
  beforeEach(() => {
    mockMe.mockReset()
  })

  it("refreshes both EmailVerificationBanner and GithubLinkField when ME_QUERY_KEY is invalidated", async () => {
    // 1. Initial server response: unverified email + old GitHub login
    mockMe.mockResolvedValue({
      email: "test@example.com",
      email_verified: false,
      github_login: "old-user",
      has_password: true,
    })

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    // 2. Mount both components under the SAME QueryClientProvider
    render(
      <QueryClientProvider client={queryClient}>
        <EmailVerificationBanner />
        <GithubLinkField />
      </QueryClientProvider>,
    )

    // 3. Confirm both show the initial data
    expect(await screen.findByText(/Verify your email to accept invitations/i)).toBeInTheDocument()
    expect(await screen.findByText("@old-user")).toBeInTheDocument()

    // 4. Change the mocked server response: verified email + new GitHub login
    mockMe.mockResolvedValue({
      email: "test@example.com",
      email_verified: true,
      github_login: "new-user",
      has_password: true,
    })

    // 5. Invalidate ME_QUERY_KEY once
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ME_QUERY_KEY })
    })

    // 6. Confirm BOTH components updated
    await waitFor(() => {
      expect(screen.queryByText(/Verify your email to accept invitations/i)).not.toBeInTheDocument()
      expect(screen.getByText("@new-user")).toBeInTheDocument()
    })
  })
})