"""Bulk branch-protection apply across many repos.

An org admin picks a small preset (required approvals, enforce-on-admins,
block-force-push, block-deletion) and a set of repos, previews a per-repo diff, then
applies it to each repo's default branch in one action. Requires ``administration:
Read and write``.

GitHub's ``PUT .../protection`` replaces the whole protection object, so for an
already-protected branch Clevis rebuilds the full body from the existing rules and
overlays only the four preset knobs -- everything else is carried across untouched. A
branch whose protection restricts who can push can't be round-tripped safely, so that
repo is reported as an error and left alone.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx

from src.services.check_remediation import (
    _DEFAULT_BRANCH_PROTECTION,
    RemediationConflict,
    _preserving_put_body,
)
from src.core.path_params import REPO_NAME_RE
from src.services import api_job_runner
from src.services.github_client import GitHubClient, rate_limit_message
from src.services.github_paths import quote_branch

# ``repos[]`` is caller-supplied, so a name with a slash or ".." could otherwise walk
# the API path to another repo/org.
_REPO_NAME_RE = REPO_NAME_RE

# The knob keys a preset controls (flattened form). Everything else is preserved.
_KNOB_KEYS = ("required_approving_review_count", "enforce_admins", "allow_force_pushes", "allow_deletions")

# Keys of the PUT body worth showing in the diff.
_DIFF_KEYS = (
    "required_status_checks",
    "enforce_admins",
    "required_pull_request_reviews",
    "restrictions",
    "allow_force_pushes",
    "allow_deletions",
    "required_linear_history",
    "block_creations",
    "required_conversation_resolution",
)


@dataclass
class RepoDiff:
    repo: str
    branch: str
    currently_protected: bool
    changes: dict = field(default_factory=dict)  # key -> {"from": ..., "to": ...}
    error: str | None = None

    @property
    def would_change(self) -> bool:
        return bool(self.changes)


@dataclass
class RepoResult:
    repo: str
    applied: bool
    error: str | None = None
    unchanged: bool = False  # the repo already matched the preset, so nothing was PUT


_MAX_APPROVALS = 6


class PresetValidationError(ValueError):
    """A preset knob has the wrong type or is out of range — the router turns this into a 422."""


def normalize_preset(preset: dict | None) -> dict:
    """Flatten the submitted preset to the four knob keys, dropping anything else.
    Accepts ``required_pull_request_reviews.required_approving_review_count`` (the UI's
    shape) or a bare ``required_approving_review_count``.

    Raises ``PresetValidationError`` for malformed knobs — a bare ``bool`` isn't a valid
    approval count, and ``"true"`` isn't a valid boolean (``bool("true")`` would silently
    read as ``True``)."""
    preset = preset or {}
    knobs: dict = {}
    reviews = preset.get("required_pull_request_reviews")
    if isinstance(reviews, dict) and "required_approving_review_count" in reviews:
        knobs["required_approving_review_count"] = reviews["required_approving_review_count"]
    for key in _KNOB_KEYS:
        if key in preset:
            knobs[key] = preset[key]

    count = knobs.get("required_approving_review_count")
    if count is not None and (
        isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= _MAX_APPROVALS
    ):
        raise PresetValidationError(
            f"required_approving_review_count must be an integer between 0 and {_MAX_APPROVALS}"
        )
    for key in ("enforce_admins", "allow_force_pushes", "allow_deletions"):
        if key in knobs and not isinstance(knobs[key], bool):
            raise PresetValidationError(f"{key} must be a boolean")
    return knobs


class RepositoryArchived(RemediationConflict):
    """GitHub makes archived repos read-only, so no fix can be applied to them."""

    def __init__(self) -> None:
        super().__init__("repository is archived")


def _default_branch(client: GitHubClient, owner: str, repo: str) -> str:
    """Raises ``RepositoryArchived`` when the repo can't be written to."""
    info = client.request("GET", f"/repos/{owner}/{repo}")
    if isinstance(info, dict) and info.get("archived"):
        raise RepositoryArchived()
    return info.get("default_branch", "main") if isinstance(info, dict) else "main"


def _protection_path(owner: str, repo: str, branch: str) -> str:
    # A branch name can contain slashes ("release/1.x"); keep it one path segment.
    return f"/repos/{owner}/{repo}/branches/{quote_branch(branch)}/protection"


def _get_protection(client: GitHubClient, owner: str, repo: str, branch: str) -> dict | None:
    try:
        result = client.request("GET", _protection_path(owner, repo, branch))
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None  # branch has no protection at all
        raise
    return result if isinstance(result, dict) else None


def _put_body(protection: dict | None, knobs: dict) -> dict:
    """The full ``PUT .../protection`` body: the branch's existing rules (or the
    conservative default when unprotected) with the preset's knobs overlaid. Raises
    ``RemediationConflict`` when the existing protection has a push allowlist."""
    if protection:
        body = _preserving_put_body(protection)  # raises RemediationConflict on restrictions
        # _preserving_put_body doesn't round-trip allow_force_pushes — carry it explicitly
        # so a repo that already allows force-pushes isn't silently locked down when the
        # preset leaves that knob alone.
        body["allow_force_pushes"] = _current_for(protection, "allow_force_pushes")
    else:
        body = dict(_DEFAULT_BRANCH_PROTECTION)

    if "required_approving_review_count" in knobs:
        count = int(knobs["required_approving_review_count"])
        if count == 0 and not (protection or {}).get("required_pull_request_reviews"):
            # Any review object, even with 0 approvals, makes GitHub require a pull request.
            body["required_pull_request_reviews"] = None
        else:
            reviews = dict(body.get("required_pull_request_reviews") or {})
            reviews["required_approving_review_count"] = count
            body["required_pull_request_reviews"] = reviews
    for key in ("enforce_admins", "allow_force_pushes", "allow_deletions"):
        if key in knobs:
            body[key] = bool(knobs[key])
    return body


def _current_for(protection: dict | None, key: str):
    """The current value of ``key`` in a shape comparable to the PUT body. Reuses the
    GET->PUT translation so the diff can't disagree with what a PUT would send."""
    if not protection:
        return None
    if key == "restrictions":
        return protection.get(key)
    if key == "allow_force_pushes":  # not carried by _preserving_put_body
        val = protection.get(key)
        return bool(val.get("enabled")) if isinstance(val, dict) else bool(val)
    return _preserving_put_body(protection).get(key)


def _diff(protection: dict | None, body: dict) -> dict:
    changes: dict = {}
    for key in _DIFF_KEYS:
        if key not in body:
            continue
        current = _current_for(protection, key)
        want = body[key]
        if current != want:
            changes[key] = {"from": current, "to": want}
    return changes


def _prepare(client: GitHubClient, owner: str, repo: str, knobs: dict) -> tuple[str, dict | None, dict]:
    """(default_branch, current protection, computed PUT body) for one repo."""
    branch = _default_branch(client, owner, repo)
    protection = _get_protection(client, owner, repo, branch)
    return branch, protection, _put_body(protection, knobs)


def plan_bulk(client: GitHubClient, owner: str, repos: list[str], preset: dict | None) -> list[RepoDiff]:
    """Per repo: read the default branch's protection and diff the full computed PUT
    body against it. Per-repo errors are captured on the ``RepoDiff``."""
    knobs = normalize_preset(preset)
    diffs: list[RepoDiff] = []
    for repo in repos:
        if not _REPO_NAME_RE.match(repo):
            diffs.append(RepoDiff(repo, "", False, error="invalid repository name"))
            continue
        try:
            branch, protection, body = _prepare(client, owner, repo, knobs)
        except RepositoryArchived as exc:
            # Raised before the protection is read, so don't claim the branch is protected.
            diffs.append(RepoDiff(repo, "", False, error=str(exc)))
            continue
        except RemediationConflict as exc:
            diffs.append(RepoDiff(repo, "", True, error=str(exc)))
            continue
        except httpx.HTTPStatusError as exc:
            diffs.append(RepoDiff(repo, "", False, error=rate_limit_message(exc.response) or f"GitHub API error: {exc.response.status_code}"))
            continue
        except httpx.RequestError:
            diffs.append(RepoDiff(repo, "", False, error="GitHub API unreachable"))
            continue
        diffs.append(RepoDiff(repo, branch, protection is not None, _diff(protection, body)))
    return diffs


def apply_bulk(client: GitHubClient, owner: str, repos: list[str], preset: dict | None) -> list[RepoResult]:
    """PUT the computed body to each repo's default branch, skipping repos the preview shows as no change. Per-repo try/except so a
    partial failure doesn't abort the rest."""
    knobs = normalize_preset(preset)
    results: list[RepoResult] = []
    for repo in repos:
        api_job_runner.report_progress(len(results), len(repos))
        if not _REPO_NAME_RE.match(repo):
            results.append(RepoResult(repo, applied=False, error="invalid repository name"))
            continue
        try:
            branch, protection, body = _prepare(client, owner, repo, knobs)
            if not _diff(protection, body):
                # Same test the preview uses, so Apply never rewrites what the dry run called a no-op.
                results.append(RepoResult(repo, applied=False, unchanged=True))
                continue
            client.request("PUT", _protection_path(owner, repo, branch), json=body)
            results.append(RepoResult(repo, applied=True))
        except RemediationConflict as exc:
            results.append(RepoResult(repo, applied=False, error=str(exc)))
        except httpx.HTTPStatusError as exc:
            results.append(RepoResult(repo, applied=False, error=rate_limit_message(exc.response) or f"GitHub API error: {exc.response.status_code}"))
        except httpx.RequestError:
            results.append(RepoResult(repo, applied=False, error="GitHub API unreachable"))
    return results
