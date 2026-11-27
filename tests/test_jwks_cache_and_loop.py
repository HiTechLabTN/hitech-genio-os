"""JWKS: بلا بلوكاج الـ event loop، و cache سلبي على الفشل.

- التحقّق من `Cf-Access-Jwt-Assertion` ينجّم يكلّم الشبكة (JWKS)؛ الخدمة تمشي
  في خيط عمل (`run_in_threadpool`) ماشي في الـ event loop، فـ عطب عند
  Cloudflare ما يوقّفش الطلبات الأخرى.
- فشل الـ JWKS يتخزّن (`_JWKS_FAILURE_TTL`): الطلب الجاي يترد فورًا بـ
  `jwks_unavailable` بدل ما يعاود يستنّى 4 ثواني.
- قرار الهويّة يتخزّن لكل طلب: `/api/diag` تنادي التحقّق 3 مرّات و البوّابة
  مرّتين — النداء الشبكي يبقى واحد.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time

import pytest
from starlette.testclient import TestClient

from core import security

TEAM = "cache.cloudflareaccess.com"
AUD = "cache-aud-tag"
PROTECTED = "/api/i18n/fr"
TUNNEL_PEER = "172.17.0.2"


def _unsigned_token(alg: str = "RS256", kid: str = "test-kid") -> str:
    """JWT بلا توقيع صالح: يكفي باش نوصلو لخطوة الـ JWKS."""

    def part(payload: dict) -> str:
        raw = json.dumps(payload).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part({'alg': alg, 'kid': kid, 'typ': 'JWT'})}.{part({})}.c2ln"


@pytest.fixture(autouse=True)
def _clean_caches():
    security._JWKS_CACHE.clear()
    security._JWKS_FAILURES.clear()
    yield
    security._JWKS_CACHE.clear()
    security._JWKS_FAILURES.clear()


def _configure(server, monkeypatch) -> None:
    """فعّل التحقّق من التوقيع مع شبكات الـ tunnel الافتراضية."""
    config = json.loads(json.dumps(server.engine.config))
    config["security"] = {
        **config["security"],
        "cloudflare_access": {"team_domain": TEAM, "audience": [AUD], "jwks_url": ""},
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)


class _Network:
    """بديل `requests.get`: يعدّ النداءات و يطيّح الشبكة."""

    def __init__(self, on_call=None) -> None:
        self.calls = 0
        self.on_call = on_call

    def get(self, url, timeout=None):
        self.calls += 1
        if self.on_call is not None:
            self.on_call(url)
        raise OSError("no route to host")


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self.payload


def test_a_jwks_failure_is_cached_and_not_refetched(server, monkeypatch):
    _configure(server, monkeypatch)
    net = _Network()
    monkeypatch.setattr(security.requests, "get", net.get)
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))
    headers = {"Cf-Access-Jwt-Assertion": _unsigned_token()}

    first = client.get(PROTECTED, headers=headers)
    second = client.get(PROTECTED, headers=headers)
    assert first.status_code == 403, first.text
    assert second.status_code == 403, second.text
    assert "jwks_unavailable" in second.json()["error"]
    assert net.calls == 1, "الفشل مازال ما تتخزّنش: كل طلب عاود كلّم الشبكة"

    # بعد ما تفوت مدّة التخزين السلبي، النداء يعاود يصير
    monkeypatch.setattr(security, "_JWKS_FAILURE_TTL", 0.0)
    third = client.get(PROTECTED, headers=headers)
    assert third.status_code == 403
    assert net.calls == 2


def test_a_successful_fetch_clears_the_negative_cache(monkeypatch):
    url = f"https://{TEAM}/cdn-cgi/access/certs"
    payload = {"keys": [{"kid": "k1"}]}
    state = {"fail": True, "calls": 0}

    def get(_url, timeout=None):
        state["calls"] += 1
        if state["fail"]:
            raise OSError("down")
        return _FakeResponse(payload)

    monkeypatch.setattr(security.requests, "get", get)

    with pytest.raises(OSError):
        security._jwks(url)
    with pytest.raises(security.JwksUnavailable):
        security._jwks(url)
    assert state["calls"] == 1

    state["fail"] = False
    monkeypatch.setattr(security, "_JWKS_FAILURE_TTL", 0.0)
    assert security._jwks(url) == payload
    assert security._JWKS_FAILURES == {}
    # الـ cache الإيجابي يخدم: بلا نداء جديد
    assert security._jwks(url) == payload
    assert state["calls"] == 2


def test_the_gateway_checks_the_identity_off_the_event_loop(server, monkeypatch):
    """الفشل يقع في خيط عمل: ما فمّاش event loop في الخيط اللي يكلّم الشبكة."""
    _configure(server, monkeypatch)
    observed: dict = {}

    def probe(_url):
        try:
            asyncio.get_running_loop()
            observed["on_loop"] = True
        except RuntimeError:
            observed["on_loop"] = False

    monkeypatch.setattr(security.requests, "get", _Network(probe).get)
    response = TestClient(server.app, client=(TUNNEL_PEER, 50000)).get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": _unsigned_token()}
    )
    assert response.status_code == 403, response.text
    assert observed["on_loop"] is False, "التحقّق من JWT مازال يبلوكّي الـ event loop"


def test_diag_checks_the_identity_off_the_event_loop(server, monkeypatch):
    _configure(server, monkeypatch)
    observed: dict = {}

    def probe(_url):
        try:
            asyncio.get_running_loop()
            observed["on_loop"] = True
        except RuntimeError:
            observed["on_loop"] = False

    monkeypatch.setattr(security.requests, "get", _Network(probe).get)
    response = TestClient(server.app, client=(TUNNEL_PEER, 50000)).get(
        "/api/diag", headers={"Cf-Access-Jwt-Assertion": _unsigned_token()}
    )
    assert response.status_code == 200, response.text
    assert response.json()["cf_jwt"] == "jwks_unavailable"
    assert observed["on_loop"] is False, "الـ diag يبلوكّي الـ event loop"


def test_diag_verifies_the_identity_once_per_request(server, monkeypatch):
    """`/api/diag` تنادي التحقّق 3 مرّات: الشبكة تتكلّم مرّة وحدة."""
    _configure(server, monkeypatch)
    monkeypatch.setattr(security, "_JWKS_FAILURE_TTL", 0.0)  # بلا مساعدة من التخزين السلبي
    net = _Network()
    monkeypatch.setattr(security.requests, "get", net.get)

    body = TestClient(server.app, client=(TUNNEL_PEER, 50000)).get(
        "/api/diag", headers={"Cf-Access-Jwt-Assertion": _unsigned_token()}
    ).json()
    assert body["cf_jwt"] == "jwks_unavailable"
    assert net.calls == 1


def test_a_blocked_request_verifies_the_identity_once(server, monkeypatch):
    _configure(server, monkeypatch)
    monkeypatch.setattr(security, "_JWKS_FAILURE_TTL", 0.0)
    net = _Network()
    monkeypatch.setattr(security.requests, "get", net.get)

    response = TestClient(server.app, client=(TUNNEL_PEER, 50000)).get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": _unsigned_token()}
    )
    assert response.status_code == 403
    assert net.calls == 1


def test_loopback_never_touches_the_jwks(server, monkeypatch):
    _configure(server, monkeypatch)
    net = _Network()
    monkeypatch.setattr(security.requests, "get", net.get)

    assert TestClient(server.app, client=("127.0.0.1", 50000)).get(PROTECTED).status_code == 200
    assert net.calls == 0


def test_the_negative_cache_ttl_is_bounded():
    """TTL قصير كفاية باش ترجع الخدمة، و طويل كفاية باش يحمي الـ event loop.

    TTL = 0 يعني كل طلب يعاود يستنّى 4 ثواني — هاذي بالضبط الفجوة الأصلية
    (#3). و TTL بالسوايع يعني الـ JWKS يبقى مرفوض سوايع بعد ما ترجع Cloudflare.
    """
    assert 0 < security._JWKS_FAILURE_TTL <= 300, security._JWKS_FAILURE_TTL
    assert security._JWKS_FAILURE_TTL <= security._JWKS_TTL


def test_a_cached_failure_is_fail_closed_and_skips_signature_check(server, monkeypatch):
    """كي الفشل مخزّن: رفض، بلا شبكة، و بلا ما نوصلو أصلًا لفحص التوقيع.

    يثبّت الزوز في نفس الوقت: (أ) الـ cache السلبي ما يولّيش `valid` — الفشل
    يبقى فشل؛ (ب) ما فمّاش شبكة، يعني حتى كان decode كان باش ينجح (مفتاح
    قديم في الذاكرة)، ما يتناداش.
    """
    _configure(server, monkeypatch)
    url = f"https://{TEAM}/cdn-cgi/access/certs"
    security._JWKS_FAILURES[url] = (time.time(), "OSError: no route to host")
    net = _Network()
    monkeypatch.setattr(security.requests, "get", net.get)

    def forbidden_decode(*args, **kwargs):
        raise AssertionError(
            "signature verification must not run while the JWKS is known-down"
        )

    monkeypatch.setattr(security.jwt, "decode", forbidden_decode)
    response = TestClient(server.app, client=(TUNNEL_PEER, 50000)).get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": _unsigned_token()}
    )
    assert response.status_code == 403, response.text
    assert "jwks_unavailable" in response.json()["error"]
    assert net.calls == 0


def test_expiring_the_negative_cache_lets_the_verdict_move_on(server, monkeypatch):
    """الفشل موقّت: بعد المدّة القرار ما يبقاش محبوس على `jwks_unavailable`."""
    _configure(server, monkeypatch)
    url = f"https://{TEAM}/cdn-cgi/access/certs"
    security._JWKS_FAILURES[url] = (time.time(), "OSError: down")
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))
    headers = {"Cf-Access-Jwt-Assertion": _unsigned_token()}

    assert client.get("/api/diag", headers=headers).json()["cf_jwt"] == "jwks_unavailable"

    monkeypatch.setattr(security, "_JWKS_FAILURE_TTL", 0.0)
    monkeypatch.setattr(security, "_jwks", lambda _url: {"keys": []})
    assert client.get("/api/diag", headers=headers).json()["cf_jwt"] == "unknown_kid"
