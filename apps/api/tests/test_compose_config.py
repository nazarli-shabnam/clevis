"""Regression test for #2388: docker-compose services must not pin host-global container_name values.

A fixed `container_name` (db, redis, api, ...) collides with any unrelated container of that name
on the host or with a second checkout, making `docker compose up` fail with a name Conflict.
Services already resolve each other by service name.
"""

from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[3]


def test_docker_compose_services_do_not_set_container_name():
    compose = yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert services
    names = {svc: cfg.get("container_name") for svc, cfg in services.items() if cfg and "container_name" in cfg}
    assert names == {}
