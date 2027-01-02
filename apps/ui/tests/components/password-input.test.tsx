import { fireEvent, render, screen } from "@testing-library/react"
import { describe, expect, it } from "vitest"

import { PasswordInput } from "@/components/ui/password-input"

describe("PasswordInput", () => {
  it("toggles visibility with a labelled button that does not submit", () => {
    render(
      <form>
        <label htmlFor="password">Password</label>
        <PasswordInput id="password" autoComplete="current-password" defaultValue="secret" />
      </form>,
    )
    const input = screen.getByLabelText("Password")
    expect(input).toHaveAttribute("type", "password")
    const toggle = screen.getByRole("button", { name: "Show password" })
    expect(toggle).toHaveAttribute("type", "button")
    expect(toggle).toHaveAttribute("aria-pressed", "false")
    fireEvent.click(toggle)
    expect(input).toHaveAttribute("type", "text")
    expect(input).toHaveValue("secret")
    expect(screen.getByRole("button", { name: "Hide password" })).toHaveAttribute(
      "aria-pressed",
      "true",
    )
  })
})
