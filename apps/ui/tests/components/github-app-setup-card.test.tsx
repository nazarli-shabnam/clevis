import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const statusMock = vi.fn()
const manifestMock = vi.fn()
const convertMock = vi.fn()
const confirmMock = vi.fn()
const installationsMock = vi.fn()
const replaceMock = vi.fn()
let search = new URLSearchParams()

vi.mock("@/lib/api/client", () => ({
  api: {
    githubApp: {
      status: (...a: unknown[]) => statusMock(...a),
      manifest: (...a: unknown[]) => manifestMock(...a),
      convert: (...a: unknown[]) => convertMock(...a),
      confirm: (...a: unknown[]) => confirmMock(...a),
      installations: (...a: unknown[]) => installationsMock(...a),
    },
  },
}))
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: replaceMock }),
  useSearchParams: () => search,
}))

import { GithubAppSetupCard } from "@/components/github-app-setup-card"
import GithubAppCallbackPage from "@/app/settings/github-app-callback/page"

const status = (over: Record<string, unknown> = {}) => ({
  source: "none",
  configured: false,
  app_id: null,
  slug: null,
  permissions: { metadata: "read", administration: "write" },
  read_only_permissions: { metadata: "read" },
  events: ["push", "member"],
  ...over,
})
const manifest = { post_url: "https://github.com/settings/apps/new?state=S", manifest: { name: "Clevis" }, state: "S" }

const callbackClient = new QueryClient()
function renderCallback() {
  return render(
    <QueryClientProvider client={callbackClient}>
      <GithubAppCallbackPage />
    </QueryClientProvider>,
  )
}

function renderCard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <GithubAppSetupCard />
    </QueryClientProvider>,
  )
}

let submitted: { action: string; manifest: string } | null = null

beforeEach(() => {
  ;[statusMock, manifestMock, convertMock, confirmMock, replaceMock, installationsMock].forEach((m) => m.mockReset())
  installationsMock.mockResolvedValue([])
  search = new URLSearchParams()
  submitted = null
  sessionStorage.clear()
  vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(function (this: HTMLFormElement) {
    submitted = { action: this.action, manifest: (this.elements.namedItem("manifest") as HTMLInputElement).value }
  })
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe("GithubAppSetupCard: permissions the App itself lacks", () => {
  it("lists them with a link to the org-owned App's permissions page", async () => {
    statusMock.mockResolvedValue(
      status({
        source: "database",
        configured: true,
        slug: "clevis-acme",
        app_missing_permissions: { issues: "write", workflows: "write" },
        app_owner_login: "acme",
        app_owner_type: "Organization",
      }),
    )
    renderCard()
    expect(await screen.findByText(/doesn.t request 2 permissions Clevis uses/i)).toBeInTheDocument()
    expect(screen.getByText("issues: write")).toBeInTheDocument()
    expect(screen.getByRole("link", { name: /open its permissions page/i })).toHaveAttribute(
      "href",
      expect.stringContaining("/organizations/acme/settings/apps/clevis-acme/permissions"),
    )
  })

  it("links a personally owned App through the user's own settings", async () => {
    statusMock.mockResolvedValue(
      status({
        source: "env",
        configured: true,
        slug: "clevis",
        app_missing_permissions: { issues: "write" },
        app_owner_login: "me",
        app_owner_type: "User",
      }),
    )
    renderCard()
    const link = await screen.findByRole("link", { name: /open its permissions page/i })
    expect(link.getAttribute("href")).toMatch(/\/settings\/apps\/clevis\/permissions$/)
    expect(link.getAttribute("href")).not.toContain("/organizations/")
  })

  it("shows no warning when nothing is missing, and a quiet note when GitHub couldn't be asked", async () => {
    statusMock.mockResolvedValue(status({ configured: true, app_missing_permissions: {} }))
    const { unmount } = renderCard()
    await screen.findByText("No GitHub App is set up yet.")
    expect(screen.queryByText(/doesn.t request/i)).not.toBeInTheDocument()
    unmount()

    statusMock.mockResolvedValue(status({ configured: true, app_check_error: "Could not read the App's permissions from GitHub." }))
    renderCard()
    expect(await screen.findByText(/could not read the app.s permissions/i)).toBeInTheDocument()
  })
})

describe("GithubAppSetupCard", () => {
  it("creates the App by posting the manifest to GitHub", async () => {
    statusMock.mockResolvedValue(status())
    manifestMock.mockResolvedValue(manifest)
    renderCard()

    expect(await screen.findByText("No GitHub App is set up yet.")).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText("Organization to own the App"), { target: { value: " acme " } })
    fireEvent.click(screen.getByRole("button", { name: "Create GitHub App" }))

    await waitFor(() => expect(submitted).not.toBeNull())
    expect(manifestMock).toHaveBeenCalledWith({
      ui_origin: window.location.origin, organization: "acme", read_only: false, replace: false,
    })
    expect(submitted).toEqual({ action: manifest.post_url, manifest: JSON.stringify(manifest.manifest) })
  })

  it("does not post the manifest to a URL that is not http(s) (#1690)", async () => {
    statusMock.mockResolvedValue(status())
    manifestMock.mockResolvedValue({ ...manifest, post_url: "javascript:alert(1)" })
    renderCard()

    await screen.findByText("No GitHub App is set up yet.")
    fireEvent.click(screen.getByRole("button", { name: "Create GitHub App" }))

    expect(await screen.findByText(/invalid GitHub address/)).toBeInTheDocument()
    expect(submitted).toBeNull()
  })

  it("offers a read-only choice", async () => {
    statusMock.mockResolvedValue(status())
    manifestMock.mockResolvedValue(manifest)
    renderCard()

    await screen.findByText("No GitHub App is set up yet.")
    fireEvent.click(screen.getByRole("checkbox", { name: /read-only/i }))
    fireEvent.click(screen.getByRole("button", { name: "Create GitHub App" }))

    await waitFor(() => expect(manifestMock).toHaveBeenCalledWith(expect.objectContaining({ read_only: true })))
  })

  it("explains an environment-configured App and offers no creation", async () => {
    statusMock.mockResolvedValue(status({ source: "env", configured: true, slug: "clevis-acme" }))
    renderCard()

    expect(await screen.findByText(/Configured through environment variables/)).toBeInTheDocument()
    expect(screen.getByText("clevis-acme")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Create GitHub App" })).not.toBeInTheDocument()
    expect(screen.getByText("administration: write")).toBeInTheDocument() // the by-hand list
    expect(screen.getByText(/Subscribe to events: push, member\./)).toBeInTheDocument()
  })

  it("needs an explicit confirmation to replace an App created here", async () => {
    statusMock.mockResolvedValue(status({ source: "database", configured: true, slug: "clevis-acme" }))
    manifestMock.mockResolvedValue(manifest)
    renderCard()

    const create = await screen.findByRole("button", { name: "Create GitHub App" })
    expect(create).toBeDisabled()
    fireEvent.click(screen.getByRole("checkbox", { name: /replace the existing app/i }))
    expect(create).toBeEnabled()
    fireEvent.click(create)

    await waitFor(() => expect(manifestMock).toHaveBeenCalledWith(expect.objectContaining({ replace: true })))
  })

  it("shows the API's refusal", async () => {
    statusMock.mockResolvedValue(status())
    manifestMock.mockRejectedValue(new Error("This UI address is not listed in CORS_ORIGINS"))
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Create GitHub App" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("not listed in CORS_ORIGINS")
    expect(submitted).toBeNull()
  })

  it("shows a load error with a retry", async () => {
    statusMock.mockRejectedValueOnce(new Error("nope")).mockResolvedValue(status())
    renderCard()

    expect(await screen.findByText("nope")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: /retry/i }))
    expect(await screen.findByText("No GitHub App is set up yet.")).toBeInTheDocument()
  })

  it("falls back to a generic message when the load error has no message", async () => {
    statusMock.mockRejectedValue("boom")
    renderCard()
    expect(await screen.findByText("Couldn't load the GitHub App status.")).toBeInTheDocument()
  })

  it("falls back to a generic message when starting fails without a message", async () => {
    statusMock.mockResolvedValue(status())
    manifestMock.mockRejectedValue("boom")
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: "Create GitHub App" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't start the GitHub App setup.")
  })

  it("states under the organization field that a private App is installed only by its owner (#2288)", async () => {
    statusMock.mockResolvedValue(status())
    renderCard()

    // The manifest makes the App private, so leaving the field empty rules organizations out.
    expect(await screen.findByText(/no organization could install it/)).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText("Organization to own the App"), { target: { value: "acme" } })
    expect(screen.getByText(/only this organization install it/)).toBeInTheDocument()
    expect(screen.queryByText(/no organization could install it/)).not.toBeInTheDocument()
  })
})

describe("GithubAppCallbackPage", () => {
  const pendingApp = { slug: "clevis-acme", name: "Clevis Acme", owner_login: "acme", pending: "sealed" }

  it("still finishes the setup when the browser blocks storage", async () => {
    const denied = () => {
      throw new Error("denied")
    }
    vi.spyOn(window, "sessionStorage", "get").mockImplementation(denied)
    search = new URLSearchParams({ code: "c", state: "S" })
    convertMock.mockResolvedValue(pendingApp)
    confirmMock.mockResolvedValue({ slug: "clevis-acme", app_id: "4242" })
    renderCallback()

    fireEvent.click(await screen.findByRole("button", { name: "Use this App" }))
    expect(await screen.findByText(/Clevis is using it now/)).toBeInTheDocument()
  })

  it("keeps the pending App across a reload, without exchanging the used code again", async () => {
    search = new URLSearchParams({ code: "c", state: "S" })
    convertMock.mockResolvedValue(pendingApp)
    renderCallback()
    expect(await screen.findByText("Clevis Acme")).toBeInTheDocument()

    cleanup()
    renderCallback()
    expect(await screen.findByText("Clevis Acme")).toBeInTheDocument()
    expect(convertMock).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }))
    expect(sessionStorage.length).toBe(0)
  })

  it("exchanges the code once and stores the App only after the admin confirms it", async () => {
    search = new URLSearchParams({ code: "abc", state: "S" })
    convertMock.mockResolvedValue(pendingApp)
    confirmMock.mockResolvedValue({ slug: "clevis-acme", app_id: "4242" })
    renderCallback()

    expect(await screen.findByText("Clevis Acme")).toBeInTheDocument()
    expect(screen.getByText("acme")).toBeInTheDocument()
    expect(confirmMock).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole("button", { name: "Use this App" }))
    expect(await screen.findByText("clevis-acme")).toBeInTheDocument()
    expect(confirmMock).toHaveBeenCalledWith("sealed")
    expect(convertMock).toHaveBeenCalledTimes(1)
    expect(convertMock).toHaveBeenCalledWith({ code: "abc", state: "S" })
    fireEvent.click(screen.getByRole("button", { name: "Back to Settings" }))
    expect(replaceMock).toHaveBeenCalledWith("/settings")
  })

  it("does not promise an organization install for an App owned by a personal account (#2288)", async () => {
    search = new URLSearchParams({ code: "abc", state: "S" })
    convertMock.mockResolvedValue({ ...pendingApp, slug: "clevis-octocat", owner_login: "octocat", owner_type: "User" })
    confirmMock.mockResolvedValue({ slug: "clevis-octocat", app_id: "4242" })
    render(<GithubAppCallbackPage />)

    fireEvent.click(await screen.findByRole("button", { name: "Use this App" }))

    expect(await screen.findByText(/install it on your personal account/)).toBeInTheDocument()
    expect(screen.getByText(/an organization cannot install it/)).toBeInTheDocument()
    expect(screen.getByRole("link", { name: /make it public on its Advanced page/ })).toHaveAttribute(
      "href",
      "https://github.com/settings/apps/clevis-octocat/advanced",
    )
  })

  it("sends an organization-owned App to installation on that organization", async () => {
    search = new URLSearchParams({ code: "abc", state: "S" })
    convertMock.mockResolvedValue({ ...pendingApp, owner_type: "Organization" })
    confirmMock.mockResolvedValue({ slug: "clevis-acme", app_id: "4242" })
    render(<GithubAppCallbackPage />)

    fireEvent.click(await screen.findByRole("button", { name: "Use this App" }))

    const next = await screen.findByText(/Next, install it on/)
    expect(next).toHaveTextContent("Next, install it on acme from Settings.")
    expect(screen.queryByText(/personal account/)).not.toBeInTheDocument()
    expect(screen.queryByRole("link", { name: /make it public/ })).not.toBeInTheDocument()
  })

  it("stores nothing when the admin cancels, and reports a failed confirm", async () => {
    search = new URLSearchParams({ code: "abc", state: "S" })
    convertMock.mockResolvedValue({ ...pendingApp, name: null, owner_login: null })
    confirmMock.mockRejectedValue(new Error("This setup has expired or is invalid."))
    renderCallback()

    expect(await screen.findByText("an unknown account")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }))
    expect(replaceMock).toHaveBeenCalledWith("/settings")
    expect(confirmMock).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole("button", { name: "Use this App" }))
    expect(await screen.findByText("This setup has expired or is invalid.")).toBeInTheDocument()
  })

  it("explains a missing code without calling the API", async () => {
    renderCallback()
    expect(await screen.findByText(/didn't send a setup code/)).toBeInTheDocument()
    expect(convertMock).not.toHaveBeenCalled()
  })

  it("shows the API's reason when the exchange fails", async () => {
    search = new URLSearchParams({ code: "abc", state: "S" })
    convertMock.mockRejectedValue(new Error("GitHub refused the setup code"))
    renderCallback()
    expect(await screen.findByText("GitHub refused the setup code")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Back to Settings" }))
    expect(replaceMock).toHaveBeenCalledWith("/settings")
  })

  it("falls back to a generic message for an error without a message", async () => {
    search = new URLSearchParams({ code: "abc", state: "S" })
    convertMock.mockRejectedValue("boom")
    renderCallback()
    expect(await screen.findByText("Couldn't finish creating the GitHub App.")).toBeInTheDocument()
  })

  it("lists the App's installations and says what is wrong with each one that is not healthy (#1512)", async () => {
    statusMock.mockResolvedValue(status({ source: "database", configured: true, slug: "clevis-acme", app_missing_permissions: {} }))
    installationsMock.mockResolvedValue([
      { installation_id: 2, account_login: "paused-org", account_type: "Organization", state: "suspended", suspended_at: "2026-12-01T00:00:00Z" },
      { installation_id: 4, account_login: "deleted-org", account_type: "Organization", state: "gone_on_github", suspended_at: null },
      { installation_id: 1, account_login: "ok-org", account_type: "Organization", state: "ok", suspended_at: null },
    ])
    renderCard()

    expect(await screen.findByText("paused-org")).toBeInTheDocument()
    expect(screen.getByText(/Suspended by GitHub/)).toBeInTheDocument()
    expect(screen.getByText(/no longer on GitHub/)).toBeInTheDocument()
    expect(screen.getByText("Connected")).toBeInTheDocument()
  })

  it("names an installation by its id when GitHub gave no account login", async () => {
    statusMock.mockResolvedValue(status({ source: "database", configured: true, slug: "clevis-acme", app_missing_permissions: {} }))
    installationsMock.mockResolvedValue([
      { installation_id: 9, account_login: "", account_type: "Organization", state: "ok", suspended_at: null },
    ])
    renderCard()

    expect(await screen.findByText("#9")).toBeInTheDocument()
  })

  it("does not ask GitHub for installations before an App is configured", async () => {
    statusMock.mockResolvedValue(status())
    renderCard()
    await screen.findByText("No GitHub App is set up yet.")
    expect(installationsMock).not.toHaveBeenCalled()
  })
})
