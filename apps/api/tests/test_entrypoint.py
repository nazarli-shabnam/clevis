"""apps/api/entrypoint.sh: settings it hands to uvicorn."""

import ipaddress
import re
from pathlib import Path

_ENTRYPOINT = Path(__file__).resolve().parents[1] / "entrypoint.sh"


def _default_forwarded_allow_ips() -> list[str]:
    match = re.search(r'^_default_forwarded_allow_ips="([^"]*)"$', _ENTRYPOINT.read_text(), re.MULTILINE)
    assert match, "entrypoint.sh no longer defines _default_forwarded_allow_ips"
    return match.group(1).split(",")


def test_forwarded_headers_are_not_trusted_from_every_peer_by_default():
    # '*' let any peer that reaches the API set the client IP used by rate limits, audit and session rows.
    entries = _default_forwarded_allow_ips()
    assert "*" not in entries
    networks = [ipaddress.ip_network(e) for e in entries]
    assert all(n.is_private for n in networks)
    # A proxy on a Docker bridge network (172.16.0.0/12 or 192.168.0.0/16 pools) is still trusted.
    for proxy in ("172.18.0.2", "192.168.16.3", "127.0.0.1"):
        assert any(ipaddress.ip_address(proxy) in n for n in networks)
    assert not any(ipaddress.ip_address("203.0.113.7") in n for n in networks)


def test_uvicorn_uses_the_default_only_when_forwarded_allow_ips_is_unset():
    assert '--forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-$_default_forwarded_allow_ips}"' in _ENTRYPOINT.read_text()
