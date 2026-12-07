import { describe, expect, it } from "vitest"

import ForgotLayout, { metadata as forgot } from "@/app/forgot-password/layout"
import ResetLayout, { metadata as reset } from "@/app/reset-password/layout"
import NotificationsLayout, { metadata as notifications } from "@/app/notifications/layout"
import CachesLayout, { metadata as caches } from "@/app/caches/layout"
import ConfirmEmailChangeLayout, { metadata as confirmEmailChange } from "@/app/confirm-email-change/layout"

describe("auth page layouts", () => {
  it("only set a page title and render their children", () => {
    expect(forgot.title).toMatch(/forgot/i)
    expect(reset.title).toMatch(/reset/i)
    expect(ForgotLayout({ children: "x" })).toBeTruthy()
    expect(ResetLayout({ children: "x" })).toBeTruthy()
  })
})

describe("page titles that used to fall back to the root 'Overview' title (#1690)", () => {
  it("name their own page", () => {
    expect(notifications.title).toBe("Notifications · clevis")
    expect(caches.title).toBe("Actions Cache · clevis")
    expect(confirmEmailChange.title).toBe("Confirm email change · clevis")
    expect(NotificationsLayout({ children: "x" })).toBeTruthy()
    expect(CachesLayout({ children: "x" })).toBeTruthy()
    expect(ConfirmEmailChangeLayout({ children: "x" })).toBeTruthy()
  })
})
