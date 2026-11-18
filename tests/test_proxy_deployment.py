"""الإنتاج على go.hitech.tn: المنصّة ورى Cloudflare / nginx.

كل الطلبات توصل لـ uvicorn من 127.0.0.1 (tunnel ولا nginx)، و TLS يتكسّر في
Cloudflare. بلا هالتصحيح: IP الزائر = 127.0.0.1 للكل، و الكوكي بلا `Secure`.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from core import proxy, security

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "genio-demo-2026"

# الهيدرات اللي Cloudflare Access / Tunnel يحطّوهم وراء بعضهم
CF_IDENTITY = {
    "Cf-Access-Authenticated-User-Email": "azmi@hitech.tn",
    "Cf-Access-Jwt-Assertion": "eyJhbGciOiJSUzI1NiJ9.genio.test.sig",
    "Cf-Connecting-IP": "41.226.10.7",
}


def _request(headers=None, client=("127.0.0.1", 50000), scheme="http", app=None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": "/api/health",
        "raw_path": b"/api/health",
        "query_string": b"",
        "headers": raw,
        "client": client,
        "server": ("127.0.0.1", 8099),
    }
    if app is not None:
        scope["app"] = app
    return Request(scope)


# ---------------------------------------------------------------------------
# IP الحقيقي
# ---------------------------------------------------------------------------
def test_cloudflare_header_is_used_when_the_peer_is_the_local_proxy():
    req = _request({"CF-Connecting-IP": "41.226.10.7"})
    assert proxy.client_ip(req) == "41.226.10.7"


def test_forwarded_for_chain_takes_the_first_hop():
    req = _request({"X-Forwarded-For": "41.226.10.7, 162.158.1.1, 127.0.0.1"})
    assert proxy.client_ip(req) == "41.226.10.7"


def test_spoofed_headers_are_ignored_from_the_open_internet():
    req = _request({"CF-Connecting-IP": "1.2.3.4"}, client=("203.0.113.9", 1234))
    assert proxy.client_ip(req) == "203.0.113.9"


def test_garbage_header_falls_back_to_the_peer():
    req = _request({"CF-Connecting-IP": "not-an-ip"})
    assert proxy.client_ip(req) == "127.0.0.1"


def test_ipv6_is_normalised():
    req = _request({"CF-Connecting-IP": "2a01:cb00::1"})
    assert proxy.client_ip(req) == "2a01:cb00::1"


# ---------------------------------------------------------------------------
# HTTPS ورى البروكسي
# ---------------------------------------------------------------------------
def test_https_is_detected_from_the_forwarded_proto():
    assert proxy.is_https(_request({"X-Forwarded-Proto": "https"})) is True
    assert proxy.is_https(_request({"X-Forwarded-Proto": "http"})) is False


def test_https_is_detected_from_cloudflare_headers():
    assert proxy.is_https(_request({"CF-Visitor": '{"scheme":"https"}'})) is True
    assert proxy.is_https(_request({"CF-Connecting-IP": "41.226.10.7"})) is True


def test_https_headers_from_a_remote_peer_are_not_trusted():
    req = _request({"X-Forwarded-Proto": "https"}, client=("203.0.113.9", 1234))
    assert proxy.is_https(req) is False


def test_session_cookie_is_secure_when_cloudflare_terminates_tls(loopback):
    loopback.post(
        "/api/auth/bootstrap",
        json={"email": "owner@hitech.tn", "password": PASSWORD},
    )
    proxied = loopback.post(
        "/api/auth/login",
        json={"email": "owner@hitech.tn", "password": PASSWORD},
        headers={"X-Forwarded-Proto": "https", "CF-Connecting-IP": "41.226.10.7"},
    )
    assert proxied.status_code == 200
    cookie = proxied.headers["set-cookie"].lower()
    assert "genio_session" in cookie
    assert "secure" in cookie


def test_session_cookie_stays_plain_on_plain_http(loopback):
    loopback.post(
        "/api/auth/bootstrap",
        json={"email": "owner@hitech.tn", "password": PASSWORD},
    )
    plain = loopback.post(
        "/api/auth/login",
        json={"email": "owner@hitech.tn", "password": PASSWORD},
    )
    assert plain.status_code == 200
    assert "secure" not in plain.headers["set-cookie"].lower()


# ---------------------------------------------------------------------------
# trusted_networks: peer الـ tunnel يعدّي، و الإنترنت يبقى 403
# ---------------------------------------------------------------------------
def test_trusted_networks_default_to_loopback_and_the_tunnel_subnets():
    assert security.DEFAULT_TRUSTED_NETWORKS == (
        "127.0.0.1/8",
        "::1",
        "10.0.0.0/8",
        "172.16.0.0/12",
    )


@pytest.mark.parametrize("peer", ["127.0.0.1", "10.1.2.3", "172.16.4.5", "172.31.9.9"])
def test_trusted_peer_passes_and_the_real_ip_comes_from_cloudflare_headers(server, peer):
    """peer من loopback/10.x/172.16.x ⇒ 200، و IP الزائر من هيدرات Cloudflare."""
    client = TestClient(server.app, client=(peer, 50000))
    response = client.get("/api/i18n/fr", headers=CF_IDENTITY)
    assert response.status_code == 200, response.text

    assert proxy.client_ip(_request(CF_IDENTITY, client=(peer, 50000), app=server.app)) == "41.226.10.7"


@pytest.mark.parametrize("peer", ["203.0.113.7", "41.226.10.7", "8.8.8.8"])
def test_public_peer_is_403_even_with_cloudflare_identity_headers(server, peer):
    """عنوان عام ما يتصدّقش حتى لو زيّد Cf-Access + Cf-Connecting-IP."""
    client = TestClient(server.app, client=(peer, 50000))
    response = client.get("/api/i18n/fr", headers=CF_IDENTITY)
    assert response.status_code == 403, peer
    assert peer in response.json()["error"]

    # و IP الزائر يبقى IP متاع الـ peer، بلا ما يتأثر بـ CF-Connecting-IP المزيّف
    assert proxy.client_ip(_request(CF_IDENTITY, client=(peer, 50000), app=server.app)) == peer


def test_trusted_network_peer_without_cloudflare_headers_is_still_refused(server):
    client = TestClient(server.app, client=("172.16.4.5", 50000))
    assert client.get("/api/i18n/fr").status_code == 403


def test_trusted_networks_can_be_extended_from_the_environment(server, monkeypatch):
    monkeypatch.setenv(
        "GENIO_TRUSTED_NETWORKS", "127.0.0.1/8,::1,10.0.0.0/8,172.16.0.0/12,192.168.5.0/24"
    )
    client = TestClient(server.app, client=("192.168.5.9", 50000))
    assert client.get("/api/i18n/fr", headers=CF_IDENTITY).status_code == 200


# ---------------------------------------------------------------------------
# trusted_networks: client_ip()/is_https() يقراو الهيدرات من peer الـ tunnel
# ---------------------------------------------------------------------------
_SPOOFED_HEADERS = [
    ("CF-Connecting-IP", "41.226.10.7"),
    ("True-Client-IP", "41.226.10.8"),
    ("X-Forwarded-For", "41.226.10.9, 162.158.1.1"),
]


@pytest.mark.parametrize("peer", ["172.17.0.2", "10.0.0.5"])
@pytest.mark.parametrize("header,value", _SPOOFED_HEADERS)
@pytest.mark.parametrize("network", ["config", "env"])
def test_trusted_network_peer_gets_its_client_ip_and_https_from_the_headers(
    server, monkeypatch, peer, header, value, network
):
    """peer 172.x/10.x داخل trusted_networks ⇒ هيدرات البروكسي مقبولة."""
    if network == "env":
        monkeypatch.setenv(
            "GENIO_TRUSTED_NETWORKS", "127.0.0.1/8,::1,10.0.0.0/8,172.16.0.0/12"
        )
    headers = {header: value, "CF-Ray": "8a1b2c3d4e5f", "X-Forwarded-Proto": "https"}
    expected = value.split(",")[0].strip()

    req = _request(headers, client=(peer, 50000), app=server.app)
    assert proxy.client_ip(req) == expected
    assert proxy.is_https(req) is True

    response = TestClient(server.app, client=(peer, 50000)).get("/api/i18n/fr", headers=headers)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("peer", ["203.0.113.7", "41.226.10.7"])
@pytest.mark.parametrize("header,value", _SPOOFED_HEADERS)
def test_public_peer_cannot_borrow_the_headers_even_with_cloudflare_evidence(
    server, peer, header, value
):
    """peer من الإنترنت: الهيدرات تتجاهل، و /api يبقى 403."""
    headers = {header: value, "CF-Ray": "8a1b2c3d4e5f", "X-Forwarded-Proto": "https"}

    req = _request(headers, client=(peer, 50000), app=server.app)
    assert proxy.client_ip(req) == peer
    assert proxy.is_https(req) is False

    response = TestClient(server.app, client=(peer, 50000)).get("/api/i18n/fr", headers=headers)
    assert response.status_code == 403, response.text
    assert peer in response.json()["error"]


# ---------------------------------------------------------------------------
# ملفات النشر على سيرفر TN
# ---------------------------------------------------------------------------
def test_systemd_unit_runs_from_the_production_directory():
    unit = (ROOT / "deployment" / "genio-os.service").read_text(encoding="utf-8")
    assert "WorkingDirectory=/data/genio-os" in unit
    assert "Environment=GENIO_DATA_DIR=/data/genio-os" in unit
    assert "--host 127.0.0.1" in unit
    # بلا proxy headers في ExecStart: كان uvicorn يعوّض request.client بعنوان
    # الزائر، فالـ peer loopback يبان عام و يتصدّ 403. core/proxy.py يعالجهم.
    exec_start = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
    assert "--proxy-headers" not in exec_start
    assert "--forwarded-allow-ips" not in exec_start


def test_render_unit_swaps_the_service_account_only():
    """User=genio ماشي شرط: السكربت يبدّلو بمالك الـ checkout."""
    rendered = subprocess.run(
        ["sh", str(ROOT / "deployment" / "render_unit.sh"),
         str(ROOT / "deployment" / "genio-os.service"), "nobody"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "User=nobody" in rendered
    assert "User=genio" not in rendered
    exec_start = next(line for line in rendered.splitlines() if line.startswith("ExecStart="))
    assert exec_start == (
        "ExecStart=/data/genio-os/venv/bin/python -m uvicorn web.server:app --host 127.0.0.1 --port 8099"
    )


def test_render_unit_refuses_an_account_that_does_not_exist():
    result = subprocess.run(
        ["sh", str(ROOT / "deployment" / "render_unit.sh"),
         str(ROOT / "deployment" / "genio-os.service"), "genio-does-not-exist"],
        capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "ما فمّاش يوزر" in result.stderr


def test_nginx_vhost_keeps_sse_unbuffered_and_forwards_the_real_ip():
    conf = (ROOT / "deployment" / "nginx-go.hitech.tn.conf").read_text(encoding="utf-8")
    assert "server_name go.hitech.tn" in conf
    assert "proxy_buffering off" in conf
    assert "CF-Connecting-IP" in conf
    assert "proxy_pass http://127.0.0.1:8099" in conf
    assert "proxy_read_timeout 3600s" in conf


def test_deployment_readme_documents_the_domain_and_directory():
    readme = (ROOT / "deployment" / "README.md").read_text(encoding="utf-8")
    assert "go.hitech.tn" in readme
    assert "/data/genio-os" in readme
    assert "cloudflared" in readme


def test_api_token_is_not_required_behind_the_local_proxy(loopback):
    """ورى tunnel/nginx الـ peer هو 127.0.0.1 → /api يخدم بلا token."""
    response = loopback.get("/api/i18n/fr")
    assert response.status_code == 200
