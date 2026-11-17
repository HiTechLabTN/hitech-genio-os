"""Vérification de la couche sécurité (المرحلة 0 / Sprint 0).

Couvre les résultats attendus par les deux plans :
- loopback sans token  -> l'API répond ;
- distant sans token   -> refus (403) ;
- token configuré      -> 401 sans token, 200 avec le bon token ;
- shell et git pull    -> désactivés par défaut, activables explicitement.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

PASSWORD = "genio-test-pass"


def _bootstrap(client, email="owner@hitech.tn"):
    response = client.post("/api/auth/bootstrap", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()["csrf"]


def _login(server, email):
    client = TestClient(server.app, client=("127.0.0.1", 50000))
    response = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return client, response.json()["csrf"]


def test_status_ok_from_loopback(loopback):
    response = loopback.get("/api/status")
    assert response.status_code == 200, response.text
    body = response.json()
    assert "telemetry" in body
    assert len(body["agents"]) == 6


def test_remote_without_token_is_refused(remote):
    response = remote.get("/api/status")
    assert response.status_code == 403
    error = response.json()["error"]
    # الرسالة لازم تسمّي الـ peer و تقول كيفاش ينضاف كبروكسي موثوق
    assert "not reachable" in error
    assert "trusted_proxies" in error or "GENIO_TRUSTED_PROXIES" in error


def test_remote_cannot_use_shell_or_files(remote):
    assert remote.post("/api/shell", json={"cmd": "echo pwned"}).status_code == 403
    assert remote.post("/api/file/read", json={"path": "config.json"}).status_code == 403


def test_token_is_required_when_configured(remote, monkeypatch):
    monkeypatch.setenv("GENIO_API_TOKEN", "s3cret-token")

    assert remote.get("/api/status").status_code == 401
    assert remote.get("/api/status", headers={"X-Genio-Token": "wrong"}).status_code == 401

    ok = remote.get("/api/status", headers={"X-Genio-Token": "s3cret-token"})
    assert ok.status_code == 200

    bearer = remote.get("/api/status", headers={"Authorization": "Bearer s3cret-token"})
    assert bearer.status_code == 200

    query = remote.get("/api/status", params={"token": "s3cret-token"})
    assert query.status_code == 200


def test_shell_disabled_by_default(loopback):
    response = loopback.post("/api/shell", json={"cmd": "echo hello"})
    assert response.status_code == 403
    assert "disabled" in response.json()["error"]


def test_shell_works_only_when_explicitly_enabled(loopback, monkeypatch):
    monkeypatch.setenv("GENIO_ENABLE_SHELL", "1")
    csrf = _bootstrap(loopback)

    response = loopback.post(
        "/api/shell", json={"cmd": "echo genio-shell-ok"}, headers={"X-Genio-CSRF": csrf}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["returncode"] == 0
    assert "genio-shell-ok" in body["output"]


def test_shell_denied_without_a_session_even_when_enabled(loopback, monkeypatch):
    """الـ env var وحدها ما تكفيش: بلا owner/admin ما فمّاش تنفيذ."""
    monkeypatch.setenv("GENIO_ENABLE_SHELL", "1")

    response = loopback.post("/api/shell", json={"cmd": "echo pwned"})
    assert response.status_code == 403
    assert "admin only" in response.json()["error"]


def test_shell_is_admin_only(server, monkeypatch):
    monkeypatch.setenv("GENIO_ENABLE_SHELL", "1")
    owner = TestClient(server.app, client=("127.0.0.1", 50000))
    csrf = _bootstrap(owner)

    for email, role in (("member@hitech.tn", "member"), ("admin@hitech.tn", "admin")):
        created = owner.post(
            "/api/admin/users",
            json={"email": email, "password": PASSWORD, "role": role},
            headers={"X-Genio-CSRF": csrf},
        )
        assert created.status_code == 200, created.text

    member, member_csrf = _login(server, "member@hitech.tn")
    denied = member.post(
        "/api/shell", json={"cmd": "echo nope"}, headers={"X-Genio-CSRF": member_csrf}
    )
    assert denied.status_code == 403
    assert "admin only" in denied.json()["error"]

    admin, admin_csrf = _login(server, "admin@hitech.tn")
    allowed = admin.post(
        "/api/shell", json={"cmd": "echo admin-ok"}, headers={"X-Genio-CSRF": admin_csrf}
    )
    assert allowed.status_code == 200, allowed.text
    assert "admin-ok" in allowed.json()["output"]


def test_update_apply_disabled_by_default(loopback):
    response = loopback.post("/api/update/apply")
    assert response.status_code == 403
    assert "disabled" in response.json()["error"]


def test_path_traversal_is_blocked(loopback):
    response = loopback.post("/api/file/read", json={"path": "../../etc/passwd"})
    assert response.status_code == 404


def test_workspace_zip_is_served(loopback):
    response = loopback.get("/api/workspace/zip")
    assert response.status_code == 200
    assert response.content[:2] == b"PK"


def test_index_is_rtl_arabic(loopback):
    response = loopback.get("/")
    assert response.status_code == 200
    html = response.text
    assert 'dir="rtl"' in html
    assert 'lang="ar"' in html


@pytest.mark.parametrize("path", ["/api/status", "/api/memory", "/api/update/check"])
def test_read_endpoints_open_on_loopback(loopback, path):
    assert loopback.get(path).status_code == 200
