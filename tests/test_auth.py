"""Vérification de la Phase 1 — الهوية والمستخدمين (Plan v1 §4.1).

معيار القبول: مستعملين 2 ما يشوفوش بعضهم؛ admin يشوف الكل؛ tests تغطّي auth.
"""

from __future__ import annotations

import pytest

from conftest import api_client

PASSWORD = "genio-test-pass"
REGISTER = "/api/auth/register"
OWNER_EMAILS = ("azmi@hitech.tn", "azmi.hitech@gmail.com")


def _bootstrap(client, email="owner@hitech.tn", password=PASSWORD):
    return client.post(
        "/api/auth/bootstrap",
        json={"email": email, "password": password, "display_name": "Owner"},
    )


def _login(client, email, password=PASSWORD):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def _create_member(owner_client, email, role="member", password=PASSWORD):
    return owner_client.post(
        "/api/admin/users",
        json={"email": email, "password": password, "display_name": email, "role": role},
        headers={"X-Genio-CSRF": owner_client.csrf},
    )


def test_bootstrap_creates_owner_once(server):
    client = api_client(server)
    response = _bootstrap(client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["role"] == "owner"
    assert body["role_label"] == "المالك"
    assert body["csrf"]

    again = _bootstrap(api_client(server), email="second@hitech.tn")
    assert again.status_code == 409


# ---------------------------------------------------------------------------
# التسجيل بالإيميل: عضو جديد، و إيميلات المنصّة = owner/admin أوتوماتيكيًا
# ---------------------------------------------------------------------------
def _register(client, email, password=PASSWORD, name="", headers=None):
    return client.post(
        REGISTER,
        json={"email": email, "password": password, "display_name": name},
        headers=headers or {},
    )


def test_a_new_user_can_register_with_an_email(server):
    """بعد المالك الأوّل: أي حدّ يسجّل بالإيميل، يولّي عضو و يدخل مباشرة."""
    _bootstrap(api_client(server))
    client = api_client(server)

    response = _register(client, "nouveau@hitech.tn", name="Nouveau")
    assert response.status_code == 200, response.text
    assert response.json()["user"]["role"] == "member"
    assert response.json()["csrf"]

    # الجلسة تخلقت مع التسجيل، أما عضو ماشي إداري
    assert client.get("/api/me").json()["user"]["email"] == "nouveau@hitech.tn"
    assert client.get("/api/admin/users").status_code == 403


@pytest.mark.parametrize("email", OWNER_EMAILS)
def test_the_platform_owner_emails_register_as_owner(server, email):
    """`azmi@hitech.tn` و `azmi.hitech@gmail.com` = owner (يعني admin) من أوّل تسجيل."""
    _bootstrap(api_client(server))
    client = api_client(server)  # loopback: الحقّ في إنشاء إيميل مالك

    response = _register(client, email)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["email"] == email
    assert body["user"]["role"] == "owner"
    assert body["role_label"] == "المالك"
    # owner ≥ admin: قائمة المستعملين مفتوحة
    assert client.get("/api/admin/users").status_code == 200


# peer متاع tunnel: الوضع header_only (بلا JWT) ⇒ الهيدر كافي للبوّابة
TUNNEL = "172.17.0.2"
TUNNEL_HEADERS = {"CF-Connecting-IP": "41.226.10.7", "CF-Ray": "8a1b2c3d4e5f-TUN"}


def test_an_owner_address_cannot_be_claimed_from_a_remote_peer(
    server, legacy_header_trust
):
    """peer موثوق من بعيد ما ينجّمش يسجّل بإيميل المالك و ياخذ المنصّة."""
    _bootstrap(api_client(server))
    remote = api_client(server, TUNNEL)

    denied = _register(remote, OWNER_EMAILS[0], headers=dict(TUNNEL_HEADERS))
    assert denied.status_code == 403, denied.text
    assert "owner address" in denied.json()["error"]

    # الحساب ما تخلقش: ما نجمّوش ندخلو بيه
    assert _login(api_client(server), OWNER_EMAILS[0]).status_code == 401


def test_the_bootstrap_token_lets_a_remote_peer_create_an_owner(
    server, monkeypatch, legacy_header_trust
):
    monkeypatch.setenv("GENIO_BOOTSTRAP_TOKEN", "tok-verify")
    _bootstrap(api_client(server))
    remote = api_client(server, TUNNEL)

    response = _register(
        remote,
        OWNER_EMAILS[1],
        headers={**TUNNEL_HEADERS, "X-Genio-Bootstrap-Token": "tok-verify"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["user"]["role"] == "owner"


def test_registration_requires_the_first_owner_to_exist(server):
    """قبل المالك الأوّل: تسجيل عادي = 409، ما نخلقوش حساب بلا bootstrap."""
    response = _register(api_client(server), "first@hitech.tn")
    assert response.status_code == 409, response.text
    assert "bootstrap" in response.json()["error"]
    assert _login(api_client(server), "first@hitech.tn").status_code == 401


def test_registering_the_same_email_twice_is_refused(server):
    _bootstrap(api_client(server))
    assert _register(api_client(server), "dup@hitech.tn").status_code == 200

    again = _register(api_client(server), "dup@hitech.tn")
    assert again.status_code == 400, again.text
    assert "مستعمل" in again.json()["error"]


def test_admin_creates_the_platform_addresses_as_owner_by_default(server):
    """الإداري بلا `role`: إيميل المنصّة = owner، غيره = member."""
    owner = api_client(server)
    owner.csrf = _bootstrap(owner).json()["csrf"]

    created = owner.post(
        "/api/admin/users",
        json={"email": OWNER_EMAILS[0], "password": PASSWORD},
        headers={"X-Genio-CSRF": owner.csrf},
    )
    assert created.status_code == 200, created.text
    assert created.json()["user"]["role"] == "owner"

    plain = owner.post(
        "/api/admin/users",
        json={"email": "plain@hitech.tn", "password": PASSWORD},
        headers={"X-Genio-CSRF": owner.csrf},
    )
    assert plain.status_code == 200, plain.text
    assert plain.json()["user"]["role"] == "member"


def _insert_legacy_member(server, email, password=PASSWORD, role="member"):
    """حساب موجود قبل القاعدة (متخلّق مباشرة في القاعدة): عضو بلا ترقية."""
    import time

    from core import auth as auth_core
    from core import db as db_core

    slug = email.split("@")[0].replace(".", "-").replace("+", "-")
    with db_core.get_db() as conn:
        cursor = conn.execute(
            """INSERT INTO users (email, display_name, password_hash, role, workspace_slug, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (email, email, auth_core.hash_password(password), role, slug, time.time()),
        )
        conn.execute(
            "INSERT INTO profiles (user_id, updated_at) VALUES (?, ?)",
            (cursor.lastrowid, time.time()),
        )
        return int(cursor.lastrowid)


def _db_role(server, email):
    from core import db as db_core

    with db_core.get_db() as conn:
        row = conn.execute("SELECT role FROM users WHERE email = ?", (email,)).fetchone()
        return row["role"] if row else None


def _db_admin(server, email):
    from core import db as db_core

    with db_core.get_db() as conn:
        row = conn.execute("SELECT is_admin FROM users WHERE email = ?", (email,)).fetchone()
        return int(row["is_admin"]) if row else None


def test_a_new_account_is_not_admin_in_the_database(server):
    """الحساب العادي: member، و `is_admin` مسجّلة 0 (ماشي غير «ماشي owner»)."""
    _bootstrap(api_client(server))
    client = api_client(server)

    body = _register(client, "plain-roles@hitech.tn").json()
    assert body["user"]["role"] == "member"
    assert body["user"]["is_admin"] is False
    assert body["user"]["roles"] == ["member"]
    assert body["is_admin"] is False
    assert client.get("/api/auth/status").json()["is_admin"] is False
    assert _db_admin(server, "plain-roles@hitech.tn") == 0


def test_a_platform_address_is_stored_as_owner_and_admin(server):
    """إيميل المنصّة: owner في `role` و admin في `is_admin`، و الاتنين في الحالة."""
    _bootstrap(api_client(server))
    client = api_client(server)

    body = _register(client, OWNER_EMAILS[0]).json()
    assert body["user"]["role"] == "owner"
    assert body["user"]["is_admin"] is True
    assert body["user"]["roles"] == ["owner", "admin"]
    assert body["roles"] == ["owner", "admin"]
    assert body["is_admin"] is True

    status = client.get("/api/auth/status").json()
    assert status["user"]["email"] == OWNER_EMAILS[0]
    assert status["user"]["role"] == "owner"
    assert status["roles"] == ["owner", "admin"]
    assert status["is_admin"] is True
    assert client.get("/api/admin/users").status_code == 200
    assert _db_role(server, OWNER_EMAILS[0]) == "owner"
    assert _db_admin(server, OWNER_EMAILS[0]) == 1


# هيدرات النقل اللي يزيدها cloudflared: الطلب يوصل من 127.0.0.1 أما ماشي محلي
CF_TRANSPORT = {
    "CF-Connecting-IP": "41.226.10.7",
    "CF-Ray": "8a1b2c3d4e5f-TUN",
    "CF-Visitor": '{"scheme":"https"}',
}


def test_a_loopback_request_through_the_tunnel_is_not_local(server):
    """peer loopback + هيدرات Cloudflare = طلب بعيد: ما ياخذش إيميل مالك."""
    _bootstrap(api_client(server))
    client = api_client(server)  # peer = 127.0.0.1

    denied = _register(client, OWNER_EMAILS[1], headers=dict(CF_TRANSPORT))
    assert denied.status_code == 403, denied.text
    assert "owner address" in denied.json()["error"]
    assert _db_role(server, OWNER_EMAILS[1]) is None

    # عضو عادي: التسجيل يخدم من الـ tunnel كيما من المحلي
    allowed = _register(
        api_client(server), "tunnel-member@hitech.tn", headers=dict(CF_TRANSPORT)
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["user"]["role"] == "member"


def test_a_forged_access_jwt_header_does_not_make_the_request_local(server):
    """حتى كان الهيدر غير صالح، وجودو كافي باش الطلب ما يعدّيش محلي."""
    _bootstrap(api_client(server))
    denied = _register(
        api_client(server),
        OWNER_EMAILS[0],
        headers={"Cf-Access-Jwt-Assertion": "forged.token.value"},
    )
    assert denied.status_code == 403, denied.text
    assert _db_role(server, OWNER_EMAILS[0]) is None


def test_a_legacy_member_with_a_platform_email_is_promoted_on_login(server):
    """حساب قديم بإيميل منصّة (member): مجرّد الدخول يرقّيه owner + admin."""
    _bootstrap(api_client(server))
    _insert_legacy_member(server, OWNER_EMAILS[0])
    assert _db_role(server, OWNER_EMAILS[0]) == "member"

    client = api_client(server)
    response = _login(client, OWNER_EMAILS[0])
    assert response.status_code == 200, response.text
    assert response.json()["user"]["role"] == "owner"
    assert _db_role(server, OWNER_EMAILS[0]) == "owner"
    assert client.get("/api/admin/users").status_code == 200


def test_an_open_session_is_promoted_even_before_the_next_login(server):
    """جلسة مفتوحة على حساب قديم: أوّل طلب يعاود يقرا الدور من القاعدة و يرقّيه."""
    from core import db as db_core

    _bootstrap(api_client(server))
    _insert_legacy_member(server, "future-owner@hitech.tn")

    client = api_client(server)
    logged = _login(client, "future-owner@hitech.tn")
    assert logged.status_code == 200, logged.text
    client.csrf = logged.json()["csrf"]
    assert client.get("/api/me").json()["user"]["role"] == "member"

    # الحساب تبدّل إيميلو لإيميل منصّة (OAuth/magic link ولا تعديل إداري).
    with db_core.get_db() as conn:
        conn.execute(
            "UPDATE users SET email = ? WHERE email = ?",
            (OWNER_EMAILS[1], "future-owner@hitech.tn"),
        )

    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["user"]["role"] == "owner"
    assert _db_role(server, OWNER_EMAILS[1]) == "owner"
    assert client.get("/api/admin/users").status_code == 200


def test_admin_create_cannot_downgrade_a_platform_address(server):
    """حتى لو الإداري طلب `role=member`، إيميل المنصّة يتخلق owner."""
    owner = api_client(server)
    owner.csrf = _bootstrap(owner).json()["csrf"]

    created = owner.post(
        "/api/admin/users",
        json={"email": OWNER_EMAILS[0], "password": PASSWORD, "role": "member"},
        headers={"X-Genio-CSRF": owner.csrf},
    )
    assert created.status_code == 200, created.text
    assert created.json()["user"]["role"] == "owner"


def test_a_platform_address_cannot_be_demoted(server):
    owner = api_client(server)
    owner.csrf = _bootstrap(owner).json()["csrf"]
    created = owner.post(
        "/api/admin/users",
        json={"email": OWNER_EMAILS[1], "password": PASSWORD},
        headers={"X-Genio-CSRF": owner.csrf},
    )
    target_id = created.json()["user"]["id"]

    refused = owner.post(
        f"/api/admin/users/{target_id}/role",
        json={"role": "viewer"},
        headers={"X-Genio-CSRF": owner.csrf},
    )
    assert refused.status_code == 400, refused.text
    assert _db_role(server, OWNER_EMAILS[1]) == "owner"


def test_is_admin_cannot_drift_from_the_role(server):
    """`is_admin` مرآة للدور: القاعدة ترفض أي كتابة تخالف، و`set_role` وحدها تكتب الزوج."""
    import sqlite3

    from core import auth as auth_core
    from core import db as db_core

    _bootstrap(api_client(server))
    with db_core.get_db() as conn:
        owner_id = conn.execute("SELECT id FROM users WHERE role = 'owner'").fetchone()["id"]

        # تخفيض admin بلا تبديل الدور: مرفوض
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE users SET is_admin = 0 WHERE id = ?", (owner_id,))
        # تبديل الدور بلا is_admin: مرفوض
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE users SET role = 'member' WHERE id = ?", (owner_id,))

        auth_core.set_role(conn, owner_id, "admin")
        row = conn.execute("SELECT role, is_admin FROM users WHERE id = ?", (owner_id,)).fetchone()
        assert (row["role"], row["is_admin"]) == ("admin", 1)

        auth_core.set_role(conn, owner_id, "member")
        row = conn.execute("SELECT role, is_admin FROM users WHERE id = ?", (owner_id,)).fetchone()
        assert (row["role"], row["is_admin"]) == ("member", 0)

        with pytest.raises(auth_core.AuthError):
            auth_core.set_role(conn, owner_id, "boss")


def test_short_password_is_rejected(server):
    response = _bootstrap(api_client(server), password="short")
    assert response.status_code == 400
    assert "8" in response.json()["error"]


def test_session_is_required_once_accounts_exist(server):
    _bootstrap(api_client(server))

    anonymous = api_client(server)
    assert anonymous.get("/api/me").status_code == 401
    assert anonymous.get("/api/status").status_code == 401
    assert anonymous.post("/api/file/read", json={"path": "config.json"}).status_code == 401


def test_login_and_me(server):
    _bootstrap(api_client(server))

    client = api_client(server)
    assert _login(client, "owner@hitech.tn", "wrong-password").status_code == 401

    response = _login(client, "owner@hitech.tn")
    assert response.status_code == 200
    client.csrf = response.json()["csrf"]

    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "owner@hitech.tn"
    assert me.json()["profile"]["persona_pack"] == "chat_general"


def test_logout_clears_session(server):
    client = api_client(server)
    client.csrf = _bootstrap(client).json()["csrf"]
    assert client.get("/api/me").status_code == 200

    assert client.post(
        "/api/auth/logout", headers={"X-Genio-CSRF": client.csrf}
    ).status_code == 200
    assert client.get("/api/me").status_code == 401


def test_mutations_require_csrf(server):
    client = api_client(server)
    response = _bootstrap(client)
    csrf = response.json()["csrf"]

    blocked = client.post("/api/file/save", json={"path": "note.txt", "content": "hi"})
    assert blocked.status_code == 403
    assert "CSRF" in blocked.json()["error"]

    allowed = client.post(
        "/api/file/save",
        json={"path": "note.txt", "content": "hi"},
        headers={"X-Genio-CSRF": csrf},
    )
    assert allowed.status_code == 200


def test_two_users_do_not_see_each_other(server):
    owner = api_client(server)
    csrf = _bootstrap(owner).json()["csrf"]
    owner.csrf = csrf
    assert _create_member(owner, "member@hitech.tn").status_code == 200

    owner.post(
        "/api/file/save",
        json={"path": "owner-secret.txt", "content": "top secret"},
        headers={"X-Genio-CSRF": csrf},
    )

    member = api_client(server)
    member.csrf = _login(member, "member@hitech.tn").json()["csrf"]

    files = member.get("/api/status").json()["files"]
    assert [f["path"] for f in files] == []

    stolen = member.post(
        "/api/file/read", json={"path": "../owner/owner-secret.txt"}
    )
    assert stolen.status_code in (403, 404)

    me = member.get("/api/me").json()
    assert me["user"]["workspace_slug"] != owner.get("/api/me").json()["user"]["workspace_slug"]


def test_admin_sees_all_users_but_viewer_does_not(server):
    owner = api_client(server)
    owner.csrf = _bootstrap(owner).json()["csrf"]
    _create_member(owner, "admin@hitech.tn", role="admin")
    _create_member(owner, "viewer@hitech.tn", role="viewer")

    admin = api_client(server)
    admin.csrf = _login(admin, "admin@hitech.tn").json()["csrf"]
    users = admin.get("/api/admin/users").json()["users"]
    assert {u["email"] for u in users} == {
        "owner@hitech.tn",
        "admin@hitech.tn",
        "viewer@hitech.tn",
    }

    viewer = api_client(server)
    viewer.csrf = _login(viewer, "viewer@hitech.tn").json()["csrf"]
    assert viewer.get("/api/admin/users").status_code == 403


def test_only_owner_changes_roles(server):
    owner = api_client(server)
    owner.csrf = _bootstrap(owner).json()["csrf"]
    _create_member(owner, "admin@hitech.tn", role="admin")

    admin = api_client(server)
    admin.csrf = _login(admin, "admin@hitech.tn").json()["csrf"]
    owner_id = owner.get("/api/me").json()["user"]["id"]

    refused = admin.post(
        f"/api/admin/users/{owner_id}/role",
        json={"role": "viewer"},
        headers={"X-Genio-CSRF": admin.csrf},
    )
    assert refused.status_code == 403

    promoted = owner.post(
        f"/api/admin/users/{owner_id}/role",
        json={"role": "admin"},
        headers={"X-Genio-CSRF": owner.csrf},
    )
    assert promoted.status_code == 200
    assert promoted.json()["user"]["role"] == "admin"


def test_status_gate_drives_the_ui(server):
    anonymous = api_client(server)
    fresh = anonymous.get("/api/auth/status").json()
    assert fresh["bootstrapped"] is False
    assert fresh["authenticated"] is False
    assert fresh["onboarding_done"] == 0

    owner = api_client(server)
    _bootstrap(owner)

    inside = owner.get("/api/auth/status").json()
    assert inside["bootstrapped"] is True
    assert inside["authenticated"] is True
    assert inside["user"]["role"] == "owner"
    assert inside["onboarding_done"] == 0

    outside = api_client(server).get("/api/auth/status").json()
    assert outside["bootstrapped"] is True
    assert outside["authenticated"] is False
    assert outside["user"] is None


def test_ui_assets_are_served(server):
    client = api_client(server)
    assert client.get("/static/genio-app.js").status_code == 200
    assert client.get("/static/genio-app.css").status_code == 200

    html = client.get("/").text
    assert "/static/genio-app.js" in html
    assert "/static/genio-app.css" in html
    assert 'id="gioAuth"' in html
    assert 'id="gioStudio"' in html
    assert 'id="gioOnboarding"' in html


def test_profile_can_be_updated(server):
    client = api_client(server)
    client.csrf = _bootstrap(client).json()["csrf"]

    response = client.patch(
        "/api/me/profile",
        json={"persona_pack": "dev_lead", "mode": "dev", "goals": ["build_web_apps"]},
        headers={"X-Genio-CSRF": client.csrf},
    )
    assert response.status_code == 200
    assert response.json()["profile"]["persona_pack"] == "dev_lead"
    assert response.json()["profile"]["mode"] == "dev"
