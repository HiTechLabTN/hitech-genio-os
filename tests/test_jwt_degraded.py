"""الوضع المتدهور: PyJWT/cryptography ناقصين ولا JWKS ما تتوصلش.

المنصّة لازم تقلاع و `/api/diag` تجاوب، و الرفض يبان كسبب (`verifier_unavailable`
ولا `jwks_unavailable`) ماشي exception ولا عدّان بالسكات. كان
`cloudflare_access.team_domain` فارغ، السلوك القديم يبقى كيف ما هو.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from starlette.testclient import TestClient

from core import security

ROOT = Path(__file__).resolve().parent.parent
TEAM = "degraded.cloudflareaccess.com"
PROTECTED = "/api/i18n/fr"


def _client(server, peer: str) -> TestClient:
    return TestClient(server.app, client=(peer, 50000))


def _configure(server, monkeypatch, team: str = TEAM) -> None:
    config = dict(server.engine.config)
    config["security"] = {
        **config["security"],
        "cloudflare_access": {"team_domain": team, "audience": [], "jwks_url": ""},
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)


def _unsigned_token(alg: str = "RS256", kid: str = "test-kid") -> str:
    def part(payload: dict) -> str:
        raw = json.dumps(payload).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    header = part({"alg": alg, "kid": kid, "typ": "JWT"})
    claims = part({"iss": f"https://{TEAM}", "exp": 9999999999})
    return f"{header}.{claims}.c2ln"


def test_jwt_verifier_ready_reports_a_missing_module(monkeypatch):
    monkeypatch.setattr(security, "jwt", None)
    assert security.jwt_verifier_ready() is False


def test_missing_verifier_boots_diag_and_denies_the_tunnel_peer(server, monkeypatch):
    _configure(server, monkeypatch)
    monkeypatch.setattr(security, "jwt", None)

    diag = _client(server, "172.17.0.2").get(
        "/api/diag", headers={"Cf-Access-Jwt-Assertion": _unsigned_token()}
    )
    assert diag.status_code == 200
    assert diag.json()["cf_jwt"] == "verifier_unavailable"
    assert diag.json()["rule"] == "blocked"

    protected = _client(server, "172.17.0.2").get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": _unsigned_token()}
    )
    assert protected.status_code == 403
    assert "verifier_unavailable" in protected.json()["error"]


def test_missing_verifier_keeps_loopback_working(server, monkeypatch):
    _configure(server, monkeypatch)
    monkeypatch.setattr(security, "jwt", None)
    assert _client(server, "127.0.0.1").get(PROTECTED).status_code == 200


def test_missing_verifier_does_not_change_the_empty_team_domain_path(server, monkeypatch):
    _configure(server, monkeypatch, team="")
    monkeypatch.setattr(security, "jwt", None)
    client = _client(server, "172.17.0.2")
    response = client.get(PROTECTED, headers={"CF-Connecting-IP": "41.226.10.7"})
    assert response.status_code == 200
    diag = client.get("/api/diag", headers={"CF-Connecting-IP": "41.226.10.7"}).json()
    assert diag["cf_jwt"] == "header_only"
    assert diag["cf_access_configured"] is False


def test_unreachable_jwks_is_a_visible_denial(server, monkeypatch):
    _configure(server, monkeypatch)

    def boom(url: str):
        raise OSError("no route to host")

    monkeypatch.setattr(security, "_jwks", boom)
    status = _client(server, "10.0.0.5").get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": _unsigned_token()}
    )
    assert status.status_code == 403
    assert "jwks_unavailable" in status.json()["error"]
    diag = _client(server, "10.0.0.5").get(
        "/api/diag", headers={"Cf-Access-Jwt-Assertion": _unsigned_token()}
    )
    assert diag.status_code == 200
    assert diag.json()["cf_jwt"] == "jwks_unavailable"


DEGRADED_BOOT = textwrap.dedent(
    """
    import importlib.abc
    import sys

    BLOCKED = {"jwt", "cryptography"}

    class Blocker(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in BLOCKED:
                raise ImportError("blocked for test: " + name)
            return None

    sys.meta_path.insert(0, Blocker())

    from starlette.testclient import TestClient
    import web.server as server

    diag = TestClient(server.app, client=("203.0.113.5", 50000)).get("/api/diag")
    print("DIAG", diag.status_code, diag.json()["cf_jwt"])

    tunnel = TestClient(server.app, client=("172.17.0.2", 50000)).get(
        "/api/i18n/fr", headers={"Cf-Access-Jwt-Assertion": "a.b.c"}
    )
    print("TUNNEL", tunnel.status_code, "verifier_unavailable" in tunnel.json()["error"])

    loop = TestClient(server.app, client=("127.0.0.1", 50000)).get("/api/i18n/fr")
    print("LOOP", loop.status_code)
    """
)


def test_the_app_imports_and_boots_without_pyjwt_installed(tmp_path):
    """عملية جديدة بلا PyJWT/cryptography: import، تشغيل، و رفض مفهوم."""
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "GENIO_DATA_DIR": str(tmp_path / "data"),
        "GENIO_CF_ACCESS_TEAM_DOMAIN": TEAM,
    }
    proc = subprocess.run(
        [sys.executable, "-c", DEGRADED_BOOT],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "DIAG 200 verifier_unavailable" in proc.stdout
    assert "TUNNEL 403 True" in proc.stdout
    assert "LOOP 200" in proc.stdout
