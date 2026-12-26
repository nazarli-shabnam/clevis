from typing import Literal

from pydantic import BaseModel, SecretStr


class RepoListInput(BaseModel):
    # Optional: falls back to a GitHub App installation token when one is connected
    # for this owner (see src.services.token_resolution).
    token: SecretStr | None = None


class RepoSummary(BaseModel):
    name: str
    full_name: str
    private: bool
    description: str | None = None
    language: str | None = None
    stargazers_count: int
    forks_count: int
    watchers_count: int
    open_issues_count: int
    pushed_at: str | None = None
    default_branch: str
    html_url: str
    # GitHub's repo objects always carry this; defaulted so a payload (or test fixture) without it
    # still validates and reads as "not archived".
    archived: bool = False


class RepoListResponse(BaseModel):
    org: str
    account_type: str
    total: int
    repos: list[RepoSummary]


class RepoStatsInput(BaseModel):
    token: SecretStr | None = None


class LatestRelease(BaseModel):
    tag_name: str
    published_at: str | None = None
    html_url: str


class RepoStatsResponse(BaseModel):
    repository: str
    commit_activity: list[dict]
    # "aggregate" when commit_activity is built from repo_event_daily_counts instead of a
    # live GitHub call -- push-event counts, not actual commit counts, so the UI must
    # label this as an estimate. See src.routers.repos._repo_commit_activity_from_aggregate.
    commit_activity_source: Literal["github", "aggregate"] = "github"
    # False while GitHub is still computing the stats (it answers 202 with an empty body): the charts
    # are empty because the data isn't there yet, not because the repo has no activity.
    stats_ready: bool = True
    participation: dict
    contributors: list[dict]
    stargazers_count: int
    forks_count: int
    watchers_count: int
    open_issues_count: int
    default_branch: str
    latest_release: LatestRelease | None = None


class RepoPullsInput(BaseModel):
    token: SecretStr | None = None
    state: Literal["open", "closed", "all"] = "open"


class PullSummary(BaseModel):
    number: int
    title: str
    user: str | None = None
    created_at: str
    html_url: str
    # Last push or comment; with created_at and draft it is what the stale-PR nudge calls stale.
    updated_at: str | None = None
    draft: bool = False


class RepoPullsResponse(BaseModel):
    repository: str
    total: int
    pulls: list[PullSummary]
    # The instance's pr_nudge_stale_days, so the UI can flag the same PRs the nudge would act on.
    stale_days: int = 3


class FlowPrMetrics(BaseModel):
    merged_count: int
    # None when there is nothing to measure (no merged PRs / no reviewed PRs in the sample).
    median_cycle_hours: float | None = None
    median_first_review_hours: float | None = None
    # Reviews are looked up for only the most recent merged PRs (bounded GitHub calls).
    review_sample_size: int
    merged_without_review: int
    # Sampled PRs whose reviews could not be fetched: unknown, so not part of merged_without_review.
    review_lookup_failed: int = 0


class FlowWorkflowMetrics(BaseModel):
    name: str
    runs: int
    failure_rate: float | None = None
    avg_duration_seconds: int | None = None
    # Commits on which this workflow both failed and passed (the flaky signal).
    flaky_commits: int


class RepoFlowMetricsResponse(BaseModel):
    repository: str
    window_days: int
    prs: FlowPrMetrics
    workflows: list[FlowWorkflowMetrics]
    # True when the workflow-run page cap was hit, so figures cover only the newest runs.
    workflows_truncated: bool = False
    # True when the PR page cap was hit, so merged_count and the medians cover only the newest PRs.
    prs_truncated: bool = False


class RepoSecurityInput(BaseModel):
    token: SecretStr | None = None


class RepoSecurityResponse(BaseModel):
    repository: str
    branch_protection: str  # "protected" | "unprotected" | "unknown"
    secret_scanning: str  # "enabled" | "disabled" | "unknown"


class OwnedRepo(BaseModel):
    repo: str
    # Open alerts in the stored security alert table (webhook-ingested plus the open-alert backfill).
    critical: int
    high: int


class OwnedReposResponse(BaseModel):
    # The GitHub login matched against CODEOWNERS; None when the account has no linked GitHub identity.
    github_login: str | None
    repos: list[OwnedRepo]
