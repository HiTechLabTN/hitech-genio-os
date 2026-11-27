"""المسار الكامل للثقة: البوّابة على route حقيقي، و `/api/diag` لازم تطابقها.

`/api/i18n/fr` route عادية تحت `check_api_access` (ماشي `/api/diag` اللي
مستثناة عن قصد)، فـ قرارها هو قرار المنصّة: 200 = الـ peer عدّى، 403 = تبلوكّا.
كل حالة تتمرّن على الزوز و نقارنو، باش ما يولّيش فمّا مسار ثاني يتباعد.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

PROTECTED = "/api/i18n/fr"
CF_IP = "41.226.10.7"


@pytest.fixture(autouse=True)
def _header_only_trust(legacy_header_trust):
    """هالملف يختبر قاعدة الشبكة + الهيدرات في الوضع header_only."""
    return legacy_header_trust

# هيدرات Cloudflare كاملة. X-Forwarded-For بعنوان مختلف عن CF-Connecting-IP
# باش نثبتو أنّ الـ CF هو اللي يتفضّل، ماشي الـ XFF.
CF_HEADERS = {
    "CF-Connecting-IP": CF_IP,
    "Cf-Access-Jwt-Assertion": "eyJhbGciOi.test.token",
    "X-Forwarded-For": "198.51.100.9",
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
    assert diag["client_ip"] == CF_IP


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
        ("172.20.5.1", 200),  # داخل /12، ماشي الافتراضي 172.17
        ("172.31.255.254", 200),  # آخر عنوان في /12
        ("172.32.0.1", 403),  # أوّل عنوان خارج /12
        ("172.15.255.255", 403),  # آخر عنوان قبل /12
        ("11.0.0.1", 403),  # خارج 10/8
    ],
)
def test_cidr_prefix_boundaries_decide_the_gate_and_diag(server, peer, expected):
    status, diag = _verdict(server, peer, CF_HEADERS)
    assert status == expected, peer
    assert diag["rule"] == ("trusted_networks+cloudflare" if expected == 200 else "blocked")


@pytest.mark.parametrize(
    "peer, rule",
    [
        # uvicorn على `::` يعطي الـ peer بالشكل المابّي — نفس القرار متاع IPv4
        ("::ffff:172.17.0.2", "trusted_networks+cloudflare"),
        ("::ffff:10.1.2.3", "trusted_networks+cloudflare"),
        ("::ffff:127.0.0.1", "loopback"),
    ],
)
def test_ipv6_mapped_peer_is_judged_like_its_ipv4_address(server, peer, rule):
    status, diag = _verdict(server, peer, CF_HEADERS)
    assert status == 200, peer
    assert diag["rule"] == rule
