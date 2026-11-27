"""حكم `/api/diag` لازم يطابق حكم البوّابة، حتى كي `api_token` معمّر.

كي `GENIO_API_TOKEN` معمّر، `check_api_access` ما تسألش على الثقة أصلاً: التوكن
وحدو هو البوّابة. قبل، الـ diag كان يقول `blocked` (من `rule`) بينما الـ route
المحمي يعدّي بالتوكن — تناقض في التشخيص. توّا `gate` (trust / token / blocked)
يتحسب بنفس دالة البوّابة، و التست يثبّت التناسب: `gate != blocked` ⟺ 200.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

PROTECTED = "/api/i18n/fr"
TOKEN = "s3cret-gateway-token"
TUNNEL_PEER = "172.17.0.2"
PUBLIC_PEER = "203.0.113.5"
# trusted_networks ما تكفيش وحدها: لازم أثر Cloudflare يعدّي مع الـ peer
CF_HEADERS = {
    "CF-Connecting-IP": "41.226.10.7",
    "CF-Ray": "8f3d2c1a9b7e6f5d-TUN",
    "X-Forwarded-For": "41.226.10.7",
    "X-Forwarded-Proto": "https",
}


def _client(server, peer: str) -> TestClient:
    return TestClient(server.app, client=(peer, 50000))


def _verdict(server, peer: str, token: str | None = None):
    """حكم البوّابة على route محمي + حكم الـ diag لنفس الطلب بالضبط."""
    headers = dict(CF_HEADERS)
    if token:
        headers["X-Genio-Token"] = token
    protected = _client(server, peer).get(PROTECTED, headers=headers)
    diag = _client(server, peer).get("/api/diag", headers=headers)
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
    status, body = _verdict(server, TUNNEL_PEER, TOKEN)
    assert status == 200
    assert body["gate"] == "token" and body["trusted"] is True


def test_tunnel_peer_without_the_token_is_blocked_too(server, token_env):
    """التوكن معمّر يبدّل البوّابة: حتى peer موثوق لازمه توكن."""
    status, body = _verdict(server, TUNNEL_PEER)
    assert status == 401
    assert body["gate"] == "blocked" and body["trusted"] is True


def test_without_a_token_the_gate_is_the_trust_gate(server):
    status, body = _verdict(server, TUNNEL_PEER)
    assert status == 200
    assert body["gate"] == "trust" and body["allowed"] is True

    status, body = _verdict(server, PUBLIC_PEER)
    assert status == 403
    assert body["gate"] == "blocked" and body["allowed"] is False
