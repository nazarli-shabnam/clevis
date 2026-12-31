from __future__ import annotations
import logging
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
import httpx
from src.core.config import settings
from src.core.db import GitHubInstallation
from src.services import github_app

logger = logging.getLogger(__name__)
_TTL_SECONDS = 60
_lock = threading.Lock()
_cache: dict[int, tuple[float, dict]] = {}
_inflight: dict[int, SimpleNamespace] = {}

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
                base_is_public = base.lower() in {
                    "https://api.github.com",
                    "https://github.com",
                }

                # GHES documents 404 when API rate limiting is disabled.
                # Do not interpret unrelated public GitHub 404s as no-limit.
                if response.status_code == 404 and not base_is_public:
                    result = {
                        "status": "no_limit",
                        "remaining": None,
                        "limit": None,
                        "reset_at": None,
                    }
                elif response.headers.get("X-RateLimit-Limit") == "0":
                    # An explicit zero limit takes precedence even if core exists.
                    result = {
                        "status": "no_limit",
                        "remaining": None,
                        "limit": None,
                        "reset_at": None,
                    }
                else:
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
    except Exception:
        logger.warning(
            "Could not retrieve GitHub API quota for installation %s (tenant %s)",
            installation_id, tenant_id, exc_info=True,
        )

    # Do not let a slower failed request overwrite a successful result
    # cached by another concurrent request.
    with _lock:
        cached = _cache.get(installation_id)
        now = time.monotonic()

        if (
            result["status"] == "not_available"
            and cached is not None
            and cached[0] > now
            and cached[1].get("status") in {"available", "no_limit"}
        ):
            return dict(cached[1])

        # Cache failures too, avoiding repeated requests during a GitHub outage.
        _cache[installation_id] = (now + _TTL_SECONDS, dict(result))

    return result



def get_org_github_api_quota(db, tenant_id: int) -> list[dict]:
    """Return quota data within a shared two-second response budget."""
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
        snapshots = [
            SimpleNamespace(
                installation_id=int(item.installation_id),
                account_login=item.account_login,
                granted_permissions=item.granted_permissions,
            )
            for item in installations
        ]
    except Exception:
        logger.warning(
            "Could not list GitHub installations for tenant %s",
            tenant_id,
            exc_info=True,
        )
        return []

    if not snapshots:
        return []

    deadline = time.monotonic() + 2.0
    pending_by_id = {}
    workers_to_start = []

    def finish(installation_id, pending, result):
        with _lock:
            pending.result = result
            if _inflight.get(installation_id) is pending:
                _inflight.pop(installation_id, None)
            pending.event.set()

    # Reuse a cached result or an already-running retrieval.
    for installation in snapshots:
        installation_id = installation.installation_id

        with _lock:
            cached = _cache.get(installation_id)
            if cached and cached[0] > time.monotonic():
                pending_by_id[installation_id] = (
                    installation.account_login, None, dict(cached[1])
                )
                continue

            pending = _inflight.get(installation_id)
            if pending is None:
                pending = SimpleNamespace(
                    event=threading.Event(),
                    result=None,
                )
                _inflight[installation_id] = pending
                workers_to_start.append((installation, pending))

            pending_by_id[installation_id] = (
                installation.account_login, pending, None
            )

    def retrieve(installation, pending):
        result = _unavailable()
        try:
            result = _get_installation_quota(installation, tenant_id)
        except Exception:
            logger.exception(
                "Unexpected quota worker failure for installation %s",
                installation.installation_id,
            )
        finally:
            finish(installation.installation_id, pending, result)

    for installation, pending in workers_to_start:
        worker = threading.Thread(
            target=retrieve,
            args=(installation, pending),
            name=f"github-quota-{installation.installation_id}",
            daemon=True,
        )
        try:
            worker.start()
        except Exception:
            logger.exception(
                "Could not start quota worker for installation %s",
                installation.installation_id,
            )
            finish(
                installation.installation_id,
                pending,
                _unavailable(),
            )

    results = []

    for installation in snapshots:
        login, pending, cached_result = pending_by_id[
            installation.installation_id
        ]

        if cached_result is not None:
            quota = cached_result
        elif pending.event.wait(
            timeout=max(0.0, deadline - time.monotonic())
        ):
            quota = pending.result or _unavailable()
        else:
            quota = _unavailable()

        results.append({"account_login": login, **quota})

    return results
