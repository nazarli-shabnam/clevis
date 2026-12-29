import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const meMock = vi.fn()
const linkMock = vi.fn()

const unlinkMock = vi.fn()
const setSessionMock = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: {
    auth: {
      me: (...a: unknown[]) => meMock(...a),
      linkGithub: (...a: unknown[]) => linkMock(...a),
      unlinkGithub: (...a: unknown[]) => unlinkMock(...a),
    },
  },
}))
vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ setSession: setSessionMock }) }))

import { GithubLinkField } from "@/components/github-link-field"

function renderField() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <GithubLinkField />
    </QueryClientProvider>,
  )
}

async function startLinking(password = "hunter2hunter2", code?: string) {
  fireEvent.click(await screen.findByRole("button", { name: /Link GitHub account/ }))
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: password } })
  if (code) fireEvent.change(screen.getByLabelText("Two-factor code"), { target: { value: code } })
  fireEvent.click(screen.getByRole("button", { name: "Continue to GitHub" }))
}

describe("GithubLinkField", () => {
  beforeEach(() => {
    meMock.mockReset()
    linkMock.mockReset()
    unlinkMock.mockReset()
    setSessionMock.mockReset()
    // jsdom throws on a real navigation; make href a plain writable property.
    Object.defineProperty(window, "location", { writable: true, value: { href: "" } })
  })
  afterEach(cleanup)

  it("shows the linked account and offers no link button", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: "octo", has_password: true })
    renderField()
    expect(await screen.findByText("@octo")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /^Link GitHub account/ })).not.toBeInTheDocument()
  })

  it("unlinks after the password is confirmed and starts the fresh session", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: "octo", has_password: true })
    unlinkMock.mockResolvedValue({ access_token: "new", user: { id: 1 }, pending_invitations: [] })
    renderField()
    fireEvent.click(await screen.findByRole("button", { name: "Unlink GitHub account" }))
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "hunter2hunter2" } })
    fireEvent.click(screen.getByRole("button", { name: "Unlink GitHub account" }))
    await waitFor(() => expect(unlinkMock).toHaveBeenCalledWith("hunter2hunter2"))
    await waitFor(() => expect(setSessionMock).toHaveBeenCalledWith("new", { id: 1 }, []))
  })

  it("closes the confirmation, forgetting the password and any refusal, when cancelled", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: "octo", has_password: true })
    unlinkMock.mockRejectedValue(new Error("Password is incorrect"))
    renderField()
    fireEvent.click(await screen.findByRole("button", { name: "Unlink GitHub account" }))
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "wrong-password" } })
    fireEvent.click(screen.getByRole("button", { name: "Unlink GitHub account" }))
    await screen.findByRole("alert")
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }))
    expect(screen.queryByLabelText("Password")).toBeNull()
    expect(screen.queryByRole("alert")).toBeNull()
    fireEvent.click(screen.getByRole("button", { name: "Unlink GitHub account" }))
    expect(screen.getByLabelText("Password")).toHaveValue("")
  })

  it("shows the API's reason when unlinking is refused", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: "octo", has_password: true })
    unlinkMock.mockRejectedValue(new Error("Password is incorrect"))
    renderField()
    fireEvent.click(await screen.findByRole("button", { name: "Unlink GitHub account" }))
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "wrong-password" } })
    fireEvent.click(screen.getByRole("button", { name: "Unlink GitHub account" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("Password is incorrect")
    expect(setSessionMock).not.toHaveBeenCalled()
  })

  it("asks a GitHub-only account to set a password before it can unlink", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: "octo", has_password: false })
    renderField()
    expect(await screen.findByText(/Set a password/)).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Unlink GitHub account" })).not.toBeInTheDocument()
  })

  it("starts linking and opens the GitHub URL the API returns", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: null })
    linkMock.mockResolvedValue({ url: "https://github.com/login/oauth/authorize?state=s" })
    renderField()
    await startLinking()
    await waitFor(() => expect(window.location.href).toBe("https://github.com/login/oauth/authorize?state=s"))
    expect(screen.getByRole("button", { name: /Opening GitHub/ })).toBeDisabled()
  })

  it("refuses to navigate to a URL that is not http(s) (#1690)", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: null })
    linkMock.mockResolvedValue({ url: "javascript:alert(1)" })
    renderField()
    await startLinking()
    expect(await screen.findByRole("alert")).toHaveTextContent("invalid GitHub address")
    expect(window.location.href).toBe("")
  })

  it("shows why linking could not start and lets the user retry", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: null })
    linkMock.mockRejectedValue(new Error("GitHub sign-in isn't set up on this server yet"))
    renderField()
    await startLinking()
    expect(await screen.findByRole("alert")).toHaveTextContent("isn't set up on this server")
    expect(screen.getByRole("button", { name: "Continue to GitHub" })).toBeEnabled()
  })

  it("sends the password and, with two-factor on, the code", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: null, mfa_enabled: true })
    linkMock.mockResolvedValue({ url: "https://github.com/login/oauth/authorize?state=s" })
    renderField()
    await startLinking("hunter2hunter2", " 123456 ")
    await waitFor(() => expect(linkMock).toHaveBeenCalledWith("hunter2hunter2", "123456"))
  })

  it("cannot be cancelled while a request that will redirect is pending", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: null })
    linkMock.mockReturnValue(new Promise(() => {}))
    renderField()
    await startLinking()
    await waitFor(() => expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled())
  })

  it("closes the link form and forgets the password when cancelled", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: null })
    renderField()
    fireEvent.click(await screen.findByRole("button", { name: /Link GitHub account/ }))
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "hunter2hunter2" } })
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }))
    fireEvent.click(screen.getByRole("button", { name: /Link GitHub account/ }))
    expect(screen.getByLabelText("Password")).toHaveValue("")
  })

  it("asks a password-less account to set a password first", async () => {
    meMock.mockResolvedValue({ id: 1, github_login: null, has_password: false })
    renderField()
    expect(await screen.findByText(/to be able to link GitHub/)).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /Link GitHub account/ })).not.toBeInTheDocument()
  })

  it("renders nothing until the profile is known, and nothing if it cannot be loaded", async () => {
    meMock.mockRejectedValue(new Error("down"))
    const { container } = renderField()
    await waitFor(() => expect(meMock).toHaveBeenCalled())
    expect(container).toBeEmptyDOMElement()
  })
})
