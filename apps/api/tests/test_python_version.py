"""One Python minor everywhere: the images, the lock compiler and CI must agree.

The lock files are resolved for one interpreter, and the images install them; a Dockerfile
that ships a different minor than CI tests resolves environment markers for the wrong one.
"""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]


def _one(pattern: str, text: str, source: str) -> str:
    matches = set(re.findall(pattern, text))
    assert len(matches) == 1, f"{source}: expected one Python version, found {matches}"
    return matches.pop()


def test_dockerfiles_compile_script_and_ci_agree_on_python_minor():
    versions = {}
    for app in ("api", "worker"):
        versions[f"apps/{app}/Dockerfile"] = _one(
            r"FROM python:(3\.\d+)-",
            (_ROOT / "apps" / app / "Dockerfile").read_text(encoding="utf-8"),
            f"apps/{app}/Dockerfile",
        )
    versions["scripts/compile-requirements.sh"] = _one(
        r'IMAGE="python:(3\.\d+)-',
        (_ROOT / "scripts" / "compile-requirements.sh").read_text(encoding="utf-8"),
        "scripts/compile-requirements.sh",
    )
    versions[".github/workflows/ci.yml"] = _one(
        r'python-version: "(3\.\d+)"',
        (_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"),
        ".github/workflows/ci.yml",
    )
    assert len(set(versions.values())) == 1, versions
