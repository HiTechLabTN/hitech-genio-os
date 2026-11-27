"""بوّابة الثقة على طبقة الطلب الحقيقية: HTTP عبر ASGI، ماشي نداء دوال.

كل طلب هنا يمشي عبر `httpx.ASGITransport` → middleware متاع `web/server.py`
→ `security.check_api_access` → route. الـ peer يتحدّد في scope الطلب (كيف ما
يعطي uvicorn عنوان الـ TCP)، و الباقي HTTP عادي: هيدرات، status، JSON.

`/api/i18n/fr` route محمية فعليًا بالبوّابة (ماشي `/api/diag` المستثناة)،
فـ 200 يعني الـ peer عدّى و 403 يعني تبلوكّا. و `/api/diag` تتمرّن على نفس
الطلب بالضبط باش نقراو `client_ip` (نفس `proxy.client_ip` اللي تستعملو
الـ routes المحمية في سجل الدخول و الـ audit).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
GATED = "/api/i18n/fr"
CF_IP = "41.226.10.7"

# هيدرات Cloudflare كاملة، و XFF بعنوان مختلف عن CF-Connecting-IP باش نثبتو
# أنّ اللي يتفضّل هو CF، ماشي X-Forwarded-For.
FORGED = {
    "CF-Connecting-IP": CF_IP,
    "Cf-Access-Jwt-Assertion": "eyJhbGciOiJSUzI1NiJ9.forged.signature",
    "CF-Ray": "8f2c1d3e4f5a6b7c-TUN",
    "X-Forwarded-For": "198.51.100.9",
    "X-Forwarded-Proto": "https",
}


class _PeerApp:
    """ASGI shim: يحطّ عنوان الـ peer في scope ثم يسلّم للتطبيق الحقيقي."""

    def __init__(self, app, peer: str) -> None:
        self.app = app
        self.peer = peer

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope)
            scope["client"] = (self.peer, 50000)
        await self.app(scope, receive, send)


def _get(server, peer: str, path: str, headers: dict | None = None) -> httpx.Response:
    """طلب HTTP حقيقي داخل العملية (نفس المسار اللي يمشيه uvicorn)."""

    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=_PeerApp(server.app, peer))
        async with httpx.AsyncClient(transport=transport, base_url="http://genio.test") as client:
            return await client.get(path, headers=headers or {})

    return asyncio.run(run())


def _verdict(server, peer: str, headers: dict | None = None):
    """حكم البوّابة على route محمي + قاعدة `/api/diag` لنفس الـ peer."""
    gated = _get(server, peer, GATED, headers)
    diag = _get(server, peer, "/api/diag", headers)
    assert diag.status_code == 200, (peer, diag.status_code, diag.text)
    body = diag.json()
    # ما فمّاش مسار ثاني: نفس الطلب = نفس الحكم في الزوز
    assert body["trusted"] is (gated.status_code == 200), (peer, body, gated.status_code)
    return gated, body


@pytest.mark.parametrize("peer", ["172.17.0.2", "172.31.255.254", "10.0.0.5", "10.255.1.2"])
def test_tunnel_peer_over_http_is_admitted_and_cf_ip_becomes_client_ip(server, peer):
    gated, diag = _verdict(server, peer, FORGED)
    assert gated.status_code == 200, (peer, gated.text)
    assert gated.json()["dir"] == "ltr"
    assert diag["rule"] == "trusted_networks+cloudflare"
    assert diag["peer"] == peer
    # الـ CF هو اللي يتشدّ، ماشي X-Forwarded-For
    assert diag["client_ip"] == CF_IP


@pytest.mark.parametrize("peer", ["203.0.113.5", "41.226.10.7", "8.8.8.8"])
def test_internet_peer_with_forged_headers_gets_403_over_http(server, peer):
    gated, diag = _verdict(server, peer, FORGED)
    assert gated.status_code == 403, (peer, gated.text)
    assert peer in gated.json()["error"]
    # التشخيص يوصل، أما بلا ثقة: الـ peer هو IP الزائر، ماشي الهيدر المزيّف
    assert diag["rule"] == "blocked"
    assert diag["trusted"] is False
    assert diag["client_ip"] == peer
    assert diag["cloudflare_evidence"] is True  # الأثر موجود… و ما صدّقناهش


@pytest.mark.parametrize(
    "peer, expected",
    [
        ("::ffff:10.1.2.3", 200),
        ("::ffff:172.20.5.1", 200),
        ("::ffff:203.0.113.5", 403),
    ],
)
def test_ipv4_mapped_peer_follows_its_ipv4_range_over_http(server, peer, expected):
    gated, diag = _verdict(server, peer, FORGED)
    assert gated.status_code == expected, (peer, gated.text)
    if expected == 200:
        assert diag["client_ip"] == CF_IP
    else:
        assert diag["client_ip"] == peer


def test_admission_follows_a_config_changed_trusted_networks(server, monkeypatch):
    """المشغّل يحطّ شبكتو (192.168/16) و ما يحتاجش CIDR متاع Cloudflare."""
    monkeypatch.delenv("GENIO_TRUSTED_NETWORKS", raising=False)
    monkeypatch.setattr(
        server.engine,
        "config",
        {"security": {"trusted_networks": ["127.0.0.1/8", "::1", "192.168.0.0/16"]}},
        raising=False,
    )

    inside, inside_diag = _verdict(server, "192.168.7.7", FORGED)
    assert inside.status_code == 200, inside.text
    assert inside_diag["rule"] == "trusted_networks+cloudflare"
    assert inside_diag["client_ip"] == CF_IP

    # 172/12 و 10/8 كانو في الافتراضي، أما الإعدادات ما فيهاش ⇒ مرفوضين
    for peer in ("172.17.0.2", "10.0.0.5"):
        gated, diag = _verdict(server, peer, FORGED)
        assert gated.status_code == 403, (peer, gated.text)
        assert diag["rule"] == "blocked"


def test_shipped_config_trusts_the_internal_ranges_and_no_proxy_cidr():
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    assert config["security"]["trusted_networks"] == [
        "127.0.0.1/8",
        "::1",
        "10.0.0.0/8",
        "172.16.0.0/12",
    ]
    assert config["security"].get("trusted_proxies") == []


def test_diag_is_reachable_for_a_blocked_peer_while_api_stays_403(server):
    blocked = _get(server, "203.0.113.5", "/api/diag", FORGED)
    assert blocked.status_code == 200
    assert blocked.json()["rule"] == "blocked"
    assert "trusted_networks" not in blocked.json()  # بلا تسريب الشبكات

    assert _get(server, "203.0.113.5", GATED, FORGED).status_code == 403
    # و نفس الـ peer بلا هيدرات: ما يتبدّلش الحكم
    assert _get(server, "203.0.113.5", GATED).status_code == 403
