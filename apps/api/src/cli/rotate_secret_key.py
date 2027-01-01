"""Re-encrypt everything stored under JOB_SECRET_KEY with the current key, so an old key can be retired.

Rotation, in order:

1. Put the new key in JOB_SECRET_KEY and the old one in JOB_SECRET_KEY_PREVIOUS (comma-separated if there are
   several), then restart the api and worker. Everything stored under the old key keeps working: the previous
   keys are used to decrypt only, and new values are written with the new key.
2. Run this, inside the api container:

       docker compose exec api python -m src.cli.rotate_secret_key          # report only
       docker compose exec api python -m src.cli.rotate_secret_key --apply  # re-encrypt

3. Once nothing is left to re-encrypt, and the jobs table has no queued or processing row (their tokens are
   short-lived and stay under the key they were queued with), drop JOB_SECRET_KEY_PREVIOUS.

It covers the saved tokens, the notification destinations, the stored GitHub App credentials and the users' two-factor secrets. A value no
configured key opens is reported and left untouched. Running it needs shell access to the container, which
already implies the database credentials.

Report-only also runs with only the current key configured, where the previous keys are gone (say after a
restore that kept the data but not the old key): it then lists every value the current key cannot open and
exits 1 if any, which is the check that a restore is usable. ``--apply`` still needs the previous keys, since
there is nothing it could re-encrypt.
"""

import sys

from src.cli.set_password import _prepare_env


def main(argv: list[str]) -> int:
    apply = "--apply" in argv[1:]
    if any(a != "--apply" for a in argv[1:]):
        print("usage: python -m src.cli.rotate_secret_key [--apply]", file=sys.stderr)
        return 2
    _prepare_env()

    from cryptography.fernet import InvalidToken

    from checks.crypto import decrypt_job_token, encrypt_job_token, previous_keys
    from src.core.config import settings
    from src.core.db import GitHubAppCredentials, NotificationDestination, SavedToken, SessionLocal, Tenant, User
    from src.core.db import set_session_tenant
    from src.services.account_deletion import lock_workspace_admins

    key = settings.job_secret_key.get_secret_value()
    if apply and not previous_keys():
        print("JOB_SECRET_KEY_PREVIOUS is empty: there is no old key to rotate away from.", file=sys.stderr)
        return 1

    counts = {"re-encrypted": 0, "unreadable": 0}

    def rewrite(row: object, columns: tuple[str, ...], label: str) -> None:
        for column in columns:
            value = getattr(row, column)
            if not value:
                continue
            try:
                plain = decrypt_job_token(value, key)
            except InvalidToken:
                counts["unreadable"] += 1
                print(f"cannot decrypt {label}.{column} with any configured key; left as is", file=sys.stderr)
                continue
            if apply:
                setattr(row, column, encrypt_job_token(plain, key))
            counts["re-encrypted"] += 1

    # Each row is read with FOR UPDATE and rewritten in the same transaction, so an API request that saves a
    # new value in between waits for the commit instead of being overwritten by the older ciphertext. Tenant-owned
    # rows are processed under their tenant's context (the RLS WITH CHECK of the runtime role needs it for the
    # update, and a read-only report would otherwise succeed where --apply fails).
    with SessionLocal() as db:
        tenant_ids = [t.id for t in db.query(Tenant.id).order_by(Tenant.id)]
        # Saved tokens with no tenant first, before any tenant context is set on the session.
        for saved in db.query(SavedToken).filter(SavedToken.tenant_id.is_(None)).with_for_update():
            rewrite(saved, ("encrypted_token",), f"saved_tokens[{saved.id}]")
        db.commit()
        # Admin rows first, in id order, like the API's role changes and account deletions, so the two cannot deadlock.
        lock_workspace_admins(db)
        for member in db.query(User).filter(User.totp_secret_enc.is_not(None)).order_by(User.id).with_for_update():
            rewrite(member, ("totp_secret_enc",), f"users[{member.id}]")
        db.commit()
        for creds in db.query(GitHubAppCredentials).with_for_update():
            rewrite(creds, ("private_key_enc", "client_secret_enc", "webhook_secret_enc"), "github_app_credentials")
        db.commit()
        for tenant_id in tenant_ids:
            set_session_tenant(db, tenant_id)
            for saved in db.query(SavedToken).filter(SavedToken.tenant_id == tenant_id).with_for_update():
                rewrite(saved, ("encrypted_token",), f"saved_tokens[{saved.id}]")
            destinations = db.query(NotificationDestination).filter(NotificationDestination.tenant_id == tenant_id)
            for dest in destinations.with_for_update():
                rewrite(dest, ("encrypted_url", "encrypted_secret"), f"notification_destinations[{dest.id}]")
            db.commit()

    verb = "Re-encrypted" if apply else "Would re-encrypt (run again with --apply)"
    print(f"{verb}: {counts['re-encrypted']} value(s); unreadable: {counts['unreadable']}.")
    return 1 if counts["unreadable"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
