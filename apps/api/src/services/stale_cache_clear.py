"""Delete a repository's GitHub Actions caches that nobody has used for N days (the unattended
``stale_cache_clear`` automation in services/automation_sweep.py)."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from src.services.github_client import GitHubClient

DEFAULT_IDLE_DAYS = 7
MAX_IDLE_DAYS = 90
# Bounds one run's GitHub calls per repo; the rest is cleared by the next run.
MAX_DELETES_PER_REPO = 500
_PAGE = 100
# Bounds the read when a repo has long runs of caches with an unknown last use.
_MAX_PAGES = 20


@dataclass(frozen=True)
class KeepRules:
    """The caches a repository's settings spare from the clear: those of its default branch, and any whose key
    starts with one of the prefixes. Saved per repo in ``automation_repo_settings.extra``."""

    default_branch: bool = False
    key_prefixes: tuple[str, ...] = ()

    @classmethod
    def from_extra(cls, extra: dict | None) -> "KeepRules":
        extra = extra or {}
        raw = extra.get("keep_key_prefixes")
        prefixes = tuple(p.strip() for p in raw if isinstance(p, str) and p.strip()) if isinstance(raw, list) else ()
        return cls(default_branch=extra.get("keep_default_branch") is True, key_prefixes=prefixes)


@dataclass(frozen=True)
class ClearResult:
    """One run's outcome for a repository: how many caches it deleted, and how many a keep rule spared (the scan
    only sees the range it reads, so a kept cache past an in-use one is not counted — it could not be deleted
    either way)."""

    deleted: int
    kept: int


def find_stale(
    client: GitHubClient,
    owner: str,
    repo: str,
    idle_days: int,
    now: datetime | None = None,
    keep: KeepRules | None = None,
) -> list[dict]:
    """The caches whose ``last_accessed_at`` is older than ``idle_days``: what one run deletes (at most
    MAX_DELETES_PER_REPO). Reads only, so it is also the preview.

    The list is requested oldest-access first, so reading stops at the first cache that is still in use. Caches
    with an unknown last use and caches ``keep`` matches are skipped (never deleted) but do not end the read, so an
    eligible cache behind a page of them is still found."""
    return _scan(client, owner, repo, idle_days, now, keep)[0]


def clear_idle_caches(
    client: GitHubClient,
    owner: str,
    repo: str,
    idle_days: int,
    now: datetime | None = None,
    keep: KeepRules | None = None,
) -> ClearResult:
    """Delete what ``find_stale`` lists. The ids are collected before any delete, so deleting cannot shift the pages
    being read. A cache that is already gone (404) is skipped. Any other GitHub error propagates to the caller."""
    stale, kept = _scan(client, owner, repo, idle_days, now, keep)
    base = f"/repos/{owner}/{repo}/actions/caches"
    deleted = 0
    for cache_id in [entry["id"] for entry in stale]:
        try:
            client.request("DELETE", f"{base}/{cache_id}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            continue
        deleted += 1
    return ClearResult(deleted=deleted, kept=kept)


def _scan(
    client: GitHubClient, owner: str, repo: str, idle_days: int, now: datetime | None, keep: KeepRules | None
) -> tuple[list[dict], int]:
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=idle_days)
    keep_ref = _default_branch_ref(client, owner, repo) if keep is not None and keep.default_branch else None
    prefixes = keep.key_prefixes if keep is not None else ()
    base = f"/repos/{owner}/{repo}/actions/caches"
    stale: list[dict] = []
    kept = 0
    for page in range(1, _MAX_PAGES + 1):
        params = {"sort": "last_accessed_at", "direction": "asc", "per_page": _PAGE, "page": page}
        data = client.request("GET", base, params=params)
        entries = data.get("actions_caches", []) if isinstance(data, dict) else []
        in_use = False
        for entry in entries:
            if _idle(entry, cutoff):
                if _matches_keep(entry, keep_ref, prefixes):
                    kept += 1  # only an idle cache is "kept": a fresh one would not have been deleted anyway
                else:
                    stale.append(entry)
            elif _last_use_known(entry):
                in_use = True
                break
        if in_use or len(entries) < _PAGE or len(stale) >= MAX_DELETES_PER_REPO:
            break
    return stale[:MAX_DELETES_PER_REPO], kept


def _default_branch_ref(client: GitHubClient, owner: str, repo: str) -> str | None:
    data = client.request("GET", f"/repos/{owner}/{repo}")
    branch = data.get("default_branch") if isinstance(data, dict) else None
    return f"refs/heads/{branch}" if isinstance(branch, str) and branch else None


def _matches_keep(entry: dict, keep_ref: str | None, prefixes: tuple[str, ...]) -> bool:
    if keep_ref is not None and entry.get("ref") == keep_ref:
        return True
    key = entry.get("key")
    return isinstance(key, str) and any(key.startswith(prefix) for prefix in prefixes)


def _last_use_known(entry: dict) -> bool:
    raw = entry.get("last_accessed_at")
    if not isinstance(raw, str) or entry.get("id") is None:
        return False
    try:
        datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _idle(entry: dict, cutoff: datetime) -> bool:
    raw = entry.get("last_accessed_at")
    if not isinstance(raw, str) or entry.get("id") is None:
        return False  # unknown last use: never delete on a guess
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")) < cutoff
    except ValueError:
        return False
