"""A NUL byte in client input is a 422, not a 500 (#2184, #1838).

Postgres text cannot hold NUL (0x00), so the driver refuses the value and SQLAlchemy raises DataError.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DataError

from src import main
from src.core.auth import UserOut, require_auth
from src.core.db import ApiToken, User, get_db
from src.repositories import org_membership_repo, org_repo
from src.routers.api_tokens import router as tokens_router
from src.routers.auth import router as auth_router
from src.routers.org_activity import router as org_activity_router


@pytest.fixture()
def admin(db):
    user = User(
        email="nul-admin@e.com", name=None, password_hash=None, is_workspace_admin=False
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin")
    return user


def _client(db, user, router):
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(DataError, main.app.exception_handlers[DataError])
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=user.id, email=user.email, name=None, is_workspace_admin=False
    )
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def test_a_nul_byte_in_a_body_field_is_a_422_and_writes_nothing(db, admin):
    resp = _client(db, admin, tokens_router).post(
        "/orgs/acme/api-tokens", json={"name": "ci\u0000"}
    )
    assert resp.status_code == 422
    assert "NUL" in resp.json()["detail"]
    db.rollback()
    assert db.scalars(select(ApiToken)).all() == []


def test_a_nul_byte_in_a_query_parameter_is_a_422(db, admin):
    resp = _client(db, admin, org_activity_router).get(
        "/orgs/acme/audit", params={"actor": "\u0000"}
    )
    assert resp.status_code == 422
    assert "NUL" in resp.json()["detail"]


def test_a_nul_byte_in_a_display_name_is_a_422_and_leaves_the_name_alone(db):
    # #1838: PATCH /auth/me (and register / first-run setup) pass the name straight to the users table.
    app = FastAPI()
    app.include_router(auth_router, prefix="/auth")
    app.add_exception_handler(DataError, main.app.exception_handlers[DataError])
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    token = client.post(
        "/auth/setup", json={"email": "nul-owner@e.com", "password": "supersecret1234"}
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    resp = client.patch("/auth/me", json={"name": "Al\u0000ice"}, headers=headers)
    assert resp.status_code == 422
    db.rollback()
    assert client.get("/auth/me", headers=headers).json()["name"] is None


@pytest.mark.asyncio
async def test_other_data_errors_are_not_turned_into_a_422():
    handler = main.app.exception_handlers[DataError]
    other = DataError("SELECT 1", {}, Exception("numeric field overflow"))
    with pytest.raises(DataError):
        await handler(None, other)
