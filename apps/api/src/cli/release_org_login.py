"""Free an organization login held by a stale row, so the GitHub organization now using that login can connect.

    docker compose exec api python -m src.cli.release_org_login acme

Clevis refuses to reuse a row whose login now belongs to another GitHub organization (deleted and recreated, or
renamed away and claimed): it would hand the old organization's data to the new one. This renames the stale row
to ``<login>_released_<id>`` and keeps everything it holds; nothing is deleted or moved to the new organization.
Its badge, digest, scheduled scans and alert destinations are switched off. It asks for the login again before
changing anything.
"""

import sys

from src.cli.set_password import _prepare_env


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m src.cli.release_org_login <org-login>", file=sys.stderr)
        return 2
    _prepare_env()

    from src.core.db import SessionLocal
    from src.repositories import org_repo

    with SessionLocal() as db:
        org = org_repo.get_by_login_ci(db, argv[1].strip())
        if org is None:
            print(f"No organization is connected as {argv[1]}", file=sys.stderr)
            return 1
        login = org.github_login
        print(f"{login} is GitHub organization id {org.github_org_id or 'unknown'}.")
        print("Only do this if the organization now using that login on GitHub is a different one.")
        if input("Type the login again to release it: ").strip().lower() != login.lower():
            print("Nothing was changed.", file=sys.stderr)
            return 1
        released = org_repo.release_login(db, org)
        if released is None:
            print(f"{login} was renamed meanwhile; nothing was changed. Run the command again.", file=sys.stderr)
            return 1
    print(f"Released {login}; the old data is kept under {released}. The new organization can now be connected.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
