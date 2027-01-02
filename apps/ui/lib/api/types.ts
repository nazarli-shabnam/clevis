/** One of the caller's signed-in sessions (`GET /auth/me/sessions`). */
export interface SignInActivityOut {
  id: number
  created_at: string | null
  /** The audit action, e.g. "auth.login" or "auth.login_failed". */
  event: string
  ip: string | null
  user_agent: string | null
}

/** One row of GET /admin/diagnostics (workspace admin): an instance-health fact with a status and a fix hint. */
export interface DiagnosticCheck {
  id: string
  title: string
  status: "ok" | "warn" | "fail" | "unknown"
  summary: string
  hint: string
  details: string[] | null
}

export interface AdminUserOut {
  id: number
  email: string
  name: string | null
  created_at: string | null
  email_verified: boolean
  github_login: string | null
  is_workspace_admin: boolean
  disabled: boolean
  last_seen_at: string | null
  two_factor: boolean
  orgs: { org: string; role: string }[]
}

export interface UserSessionOut {
  id: string
  created_at: string
  last_seen_at: string
  user_agent: string | null
  ip: string | null
  /** True for the session making the request. */
  current: boolean
}

export interface MFACheckValue {
  type: "boolean"
  enabled: boolean
}

export interface RatioCheckValue {
  type: "ratio"
  numerator: number
  denominator: number
  /** Repos the check could not inspect; not part of the ratio. */
  unknown?: number
  /** Names of the repositories behind a failure (sorted, capped server-side); absent when none or not recorded. */
  repos?: string[]
}

export interface SeverityCountsValue {
  type: "severity_counts"
  critical: number
  high: number
  medium: number
  low: number
  /** Names of the repositories with open alerts (sorted, capped server-side). */
  repos?: string[]
}

// A check that errored returns a plain-text explanation instead of structured data.
export interface TextCheckValue {
  type: "text"
  text: string
}

export type CheckValue = MFACheckValue | RatioCheckValue | SeverityCountsValue | TextCheckValue | null

/** Repository names or `*`/`?` globs an org leaves out of scoring (GET/PUT /orgs/{org}/scoring-exclusions). */
export interface ScoringExclusions {
  patterns: string[]
}

export interface ComplianceFramework {
  id: string
  name: string
  version: string
}

export interface ComplianceControl {
  framework: string
  id: string
  name: string
}

/** GET /compliance/controls: which framework controls each check gives evidence for (empty = no clear counterpart). */
export interface ControlMapping {
  frameworks: ComplianceFramework[]
  checks: Record<string, ComplianceControl[]>
}

/** The score an org wants to stay at or above (GET/PUT /orgs/{org}/target-score); null = no target. */
export interface TargetScore {
  target: number | null
}

/** POST /orgs/{org}/scoring-preview: a proposed policy; omitted fields keep the org's current setting. */
export interface ScoringPreviewRequest {
  hygiene?: "on" | "off" | "follow"
  exclusions?: ScoringExclusions
}

export interface ScoreSummary {
  score: number | null
  scored_checks: number
  failed_checks: number
}

/** The newest stored scan re-scored under a proposed policy. `after` is null (with `reasons`) when only a rescan can say. */
export interface ScoringPreview {
  scanned_at: string
  before: ScoreSummary
  after: ScoreSummary | null
  exact: boolean
  reasons: string[]
}

export interface HygieneScoringSettings {
  /** The org's own setting; null = follows the instance-wide one. */
  enabled: boolean | null
  /** What the next scan will actually do. */
  effective: boolean
  instance_default: boolean
}

/** An active accepted-risk exception that kept a failing check out of the score for this scan. */
export interface CheckWaivedStamp {
  /** Scan-time policy for informational checks. Absent on older scans. */
  scored_before_waiver?: boolean
  waiver_ids: number[]
  until: string
  reason: string
  owner: string
  /** The repos it covered; null = the whole org. */
  repos: string[] | null
}

export interface CheckWaiver {
  revoked_at?: string | null
  revoked_by?: string | null
  id: number
  check_id: string
  /** null = the whole org. */
  repos: string[] | null
  reason: string
  owner: string
  expires_at: string
  created_by: string
  created_at: string
  /** false once expired: kept for the record and to renew, but no longer excludes its check. */
  active: boolean
}

export interface WaiverRequest {
  id: number
  check_id: string
  /** null = the whole org. */
  repos: string[] | null
  reason: string
  requested_expires_at: string
  requested_by: string
  requested_by_user_id?: number | null
  status: "pending" | "approved" | "denied"
  decided_by: string | null
  decided_at: string | null
  decision_note: string | null
  waiver_id: number | null
  created_at: string
}

export interface WaiverRequestInput {
  check_id: string
  repos: string[] | null
  reason: string
  expires_at: string
}

export type DestinationKind = "slack" | "teams" | "generic" | "email"

export type AlertEvent =
  | "score_drop"
  | "waiver_expired"
  | "waiver_expiring"
  | "waiver_requested"
  | "new_critical_alert"
  | "stale_pr_summary"
  | "automation_failed"
  | "sla_breach"
  | "membership_changed"
  | "repo_made_public"
  | "app_access_lost"

/** A pending invitation addressed to the signed-in, verified user; `token` is the accept link's token. */
export interface MyInvitation {
  org_login: string
  token: string
  expires_at: string
}

export type AlertSeverity = "low" | "medium" | "high" | "critical"

export interface NotificationDestination {
  id: number
  kind: DestinationKind
  name: string
  events: AlertEvent[]
  min_score_drop: number
  /** Alert filters for new-critical-alert and SLA-breach messages; null = no filter. */
  min_severity?: AlertSeverity | null
  repo_glob?: string | null
  enabled: boolean
  created_at: string
  /** generic webhooks only: a signing secret is set. The URL and secret are never returned. */
  signed: boolean
  /** Delivery health from the last send attempt; `null` until the first one. */
  last_status?: "ok" | "failed" | "paused" | null
  last_error?: string | null
  last_attempt_at?: string | null
  consecutive_failures?: number
  /** email destinations only. */
  recipients: string[] | null
}

export interface NotificationDestinationInput {
  kind: DestinationKind
  name: string
  /** slack / teams / generic */
  url?: string
  /** email */
  recipients?: string[]
  /** generic only */
  secret?: string
  events: AlertEvent[]
  min_score_drop: number
}

export type NotificationDestinationPatch = Partial<
  Pick<NotificationDestinationInput, "name" | "events" | "min_score_drop" | "url" | "secret" | "recipients">
> & { min_severity?: AlertSeverity | null; repo_glob?: string | null; enabled?: boolean; add_events?: AlertEvent[]; remove_events?: AlertEvent[]; remove_secret?: boolean }

export interface ApiToken {
  id: number
  name: string
  /** First characters of the token, to tell tokens apart; never the secret. */
  prefix: string
  scope: string
  created_by: string
  created_at: string
  last_used_at: string | null
  revoked_at: string | null
  expires_at: string | null
  /** The creator is known and is no longer a member of the org, yet the token still works until revoked. */
  creator_left?: boolean
}

/** Returned once, at creation: `token` is never retrievable again. */
export interface ApiTokenCreated extends ApiToken {
  token: string
}

/** A check an admin may waive, as the API's validation sees it. */
export interface WaivableCheck {
  id: string
  title: string
  /** The check never names failing repos, so only an org-wide waiver is accepted. */
  org_wide_only: boolean
}

export interface CheckWaiverInput {
  check_id: string
  repos: string[] | null
  reason: string
  owner: string
  expires_at: string
}

// Manual fix guidance for a check (packages/checks guidance.py); absent on scans stored before it was recorded.
export interface CheckGuide {
  steps: string[]
  docs_url: string
  role: string
  scope: "org" | "repo"
  // Relative to GitHub's web root, with {owner} and {repo} placeholders.
  settings_path?: string | null
}

export interface CheckResult {
  id: string
  title: string
  // The API keeps severity open-ended (a future check may emit e.g. "critical"), so the known
  // values stay for autocomplete but an unknown one is still a valid, renderable value.
  severity: "high" | "medium" | "low" | (string & {})
  remediation: string
  guide?: CheckGuide | null
  // Hygiene checks: shown, but excluded from the score unless the instance opts in.
  informational?: boolean
  // Whether this scan counted the check toward the score; absent on scans stored before it was recorded.
  scored?: boolean | null
  // Present when an active waiver excluded this failing check from the score; the check stays visible.
  waived?: CheckWaivedStamp | null
  status: "pass" | "fail" | "error" | "not_applicable"
  value: CheckValue
}

// POST /orgs/{org}/repos/{owner}/{repo}/pr-nudges
export interface PrNudgeResult {
  number: number
  title: string
  action: string
}

export interface PrNudgeResponse {
  mode: string
  stale_days: number
  /** True when this was a preview: results then use "would-comment" / "would-label" and nothing was posted. */
  dry_run?: boolean
  results: PrNudgeResult[]
}

// GET /orgs/{org}/usage/actions. `included_minutes_used` is covered by the plan's allowance;
// `paid_minutes_used` is what was billed on top.
export interface ActionsUsageResponse {
  total_minutes_used: number
  included_minutes_used: number
  paid_minutes_used: number
  minutes_used_breakdown: Record<string, number>
}

export interface AnalyticsOverviewResponse {
  owner: string
  // null when the scan had no scored checks (nothing was assessed).
  score: number | null
  total_checks: number
  failed_checks: number
  repo_count: number
  /** Repositories the org leaves out of scoring that this scan found; not part of repo_count. */
  excluded_repos?: string[]
  checks: CheckResult[]
}

/** The org's newest stored scan (GET /orgs/{org}/analytics/latest-scan): the overview minus repo_count. */
export interface LatestScanResponse {
  owner: string
  score: number | null
  total_checks: number
  failed_checks: number
  scanned_at: string
  checks: CheckResult[]
  /** Repositories this scan left out of scoring; null = stored before they were recorded. */
  excluded_repos?: string[] | null
  /** Days after which the newest scan counts as stale (the instance's `stale_scan_days`). */
  stale_after_days?: number
}

/** A Clevis membership of an org (GET /orgs/{org}/members). Only invite-sourced ones can be changed here. */
export interface OrgMembership {
  user_id: number
  email: string
  name: string | null
  github_login: string | null
  role: "member" | "admin"
  /** "github" mirrors GitHub org status (read-only); "invite" is an accepted invitation. */
  source: string
  editable: boolean
}

/** GET /orgs/{org}/ingestion-health: whether GitHub data is reaching Clevis. */
export interface IngestionHealth {
  last_received_by_event_type?: Record<string, string>
  has_deliveries: boolean
  has_webhook_deliveries: boolean
  last_received_at: string | null
  last_processed_at: string | null
  window_hours: number
  received: number
  queue_failed: number
  queue_abandoned: number
  dropped: number
  pending: number
  backlog: number
  oldest_backlog_at: string | null
  loss_lookback_days: number
  lost_recent: number
  last_backfill_at: string | null
  backfill_incomplete_reason?: string | null
  last_membership_reconcile_at: string | null
}

/** A webhook delivery the event consumer gave up on, with why (null reason = dropped before it was recorded). */
export interface DroppedDelivery {
  id: number
  event_type: string
  received_at: string
  drop_reason: "malformed_payload" | "missing_fields" | "too_many_failures" | "delivery_attempts_exceeded" | null
  drop_error: string | null
  /** False for a delivery dropped before the reason was recorded: it may have been dropped by an uninstall. */
  reprocessable: boolean
}

/** GET /admin/background-loops (workspace admin): the last tick of each API background loop. */
export interface BackgroundLoopStatus {
  label: string
  last_tick_at: string
  last_ok_at: string | null
  last_error: string | null
  interval_seconds: number
  stale: boolean
}

/** GET /admin/webhook-rejections (workspace admin): deliveries rejected by signature in the last 24 hours. */
export interface WebhookRejections {
  window_hours: number
  /** null: the counters could not be read, which is not the same as zero. */
  rejected: number | null
  by_hour: { hour: string; count: number }[] | null
  last_accepted_at: string | null
}

export interface ScanHistoryEntry {
  id: number
  owner: string
  score: number | null
  total_checks: number
  failed_checks: number
  created_at: string
}

export type AnalyticsHistoryResponse = ScanHistoryEntry[]

export interface ScanExportCheck {
  id: string
  title: string
  severity: string
  status: "pass" | "fail" | "error" | "not_applicable"
  scored?: boolean | null
  waived?: CheckWaivedStamp | null
  // History exports return the stored value before the client normalizes it.
  value?: unknown
}

export interface ScanExportEntry extends ScanHistoryEntry {
  // Permissive on purpose: replays historical audit data that older runner
  // revisions may have stored with a slightly different shape.
  checks: Partial<ScanExportCheck>[]
  excluded_repos?: string[] | null
}

export interface ScanExportResponse {
  truncated: boolean
  row_count: number
  entries: ScanExportEntry[]
}

export interface CacheEntry {
  id: number
  ref: string
  key: string
  version: string
  size_in_bytes: number
  created_at: string
  last_accessed_at: string
}

export interface CacheListResponse {
  repository: string
  total: number
  actions_caches: CacheEntry[]
}

export interface CacheClearResponse {
  queued: boolean
  dry_run?: boolean | null
  job_id?: number | null
  message?: string | null
}

export interface RepoSummary {
  name: string
  full_name: string
  private: boolean
  description: string | null
  language: string | null
  stargazers_count: number
  forks_count: number
  watchers_count: number
  open_issues_count: number
  pushed_at: string | null
  default_branch: string
  html_url: string
  // Absent from responses of an API that predates it: treat as not archived.
  archived?: boolean
}

export interface RepoListResponse {
  org: string
  account_type?: string
  total: number
  repos: RepoSummary[]
}

export interface CommitActivityWeek {
  week: number
  total: number
  days: number[]
  /** The same week without pushes by bot accounts; only the stored aggregate has them (not GitHub's own stats). */
  human_total?: number
  human_days?: number[]
}

export interface LatestRelease {
  tag_name: string
  published_at: string | null
  html_url: string
}

export interface FlowWorkflowMetrics {
  name: string
  runs: number
  failure_rate: number | null
  avg_duration_seconds: number | null
  // Commits on which the workflow both failed and passed.
  flaky_commits: number
}

export interface RepoFlowMetricsResponse {
  repository: string
  window_days: number
  prs: {
    merged_count: number
    median_cycle_hours: number | null
    median_first_review_hours: number | null
    review_sample_size: number
    merged_without_review: number
    // Sampled PRs whose reviews could not be fetched (unknown, not "no review"). Absent from older APIs.
    review_lookup_failed?: number
  }
  workflows: FlowWorkflowMetrics[]
  workflows_truncated: boolean
  // True when the PR page cap cut off in-window PRs. Absent from older APIs.
  prs_truncated?: boolean
}

export interface RepoStatsResponse {
  repository: string
  commit_activity: CommitActivityWeek[]
  // "aggregate" when commit_activity is estimated from stored push-event counts instead of GitHub's stats.
  commit_activity_source: "github" | "aggregate"
  // false while GitHub is still computing the stats (empty charts mean "not yet", not "no activity").
  stats_ready?: boolean
  participation: { all?: number[]; owner?: number[] }
  contributors: { author?: { login?: string }; total: number }[]
  stargazers_count: number
  forks_count: number
  watchers_count: number
  open_issues_count: number
  default_branch: string
  latest_release: LatestRelease | null
}

export interface PullSummary {
  number: number
  title: string
  user: string | null
  created_at: string
  html_url: string
  /** Last push or comment; absent on responses from an API that predates it. */
  updated_at?: string | null
  draft?: boolean
}

export interface RepoPullsResponse {
  repository: string
  total: number
  pulls: PullSummary[]
  /** The instance's stale-PR threshold (pr_nudge_stale_days), in days. */
  stale_days?: number
}

export interface RepoSecurityResponse {
  repository: string
  branch_protection: "protected" | "unprotected" | "unknown"
  secret_scanning: "enabled" | "disabled" | "unknown"
}

export interface OrgEvent {
  id: string
  type: string
  actor: string
  actor_avatar: string
  repo: string
  summary: string
  created_at: string
}

export interface OrgEventsResponse {
  org: string
  events: OrgEvent[]
  // Why a windowed (heatmap week) list may not show everything the cell counted (#2217).
  window_note?: "before_retention" | "bots_only" | "beyond_live_history" | "partial_live_history" | "capped" | null
}

export interface ActivitySummaryEntry {
  repo: string
  event_type: string
  count: number
}

export interface ActivitySummary {
  org: string
  days: number
  // False for an org with no connected GitHub App installation: totals is [] because nothing is ingested.
  connected: boolean
  generated_at: string
  totals: ActivitySummaryEntry[]
}

export interface FailedRunSummary {
  repo: string
  workflow_name: string
  branch: string
  run_id: number
  started_at: string
  duration_seconds: number | null
  url: string
  actor: string
  consecutive_failures: number
}

export interface FailedRunsResponse {
  org: string
  runs: FailedRunSummary[]
}

export interface ReleaseSummary {
  repo: string
  tag_name: string
  name: string
  published_at: string
  is_prerelease: boolean
  body_preview: string
  url: string
}

export interface ReleaseTimelineResponse {
  org: string
  releases: ReleaseSummary[]
}

export interface JobOut {
  id: number
  job_type: string
  status: "queued" | "processing" | "running" | "done" | "failed"
  result: string | null
  created_at: string
  updated_at: string
  /** Times the worker gave up and put the job back; with `max_retries` it reads as "retry 2 of 5". */
  retry_count?: number
  max_retries?: number
  /** When a requeued job becomes claimable again; null for a job that has not failed yet or has finished. */
  next_attempt_at?: string | null
  /** A queued job no worker has claimed yet can be cancelled by an org admin. */
  can_cancel?: boolean
  /** A failed backfill or membership reconcile can be re-run now by an org admin. */
  can_retry?: boolean
}

/** A background sync whose last job failed, so its sweep is waiting before it tries again (GET /orgs/{org}/sync-status). */
export interface PausedSync {
  job_id: number
  job_type: string
  failed_at: string
  error: string | null
  next_automatic_retry_at: string
  can_retry: boolean
}

/** One of the caller's own jobs ("My recent jobs"). `error` is set only for a failed job. */
export interface MyJobOut {
  id: number
  job_type: string
  status: JobOut["status"]
  target: string | null
  error: string | null
  created_at: string
  updated_at: string
}

// Filters for GET /orgs/{org}/audit; all optional, combined with AND.
export interface OrgAuditFilters {
  action_prefix?: string
  actor?: string
  target?: string
  since?: string
  until?: string
  before_id?: number
  limit?: number
}

/** `GET /audit` takes the org view's filters plus an exact `action` (the dropdown); both may be combined. */
export type AdminAuditFilters = OrgAuditFilters & { action?: string }

export interface AuditLogOut {
  id: number
  actor: string
  action: string
  target: string
  payload: string
  created_at: string
}

export interface SavedTokenMeta {
  org: string
  label: string | null
  created_at: string
  updated_at: string
  /** The last probe against GitHub; all null/absent until the first one. */
  health_status?: "ok" | "invalid" | "unknown" | null
  health_checked_at?: string | null
  health_error?: string | null
  /** GitHub's expiry for the token, when it has one. */
  expires_at?: string | null
  scopes?: string | null
}

export interface BlockedFeature {
  feature: string
  label: string
  missing: Record<string, string>
}

export interface AutomationPermission {
  feature: string
  label: string
  required: Record<string, string>
  // Plain-language reason, shown to whoever approves the permission on GitHub.
  description?: string
  // Empty when everything is granted *or* permissions were never synced (see permissions_synced_at).
  missing: Record<string, string>
}

export interface InstallationMeta {
  id: number
  account_login: string
  account_type: string
  installation_id: number | null
  created_at: string
  // `permissions_synced_at` is null when permissions were never observed (`blocked_features` is empty then too).
  // Optional so fixtures that omit them still typecheck; the API always includes them.
  permissions_synced_at?: string | null
  suspended_at?: string | null
  blocked_features?: BlockedFeature[]
  automations?: AutomationPermission[]
}

/** An organization installation GitHub announced that nobody has connected to Clevis yet, as it concerns you. */
export interface PendingInstallation {
  installation_id: number
  account_login: string
  created_at: string
  /** "approver" completed it on GitHub and can connect it; "requester" asked for it. */
  role: "approver" | "requester"
}

export interface InstallationLookup {
  account_login: string
  account_type: string
}

export interface SyncInstallationsResponse {
  synced: boolean
  token_ref: string
}

export interface MyOrgMembership {
  org_login: string
  role: "admin" | "member"
  /** "invite" memberships can be left; "github" ones follow the GitHub org. Absent from older API versions. */
  source?: "invite" | "github"
}

export interface PendingInvitationSummary {
  // No token here by design — see PendingInvitationSummary in apps/api/src/routers/auth.py.
  org_login: string
  expires_at: string
}

export interface InvitationOut {
  id: number
  org_id: number
  email: string
  status: "pending" | "accepted" | "revoked" | "expired"
  /** What accepting grants. */
  role?: "member" | "admin"
  created_at: string
  accepted_at: string | null
  expires_at: string
}

/** Present only when the invite asked to be emailed; "failed" still leaves a valid invitation and link. */
export type InvitationEmailStatus = "sent" | "failed" | "limited" | "unconfirmed"

export interface InvitationCreateResponse {
  invitation: InvitationOut
  invite_link: string
  email_status?: InvitationEmailStatus | null
}

export interface InvitationBulkItem {
  email: string
  status: "created" | "already_pending" | "already_member" | "invalid" | "failed"
  /** For "already_member": who they already are, e.g. "already a member, role admin, access via GitHub". */
  detail?: string | null
  invitation: InvitationOut | null
  invite_link: string | null
  email_status?: InvitationEmailStatus | null
}

export interface InvitationBulkResponse {
  results: InvitationBulkItem[]
}

export interface InvitationPreview {
  org_login: string
  status: "pending" | "accepted" | "revoked" | "expired"
  /** The invited address, masked ("j***@acme.com"). */
  email?: string
}

export interface GithubOrgMember {
  login: string
  avatar_url: string
  role: "member" | "admin"
  site_admin: boolean
  two_factor_enabled: boolean | null
}

export interface GithubOrgMembersResponse {
  org: string
  members: GithubOrgMember[]
  two_factor_overlay_available: boolean
}

export interface GithubOutsideCollaborator {
  login: string
  avatar_url: string
  repos: string[]
}

export interface GithubOutsideCollaboratorsResponse {
  org: string
  collaborators: GithubOutsideCollaborator[]
  repos_scanned: number
  repos_total: number
  /** The org has more repos than the listing reads, so `repos_total` is "at least". */
  repos_total_capped?: boolean
  /** Scanned repos whose collaborators could not be read. */
  repos_failed?: string[]
}

export interface GithubOrgInvitation {
  login: string | null
  email: string | null
  role: string
  invited_at: string
  inviter: string | null
}

export interface GithubOrgInvitationsResponse {
  org: string
  invitations: GithubOrgInvitation[]
}

export interface GithubMembershipStatus {
  state: "active" | "pending"
  role: "member" | "admin"
}

export interface MemberRepoGrant {
  repo: string
  permission: string
  is_outside_collaborator: boolean | null
  granted_at: string
}

export interface MemberAccess {
  org: string
  login: string
  // False until the org's first membership sync: everything else is empty and not trustworthy.
  synced: boolean
  // null when not synced: unknown, not "not a member".
  is_member: boolean | null
  // False until the first activity backfill; the last_* fields are then null because nothing is ingested yet.
  activity_synced: boolean
  role: "member" | "admin" | null
  two_factor_enabled: boolean | null
  last_event_at: string | null
  last_push_at: string | null
  last_push_repo: string | null
  direct_grants: MemberRepoGrant[]
}

export interface CollaboratorPermission {
  login: string
  avatar_url: string
  permission: "read" | "triage" | "write" | "maintain" | "admin"
  affiliation: "direct" | "outside"
  is_outside_collaborator: boolean
}

export interface RepoPermissions {
  repo: string
  collaborators: CollaboratorPermission[]
}

export interface PermissionRiskSummary {
  outside_with_write_or_admin: number
  members_with_admin: number
  total_outside_collaborators: number
}

export interface PermissionAuditResponse {
  generated_at: string
  repos_scanned: number
  repos_total: number
  repos_total_capped?: boolean
  repos: RepoPermissions[]
  repos_failed: string[]
  risk_summary: PermissionRiskSummary
}

export interface InactiveMember {
  login: string
  avatar_url: string
  role: "member" | "admin"
  last_commit_repo: string | null
  last_commit_days_ago: number | null
}

export interface InactiveMembersResponse {
  org: string
  sampled_repos: string[]
  members: InactiveMember[]
  /** Live fallback only: roster size and how many of them were checked (capped server-side). */
  members_total?: number | null
  members_checked?: number | null
}

export interface PrWeekBucket {
  week: string
  opened: number
  merged: number
}

export interface AtRiskRepo {
  repo: string
  reasons: string[]
  severity: "warning" | "critical"
}

export interface MilestoneSummary {
  repo: string
  title: string
  due_on: string | null
  open_issues: number
  closed_issues: number
  progress_pct: number
  state: "on_track" | "at_risk" | "overdue"
}

export interface PrCycleTimeWeek {
  week: string
  avg_days: number
  // the week had more merged PRs than the 30 the average covers
  partial?: boolean
}

export interface CockpitResponse {
  // Whether any automation has really run for the account; null/absent when unknown (hides that checklist step).
  has_automation_run?: boolean | null
  repo_count: number
  member_count: number | null
  latest_score: number | null
  score_trend: number[]
  /** When each score_trend point was scanned (same length, oldest first); absent from an older API. */
  score_trend_dates?: string[]
  recent_events: OrgEvent[]
  open_pr_count: number
  pr_merge_rate_4w: PrWeekBucket[]
  commit_activity_4w: number[]
  total_cache_size_bytes: number
  cache_job_success_rate: number | null
  commit_heatmap_52w: number[]
  /** The same weeks without pushes by bot accounts; empty when the heatmap is live GitHub data. */
  commit_heatmap_52w_human?: number[]
  at_risk_repos: AtRiskRepo[]
  milestones: MilestoneSummary[]
  pr_cycle_time_8w: PrCycleTimeWeek[]
  release_cadence_4w: number[]
  commit_activity_source: "github" | "aggregate"
  recent_events_source: "github" | "aggregate"
  recent_events_stale: boolean
  activity_history_incomplete?: string | null
  degraded: boolean
  aggregate_repo_limit?: number | null
}

export interface MyViewPRSummary {
  number: number
  title: string
  repository: string
  html_url: string
  updated_at: string
  // When the PR was opened (the review-wait proxy); absent only if GitHub omitted it.
  created_at?: string | null
  // CI state of the head commit, only set on the user's own open PRs ("unknown" = couldn't tell).
  ci_status?: "passing" | "failing" | "pending" | "unknown" | null
}

export interface MyViewIssueSummary {
  number: number
  title: string
  repository: string
  html_url: string
  updated_at: string
}

export interface MyViewResponse {
  my_open_prs: MyViewPRSummary[]
  review_requests: MyViewPRSummary[]
  assigned_issues: MyViewIssueSummary[]
  // True when GitHub couldn't identify the user (an installation token can't call GET /user and there's
  // no OAuth-linked login) -- distinguishes that from genuinely zero open items.
  identity_unresolved: boolean
  // GitHub's real totals; the lists above are capped at a handful of rows.
  my_open_prs_total: number
  review_requests_total: number
  assigned_issues_total: number
  // A search failed, so an empty list/zero count may mean "unknown" rather than "none".
  incomplete: boolean
}

export interface MyPrListResponse {
  items: MyViewPRSummary[]
  total_count: number
  page: number
  per_page: number
  identity_unresolved: boolean
  // GitHub search reaches only the first 1000 results
  truncated?: boolean
}

export interface MyIssueListResponse {
  items: MyViewIssueSummary[]
  total_count: number
  page: number
  per_page: number
  identity_unresolved: boolean
  // GitHub search reaches only the first 1000 results
  truncated?: boolean
}

export interface DependabotBurndown {
  window_days: number
  /** Horizon of each severity's `at_risk` count, in days. */
  forecast_days: number
  severities: {
    severity: string
    open: number
    median_age_days: number | null
    oldest_age_days: number | null
    sla_days: number | null
    breaches: number
    /** Open alerts not yet over their SLA that will be within `forecast_days`. */
    at_risk: number
    /** Alerts fixed in the lookback window, and their mean open-to-fixed time. */
    fixed_count: number
    mttr_days: number | null
  }[]
  repos: {
    repo: string
    open: Record<string, number>
    breaches: number
    oldest_age_days: number
    oldest_alert_number: number
    oldest_alert_kind: "dependabot" | "code_scanning"
  }[]
  repos_total: number
  trend: { date: string; critical: number; high: number; medium: number; low: number }[]
}

export interface WorkflowSummary {
  id: number
  name: string
  path: string
  state: string
  last_run_status: string | null
  last_run_conclusion: string | null
  last_run_at: string | null
}

export interface WorkflowsResponse {
  repository: string
  workflows: WorkflowSummary[]
}

export interface RunSummary {
  id: number
  name: string | null
  status: string
  conclusion: string | null
  head_branch: string
  created_at: string
  duration_ms: number | null
  /** The run's page on GitHub. */
  html_url?: string | null
}

export interface RunsResponse {
  repository: string
  runs: RunSummary[]
}

export interface DispatchResponse {
  dispatched: boolean
  message: string | null
}

export interface DispatchAllResult {
  workflow_id: number
  name: string
  status: "dispatched" | "would_dispatch" | "skipped" | "failed"
  message: string | null
}

export interface DispatchAllResponse {
  ref: string
  results: DispatchAllResult[]
  dispatched_count: number
  skipped_count: number
  failed_count: number
  dry_run?: boolean
  would_dispatch_count?: number
}

// Bulk branch-protection apply
export interface BranchProtectionPreset {
  required_pull_request_reviews?: { required_approving_review_count: number } | null
  enforce_admins?: boolean
  allow_force_pushes?: boolean
  allow_deletions?: boolean
  required_status_checks?: { strict: boolean; contexts: string[] } | null
  restrictions?: null
}

// Server-side flattened form of a saved preset (branch_protection_bulk.normalize_preset).
export interface SavedBranchProtectionPreset {
  required_approving_review_count?: number
  enforce_admins?: boolean
  allow_force_pushes?: boolean
  allow_deletions?: boolean
}

export interface BranchProtectionRepoDiff {
  repo: string
  branch: string
  currently_protected: boolean
  would_change: boolean
  changes: Record<string, { from: unknown; to: unknown }>
  error: string | null
}

export interface BranchProtectionRepoResult {
  repo: string
  applied: boolean
  unchanged?: boolean
  error: string | null
}

export interface BranchProtectionBulkResponse {
  dry_run: boolean
  diffs?: BranchProtectionRepoDiff[]
  results?: BranchProtectionRepoResult[]
}

// Workflow policy lint + auto-fix PR
export interface WorkflowLintFinding {
  path: string
  rule: string
  severity: string
  message: string
}

export interface WorkflowLintResponse {
  findings: WorkflowLintFinding[]
  fixable: boolean
  /** Workflow files the fix PR would rewrite. */
  fix_paths?: string[]
  pr_url: string | null
}

// Dependabot auto-triage
export interface DependabotTriageDecision {
  repo: string
  number: number | null
  title: string
  action: string
  reason: string
}

export interface DependabotTriageResponse {
  decisions: DependabotTriageDecision[]
}

export type BulkRemediateStatus = "would_change" | "unchanged" | "applied" | "failed"

export interface BulkRemediateItem {
  repo: string
  status: BulkRemediateStatus
  detail: string
}

export interface BulkRemediateResponse {
  check_id: string
  dry_run: boolean
  items: BulkRemediateItem[]
  // Set when every repo came back 403 (almost always a missing GitHub permission).
  hint?: string | null
}

export interface RepoSecurityRow {
  repo: string
  branch_protection: boolean
  secret_scanning: boolean
  dependabot_enabled: boolean
  dependabot_critical_count: number
  dependabot_high_count: number
  code_scanning: boolean
  force_push_allowed: boolean
  score: number
  // Dimension names the token couldn't evaluate (403/429/network error) -- excluded
  // from `score`. Distinct from a genuine 404 "this is off" answer, which isn't unknown.
  unknown_dimensions: string[]
  // "aggregate" when dependabot/code_scanning came from ingested webhook events; the other
  // dimensions have no ingested event and stay live.
  alerts_source: "github" | "aggregate"
}

export interface VulnCounts {
  critical: number
  high: number
  medium: number
  low: number
}

export interface MatrixSummary {
  fully_compliant_count: number
  critical_risk_count: number
  secret_hits_count: number
  vuln_by_severity: VulnCounts
}

export interface SecurityMatrixResponse {
  owner: string
  repos: RepoSecurityRow[]
  summary: MatrixSummary
  /** Only the first `repos_scanned` of `repos_total` repositories are in `repos` and the summary. */
  repos_total: number
  repos_scanned: number
}

export interface SecretAlert {
  number: number
  state: string
  secret_type: string
  secret_type_display: string
  resolved_reason: string | null
  created_at: string
  resolved_at: string | null
  repo: string
  // null when no usable link exists (e.g. aggregate-sourced alerts don't store GitHub's
  // html_url) -- the UI renders a plain non-link row in that case.
  url: string | null
}

export interface SecretScanningResponse {
  repository: string
  alerts: SecretAlert[]
  source: "github" | "aggregate"
  truncated?: boolean
}

// One open secret-scanning alert in GET /orgs/{org}/security/secret-alerts. Metadata only: the response
// never carries the secret value.
export interface OrgSecretAlert {
  repo: string
  number: number
  secret_type: string
  secret_type_display: string
  created_at: string
  age_days: number
  /** GitHub's page for this alert. */
  url: string
}

export interface OrgSecretAlertsResponse {
  org: string
  alerts: OrgSecretAlert[]
  /** Open alerts in the org, including any past this page (oldest first). */
  total: number
  /** Repos whose secret-alert list was never read in full: their alerts are unknown, not absent. */
  unsynced_repos: string[]
}

// Response from POST /me/repos/{owner}/{repo}/issues.
export interface CreateIssueResponse {
  number: number
  html_url: string
  /** An open issue for the same finding already existed, so nothing was created. */
  existing?: boolean
}

export type NotificationKind =
  | "critical_alert"
  | "score_drop"
  | "job_failed"
  | "permission_drift"
  | "waiver_expired"
  | "waiver_expiring"
  | "waiver_request"
  | "below_target"
  | "sla_breach"
  | "api_token_expiring"
  | "saved_token_health"
  | "automation_failed"
  | "destination_paused"
  | "app_access"
  | "repo_made_public"

export interface InstanceStatusRow {
  id: string
  label: string
  status: "ok" | "warn" | "error" | "info"
  detail: string
  /** A path in the repository to read for a non-ok row. */
  doc: string
}

export interface InstanceStatus {
  checked_at: number
  rows: InstanceStatusRow[]
  recent_failures: string[]
}

export interface OwnedRepo {
  repo: string
  critical: number
  high: number
}

export interface OwnedReposResponse {
  /** The GitHub login matched against CODEOWNERS; null when the account has no linked GitHub identity. */
  github_login: string | null
  repos: OwnedRepo[]
}

export interface NotificationSnooze {
  scope: "kind" | "repo"
  /** A notification kind, or "owner/repo". */
  target: string
  until: string
}

export interface NotificationPreferences {
  // Kinds this user has hidden from the org's feed and unread count; empty = show everything.
  muted_kinds: NotificationKind[]
}

export interface NotificationItem {
  id: string
  kind: NotificationKind
  at: string
  title: string
  detail: string
  href: string
  read: boolean
}

export interface NotificationFeed {
  org: string
  items: NotificationItem[]
  unread_count: number
  last_read_at: string | null
}

export interface AutomationScheduleSetting {
  enabled: boolean | null
  effective: boolean
  cadence: "daily" | "weekly" | null
  instance_cadence: "off" | "daily" | "weekly"
}

export type AutomationName = "pr_nudges" | "dependabot_triage" | "stale_cache_clear"

export interface AutomationSchedules {
  pr_nudges: AutomationScheduleSetting
  dependabot_triage: AutomationScheduleSetting
  stale_cache_clear: AutomationScheduleSetting
  pr_nudge_repos: string[]
  triage_repos: string[]
  /** Repositories whose idle Actions caches are cleared on the schedule, with each one's idle-days threshold. */
  stale_cache_repos: Record<string, number>
  /** `owner/glob` patterns that opt matching repositories in, and the per-repo opt-outs that win over them. */
  patterns: Record<AutomationName, string[]>
  excluded_repos: Record<AutomationName, string[]>
  stale_cache_patterns: Record<string, number>
}

export interface CacheSizePoint {
  day: string
  total_bytes: number
}

export interface DigestSettings {
  enabled: boolean | null
  effective: boolean
  cadence: "weekly" | "monthly" | null
  instance_cadence: "off" | "weekly" | "monthly"
  /** The chosen recipients; null = every verified org admin. */
  recipients: string[] | null
  resolved_recipients: string[]
  available_recipients: string[]
  smtp_configured: boolean
  last_sent_at?: string | null
  last_sent_recipients?: number | null
  /** A scheduled send failed for every recipient since the last one went out. */
  last_failed_at?: string | null
  /** UTC midnight of the day the next send is due; null when off or already due. */
  next_due_at?: string | null
  due_now?: boolean
  skipped_recipients?: { email: string; reason: string }[]
}

export interface DigestPreview {
  subject: string
  body: string
  empty: boolean
}

export interface ScheduledScanStatus {
  state: "off" | "no_installation" | "running" | "retrying" | "scheduled"
  cadence: "daily" | "weekly" | null
  last_scan_at: string | null
  last_failure_at: string | null
  last_failure_reason: string | null
  next_due_at: string | null
}

export interface NotificationDelivery {
  id: number
  at: string
  event: string
  ok: boolean
  detail: string
  can_resend: boolean
  resend_of: number | null
}

export interface ScheduledScanSettings {
  enabled: boolean | null
  effective: boolean
  cadence: "daily" | "weekly" | null
  instance_cadence: "off" | "daily" | "weekly"
}

export interface CheckChange {
  id: string
  title: string
  severity: string
  change: "newly_failing" | "newly_passing" | "still_failing"
  previous_status: string | null
  status: string
  repos: string[]
  /** First scan of the check's current failing streak; null when it is not failing. */
  failing_since?: string | null
  /** The streak runs to the oldest scan read, so it began earlier. */
  failing_since_capped?: boolean
}

export interface ScanChanges {
  org: string
  has_previous: boolean
  previous_scanned_at: string | null
  scanned_at: string | null
  previous_score: number | null
  score: number | null
  // False when an errored check or a different scored set means the two scores are not on the same basis.
  comparable: boolean
  changes: CheckChange[]
}

/** GET /github-app: where the GitHub App's credentials come from, and what an App needs (generated by the API). */
export interface GithubAppStatus {
  source: "env" | "database" | "none"
  configured: boolean
  app_id: string | null
  slug: string | null
  permissions: Record<string, string>
  read_only_permissions: Record<string, string>
  events: string[]
  /** What the registered App itself does not request (null: not checked, see app_check_error). */
  app_missing_permissions?: Record<string, string> | null
  app_owner_login?: string | null
  app_owner_type?: string | null
  app_check_error?: string | null
}

export interface GithubInstallationHealth {
  installation_id: number
  account_login: string
  account_type: string | null
  state: "ok" | "suspended" | "not_connected" | "gone_on_github"
  suspended_at: string | null
}

/** POST /github-app/manifest: the manifest GitHub shows the admin and the URL the browser posts it to. */
export interface GithubAppManifest {
  post_url: string
  manifest: Record<string, unknown>
  state: string
}
