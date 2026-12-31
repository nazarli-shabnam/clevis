from __future__ import annotations
import logging
import threading
import time
from datetime import datetime, timezone
import httpx
from src.core.config import settings
from src.core.db import GitHubInstallation
from src.services import github_app

logger = logging.getLogger(__name__)
_TTL_SECONDS = 60
_lock = threading.Lock()
_cache: dict[int, tuple[float, dict]] = {}

def _unavailable() -> dict:
    return {"status": "not_available", "remaining": None, "limit": None, "reset_at": None}

def _get_installation_quota(installation, tenant_id: int) -> dict:
    # Read one installation's quota; isolate failures per installation.
    installation_id = int(installation.installation_id)

    with _lock:
        cached = _cache.get(installation_id)
        if cached and cached[0] > time.monotonic():
            return dict(cached[1])

    result = _unavailable()
    try:
        permissions = github_app.read_only_permissions(installation.granted_permissions)
        if permissions:
            token = github_app.get_installation_token(
                installation_id,
                read_only_permissions=permissions,
                allow_full_fallback=False,
            )
            base = settings.github_api_base.rstrip("/")
            with httpx.Client(timeout=8.0) as client:
                response = client.get(
                    f"{base}/rate_limit",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                )
                response.raise_for_status()
                payload = response.json()

            resources = payload.get("resources") if isinstance(payload, dict) else None
            core = resources.get("core") if isinstance(resources, dict) else None
            if isinstance(core, dict):
                remaining = core.get("remaining")
                limit = core.get("limit")
                reset = core.get("reset")
                valid = (
                    isinstance(remaining, int) and not isinstance(remaining, bool)
                    and isinstance(limit, int) and not isinstance(limit, bool)
                    and isinstance(reset, (int, float)) and not isinstance(reset, bool)
                    and remaining >= 0 and limit > 0
                )
                if valid:
                    result = {
                        "status": "available",
                        "remaining": remaining,
                        "limit": limit,
                        "reset_at": datetime.fromtimestamp(reset, tz=timezone.utc),
                    }
            elif response.headers.get("X-RateLimit-Limit") == "0":
                # Only an explicit zero-limit response indicates no rate limit.
                result = {
                    "status": "no_limit",
                    "remaining": None,
                    "limit": None,
                    "reset_at": None,
                }
    except Exception:
        logger.warning(
            "Could not retrieve GitHub API quota for installation %s (tenant %s)",
            installation_id, tenant_id, exc_info=True,
        )

    # Cache failures too, avoiding repeated requests during a GitHub outage.
    with _lock:
        _cache[installation_id] = (time.monotonic() + _TTL_SECONDS, dict(result))
    return result


def get_org_github_api_quota(db, tenant_id: int) -> list[dict]:
    # Return a quota entry for every GitHub installation in the tenant.
    try:
        installations = (
            db.query(GitHubInstallation)
            .filter(
                GitHubInstallation.tenant_id == tenant_id,
                GitHubInstallation.installation_id.isnot(None),
            )
            .order_by(GitHubInstallation.id.asc())
            .all()
        )
    except Exception:
        logger.warning(
            "Could not list GitHub installations for tenant %s", tenant_id, exc_info=True
        )
        return []

    quotas = []
    for installation in installations:
        quota = _get_installation_quota(installation, tenant_id)
        quotas.append({"account_login": installation.account_login, **quota})
    return quotas
