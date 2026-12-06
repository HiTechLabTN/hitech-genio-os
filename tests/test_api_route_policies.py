"""جرد مسارات `/api`: كل route عندها سياسة و قرار دور مكتوبين و مراجعين.

البوّابة في `web/server.py:96` (استثناء `/api/diag`) و `:99` (`check_api_access`)،
و الجلسة في `web/routers/auth.py:99-113`. التست ما يستنتجش القرار من الكود،
باش route جديدة ولا استثناء جديد ما يعدّيش بلا ما يبان في المراجعة: كل مسار
ماشي public/trust لازم يكون في `ROLE_ROUTES` ولا في `MEMBER_ROUTES`.
"""

from __future__ import annotations

import re

from starlette.testclient import TestClient

from web.routers import auth as auth_api

# الاستثناء الوحيد من بوّابة الثقة: التشخيص لازم يوصل حتى للـ peer المبلوكّي.
PUBLIC_ROUTES = frozenset({"/api/diag"})

# بوّابة الثقة برك، بلا جلسة: الدخول، الـ bootstrap، و الكاتالوغ اللي تحتاجو
# شاشة الدخول.
TRUST_ROUTES = frozenset(
    {
        "/api/auth/bootstrap",
        "/api/auth/login",
        "/api/auth/register",
        "/api/auth/status",
        "/api/i18n",
        "/api/i18n/{locale}",
    }
)

# الباقي: بوّابة الثقة + جلسة (+ CSRF على التعديلات).
AUTH_ROUTES = (
    "/api/admin/audit/export",
    "/api/admin/users",
    "/api/admin/users/{user_id}/role",
    "/api/approvals",
    "/api/approvals/{approval_id}/decide",
    "/api/audit",
    "/api/auth/logout",
    "/api/auth/password",
    "/api/auth/sessions",
    "/api/auth/sessions/revoke",
    "/api/config",
    "/api/experience",
    "/api/file/delete",
    "/api/file/raw",
    "/api/file/read",
    "/api/file/save",
    "/api/me",
    "/api/me/persona",
    "/api/me/profile",
    "/api/memory",
    "/api/memory/playbook",
    "/api/memory/resolution",
    "/api/mode",
    "/api/models/pull",
    "/api/onboarding/submit",
    "/api/orgs",
    "/api/orgs/{org_id}",
    "/api/orgs/{org_id}/members",
    "/api/orgs/{org_id}/members/{user_id}",
    "/api/orgs/{org_id}/report",
    "/api/personas",
    "/api/projects",
    "/api/projects/templates",
    "/api/projects/{project_id}",
    "/api/projects/{project_id}/deploy-plan",
    "/api/projects/{project_id}/export",
    "/api/projects/{project_id}/file",
    "/api/projects/{project_id}/files",
    "/api/projects/{project_id}/mission",
    "/api/projects/{project_id}/preview",
    "/api/rag/add",
    "/api/rag/ingest",
    "/api/rag/search",
    "/api/rag/sources",
    "/api/rag/sources/{source_id}",
    "/api/router/plan",
    "/api/shell",
    "/api/skillpacks",
    "/api/skillpacks/{name}/disable",
    "/api/skillpacks/{name}/enable",
    "/api/skillpacks/{name}/eval",
    "/api/status",
    "/api/task",
    "/api/task/stream",
    "/api/tools",
    "/api/tools/{name}/invoke",
    "/api/update/apply",
    "/api/update/check",
    "/api/workspace/zip",
)

# قرار الدور على المسارات المحمية (ماشي public/trust)، مفتاح (method, path) خاطر
# نفس المسار ينجم يختلف من طريقة لطريقة (`/api/admin/users` GET/POST).
#
# ROLE_ROUTES: مسار إداري بدور أدنى — الحكم في الكود هو `has_role(user, "admin")`
# ولا `has_role(user, "owner")` (و رسالة `admin only` / `owner only`).
ROLE_ROUTES = {
    ("GET", "/api/admin/audit/export"): "admin",
    ("GET", "/api/admin/users"): "admin",
    ("POST", "/api/admin/users"): "admin",
    ("POST", "/api/admin/users/{user_id}/role"): "owner",
    ("GET", "/api/audit"): "admin",
    ("POST", "/api/shell"): "admin",
    ("POST", "/api/skillpacks/{name}/disable"): "admin",
    ("POST", "/api/skillpacks/{name}/enable"): "admin",
}

# MEMBER_ROUTES: متاح لعضو داخل (viewer فأكثر)، بلا دور منصّة.
# - `POST /api/orgs/{org_id}/members` و `DELETE .../{user_id}` و `.../report`
#   يتلوّجو بـ `orgs.require_member(..., minimum="admin")` = admin متاع المؤسسة،
#   ماشي دور المنصّة.
# - `POST /api/shell` و `POST /api/update/apply` زايدين feature gate
#   (`security.enable_shell` / `enable_update`) — ماشي قرار دور.
# - `POST /api/tools/{name}/invoke` يتحكّم فيه `min_role` متاع الأداة في
#   `core/tools.py`، و `/api/approvals` يفيّلتر الصفوف حسب المستعمل.
MEMBER_ROUTES = {
    ("GET", "/api/approvals"),
    ("POST", "/api/approvals/{approval_id}/decide"),
    ("POST", "/api/auth/logout"),
    # كل مستعمل داخل يبدّل كلمة سرو هو برك (بكلمة السر القديمة)، بلا دور منصّة.
    ("POST", "/api/auth/password"),
    ("GET", "/api/auth/sessions"),
    ("POST", "/api/auth/sessions/revoke"),
    ("POST", "/api/config"),
    ("GET", "/api/experience"),
    ("POST", "/api/file/delete"),
    ("GET", "/api/file/raw"),
    ("POST", "/api/file/read"),
    ("POST", "/api/file/save"),
    ("GET", "/api/me"),
    ("GET", "/api/me/persona"),
    ("PATCH", "/api/me/profile"),
    ("GET", "/api/memory"),
    ("POST", "/api/memory/playbook"),
    ("POST", "/api/memory/resolution"),
    ("POST", "/api/mode"),
    ("POST", "/api/models/pull"),
    ("POST", "/api/onboarding/submit"),
    ("GET", "/api/orgs"),
    ("POST", "/api/orgs"),
    ("GET", "/api/orgs/{org_id}"),
    ("DELETE", "/api/orgs/{org_id}/members/{user_id}"),
    ("GET", "/api/orgs/{org_id}/members"),
    ("POST", "/api/orgs/{org_id}/members"),
    ("GET", "/api/orgs/{org_id}/report"),
    ("GET", "/api/personas"),
    ("GET", "/api/projects"),
    ("POST", "/api/projects"),
    ("GET", "/api/projects/templates"),
    ("GET", "/api/projects/{project_id}"),
    ("POST", "/api/projects/{project_id}/deploy-plan"),
    ("GET", "/api/projects/{project_id}/export"),
    ("GET", "/api/projects/{project_id}/file"),
    ("GET", "/api/projects/{project_id}/files"),
    ("POST", "/api/projects/{project_id}/mission"),
    ("GET", "/api/projects/{project_id}/preview"),
    ("POST", "/api/rag/add"),
    ("POST", "/api/rag/ingest"),
    ("POST", "/api/rag/search"),
    ("GET", "/api/rag/sources"),
    ("DELETE", "/api/rag/sources/{source_id}"),
    ("GET", "/api/router/plan"),
    ("GET", "/api/skillpacks"),
    ("POST", "/api/skillpacks/{name}/eval"),
    ("GET", "/api/status"),
    ("POST", "/api/task"),
    ("POST", "/api/task/stream"),
    ("GET", "/api/tools"),
    ("POST", "/api/tools/{name}/invoke"),
    ("POST", "/api/update/apply"),
    ("GET", "/api/update/check"),
    ("GET", "/api/workspace/zip"),
}

API_POLICIES = {
    **{path: "public" for path in PUBLIC_ROUTES},
    **{path: "trust" for path in TRUST_ROUTES},
    **{path: "auth" for path in AUTH_ROUTES},
}

PASSWORD = "genio-test-pass"

# جسم الطلب اللي يوصل لفحص الدور: كان الجسم غالط يرد 422 قبل ما يتحقّق الدور.
ROLE_BODIES = {
    "/api/admin/users": {"email": "new@hitech.tn", "password": PASSWORD, "role": "member"},
    "/api/admin/users/{user_id}/role": {"role": "viewer"},
    "/api/shell": {"cmd": "echo nope"},
}

HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _app_routes(app) -> set[tuple[str, str]]:
    """(method, path) لكل مسار `/api`؛ `include_router` يغلّف الراوتر، فيلزم نفكّو."""
    routes: set[tuple[str, str]] = set()
    for entry in app.routes:
        for route in getattr(getattr(entry, "original_router", None), "routes", [entry]):
            path = getattr(route, "path", "")
            if not path.startswith("/api"):
                continue
            for method in getattr(route, "methods", None) or {"GET"}:
                if method in HTTP_METHODS:
                    routes.add((method, path))
    return routes


def _api_routes(app) -> set[str]:
    return {path for _, path in _app_routes(app)}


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


def _gated_routes(app) -> set[tuple[str, str]]:
    """المسارات المحمية: ماشي public (التشخيص) و ماشي trust (بلا جلسة)."""
    session_free = PUBLIC_ROUTES | TRUST_ROUTES
    return {(method, path) for method, path in _app_routes(app) if path not in session_free}


def test_every_gated_route_has_one_explicit_role_decision(server):
    """route محمية جديدة بلا سطر = فشل، في أي نطاق (ماشي `/api/admin/` برك)."""
    gated = _gated_routes(server.app)
    decided = set(ROLE_ROUTES) | set(MEMBER_ROUTES)
    assert not gated - decided, f"routes بلا قرار على الدور: {sorted(gated - decided)}"
    assert not decided - gated, f"قرار على routes ما بقاتش ولا ماشي محمية: {sorted(decided - gated)}"


def test_role_decisions_do_not_conflict():
    assert not set(ROLE_ROUTES) & set(MEMBER_ROUTES), "مسار في الجدولين"
    assert set(ROLE_ROUTES.values()) <= {"admin", "owner"}


def test_member_is_refused_on_every_admin_route(server, monkeypatch):
    """عضو عادي ياخذ 403 على كل سطر في عمود الدور (shell مباشرة بعد الـ feature gate)."""
    monkeypatch.setenv("GENIO_ENABLE_SHELL", "1")
    owner = TestClient(server.app, client=("127.0.0.1", 50000))
    owner.csrf = owner.post(
        "/api/auth/bootstrap",
        json={"email": "owner@hitech.tn", "password": PASSWORD, "display_name": "Owner"},
    ).json()["csrf"]
    created = owner.post(
        "/api/admin/users",
        json={"email": "member@hitech.tn", "password": PASSWORD, "role": "member"},
        headers={"X-Genio-CSRF": owner.csrf},
    )
    assert created.status_code == 200, created.text

    member = TestClient(server.app, client=("127.0.0.1", 50000))
    member.csrf = member.post(
        "/api/auth/login", json={"email": "member@hitech.tn", "password": PASSWORD}
    ).json()["csrf"]
    member.headers["X-Genio-CSRF"] = member.csrf

    leaked = []
    for (method, path), role in ROLE_ROUTES.items():
        body = ROLE_BODIES.get(path)
        response = member.request(method, _concrete(path), **({"json": body} if body else {}))
        is_json = response.headers.get("content-type", "").startswith("application/json")
        error = response.json().get("error", "") if is_json else ""
        if response.status_code != 403 or f"{role} only" not in error:
            leaked.append((method, path, response.status_code, response.text[:80]))
    assert not leaked, f"مسارات إدارية عدّات لعضو: {leaked}"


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
