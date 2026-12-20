"""Tests for the Dependabot burn-down (service math + org endpoint)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import SecurityAlert, User, get_db
from src.repositories import org_membership_repo, org_repo
from src.routers.security import router as security_router
from src.services import dependabot_burndown as bd

NOW = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)
SLA = {"critical": 7, "high": 30}


def _ago(days):
    return NOW - timedelta(days=days)


def _row(repo="acme/api", number=1, state="open", severity="critical", created=10, updated=None, kind="dependabot"):
    return SimpleNamespace(
        repo=repo,
        number=number,
        kind=kind,
        state=state,
        severity=severity,
        created_at=_ago(created),
        updated_at=_ago(created if updated is None else updated),
    )


def test_summary_median_oldest_and_sla_breaches():
    rows = [
        _row(number=1, severity="critical", created=10),  # breaches 7d
        _row(number=2, severity="critical", created=2),
        _row(number=3, severity="critical", created=4),
        _row(number=4, severity="high", created=20),  # within 30d
        _row(number=5, severity="critical", state="fixed", created=50, updated=3),  # closed: ignored
        _row(number=6, severity="low", created=400),  # no SLA for low
    ]
    summary = {s["severity"]: s for s in bd.summarize(rows, NOW, SLA)}

    assert summary["critical"] == {
        "severity": "critical", "open": 3, "median_age_days": 4.0, "oldest_age_days": 10.0, "sla_days": 7, "breaches": 1,
        "at_risk": 2, "fixed_count": 1, "mttr_days": 47.0,
    }
    assert summary["high"]["breaches"] == 0 and summary["high"]["open"] == 1
    assert summary["low"]["sla_days"] is None and summary["low"]["breaches"] == 0
    assert summary["medium"]["open"] == 0 and summary["medium"]["median_age_days"] is None


def test_mttr_counts_only_fixed_alerts_and_the_forecast_only_unbreached_ones_inside_the_horizon():
    rows = [
        _row(number=1, severity="high", state="fixed", created=20, updated=10),  # 10d
        _row(number=2, severity="high", state="fixed", created=30, updated=10),  # 20d
        _row(number=3, severity="high", state="dismissed", created=90, updated=1),  # not remediated
        _row(number=4, severity="high", created=25),  # 5d left: at risk within 7
        _row(number=5, severity="high", created=10),  # 20d left: not yet
        _row(number=6, severity="high", created=31),  # already breached, not "at risk"
    ]
    high = {s["severity"]: s for s in bd.summarize(rows, NOW, SLA)}["high"]
    assert (high["fixed_count"], high["mttr_days"]) == (2, 15.0)
    assert (high["at_risk"], high["breaches"]) == (1, 1)
    wide = {s["severity"]: s for s in bd.summarize(rows, NOW, SLA, forecast_days=30)}["high"]
    assert wide["at_risk"] == 2
    assert bd.summarize([], NOW, SLA)[0]["mttr_days"] is None


def test_a_closure_the_sync_only_inferred_is_not_a_confirmed_fix():
    confirmed = _row(number=1, severity="high", state="fixed", created=20, updated=10)  # 10d
    inferred = _row(number=2, severity="high", state="fixed", created=300, updated=10)
    inferred.closed_by_sync = True  # the listing stopped containing it; GitHub never said it was fixed
    high = {x["severity"]: x for x in bd.summarize([confirmed, inferred], NOW, SLA)}["high"]
    assert (high["fixed_count"], high["mttr_days"]) == (1, 10.0)


def test_remediation_only_counts_fixes_inside_the_requested_window():
    old = _row(number=1, severity="high", state="fixed", created=20, updated=2)  # closed 2 days ago
    high = {x["severity"]: x for x in bd.summarize([old], NOW, SLA, fix_days=1)}["high"]
    assert (high["fixed_count"], high["mttr_days"]) == (0, None)
    high = {x["severity"]: x for x in bd.summarize([old], NOW, SLA, fix_days=3)}["high"]
    assert high["fixed_count"] == 1


def test_by_repo_orders_breaching_repos_first_and_links_the_breaching_alert():
    rows = [
        _row(repo="acme/ok", number=1, severity="high", created=40 - 25),  # 15d, within SLA
        _row(repo="acme/bad", number=2, severity="critical", created=3),
        _row(repo="acme/bad", number=3, severity="critical", created=9),  # breaches
        _row(repo="acme/bad", number=4, severity="high", created=35),  # breaches, oldest
        _row(repo="acme/closed", number=5, state="dismissed", created=100),
    ]
    out = bd.by_repo(rows, NOW, SLA)

    assert [r["repo"] for r in out] == ["acme/bad", "acme/ok"]
    bad = out[0]
    assert bad["breaches"] == 2 and bad["oldest_alert_number"] == 4 and bad["oldest_age_days"] == 35.0
    assert bad["open"] == {"critical": 2, "high": 1, "medium": 0, "low": 0}


def test_the_linked_oldest_alert_carries_its_own_kind_because_numbers_repeat_across_kinds():
    rows = [
        _row(repo="acme/api", number=7, severity="high", created=5, kind="dependabot"),
        _row(repo="acme/api", number=7, severity="high", created=20, kind="code_scanning"),  # older: the link target
    ]
    (repo,) = bd.by_repo(rows, NOW, SLA)
    assert (repo["oldest_alert_number"], repo["oldest_alert_kind"]) == (7, "code_scanning")


def test_trend_counts_alerts_open_at_the_end_of_each_day():
    rows = [
        _row(number=1, severity="critical", created=5, state="fixed", updated=2),  # open days -5..-2 (closed on -2)
        _row(number=2, severity="critical", created=1),  # open since yesterday
    ]
    points = {p["date"]: p for p in bd.trend(rows, NOW.date(), 7)}

    assert points[(NOW.date() - timedelta(days=6)).isoformat()]["critical"] == 0
    assert points[(NOW.date() - timedelta(days=4)).isoformat()]["critical"] == 1
    assert points[(NOW.date() - timedelta(days=2)).isoformat()]["critical"] == 0  # closed that day
    assert points[(NOW.date() - timedelta(days=1)).isoformat()]["critical"] == 1
    assert points[NOW.date().isoformat()]["critical"] == 1
    assert len(points) == 7


def test_compute_clamps_the_trend_window():
    assert bd.compute([], NOW, 0, SLA)["window_days"] == 1
    assert len(bd.compute([], NOW, 10_000, SLA)["trend"]) == bd.TREND_MAX_DAYS


# --- endpoint ---

_USER = UserOut(id=777001, email="burn@example.com", name=None, is_workspace_admin=False)


@pytest.fixture()
def acme(db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=_USER.id, role="member")
    return org


def _client(db, user=_USER):
    app = FastAPI()
    app.include_router(security_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: user
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def _alert(db, org, number, kind="dependabot", **kw):
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    now = datetime.now(timezone.utc)
    db.add(
        SecurityAlert(
            tenant_id=org.tenant_id,
            repo=kw.get("repo", "acme/api"),
            kind=kind,
            number=number,
            state=kw.get("state", "open"),
            severity=kw.get("severity", "critical"),
            details={},
            created_at=now - timedelta(days=kw.get("age", 10)),
            updated_at=now - timedelta(days=kw.get("closed_age", 0)),
        )
    )
    db.commit()


def test_endpoint_reports_only_this_orgs_dependabot_alerts(db, acme):
    other = org_repo.get_or_create(db, github_login="other")
    _alert(db, acme, 1, age=10)
    _alert(db, acme, 2, kind="code_scanning", age=10)  # not dependabot
    _alert(db, other, 3, age=10)  # another tenant
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))

    resp = _client(db).get("/orgs/acme/security/dependabot-burndown?days=7")

    assert resp.status_code == 200
    body = resp.json()
    critical = next(s for s in body["severities"] if s["severity"] == "critical")
    assert critical["open"] == 1 and critical["breaches"] == 1 and critical["sla_days"] == 7
    assert [r["repo"] for r in body["repos"]] == ["acme/api"]
    assert body["repos_total"] == 1
    assert len(body["trend"]) == 7


def test_endpoint_trend_counts_recently_closed_alerts_and_ignores_long_closed_ones(db, acme):
    _alert(db, acme, 1, state="closed", age=200, closed_age=3)  # open until 3 days ago: inside a 7-day window
    _alert(db, acme, 2, state="closed", age=400, closed_age=300)  # long closed: contributes nothing
    _alert(db, acme, 3, state="closed", age=500, closed_age=400)
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))

    body = _client(db).get("/orgs/acme/security/dependabot-burndown?days=7").json()

    open_critical = [point["critical"] for point in body["trend"]]
    assert open_critical == [1, 1, 1, 0, 0, 0, 0]  # alert 1 only, until the day it closed
    assert next(s for s in body["severities"] if s["severity"] == "critical")["open"] == 0


def test_a_stored_sla_beyond_ten_years_falls_back_to_the_default(db, acme):
    _alert(db, acme, 1, age=10)
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))
    with patch("src.services.dependabot_burndown.get_config", side_effect=lambda k, d: "1000000"):
        body = _client(db).get("/orgs/acme/security/dependabot-burndown").json()
    assert next(s for s in body["severities"] if s["severity"] == "critical")["sla_days"] == 7


def test_endpoint_uses_configured_sla_and_falls_back_on_bad_values(db, acme):
    _alert(db, acme, 1, age=10)
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))
    client = _client(db)

    def critical(values):
        with patch("src.services.dependabot_burndown.get_config", side_effect=lambda k, d: values.get(k, d)):
            body = client.get("/orgs/acme/security/dependabot-burndown").json()
        return next(s for s in body["severities"] if s["severity"] == "critical")

    assert critical({"dependabot_sla_critical_days": "14"})["breaches"] == 0
    assert critical({"dependabot_sla_critical_days": "not-a-number"})["sla_days"] == 7
    assert critical({"dependabot_sla_critical_days": "0"})["sla_days"] == 7


def test_endpoint_rejects_non_members(db, acme):
    outsider = UserOut(id=777002, email="outsider-burn@example.com", name=None, is_workspace_admin=False)
    db.add(User(id=outsider.id, email=outsider.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    assert _client(db, outsider).get("/orgs/acme/security/dependabot-burndown").status_code in (403, 404)


def test_endpoint_kind_filter_and_per_kind_sla(db, acme):
    _alert(db, acme, 1, age=10)  # Dependabot critical, 7-day window: breached
    db.add(
        SecurityAlert(
            tenant_id=acme.tenant_id, repo="acme/api", kind="code_scanning", number=2, state="open",
            severity="critical", created_at=datetime.now(timezone.utc) - timedelta(days=10),
            updated_at=datetime.now(timezone.utc) - timedelta(days=10),
        )
    )
    db.commit()
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))
    client = _client(db)

    def critical(query, values=None):
        with patch("src.services.dependabot_burndown.get_config", side_effect=lambda k, d: (values or {}).get(k, d)):
            body = client.get(f"/orgs/acme/security/dependabot-burndown{query}").json()
        return next(s for s in body["severities"] if s["severity"] == "critical")

    assert critical("")["open"] == 1  # default stays Dependabot only
    assert critical("?kind=code_scanning")["open"] == 1
    both = critical("?kind=all")
    assert both["open"] == 2 and both["breaches"] == 2 and both["sla_days"] == 7
    # Different windows per kind: each alert is judged against its own, and no single window is shown.
    mixed = critical("?kind=all", {"code_scanning_sla_critical_days": "14"})
    assert mixed["open"] == 2 and mixed["breaches"] == 1 and mixed["sla_days"] is None
    assert critical("?kind=code_scanning", {"code_scanning_sla_critical_days": "14"})["sla_days"] == 14


def test_endpoint_rejects_an_unknown_kind(db, acme):
    assert _client(db).get("/orgs/acme/security/dependabot-burndown?kind=secret_scanning").status_code == 422


def test_the_repo_table_is_capped_but_reports_how_many_repos_there_are():
    rows = [_row(repo=f"acme/r{i:03d}", number=i) for i in range(bd._MAX_REPO_ROWS + 30)]
    out = bd.compute(rows, NOW, 30, SLA)
    assert len(out["repos"]) == bd._MAX_REPO_ROWS and out["repos_total"] == bd._MAX_REPO_ROWS + 30
    # the severity counts still include every repo
    assert next(s for s in out["severities"] if s["severity"] == "critical")["open"] == bd._MAX_REPO_ROWS + 30
