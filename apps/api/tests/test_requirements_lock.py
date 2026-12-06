"""The hash-pinned lock files the images install from (scripts/compile-requirements.sh) must agree with the
direct pins in requirements.txt, so a version bump that forgot to regenerate them fails here, not in production."""

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]


def _pins(path: Path) -> dict[str, str]:
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==([^\s;#]+)", line)
        if match:
            pins[match.group(1).lower().replace("_", "-")] = match.group(2)
    return pins


@pytest.mark.parametrize("app", ["api", "worker"])
def test_the_lock_matches_the_direct_pins_and_every_entry_has_hashes(app):
    direct = _pins(_ROOT / "apps" / app / "requirements.txt")
    lock_text = (_ROOT / "apps" / app / "requirements.lock").read_text(encoding="utf-8")
    locked = _pins(_ROOT / "apps" / app / "requirements.lock")
    assert direct, "found no pins in requirements.txt: the parser is broken"
    stale = {name: (version, locked.get(name)) for name, version in direct.items() if locked.get(name) != version}
    assert not stale, f"requirements.lock is out of date for {stale}: run sh scripts/compile-requirements.sh"
    # Every locked package carries at least one hash (pip --require-hashes refuses the file otherwise).
    for block in re.split(r"\n(?=[A-Za-z0-9_.\-]+==)", lock_text)[1:]:
        assert "--hash=sha256:" in block, block.splitlines()[0]


def test_the_local_packages_build_tools_are_locked_with_hashes():
    lock = (_ROOT / "packages" / "checks" / "build-requirements.lock").read_text(encoding="utf-8")
    assert _pins(_ROOT / "packages" / "checks" / "build-requirements.txt").items() <= _pins(
        _ROOT / "packages" / "checks" / "build-requirements.lock"
    ).items(), "build-requirements.lock is out of date: run sh scripts/compile-requirements.sh"
    assert lock.count("--hash=sha256:") >= 2


def test_both_images_install_only_hash_checked_packages():
    for app in ("api", "worker"):
        dockerfile = (_ROOT / "apps" / app / "Dockerfile").read_text(encoding="utf-8")
        assert "--require-hashes -r requirements.lock" in dockerfile
        assert "--require-hashes -r /app/packages/checks/build-requirements.lock" in dockerfile
        assert "--no-build-isolation --no-deps /app/packages/checks" in dockerfile
