"""Security baseline — Plan v1 (المرحلة 0) / Plan v2 (Sprint 0).

Three guarantees, enforced in one place so they cannot drift from the API:

1. ``/api/*`` answers only trusted peers — loopback, a peer inside
   ``security.trusted_proxies``, or a peer inside ``security.trusted_networks``
   that carries Cloudflare evidence. Once ``security.cloudflare_access``
   names a team domain, evidence means a **verified** ``Cf-Access-Jwt-Assertion``
   (JWKS signature + ``iss`` + ``aud`` + ``exp``), not the presence of a header.
   An API token bypasses the peer check.
2. A configured token must be presented (``X-Genio-Token``, ``Authorization:
   Bearer`` or ``?token=``), compared in constant time.
3. Dangerous capabilities (``/api/shell``, ``/api/update/apply``) stay **off**
   unless explicitly enabled in ``config.json`` or through the environment;
   ``/api/shell`` additionally requires an owner/admin session.

Environment always wins over ``config.json`` so a service unit can tighten a
deployment without editing files: ``GENIO_API_TOKEN``, ``GENIO_HOST``,
``GENIO_TRUSTED_PROXIES``, ``GENIO_TRUSTED_NETWORKS``, ``GENIO_ENABLE_SHELL``,
``GENIO_ENABLE_UPDATE``, ``GENIO_CF_ACCESS_TEAM_DOMAIN``, ``GENIO_CF_ACCESS_AUD``.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import time
from typing import Any, Dict, List, Optional

import requests
from fastapi import HTTPException, Request, status

# PyJWT/cryptography اختياريين وقت الإقلاع: كان ما تثبّتش، المنصّة تخدم عادي،
# أما التحقّق من Cf-Access JWT يفشل مقفول بـ `verifier_unavailable` ماشي
# ImportError يطيّح التطبيق. (cryptography تنستورد وقت الحاجة، تحت.)
try:  # pragma: no cover - الفرع يتبع البيئة
    import jwt
except Exception:  # ImportError، ولا مكتبة native مكسورة
    jwt = None  # type: ignore[assignment]

_VERIFIER_WARNED = False

TOKEN_ENV = "GENIO_API_TOKEN"

# الشبكات اللي نصدّقو منها هيدرات Cloudflare: loopback + شبكات الـ tunnel
# (10/8 و 172.16/12 هي اللي cloudflared/docker عادةً يكلّم منها).
# قابلة للتبديل من security.trusted_networks ولا GENIO_TRUSTED_NETWORKS.
DEFAULT_TRUSTED_NETWORKS = ("127.0.0.1/8", "::1", "10.0.0.0/8", "172.16.0.0/12")

# أي واحد من هالهيدرات يعني الطلب عدّى من Cloudflare قبل ما يوصلنا
CLOUDFLARE_HEADERS = (
    "cf-connecting-ip",
    "cf-access-jwt-assertion",
    "cf-access-client-id",
    "cf-ray",
    "cf-visitor",
    "true-client-ip",
)
TOKEN_HEADER = "X-Genio-Token"
TOKEN_QUERY = "token"
CF_JWT_HEADER = "cf-access-jwt-assertion"

# التحقّق من هويّة Cloudflare Access: مفاتيح JWKS تتخزّن ساعة، و انتهاء الصلاحية
# يتسامح مع 30 ثانية فرق ساعة بين الـ edge و السيرفر.
_JWKS_TTL = 3600
_JWKS_TIMEOUT = 4.0
# فشل الـ JWKS يتخزّن 30 ثانية: بلا هالتخزين كل طلب يعاود يكلّم Cloudflare و
# يستنّى 4 ثواني، فـ عطب عند الـ edge يعلّق الخدمة كاملة.
_JWKS_FAILURE_TTL = 30.0
_JWT_LEEWAY = 30
_JWKS_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}
# url → (وقت الفشل، السبب): رفض فوري بلا شبكة داخل مدّة التخزين السلبي
_JWKS_FAILURES: Dict[str, tuple[float, str]] = {}
# مفتاح memo في `request.state`: قرار الهويّة يتحسب مرّة وحدة لكل طلب
_CF_VERDICT_STATE = "genio_cf_verdict"
_CF_ACCESS_ENV = {
    "GENIO_CF_ACCESS_TEAM_DOMAIN": "team_domain",
    "GENIO_CF_ACCESS_AUD": "audience",
}

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})

_ENV_TO_SETTING = {
    "GENIO_HOST": "host",
    "GENIO_TRUSTED_PROXIES": "trusted_proxies",
    "GENIO_TRUSTED_NETWORKS": "trusted_networks",
    "GENIO_ENABLE_SHELL": "enable_shell",
    "GENIO_ENABLE_UPDATE": "enable_update",
}

# Browsers send the token as a header; a query parameter is accepted for curl
# and for the first visit of a remote deployment.
_TRUTHY = {"1", "true", "yes", "on"}


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY
    return bool(value)


def settings(engine: Any) -> Dict[str, Any]:
    """Effective security settings: config.json overridden by the environment."""
    block: Dict[str, Any] = dict((getattr(engine, "config", None) or {}).get("security") or {})
    if os.environ.get(TOKEN_ENV):
        block["api_token"] = os.environ[TOKEN_ENV]
    for env_key, setting in _ENV_TO_SETTING.items():
        if os.environ.get(env_key):
            block[setting] = os.environ[env_key]
    return block


def api_token(engine: Any) -> str:
    return str(settings(engine).get("api_token") or "").strip()


def bind_host(engine: Any) -> str:
    """Loopback by default: exposing the platform must be a deliberate act."""
    return str(settings(engine).get("host") or "127.0.0.1").strip() or "127.0.0.1"


def shell_enabled(engine: Any) -> bool:
    return _flag(settings(engine).get("enable_shell"))


def update_enabled(engine: Any) -> bool:
    return _flag(settings(engine).get("enable_update"))


LOGGER = logging.getLogger("genio.security")


def peer_host(request: Request) -> str:
    return (request.client.host if request.client else "") or ""


def _address(host: str) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """عنوان ipaddress، و IPv4 مابّي (::ffff:172.17.0.2، uvicorn على `::`) يرجع IPv4.

    بلا هالتوحيد، dual-stack listener يعطي الـ peer بشكل ما يطابقش حتّى شبكة v4.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        return address.ipv4_mapped or address
    return address


def _is_loopback(host: str) -> bool:
    if host in LOOPBACK_HOSTS:
        return True
    address = _address(host)
    return address is not None and address.is_loopback


def _cidr_list(engine: Any, key: str) -> List[str]:
    """قائمة CIDR من config.json، مع GENIO_* كتجاوز."""
    raw = settings(engine).get(key) or ""
    if isinstance(raw, (list, tuple)):
        items = [str(item) for item in raw]
    else:
        items = str(raw).replace("\n", ",").split(",")
    return [item.strip() for item in items if item.strip()]


def trusted_proxies(engine: Any) -> List[str]:
    """CIDR/IPs متاع البروكسي (cloudflared / nginx / docker)."""
    return _cidr_list(engine, "trusted_proxies")


def trusted_networks(engine: Any) -> List[str]:
    """الشبكات الداخلية اللي نصدّقو منها هيدرات Cloudflare."""
    return _cidr_list(engine, "trusted_networks") or list(DEFAULT_TRUSTED_NETWORKS)


def _valid_cidr(entry: str) -> bool:
    try:
        ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return False
    return True


def invalid_networks(engine: Any) -> Dict[str, List[str]]:
    """مدخلات CIDR ما تتفهمش في trusted_proxies / trusted_networks.

    غلطة كتابة في config.json كانت تولّي 403 بلا سبب ظاهر: القاعدة ما تتطابقش،
    الـ peer يطيح على `blocked`، و ما فمّاش حاجة تقول علاش. هاذي ترجع المدخلات
    الغالطة لكل مفتاح، و `/api/diag` (للـ peer الموثوق) يعرضها.
    """
    broken: Dict[str, List[str]] = {}
    for key, entries in (
        ("trusted_proxies", trusted_proxies(engine)),
        ("trusted_networks", trusted_networks(engine)),
    ):
        rejected = [entry for entry in entries if not _valid_cidr(entry)]
        if rejected:
            broken[key] = rejected
    return broken


_WARNED_NETWORKS: set = set()


def warn_invalid_networks(engine: Any) -> Dict[str, List[str]]:
    """تحذير في السجل وقت الإقلاع (مرّة وحدة لكل إعداد)، و ترجع التفاتيل."""
    broken = invalid_networks(engine)
    signature = tuple(sorted((key, tuple(values)) for key, values in broken.items()))
    if broken and signature not in _WARNED_NETWORKS:
        _WARNED_NETWORKS.add(signature)
        for key, entries in broken.items():
            LOGGER.warning(
                "security.%s فيها مدخلات CIDR ما تتفهمش: %s — تتجاهل، و الـ peer "
                "اللي كان لازم يطابقها يترد 403",
                key,
                ", ".join(entries),
            )
    return broken


def cloudflare_access(engine: Any) -> Dict[str, Any]:
    """إعدادات Cloudflare Access: team_domain / audience / jwks_url.

    team_domain فارغ = الوضع القديم (وجود الهيدر كافي). كي يتعمّر، الهيدرات
    وحدها ما تعاودش تكفي: لازم JWT موقّع من نفس الـ team.
    """
    block = dict(settings(engine).get("cloudflare_access") or {})
    for env_key, setting in _CF_ACCESS_ENV.items():
        if os.environ.get(env_key):
            block[setting] = os.environ[env_key]
    team = str(block.get("team_domain") or "").strip()
    team = team.removeprefix("https://").removeprefix("http://").rstrip("/")
    audience = block.get("audience") or []
    if isinstance(audience, str):
        audience = audience.replace("\n", ",").split(",")
    block["team_domain"] = team
    block["audience"] = [str(item).strip() for item in audience if str(item).strip()]
    block["jwks_url"] = str(block.get("jwks_url") or "").strip() or (
        f"https://{team}/cdn-cgi/access/certs" if team else ""
    )
    return block


def _loopback_network(entry: str) -> bool:
    """شبكة loopback صافية؟ (مدخل CIDR غالط يتحسب كيفها: ما يعطيش ثقة)"""
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return True
    return network.is_loopback


def header_only_networks(engine: Any) -> List[str]:
    """الشبكات اللي الثقة فيها مازالت على هيدرات بلا توقيع.

    `team_domain` فارغ ⇒ أي peer داخل `security.trusted_networks` يعدّي
    بمجرّد هيدر Cloudflare (Cf-Connecting-IP, CF-Ray, …) — و الهيدر يتزوّر
    من أي حدّ على نفس الشبكة الداخلية. هاذي القائمة اللي تستحق تحذير إقلاع.
    """
    if cloudflare_access(engine)["team_domain"]:
        return []
    return [entry for entry in trusted_networks(engine) if not _loopback_network(entry)]


_WARNED_TRUST_MODE: set = set()


def warn_trust_mode(engine: Any) -> Dict[str, Any]:
    """تحذير الإقلاع: الثقة مازالت header_only، و/أو الـ `aud` ما تتفحّصش.

    يرجع ملخّص قابل للاختبار: `header_only_networks` (شبكات تتوكّل على
    هيدرات بلا توقيع) و `audience_unchecked` (توقيع بلا فحص `aud`).
    """
    conf = cloudflare_access(engine)
    networks = header_only_networks(engine)
    audience_unchecked = bool(conf["team_domain"]) and not conf["audience"]
    summary = {
        "header_only_networks": networks,
        "audience_unchecked": audience_unchecked,
    }
    if not (networks or audience_unchecked):
        return summary

    signature = (tuple(networks), audience_unchecked, conf["team_domain"])
    if signature in _WARNED_TRUST_MODE:
        return summary
    _WARNED_TRUST_MODE.add(signature)

    if networks:
        LOGGER.warning(
            "trust is still header_only: cloudflare_access.team_domain فارغ، فـ أي peer "
            "داخل %s يعدّي بمجرّد هيدر Cloudflare بلا توقيع (الهيدر يتزوّر من أي حدّ على "
            "نفس الشبكة). عمّر team_domain ولا GENIO_CF_ACCESS_TEAM_DOMAIN.",
            ", ".join(networks),
        )
    if audience_unchecked:
        LOGGER.warning(
            "cloudflare_access.audience فارغة: التوقيع و issu يتحقّقو، أما aud ما يتفحّصش — "
            "أي تطبيق Access على نفس الـ team (%s) ينجّم يعدّي. حطّ AUD متاع التطبيق.",
            conf["team_domain"],
        )
    return summary


def jwt_verifier_ready() -> bool:
    """واش PyJWT + cryptography موجودين و يخدمو؟ (ما ترفعش استثناء أبدًا)"""
    if jwt is None:
        return False
    try:
        import cryptography  # noqa: F401
    except Exception:
        return False
    return True


class JwksUnavailable(RuntimeError):
    """الـ JWKS ما تتوصلش: فشل شبكة جديد، ولا فشل مسجّل مازال في المدّة."""


def _jwks(url: str) -> Dict[str, Any]:
    """JWKS متاع الـ team: cache إيجابي بالساعة، و سلبي 30 ثانية على الفشل.

    الفشل يتخزّن كيف النجاح: بلا هالتخزين، عطب شبكة عند Cloudflare يعني كل
    طلب يعاود يفتح اتصال و يستنّى 4 ثواني — و الـ event loop يتعلّق.
    """
    now = time.time()
    cached = _JWKS_CACHE.get(url)
    if cached and now - cached[0] < _JWKS_TTL:
        return cached[1]
    failure = _JWKS_FAILURES.get(url)
    if failure and now - failure[0] < _JWKS_FAILURE_TTL:
        raise JwksUnavailable(f"cached failure: {failure[1]}")
    try:
        response = requests.get(url, timeout=_JWKS_TIMEOUT)
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        _JWKS_FAILURES[url] = (now, f"{type(exc).__name__}: {exc}")
        raise
    _JWKS_FAILURES.pop(url, None)
    _JWKS_CACHE[url] = (now, data)
    return data


def _verify_cloudflare_jwt(request: Request, engine: Any) -> str:
    """سبب قرار الهويّة: valid / missing / expired / bad_signature / ...

    كان PyJWT/cryptography ما موجودينش، نرجّعو `verifier_unavailable`:
    المنصّة تبقى خادمة و الـ peer الموثوق يترد 403 بدل ما يعدّي، و السبب
    يبان في `/api/diag` و في سجل الرفض.
    """
    conf = cloudflare_access(engine)
    if not conf["team_domain"]:
        return "not_configured"
    if not jwt_verifier_ready():
        global _VERIFIER_WARNED
        if not _VERIFIER_WARNED:
            LOGGER.error(
                "cloudflare JWT verifier unavailable (PyJWT/cryptography missing): "
                "install with `pip install -r requirements.txt` — trusted-network "
                "requests are denied until then"
            )
            _VERIFIER_WARNED = True
        return "verifier_unavailable"
    token = (request.headers.get(CF_JWT_HEADER) or "").strip()
    if not token:
        return "missing"
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        return "malformed"
    if header.get("alg") != "RS256":
        return "bad_alg"
    try:
        keys = _jwks(conf["jwks_url"]).get("keys") or []
    except Exception as exc:  # شبكة/JSON: نفشلو مقفولين، و نكتبو السبب
        LOGGER.warning("cloudflare JWKS fetch failed (%s): %s", conf["jwks_url"], exc)
        return "jwks_unavailable"
    jwk = next((key for key in keys if key.get("kid") == header.get("kid")), None)
    if jwk is None:
        return "unknown_kid"
    audience = conf["audience"]
    try:
        key = jwt.PyJWK(jwk).key
    except (ImportError, AttributeError, TypeError) as exc:
        LOGGER.warning("cloudflare JWT verifier unusable for kid %s: %s", header.get("kid"), exc)
        return "verifier_unavailable"
    except Exception:
        return "bad_jwk"
    try:
        jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=f"https://{conf['team_domain']}",
            audience=audience or None,
            leeway=_JWT_LEEWAY,
            options={"verify_aud": bool(audience), "require": ["exp", "iat", "iss"]},
        )
    except jwt.ExpiredSignatureError:
        return "expired"
    except jwt.InvalidAudienceError:
        return "bad_audience"
    except jwt.InvalidIssuerError:
        return "bad_issuer"
    except jwt.InvalidSignatureError:
        return "bad_signature"
    except jwt.PyJWTError:
        return "invalid"
    return "valid"


def verify_cloudflare_jwt(request: Request, engine: Any) -> str:
    """قرار الهويّة، محسوب مرّة وحدة لكل طلب.

    `/api/diag` تنادي التحقّق ثلاث مرّات (rule، gate، verdict) و البوّابة
    تناديه مرّتين (الثقة و سبب الرفض). بلا الـ memo، كل نداء ينجّم يعاود يفتح
    اتصال JWKS — و وقت العطب يعني ثواني تعليق في كل طلب.
    """
    cached = getattr(request.state, _CF_VERDICT_STATE, None)
    if cached is not None:
        return cached
    verdict = _verify_cloudflare_jwt(request, engine)
    setattr(request.state, _CF_VERDICT_STATE, verdict)
    return verdict


def cloudflare_verdict(request: Request, engine: Any) -> str:
    """واش الهويّة متاع Cloudflare مثبتة، و علاش لا — للتشخيص."""
    if not cloudflare_access(engine)["team_domain"]:
        # الوضع القديم: وجود أي هيدر CF، بلا توقيع
        present = any((request.headers.get(name) or "").strip() for name in CLOUDFLARE_HEADERS)
        return "header_only" if present else "missing"
    return verify_cloudflare_jwt(request, engine)


def cloudflare_evidence(request: Request, engine: Any) -> bool:
    """الطلب جاي عبر Cloudflare؟ (هيدر نشرو فيه CF، ماشي X-Forwarded-For)

    كي `security.cloudflare_access.team_domain` مضبوط: JWT موقّع و صالح وحدو
    هو الأثر — هيدر `Cf-Access-Jwt-Assertion` مزيّف ولا منتهي ما يعدّيش.
    """
    if cloudflare_access(engine)["team_domain"]:
        return verify_cloudflare_jwt(request, engine) == "valid"
    return any((request.headers.get(name) or "").strip() for name in CLOUDFLARE_HEADERS)


def _matches(host: str, entries: List[str]) -> bool:
    """مقارنة بادئة (CIDR) ماشي مساواة نصّية."""
    address = _address(host)
    if address is None:
        return False
    for entry in entries:
        try:
            # عائلة مختلفة ⇒ False وحدها، فما فمّاش حاجة لفحص version
            if address in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def trust_reason(request: Request, engine: Any) -> str:
    """أي قاعدة حلّت الثقة لهالطلب، ولا ``"blocked"``.

    الهدف: المنصّة تخدم وراء tunnel حتى كان ما تعرفش الـ CIDR متاعو بالضبط،
    بلا ما تتحلّ لطلب جاي من الإنترنت: الهيدرات ما تتصدّقش إلا كان عنوان
    الـ TCP peer في `security.trusted_networks` (ولا loopback، ولا CIDR
    صريح في `security.trusted_proxies`).

    نفس الترتيب اللي يتبعو `client_ip()` و `/api/diag`، بلا نسخة ثانية.
    """
    host = peer_host(request)
    if _is_loopback(host):
        return "loopback"
    if _matches(host, trusted_proxies(engine)):
        return "trusted_proxies"
    # peer من الإنترنت (حتى بـ Cf-Access / Cf-Connecting-IP) ما يتصدّقش
    if cloudflare_evidence(request, engine) and _matches(host, trusted_networks(engine)):
        return "trusted_networks+cloudflare"
    return "blocked"


def client_is_trusted(request: Request, engine: Any) -> bool:
    return trust_reason(request, engine) != "blocked"


def supplied_token(request: Request) -> str:
    supplied = (request.headers.get(TOKEN_HEADER) or "").strip()
    if not supplied:
        authorization = (request.headers.get("authorization") or "").strip()
        if authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
    if not supplied:
        supplied = (request.query_params.get(TOKEN_QUERY) or "").strip()
    return supplied


def access_gate(request: Request, engine: Any) -> str:
    """الحكم النهائي متاع `/api/*`: trust / token / blocked.

    نفس منطق `check_api_access` بالحرف: كان `api_token` معمّر، التوكن وحدو هو
    البوّابة (و الثقة ما تتسألش)؛ كان فارغ، الثقة هي البوّابة. "blocked" يعني
    الطلب يتمنّع (401 كان التوكن مفعّل و غايب/غالط، 403 كان الـ peer غير موثوق).
    """
    token = api_token(engine)
    if token:
        return "token" if hmac.compare_digest(supplied_token(request), token) else "blocked"
    return "trust" if client_is_trusted(request, engine) else "blocked"


def check_api_access(request: Request, engine: Any) -> None:
    """Raise 401/403 when the caller may not touch ``/api/*``."""
    token = api_token(engine)
    if token:
        if not hmac.compare_digest(supplied_token(request), token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid or missing API token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return
    if not client_is_trusted(request, engine):
        peer = peer_host(request) or "?"
        cf_headers = cloudflare_evidence(request, engine)
        cf_verdict = cloudflare_verdict(request, engine)
        LOGGER.warning(
            "blocked /api request from untrusted peer %s (cf=%s, xff=%s, path=%s)",
            peer,
            cf_verdict,
            (request.headers.get("x-forwarded-for") or "") or "-",
            request.url.path,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"API is not reachable from this address (peer {peer}, "
                f"cloudflare identity: {cf_verdict}). "
                "Traffic must come from loopback, from an internal network or "
                "security.trusted_networks with Cloudflare headers, or from "
                "security.trusted_proxies. Otherwise set security.api_token "
                "(GENIO_API_TOKEN)."
            ),
        )


def require_feature(enabled: bool, feature: str, hint: str) -> None:
    """Gate a dangerous endpoint behind an explicit opt-in flag."""
    if not enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{feature} is disabled. {hint}",
        )
