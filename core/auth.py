"""Users, sessions and RBAC — Plan v1 §4.1.

Passwords use ``hashlib.scrypt`` from the standard library: no extra dependency
to ship on an offline machine, and a memory-hard KDF. A session is an opaque
token stored in an HttpOnly cookie plus a CSRF token the browser must echo on
mutations.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

ROLES = ("viewer", "member", "admin", "owner")
ROLE_RANK = {role: rank for rank, role in enumerate(ROLES)}
ROLE_LABELS = {
    "owner": "المالك",
    "admin": "مدير",
    "member": "عضو",
    "viewer": "مشاهد",
}

DEFAULT_OWNER_EMAILS = (
    "azmi@hitech.tn",
    "azmi.hitech@gmail.com",
)

SESSION_COOKIE = "genio_session"
CSRF_HEADER = "X-Genio-CSRF"
SESSION_TTL = 7 * 24 * 3600
MIN_PASSWORD_LENGTH = 8

LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW = 15 * 60
LOGIN_LOCKOUT = 15 * 60

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


class AuthError(Exception):
    """Raised for invalid credentials or refused role changes."""


def _read_env_owner_emails() -> Optional[List[str]]:
    """Lire GENIO_OWNER_EMAILS depuis l'environnement au démarrage.

    Valeur attendue : liste d'adresses séparées par des virgules ou espaces.
    Retourne None si la variable n'est pas paramétrée.
    """
    raw = os.environ.get("GENIO_OWNER_EMAILS")
    if not raw:
        return None
    emails = []
    for part in re.split(r"[,\s]+", raw):
        part = part.strip()
        if part and "@" in part:
            emails.append(part.lower())
    return emails if emails else None


def owner_emails() -> List[str]:
    """Liste courante des adresses owner (lue une fois au démarrage).

   Cette fonction est appelée par `default_role_for_email` et les autres
    fonctions d'auth ; elle retourne la valeur issue de
    `GENIO_OWNER_EMAILS` si définie, sinon DEFAULT_OWNER_EMAILS.
    """
    env_emails = _read_env_owner_emails()
    if env_emails:
        return env_emails
    return list(DEFAULT_OWNER_EMAILS)


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------
def hash_password(password: str, *, salt: Optional[str] = None) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"كلمة السر لازم 8 حروف على الأقل ({MIN_PASSWORD_LENGTH} minimum)")
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode("utf-8"), **_SCRYPT)
    return f"scrypt${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, _ = stored.split("$", 2)
    except (AttributeError, ValueError):
        return False
    if scheme != "scrypt":
        return False
    try:
        candidate = hash_password(password, salt=salt)
    except AuthError:
        return False
    return hmac.compare_digest(candidate, stored)


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return (cleaned or "user")[:40]


def _workspace_slug(conn: sqlite3.Connection, email: str, display_name: str) -> str:
    base = _slug(email.split("@")[0] or display_name or "user")
    slug, counter = base, 1
    while conn.execute("SELECT 1 FROM users WHERE workspace_slug = ?", (slug,)).fetchone():
        counter += 1
        slug = f"{base}-{counter}"
    return slug


def roles_for(role: str) -> List[str]:
    """الرتب اللي يحملها الدور: owner يحمل admin زادة (`ROLE_RANK`)."""
    role = (role or "").strip()
    if role == "owner":
        return ["owner", "admin"]
    return [role] if role else []


def admin_flag(role: str) -> int:
    """قيمة `users.is_admin`: 1 لكل دور >= admin، 0 لغيرو."""
    return 1 if ROLE_RANK.get((role or "").strip(), -1) >= ROLE_RANK["admin"] else 0


def set_role(conn: sqlite3.Connection, user_id: int, role: str) -> str:
    """الكاتب الوحيد للدور: `role` و`is_admin` في نفس الجملة.

    أي كتابة أخرى تخالف (SQL مباشر، سكريبت، migration) يرفضها trigger في القاعدة.
    """
    role = (role or "").strip()
    if role not in ROLE_RANK:
        raise AuthError(f"دور غير معروف: {role}")
    conn.execute(
        "UPDATE users SET role = ?, is_admin = ? WHERE id = ?",
        (role, admin_flag(role), int(user_id)),
    )
    return role


def public_user(row: sqlite3.Row | Dict[str, Any]) -> Dict[str, Any]:
    data = dict(row)
    data.pop("password_hash", None)
    role = str(data.get("role") or "")
    data["is_admin"] = bool(data.get("is_admin"))
    data["roles"] = roles_for(role)
    return data


def user_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def get_user(conn: sqlite3.Connection, user_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return public_user(row) if row else None


def get_user_by_email(conn: sqlite3.Connection, email: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM users WHERE email = ?", (email.strip().lower(),)
    ).fetchone()
    return dict(row) if row else None


def list_users(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
    return [public_user(row) for row in rows]


def default_role_for_email(email: str) -> str:
    """الدور الافتراضي: مالك لإيميلات المنصّة، عضو عادي لباقي الناس."""
    return "owner" if (email or "").strip().lower() in owner_emails() else "member"


def create_user(
    conn: sqlite3.Connection,
    email: str,
    password: str,
    display_name: str = "",
    role: Optional[str] = None,
) -> Dict[str, Any]:
    email = (email or "").strip().lower()
    if "@" not in email:
        raise AuthError("إيميل غير صحيح")
    # Les adresses des propriétaires sont celles de la liste courante
    # (lue depuis GENIO_OWNER_EMAILS ou la valeur par défaut). Le reste
    # utilise le rôle demandé ou member.
    if default_role_for_email(email) == "owner":
        role = "owner"
    else:
        role = (role or "").strip() or "member"
    if role not in ROLE_RANK:
        raise AuthError(f"دور غير معروف: {role}")
    if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise AuthError("الإيميل مستعمل قبل")

    slug = _workspace_slug(conn, email, display_name)
    conn.execute(
        """INSERT INTO users (email, display_name, password_hash, role, is_admin, workspace_slug, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            email,
            display_name.strip() or email.split("@")[0],
            hash_password(password),
            role,
            admin_flag(role),
            slug,
            time.time(),
        ),
    )
    user_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.execute(
        """INSERT INTO profiles (user_id, updated_at) VALUES (?, ?)""",
        (user_id, time.time()),
    )
    return get_user(conn, user_id) or {}


def backfill_platform_owners(conn: sqlite3.Connection) -> int:
    """Promeut les comptes existants dont l'email est dans la liste courante.

    `ensure_platform_owner` ne passe que par les chemins qui ouvrent une session
    (inscription, connexion, session existante). Un compte créé avant que son
    adresse ne figure dans `GENIO_OWNER_EMAILS` resterait membre tant que son
    propriétaire ne se connecte pas : cette fonction rattrape ces lignes à
    chaque ouverture de base. Idempotente ; retourne le nombre de promotions.
    """
    emails = owner_emails()
    if not emails:
        return 0
    placeholders = ",".join("?" for _ in emails)
    rows = conn.execute(
        f"SELECT id, role FROM users WHERE lower(email) IN ({placeholders})",
        tuple(emails),
    ).fetchall()
    promoted = 0
    for row in rows:
        if str(row["role"] or "") != "owner":
            set_role(conn, int(row["id"]), "owner")
            promoted += 1
    if promoted:
        conn.commit()
    return promoted


def ensure_platform_owner(
    conn: sqlite3.Connection, user: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """يرفع أي حساب (même ancien) dont l'email figure dans la liste courante
    des propriétaires.

    이طبق dans chaque chemin qui ouvre une session (inscription, connexion,
    session existante) afin que tous les comptes avec une adresse du nouveau
    propriétaire soient owner + admin.
    Après `set_role`, on relit l'entrée de la base pour que `is_admin`/`roles`
    proviennent de la valeur écrite (pas d'un recalcul depuis le rôle).
    """
    if not user:
        return user
    if default_role_for_email(str(user.get("email") or "")) != "owner":
        return user
    if str(user.get("role") or "") == "owner":
        return user
    set_role(conn, int(user["id"]), "owner")
    return get_user(conn, int(user["id"]))


def default_profile(conn: sqlite3.Connection, user_id: int) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM profiles WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO profiles (user_id, updated_at) VALUES (?, ?)", (user_id, time.time()))
        row = conn.execute("SELECT * FROM profiles WHERE user_id = ?", (user_id,)).fetchone()
    return dict(row) if row else {}


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def create_session(conn: sqlite3.Connection, user_id: int, ttl: int = SESSION_TTL) -> Dict[str, Any]:
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    now = time.time()
    conn.execute(
        """INSERT INTO sessions (token, user_id, csrf, created_at, expires_at)
           VALUES (?, ?, ?, ?, ?)""",
        (token, user_id, csrf, now, now + ttl),
    )
    return {"token": token, "csrf": csrf, "expires_at": now + ttl}


def session_user(conn: sqlite3.Connection, token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    row = conn.execute(
        """SELECT u.*, s.token AS session_token, s.csrf AS csrf, s.expires_at AS expires_at
             FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token = ?""",
        (token,),
    ).fetchone()
    if row is None:
        return None
    if float(row["expires_at"]) < time.time():
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        return None
    return ensure_platform_owner(conn, public_user(row))


def delete_session(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def purge_expired_sessions(conn: sqlite3.Connection) -> int:
    cursor = conn.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
    return cursor.rowcount or 0


# ---------------------------------------------------------------------------
# Login throttling
# ---------------------------------------------------------------------------
def _email_key(email: str) -> str:
    return (email or "").strip().lower()



# Découpage des actions dans login_attempts :
#  * login            → action = "login"    (record_login_failure).
#  * register/password → action = "mutating_auth" (record_mutating_auth_failure).
# Les fonctions login (login_failure_count / login_retry_after) ne comptent
# que action = "login" ; les fonctions register/password comptent sur
# action = "mutating_auth". Les deux fenêtres sont identiques et utilisent
# les mêmes seuils et verrouillages (MAX_ATTEMPTS / WINDOW / LOCKOUT).

def record_login_failure(conn: sqlite3.Connection, email: str, ip: str = "") -> int:
    """Record a failed attempt and return the count inside the window."""
    now = time.time()
    key = _email_key(email)
    conn.execute(
        "INSERT INTO login_attempts (email, ip, action, created_at) VALUES (?, ?, ?, ?)",
        (key, ip or "", "login", now),
    )
    conn.execute("DELETE FROM login_attempts WHERE created_at < ?", (now - LOGIN_WINDOW * 4,))
    return login_failure_count(conn, email)


def login_failure_count(conn: sqlite3.Connection, email: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM login_attempts WHERE action = 'login' AND email = ? AND created_at >= ?",
        (_email_key(email), time.time() - LOGIN_WINDOW),
    ).fetchone()
    return int(row["n"] or 0) if row else 0


def login_retry_after(conn: sqlite3.Connection, email: str) -> int:
    """Seconds the caller must wait, or 0 when the email is not locked."""
    if login_failure_count(conn, email) < LOGIN_MAX_ATTEMPTS:
        return 0
    row = conn.execute(
        "SELECT MAX(created_at) AS last FROM login_attempts WHERE action = 'login' AND email = ? AND created_at >= ?",
        (_email_key(email), time.time() - LOGIN_WINDOW),
    ).fetchone()
    last = float(row["last"] or 0) if row else 0.0
    return max(math.ceil(last + LOGIN_LOCKOUT - time.time()), 0)


def clear_login_failures(conn: sqlite3.Connection, email: str) -> None:
    conn.execute("DELETE FROM login_attempts WHERE email = ?", (_email_key(email),))


# ---------------------------------------------------------------------------
# Auth-request throttling (register / password change) — mirrors login.
# ---------------------------------------------------------------------------
_MUTATING_AUTH_MAX_ATTEMPTS = LOGIN_MAX_ATTEMPTS
_MUTATING_AUTH_WINDOW = LOGIN_WINDOW
_MUTATING_AUTH_LOCKOUT = LOGIN_LOCKOUT


def record_mutating_auth_failure(conn: sqlite3.Connection, email: str, ip: str) -> int:
    """Record un échec d'authentification muattante (inscription / mot de passe) et retourner
    le nombre dans la fenêtre (par IP + par email, comme pour la connexion)."""
    now = time.time()
    key = _email_key(email) or "_no_email_"
    conn.execute(
        "INSERT INTO login_attempts (email, ip, action, created_at) VALUES (?, ?, ?, ?)",
        (key, ip, "mutating_auth", now),
    )
    conn.execute(
        "DELETE FROM login_attempts WHERE created_at < ?", (now - _MUTATING_AUTH_WINDOW * 4,)
    )
    return mutating_auth_failure_count(conn, email, ip)


def mutating_auth_failure_count(conn: sqlite3.Connection, email: str, ip: str) -> int:
    key = _email_key(email) or "_no_email_"
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM login_attempts "
        "WHERE action = ? AND email = ? AND ip = ? AND created_at >= ?",
        ("mutating_auth", key, ip, time.time() - _MUTATING_AUTH_WINDOW),
    ).fetchone()
    return int(row["n"] or 0) if row else 0


def mutating_auth_retry_after(conn: sqlite3.Connection, email: str, ip: str) -> int:
    """Seconds the caller must wait, or 0 when not yet locked (per IP + email)."""
    if mutating_auth_failure_count(conn, email, ip) < _MUTATING_AUTH_MAX_ATTEMPTS:
        return 0
    key = _email_key(email) or "_no_email_"
    row = conn.execute(
        "SELECT MAX(created_at) AS last FROM login_attempts "
        "WHERE action = ? AND email = ? AND ip = ? AND created_at >= ?",
        ("mutating_auth", key, ip, time.time() - _MUTATING_AUTH_WINDOW),
    ).fetchone()
    last = float(row["last"] or 0) if row else 0.0
    return max(math.ceil(last + _MUTATING_AUTH_LOCKOUT - time.time()), 0)


# ---------------------------------------------------------------------------
# Session management (list / revoke)
# ---------------------------------------------------------------------------
def list_sessions(
    conn: sqlite3.Connection, user_id: int, current_token: str = ""
) -> List[Dict[str, Any]]:
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
    rows = conn.execute(
        "SELECT token, created_at, expires_at FROM sessions WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,),
    ).fetchall()
    return [
        {
            "id": str(row["token"])[:10],
            "created_at": float(row["created_at"]),
            "expires_at": float(row["expires_at"]),
            "current": str(row["token"]) == str(current_token),
        }
        for row in rows
    ]


def revoke_session(conn: sqlite3.Connection, user_id: int, session_id: str) -> int:
    """Revoke by id prefix (the token itself never leaves the cookie)."""
    prefix = str(session_id or "").strip()
    if not prefix:
        return 0
    rows = conn.execute("SELECT token FROM sessions WHERE user_id = ?", (user_id,)).fetchall()
    removed = 0
    for row in rows:
        if str(row["token"]).startswith(prefix):
            conn.execute("DELETE FROM sessions WHERE token = ?", (str(row["token"]),))
            removed += 1
    return removed


def revoke_other_sessions(conn: sqlite3.Connection, user_id: int, keep_token: str) -> int:
    cursor = conn.execute(
        "DELETE FROM sessions WHERE user_id = ? AND token != ?", (user_id, keep_token or "")
    )
    return cursor.rowcount or 0


def authenticate(conn: sqlite3.Connection, email: str, password: str) -> Optional[Dict[str, Any]]:
    row = get_user_by_email(conn, email)
    if row is None or not verify_password(password or "", row["password_hash"]):
        return None
    # `get_user_by_email` يرجع الصف الخام (فيه `password_hash`): لازم نمشيو
    # بـ `public_user` قبل ما يوصل للجلسة/الـ JSON، وإلا hash كلمة السر
    # يتسرّب في جواب /api/auth/login. `public_user` يحسب `roles` زادة.
    return ensure_platform_owner(conn, public_user(row))


def set_password(conn: sqlite3.Connection, user_id: int, password: str) -> None:
    """بدّل كلمة السر — التحقّق من القديمة مسؤولية الـ endpoint اللي ينادي."""
    conn.execute(
        "UPDATE users SET password_hash = ? WHERE id = ?",
        (hash_password(password), user_id),
    )


# ---------------------------------------------------------------------------
# RBAC + workspaces
# ---------------------------------------------------------------------------
def has_role(user: Optional[Dict[str, Any]], minimum: str) -> bool:
    if not user:
        return False
    return ROLE_RANK.get(str(user.get("role")), -1) >= ROLE_RANK.get(minimum, 99)


def require_role(user: Optional[Dict[str, Any]], minimum: str) -> Dict[str, Any]:
    if not has_role(user, minimum):
        raise AuthError(f"الصلاحية غير كافية (مطلوب: {minimum})")
    return user or {}


def user_workspace(base_workspace: Path, user: Dict[str, Any]) -> Path:
    """Every account gets its own folder: nobody sees another's files."""
    slug = str(user.get("workspace_slug") or f"user-{user.get('id', 0)}")
    return Path(base_workspace) / "users" / _slug(slug)


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------
def audit(
    conn: sqlite3.Connection,
    action: str,
    *,
    user_id: Optional[int] = None,
    actor: str = "",
    tool: str = "",
    target: str = "",
    status: str = "ok",
    detail: str = "",
) -> None:
    conn.execute(
        """INSERT INTO audit_log (user_id, actor, tool, action, target, status, detail, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (user_id, actor, tool, action, target, status, detail[:500], time.time()),
    )
