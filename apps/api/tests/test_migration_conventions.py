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
GRANDFATHERED_FILES: frozenset[tuple[str, str]] = frozenset(
    {
        ("0103a_worker_update_repo_events_delivery_id.py", "0103a"),
    }
)


def _target_binds_name(target: ast.AST, name: str) -> bool:
    if isinstance(target, ast.Name):
        return target.id == name
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(_target_binds_name(elt, name) for elt in target.elts)
    if isinstance(target, ast.Starred):
        return _target_binds_name(target.value, name)
    return False


def _pattern_binds_name(pattern: ast.pattern, name: str) -> bool:
    if isinstance(pattern, ast.MatchAs):
        return pattern.name == name or (
            pattern.pattern is not None and _pattern_binds_name(pattern.pattern, name)
        )
    if isinstance(pattern, ast.MatchStar):
        return pattern.name == name
    if isinstance(pattern, ast.MatchMapping):
        return pattern.rest == name or any(
            _pattern_binds_name(sub, name) for sub in pattern.patterns
        )
    if isinstance(pattern, (ast.MatchSequence, ast.MatchOr)):
        return any(_pattern_binds_name(sub, name) for sub in pattern.patterns)
    if isinstance(pattern, ast.MatchClass):
        return any(_pattern_binds_name(sub, name) for sub in pattern.patterns) or any(
            _pattern_binds_name(sub, name) for sub in pattern.kwd_patterns
        )
    return False


def _expr_has_named_binding(node: ast.AST, name: str) -> bool:
    # Do not descend into nested function/class/lambda scopes.
    # Comprehensions intentionally stay traversed because `:=` binds in the enclosing scope.
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return False
    if isinstance(node, ast.NamedExpr) and node.target.id == name:
        return True
    return any(_expr_has_named_binding(child, name) for child in ast.iter_child_nodes(node))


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
                if _expr_has_named_binding(node.value, "revision"):
                    assignments.append(None)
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
                    elif _target_binds_name(target, "revision"):
                        assignments.append(None)
            elif isinstance(node, ast.AnnAssign):
                if node.value is not None and _expr_has_named_binding(node.value, "revision"):
                    assignments.append(None)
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
                if _expr_has_named_binding(node.value, "revision"):
                    assignments.append(None)
                if isinstance(node.target, ast.Name) and node.target.id == "revision":
                    assignments.append(None)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    if bound == "revision":
                        assignments.append(None)
            elif isinstance(node, ast.If):
                if _expr_has_named_binding(node.test, "revision"):
                    assignments.append(None)
                _visit_statements(node.body, conditional=True)
                _visit_statements(node.orelse, conditional=True)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                if _expr_has_named_binding(node.iter, "revision"):
                    assignments.append(None)
                if _target_binds_name(node.target, "revision"):
                    assignments.append(None)
                _visit_statements(node.body, conditional=True)
                _visit_statements(node.orelse, conditional=True)
            elif isinstance(node, ast.While):
                if _expr_has_named_binding(node.test, "revision"):
                    assignments.append(None)
                _visit_statements(node.body, conditional=True)
                _visit_statements(node.orelse, conditional=True)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if _expr_has_named_binding(item.context_expr, "revision"):
                        assignments.append(None)
                    if item.optional_vars is not None and _target_binds_name(
                        item.optional_vars, "revision"
                    ):
                        assignments.append(None)
                _visit_statements(node.body, conditional=True)
            elif isinstance(node, (ast.Try, ast.TryStar)):
                _visit_statements(node.body, conditional=True)
                for handler in node.handlers:
                    if handler.name == "revision":
                        assignments.append(None)
                    _visit_statements(handler.body, conditional=True)
                _visit_statements(node.orelse, conditional=True)
                _visit_statements(node.finalbody, conditional=True)
            elif isinstance(node, ast.Match):
                if _expr_has_named_binding(node.subject, "revision"):
                    assignments.append(None)
                for case in node.cases:
                    if _pattern_binds_name(case.pattern, "revision"):
                        assignments.append(None)
                    if case.guard is not None and _expr_has_named_binding(
                        case.guard, "revision"
                    ):
                        assignments.append(None)
                    _visit_statements(case.body, conditional=True)
            elif isinstance(node, ast.Expr):
                if _expr_has_named_binding(node.value, "revision"):
                    assignments.append(None)

    _visit_statements(tree.body, conditional=False)
    return assignments


def find_invalid_revisions(
    versions_dir: Path,
    allowlist: frozenset[str] = GRANDFATHERED_REVISIONS,
    allowed_files: frozenset[tuple[str, str]] = GRANDFATHERED_FILES,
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
        if rev not in allowlist and not REVISION_ID_RE.match(rev):
            violations.append(
                f"{path.name}: revision {rev!r} does not match ^\\d{{4}}(?:_|$)"
            )
        if (path.name, rev) not in allowed_files and not REVISION_ID_RE.match(path.stem):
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
        'revision = "0200"\nif True:\n    revision = "0200a"\ndown_revision = "0199"\n',
        encoding="utf-8",
    )
    violations = find_invalid_revisions(tmp_path)
    assert violations, "Expected conditional revision assignment to be rejected"
    assert any("multiple top-level" in v for v in violations)


@pytest.mark.parametrize(
    "label,extra",
    [
        ("tuple", 'revision, down_revision = "0200a", "0199"\n'),
        ("for_target", 'for revision in ("0200a",):\n    pass\n'),
        ("with_alias", 'with object() as revision:\n    pass\n'),
        ("walrus", 'if (revision := "0200a"):\n    pass\n'),
        ("comp_walrus", '[(revision := "0200a") for _ in range(1)]\n'),
        ("match_capture", 'match "0200a":\n    case revision:\n        pass\n'),
        ("match_guard", 'match 1:\n    case _ if (revision := "0200a"):\n        pass\n'),
        ("import_alias", "from os import name as revision\n"),
    ],
)
def test_other_module_level_rebindings_are_rejected(
    tmp_path: Path, label: str, extra: str
) -> None:
    bad = tmp_path / f"0200_{label}_rebinding.py"
    bad.write_text(f'revision = "0200"\ndown_revision = "0199"\n{extra}', encoding="utf-8")
    violations = find_invalid_revisions(tmp_path)
    assert violations, f"Expected {label} rebinding to be rejected"
    assert any("multiple top-level" in v for v in violations)


def test_non_grandfathered_filename_cannot_borrow_allowlisted_revision(
    tmp_path: Path,
) -> None:
    bad = tmp_path / "0200a_foo.py"
    bad.write_text('revision = "0103a"\ndown_revision = "0102"\n', encoding="utf-8")
    violations = find_invalid_revisions(tmp_path)
    assert violations, "Expected non-grandfathered filename with allowlisted revision to fail"
    assert any("filename stem" in v for v in violations)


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
