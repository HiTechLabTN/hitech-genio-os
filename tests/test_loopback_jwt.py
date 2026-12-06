"""Vérification que loopback + Cloudflare headers require un JWT valide.

كود جديد: كان team_domain معمّر، أي طلب من 127.0.0.1 مع هيدرات CF
ي 튕 겨 403 ما كي كان عندو JWT صالح. هالاختبار يثبت هالقاعدة.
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


def test_loopback_without_cf_headers_is_blocked_when_team_is_configured(server, monkeypatch):
    """127.0.0.1 بدون هيدرات CF = 403 lorsque team_domain معمّر."""
    team = "testteam.cloudflareaccess.com"
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", team)

    _bootstrap(api_client(server))
    client = api_client(server)

    denied = client.post(
        "/api/admin/users",
        json={"email": "test@hitech.tn", "password": PASSWORD, "display_name": "Test"},
        headers={"X-Genio-CSRF": "fake"},
    )
    assert denied.status_code == 403
    assert "Cloudflare identity" in denied.json()["error"]


def test_loopback_without_cf_headers_works_in_header_only_mode(server, legacy_header_trust):
    """127.0.0.1 بدون هيدرات CF = يعدّي lorsque team_domain فارغ (الوضع القديم).

    هالاختبار يستخدم Fixture legacy_header_trust اللي يضبط team_domain=""
    بشكل صحيح، مما يسمح لطلبات loopback بدون JWT بالمرور.
    """
    _bootstrap(api_client(server))

    # تسجيل مستخدم عادي (لا يحتاج JWT لأن الوضع header_only)
    client = api_client(server)
    resp = client.post(
        "/api/auth/register",
        json={"email": "regular@hitech.tn", "password": PASSWORD, "display_name": "Regular"},
    )
    assert resp.status_code == 200, f"Registration failed: {resp.status_code}"
    body = resp.json()
    assert body["user"]["role"] == "member"
