import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const meMock = vi.fn()
const saveMock = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: { auth: { me: (...a: unknown[]) => meMock(...a), setNewDeviceNotice: (...a: unknown[]) => saveMock(...a) } },
}))

import { NewDeviceNoticeField } from "@/components/new-device-notice-field"

function renderField() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <NewDeviceNoticeField />
    </QueryClientProvider>,
  )
}

describe("NewDeviceNoticeField (#1405)", () => {
  beforeEach(() => {
    meMock.mockReset()
    saveMock.mockReset()
  })
  afterEach(cleanup)

  it("shows the current choice and saves a change", async () => {
    meMock.mockResolvedValue({ id: 1, notify_new_device: true })
    saveMock.mockResolvedValue({ notify_new_device: false })
    renderField()
    const box = await screen.findByRole("checkbox", { name: /Email me when a new device signs in/ })
    expect(box).toBeChecked()
    fireEvent.click(box)
    await waitFor(() => expect(saveMock).toHaveBeenCalledWith(false))
  })

  it("shows nothing when the server does not report the setting", async () => {
    meMock.mockResolvedValue({ id: 1 })
    renderField()
    await waitFor(() => expect(meMock).toHaveBeenCalled())
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument()
  })

  it("shows why saving failed", async () => {
    meMock.mockResolvedValue({ id: 1, notify_new_device: true })
    saveMock.mockRejectedValue(new Error("Couldn't save"))
    renderField()
    fireEvent.click(await screen.findByRole("checkbox"))
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't save")
  })
})
