import { expect, test, type Page, type Route } from "@playwright/test"

import { E2E_API_BASE } from "../playwright.config"
import { loginAsAdmin } from "./helpers"

const REPO = {
  name: "demo",
  full_name: "acme/demo",
  private: false,
  description: "Demo repo",
  language: "TypeScript",
  stargazers_count: 3,
  forks_count: 0,
  watchers_count: 3,
  open_issues_count: 1,
  pushed_at: "2026-07-01T00:00:00Z",
  default_branch: "main",
  html_url: "https://github.com/acme/demo",
}

const PULL = (number: number, user: string) => ({
  number,
  title: `Fix the thing ${number}`,
  user,
  created_at: "2026-07-01T00:00:00Z",
  updated_at: "2026-07-02T00:00:00Z",
  draft: false,
  html_url: `https://github.com/acme/demo/pull/${number}`,
})

const FEED_ITEM = (id: string, kind: "score_drop" | "sla_breach") => ({
  id,
  kind,
  at: "2026-01-01T00:00:00Z",
  title: `title ${id}`,
  detail: "",
  href: "/security",
  read: false,
})

const STATUS = {
  checked_at: 1,
  rows: [
    { id: "database", label: "Database", status: "ok", detail: "Reachable", doc: "docs/self-hosting.md#observability" },
    { id: "queue", label: "Job queue", status: "error", detail: "3 queued, oldest waiting 40m", doc: "docs/self-hosting.md#observability" },
    { id: "worker", label: "Worker heartbeat", status: "warn", detail: "Last heartbeat is 3 minutes old", doc: "docs/self-hosting.md#observability" },
    { id: "webhooks", label: "Webhook backlog", status: "error", detail: "12 unprocessed deliveries", doc: "docs/self-hosting.md#observability" },
  ],
  recent_failures: [],
}

async function json(route: Route, body: unknown) {
  await route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify(body),
  })
}

/** Serve enough org data for the four toolbar pages to render with their controls. */
async function mockOrgData(page: Page) {
  await page.route(`${E2E_API_BASE}/**`, async (route) => {
    const { pathname } = new URL(route.request().url())
    switch (pathname) {
      case "/me/orgs":
        return json(route, [{ org_login: "acme", role: "admin", source: "github" }])
      case "/me/repos/acme":
        return json(route, { org: "acme", total: 1, repos: [REPO] })
      case "/me/repos/acme/demo/pulls":
        return json(route, {
          repository: "acme/demo",
          total: 2,
          stale_days: 3,
          pulls: [PULL(1, "alice"), PULL(2, "bob")],
        })
      case "/me/repos/acme/demo/flow-metrics":
        return json(route, {
          repository: "acme/demo",
          window_days: 30,
          prs: {
            merged_count: 0,
            median_cycle_hours: null,
            median_first_review_hours: null,
            review_sample_size: 0,
            merged_without_review: 0,
          },
          workflows: [],
          workflows_truncated: false,
        })
      case "/orgs/acme/notifications":
        return json(route, {
          org: "acme",
          items: [FEED_ITEM("a", "score_drop"), FEED_ITEM("b", "sla_breach")],
          unread_count: 2,
          last_read_at: null,
        })
      case "/orgs/acme/notifications/preferences":
        return json(route, { muted_kinds: [] })
      case "/orgs/acme/notifications/snoozes":
        return json(route, [])
      case "/orgs/acme/repo-owners":
        return json(route, {})
      case "/orgs/acme/repos/owned-by-me":
        return json(route, { github_login: "admin", repos: [] })
      case "/internal/status":
        return json(route, STATUS)
      default:
        break
    }
    // The shell and settings page call unrelated endpoints; keep auth real so the login session stays valid.
    if (pathname.startsWith("/auth/") || pathname === "/healthz") return route.continue()
    if (pathname.startsWith("/orgs/acme/") || pathname.startsWith("/me/")) return json(route, [])
    return route.continue()
  })
}

async function openAsAcme(page: Page) {
  await loginAsAdmin(page)
  await page.evaluate(() =>
    localStorage.setItem("active_scope", JSON.stringify({ kind: "org", login: "acme" })),
  )
  await mockOrgData(page)
}

async function expectNoHorizontalPageScroll(page: Page, width: number) {
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth), {
      message: `page should not scroll horizontally at ${width}px`,
    })
    .toBeLessThanOrEqual(width)
  const bodyWidth = await page.evaluate(() => document.body.scrollWidth)
  expect(bodyWidth).toBeLessThanOrEqual(width)
}

async function visitPulls(page: Page) {
  await page.goto("/pulls")
  await expect(page.getByLabel("Filter by status")).toBeVisible()
  await expect(page.getByLabel("Filter by author")).toBeVisible()
  await expect(page.getByLabel("Sort pull requests")).toBeVisible()
  await expect(page.getByRole("button", { name: "by author" })).toBeVisible()
  await expect(page.getByRole("button", { name: "Nudge stale PRs" })).toBeVisible()
}

async function visitRepos(page: Page) {
  await page.goto("/repos")
  await page.getByPlaceholder("e.g. octocat").fill("acme")
  await page.getByRole("button", { name: "Load repositories" }).click()
  await expect(page.getByText("demo", { exact: true })).toBeVisible()
  await expect(page.getByLabel("Filter repositories by name")).toBeVisible()
  await expect(page.getByRole("button", { name: /Export CSV/ })).toBeVisible()
}

async function visitNotifications(page: Page) {
  await page.goto("/notifications")
  await expect(page.getByRole("button", { name: "Mark all read" })).toBeVisible()
  await expect(page.getByText("title a")).toBeVisible()
}

async function visitSettings(page: Page) {
  await page.goto("/settings")
  // The nav and the section title both say "System status"; assert the section.
  await expect(page.locator("#system-status .section-title")).toBeVisible()
  await expect(page.getByRole("link", { name: "Troubleshooting" }).first()).toBeVisible()
}

async function checkAffectedPages(page: Page, width: number) {
  await visitPulls(page)
  await expectNoHorizontalPageScroll(page, width)

  await visitRepos(page)
  await expectNoHorizontalPageScroll(page, width)

  await visitNotifications(page)
  await expectNoHorizontalPageScroll(page, width)

  await visitSettings(page)
  await expectNoHorizontalPageScroll(page, width)
  await expect(page.getByRole("link", { name: "Troubleshooting" })).toHaveCount(3)
}

test.describe("toolbar wrapping (#2402)", () => {
  test("the four affected pages have no horizontal page scroll at 375px and 1440px", async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 812 })
    await openAsAcme(page)
    await checkAffectedPages(page, 375)

    await page.setViewportSize({ width: 1440, height: 900 })
    await checkAffectedPages(page, 1440)
  })
})
