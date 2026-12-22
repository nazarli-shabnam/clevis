"""Enforce Alembic migration naming and single-head conventions (#2039).

`AGENTS.md` asks contributors to use zero-padded 4-digit revision prefixes and
avoid parallel-PR head collisions. This test enforces both rules automatically
without requiring a running PostgreSQL instance:

1. Every revision ID (and filename prefix) in `apps/api/alembic/versions/`
   matches `^\\d{4}$` or `^\\d{4}_`, except grandfathered revisions listed in
   `GRANDFATHERED_REVISIONS`.
2. Alembic reports exactly one head revision.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

API_DIR = Path(__file__).resolve().parents[1]
ALEMBIC_INI = API_DIR / "alembic.ini"
VERSIONS_DIR = API_DIR / "alembic" / "versions"

REVISION_ID_RE = re.compile(r"^\d{4}(?:_|$)")

# Grandfathered non-4-digit revisions already applied in deployed environments.
# Do not add new entries here; renumber conflicting parallel migrations instead.
GRANDFATHERED_REVISIONS: frozenset[str] = frozenset(
    {
        # Split from a 0103 collision between #1857 and #1385 (see file docstring).
        "0103a",
    }
)


def _extract_revision_assignments(path: Path) -> list[str | None]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    assignments: list[str | None] = []

    def _visit_statements(stmts: list[ast.stmt], conditional: bool) -> None:
        for node in stmts:
            # Never descend into function/class bodies: local bindings do not
            # set the Alembic module-level `revision` attribute.
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "revision":
                        if (
                            not conditional
                            and isinstance(node.value, ast.Constant)
                            and isinstance(node.value.value, str)
                        ):
                            assignments.append(node.value.value)
                        else:
                            assignments.append(None)
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == "revision":
                    if (
                        not conditional
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)
                    ):
                        assignments.append(node.value.value)
                    else:
                        assignments.append(None)
            elif isinstance(node, ast.AugAssign):
                if isinstance(node.target, ast.Name) and node.target.id == "revision":
                    assignments.append(None)
            elif isinstance(node, ast.If):
                _visit_statements(node.body, conditional=True)
                _visit_statements(node.orelse, conditional=True)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                _visit_statements(node.body, conditional=True)
                _visit_statements(node.orelse, conditional=True)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                _visit_statements(node.body, conditional=True)
            elif isinstance(node, (ast.Try, ast.TryStar)):
                _visit_statements(node.body, conditional=True)
                for handler in node.handlers:
                    _visit_statements(handler.body, conditional=True)
                _visit_statements(node.orelse, conditional=True)
                _visit_statements(node.finalbody, conditional=True)
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    _visit_statements(case.body, conditional=True)

    _visit_statements(tree.body, conditional=False)
    return assignments


def find_invalid_revisions(
    versions_dir: Path,
    allowlist: frozenset[str] = GRANDFATHERED_REVISIONS,
) -> list[str]:
    """Return human-readable violations for non-conforming migration files."""
    violations: list[str] = []
    for path in sorted(versions_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        assignments = _extract_revision_assignments(path)
        if len(assignments) == 0:
            violations.append(f"{path.name}: missing string `revision` assignment")
            continue
        if len(assignments) > 1:
            violations.append(
                f"{path.name}: multiple top-level `revision` assignments ({len(assignments)})"
            )
            continue
        rev = assignments[0]
        if rev is None:
            violations.append(f"{path.name}: missing string `revision` assignment")
            continue
        if rev in allowlist:
            continue
        if not REVISION_ID_RE.match(rev):
            violations.append(
                f"{path.name}: revision {rev!r} does not match ^\\d{{4}}(?:_|$)"
            )
        if not REVISION_ID_RE.match(path.stem):
            violations.append(
                f"{path.name}: filename stem {path.stem!r} does not match ^\\d{{4}}(?:_|$)"
            )
    return violations


def find_alembic_heads(script_location: Path) -> tuple[str, ...]:
    """Return Alembic head revisions for `script_location` without a DB connection."""
    cfg = Config()
    cfg.set_main_option("script_location", str(script_location))
    script = ScriptDirectory.from_config(cfg)
    return script.get_heads()


def test_migration_revision_ids_use_four_digit_prefixes() -> None:
    violations = find_invalid_revisions(VERSIONS_DIR)
    assert not violations, "Invalid Alembic revision IDs:\n" + "\n".join(violations)


def assert_single_head(heads: tuple[str, ...]) -> None:
    assert len(heads) == 1, f"Expected exactly 1 Alembic head, found {len(heads)}: {heads}"


def test_alembic_has_single_head() -> None:
    assert_single_head(find_alembic_heads(API_DIR / "alembic"))


def test_invalid_revision_id_is_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "0200_bad_example.py"
    bad.write_text(
        'revision = "0200a"\ndown_revision = "0199"\n',
        encoding="utf-8",
    )
    violations = find_invalid_revisions(tmp_path)
    assert violations, "Expected 0200a to be rejected"
    assert any("revision '0200a'" in v for v in violations)


def test_repeated_revision_assignment_is_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "0200_repeated_revision.py"
    bad.write_text(
        'revision = "0200"\nrevision = "0200a"\ndown_revision = "0199"\n',
        encoding="utf-8",
    )
    violations = find_invalid_revisions(tmp_path)
    assert violations, "Expected repeated revision assignment to be rejected"
    assert any("multiple top-level" in v for v in violations)


def test_augmented_revision_assignment_is_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "0200_augmented_revision.py"
    bad.write_text(
        'revision = "0200"\nrevision += "a"\ndown_revision = "0199"\n',
        encoding="utf-8",
    )
    violations = find_invalid_revisions(tmp_path)
    assert violations, "Expected augmented revision assignment to be rejected"
    assert any("multiple top-level" in v for v in violations)


def test_conditional_revision_assignment_is_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "0200_conditional_revision.py"
    bad.write_text(
        'if True:\n    revision = "0200a"\ndown_revision = "0199"\n',
        encoding="utf-8",
    )
    violations = find_invalid_revisions(tmp_path)
    assert violations, "Expected conditional revision assignment to be rejected"
    assert any("missing string" in v for v in violations)


def test_function_local_revision_is_ignored(tmp_path: Path) -> None:
    good = tmp_path / "0200_valid_with_helper.py"
    good.write_text(
        'revision = "0200"\ndown_revision = "0199"\n\ndef helper():\n    revision = "bad"\n    return revision\n',
        encoding="utf-8",
    )
    violations = find_invalid_revisions(tmp_path)
    assert not violations, f"Unexpected violations: {violations}"


def test_multiple_heads_are_rejected(tmp_path: Path) -> None:
    alembic_dir = tmp_path / "alembic"
    versions = alembic_dir / "versions"
    versions.mkdir(parents=True)
    (versions / "0001_base.py").write_text(
        'revision = "0001"\ndown_revision = None\n',
        encoding="utf-8",
    )
    (versions / "0002_branch_a.py").write_text(
        'revision = "0002"\ndown_revision = "0001"\n',
        encoding="utf-8",
    )
    (versions / "0003_branch_b.py").write_text(
        'revision = "0003"\ndown_revision = "0001"\n',
        encoding="utf-8",
    )

    heads = find_alembic_heads(alembic_dir)
    assert len(heads) == 2
    with pytest.raises(AssertionError, match="Expected exactly 1 Alembic head"):
        assert_single_head(heads)
