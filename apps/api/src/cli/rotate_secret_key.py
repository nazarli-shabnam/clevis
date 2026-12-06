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

It covers the saved tokens, the notification destinations and the stored GitHub App credentials. A value no
configured key opens is reported and left untouched. Running it needs shell access to the container, which
already implies the database credentials.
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
    from src.core.db import GitHubAppCredentials, NotificationDestination, SavedToken, SessionLocal, Tenant
    from src.core.db import set_session_tenant

    key = settings.job_secret_key.get_secret_value()
    if not previous_keys():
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

    with SessionLocal() as db:
        for saved in db.query(SavedToken).all():
            rewrite(saved, ("encrypted_token",), f"saved_tokens[{saved.id}]")
        for creds in db.query(GitHubAppCredentials).all():
            rewrite(creds, ("private_key_enc", "client_secret_enc", "webhook_secret_enc"), "github_app_credentials")
        db.commit()
        for tenant_id in [t.id for t in db.query(Tenant.id).all()]:
            set_session_tenant(db, tenant_id)
            for dest in db.query(NotificationDestination).filter(NotificationDestination.tenant_id == tenant_id):
                rewrite(dest, ("encrypted_url", "encrypted_secret"), f"notification_destinations[{dest.id}]")
            db.commit()

    verb = "Re-encrypted" if apply else "Would re-encrypt (run again with --apply)"
    print(f"{verb}: {counts['re-encrypted']} value(s); unreadable: {counts['unreadable']}.")
    return 1 if counts["unreadable"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
