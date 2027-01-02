import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const statusMock = vi.fn()
const setupMock = vi.fn()
const enableMock = vi.fn()
const disableMock = vi.fn()
const setSessionMock = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: {
    auth: {
      mfaStatus: (...a: unknown[]) => statusMock(...a),
      mfaSetup: (...a: unknown[]) => setupMock(...a),
      mfaEnable: (...a: unknown[]) => enableMock(...a),
      mfaDisable: (...a: unknown[]) => disableMock(...a),
    },
  },
}))

vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ setSession: (...a: unknown[]) => setSessionMock(...a) }) }))

import { MfaCard } from "@/components/mfa-card"

function renderCard(qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })) {
  return render(
    <QueryClientProvider client={qc}>
      <MfaCard />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  ;[statusMock, setupMock, enableMock, disableMock, setSessionMock].forEach((m) => m.mockReset())
})
afterEach(cleanup)

describe("MfaCard (#1509)", () => {
  it("enrols: password, then the key and a code, then shows the recovery codes once", async () => {
    statusMock.mockResolvedValueOnce({ enabled: false, recovery_codes_remaining: 0 })
    statusMock.mockResolvedValue({ enabled: true, recovery_codes_remaining: 10 })
    setupMock.mockResolvedValue({ secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/Clevis%3Aa%40b.c?secret=JBSWY3DPEHPK3PXP" })
    enableMock.mockResolvedValue({ recovery_codes: ["aaaaa-bbbbb", "ccccc-ddddd"], access_token: "fresh", user: { id: 1, email: "a@b.c" } })
    renderCard()

    fireEvent.change(await screen.findByLabelText("Password"), { target: { value: "pw-123456789" } })
    fireEvent.click(screen.getByRole("button", { name: "Set up" }))
    expect(await screen.findByLabelText("Setup key")).toHaveTextContent("JBSWY3DPEHPK3PXP")
    expect(setupMock).toHaveBeenCalledWith("pw-123456789")

    fireEvent.change(screen.getByLabelText("Authentication code"), { target: { value: "123456" } })
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }))

    expect(await screen.findByText("aaaaa-bbbbb")).toBeInTheDocument()
    const leaving = new Event("beforeunload", { cancelable: true })
    window.dispatchEvent(leaving)
    expect(leaving.defaultPrevented).toBe(true)
    expect(enableMock).toHaveBeenCalledWith("123456")
    expect(setSessionMock).toHaveBeenCalledWith("fresh", { id: 1, email: "a@b.c" }) // the old token was ended
    fireEvent.click(screen.getByRole("button", { name: "I saved them" }))
    expect(screen.queryByText("aaaaa-bbbbb")).toBeNull()
    const leavingAfterSave = new Event("beforeunload", { cancelable: true })
    window.dispatchEvent(leavingAfterSave)
    expect(leavingAfterSave.defaultPrevented).toBe(false)
    expect(await screen.findByText(/10 recovery codes left/)).toBeInTheDocument()
  })

  it("shows a wrong password or code without leaving the step", async () => {
    statusMock.mockResolvedValue({ enabled: false, recovery_codes_remaining: 0 })
    setupMock.mockRejectedValue(new Error("Current password is incorrect"))
    renderCard()

    fireEvent.change(await screen.findByLabelText("Password"), { target: { value: "bad" } })
    fireEvent.click(screen.getByRole("button", { name: "Set up" }))

    expect(await screen.findByRole("alert")).toHaveTextContent("Current password is incorrect")
  })

  it("refetches the session and sign-in activity lists after turning two-factor on (#2531)", async () => {
    statusMock.mockResolvedValueOnce({ enabled: false, recovery_codes_remaining: 0 })
    statusMock.mockResolvedValue({ enabled: true, recovery_codes_remaining: 10 })
    setupMock.mockResolvedValue({ secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/x" })
    enableMock.mockResolvedValue({ recovery_codes: ["aaaaa-bbbbb"], access_token: "fresh", user: { id: 1, email: "a@b.c" } })
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const invalidate = vi.spyOn(qc, "invalidateQueries")
    renderCard(qc)

    fireEvent.change(await screen.findByLabelText("Password"), { target: { value: "pw-123456789" } })
    fireEvent.click(screen.getByRole("button", { name: "Set up" }))
    fireEvent.change(await screen.findByLabelText("Authentication code"), { target: { value: "123456" } })
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }))

    // Enabling signed every other device out; the Sessions card must not keep listing them.
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["auth.sessions"] }))
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["auth.activity"] })
  })

  it("turns off with the password and a code", async () => {
    statusMock.mockResolvedValue({ enabled: true, recovery_codes_remaining: 1 })
    disableMock.mockResolvedValue({ ok: true })
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
    const invalidate = vi.spyOn(qc, "invalidateQueries")
    renderCard(qc)

    expect(await screen.findByText(/1 recovery code left/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }))
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pw-123456789" } })
    fireEvent.change(screen.getByLabelText("Authentication code"), { target: { value: "654321" } })
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }))

    await waitFor(() => expect(disableMock).toHaveBeenCalledWith("pw-123456789", "654321"))
    // Other forms read mfa_enabled off the profile.
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["auth", "me"] }))
  })

  it("shows a wrong confirmation code and lets the user cancel the enrolment", async () => {
    statusMock.mockResolvedValue({ enabled: false, recovery_codes_remaining: 0 })
    setupMock.mockResolvedValue({ secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/x" })
    enableMock.mockRejectedValue(new Error("Invalid authentication code"))
    renderCard()

    fireEvent.change(await screen.findByLabelText("Password"), { target: { value: "pw-123456789" } })
    fireEvent.click(screen.getByRole("button", { name: "Set up" }))
    fireEvent.change(await screen.findByLabelText("Authentication code"), { target: { value: "000000" } })
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid authentication code")

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }))
    expect(screen.queryByLabelText("Setup key")).toBeNull()
  })

  it("shows a wrong turn-off code and offers a retry when the status cannot be read", async () => {
    statusMock.mockResolvedValue({ enabled: true, recovery_codes_remaining: 3 })
    disableMock.mockRejectedValue(new Error("Invalid authentication code"))
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: "Turn off" }))
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pw-123456789" } })
    fireEvent.change(screen.getByLabelText("Authentication code"), { target: { value: "1" } })
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid authentication code")
    cleanup()

    statusMock.mockReset()
    statusMock.mockRejectedValueOnce(new Error("boom")).mockResolvedValueOnce({ enabled: false, recovery_codes_remaining: 0 })
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: /retry/i }))
    expect(await screen.findByLabelText("Password")).toBeInTheDocument()
  })
})
