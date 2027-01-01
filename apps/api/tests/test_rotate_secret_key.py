"""python -m src.cli.rotate_secret_key: re-encrypts what is stored under a retired JOB_SECRET_KEY."""

from contextlib import contextmanager

import os

import pytest
from sqlalchemy import event, text

from checks.crypto import decrypt_job_token, encrypt_job_token
from src.cli import rotate_secret_key
from src.core.config import settings
from src.core.db import GitHubAppCredentials, NotificationDestination, SavedToken, set_session_tenant
from src.repositories import org_repo

_OLD = "an-older-job-secret-key-0000000000000"


def _current() -> str:
    return settings.job_secret_key.get_secret_value()


@pytest.fixture()
def cli(db, monkeypatch):
    """The CLI against the test session (its own SessionLocal would commit real rows outside the fixture)."""

    @contextmanager
    def session():
        # A new process starts with no tenant; the fixture's one transaction still holds the setup's.
        db.info.pop("tenant_id", None)
        db.execute(text("SELECT set_config('app.tenant_id', '', true)"))
        yield db

    monkeypatch.setattr("src.core.db.SessionLocal", session)
    monkeypatch.setenv("JOB_SECRET_KEY_PREVIOUS", _OLD)

    def run(*args):
        return rotate_secret_key.main(["rotate_secret_key", *args])

    return run


@pytest.fixture()
def stored(db):
    org = org_repo.get_or_create(db, github_login="acme")
    saved = SavedToken(org="acme", encrypted_token=encrypt_job_token("ghp_saved", _OLD), tenant_id=org.tenant_id)
    legacy = SavedToken(org="legacy", encrypted_token=encrypt_job_token("ghp_legacy", _OLD), tenant_id=None)
    dest = NotificationDestination(
        tenant_id=org.tenant_id, kind="generic", name="hook", events=[],
        encrypted_url=encrypt_job_token("https://hooks.example.com/x", _OLD),
        encrypted_secret=encrypt_job_token("signing", _OLD),
    )
    creds = GitHubAppCredentials(
        id=1, app_id="1", private_key_enc=encrypt_job_token("pem", _OLD),
        client_secret_enc=encrypt_job_token("cs", _OLD), webhook_secret_enc=None,
    )
    # The row with no tenant goes in without one set, the others under theirs.
    db.execute(text("SELECT set_config('app.tenant_id', '', true)"))
    db.add(legacy)
    db.flush()
    set_session_tenant(db, org.tenant_id)
    db.add_all([saved, dest, creds])
    db.commit()
    return saved, legacy, dest, creds


def _opens_with_current_key_only(value: str, plain: str) -> bool:
    from cryptography.fernet import InvalidToken

    from checks import crypto

    try:
        return crypto._decrypt_with(value, _current()) == plain
    except InvalidToken:
        return False


def test_report_mode_counts_what_it_would_do_and_changes_nothing(cli, stored, capsys):
    saved, legacy, dest, creds = stored
    before = saved.encrypted_token
    assert cli() == 0
    assert "Would re-encrypt" in capsys.readouterr().out
    assert saved.encrypted_token == before
    assert not _opens_with_current_key_only(saved.encrypted_token, "ghp_saved")


def test_report_mode_runs_without_previous_keys_and_lists_what_the_current_key_cannot_open(cli, stored, monkeypatch, capsys):
    # After a restore the data may be here while the old key is not: report-only is the check for exactly that.
    monkeypatch.delenv("JOB_SECRET_KEY_PREVIOUS")
    saved, *_ = stored
    before = saved.encrypted_token
    assert cli() == 1
    captured = capsys.readouterr()
    assert "cannot decrypt" in captured.err
    assert "unreadable: 6" in captured.out  # every stored value is under the retired key
    assert saved.encrypted_token == before


def test_apply_without_previous_keys_still_refuses(cli, monkeypatch, capsys):
    monkeypatch.delenv("JOB_SECRET_KEY_PREVIOUS")
    assert cli("--apply") == 1
    assert "JOB_SECRET_KEY_PREVIOUS is empty" in capsys.readouterr().err


def test_apply_rewrites_every_stored_secret_with_the_current_key(cli, stored, db, capsys):
    saved, legacy, dest, creds = stored
    assert cli("--apply") == 0
    tenant_id = dest.tenant_id
    db.expire_all()
    db.execute(text("SELECT set_config('app.tenant_id', '', true)"))  # each row is read under its own tenant
    assert _opens_with_current_key_only(legacy.encrypted_token, "ghp_legacy")
    set_session_tenant(db, tenant_id)
    assert _opens_with_current_key_only(saved.encrypted_token, "ghp_saved")
    assert _opens_with_current_key_only(dest.encrypted_url, "https://hooks.example.com/x")
    assert _opens_with_current_key_only(dest.encrypted_secret, "signing")
    assert _opens_with_current_key_only(creds.private_key_enc, "pem")
    assert _opens_with_current_key_only(creds.client_secret_enc, "cs")
    assert creds.webhook_secret_enc is None  # an absent value stays absent
    assert "Re-encrypted: 6 value(s); unreadable: 0" in capsys.readouterr().out
    assert decrypt_job_token(saved.encrypted_token, _current()) == "ghp_saved"


def test_a_value_no_configured_key_opens_is_reported_and_left_alone(cli, stored, db, capsys):
    saved, *_ = stored
    saved.encrypted_token = encrypt_job_token("lost", "a-key-nobody-has-anymore-0000000000")
    db.commit()
    before = saved.encrypted_token
    assert cli("--apply") == 1
    assert saved.encrypted_token == before
    assert "cannot decrypt saved_tokens" in capsys.readouterr().err


def test_report_without_a_retired_key_and_nothing_stored_succeeds(cli, monkeypatch, capsys):
    # Report-only is the "what is still under the retired key?" check; with nothing stored there is nothing to find.
    # (`--apply` still refuses: see test_apply_without_previous_keys_still_refuses.)
    monkeypatch.delenv("JOB_SECRET_KEY_PREVIOUS")
    assert cli() == 0
    assert "unreadable: 0" in capsys.readouterr().out


def test_an_unknown_argument_is_a_usage_error(cli, capsys):
    assert cli("--force") == 2
    assert "usage:" in capsys.readouterr().err


def test_every_row_is_locked_before_it_is_rewritten(cli, stored, db):
    """A save that lands between the CLI's read and its write must wait, not be overwritten."""
    statements = []

    def record(conn, cursor, statement, *a):
        statements.append(statement)

    engine = db.get_bind().engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        cli("--apply")
    finally:
        event.remove(engine, "before_cursor_execute", record)
    for table in ("saved_tokens", "github_app_credentials", "notification_destinations"):
        selects = [s for s in statements if f"FROM {table}" in s and s.lstrip().upper().startswith("SELECT")]
        assert selects and all("FOR UPDATE" in s for s in selects), table


def test_retired_keys_set_only_in_the_env_file_reach_the_process_environment(monkeypatch, tmp_path):
    from src.core.config import export_previous_keys

    env_file = tmp_path / ".env"
    env_file.write_text("JOB_SECRET_KEY_PREVIOUS=old-from-file\n", encoding="utf-8")
    monkeypatch.delenv("JOB_SECRET_KEY_PREVIOUS", raising=False)
    export_previous_keys(str(env_file))
    assert os.environ["JOB_SECRET_KEY_PREVIOUS"] == "old-from-file"

    monkeypatch.setenv("JOB_SECRET_KEY_PREVIOUS", "from-the-environment")
    export_previous_keys(str(env_file))  # an environment value wins
    assert os.environ["JOB_SECRET_KEY_PREVIOUS"] == "from-the-environment"
    export_previous_keys(None)  # no .env: nothing to do
