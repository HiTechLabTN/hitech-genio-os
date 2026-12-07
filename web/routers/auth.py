"""Auth, profile and admin endpoints — Plan v1 §4.1 / §5.

Bootstrap model: until the first account exists there is no session to check,
so ``/api/auth/bootstrap`` is what turns the platform into a multi-user one.
That privilege is **not** for any peer: it is allowed from loopback, or from a
remote peer that presents ``GENIO_BOOTSTRAP_TOKEN`` (``/etc/genio-os/genio.env``,
chmod 600, ``X-Genio-Bootstrap-Token`` header). Before the first account, every
other ``/api`` route is closed the same way — a trusted tunnel peer may load the
login screen (``/api/auth/*``, ``/api/i18n/*``) but not the data API.
"""

from __future__ import annotations

import hmac
import ipaddress
import os
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from core import auth as auth_core
from core import proxy
from core import security
from core.auth import CSRF_HEADER, SESSION_COOKIE, AuthError
from core.db import get_db

router = APIRouter(prefix="/api", tags=["auth"])

# Reachable without a session (login itself, the one-time bootstrap, and the
# UI catalogue the login screen needs before anyone is signed in).
PUBLIC_PATHS = {
    "/api/auth/login",
    "/api/auth/bootstrap",
    "/api/auth/register",
    "/api/auth/status",
}
PUBLIC_PREFIXES = ("/api/i18n",)
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# أوّل حساب = أوّل `owner`، يعني ملكية المنصّة كاملة. قبل هالمصلحة كان
# `/api/auth/bootstrap` مفتوح لأي peer موثوق (شبكة داخلية، tunnel، عضو في نفس
# تطبيق Access): اللي يوصّل أوّل يولّي مالك. توّا الحقّ في الإنشاء يتعطى
# لـ loopback، ولا لبعيد عندو التوكن اللي يكتبو الانستالر في genio.env (600).
BOOTSTRAP_TOKEN_ENV = "GENIO_BOOTSTRAP_TOKEN"
BOOTSTRAP_TOKEN_HEADER = "X-Genio-Bootstrap-Token"


class BootstrapRequest(BaseModel):
    email: str
    password: str
    display_name: str = ""


class RegisterRequest(BaseModel):
    email: str
    password: str
    display_name: str = ""


class LoginRequest(BaseModel):
    email: str
    password: str


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


class SessionRevokeRequest(BaseModel):
    id: Optional[str] = None
    all_others: bool = False


def _client_ip(request: Request) -> str:
    # عبر Cloudflare/nginx الـ peer هو 127.0.0.1 — ناخذو IP الحقيقي
    return proxy.client_ip(request)


def _has_cloudflare_transport(request: Request) -> bool:
    """الطلب عدّى على cloudflared؟ (يزيد هيدرات النقل حتى كي يكلّم 127.0.0.1)"""
    return any(
        (request.headers.get(name) or "").strip()
        for name in security.CLOUDFLARE_HEADERS
    )


def _is_loopback_peer(request: Request) -> bool:
    """الطلب جاي من نفس الجهاز **و بلا tunnel**؟

    `cloudflared` يكلّم uvicorn من 127.0.0.1، فبلا الشرط الثاني كلّ طلب Access
    بعيد يبان «محلي» و ينجّم يسجّل بإيميل مالك. هيدرات النقل ما تتزوّرش من
    الإنترنت: الخدمة تسمع على loopback برك، فأي طلب فيها لازم يكون عدّى
    على الـ tunnel، و الـ tunnel يزيدها دايًما.
    """
    if _has_cloudflare_transport(request):
        return False
    try:
        return ipaddress.ip_address(proxy.peer_host(request)).is_loopback
    except ValueError:
        return False


def bootstrap_token() -> str:
    """التوكن لمرّة وحدة من البيئة (genio.env 600)؛ فارغ = ما فمّاش باب بعيد."""
    return (os.environ.get(BOOTSTRAP_TOKEN_ENV) or "").strip()


def bootstrap_source(request: Request) -> Optional[str]:
    """من وين يجي الحقّ في إنشاء أوّل حساب: "loopback"، "token"، ولا None."""
    if _is_loopback_peer(request):
        return "loopback"
    expected = bootstrap_token()
    supplied = (request.headers.get(BOOTSTRAP_TOKEN_HEADER) or "").strip()
    if expected and supplied and hmac.compare_digest(
        supplied.encode(), expected.encode()
    ):
        return "token"
    return None


def require_bootstrap_right(request: Request) -> str:
    """يرمي 403 كان الطالب ما عندوش حقّ أوّل حساب (و يرجّع المصدر كان عندو)."""
    source = bootstrap_source(request)
    if source:
        return source
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        "the first account can only be created from the server itself (loopback). "
        f"To bootstrap from a remote peer, set {BOOTSTRAP_TOKEN_ENV} in "
        "/etc/genio-os/genio.env (chmod 600) and send it in the "
        f"{BOOTSTRAP_TOKEN_HEADER} header.",
    )


class CreateUserRequest(BaseModel):
    email: str
    password: str
    display_name: str = ""
    # بلا دور: إيميلات المنصّة (DEFAULT_OWNER_EMAILS) تولّي owner، الباقي member
    role: Optional[str] = None


class RoleUpdateRequest(BaseModel):
    role: str


class ProfileUpdateRequest(BaseModel):
    model_config = {"populate_by_name": True}

    locale: Optional[str] = None
    register_: Optional[str] = Field(default=None, alias="register")
    technical_level: Optional[str] = None
    occupation: Optional[str] = None
    persona_pack: Optional[str] = None
    mode: Optional[str] = None
    env: Optional[str] = None
    data_sensitivity: Optional[str] = None
    goals: Optional[list] = None
    sectors: Optional[list] = None
    tools: Optional[list] = None


# ---------------------------------------------------------------------------
# Request plumbing (used by the middleware in web/server.py)
# ---------------------------------------------------------------------------
def current_user(request: Request) -> Optional[Dict[str, Any]]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    with get_db() as conn:
        return auth_core.session_user(conn, token)


def enforce(request: Request, user: Optional[Dict[str, Any]]) -> None:
    """Session required once accounts exist; CSRF required on mutations."""
    path = request.url.path
    if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
        return
    with get_db() as conn:
        if auth_core.user_count(conn) == 0:
            # bootstrap mode: ما فمّاش جلسة (ما فمّاش مستعملين)، أما ماشي لأي
            # peer. المسارات العمومية (status، i18n، bootstrap) عدّات قبل هالمكا.
            # استثناء واحد: `api_token` معمّر و الطالب عندو (بوّابة
            # check_api_access سبقتنا و تحقّقت) — هذا إذن صريح من المشغّل،
            # و كان حبسنا نكسّرو سكربتاته. إنشاء المالك يبقى loopback/توكن.
            if security.api_token(proxy.engine(request)):
                return
            require_bootstrap_right(request)
            return
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "authentication required")
    if request.method in MUTATING_METHODS:
        supplied = request.headers.get(CSRF_HEADER, "")
        if not hmac.compare_digest(supplied, str(user.get("csrf") or "")):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "invalid CSRF token")


def _set_session(response: Response, session: Dict[str, Any], request: Request) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        session["token"],
        max_age=int(session["expires_at"] - time.time()),
        httponly=True,
        samesite="lax",
        secure=proxy.is_https(request),
        path="/",
    )


def _session_payload(user: Dict[str, Any], session: Dict[str, Any], request: Request) -> Dict[str, Any]:
    return {
        "ok": True,
        "user": user,
        "role_label": auth_core.ROLE_LABELS.get(user["role"], user["role"]),
        # admin مسجّلة في الصف (`is_admin`) و `roles` تعرض owner+admin مع بعضهم
        "roles": list(user.get("roles") or []),
        "is_admin": bool(user.get("is_admin")),
        "csrf": session["csrf"],
    }


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------
@router.get("/auth/status")
def auth_status(request: Request):
    """بوّابة الواجهة: واش فمّا حسابات؟ وواش أنا داخل؟ (متاح بلا جلسة)"""
    user = current_user(request)
    with get_db() as conn:
        bootstrapped = auth_core.user_count(conn) > 0
        profile = auth_core.default_profile(conn, user["id"]) if user else None
    return {
        "ok": True,
        "bootstrapped": bootstrapped,
        "authenticated": user is not None,
        "user": user,
        "role_label": auth_core.ROLE_LABELS.get(user["role"], "") if user else "",
        "roles": list((user or {}).get("roles") or []),
        "is_admin": bool((user or {}).get("is_admin")),
        "profile": profile,
        "onboarding_done": int((profile or {}).get("onboarding_done") or 0),
    }


@router.post("/auth/bootstrap")
def bootstrap(payload: BootstrapRequest, request: Request, response: Response):
    # قبل ما نتأكّدو واش فمّاش حساب: الحقّ في الإنشاء من loopback ولا بالتوكن
    source = require_bootstrap_right(request)
    with get_db() as conn:
        if auth_core.user_count(conn) > 0:
            raise HTTPException(status.HTTP_409_CONFLICT, "already bootstrapped")
        try:
            user = auth_core.create_user(
                conn, payload.email, payload.password, payload.display_name, role="owner"
            )
        except AuthError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
        session = auth_core.create_session(conn, user["id"])
        auth_core.audit(
            conn, "auth.bootstrap", user_id=user["id"], actor=user["email"], detail=f"source={source}"
        )
    _set_session(response, session, request)
    return _session_payload(user, session, request)


@router.post("/auth/register")
def register(payload: RegisterRequest, request: Request, response: Response):
    """تسجيل حساب جديد بالإيميل — بلا جلسة، من peer موثوق برك (بوّابة `/api`).

    الدور يجي من الإيميل: `azmi@hitech.tn` و `azmi.hitech@gmail.com` = owner
    (يعني admin زادة)، أي إيميل آخر = member. إيميلات المالكين ما يتسجّلوش
    من بعيد بالكتابة وحدها: يلزم loopback ولا `GENIO_BOOTSTRAP_TOKEN`، وإلا
    أي حدّ على الشبكة ينجّم يسجّل بالإيميل هذا و ياخذ المنصّة.

    الحد الأقصى: نفس حدّ الدخول (5 محاولات/15 دقيقة)، و بالعرضة
    و الإيميل معًا، باش ما ينجّمش أحد يجرّب يسجّل بحسابات كثيرة أو ياخذ
    موقع مالك بواسطة التكرار.
    """
    email = (payload.email or "").strip().lower()
    role = auth_core.default_role_for_email(email)
    if role == "owner":
        try:
            require_bootstrap_right(request)
        except HTTPException:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"{email} is a platform owner address: create it from the server "
                f"itself (loopback) or with {BOOTSTRAP_TOKEN_ENV} in the "
                f"{BOOTSTRAP_TOKEN_HEADER} header.",
            )
    with get_db() as conn:
        if auth_core.user_count(conn) == 0:
            # أوّل حساب يبقى عبر bootstrap: دور owner محسوب، ماشي مسجّل بالإيميل
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "ما فمّاش حتى حساب: اعمل حساب المالك الأوّل عبر /api/auth/bootstrap",
            )
        wait = auth_core.mutating_auth_retry_after(conn, email, proxy.client_ip(request))
        if wait > 0:
            auth_core.audit(
                conn,
                "auth.register",
                actor=email,
                status="rate_limited",
                detail=f"retry_after={wait}",
            )
            conn.commit()
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                f"كثيرة جدًا — عاود بعد {wait} ثانية",
                headers={"Retry-After": str(wait)},
            )
        try:
            user = auth_core.create_user(
                conn, email, payload.password, payload.display_name
            )
        except AuthError as exc:
            failures = auth_core.record_mutating_auth_failure(
                conn, email, proxy.client_ip(request)
            )
            auth_core.audit(
                conn,
                "auth.register",
                actor=email,
                status="denied",
                detail=f"failures={failures}",
            )
            conn.commit()
            if failures > auth_core._MUTATING_AUTH_MAX_ATTEMPTS:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"كثيرة جدًا — عاود بعد {auth_core._MUTATING_AUTH_LOCKOUT // 60} دقيقة",
                    headers={"Retry-After": str(auth_core._MUTATING_AUTH_LOCKOUT)},
                )
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                str(exc),
            )
        session = auth_core.create_session(conn, user["id"])
        auth_core.audit(
            conn,
            "auth.register",
            user_id=user["id"],
            actor=user["email"],
            detail=f"role={user['role']}",
        )
    _set_session(response, session, request)
    return _session_payload(user, session, request)


@router.post("/auth/login")
def login(payload: LoginRequest, request: Request, response: Response):
    with get_db() as conn:
        wait = auth_core.login_retry_after(conn, payload.email)
        if wait > 0:
            auth_core.audit(
                conn, "auth.login", actor=payload.email, status="locked", detail=f"retry_after={wait}"
            )
            conn.commit()
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                f"محاولات كثيرة — عاود بعد {wait} ثانية",
                headers={"Retry-After": str(wait)},
            )
        user = auth_core.authenticate(conn, payload.email, payload.password)
        if user is None:
            failures = auth_core.record_login_failure(conn, payload.email, _client_ip(request))
            auth_core.audit(
                conn, "auth.login", actor=payload.email, status="denied", detail=f"failures={failures}"
            )
            # العدد لازم يتسجّل قبل ما نرفضو الطلب (get_db ما تعملش commit وقت الاستثناء)
            conn.commit()
            if failures >= auth_core.LOGIN_MAX_ATTEMPTS:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"محاولات كثيرة — الحساب مقفول {auth_core.LOGIN_LOCKOUT // 60} دقيقة",
                    headers={"Retry-After": str(auth_core.LOGIN_LOCKOUT)},
                )
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                # بلا أقواس: في RTL تتبدّل أماكنها و تطلع ") (" مقلوبة
                f"إيميل ولا كلمة سر غالطة — باقي {auth_core.LOGIN_MAX_ATTEMPTS - failures} محاولات",
            )
        auth_core.clear_login_failures(conn, payload.email)
        session = auth_core.create_session(conn, user["id"])
        auth_core.audit(conn, "auth.login", user_id=user["id"], actor=user["email"])
    _set_session(response, session, request)
    return _session_payload(user, session, request)


@router.post("/auth/password")
def change_password(payload: PasswordChangeRequest, request: Request):
    """بدّل كلمة سر الحساب الحالي — بكلمة السر القديمة، بلا ملف اعتماد خارجي.

    الجلسة الحالية تبقى، و الجلسات الأخرى تتقفل (توكن مسروق ما يبقى صالح).
    كلمة السر الجديدة تمرّ على نفس قاعدة الطول متاع `hash_password`.

    الحد الأقصى: نفس حدّ الدخول (5 محاولات/15 دقيقة)، و بالعرضة
    و الإيميل معًا، باش ما ينجّمش حد يخمّن كلمة السر القديمة 대량으로.
    """
    user = current_user(request)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "authentication required")
    with get_db() as conn:
        # Rate limit the authenticated user by their own IP + own email: an
        # attacker with a stolen session or on the same machine still can't
        # hammer the current-password guess offline at line speed.
        wait = auth_core.mutating_auth_retry_after(
            conn, str(user["email"]), proxy.client_ip(request)
        )
        if wait > 0:
            auth_core.audit(
                conn,
                "auth.password",
                user_id=int(user["id"]),
                actor=user["email"],
                status="rate_limited",
                detail=f"retry_after={wait}",
            )
            conn.commit()
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                f"كثيرة جدًا — عاود بعد {wait} ثانية",
                headers={"Retry-After": str(wait)},
            )
        row = auth_core.get_user_by_email(conn, str(user["email"]))
        if row is None or not auth_core.verify_password(
            payload.current_password, str(row.get("password_hash") or "")
        ):
            failures = auth_core.record_mutating_auth_failure(
                conn, str(user["email"]), proxy.client_ip(request)
            )
            auth_core.audit(
                conn,
                "auth.password",
                user_id=int(user["id"]),
                actor=user["email"],
                status="denied",
                detail="current password mismatch",
            )
            conn.commit()
            if failures > auth_core._MUTATING_AUTH_MAX_ATTEMPTS:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"كثيرة جدًا — عاود بعد {auth_core._MUTATING_AUTH_LOCKOUT // 60} دقيقة",
                    headers={"Retry-After": str(auth_core._MUTATING_AUTH_LOCKOUT)},
                )
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "كلمة السر الحالية غالطة"
            )
        try:
            auth_core.set_password(conn, int(user["id"]), payload.new_password)
        except AuthError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
        token = request.cookies.get(SESSION_COOKIE, "")
        revoked = auth_core.revoke_other_sessions(conn, int(user["id"]), token)
        auth_core.audit(
            conn,
            "auth.password",
            user_id=int(user["id"]),
            actor=user["email"],
            detail=f"revoked_sessions={revoked}",
        )
    return {"ok": True, "revoked_sessions": revoked}


@router.get("/auth/sessions")
def my_sessions(request: Request):
    user = current_user(request)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "authentication required")
    token = request.cookies.get(SESSION_COOKIE, "")
    with get_db() as conn:
        return {
            "ok": True,
            "sessions": auth_core.list_sessions(conn, int(user["id"]), token),
            "ttl_seconds": auth_core.SESSION_TTL,
        }


@router.post("/auth/sessions/revoke")
def revoke_sessions(payload: SessionRevokeRequest, request: Request):
    user = current_user(request)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "authentication required")
    token = request.cookies.get(SESSION_COOKIE, "")
    with get_db() as conn:
        if payload.all_others:
            removed = auth_core.revoke_other_sessions(conn, int(user["id"]), token)
        elif payload.id:
            removed = auth_core.revoke_session(conn, int(user["id"]), payload.id)
        else:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "حدّد id ولا all_others")
        if removed:
            auth_core.audit(
                conn,
                "auth.session.revoke",
                user_id=int(user["id"]),
                actor=user["email"],
                detail=f"removed={removed}",
            )
    if not removed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "جلسة ما لقيناهاش")
    return {"ok": True, "removed": removed}


@router.post("/auth/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with get_db() as conn:
            auth_core.delete_session(conn, token)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(request: Request):
    user = current_user(request)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "authentication required")
    with get_db() as conn:
        profile = auth_core.default_profile(conn, user["id"])
    return {
        "ok": True,
        "user": user,
        "role_label": auth_core.ROLE_LABELS.get(user["role"], user["role"]),
        "profile": profile,
    }


@router.patch("/me/profile")
def update_profile(payload: ProfileUpdateRequest, request: Request):
    user = current_user(request)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "authentication required")
    updates = payload.model_dump(exclude_none=True, by_alias=True)
    if not updates:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "ما فمّاش حتى تعديل")
    import json

    serialised = {}
    for key, value in updates.items():
        serialised[key] = json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value
    serialised["updated_at"] = time.time()
    columns = ", ".join(f"{key} = ?" for key in serialised)
    with get_db() as conn:
        auth_core.default_profile(conn, user["id"])
        conn.execute(
            f"UPDATE profiles SET {columns} WHERE user_id = ?",
            (*serialised.values(), user["id"]),
        )
        profile = auth_core.default_profile(conn, user["id"])
    return {"ok": True, "profile": profile}


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------
@router.get("/admin/users")
def admin_users(request: Request):
    user = current_user(request)
    if not auth_core.has_role(user, "admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin only")
    with get_db() as conn:
        return {"ok": True, "users": auth_core.list_users(conn)}


@router.post("/admin/users")
def admin_create_user(payload: CreateUserRequest, request: Request):
    user = current_user(request)
    if not auth_core.has_role(user, "admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin only")
    with get_db() as conn:
        try:
            created = auth_core.create_user(
                conn, payload.email, payload.password, payload.display_name, payload.role
            )
        except AuthError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
        auth_core.audit(
            conn,
            "admin.user.create",
            user_id=user["id"],
            actor=user["email"],
            target=created["email"],
        )
    return {"ok": True, "user": created}


@router.post("/admin/users/{user_id}/role")
def admin_set_role(user_id: int, payload: RoleUpdateRequest, request: Request):
    user = current_user(request)
    if not auth_core.has_role(user, "owner"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "owner only")
    with get_db() as conn:
        target = auth_core.get_user(conn, user_id)
        if target is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "المستعمل ما موجودش")
        # إيميلات المنصّة تبقى owner + admin دايمًا: ما تتخفّضش حتى من owner آخر.
        if (
            auth_core.default_role_for_email(str(target.get("email") or "")) == "owner"
            and payload.role != "owner"
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "platform owner addresses always stay owner + admin",
            )
        try:
            auth_core.set_role(conn, user_id, payload.role)
        except AuthError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
        auth_core.audit(
            conn,
            "admin.user.role",
            user_id=user["id"],
            actor=user["email"],
            target=target["email"],
            detail=payload.role,
        )
        updated = auth_core.get_user(conn, user_id)
    return {"ok": True, "user": updated}
