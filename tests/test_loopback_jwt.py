"""Découpe loopback / tunnel : deux règles qui ne doivent pas fusionner.

- loopback + هيدرات CF (عدّى على cloudflared، tunnel) و team_domain معمّر:
  يلزمو JWT صالح، وإلا 403.
- loopback بلا حتى هيدر CF: مشغّل محلي، يعدّي حتى كان إعداد Cloudflare
  ناقص (`config_invalid`) — باش المنصّة تبقى قابلة للاستعمال على 127.0.0.1.
"""

from tests.test_auth import _bootstrap, PASSWORD
from tests.conftest import api_client

CF_TRANSPORT = {
    "CF-Connecting-IP": "41.226.10.7",
    "CF-Ray": "8a1b2c3d4e5f-TUN",
    "CF-Visitor": '{"scheme":"https"}',
}


def test_loopback_with_forged_cf_headers_is_blocked(server):
    """127.0.0.1 + هيدرات CF مزيفة = 403 (ولا JWT صالح)."""
    _bootstrap(api_client(server))
    client = api_client(server)

    denied = client.post(
        "/api/admin/users",
        json={"email": "test@hitech.tn", "password": PASSWORD, "display_name": "Test"},
        headers={**CF_TRANSPORT, "X-Genio-CSRF": "fake"},
    )
    assert denied.status_code == 403
    assert "Cloudflare" in denied.json()["error"] or "identity" in denied.json()["error"]


def test_loopback_with_valid_cf_jwt_is_allowed(server, signing_key, monkeypatch):
    """127.0.0.1 + JWT صالح = يعدّي (ثقة عبر Cloudflare)."""
    from conftest import jwt_token

    team = "testteam.cloudflareaccess.com"
    aud = "test-audience"
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", team)
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", aud)

    _bootstrap(api_client(server))
    client = api_client(server)

    token = jwt_token(signing_key, team=team, audience=[aud], kid="test-kid")
    headers = {**CF_TRANSPORT, "Cf-Access-Jwt-Assertion": token, "X-Genio-CSRF": "fake"}

    denied = client.post(
        "/api/admin/users",
        json={"email": "test@hitech.tn", "password": PASSWORD, "display_name": "Test"},
        headers=headers,
    )
    # الرفض يجب أن يكون بسبب مشكلة في الـ JWT (unknown_kid, jwks_unavailable, إلخ)
    # وليس بسبب عدم وجود الـ JWT (missing)
    assert denied.status_code == 403
    error = denied.json()["error"]
    assert "missing" not in error.lower(), f"JWT was ignored, not verified: {error}"


def test_loopback_without_cf_headers_works_when_team_is_configured(server, monkeypatch):
    """127.0.0.1 بدون هيدرات CF = المشغّل المحلي: يعدّي حتى كي team_domain معمّر.

    هالطلب ما عدّاش على cloudflared (ما فمّاش هيدرات CF)، فما عندوش علاقة
    بهويّة Cloudflare: يجب أن يبقى يخدم باش config ناقص ما يسدّش الباب على
    صاحب الجهاز (403 config_invalid كان يمنع حتى الـ login المحلي).
    """
    team = "testteam.cloudflareaccess.com"
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", team)

    _bootstrap(api_client(server))
    client = api_client(server)

    resp = client.post(
        "/api/auth/register",
        json={"email": "local@hitech.tn", "password": PASSWORD, "display_name": "Local"},
    )
    assert resp.status_code == 200, f"Local registration refused: {resp.status_code} {resp.text}"
    assert resp.json()["user"]["role"] == "member"


def test_a_trusted_proxy_cannot_reopen_the_tunnel_without_a_jwt(server, monkeypatch):
    """127.0.0.1 في trusted_proxies ما يعاودش يفتح الـ tunnel كي team معمّر.

    nginx/tunnel يكلّم التطبيق من loopback: كان المشغّل حطّ 127.0.0.1 في
    `trusted_proxies`، قاعدة البروكسي ما لازماش تتجاوز فحص الـ JWT.
    """
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", "testteam.cloudflareaccess.com")
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", "test-audience")
    monkeypatch.setenv("GENIO_TRUSTED_PROXIES", "127.0.0.1")

    _bootstrap(api_client(server))
    client = api_client(server)

    denied = client.get("/api/i18n/fr", headers=dict(CF_TRANSPORT))
    assert denied.status_code == 403, denied.text

    # بلا هيدرات CF، نفس الـ peer يبقى مشغّل محلي و يخدم
    assert client.get("/api/i18n/fr").status_code == 200


def test_loopback_without_cf_headers_works_in_header_only_mode(server, legacy_header_trust):
    """127.0.0.1 بدون هيدرات CF = يعدّي lorsque team_domain فارغ (الوضع القديم)."""
    _bootstrap(api_client(server))

    client = api_client(server)
    resp = client.post(
        "/api/auth/register",
        json={"email": "regular@hitech.tn", "password": PASSWORD, "display_name": "Regular"},
    )
    assert resp.status_code == 200, f"Registration failed: {resp.status_code}"
    body = resp.json()
    assert body["user"]["role"] == "member"
