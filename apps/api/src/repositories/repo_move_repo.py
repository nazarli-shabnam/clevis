"""Remembered repository moves (``repo_move_edges``), keyed by GitHub's stable repo id. Callers set the tenant
context first (RLS) and commit; nothing here commits. Names are lowercase ``owner/name``."""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

def record(db: Session, tenant_id: int, repo_id: int, old: str, new: str, moved_at: datetime | None = None) -> str:
    """Store the move ``old -> new`` and return the name the repository ends up at once every move recorded so
    far for it is followed, so a move delivered after a later one still lands on the final name.

    ``moved_at`` is when GitHub moved it (the event's ``repository.updated_at``). With it, moves are ordered by
    when they happened, so a move back to an earlier name wins over the stale edges its chain loops through
    (``api -> service -> core -> api`` ends at ``api``, not at ``service``). Without it the edges carry only
    their insert time, which says nothing about an out-of-order delivery, so the walk follows names alone.

    The same ``old`` name can be the start of two moves (``api -> service`` at t1, ``api -> core`` at t3): only a
    newer dated delivery replaces the edge, so a late (or redelivered) t1 cannot pull the walk back to t1's
    target. A delivery without a GitHub time never replaces a dated edge, since it cannot be ordered against it."""
    # Serialise moves per tenant until the caller commits, so a concurrent delivery reads this edge.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('repo_move_edges'), :t)"), {"t": tenant_id})
    db.execute(
        text(
            """
            INSERT INTO repo_move_edges (tenant_id, github_repo_id, old_name, new_name, created_at)
            VALUES (:t, :r, :old, :new, COALESCE(CAST(:moved_at AS timestamptz), clock_timestamp()))
            ON CONFLICT (tenant_id, github_repo_id, old_name)
            DO UPDATE SET new_name = EXCLUDED.new_name, created_at = EXCLUDED.created_at
            WHERE CAST(:moved_at AS timestamptz) IS NOT NULL
              AND repo_move_edges.created_at < EXCLUDED.created_at
            """
        ),
        {"t": tenant_id, "r": repo_id, "old": old, "new": new, "moved_at": moved_at},
    )
    rows = db.execute(
        text("SELECT old_name, new_name, created_at FROM repo_move_edges WHERE tenant_id = :t AND github_repo_id = :r"),
        {"t": tenant_id, "r": repo_id},
    ).all()
    if moved_at is None:
        # Only insert times, which mirror delivery rather than GitHub's order: follow names alone, as before.
        # The edge set is finite and `seen` grows each hop, so this ends without a hop cap (a cap returned a
        # mid-chain name).
        edges = {old_name: new_name for old_name, new_name, _ in rows}
        seen, name = {old}, old
        while (nxt := edges.get(name)) is not None and nxt not in seen:
            seen.add(nxt)
            name = nxt
        return name
    # Follow only moves made after the one that led here; the earliest such move is the next link of the chain.
    moves: dict[str, list[tuple[datetime, str]]] = {}
    for old_name, new_name, created_at in rows:
        moves.setdefault(old_name, []).append((created_at, new_name))
    seen = {new}
    name, at = new, moved_at
    while True:
        newer = [(created_at, nxt) for created_at, nxt in moves.get(name, ()) if created_at > at and nxt not in seen]
        if not newer:
            return name
        at, name = min(newer)
        seen.add(name)


def last_known_name(db: Session, tenant_id: int, repo_id: int) -> str | None:
    """The repo's name after its most recent recorded move (the newest target that was never moved away
    from; in a rename-back loop every target was moved away from, so the newest target), or None for a repo with no recorded move: nothing then says what a transfer started from."""
    return db.execute(
        text(
            """
            SELECT new_name FROM repo_move_edges e
            WHERE tenant_id = :t AND github_repo_id = :r
            ORDER BY NOT EXISTS (
                SELECT 1 FROM repo_move_edges o
                WHERE o.tenant_id = e.tenant_id AND o.github_repo_id = e.github_repo_id AND o.old_name = e.new_name
              ) DESC, created_at DESC LIMIT 1
            """
        ),
        {"t": tenant_id, "r": repo_id},
    ).scalar()


def current_name(db: Session, tenant_id: int, name: str, since: datetime) -> str:
    """The lowercase ``owner/name`` that ``name``, as used at ``since``, has moved to (itself if it has not). Only
    later moves count, so a repo that reuses a freed name keeps it."""
    current = name.lower()
    moves = db.execute(
        text("SELECT old_name, new_name FROM repo_move_edges WHERE tenant_id = :t AND created_at > :since ORDER BY created_at"),
        {"t": tenant_id, "since": since},
    )
    for old, new in moves:
        if old == current:
            current = new
    return current


def former_names(db: Session, tenant_id: int, names: list[str]) -> list[tuple[str, datetime]]:
    """``(old name, moved at)`` for every move that ended, directly or through later moves, at one of ``names``."""
    targets = {n.lower() for n in names}
    found = []
    moves = db.execute(
        text("SELECT old_name, new_name, created_at FROM repo_move_edges WHERE tenant_id = :t ORDER BY created_at DESC"),
        {"t": tenant_id},
    )
    for old, new, moved_at in moves:
        if new in targets:
            targets.add(old)
            found.append((old, moved_at))
    return found
