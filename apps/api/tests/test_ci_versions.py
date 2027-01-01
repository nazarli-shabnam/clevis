"""One Bun version and one Redis image tag everywhere: images and CI must agree.

CI runs UI checks and E2E tests with Bun and API tests against Redis; drifting behind
apps/ui/Dockerfile or docker-compose.yml means CI exercises different versions than ship.
"""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]


def _one(pattern: str, text: str, source: str) -> str:
    matches = set(re.findall(pattern, text))
    assert len(matches) == 1, f"{source}: expected one match, found {matches}"
    return matches.pop()


def _redis_images(text: str, source: str) -> list[str]:
    raw_images = re.findall(r"^\s*image:\s*(.*)$", text, re.MULTILINE)
    redis_lines = [raw for raw in raw_images if raw.strip().lstrip("'\"").startswith("redis:")]
    assert redis_lines, f"{source}: no redis image found"
    tags = []
    for raw in redis_lines:
        match = re.fullmatch(
            r"""(["']?)(redis:[^\s@#'"]+)(?:@sha256:[0-9a-f]{64})?\1\s*(?:#.*)?""",
            raw.strip(),
        )
        assert match, f"{source}: cannot read redis image {raw.strip()!r}"
        tags.append(match.group(2))
    return tags


def test_dockerfile_and_ci_agree_on_bun_version():
    versions = {
        "apps/ui/Dockerfile": _one(
            r"FROM oven/bun:(\d+\.\d+\.\d+)-",
            (_ROOT / "apps" / "ui" / "Dockerfile").read_text(encoding="utf-8"),
            "apps/ui/Dockerfile",
        )
    }
    ci = (_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    # Every `bun-version` input counts: one this cannot read must fail, not be skipped.
    inputs = re.findall(r"^\s*bun-version:(.*)$", ci, re.MULTILINE)
    assert inputs, "ci.yml: no bun-version input found"
    for index, raw in enumerate(inputs):
        match = re.fullmatch(r"""\s*(["']?)(\d+\.\d+\.\d+)\1\s*(?:#.*)?""", raw)
        assert match, f"ci.yml: cannot read bun-version input {raw.strip()!r}"
        versions[f".github/workflows/ci.yml #{index + 1}"] = match.group(2)
    assert len(set(versions.values())) == 1, versions


def test_compose_and_ci_agree_on_redis_image():
    compose_tags = set(
        _redis_images(
            (_ROOT / "docker-compose.yml").read_text(encoding="utf-8"),
            "docker-compose.yml",
        )
    )
    assert len(compose_tags) == 1, f"docker-compose.yml: expected one redis image, found {compose_tags}"
    images = {"docker-compose.yml": compose_tags.pop()}
    ci = (_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for index, tag in enumerate(_redis_images(ci, ".github/workflows/ci.yml")):
        images[f".github/workflows/ci.yml #{index + 1}"] = tag
    assert len(set(images.values())) == 1, images
