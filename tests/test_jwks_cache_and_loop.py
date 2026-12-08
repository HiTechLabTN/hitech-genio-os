"""JWKS: بلا بلوكاج الـ event loop، و cache سلبي على الفشل.

- التحقّق من `Cf-Access-Jwt-Assertion` ينجّم يكلّم الشبكة (JWKS)؛ الخدمة تمشي
  في خيط عمل (`run_in_threadpool`) ماشي في الـ event loop، فـ عطب عند
  Cloudflare ما يوقّفش الطلبات الأخرى.
- فشل الـ JWKS يتخزّن (`_JWKS_FAILURE_TTL`): الطلب الجاي يترد فورًا بـ
  `jwks_unavailable` بدل ما يعاود يستنّى 4 ثواني.
- قرار الهويّة يتخزّن لكل طلب: `/api/diag` تنادي التحقّق 3 مرّات و البوّابة
  مرّتين — النداء الشبكي يبقى واحد.
- kid جديد (دوران مفاتيح عند Cloudflare) يعاود الجلب مرّة وحدة متجاوزًا الكاش
  الإيجابي، بثروتل 60 ثانية: التوكنات الجديدة تعدّي بنداء شبكة واحد زايد.
- تحذير عطب الـ JWKS يتكتب مرّة لكل نافذة فشل، ماشي سطر لكل طلب داخلها.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import time

import httpx
import pytest
from starlette.testclient import TestClient

from conftest import jwks_for, jwt_token, reset_jwks_cache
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
    """الكاش، الفشل، و ثروتل التجاوز: ما فمّاش حالة من تست للي بعدو."""
    reset_jwks_cache()
    yield
    reset_jwks_cache()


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
    monkeypatch.setattr(security, "_jwks", lambda _url, **_kwargs: {"keys": []})
    assert client.get("/api/diag", headers=headers).json()["cf_jwt"] == "unknown_kid"


# ---------------------------------------------------------------------------
# دوران مفاتيح Cloudflare: kid جديد ⇒ جلب واحد زايد، بعدها الكاش الجديد يخدم
# ---------------------------------------------------------------------------
def _signed(signing_key, kid: str) -> str:
    """توكن صالح متاع هالملف بكيد محدّد."""
    return jwt_token(signing_key, team=TEAM, audience=[AUD], kid=kid)


def test_a_rotated_kid_costs_one_extra_fetch_and_then_the_cache_serves(
    server, monkeypatch, signing_key
):
    """kid جديد: جلب واحد زايد، التوكن يعدّي، و بعدها ما فمّاش شبكة."""
    _configure(server, monkeypatch)
    payload = jwks_for(signing_key.public_key(), kid="old-kid")
    state = {"payload": payload, "calls": 0}

    def get(_url, timeout=None):
        state["calls"] += 1
        return _FakeResponse(state["payload"])

    monkeypatch.setattr(security.requests, "get", get)
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))

    old = client.get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": _signed(signing_key, "old-kid")}
    )
    assert old.status_code == 200, old.text
    assert state["calls"] == 1

    # Cloudflare دار المفاتيح: نفس الـ URL ولّى يعطي kid جديد
    state["payload"] = {
        "keys": payload["keys"]
        + jwks_for(signing_key.public_key(), kid="new-kid")["keys"]
    }
    new_headers = {"Cf-Access-Jwt-Assertion": _signed(signing_key, "new-kid")}
    fresh = client.get(PROTECTED, headers=new_headers)
    assert fresh.status_code == 200, fresh.text
    assert state["calls"] == 2, "kid جديد ما جلبش الـ JWKS من جديد"

    again = client.get(PROTECTED, headers=new_headers)
    assert again.status_code == 200, again.text
    assert state["calls"] == 2, "الـ JWKS الجديد مازال ما تخزّنش"


def test_the_kid_refresh_is_throttled_to_one_per_minute(server, monkeypatch, signing_key):
    """kid مجهول ما يعاودش الجلب في كل طلب: 60 ثانية بين كل تجاوز."""
    _configure(server, monkeypatch)
    payload = jwks_for(signing_key.public_key(), kid="old-kid")
    state = {"calls": 0}

    def get(_url, timeout=None):
        state["calls"] += 1
        return _FakeResponse(payload)

    monkeypatch.setattr(security.requests, "get", get)
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))
    headers = {"Cf-Access-Jwt-Assertion": _signed(signing_key, "rotated-kid")}

    assert client.get("/api/diag", headers=headers).json()["cf_jwt"] == "unknown_kid"
    assert state["calls"] == 2, "الجلب الأوّل + تجاوز واحد لـ kid مجهول"

    assert client.get("/api/diag", headers=headers).json()["cf_jwt"] == "unknown_kid"
    assert state["calls"] == 2, "الثروتل ما مشيش: طلب ثاني عمل جلب جديد"

    # بعد ما تفوت النافذة، التجاوز يرجع مسموح
    monkeypatch.setattr(security, "_JWKS_REFRESH_TTL", 0.0)
    assert client.get("/api/diag", headers=headers).json()["cf_jwt"] == "unknown_kid"
    assert state["calls"] == 3


def test_a_jwks_outage_logs_one_warning_per_window(server, monkeypatch, caplog):
    """3 طلبات داخل نافذة الفشل: سطر تحذير واحد، ماشي 3."""
    _configure(server, monkeypatch)
    net = _Network()
    monkeypatch.setattr(security.requests, "get", net.get)
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))
    headers = {"Cf-Access-Jwt-Assertion": _unsigned_token()}

    with caplog.at_level(logging.WARNING, logger="genio.security"):
        for _ in range(3):
            assert client.get(PROTECTED, headers=headers).status_code == 403

    lines = [
        record.getMessage()
        for record in caplog.records
        if "JWKS fetch failed" in record.getMessage()
    ]
    assert net.calls == 1
    assert len(lines) == 1, lines


# ---------------------------------------------------------------------------
# #3: جلب بطيء ما يوقّفش الطلبات الأخرى، و فشل ما يسمّمش الكاش
# ---------------------------------------------------------------------------
def test_a_slow_jwks_fetch_does_not_block_another_request(server, monkeypatch, signing_key):
    """JWKS عالق (4 ثواني): طلب آخر على **نفس الـ event loop** يكمّل في نفس الوقت.

    الجلب يمشي في خيط عمل (`run_in_threadpool`)؛ كان يرجع للـ loop يصير نداء
    شبكي متزامن فيهبس كل الطلبات (هذا فجوة #3). الزوز طلبات هنا على loop
    واحد: كان الـ loop تحبس، طلب loopback ما يكمّلش حتى يتفكّ الجلب.
    """
    _configure(server, monkeypatch)
    payload = jwks_for(signing_key.public_key(), kid="slow-kid")
    started = threading.Event()
    release = threading.Event()

    def slow_get(_url, timeout=None):
        started.set()
        release.wait(10)
        return _FakeResponse(payload)

    monkeypatch.setattr(security.requests, "get", slow_get)
    headers = {
        "Cf-Access-Jwt-Assertion": jwt_token(
            signing_key, team=TEAM, audience=[AUD], kid="slow-kid"
        )
    }

    async def scenario():
        # زوز transports على نفس الـ loop: tunnel (يجيب JWKS) و loopback (ما يجيبش)
        tunnel = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app, client=(TUNNEL_PEER, 50000)),
            base_url="http://testserver",
        )
        loopback = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app, client=("127.0.0.1", 50000)),
            base_url="http://testserver",
        )
        async with tunnel, loopback:
            began = time.monotonic()
            slow = asyncio.create_task(tunnel.get(PROTECTED, headers=headers))
            assert await asyncio.to_thread(started.wait, 5), "نداء الجلب البطيء ما بداش"
            probe = await loopback.get(PROTECTED)  # الجلب مازال ماسك
            elapsed = time.monotonic() - began
            release.set()  # نفكّ الجلب بعد القياس باش التست ما يعلّقش
            return probe, await slow, elapsed

    # شبكة أمان: حتى كان الـ loop محبوس، الجلب يتفكّ و التست يطيح بلا ما يعلّق
    watchdog = threading.Timer(5.0, release.set)
    watchdog.start()
    try:
        probe, slow_response, elapsed = asyncio.run(scenario())
    finally:
        watchdog.cancel()

    assert probe.status_code == 200, probe.text
    assert elapsed < 2.0, (
        f"طلب loopback استنّى جلب JWKS البطيء ({elapsed:.1f}s): الـ event loop محبوس"
    )
    assert slow_response.status_code == 200, slow_response.text


# ---------------------------------------------------------------------------
# #3: الجلب متجمّع — موجة توكنات مزيّفة = نداء واحد، و ما يعلّقش الطلبات
# ---------------------------------------------------------------------------
def test_ten_concurrent_bad_tokens_make_one_upstream_call(server, monkeypatch):
    """10 توكنات مزيّفة في نفس الوقت: نداء JWKS واحد، ماشي 10."""
    _configure(server, monkeypatch)
    state = {"calls": 0}

    def slow_down(_url, timeout=None):
        state["calls"] += 1
        time.sleep(0.2)  # نخليو الباقي يلحقو الجلب الجاري
        raise OSError("no route to host")

    monkeypatch.setattr(security.requests, "get", slow_down)
    headers = {"Cf-Access-Jwt-Assertion": _unsigned_token()}

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app, client=(TUNNEL_PEER, 50000)),
            base_url="http://testserver",
        ) as client:
            return await asyncio.gather(
                *[client.get(PROTECTED, headers=headers) for _ in range(10)]
            )

    responses = asyncio.run(scenario())
    assert [response.status_code for response in responses] == [403] * 10
    assert all("jwks_unavailable" in response.json()["error"] for response in responses)
    assert state["calls"] == 1, "كل طلب فتح نداء شبكة خاصّو بدل ما يشارك الجلب الجاري"


def test_ten_sequential_bad_tokens_make_one_upstream_call(server, monkeypatch):
    """نفس الموجة بالتتابع: الكاش السلبي يكفي — نداء واحد لـ 10 طلبات."""
    _configure(server, monkeypatch)
    net = _Network()
    monkeypatch.setattr(security.requests, "get", net.get)
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))
    headers = {"Cf-Access-Jwt-Assertion": _unsigned_token()}

    for _ in range(10):
        assert client.get(PROTECTED, headers=headers).status_code == 403
    assert net.calls == 1


def test_a_rotation_burst_shares_one_refresh_fetch(server, monkeypatch, signing_key):
    """5 توكنات بـ kid جديد في نفس الوقت: تجاوز واحد (نداء ثاني) و الكل يعدّي."""
    _configure(server, monkeypatch)
    payload = jwks_for(signing_key.public_key(), kid="old-kid")
    rotated = {
        "keys": payload["keys"] + jwks_for(signing_key.public_key(), kid="new-kid")["keys"]
    }
    state = {"calls": 0}

    def get(_url, timeout=None):
        state["calls"] += 1
        if state["calls"] == 1:
            return _FakeResponse(payload)
        time.sleep(0.3)  # التجاوز بطيء: الباقي لازم يستنّاه ماشي يعاودو
        return _FakeResponse(rotated)

    monkeypatch.setattr(security.requests, "get", get)
    old_headers = {"Cf-Access-Jwt-Assertion": _signed(signing_key, "old-kid")}
    new_headers = {"Cf-Access-Jwt-Assertion": _signed(signing_key, "new-kid")}
    assert (
        TestClient(server.app, client=(TUNNEL_PEER, 50000))
        .get(PROTECTED, headers=old_headers)
        .status_code
        == 200
    )
    assert state["calls"] == 1

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app, client=(TUNNEL_PEER, 50000)),
            base_url="http://testserver",
        ) as client:
            return await asyncio.gather(
                *[client.get(PROTECTED, headers=new_headers) for _ in range(5)]
            )

    responses = asyncio.run(scenario())
    assert [response.status_code for response in responses] == [200] * 5, [
        response.text for response in responses
    ]
    assert state["calls"] == 2, "موجة kid جديد عملت أكثر من تجاوز واحد"


def test_the_kid_suppression_expires_and_a_rotation_is_picked_up(
    server, monkeypatch, signing_key
):
    """التخزين السلبي مؤقّت: بعد `_JWKS_REFRESH_TTL` المفتاح الدوّار يتلقّط."""
    _configure(server, monkeypatch)
    payload = jwks_for(signing_key.public_key(), kid="old-kid")
    rotated = {
        "keys": payload["keys"] + jwks_for(signing_key.public_key(), kid="new-kid")["keys"]
    }
    state = {"payload": payload, "calls": 0}

    def get(_url, timeout=None):
        state["calls"] += 1
        return _FakeResponse(state["payload"])

    monkeypatch.setattr(security.requests, "get", get)
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))
    assert (
        client.get(
            PROTECTED, headers={"Cf-Access-Jwt-Assertion": _signed(signing_key, "old-kid")}
        ).status_code
        == 200
    )
    new_headers = {"Cf-Access-Jwt-Assertion": _signed(signing_key, "new-kid")}
    assert client.get(PROTECTED, headers=new_headers).status_code == 403
    assert state["calls"] == 2  # جلب + تجاوز واحد لـ kid مجهول

    # داخل النافذة: ما فمّاش شبكة، نفس القرار
    assert client.get(PROTECTED, headers=new_headers).status_code == 403
    assert state["calls"] == 2

    # Cloudflare دار المفاتيح، و النافذة فاتت: التجاوز يرجع مسموح
    state["payload"] = rotated
    monkeypatch.setattr(security, "_JWKS_REFRESH_TTL", 0.0)
    assert client.get(PROTECTED, headers=new_headers).status_code == 200
    assert state["calls"] == 3


def test_valid_expired_and_wrong_audience_tokens_keep_their_verdicts(
    server, monkeypatch, signing_key
):
    """نفس الدلالة: الصالح يعدّي، المنتهي و الـ aud الغالط يتردّو — بجلب واحد."""
    _configure(server, monkeypatch)
    payload = jwks_for(signing_key.public_key(), kid="k1")
    state = {"calls": 0}

    def get(_url, timeout=None):
        state["calls"] += 1
        return _FakeResponse(payload)

    monkeypatch.setattr(security.requests, "get", get)
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))

    def verdict(token: str):
        return client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": token})

    def signed(**overrides):
        return jwt_token(signing_key, team=TEAM, audience=[AUD], kid="k1", **overrides)

    assert verdict(signed()).status_code == 200

    expired = verdict(signed(exp=int(time.time()) - 3600))
    assert expired.status_code == 403, expired.text
    assert "expired" in expired.json()["error"]

    wrong_aud = verdict(
        jwt_token(signing_key, team=TEAM, audience=["another-app"], kid="k1")
    )
    assert wrong_aud.status_code == 403, wrong_aud.text
    assert "bad_audience" in wrong_aud.json()["error"]

    # توقيع متلاعب فيه: نفس الـ header و الـ kid، بايت في وسط التوقيع مقلوب
    header_part, claims_part, signature = signed().split(".")
    middle = len(signature) // 2
    flipped = "A" if signature[middle] != "A" else "B"
    tampered = ".".join(
        [header_part, claims_part, signature[:middle] + flipped + signature[middle + 1 :]]
    )
    bad_signature = verdict(tampered)
    assert bad_signature.status_code == 403, bad_signature.text
    assert "bad_signature" in bad_signature.json()["error"]

    assert state["calls"] == 1, "التحقّق عاود جلب المفاتيح لكل توكن"


def test_a_failed_refresh_keeps_the_cached_keys_usable(server, monkeypatch, signing_key):
    """فشل تجاوز الكاش (kid جديد) ما يسمّمش الكاش: kid قديم مازال يعدّي.

    التجاوز يمشي بـ `record_failure=False`: فشلو ما يكتبش في الكاش السلبي،
    وإلا توكن صالح كان يعدّي قبل ثانية يولّي 403 لمدة 30 ثانية.
    """
    _configure(server, monkeypatch)
    payload = jwks_for(signing_key.public_key(), kid="old-kid")
    state = {"fail": False, "calls": 0}

    def get(_url, timeout=None):
        state["calls"] += 1
        if state["fail"]:
            raise OSError("no route to host")
        return _FakeResponse(payload)

    monkeypatch.setattr(security.requests, "get", get)
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))
    old_headers = {"Cf-Access-Jwt-Assertion": _signed(signing_key, "old-kid")}
    new_headers = {"Cf-Access-Jwt-Assertion": _signed(signing_key, "new-kid")}

    assert client.get(PROTECTED, headers=old_headers).status_code == 200
    assert state["calls"] == 1

    state["fail"] = True
    rotated = client.get(PROTECTED, headers=new_headers)
    assert rotated.status_code == 403, rotated.text
    assert "jwks_unavailable" in rotated.json()["error"]
    assert state["calls"] == 2
    assert security._JWKS_FAILURES == {}, "فشل التجاوز سمّم الكاش السلبي"

    still_valid = client.get(PROTECTED, headers=old_headers)
    assert still_valid.status_code == 200, still_valid.text
    assert state["calls"] == 2, "توكن صالح عاود كلّم الشبكة بعد فشل التجاوز"
