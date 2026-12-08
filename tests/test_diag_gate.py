"""حكم `/api/diag` لازم يطابق حكم البوّابة، حتى كي `api_token` معمّر.

كي `GENIO_API_TOKEN` معمّر، `check_api_access` ما تسألش على الثقة أصلاً: التوكن
وحدو هو البوّابة. قبل، الـ diag كان يقول `blocked` (من `rule`) بينما الـ route
المحمي يعدّي بالتوكن — تناقض في التشخيص. توّا `gate` (trust / token / blocked)
يتحسب بنفس دالة البوّابة، و التست يثبّت التناسب: `gate != blocked` ⟺ 200.
"""

from __future__ import annotations

import pytest

from conftest import api_client
from core import security

PROTECTED = "/api/i18n/fr"
TOKEN = "s3cret-gateway-token"


@pytest.fixture(autouse=True)
def _header_only_trust(legacy_header_trust):
    """هالملف يختبر البوّابة + الهيدرات في الوضع header_only."""
    return legacy_header_trust
TUNNEL_PEER = "172.17.0.2"
# الـ tunnel عندو زوز مدى معتادين: docker/cloudflared على 172.16/12 و 10/8
TUNNEL_PEERS = ("172.17.0.2", "10.0.0.5")
PUBLIC_PEER = "203.0.113.5"
# trusted_networks ما تكفيش وحدها: لازم أثر Cloudflare يعدّي مع الـ peer
CF_HEADERS = {
    "CF-Connecting-IP": "41.226.10.7",
    "CF-Ray": "8f3d2c1a9b7e6f5d-TUN",
    "X-Forwarded-For": "41.226.10.7",
    "X-Forwarded-Proto": "https",
}


def _verdict(server, peer: str, token: str | None = None):
    """حكم البوّابة على route محمي + حكم الـ diag لنفس الطلب بالضبط."""
    headers = dict(CF_HEADERS)
    if token:
        headers["X-Genio-Token"] = token
    protected = api_client(server, peer).get(PROTECTED, headers=headers)
    diag = api_client(server, peer).get("/api/diag", headers=headers)
    assert diag.status_code == 200, diag.text
    body = diag.json()
    # التناسب اللي كان مكسور: الـ diag و الـ gateway نفس الحكم
    assert (body["gate"] != "blocked") is (protected.status_code == 200), (
        body,
        protected.status_code,
    )
    assert body["allowed"] is (body["gate"] != "blocked")
    return protected.status_code, body


@pytest.fixture()
def token_env(monkeypatch):
    monkeypatch.setenv("GENIO_API_TOKEN", TOKEN)
    return TOKEN


def test_public_peer_with_a_valid_token_is_admitted_by_the_token_gate(server, token_env):
    status, body = _verdict(server, PUBLIC_PEER, TOKEN)
    assert status == 200
    assert body["gate"] == "token" and body["allowed"] is True
    # الشبكة مازالت غير موثوقة: العدّى جاء من التوكن، ماشي من الثقة
    assert body["trusted"] is False and body["rule"] == "blocked"


def test_token_configured_without_the_header_is_blocked(server, token_env):
    status, body = _verdict(server, PUBLIC_PEER)
    assert status == 401
    assert body["gate"] == "blocked" and body["allowed"] is False


def test_token_configured_with_a_wrong_token_is_blocked(server, token_env):
    status, body = _verdict(server, PUBLIC_PEER, "not-the-token")
    assert status == 401
    assert body["gate"] == "blocked" and body["allowed"] is False


def test_tunnel_peer_with_a_valid_token_reports_the_token_gate(server, token_env):
    for peer in TUNNEL_PEERS:
        status, body = _verdict(server, peer, TOKEN)
        assert status == 200, (peer, body)
        assert body["gate"] == "token" and body["trusted"] is True, (peer, body)


def test_tunnel_peer_without_the_token_is_blocked_too(server, token_env):
    """التوكن معمّر يبدّل البوّابة: حتى peer موثوق لازمه توكن."""
    for peer in TUNNEL_PEERS:
        status, body = _verdict(server, peer)
        assert status == 401, (peer, body)
        assert body["gate"] == "blocked" and body["trusted"] is True, (peer, body)


def test_without_a_token_the_gate_is_the_trust_gate(server):
    """بلا توكن معمّر: كل مدى tunnel تعدّي بـ gate=trust (200)."""
    for peer in TUNNEL_PEERS:
        status, body = _verdict(server, peer)
        assert status == 200, (peer, body)
        assert body["gate"] == "trust" and body["allowed"] is True, (peer, body)


def test_internet_peer_without_a_token_is_403(server):
    """حتى بهيدرات Cloudflare مزيّفة: peer من الإنترنت ما يعدّيش."""
    status, body = _verdict(server, PUBLIC_PEER)
    assert status == 403
    assert body["gate"] == "blocked" and body["allowed"] is False
    assert body["trusted"] is False


def test_diag_reports_the_header_only_networks(server):
    """التحذير اللي في السجل يتشاف في الـ diag — نفس الـ helper، بلا تباعد."""
    body = api_client(server, "127.0.0.1").get("/api/diag").json()
    summary = security.warn_trust_mode(server.engine)

    assert summary["header_only_networks"] == ["10.0.0.0/8", "172.16.0.0/12"]
    # مصدر واحد: اللي يتكتب في السجل هو نفسه اللي يتعرض في التشخيص
    assert body["header_only_networks"] == summary["header_only_networks"]
    assert body["audience_unchecked"] is summary["audience_unchecked"] is False


@pytest.mark.parametrize("audience, unchecked", [([], True), (["aud-tag"], False)])
def test_diag_reports_an_unchecked_audience(server, monkeypatch, audience, unchecked):
    """`team_domain` معمّر و `audience` فارغة: هالثغرة مكتوبة في الـ diag."""
    monkeypatch.setattr(
        server.engine,
        "config",
        {
            "security": {
                "trusted_networks": ["127.0.0.1/8", "::1", "10.0.0.0/8", "172.16.0.0/12"],
                "cloudflare_access": {
                    "team_domain": "tn.cloudflareaccess.com",
                    "audience": list(audience),
                    "jwks_url": "",
                },
            }
        },
        raising=False,
    )
    body = api_client(server, "127.0.0.1").get("/api/diag").json()

    assert body["cf_access_configured"] is True
    assert body["audience_unchecked"] is unchecked
    # الفريق معمّر ⇒ ما فمّاش شبكة تتوكّل على هيدرات بلا توقيع. القائمة
    # تتقرا من الملخّص: الـ diag ما يعرضش CIDR لـ peer مبلوكّي (loopback بلا
    # JWT كي team_domain معمّر = blocked)، و هذا محروس في test_trusted_proxies.
    assert security.trust_mode_summary(server.engine)["header_only_networks"] == []


def test_default_config_covers_both_tunnel_ranges(server):
    """الافتراضي لازمو يعترف بـ 172.16/12 و 10/8 كمدى tunnel."""
    from core import security

    networks = security.trusted_networks(server.engine)
    for peer in TUNNEL_PEERS:
        assert security._matches(peer, networks), (peer, networks)

    import json
    from pathlib import Path

    raw = json.loads(
        (Path(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8")
    )
    declared = raw["security"]["trusted_networks"]
    assert "10.0.0.0/8" in declared and "172.16.0.0/12" in declared, declared
