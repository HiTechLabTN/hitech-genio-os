"""Vérification de la Phase 1 — الهوية والمستخدمين (Plan v1 §4.1).

معيار القبول: مستعملين 2 ما يشوفوش بعضهم؛ admin يشوف الكل؛ tests تغطّي auth.
"""

from __future__ import annotations

import pytest
import time

from conftest import api_client

PASSWORD = "genio-test-pass"
REGISTER = "/api/auth/register"
OWNER_EMAILS = ("azmi@hitech.tn", "azmi.hitech@gmail.com")


def _owner_emails_from_config():
    """Owner emails visibles pour les tests (depuis `core.auth.owner_emails()`).

    Cela refléte ce que le serveur de production lit depuis
    `GENIO_OWNER_EMAILS` (ou `DEFAULT_OWNER_EMAILS` quand la variable est vide).
    Sur les tests on ne définit jamais `GENIO_OWNER_EMAILS`, donc la liste
    figée par défaut ci-dessus reste la référence.
    """
    import core.auth as auth_core
    return auth_core.owner_emails()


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


def test_bootstrap_creates_owner_once(server, legacy_header_trust):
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


def test_a_new_user_can_register_with_an_email(server, legacy_header_trust):
    """بعد المالك الأوّل: أي حدّ يسجّل بالإيميل، يولّي عضو و يدخل مباشرة."""
    _bootstrap(api_client(server))
    client = api_client(server)

    response = _register(client, "nouveau@hitech.tn", name="Nouveau")
    assert response.status_code == 200, response.text
    assert response.json()["user"]["role"] == "member"
    assert response.json()["csrf"]

    # الجلسة تخلقت مع التسجيل، اما عضو ماشي إداري
    assert client.get("/api/me").json()["user"]["email"] == "nouveau@hitech.tn"
    assert client.get("/api/admin/users").status_code == 403


@pytest.mark.parametrize("email", OWNER_EMAILS)
def test_the_platform_owner_emails_register_as_owner(server, legacy_header_trust, email):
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


def test_a_platform_address_matches_ignoring_case_and_spaces(server, legacy_header_trust):
    """المقارنة بلا حساسية للكاس و بلا فراغات: `"  AZMI@HITECH.TN  "` = owner.

    الإيميل يتخزّن lowercase، و القرار ياخذ `strip().lower()` — وإلا حقّ المالك
    يضيع بمجرّد حرف كبير ولا فراغ في الفورم، و إيميل عادي يتخزّن مزيّن بالفراغات.
    """
    _bootstrap(api_client(server))
    client = api_client(server)

    body = _register(client, "  AZMI@HITECH.TN  ", name="Azmi").json()
    assert body["user"]["email"] == OWNER_EMAILS[0]
    assert body["user"]["role"] == "owner"
    assert body["user"]["is_admin"] is True
    assert body["user"]["roles"] == ["owner", "admin"]
    assert client.get("/api/admin/users").status_code == 200

    plain = _register(api_client(server), "  Plain@Example.TN  ").json()
    assert plain["user"]["email"] == "plain@example.tn"
    assert plain["user"]["role"] == "member"
    assert plain["user"]["is_admin"] is False


def test_the_startup_backfill_matches_a_legacy_email_in_any_case(server, legacy_header_trust):
    """حساب قديم مخزّن بـ `Azmi@Hitech.TN` يترقّى زادة: المطابقة `lower(email)`."""
    from core import auth as auth_core
    from core.db import get_db

    _bootstrap(api_client(server))
    _insert_legacy_member(server, "Azmi@Hitech.TN")

    with get_db() as conn:
        promoted = auth_core.backfill_platform_owners(conn)
        row = conn.execute(
            "SELECT role, is_admin FROM users WHERE email = ?", ("Azmi@Hitech.TN",)
        ).fetchone()
    assert promoted == 1
    assert row["role"] == "owner"
    assert row["is_admin"] == 1


def test_an_existing_owner_address_is_promoted_at_startup(server, legacy_header_trust):
    """حساب قديم بنفس إيميل المنصّة (member) يترقّى owner + admin بـ backfill الإقلاع."""
    from core import auth as auth_core
    from core.db import get_db

    _bootstrap(api_client(server))
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users (email, display_name, password_hash, role, is_admin, workspace_slug, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "azmi@hitech.tn",
                "Azmi",
                auth_core.hash_password(PASSWORD),
                "member",
                0,
                "azmi",
                time.time(),
            ),
        )
        assert conn.execute(
            "SELECT role FROM users WHERE email = ?", ("azmi@hitech.tn",)
        ).fetchone()["role"] == "member"

    # نفس ما يصير وقت الإقلاع
    with get_db() as conn:
        promoted = auth_core.backfill_platform_owners(conn)
    assert promoted == 1

    with get_db() as conn:
        row = conn.execute(
            "SELECT role, is_admin FROM users WHERE email = ?", ("azmi@hitech.tn",)
        ).fetchone()
    assert row["role"] == "owner"
    assert row["is_admin"] == 1


def test_owner_emails_come_from_the_environment(server, legacy_header_trust, monkeypatch):
    """القائمة تجي من GENIO_OWNER_EMAILS: اللي فيها owner، و الباقي member."""
    monkeypatch.setenv("GENIO_OWNER_EMAILS", "chef@example.tn")
    _bootstrap(api_client(server))

    promoted = _register(api_client(server), "chef@example.tn")
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["user"]["role"] == "owner"
    assert promoted.json()["roles"] == ["owner", "admin"]

    ordinary = _register(api_client(server), OWNER_EMAILS[0])
    assert ordinary.status_code == 200, ordinary.text
    assert ordinary.json()["user"]["role"] == "member"
    assert ordinary.json()["is_admin"] is False


# peer متاع tunnel: الوضع header_only (بلا JWT) ⇒ الهيدر كافي للبوّابة
TUNNEL = "172.17.0.2"
TUNNEL_HEADERS = {"CF-Connecting-IP": "41.226.10.7", "CF-Ray": "8a1b2c3d4e5f-TUN"}


def test_an_owner_address_cannot_be_claimed_from_a_remote_peer(
    server, legacy_header_trust
):
    """peer موثوق من بعيد ما ينجّمش يسجّل بإيميل المالك و ياخذ المنصة."""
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


def test_registration_requires_the_first_owner_to_exist(server, legacy_header_trust):
    """قبل المالك الأوّل: تسجيل عادي = 409، ما نخلقوش حساب بلا bootstrap."""
    response = _register(api_client(server), "first@hitech.tn")
    assert response.status_code == 409, response.text
    assert "bootstrap" in response.json()["error"]
    assert _login(api_client(server), "first@hitech.tn").status_code == 401


def test_registering_the_same_email_twice_is_refused(server, legacy_header_trust):
    _bootstrap(api_client(server))
    assert _register(api_client(server), "dup@hitech.tn").status_code == 200

    again = _register(api_client(server), "dup@hitech.tn")
    assert again.status_code == 400, again.text
    assert "مستعمل" in again.json()["error"]


def test_admin_creates_the_platform_addresses_as_owner_by_default(server, legacy_header_trust):
    """الإداري بلا `role`: إيميل المنصة = owner، غيره = member."""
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
               VALUES (?, ?, ?, ?, ?, ?)
            """,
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


def test_a_new_account_is_not_admin_in_the_database(server, legacy_header_trust):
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


def test_a_platform_address_is_stored_as_owner_and_admin(server, legacy_header_trust):
    """إيميل المنصة: owner trong `role` et admin trong `is_admin`, و الاتنين trong الحالة."""
    _bootstrap(api_client(server))
    client = api_client(server)

    body = _register(client, OWNER_EMAILS[0]).json()
    assert body["user"]["role"] == "owner"
    assert body["user"]["is_admin"] is True
    assert body["user"]["roles"] == ["owner", "admin"]
    assert body["roles"] == body["user"]["roles"]

    status = client.get("/api/auth/status").json()
    assert status["user"]["email"] == OWNER_EMAILS[0]
    assert status["user"]["role"] == "owner"
    assert status["roles"] == ["owner", "admin"]
    assert status["is_admin"] is True
    assert client.get("/api/admin/users").status_code == 200
    assert _db_role(server, OWNER_EMAILS[0]) == "owner"
    assert _db_admin(server, OWNER_EMAILS[0]) == 1


# هيدرات النقل اللي يزيدها cloudflared: الطلب يوصل من 127.0.0.1 اما ماشي محلي
CF_TRANSPORT = {
    "CF-Connecting-IP": "41.226.10.7",
    "CF-Ray": "8a1b2c3d4e5f-TUN",
    "CF-Visitor": '{"scheme":"https"}',
}


def test_a_loopback_request_through_the_tunnel_is_not_local(server, legacy_header_trust):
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


def test_a_forged_access_jwt_header_does_not_make_the_request_local(server, legacy_header_trust):
    """حتى كان الهيدر غير صالح، وجودو كافي باش الطلب ما يعدّيش محلي."""
    _bootstrap(api_client(server))
    denied = _register(
        api_client(server),
        OWNER_EMAILS[0],
        headers={"Cf-Access-Jwt-Assertion": "forged.token.value"},
    )
    assert denied.status_code == 403, denied.text
    assert _db_role(server, OWNER_EMAILS[0]) is None


def test_a_legacy_member_with_a_platform_email_is_promoted_on_login(server, legacy_header_trust):
    """حساب قديم بإيميل منصة (member): مجرّد الدخول يرقّيه owner + admin."""
    _bootstrap(api_client(server))
    _insert_legacy_member(server, OWNER_EMAILS[0])
    assert _db_role(server, OWNER_EMAILS[0]) == "member"

    client = api_client(server)
    response = _login(client, OWNER_EMAILS[0])
    assert response.status_code == 200, response.text
    assert response.json()["user"]["role"] == "owner"
    assert _db_role(server, OWNER_EMAILS[0]) == "owner"

    assert client.get("/api/admin/users").status_code == 200


def test_an_open_session_is_promoted_even_before_the_next_login(server, legacy_header_trust):
    """جلسة مفتوحة على حساب قديم: أوّل طلب يعاود يقرا الدور من القاعدة و يرقّيه."""
    from core import db as db_core

    _bootstrap(api_client(server))
    _insert_legacy_member(server, "future-owner@hitech.tn")

    client = api_client(server)
    logged = _login(client, "future-owner@hitech.tn")
    assert logged.status_code == 200, logged.text
    client.csrf = logged.json()["csrf"]
    assert client.get("/api/me").json()["user"]["role"] == "member"

    # الحساب تبدّل إيميلو لإيميل منصة (OAuth/magic link ولا تعديل إداري).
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


def test_admin_create_cannot_downgrade_a_platform_address(server, legacy_header_trust):
    """حتى لو الإداري طلب `role=member`، إيميل المنصة يتخلق owner."""
    owner = api_client(server)
    owner.csrf = _bootstrap(owner).json()["csrf"]

    created = owner.post(
        "/api/admin/users",
        json={"email": OWNER_EMAILS[0], "password": PASSWORD, "role": "member"},
        headers={"X-Genio-CSRF": owner.csrf},
    )
    assert created.status_code == 200, created.text
    assert created.json()["user"]["role"] == "owner"


def test_a_platform_address_cannot_be_demoted(server, legacy_header_trust):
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


def test_is_admin_cannot_drift_from_the_role(server, legacy_header_trust):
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


def test_short_password_is_rejected(server, legacy_header_trust):
    response = _bootstrap(api_client(server), password="short")
    assert response.status_code == 400
    assert "8" in response.json()["error"]


def test_session_is_required_once_accounts_exist(server, legacy_header_trust):
    _bootstrap(api_client(server))

    anonymous = api_client(server)
    assert anonymous.get("/api/me").status_code == 401
    assert anonymous.get("/api/status").status_code == 401
    assert anonymous.post("/api/file/read", json={"path": "config.json"}).status_code == 401


def test_login_and_me(server, legacy_header_trust):
    _bootstrap(api_client(server))

    client = api_client(server)
    assert _login(client, "owner@hitech.tn", "wrong-password").status_code == 401

    response = _login(client, "owner@hitech.tn")
    assert response.status_code == 200
    login_user = response.json()["user"]
    # الـ hash ما يتسرّبش في جواب الدخول، و الرتب تتحسب (owner ⇒ admin زادة)
    assert "password_hash" not in login_user
    assert login_user["roles"] == ["owner", "admin"]
    assert response.json()["roles"] == ["owner", "admin"]
    client.csrf = response.json()["csrf"]

    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "owner@hitech.tn"
    assert me.json()["profile"]["persona_pack"] == "chat_general"


def test_logout_clears_session(server, legacy_header_trust):
    client = api_client(server)
    client.csrf = _bootstrap(client).json()["csrf"]
    assert client.get("/api/me").status_code == 200

    assert client.post(
        "/api/auth/logout", headers={"X-Genio-CSRF": client.csrf}
    ).status_code == 200
    assert client.get("/api/me").status_code == 401


def _change_password(client, current, new, csrf=None):
    return client.post(
        "/api/auth/password",
        json={"current_password": current, "new_password": new},
        headers={"X-Genio-CSRF": csrf or getattr(client, "csrf", "")},
    )


def test_a_user_can_change_their_password(server, legacy_header_trust):
    """بكلمة السر القديمة: التبديل ينجح، القديمة ما تعاودش تدخل، الجديدة تدخل."""
    client = api_client(server)
    client.csrf = _bootstrap(client).json()["csrf"]

    changed = _change_password(client, PASSWORD, "new-owner-pass")
    assert changed.status_code == 200, changed.text
    assert changed.json()["ok"] is True

    assert _login(api_client(server), "owner@hitech.tn", PASSWORD).status_code == 401
    relogged = _login(api_client(server), "owner@hitech.tn", "new-owner-pass")
    assert relogged.status_code == 200, relogged.text
    assert relogged.json()["user"]["role"] == "owner"


def test_password_change_needs_the_current_password(server, legacy_header_trust):
    client = api_client(server)
    client.csrf = _bootstrap(client).json()["csrf"]

    refused = _change_password(client, "not-the-password", "new-owner-pass")
    assert refused.status_code == 400, refused.text
    # الكلمة القديمة ما تبدّلتش
    assert _login(api_client(server), "owner@hitech.tn", PASSWORD).status_code == 200


def test_password_change_rejects_a_short_password(server, legacy_header_trust):
    client = api_client(server)
    client.csrf = _bootstrap(client).json()["csrf"]

    refused = _change_password(client, PASSWORD, "short")
    assert refused.status_code == 400, refused.text
    assert _login(api_client(server), "owner@hitech.tn", PASSWORD).status_code == 200


def test_password_change_requires_a_session(server, legacy_header_trust):
    _bootstrap(api_client(server))
    anonymous = api_client(server)
    assert _change_password(anonymous, PASSWORD, "new-owner-pass").status_code == 401


def test_password_change_revokes_the_other_sessions(server, legacy_header_trust):
    first = api_client(server)
    first.csrf = _bootstrap(first).json()["csrf"]
    second = api_client(server)
    second.csrf = _login(second, "owner@hitech.tn", PASSWORD).json()["csrf"]
    assert second.get("/api/me").status_code == 200

    assert _change_password(first, PASSWORD, "new-owner-pass").status_code == 200
    # الجلسة اللي بدّلت تبقى، الأخرى تتقفل
    assert second.get("/api/me").status_code == 401
    assert first.get("/api/me").status_code == 200


def test_mutations_require_csrf(server, legacy_header_trust):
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


def test_two_users_do_not_see_each_other(server, legacy_header_trust):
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


def test_admin_sees_all_users_but_viewer_does_not(server, legacy_header_trust):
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


def test_only_owner_changes_roles(server, legacy_header_trust):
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


def test_status_gate_drives_the_ui(server, legacy_header_trust):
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


def test_profile_can_be_updated(server, legacy_header_trust):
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


# ---------------------------------------------------------------------------
# Rate-limit on register / password (per IP and per email, like login)
# ---------------------------------------------------------------------------
_MUTATING_MAX = 5
_MUTATING_WINDOW = 15 * 60
_MUTATING_LOCKOUT = 15 * 60


def _mutating_failures(server, email, ip):
    from core import auth as auth_core
    from core import db as db_core
    with db_core.get_db() as conn:
        return auth_core.mutating_auth_failure_count(conn, email, ip)


def _mutating_retry_after(server, email, ip):
    from core import auth as auth_core
    from core import db as db_core
    with db_core.get_db() as conn:
        return auth_core.mutating_auth_retry_after(conn, email, ip)


def test_register_is_rate_limited_per_ip_and_email(server, legacy_header_trust):
    """تسجيلات كثيرة من نفس العرضة والإيميل = 429 بعد الحد، و Retry-After صحيح.

    يختبر منطق التثبيط بغض النظر عن بوابة Cloudflare: الوضع header_only
    (team_domain فارغ) يسمح لزوار trusted_networks بالتسجيل، و هنّا
    نثبّت أن المحاولات الفاشلة المتكررة من نفس IP+إيميل تؤدي لـ 429.
    """
    _bootstrap(api_client(server))
    cf_ip = "41.226.10.7"
    client = api_client(server, peer=TUNNEL)
    hdrs = {**TUNNEL_HEADERS, "CF-Connecting-IP": cf_ip}
    bad_email = "bademail"

    for _ in range(_MUTATING_MAX):
        r = _register(client, bad_email, password="pass-000001", headers=hdrs)
        assert r.status_code == 400, (r.status_code, r.text)

    sixth = _register(client, bad_email, password="pass-000001", headers=hdrs)
    assert sixth.status_code == 429, sixth.text
    assert "Retry-After" in sixth.headers
    assert int(sixth.headers["Retry-After"]) == _MUTATING_LOCKOUT
    assert _mutating_failures(server, bad_email, cf_ip) >= _MUTATING_MAX

    other_ip = "41.226.10.9"
    other = api_client(server, peer=TUNNEL)
    other_hdrs = {**TUNNEL_HEADERS, "CF-Connecting-IP": other_ip}
    assert _register(other, "fresh@hitech.tn", password="pass-000001", headers=other_hdrs).status_code == 200
    assert _mutating_failures(server, "fresh@hitech.tn", cf_ip) == 0
    assert _mutating_failures(server, bad_email, other_ip) == 0


def test_register_rate_limit_is_per_email_within_the_same_ip(server, legacy_header_trust):
    """نفس العرضة لكن إيميلات مختلفة: كل إيميل له عداد خاص.

    يختبر التثبيط لكل إيميل على حدة، في وضع header_only باش
    التسجيل من trusted_networks يخدم في الاختبار.
    """
    _bootstrap(api_client(server))
    cf_ip = "41.226.10.4"
    client = api_client(server, peer=TUNNEL)
    hdrs = {**TUNNEL_HEADERS, "CF-Connecting-IP": cf_ip}
    bad_email = "bademail"

    for _ in range(_MUTATING_MAX):
        r = _register(client, bad_email, password="pass-000001", headers=hdrs)
        assert r.status_code == 400, r.text

    r = _register(client, bad_email, password="pass-000001", headers=hdrs)
    assert r.status_code == 429, r.text
    assert int(r.headers["Retry-After"]) == _MUTATING_LOCKOUT

    assert _register(client, "per-other@hitech.tn", password="pass-000001", headers=hdrs).status_code == 200
    assert _mutating_failures(server, bad_email, cf_ip) >= _MUTATING_MAX
    assert _mutating_failures(server, "per-other@hitech.tn", cf_ip) == 0


def test_password_change_is_rate_limited_per_ip_and_email(server, legacy_header_trust):
    """كثرة أعطال كلمة السر الحالية = 429 بعد الحد، من نفس العرضة.

    يختبر التثبيط على엔드포인트 غير المصحّح (بدون JWT) — الوضع header_only
    يسمح للاختبار بأن يعمل من loopback برك دون الحاجة لـ Cloudflare.
    """
    first = api_client(server)
    first.csrf = _bootstrap(first).json()["csrf"]
    ip = "127.0.0.1"

    for _ in range(_MUTATING_MAX):
        r = first.post(
            "/api/auth/password",
            json={"current_password": "wrong-guess", "new_password": "new-000001"},
            headers={"X-Genio-CSRF": first.csrf},
        )
        assert r.status_code == 400, (r.status_code, r.text)

    locked = first.post(
        "/api/auth/password",
        json={"current_password": "wrong-guess", "new_password": "new-000002"},
        headers={"X-Genio-CSRF": first.csrf},
    )
    assert locked.status_code == 429, locked.text
    assert int(locked.headers["Retry-After"]) == _MUTATING_LOCKOUT
    assert _mutating_failures(server, "owner@hitech.tn", ip) >= _MUTATING_MAX


def test_password_rate_limit_does_not_block_a_legitimate_change(server, legacy_header_trust):
    """تغيير صحيح وكلمة سر حقيقية ما ينقلع حتى لو إيميل مالك عندو عدد أعطال.

    يختبر أن التثبيط يخصّ IP+إيميل معًا: تعبئة عدد أعطال على إيميل
    مالك (owner@hitech.tn) ما تمنعش تغيير كلمة السر الصح على حساب
    آخر للملكية (second-owner@hitech.tn) من نفس IP.

    لاحظ: _bootstrap() يعيد إيميلowner@hitech.tn -> csrf، لكن لأن
   _owner@hitech.tn_ قد يكون مُحظّرًا (429) من محاولات كثيرة قبلها،
    نستخدم تسجيلًا عاديًا للإيميل الجديد.
    """
    # اعبّأ عدد أعطال على owner@hitech.tn (مستخدم owner عادي)
    owner_client = api_client(server)
    owner_client.csrf = _bootstrap(owner_client).json()["csrf"]
    for _ in range(_MUTATING_MAX):
        owner_client.post(
            "/api/auth/password",
            json={"current_password": "wrong", "new_password": "x"},
            headers={"X-Genio-CSRF": owner_client.csrf},
        )
    assert _mutating_failures(server, "owner@hitech.tn", "127.0.0.1") >= _MUTATING_MAX

    # أنشئ مستخدمًا ثانيًا (إيميل مختلف) عبر التسجيل، ثم نغير كلمة سره
    second = api_client(server)
    register_resp = _register(second, "second-owner@hitech.tn")
    assert register_resp.status_code == 200, f"Register failed: {register_resp.json()}"
    second.csrf = register_resp.json()["csrf"]

    # تغيير كلمة سر صحيح للمستخدم الثاني
    assert second.post(
        "/api/auth/password",
        json={"current_password": PASSWORD, "new_password": "legit-new-000001"},
        headers={"X-Genio-CSRF": second.csrf},
    ).status_code == 200
    # كلمة السر القديمة ما تدخلش، الجديدة تدخل
    assert _login(api_client(server), "second-owner@hitech.tn", PASSWORD).status_code == 401
    assert _login(api_client(server), "second-owner@hitech.tn", "legit-new-000001").status_code == 200


def test_register_failure_counts_toward_the_lock(server, legacy_header_trust):
    """إيميل غير صحيح يفسّخ المحاولة و يعدّ داخل الحساب العام.

    بغض النظر عن بوابة Cloudflare، الإيميل غير الصحيح يعدّ ضدّ الحساب
    العام (IP+إيميل) و يوصل لـ 429 بعد الحد — يختبر في وضع header_only
    باش التسجيل من trusted_networks يخدم في الاختبار.
    """
    _bootstrap(api_client(server))
    cf_ip = "41.226.10.5"
    client = api_client(server, peer=TUNNEL)
    hdrs = {**TUNNEL_HEADERS, "CF-Connecting-IP": cf_ip}
    bad_email = "bademail"

    for _ in range(_MUTATING_MAX):
        r = _register(client, bad_email, password="pass-000001", headers=hdrs)
        assert r.status_code == 400, r.text

    locked = _register(client, bad_email, password="pass-000001", headers=hdrs)
    assert locked.status_code == 429, locked.text
    assert _mutating_failures(server, bad_email, cf_ip) >= _MUTATING_MAX
