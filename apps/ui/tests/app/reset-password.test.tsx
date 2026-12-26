import { describe, expect, it, vi, beforeEach } from "vitest"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import ResetPasswordPage from "@/app/reset-password/page"

const mockResetPassword = vi.fn()
const mockMe = vi.fn()
const mockClearLocalSession = vi.fn()

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams("token=test-reset-token"),
}))

vi.mock("@/lib/api/client", () => ({
  api: {
    auth: {
      resetPassword: (...args: unknown[]) => mockResetPassword(...args),
      me: () => mockMe(),
    },
  },
}))

vi.mock("@/lib/auth-context", () => ({
  _TOKEN_KEY: "clevis_token",
  useOptionalAuth: () => ({
    user: { id: 1, email: "user@example.com", name: "User", is_workspace_admin: false },
    clearLocalSession: mockClearLocalSession,
  }),
}))

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <ResetPasswordPage />
    </QueryClientProvider>,
  )
}

describe("ResetPasswordPage", () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockResetPassword.mockResolvedValue({ ok: true })
  })

  it("clears the local session when /auth/me returns 401 after success", async () => {
    mockMe.mockRejectedValue(Object.assign(new Error("Unauthorized"), { status: 401 }))

    renderPage()
    fireEvent.change(screen.getByPlaceholderText("At least 12 characters"), {
      target: { value: "new-strong-password-123" },
    })
    fireEvent.change(screen.getByPlaceholderText("Repeat password"), {
      target: { value: "new-strong-password-123" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Set new password" }))

    expect(await screen.findByText(/Your password is changed/i)).toBeInTheDocument()
    await waitFor(() => {
      expect(mockMe).toHaveBeenCalledTimes(1)
      expect(mockClearLocalSession).toHaveBeenCalledTimes(1)
    })
    expect(screen.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/login")
  })

  it("keeps the local session when /auth/me succeeds (different account)", async () => {
    mockMe.mockResolvedValue({ id: 2, email: "other@example.com" })

    renderPage()
    fireEvent.change(screen.getByPlaceholderText("At least 12 characters"), {
      target: { value: "new-strong-password-123" },
    })
    fireEvent.change(screen.getByPlaceholderText("Repeat password"), {
      target: { value: "new-strong-password-123" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Set new password" }))

    expect(await screen.findByText(/Your password is changed/i)).toBeInTheDocument()
    await waitFor(() => {
      expect(mockMe).toHaveBeenCalledTimes(1)
    })
    expect(mockClearLocalSession).not.toHaveBeenCalled()
  })
})
