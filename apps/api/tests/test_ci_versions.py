"""One Bun version and one Redis image tag everywhere: images and CI must agree.

CI runs UI checks and E2E tests with Bun and API tests against Redis; drifting behind
apps/ui/Dockerfile or docker-compose.yml means CI exercises different versions than ship.
"""

import re
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[3]


def _one(pattern: str, text: str, source: str) -> str:
    matches = set(re.findall(pattern, text))
    assert len(matches) == 1, f"{source}: expected one match, found {matches}"
    return matches.pop()


def _redis_tag(image: object, source: str) -> str:
    assert isinstance(image, str), f"{source}: expected string image, found {image!r}"
    match = re.fullmatch(r"(redis:[^\s@]+)(?:@sha256:[0-9a-f]{64})?", image.strip())
    assert match, f"{source}: cannot read redis image {image!r}"
    return match.group(1)


def _ci_bun_versions(workflow: dict) -> dict[str, str]:
    versions: dict[str, str] = {}
    for job_id, job in (workflow.get("jobs") or {}).items():
        for idx, step in enumerate((job or {}).get("steps") or [], start=1):
            uses = str((step or {}).get("uses") or "")
            raw_with = (step or {}).get("with")
            has_bun_input = isinstance(raw_with, dict) and "bun-version" in raw_with
            if not (uses.startswith("oven-sh/setup-bun") or has_bun_input):
                continue
            label = f".github/workflows/ci.yml:{job_id}[step {idx}]"
            assert has_bun_input, f"{label}: setup-bun step is missing with.bun-version"
            raw = raw_with["bun-version"]
            assert isinstance(raw, str) and re.fullmatch(r"\d+\.\d+\.\d+", raw.strip()), (
                f"{label}: expected X.Y.Z bun-version string, found {raw!r}"
            )
            versions[label] = raw.strip()
    assert versions, "ci.yml: no oven-sh/setup-bun step found"
    return versions


def test_dockerfile_and_ci_agree_on_bun_version():
    versions = {
        "apps/ui/Dockerfile": _one(
            r"FROM oven/bun:(\d+\.\d+\.\d+)-",
            (_ROOT / "apps" / "ui" / "Dockerfile").read_text(encoding="utf-8"),
            "apps/ui/Dockerfile",
        )
    }
    ci = yaml.safe_load((_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    versions.update(_ci_bun_versions(ci))
    assert len(set(versions.values())) == 1, versions


def test_ci_bun_versions_catches_missing_with_and_flow_map_drift():
    missing_with = {
        "jobs": {
            "ui": {"steps": [{"uses": "oven-sh/setup-bun@v2"}]},
            "e2e": {"steps": [{"uses": "oven-sh/setup-bun@v2", "with": {"bun-version": "1.5.0"}}]},
        }
    }
    try:
        _ci_bun_versions(missing_with)
    except AssertionError as exc:
        assert "missing with.bun-version" in str(exc)
    else:
        raise AssertionError("expected missing with.bun-version to fail")

    flow_drift = yaml.safe_load(
        "jobs:\n"
        "  ui:\n"
        "    steps:\n"
        "      - uses: oven-sh/setup-bun@v2\n"
        "        with: {bun-version: 1.4.5}\n"
        "  e2e:\n"
        "    steps:\n"
        "      - uses: oven-sh/setup-bun@v2\n"
        "        with:\n"
        "          bun-version: 1.5.0\n"
    )
    parsed = _ci_bun_versions(flow_drift)
    assert len(set(parsed.values())) == 2, parsed


def test_compose_and_ci_agree_on_redis_image():
    compose = yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    compose_redis = {
        f"docker-compose.yml:{svc}": _redis_tag((cfg or {}).get("image"), f"docker-compose.yml:{svc}")
        for svc, cfg in (compose.get("services") or {}).items()
        if svc == "redis" or str((cfg or {}).get("image") or "").startswith("redis:")
    }
    assert compose_redis, "docker-compose.yml: no redis service found"

    ci = yaml.safe_load((_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    ci_redis = {
        f".github/workflows/ci.yml:{job_id}.{svc}": _redis_tag(
            (cfg or {}).get("image"), f".github/workflows/ci.yml:{job_id}.{svc}"
        )
        for job_id, job in (ci.get("jobs") or {}).items()
        for svc, cfg in ((job or {}).get("services") or {}).items()
        if svc == "redis" or str((cfg or {}).get("image") or "").startswith("redis:")
    }
    assert ci_redis, "ci.yml: no redis service found"

    images = {**compose_redis, **ci_redis}
    assert len(set(images.values())) == 1, images
