"""Auto-provisions and reconciles Clevis org memberships from verified GitHub org status.

Runs at OAuth login time, using the transiently-available live user token. Fetches the
user's org memberships (role included) from GitHub in one call, then:

1. For every org where they're currently a GitHub admin, get-or-creates the Clevis Org
   and grants/refreshes an admin OrgMembership -- GitHub already vouches for admins, so
   no invite is required.
2. Reconciles every existing GitHub-sourced Clevis membership against the fresh GitHub
   state: demotes to "member" if GitHub now says member, deletes the row if GitHub no
   longer lists the org for this user at all -- so admin privilege can't outlive its GitHub
   grant. Invite-sourced memberships are Clevis's own grant and are left alone. Memberships created by pasting
   a PAT (source "pat") were verified with that PAT, not with this user token, so the user token's org list is
   not the authority on them; their role is re-checked through the org's saved PAT instead
   (_reverify_pat_membership).

Non-admin GitHub members with no prior Clevis membership are never auto-added; they only
gain access through the invite-accept flow. Best-effort: any GitHub API failure is
logged and swallowed so it never blocks login.
"""

import logging

from sqlalchemy.orm import Session

from src.core.db import Org, User, set_session_tenant, set_session_user
from src.repositories import audit_repo, org_membership_repo, org_repo, tenant_repo
from src.services import github_app, github_oauth
from src.services.token_resolution import saved_token

logger = logging.getLogger(__name__)


def connect_admin_org_from_token(
    db: Session, user: User, org_login: str, user_token: str
) -> Org | None:
    """Single-org version of :func:`sync_org_admin_memberships` for the legacy-PAT path:
    when a workspace admin saves a PAT for an org Clevis has never connected, use that PAT
    to establish the ``Org`` + admin membership so the ``/orgs/{org}/...`` dashboard pages
    work instead of 404ing.

    Same authorization policy as the OAuth path: only connects when GitHub reports the
    caller as an admin/owner -- pasting a PAT must not be a back door around the
    invite-accept flow. Returns the connected ``Org``, or ``None`` if it can't be resolved.
    Raises :class:`org_repo.OrgIdentityMismatch` when the login now belongs to a different GitHub
    org than the stored one, so the caller can tell that apart from "not connectable" and must
    not fall back to the stored org. Any other failure is swallowed — the token save must succeed.
    """
    try:
        memberships = github_oauth.list_user_org_memberships(user_token)
    except Exception as exc:  # noqa: BLE001 -- best-effort; a bad response must not 500 the save
        logger.info("PAT org auto-connect skipped for %s: %s", org_login, exc)
        return None

    match = next(
        (m for m in memberships if m.login.lower() == org_login.lower() and m.role == "admin"),
        None,
    )
    if match is None:
        return None

    set_session_user(db, user.id)
    org = org_repo.get_or_create(db, github_login=match.login, github_org_id=match.github_org_id)
    # get_or_create also fixes a stale role on an existing row (tenant_repo.upsert_membership). Source "pat": the
    # grant was verified with a pasted token, which the sign-in reconcile (App user token) is not the authority
    # on, so it is re-checked through the saved PAT instead (see _reverify_pat_membership).
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin", source="pat")
    audit_repo.write(
        db, user.email, "token.org_autolinked", match.login, {"role": "admin"},
        tenant_id=org.tenant_id,
    )
    return org


def sync_org_admin_memberships(db: Session, user: User, user_token: str) -> None:
    # Every membership write below is for `user` (never a different user), so this alone
    # satisfies the self-access RLS check regardless of which org/tenant each write
    # targets. Defensive here rather than relying on the caller having already set it.
    set_session_user(db, user.id)
    try:
        memberships = github_oauth.list_user_org_memberships(user_token)
    except Exception:  # noqa: BLE001 -- best-effort; must never block login
        # Not just httpx.HTTPError: a shape drift in GitHub's response (missing
        # `organization`/`id`/`login`/`role` key, non-JSON body) raises KeyError/
        # TypeError/ValueError too. Matches connect_admin_org_from_token's own catch above.
        logger.warning(
            "Failed to list GitHub org memberships for user %s during org provisioning", user.id, exc_info=True
        )
        return

    gh_role_by_org_id = {m.github_org_id: m.role for m in memberships}

    for gh_membership in memberships:
        if gh_membership.role != "admin":
            continue
        try:
            org = org_repo.get_or_create(db, github_login=gh_membership.login, github_org_id=gh_membership.github_org_id)
        except org_repo.OrgIdentityMismatch:
            continue  # logged by get_or_create; one stale org must not block login or the other orgs
        existing = org_membership_repo.get(db, org_id=org.id, user_id=user.id)
        if existing is not None and existing.role == "admin":
            continue
        # The admin role now comes from GitHub, so the promotion also marks the row
        # source='github' in the same write: an invite-sourced row promoted here would otherwise
        # survive GitHub removal as an admin. (Fail-closed: losing GitHub admin then revokes the
        # row; re-invite if needed.)
        org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin", source="github")
        _audit(db, user, "membership.github_granted", org, {"role": "admin"})

    for org, membership in tenant_repo.list_org_memberships_for_user(db, user.id):
        if membership.source == "pat":
            _reverify_pat_membership(db, user, org, membership, gh_role_by_org_id.get(org.github_org_id))
            continue
        if org.github_org_id is None or membership.source != "github":
            continue
        # The last-admin count reads every admin row of this org, which RLS only shows under its tenant context.
        set_session_tenant(db, org.tenant_id)
        gh_role = gh_role_by_org_id.get(org.github_org_id)
        if gh_role is None:
            if _is_last_admin(db, org, membership):
                _audit(db, user, "membership.github_revoke_refused", org, {"reason": "sign_in", "refused": "last_admin"})
                continue
            org_membership_repo.delete(db, org_id=org.id, user_id=user.id)
            _audit(db, user, "membership.github_revoked", org, {"previous_role": membership.role})
        elif gh_role == "member" and membership.role != "member":
            if _is_last_admin(db, org, membership):
                _audit(db, user, "membership.github_demote_refused", org, {"reason": "sign_in", "refused": "last_admin"})
                continue
            org_membership_repo.update_role(db, org_id=org.id, user_id=user.id, role="member")
            _audit(db, user, "membership.github_demoted", org, {"role": "member"})


def _reverify_pat_membership(db: Session, user: User, org: Org, membership, user_token_role: str | None) -> None:
    """Re-check a PAT-linked membership against GitHub, with the org's saved PAT (only a workspace admin may use
    it, and `user` is the session user here). A grant GitHub no longer shows is revoked and an admin that is now
    a plain member is demoted, as for a GitHub-sourced row, so the role cannot outlive its GitHub grant. When it
    cannot be asked (no saved PAT, no linked GitHub login, GitHub unreachable, or a 404 to a token that could not
    have seen the membership, see github_app.lookup_org_membership), only what the user's own token
    shows is used: an org it lists with a plain-member role demotes an admin (positive evidence), while an org
    it does not list proves nothing (it never could show a PAT-connected org), so the row is left as it is and
    the next sign-in asks again."""
    token = saved_token(db, org.github_login)
    gh_role: str | None = None
    verified = False
    why = "no_saved_pat" if not token else "no_linked_github_login" if not user.github_login else ""
    if not why:
        try:
            lookup = github_app.lookup_org_membership(
                token, org.github_login, user.github_login, absent_needs_scope_proof=True
            )
        except Exception:  # noqa: BLE001 -- best-effort; must never block login
            logger.warning(
                "Could not re-verify the PAT-linked membership of user %s in %s", user.id, org.github_login, exc_info=True
            )
            why = "github_lookup_failed"
        else:
            verified = lookup.state != "unknown"
            why = "" if verified else "membership_not_visible_to_the_saved_pat"
            if lookup.state == "active":
                # The login may now belong to a different GitHub org than the one this Clevis org was connected as:
                # a role in that other org is no grant for this one. When our org's id is known the lookup must
                # report the same id (a response without one proves nothing); an org with no recorded id (older
                # rows) cannot be compared, so its role is accepted.
                same_org = org.github_org_id is None or lookup.org_id == org.github_org_id
                gh_role = lookup.role if same_org else None
    if not verified:
        if user_token_role != "member":
            # Nothing shows the grant is gone (a 404 to a token that could not see it proves nothing), so the row
            # stays. It must not do so silently: a fine-grained PAT can never prove absence, and an admin who left
            # the org would keep this role. Leave a trace org admins can see, and say how to fix it in the docs.
            set_session_tenant(db, org.tenant_id)
            _audit(db, user, "membership.pat_unverified", org, {"reason": why or "unknown", "role": membership.role})
            return
        gh_role = "member"
    set_session_tenant(db, org.tenant_id)
    if gh_role is None:
        if _is_last_admin(db, org, membership):
            _audit(db, user, "membership.github_revoke_refused", org, {"reason": "pat_reverify", "refused": "last_admin"})
            return
        org_membership_repo.delete(db, org_id=org.id, user_id=user.id)
        _audit(db, user, "membership.github_revoked", org, {"previous_role": membership.role, "via": "saved_pat"})
    elif gh_role == "member" and membership.role != "member":
        if _is_last_admin(db, org, membership):
            _audit(db, user, "membership.github_demote_refused", org, {"reason": "pat_reverify", "refused": "last_admin"})
            return
        org_membership_repo.update_role(db, org_id=org.id, user_id=user.id, role="member")
        _audit(db, user, "membership.github_demoted", org, {"role": "member", "via": "saved_pat"})


def _is_last_admin(db: Session, org: Org, membership) -> bool:
    """True when removing or demoting this membership would leave the org with no admin (GitHub stays the
    source of truth for who is an admin, but never at the price of an org nobody can manage). The admin
    rows stay locked through the caller's delete/update that follows."""
    return membership.role == "admin" and tenant_repo.count_admins_locked(db, org.tenant_id) <= 1


def _audit(db: Session, user: User, action: str, org: Org, payload: dict) -> None:
    audit_repo.write(db, user.email, action, org.github_login, payload, tenant_id=org.tenant_id)
