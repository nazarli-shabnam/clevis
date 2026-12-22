import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { ConfirmDialog } from "@/components/ui/confirm-dialog"

afterEach(cleanup)

function open(props: Partial<React.ComponentProps<typeof ConfirmDialog>> = {}) {
  const onConfirm = vi.fn()
  const onOpenChange = vi.fn()
  render(
    <ConfirmDialog open onOpenChange={onOpenChange} title="Delete it?" description="Gone for good." confirmLabel="Delete" onConfirm={onConfirm} {...props} />,
  )
  return { onConfirm, onOpenChange }
}

describe("ConfirmDialog typed confirmation (#2054)", () => {
  it("asks for nothing typed unless typeToConfirm is given", () => {
    const { onConfirm } = open()
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Delete" }))
    expect(onConfirm).toHaveBeenCalledTimes(1)
  })

  it("keeps Delete off until the exact text is typed, ignoring case and surrounding spaces", () => {
    const { onConfirm } = open({ typeToConfirm: "me@acme.test" })
    const button = screen.getByRole("button", { name: "Delete" })
    expect(button).toBeDisabled()
    fireEvent.click(button)
    expect(onConfirm).not.toHaveBeenCalled()

    const box = screen.getByLabelText(/Type me@acme.test to confirm/)
    fireEvent.change(box, { target: { value: "me@acme" } })
    expect(button).toBeDisabled()
    fireEvent.change(box, { target: { value: "  ME@acme.test " } })
    expect(button).toBeEnabled()
    fireEvent.click(button)
    expect(onConfirm).toHaveBeenCalledTimes(1)
  })

  it("can never be satisfied by an empty box, even when the expected text is empty or blank", () => {
    open({ typeToConfirm: "   " })
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled()
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "   " } })
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled()
  })

  it("Escape cancels, and the typed text is gone when the dialog opens again", async () => {
    const { onOpenChange, onConfirm } = open({ typeToConfirm: "acme" })
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "acme" } })
    fireEvent.keyDown(screen.getByRole("alertdialog"), { key: "Escape" })
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false, expect.anything()))
    expect(onConfirm).not.toHaveBeenCalled()

    cleanup()
    open({ typeToConfirm: "acme" })
    expect(screen.getByRole("textbox")).toHaveValue("")
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled()
  })
})
