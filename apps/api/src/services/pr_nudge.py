"""Stale-PR / stale-review nudges: post a one-line comment (or apply a ``needs-review``
label) on a PR that's sat without review activity past a configurable threshold.

Requires ``pull_requests: write``; a token without it gets a 400 pointing at
docs/self-hosting.md.

On-demand only: the API endpoint runs a single sweep when the user clicks the button. A
periodic background loop is deliberately out of scope here, tracked as a follow-up.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from src.core.app_config import get_config
from src.services.github_client import GitHubClient

# app_config keys (registered in src.core.app_config._ACCEPTED_KEYS)
STALE_DAYS_KEY = "pr_nudge_stale_days"
MODE_KEY = "pr_nudge_mode"

DEFAULT_STALE_DAYS = 3
DEFAULT_MODE = "comment"
MODES = ("off", "comment", "label")

_NUDGE_MARKER = "<!-- clevis:pr-nudge -->"
_NUDGE_LABEL = "needs-review"
# Cap per sweep so one click can't post hundreds of comments on a big backlog.
_MAX_PER_SWEEP = 20


@dataclass
class NudgeResult:
    number: int
    title: str
    # "commented" | "labeled" | "skipped-recent-nudge" | "skipped-already-labeled" | "skipped-not-stale" | "skipped-per-sweep-cap" | "error",
    # or, in a dry run, "would-comment" | "would-label" for what a real run would post.
    action: str


def configured_stale_days() -> int:
    """The instance's ``pr_nudge_stale_days``, falling back to the default on a malformed value and clamped
    to [1, 365]: the value is DB-editable and only the PUT route bounds it at 1, and an absurd upper value
    would waste a full paginated PR crawl."""
    try:
        stale_days = int(get_config(STALE_DAYS_KEY, str(DEFAULT_STALE_DAYS)))
    except ValueError:
        stale_days = DEFAULT_STALE_DAYS
    return min(365, max(1, stale_days))


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_stale(pr: dict, cutoff: datetime) -> bool:
    """Stale = opened before the cutoff, not a draft, and nobody has pushed or
    commented since the cutoff (``updated_at`` moves on any of those)."""
    if pr.get("draft"):
        return False
    updated = _parse_ts(pr.get("updated_at"))
    created = _parse_ts(pr.get("created_at"))
    if created is None or created > cutoff:
        return False
    return updated is None or updated <= cutoff


# Who can have posted a real nudge: the App (a Bot account) or, for a run backed by a person's token, someone
# with write access. Anyone else (the PR's author, any user on a public repo) could paste the hidden marker to
# switch the nudges off for their PR.
_NUDGE_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _is_nudge(comment: dict) -> bool:
    if _NUDGE_MARKER not in (comment.get("body") or ""):
        return False
    user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
    return user.get("type") == "Bot" or comment.get("author_association") in _NUDGE_AUTHOR_ASSOCIATIONS


def _has_nudge(comments: list) -> bool:
    return any(_is_nudge(c) for c in comments if isinstance(c, dict))


def _already_nudged(client: GitHubClient, owner: str, repo: str, number: int) -> bool:
    # Paginate: on a heavily-commented PR the marker would be past the first page and we'd post a duplicate
    # nudge. The walk ends at the page that holds it, so a PR that was nudged does not read its whole thread.
    comments = client.request_paginated(
        f"/repos/{owner}/{repo}/issues/{number}/comments", stop_when=_has_nudge
    )
    return _has_nudge(comments)


def run_nudge_sweep(
    client: GitHubClient,
    owner: str,
    repo: str,
    *,
    stale_days: int,
    mode: str,
    now: datetime | None = None,
    dry_run: bool = False,
    only_prs: frozenset[int] | None = None,
) -> list[NudgeResult]:
    """List open PRs in ``{owner}/{repo}`` and nudge the stale ones.

    ``mode``:
      - ``"off"``     — return an empty list without calling GitHub's write API
      - ``"comment"`` — post a nudge comment (once; skips PRs already nudged)
      - ``"label"``   — add the ``needs-review`` label (skips PRs that already carry it)

    ``dry_run`` reads exactly what a real run reads (open PRs and, in comment mode, each stale PR's comments, so
    the per-sweep cap and already-nudged rules apply identically) but posts nothing: the PRs a real run would
    act on come back as ``"would-comment"`` / ``"would-label"``.

    ``only_prs`` restricts the sweep to those PR numbers (what a preview showed): every other PR is ignored, so a
    run can never touch one that was not previewed. Eligibility is still re-checked for the ones listed.
    """
    if mode == "off":
        return []
    if mode not in MODES:
        raise ValueError(f"unknown nudge mode: {mode!r}")

    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=stale_days)

    # Paginate: a repo with >100 open PRs is exactly the stale-backlog case this
    # feature targets — a single page would silently ignore the rest.
    prs = client.request_paginated(
        f"/repos/{owner}/{repo}/pulls",
        params={"state": "open", "sort": "created", "direction": "asc"},
    )

    if only_prs is not None:
        prs = [pr for pr in prs if pr["number"] in only_prs]

    results: list[NudgeResult] = []
    acted = 0
    for pr in prs:
        number, title = pr["number"], pr.get("title", "")
        try:
            acted += _nudge_pr(client, owner, repo, pr, results, cutoff=cutoff, now=now, mode=mode,
                               cap_reached=acted >= _MAX_PER_SWEEP, dry_run=dry_run)
        except (httpx.HTTPStatusError, httpx.RequestError):
            # Nothing posted yet: let the caller map the error (e.g. a 403 permission hint).
            # Otherwise keep what was already posted so it's returned and audited, and stop.
            # A dry run posts nothing (its `acted` counts planned actions), so a partial preview would
            # silently hide the PRs it never got to: always surface the error.
            if acted == 0 or dry_run:
                raise
            results.append(NudgeResult(number, title, "error"))
            break

    return results


def _nudge_pr(
    client: GitHubClient, owner: str, repo: str, pr: dict, results: list[NudgeResult], *,
    cutoff: datetime, now: datetime, mode: str, cap_reached: bool, dry_run: bool = False,
) -> int:
    """Appends this PR's result; returns 1 if a comment/label was posted (or, in a dry run, would be)."""
    number, title = pr["number"], pr.get("title", "")
    if not _is_stale(pr, cutoff):
        results.append(NudgeResult(number, title, "skipped-not-stale"))
        return 0
    # Label mode must be idempotent on Clevis's side too: an already-labelled PR is not an action (no audit row,
    # no alert) and must not use up the per-sweep cap, or the same oldest PRs would starve the rest forever.
    if mode == "label" and any((label.get("name") or "").lower() == _NUDGE_LABEL for label in pr.get("labels") or []):
        results.append(NudgeResult(number, title, "skipped-already-labeled"))
        return 0
    if cap_reached:
        results.append(NudgeResult(number, title, "skipped-per-sweep-cap"))
        return 0

    if mode == "label":
        if dry_run:
            results.append(NudgeResult(number, title, "would-label"))
            return 1
        client.request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{number}/labels",
            json={"labels": [_NUDGE_LABEL]},
        )
        results.append(NudgeResult(number, title, "labeled"))
        return 1

    # mode == "comment"
    if _already_nudged(client, owner, repo, number):
        results.append(NudgeResult(number, title, "skipped-recent-nudge"))
        return 0
    if dry_run:
        results.append(NudgeResult(number, title, "would-comment"))
        return 1
    age_days = (now - (_parse_ts(pr.get("created_at")) or now)).days
    updated = _parse_ts(pr.get("updated_at"))
    message = f"This pull request has been open for {age_days} {'day' if age_days == 1 else 'days'}"
    if updated is not None:
        idle_days = (now - updated).days
        message += f" and was last updated {idle_days} {'day' if idle_days == 1 else 'days'} ago"
    client.request(
        "POST",
        f"/repos/{owner}/{repo}/issues/{number}/comments",
        json={"body": f"{message}. Could a maintainer take a look?\n\n{_NUDGE_MARKER}"},
    )
    results.append(NudgeResult(number, title, "commented"))
    return 1


