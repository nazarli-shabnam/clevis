import type { NotificationKind } from "@/lib/api/types"

/** Shared by the bell and the /notifications page so the two cannot drift apart. */
export const KIND_LABEL = {
  critical_alert: "Critical alert",
  score_drop: "Score drop",
  job_failed: "Job failed",
  permission_drift: "Permissions",
  waiver_expired: "Waiver expired",
  waiver_expiring: "Waiver expiring",
  waiver_request: "Waiver request",
  below_target: "Below target",
  sla_breach: "SLA breach",
  api_token_expiring: "Token expiring",
  saved_token_health: "Saved token",
  automation_failed: "Automation failed",
  destination_paused: "Destination paused",
  repo_made_public: "Repository made public",
  app_access: "GitHub App access",
} as const satisfies Record<NotificationKind, string>

export const KIND_ORDER: NotificationKind[] = [
  "critical_alert",
  "score_drop",
  "job_failed",
  "permission_drift",
  "waiver_expired",
  "waiver_expiring",
  "waiver_request",
  "below_target",
  "sla_breach",
  "api_token_expiring",
  "saved_token_health",
  "automation_failed",
  "destination_paused",
  "repo_made_public",
  "app_access",
]

export const KIND_HINT: Record<NotificationKind, string> = {
  critical_alert: "New critical Dependabot and code-scanning alerts, and secret-scanning alerts for org admins",
  score_drop: "Security score drops",
  job_failed: "Failed background jobs (admins)",
  permission_drift: "GitHub App permission changes (admins)",
  waiver_expired: "Check waivers that expired (admins)",
  waiver_expiring: "Check waivers in their last week (admins)",
  waiver_request: "Members asking for a check waiver (admins)",
  below_target: "The latest score is under the org's target score",
  sla_breach: "Dependabot and code-scanning alerts past their remediation SLA",
  api_token_expiring: "API tokens close to expiring (admins)",
  saved_token_health: "Saved GitHub tokens that expired, are about to, or stopped working (admins)",
  automation_failed: "Scheduled automations (PR nudge, Dependabot triage, cache clear) whose latest run failed (admins)",
  repo_made_public: "Repositories made public on GitHub (admins)",
  app_access: "The GitHub App being suspended or uninstalled (admins)",
  destination_paused: "Alert destinations paused after repeated failed sends (admins)",
}
