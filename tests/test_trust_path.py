"""المسار الكامل للثقة: البوّابة على route حقيقي، و `/api/diag` لازم تطابقها.

`/api/i18n/fr` route عادية تحت `check_api_access` (ماشي `/api/diag` اللي
مستثناة عن قصد)، فـ قرارها هو قرار المنصّة: 200 = الـ peer عدّى، 403 = تبلوكّا.
كل حالة تتمرّن على الزوز و نقارنو، باش ما يولّيش فمّا مسار ثاني يتباعد.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from core import security

PROTECTED = "/api/i18n/fr"

# هيدرات Cloudflare كاملة: Cf-Connecting-IP + Cf-Access-Jwt-Assertion + X-Forwarded-For
CF_HEADERS = {
    "CF-Connecting-IP": "41.226.10.7",
    "Cf-Access-Jwt-Assertion": "eyJhbGciOi.test.token",
    "X-Forwarded-For": "41.226.10.7",
}


def _client(server, peer: str) -> TestClient:
    return TestClient(server.app, client=(peer, 50000))


def _verdict(server, peer: str, headers: dict):
    """قرار البوّابة على route محمي + قاعدة `/api/diag` لنفس الطلب بالضبط."""
    protected = _client(server, peer).get(PROTECTED, headers=headers)
    diag = _client(server, peer).get("/api/diag", headers=headers).json()
    # ما فمّاش مسار ثاني: نفس الطلب = نفس الحكم
    assert diag["trusted"] is (protected.status_code == 200), (peer, diag, protected.status_code)
    return protected.status_code, diag


@pytest.mark.parametrize("peer", ["172.17.0.2", "172.31.9.9", "10.0.0.5", "10.1.2.3"])
def test_tunnel_peer_with_cloudflare_headers_passes_a_protected_route(server, peer):
    status, diag = _verdict(server, peer, CF_HEADERS)
    assert status == 200, peer
    assert diag["rule"] == "trusted_networks+cloudflare"
    assert diag["peer"] == peer
    assert diag["client_ip"] == "41.226.10.7"


@pytest.mark.parametrize("peer", ["203.0.113.5", "41.226.10.7"])
def test_public_peer_with_forged_cloudflare_headers_is_403(server, peer):
    status, diag = _verdict(server, peer, CF_HEADERS)
    assert status == 403, peer
    assert diag["rule"] == "blocked"
    assert diag["cloudflare_evidence"] is True
    # الهيدرات ما تتصدّقش: IP الزائر يبقى الـ peer
    assert diag["client_ip"] == peer


@pytest.mark.parametrize(
    "peer, expected",
    [
        ("172.17.0.2", 200),  # داخل 172.16.0.0/12
        ("172.20.5.1", 200),  # داخل /12 (endpoint متاع الشبكة)
        ("172.31.255.254", 200),  # آخر /12
        ("10.1.2.3", 200),  # داخل 10.0.0.0/8
        ("172.32.0.1", 403),  # خارج /12
        ("172.15.255.255", 403),  # قبل /12
        ("11.0.0.1", 403),  # خارج 10/8
    ],
)
def test_cidr_prefix_boundaries_decide_the_gate_and_diag(server, peer, expected):
    status, diag = _verdict(server, peer, CF_HEADERS)
    assert status == expected, peer
    assert diag["rule"] == ("trusted_networks+cloudflare" if expected == 200 else "blocked")


@pytest.mark.parametrize("peer", ["::ffff:172.17.0.2", "::ffff:10.1.2.3"])
def test_ipv6_mapped_tunnel_peer_is_judged_like_its_ipv4_address(server, peer):
    """uvicorn على `::` يعطي `::ffff:172.17.0.2` — نفس القرار متاع 172.17.0.2."""
    status, diag = _verdict(server, peer, CF_HEADERS)
    assert status == 200, peer
    assert diag["rule"] == "trusted_networks+cloudflare"


def test_ipv6_mapped_loopback_is_loopback(server):
    status, diag = _verdict(server, "::ffff:127.0.0.1", {})
    assert status == 200
    assert diag["rule"] == "loopback"


def test_matching_is_prefix_based_not_string_equality():
    assert security._matches("172.17.0.2", ["172.16.0.0/12"])
    assert security._matches("10.1.2.3", ["10.0.0.0/8"])
    assert security._matches("172.20.5.1", ["172.16.0.0/12"])
    assert security._matches("::ffff:10.1.2.3", ["10.0.0.0/8"])
    assert not security._matches("172.32.0.1", ["172.16.0.0/12"])
    assert not security._matches("11.0.0.1", ["10.0.0.0/8"])
    # بلا ما نخلطو العائلات: v6 ما يطابقش شبكة v4
    assert not security._matches("fd00::1", ["10.0.0.0/8"])
