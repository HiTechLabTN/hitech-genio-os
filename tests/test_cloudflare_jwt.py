"""هويّة Cloudflare Access: توقيع Cf-Access-Jwt-Assertion، ماشي وجود الهيدر.

كي `security.cloudflare_access.team_domain` مضبوط، peer داخل
`security.trusted_networks` ما يعدّيش كان الـ JWT موقّع من نفس الـ team،
صالح، و (كان تحدّدت) بالـ audience الصحيح. جوج توكن مزيّف ولا منتهي ⇒ 403.
`/api/diag` تبقى 200 للـ peer المبلوكّي و تعرض سبب الرفض في `cf_jwt`.
"""

from __future__ import annotations

import base64
import time

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from core import security

TEAM = "hitechtest.cloudflareaccess.com"
AUD = "genio-aud-tag"
KID = "test-kid"
PROTECTED = "/api/i18n/fr"


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwks_for(public_key, kid: str = KID) -> dict:
    numbers = public_key.public_numbers()
    return {
        "keys": [
            {"kty": "RSA", "kid": kid, "alg": "RS256", "use": "sig", "n": _b64(numbers.n), "e": _b64(numbers.e)}
        ]
    }


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture()
def cf(server, monkeypatch, signing_key):
    """فعّل التحقّق، و امنع أي اتصال شبكة: الـ JWKS متاعنا."""
    security._JWKS_CACHE.clear()
    config = dict(server.engine.config)
    config["security"] = {
        **config["security"],
        "trusted_networks": ["127.0.0.1/8", "::1", "10.0.0.0/8", "172.16.0.0/12"],
        "cloudflare_access": {"team_domain": TEAM, "audience": [AUD], "jwks_url": ""},
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)
    monkeypatch.setattr(security, "_jwks", lambda url: _jwks_for(signing_key.public_key()))
    return signing_key


def _token(key, **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": f"https://{TEAM}",
        "aud": [AUD],
        "iat": now,
        "exp": now + 300,
        "email": "operator@example.tn",
        "sub": "operator",
    }
    claims.update(overrides)
    return pyjwt.encode(claims, key, algorithm="RS256", headers={"kid": KID})


def _client(server, peer: str) -> TestClient:
    return TestClient(server.app, client=(peer, 50000))


def _verdict(server, peer: str, token: str | None):
    """قرار البوّابة على route محمي + قاعدة `/api/diag` لنفس الطلب بالضبط."""
    headers = {"Cf-Access-Jwt-Assertion": token} if token else {}
    protected = _client(server, peer).get(PROTECTED, headers=headers)
    diag = _client(server, peer).get("/api/diag", headers=headers).json()
    assert diag["trusted"] is (protected.status_code == 200), (peer, diag, protected.status_code)
    return protected.status_code, diag


@pytest.mark.parametrize("peer", ["172.17.0.2", "10.0.0.5"])
def test_valid_jwt_from_a_tunnel_peer_passes(server, cf, peer):
    status, diag = _verdict(server, peer, _token(cf))
    assert status == 200
    assert diag["rule"] == "trusted_networks+cloudflare"
    assert diag["cf_jwt"] == "valid"
    assert diag["cf_access_configured"] is True
    assert diag["cf_access"]["team_domain"] == TEAM


@pytest.mark.parametrize("peer", ["172.17.0.2", "10.0.0.5"])
def test_forged_signature_is_403_even_from_a_tunnel_peer(server, cf, peer):
    """توقيع متاع مفتاح آخر بنفس kid: الهيدر موجود أما الهويّة مزيّفة."""
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    status, diag = _verdict(server, peer, _token(other))
    assert status == 403
    assert diag["rule"] == "blocked"
    assert diag["cf_jwt"] == "bad_signature"


@pytest.mark.parametrize("peer", ["172.17.0.2", "10.0.0.5"])
def test_expired_jwt_is_403(server, cf, peer):
    status, diag = _verdict(server, peer, _token(cf, exp=int(time.time()) - 120))
    assert status == 403
    assert diag["cf_jwt"] == "expired"


@pytest.mark.parametrize("peer", ["172.17.0.2", "10.0.0.5"])
def test_wrong_audience_is_403(server, cf, peer):
    status, diag = _verdict(server, peer, _token(cf, aud=["another-app"]))
    assert status == 403
    assert diag["cf_jwt"] == "bad_audience"


@pytest.mark.parametrize("peer", ["172.17.0.2", "10.0.0.5"])
def test_wrong_issuer_is_403(server, cf, peer):
    status, diag = _verdict(server, peer, _token(cf, iss="https://evil.cloudflareaccess.com"))
    assert status == 403
    assert diag["cf_jwt"] == "bad_issuer"


def test_unknown_kid_is_403(server, cf, signing_key):
    token = pyjwt.encode(
        {"iss": f"https://{TEAM}", "aud": [AUD], "iat": int(time.time()), "exp": int(time.time()) + 300},
        signing_key,
        algorithm="RS256",
        headers={"kid": "not-published"},
    )
    status, diag = _verdict(server, "172.17.0.2", token)
    assert status == 403
    assert diag["cf_jwt"] == "unknown_kid"


def test_alg_none_is_403(server, cf):
    token = pyjwt.encode({"iss": f"https://{TEAM}", "aud": [AUD]}, None, algorithm="none")
    status, diag = _verdict(server, "172.17.0.2", token)
    assert status == 403
    assert diag["cf_jwt"] == "bad_alg"


def test_header_presence_alone_is_no_longer_evidence(server, cf):
    """الوعد القديم تبدّل: Cf-Connecting-IP بلا JWT صالح ما يكفيش."""
    client = _client(server, "172.17.0.2")
    response = client.get(PROTECTED, headers={"CF-Connecting-IP": "41.226.10.7"})
    assert response.status_code == 403
    assert "missing" in response.json()["error"]


def test_public_peer_with_a_valid_jwt_stays_blocked(server, cf):
    """الهويّة صحيحة أما الـ peer من الإنترنت: الشبكة شرط، ماشي الهيدر."""
    status, diag = _verdict(server, "203.0.113.5", _token(cf))
    assert status == 403
    assert diag["rule"] == "blocked"
    assert diag["cf_jwt"] == "valid"
    assert "trusted_networks" not in diag


def test_diag_still_answers_a_blocked_peer_with_the_reason(server, cf):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    response = _client(server, "203.0.113.5").get(
        "/api/diag", headers={"Cf-Access-Jwt-Assertion": _token(other)}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["rule"] == "blocked" and body["trusted"] is False
    assert body["cf_jwt"] == "bad_signature"


def test_loopback_does_not_need_a_jwt(server, cf):
    status, diag = _verdict(server, "127.0.0.1", None)
    assert status == 200
    assert diag["rule"] == "loopback"


def test_audience_check_is_optional_but_team_domain_is_not(server, cf, monkeypatch, signing_key):
    """بلا audience في الإعدادات: التوقيع و iss يكفيو (وثّقنا هالسلوك)."""
    config = dict(server.engine.config)
    config["security"] = {
        **config["security"],
        "cloudflare_access": {"team_domain": TEAM, "audience": [], "jwks_url": ""},
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)
    status, diag = _verdict(server, "172.17.0.2", _token(signing_key, aud=["anything"]))
    assert status == 200
    assert diag["cf_jwt"] == "valid"


def test_unconfigured_team_keeps_the_legacy_header_rule(server, monkeypatch):
    """كان ما ضبطتش team_domain، الوضع القديم يبقى (باش ما تتكسرش نشرات قديمة)."""
    config = dict(server.engine.config)
    config["security"] = {**config["security"], "cloudflare_access": {"team_domain": ""}}
    monkeypatch.setattr(server.engine, "config", config, raising=False)
    client = _client(server, "172.17.0.2")
    response = client.get(PROTECTED, headers={"CF-Connecting-IP": "41.226.10.7"})
    assert response.status_code == 200
    diag = client.get("/api/diag", headers={"CF-Connecting-IP": "41.226.10.7"}).json()
    assert diag["cf_jwt"] == "header_only"
