import type { Command } from "@/lib/command-palette"

// One palette entry per Settings section: [anchor id, label, what it is for]. The hint is shown dimmed and
// searched too, so it carries the words people actually type ("password", "2fa", "slack"). Tests check every
// anchor exists on its page, so a renamed section cannot leave a dead entry behind.
const YOUR_SETTINGS = [
  ["profile", "Profile", "Your name, GitHub link"],
  ["password-email", "Password and email", "Change password, email, two-factor (2FA, MFA)"],
  ["sessions", "Sessions", "Signed-in devices, sign out everywhere"],
  ["appearance", "Appearance", "Theme, dark mode"],
  ["organizations", "Organizations", "Your organizations, leave an org"],
  ["connected", "Connected accounts", "GitHub accounts and App installations"],
  ["delete-account", "Delete account", "Remove your account"],
] as const

const ADMIN_SETTINGS = [
  ["github-app", "GitHub App", "Create or configure the GitHub App"],
  ["system-status", "System status", "health, database, worker, queue, Redis, SMTP"],
  ["diagnostics", "Diagnostics", "self-test, connectivity, logs"],
  ["workspace-organizations", "All organizations", "Workspace, admins, installations, last scan and webhook"],
  ["users", "Users", "Accounts, disable, sign out a user"],
  ["tokens", "Saved tokens", "Saved GitHub tokens (PAT)"],
  ["instance", "Instance configuration", "Registration, polling, retention, SLA windows"],
] as const

const ORG_SETTINGS = [
  ["access", "Members and access", "API tokens, who can change settings"],
  ["scanning", "Scanning", "Score, scan schedule, exclusions, hygiene checks, badge"],
  ["notifications", "Notifications and digest", "Alerts, Slack, Teams, email, webhook, digest recipients"],
  ["automation", "Automation", "PR nudges, Dependabot triage, stale cache clear"],
  ["waivers", "Waivers", "Accepted risks, exceptions"],
  ["health", "Health and evidence", "Webhook ingestion, evidence export"],
] as const

/** Palette entries for the Settings sections the caller can actually use: their own, the instance ones for a
 * workspace admin, and one org's for an admin of it (`org` is that org's login, or null for none). */
export function settingsCommands(opts: { isWorkspaceAdmin: boolean; org: string | null }): Command[] {
  const entry = (id: string, label: string, hint: string, href: string, area = "Settings"): Command => ({
    id: `settings:${href}`,
    kind: "page",
    label: `${area}: ${label}`,
    hint,
    href,
  })
  return [
    ...YOUR_SETTINGS.map(([id, label, hint]) => entry(id, label, hint, `/settings#${id}`)),
    ...(opts.isWorkspaceAdmin ? ADMIN_SETTINGS.map(([id, label, hint]) => entry(id, label, hint, `/settings#${id}`)) : []),
    ...(opts.org
      ? ORG_SETTINGS.map(([id, label, hint]) =>
          entry(id, `${label} (${opts.org})`, hint, `/settings/org/${encodeURIComponent(opts.org!)}/settings#${id}`, "Org settings"),
        )
      : []),
  ]
}
