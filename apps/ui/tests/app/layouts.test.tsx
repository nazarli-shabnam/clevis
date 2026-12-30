import { describe, expect, it } from "vitest"

import ForgotLayout, { metadata as forgot } from "@/app/forgot-password/layout"
import ResetLayout, { metadata as reset } from "@/app/reset-password/layout"
import NotificationsLayout, { metadata as notifications } from "@/app/notifications/layout"
import CachesLayout, { metadata as caches } from "@/app/caches/layout"
import ConfirmEmailChangeLayout, { metadata as confirmEmailChange } from "@/app/confirm-email-change/layout"
import MembersLayout, { generateMetadata as membersMetadata } from "@/app/settings/org/[login]/members/layout"
import OrgSettingsLayout, { generateMetadata as orgSettingsMetadata } from "@/app/settings/org/[login]/settings/layout"
import OrgActivityLayout, { generateMetadata as orgActivityMetadata } from "@/app/settings/org/[login]/activity/layout"
import RepoLayout, { generateMetadata as repoMetadata } from "@/app/repos/[repo]/layout"
import BurndownLayout, { metadata as burndown } from "@/app/security/burndown/layout"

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

describe("page titles that tell the org, repository or page apart (#2174)", () => {
  it("name each org page after the org", async () => {
    const login = Promise.resolve({ login: "acme" })

    expect((await membersMetadata({ params: login })).title).toBe("Members · acme · clevis")
    expect((await orgSettingsMetadata({ params: login })).title).toBe("Org settings · acme · clevis")
    expect((await orgActivityMetadata({ params: login })).title).toBe("Org activity · acme · clevis")
    expect(MembersLayout({ children: "x" })).toBeTruthy()
    expect(OrgSettingsLayout({ children: "x" })).toBeTruthy()
    expect(OrgActivityLayout({ children: "x" })).toBeTruthy()
  })

  it("name a repository after its owner and name, and keep the generic title for a bad segment", async () => {
    expect((await repoMetadata({ params: Promise.resolve({ repo: "acme~api" }) })).title).toBe("acme/api · clevis")
    expect((await repoMetadata({ params: Promise.resolve({ repo: "not-a-repo" }) })).title).toBe("Repository · clevis")
    expect(RepoLayout({ children: "x" })).toBeTruthy()
  })

  it("give the SLA burn-down its own title", () => {
    expect(burndown.title).toBe("SLA burn-down · clevis")
    expect(BurndownLayout({ children: "x" })).toBeTruthy()
  })
})
