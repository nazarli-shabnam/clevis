import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

let mockPathname = "/"

vi.mock("next/navigation", () => ({
  usePathname: () => mockPathname,
}))

// The real sidebar fires authenticated requests on mount; stub it (and the breadcrumb) so the test
// only observes whether ShellRouter decided to render the shell.
vi.mock("@/components/app-sidebar", () => ({ AppSidebar: () => <nav data-testid="sidebar" /> }))
vi.mock("@/components/breadcrumb", () => ({ Breadcrumb: () => <span data-testid="breadcrumb" /> }))
// The bell needs the query client and scope; its own test covers it.
vi.mock("@/components/notification-bell", () => ({ NotificationBell: () => <button data-testid="bell" /> }))
// It binds shortcuts through the router; its own test covers it.
vi.mock("@/components/keyboard-shortcuts", () => ({ KeyboardShortcuts: () => null }))
// The palette needs the router, auth and query client; its own test covers it.
vi.mock("@/components/command-palette", () => ({ CommandPalette: () => <button data-testid="palette" /> }))
// The banner needs the query client and auth; its own test covers it.
vi.mock("@/components/email-verification-banner", () => ({ EmailVerificationBanner: () => <div data-testid="verify-banner" /> }))

// It needs the query client; its own test covers it.
vi.mock("@/components/running-jobs-banner", () => ({ RunningJobsBanner: () => null }))

// It reads the membership list; its own test covers it.
vi.mock("@/components/non-member-notice", () => ({ NonMemberNotice: () => null }))

// It needs the query client; its own test covers it.
vi.mock("@/components/app-suspended-banner", () => ({ AppSuspendedBanner: () => null }))

// It reads ?org= and the membership list; its own test covers it.
vi.mock("@/components/scope-deep-link", () => ({ ScopeDeepLink: () => null }))

import { ShellRouter } from "@/components/shell-router"
import { isPublicRoute } from "@/lib/public-routes"

function renderAt(pathname: string) {
  mockPathname = pathname
  return render(
    <ShellRouter>
      <p>page content</p>
    </ShellRouter>,
  )
}

beforeEach(() => {
  // SidebarProvider reads the viewport via matchMedia, which jsdom doesn't implement.
  vi.stubGlobal(
    "matchMedia",
    vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe("ShellRouter", () => {
  it.each(["/login", "/setup", "/register", "/verify-email", "/invite/abc123"])(
    "renders %s without the app shell, so no authenticated sidebar requests fire",
    (path) => {
      expect(isPublicRoute(path)).toBe(true)
      renderAt(path)

      expect(screen.getByText("page content")).toBeInTheDocument()
      expect(screen.queryByTestId("sidebar")).not.toBeInTheDocument()
      expect(screen.queryByTestId("bell")).not.toBeInTheDocument()
      // Signed-out pages must not get the palette (it queries authenticated endpoints).
      expect(screen.queryByTestId("palette")).not.toBeInTheDocument()
      // The shell's <main> is skipped too: public pages must bring their own landmark.
      expect(screen.queryByRole("main")).not.toBeInTheDocument()
    },
  )

  it.each(["/", "/repos", "/settings", "/invitations", "/invite"])(
    "wraps %s in the shell with a single main landmark",
    (path) => {
      expect(isPublicRoute(path)).toBe(false)
      renderAt(path)

      expect(screen.getByTestId("sidebar")).toBeInTheDocument()
      expect(screen.getByTestId("bell")).toBeInTheDocument()
      expect(screen.getByTestId("palette")).toBeInTheDocument()
      expect(screen.getAllByRole("main")).toHaveLength(1)
      expect(screen.getByRole("main")).toHaveTextContent("page content")
    },
  )

  it("lets wide page content shrink inside the shell so it scrolls in its own card (#2400)", () => {
    renderAt("/settings/org/acme/activity")

    expect(screen.getByRole("main")).toHaveClass("min-w-0")
  })

  it("lets the breadcrumb group shrink while the header controls keep their width (#2400)", () => {
    renderAt("/settings/org/acme/activity")

    expect(screen.getByTestId("breadcrumb").parentElement).toHaveClass("min-w-0")
    expect(screen.getByTestId("bell").parentElement).toHaveClass("shrink-0")
  })
})

describe("AuthGuard + ShellRouter wiring", () => {
  it.each(["/verify-email", "/invite/abc123"])("lets a signed-out visitor reach %s without a redirect or the shell", async (path) => {
    vi.resetModules()
    const replace = vi.fn()
    vi.doMock("next/navigation", () => ({ usePathname: () => path, useRouter: () => ({ replace }) }))
    vi.doMock("@/lib/auth-context", () => ({
      useAuth: () => ({ user: null, isLoading: false, logout: vi.fn(), authUnconfirmed: false, pendingInvitations: [], dismissPendingInvitations: vi.fn() }),
    }))
    const { AuthGuard } = await import("@/components/auth-guard")
    const { ShellRouter: Router } = await import("@/components/shell-router")

    render(
      <AuthGuard>
        <Router>
          <p>page content</p>
        </Router>
      </AuthGuard>,
    )

    expect(screen.getByText("page content")).toBeInTheDocument()
    expect(screen.queryByTestId("sidebar")).not.toBeInTheDocument()
    expect(replace).not.toHaveBeenCalled()
    vi.doUnmock("@/lib/auth-context")
  })
})
