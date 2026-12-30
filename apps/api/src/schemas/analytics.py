import re
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt, field_validator

from src.core.path_params import Owner


class AnalyticsInput(BaseModel):
    owner: Owner
    # Optional: falls back to a GitHub App installation token when one is connected
    # for this owner (see src.services.token_resolution).
    token: SecretStr | None = None


class CheckGuide(BaseModel):
    """Manual fix guidance from ``checks.guidance`` (what to click, the docs page, the role, where to go)."""

    steps: list[str]
    docs_url: str
    role: str
    scope: Literal["org", "repo"]
    settings_path: str | None = None


class CheckResult(BaseModel):
    """One security-check result as produced by ``checks.runner.run_all_checks``.

    Typed so a shape drift in ``packages/checks`` fails fast at the API boundary instead
    of silently reaching the UI and crashing a render. ``value`` is a union of every shape
    the six checks and the runner's error paths emit.

    ``severity`` stays a free ``str`` on purpose: it's unconstrained upstream and only a
    cosmetic UI chip -- pinning it here would turn a new check's severity label into a
    500 on the whole overview.
    """

    id: str
    title: str
    severity: str
    remediation: str
    # How to fix it by hand; absent on scans stored before this was recorded.
    guide: CheckGuide | None = None
    # Hygiene checks: shown, but only scored when the instance opts in.
    informational: bool = False
    # Whether this scan counted the check toward the score (informational checks only do when hygiene
    # scoring is on). None on scans stored before the stamp existed.
    scored: bool | None = None
    status: Literal["pass", "fail", "error", "not_applicable"]
    # Counters, plus the capped affected-repo names a failing repo-level check adds under "repos".
    # The workflow-token hygiene check instead reports the org setting it read
    # ({"default_workflow_permissions": "read" | "write" | None,
    # "can_approve_pull_request_reviews": bool}), so dict values may also be
    # bool/str/None. int stays first so counters remain ints.
    value: bool | str | dict[str, int | bool | str | list[str] | None] | None = None


class CacheSizePointOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    day: date
    total_bytes: int


class AnalyticsResponse(BaseModel):
    owner: str
    score: int | None
    total_checks: int
    failed_checks: int
    repo_count: int
    # Repositories this org leaves out of scoring that the scan found (see ScoringExclusions); not in repo_count.
    excluded_repos: list[str] = []
    checks: list[CheckResult]


class HygieneScoringUpdate(BaseModel):
    # None clears the org's override so it follows the instance-wide setting again.
    enabled: bool | None


class HygieneScoringSettings(BaseModel):
    enabled: bool | None  # the org's override; None = follows the instance
    effective: bool  # what the next scan will actually do
    instance_default: bool


_EXCLUSION_PATTERN = re.compile(r"^[a-z0-9._*?-]{1,100}$")


def _clean_exclusion_patterns(v: list[str]) -> list[str]:
    out: list[str] = []
    for raw in v:
        p = raw.strip().lower()
        if not _EXCLUSION_PATTERN.match(p):
            raise ValueError(
                f"'{raw.strip()[:40]}' is not a repository name or pattern (letters, digits, . _ - and the wildcards * ?)"
            )
        if not p.strip("*?"):
            raise ValueError("a pattern needs at least one letter, digit or . _ - (a bare * would leave out every repository)")
        if p not in out:
            out.append(p)
    return out


class ScoringExclusions(BaseModel):
    """Repository names or ``*``/``?`` globs left out of an org's scans. Stored lower-case, de-duplicated, in the
    order given (GitHub repository names are case-insensitive)."""

    patterns: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("patterns")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        return _clean_exclusion_patterns(v)


class ScoringExclusionsInput(BaseModel):
    """The PUT body. ``patterns`` is required here: a body that lost it (``{}``, a misspelt field) would otherwise
    read as the default empty list and wipe what the org excluded. ``{"patterns": []}`` still clears it (#2534)."""

    patterns: list[str] = Field(max_length=50)

    @field_validator("patterns")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        return _clean_exclusion_patterns(v)


class TargetScore(BaseModel):
    """The org's target score; ``target`` None = no target."""

    target: int | None = None


class TargetScoreUpdate(BaseModel):
    # Required (no default): a body that misses or misspells the field must not silently clear the target.
    # Strict: ``true`` is not a score.
    target: StrictInt | None = Field(ge=1, le=100)


class ScheduledScanUpdate(BaseModel):
    # None clears the org's override so it follows the instance-wide cadence again.
    enabled: bool | None


class ScheduledScanSettings(BaseModel):
    enabled: bool | None  # the org's override; None = follows the instance
    effective: bool  # whether this org is scanned on a schedule
    cadence: Literal["daily", "weekly"] | None  # the cadence it runs at, None when not scheduled
    instance_cadence: Literal["off", "daily", "weekly"]


class ScheduledScanStatus(BaseModel):
    """Why the scheduler has (or has not) scanned this org lately, derived from stored scans and audit rows."""

    # off: not scheduled | no_installation: scheduled but no GitHub App token to scan with | running: a scan is in
    # progress | retrying: waiting out the retry delay after a failure | scheduled: next scan is on its way
    state: Literal["off", "no_installation", "running", "retrying", "scheduled"]
    cadence: Literal["daily", "weekly"] | None
    last_scan_at: datetime | None  # newest stored scan, however it was started
    last_failure_at: datetime | None  # newest failed scheduled attempt
    last_failure_reason: str | None  # None for failures recorded before reasons were kept
    next_due_at: datetime | None  # None when not scheduled or nothing can run


class CheckChange(BaseModel):
    id: str
    title: str
    severity: str
    # "newly_failing" (passed or was n/a, now fails or errors), "newly_passing", or "still_failing".
    change: Literal["newly_failing", "newly_passing", "still_failing"]
    previous_status: str | None
    status: str
    # Repos named by the check's latest result (capped); empty when the check does not report them.
    repos: list[str] = []
    # First scan of the check's current uninterrupted failing streak (errored scans do not break it); None for a
    # check that is not failing. `failing_since_capped`: the streak runs to the oldest scan read, so it began earlier.
    failing_since: datetime | None = None
    failing_since_capped: bool = False


class ScanChangesResponse(BaseModel):
    org: str
    # False when there is no earlier scan to compare with.
    has_previous: bool
    previous_scanned_at: datetime | None = None
    scanned_at: datetime | None = None
    previous_score: int | None = None
    score: int | None = None
    # False when the two scans are not on the same basis (an errored check, or a different set of scored
    # checks), so the score delta is not shown as a real change.
    comparable: bool = True
    changes: list[CheckChange] = []


class ScanHistoryEntry(BaseModel):
    id: int
    owner: str
    score: int | None
    total_checks: int
    failed_checks: int
    created_at: datetime


class ScoringPreviewRequest(BaseModel):
    """A proposed scoring policy. Omitted fields keep the org's current setting."""

    hygiene: Literal["on", "off", "follow"] | None = None  # "follow" = the instance-wide default
    exclusions: ScoringExclusions | None = None


class ScoreSummary(BaseModel):
    score: int | None
    scored_checks: int
    failed_checks: int


class ScoringPreview(BaseModel):
    """What the newest stored scan would score under a proposed policy, computed from its stored checks only
    (nothing is rescanned or saved). ``after`` is None, with ``reasons`` saying why, when the stored scan cannot
    answer exactly."""

    scanned_at: datetime
    before: ScoreSummary
    after: ScoreSummary | None
    exact: bool
    reasons: list[str]


class LatestScanOut(BaseModel):
    """The org's newest stored scan, for showing results before anyone rescans. ``checks`` is a permissive
    ``list[dict]`` for the same reason as ``ScanExportEntry.checks``: it replays stored rows."""

    owner: str
    score: int | None
    total_checks: int
    failed_checks: int
    scanned_at: datetime
    checks: list[dict]
    # Repositories this scan left out of scoring; None = unknown (stored before they were recorded).
    excluded_repos: list[str] | None = None
    # The instance's ``stale_scan_days``: past this many days the UI warns the score may be out of date.
    stale_after_days: int = 7


class ScanExportEntry(ScanHistoryEntry):
    """A scan-history row plus its full per-check breakdown, for the compliance export.
    ``checks`` is left as a permissive ``list[dict]`` on purpose: this replays historical
    audit data, and a row persisted by an older runner revision must not fail response
    validation and 500 the whole export."""

    checks: list[dict] = []
    excluded_repos: list[str] | None = None


class ScanExportResponse(BaseModel):
    """Wraps the export rows with a ``truncated`` flag so a windowed audit export
    that hit the row cap is never silently partial."""

    truncated: bool = False
    row_count: int = 0
    entries: list[ScanExportEntry] = []


class OrgEventSummary(BaseModel):
    id: str
    type: str
    actor: str
    actor_avatar: str
    repo: str
    summary: str
    created_at: datetime


class PrWeekBucket(BaseModel):
    week: str
    opened: int
    merged: int


class AtRiskRepo(BaseModel):
    repo: str
    reasons: list[str]
    severity: Literal["warning", "critical"]


class MilestoneSummary(BaseModel):
    repo: str
    title: str
    due_on: datetime | None
    open_issues: int
    closed_issues: int
    progress_pct: float
    state: Literal["on_track", "at_risk", "overdue"]


class PrCycleTimeWeek(BaseModel):
    week: str
    avg_days: float
    # True when the week had more merged PRs than the 30 the average is taken over (the newest 30).
    partial: bool = False


class CockpitResponse(BaseModel):
    repo_count: int
    # None for a User-type (personal) owner -- personal GitHub accounts have no "members"
    # concept, so there's no fallback numeric value to report; not the same as `degraded`,
    # which flags a live GitHub call that genuinely failed.
    member_count: int | None
    latest_score: int | None
    score_trend: list[int]
    # When each score_trend point was scanned (same length and order), so a chart can label them with dates.
    score_trend_dates: list[datetime] = []
    recent_events: list[OrgEventSummary]
    open_pr_count: int
    pr_merge_rate_4w: list[PrWeekBucket]
    commit_activity_4w: list[int]
    total_cache_size_bytes: int
    cache_job_success_rate: float | None
    commit_heatmap_52w: list[int] = []
    # The same 52 weekly totals without pushes by bot accounts; empty when the heatmap is not from the stored
    # rollup (a live GitHub heatmap cannot tell who pushed).
    commit_heatmap_52w_human: list[int] = []
    at_risk_repos: list[AtRiskRepo] = []
    milestones: list[MilestoneSummary] = []
    pr_cycle_time_8w: list[PrCycleTimeWeek] = []
    release_cadence_4w: list[int] = []
    commit_activity_source: Literal["github", "aggregate"] = "github"
    recent_events_source: Literal["github", "aggregate"] = "github"
    # True if a stored aggregate is stale relative to gap_heal_stale_hours -- only ever set when
    # recent_events_source == "aggregate"; the live "github" path has no ingestion cursor to be
    # stale against (whatever GitHub returns synchronously is definitionally current).
    recent_events_stale: bool = False
    # Why the stored activity history may be incomplete (the last backfill hit a cap or skipped a repo), else None.
    activity_history_incomplete: str | None = None
    # True if any best-effort live GitHub call underlying this response failed and fell back to a
    # zero/empty/partial value (see the _safe_* helpers below) -- lets the UI distinguish "this org
    # genuinely has none" from "we couldn't fully fetch this," which previously rendered identically.
    degraded: bool = False
    # Set (to the cap) when the org has more repositories than the per-repo aggregates read: cache size,
    # milestones and release cadence (and commit activity on the live GitHub path) cover only the first
    # that-many repos, while repo_count counts them all. None when every repo was read.
    aggregate_repo_limit: int | None = None
    # Whether any automation has really run for this account's tenant (onboarding checklist). None when it
    # couldn't be determined, so the UI hides that step rather than nagging.
    has_automation_run: bool | None = None


class PRSummary(BaseModel):
    number: int
    title: str
    repository: str
    html_url: str
    updated_at: datetime
    # When the PR was opened -- the review-wait proxy (GitHub search doesn't expose when the
    # review was requested). None only if GitHub omitted it.
    created_at: datetime | None = None
    # CI state of the PR's head commit, filled in only for the user's own open PRs (it costs GitHub
    # calls per PR): "unknown" when it couldn't be determined, None when not looked up.
    ci_status: Literal["passing", "failing", "pending", "unknown"] | None = None


class IssueSummary(BaseModel):
    number: int
    title: str
    repository: str
    html_url: str
    updated_at: datetime


class MyViewResponse(BaseModel):
    my_open_prs: list[PRSummary] = []
    review_requests: list[PRSummary] = []
    assigned_issues: list[IssueSummary] = []
    # True when GitHub's /user (the source of "who am I") couldn't be resolved -- an
    # installation (App) token can't call it, and the signed-in Clevis user has no
    # GitHub-OAuth-linked login to fall back on either. Distinguishes "we don't know who
    # you are on GitHub" from "you genuinely have zero open PRs/reviews/issues", which
    # would otherwise render identically as an empty list.
    identity_unresolved: bool = False
    # True GitHub search totals: the lists above are capped at a handful of rows, so a count
    # shown to the user must come from here, not from len(list).
    my_open_prs_total: int = 0
    review_requests_total: int = 0
    assigned_issues_total: int = 0
    # True when any of the searches failed, so empty lists mean "unknown", not "nothing waiting".
    incomplete: bool = False


class MyPrListResponse(BaseModel):
    items: list[PRSummary] = []
    total_count: int = 0
    page: int = 1
    per_page: int = 25
    identity_unresolved: bool = False
    # GitHub search reaches only the first 1000 results; True when there are more than that.
    truncated: bool = False


class MyIssueListResponse(BaseModel):
    items: list[IssueSummary] = []
    total_count: int = 0
    page: int = 1
    per_page: int = 25
    identity_unresolved: bool = False
    # GitHub search reaches only the first 1000 results; True when there are more than that.
    truncated: bool = False


class ActionsUsageResponse(BaseModel):
    """GitHub Actions minutes for the org's current billing month, shaped from
    ``GET /organizations/{org}/settings/billing/usage/summary?product=actions`` (the
    older ``/settings/billing/actions`` endpoint was retired on 2025-09-26).

    Only ``minutes`` line items are counted; Actions storage (GB) is out of scope. The
    usage API reports consumption, not the plan's allowance:

    - ``total_minutes_used`` — all Actions minutes consumed this month
    - ``included_minutes_used`` — the slice covered by the plan's included allowance
      (GitHub's ``discountQuantity``)
    - ``paid_minutes_used`` — the slice billed on top (GitHub's ``netQuantity``)
    """

    total_minutes_used: float = 0
    included_minutes_used: float = 0
    paid_minutes_used: float = 0
    minutes_used_breakdown: dict[str, float] = {}
