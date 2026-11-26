"""جرد مسارات `/api`: كل route عندها سياسة مكتوبة و مراجعة.

البوّابة في `web/server.py:96` (استثناء `/api/diag`) و `:99` (`check_api_access`)،
و الجلسة في `web/routers/auth.py:99-113`. التست ما يستنتجش السياسة من الكود،
باش route جديدة ولا استثناء جديد ما يعدّيش بلا ما يبان في المراجعة.
"""

from __future__ import annotations

import re

from starlette.testclient import TestClient

from web.routers import auth as auth_api

# public: بلا بوّابة الثقة و بلا جلسة — الاستثناء الوحيد المسموح.
# trust:  بوّابة الثقة برك، بلا جلسة (شاشة الدخول و الكاتالوغ).
# auth:   بوّابة الثقة + جلسة (+ CSRF على التعديلات).
API_POLICIES = {
    # التشخيص: لازم يوصل حتى للـ peer المبلوكّي، وإلا ما نعرفوش علاش تبلوكّا
    "/api/diag": "public",
    # بلا جلسة: الدخول، الـ bootstrap، و الكاتالوغ اللي تحتاجو شاشة الدخول
    "/api/auth/bootstrap": "trust",
    "/api/auth/login": "trust",
    "/api/auth/status": "trust",
    "/api/i18n": "trust",
    "/api/i18n/{locale}": "trust",
    # الباقي: جلسة
    "/api/admin/audit/export": "auth",
    "/api/admin/users": "auth",
    "/api/admin/users/{user_id}/role": "auth",
    "/api/approvals": "auth",
    "/api/approvals/{approval_id}/decide": "auth",
    "/api/audit": "auth",
    "/api/auth/logout": "auth",
    "/api/auth/sessions": "auth",
    "/api/auth/sessions/revoke": "auth",
    "/api/config": "auth",
    "/api/experience": "auth",
    "/api/file/delete": "auth",
    "/api/file/raw": "auth",
    "/api/file/read": "auth",
    "/api/file/save": "auth",
    "/api/me": "auth",
    "/api/me/persona": "auth",
    "/api/me/profile": "auth",
    "/api/memory": "auth",
    "/api/memory/playbook": "auth",
    "/api/memory/resolution": "auth",
    "/api/mode": "auth",
    "/api/models/pull": "auth",
    "/api/onboarding/submit": "auth",
    "/api/orgs": "auth",
    "/api/orgs/{org_id}": "auth",
    "/api/orgs/{org_id}/members": "auth",
    "/api/orgs/{org_id}/members/{user_id}": "auth",
    "/api/orgs/{org_id}/report": "auth",
    "/api/personas": "auth",
    "/api/projects": "auth",
    "/api/projects/templates": "auth",
    "/api/projects/{project_id}": "auth",
    "/api/projects/{project_id}/deploy-plan": "auth",
    "/api/projects/{project_id}/export": "auth",
    "/api/projects/{project_id}/file": "auth",
    "/api/projects/{project_id}/files": "auth",
    "/api/projects/{project_id}/mission": "auth",
    "/api/projects/{project_id}/preview": "auth",
    "/api/rag/add": "auth",
    "/api/rag/ingest": "auth",
    "/api/rag/search": "auth",
    "/api/rag/sources": "auth",
    "/api/rag/sources/{source_id}": "auth",
    "/api/router/plan": "auth",
    "/api/shell": "auth",
    "/api/skillpacks": "auth",
    "/api/skillpacks/{name}/disable": "auth",
    "/api/skillpacks/{name}/enable": "auth",
    "/api/skillpacks/{name}/eval": "auth",
    "/api/status": "auth",
    "/api/task": "auth",
    "/api/task/stream": "auth",
    "/api/tools": "auth",
    "/api/tools/{name}/invoke": "auth",
    "/api/update/apply": "auth",
    "/api/update/check": "auth",
    "/api/workspace/zip": "auth",
}


def _api_routes(app) -> set[str]:
    """كل مسارات `/api`، بما فيها اللي داخل `include_router` (FastAPI يغلّفها)."""
    found: set[str] = set()
    stack = list(app.routes)
    while stack:
        route = stack.pop()
        included = getattr(route, "original_router", None)
        if included is not None:
            stack.extend(included.routes)
            continue
        path = getattr(route, "path", "")
        if path.startswith("/api"):
            found.add(path)
    return found


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


def test_the_route_walker_sees_every_documented_path(server):
    """حرس: كان FastAPI بدّل شكل include_router، نفشلو هنا ماشي نعدّيو بسكات."""
    documented = {path for path in server.app.openapi()["paths"] if path.startswith("/api")}
    assert _api_routes(server.app) == documented


def test_every_api_route_has_a_reviewed_policy(server):
    routes = _api_routes(server.app)
    assert not routes - set(API_POLICIES), f"routes جديدة بلا سياسة: {sorted(routes - set(API_POLICIES))}"
    assert not set(API_POLICIES) - routes, f"سياسة لـ route ما بقاتش: {sorted(set(API_POLICIES) - routes)}"
    assert set(API_POLICIES.values()) == {"public", "trust", "auth"}


def test_diag_is_the_only_public_route(server):
    public = {path for path, policy in API_POLICIES.items() if policy == "public"}
    assert public == {"/api/diag"}


def test_trust_policies_match_the_session_free_list():
    """`trust` في اللائحة = نفس ما يعتبرو `enforce` بلا جلسة، بلا `/api/diag`."""
    session_free = {path for path, policy in API_POLICIES.items() if policy == "trust"}
    expected = {
        path
        for path in API_POLICIES
        if path in auth_api.PUBLIC_PATHS or path.startswith(auth_api.PUBLIC_PREFIXES)
    }
    assert session_free == expected


def test_untrusted_peer_gets_403_on_every_gated_route(server):
    """الاستثناء الوحيد هو `/api/diag`: كل route أخرى ترد 403 لـ peer عام."""
    client = TestClient(server.app, client=("203.0.113.5", 50000))
    gated = [path for path, policy in API_POLICIES.items() if policy != "public"]
    leaked = [path for path in gated if client.request("GET", _concrete(path)).status_code != 403]
    assert not leaked, f"مسارات عدّات لـ peer غير موثوق: {sorted(leaked)}"

    diag = client.get("/api/diag")
    assert diag.status_code == 200
    assert diag.json()["rule"] == "blocked"


def test_trust_routes_stay_session_free_once_accounts_exist(server):
    """بعد أول حساب: `trust` تخدم بلا جلسة، و `auth` ترد 401."""
    from core import auth as auth_core
    from core.db import get_db

    with get_db() as conn:
        auth_core.create_user(conn, "owner@example.tn", "s3cretpass", role="owner")

    client = TestClient(server.app, client=("127.0.0.1", 50000))
    assert client.get("/api/i18n/fr").status_code == 200
    assert client.get("/api/auth/status").status_code == 200
    assert client.get("/api/me").status_code == 401
    assert client.post("/api/auth/logout").status_code == 401
