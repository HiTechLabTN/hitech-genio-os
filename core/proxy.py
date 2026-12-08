"""بروكسي أمام المنصّة — Cloudflare Tunnel / nginx / cloudflared.

الإنتاج متاع go.hitech.tn: Cloudflare → (tunnel ولا nginx، على نفس الجهاز ولا
في Docker) → uvicorn على 127.0.0.1:8099. يعني الـ peer إمّا loopback ولا
عنوان داخلي (10/8، 172.16/12)، و بلا هالمودويل:

* `request.client.host` = عنوان البروكسي للزوار الكل → سجل المحاولات و الـ audit
  يعمّرو IP غالط، و أي حدّ بالمعدّل يولي مشترك بين الناس الكل.
* `request.url.scheme` = http (TLS يتكسّر في Cloudflare) → الكوكي تتعمل بلا
  `Secure` في الإنتاج.

القاعدة: نصدّقو الهيدرات **غير** كي الـ peer موثوق — loopback، ولا داخل
`security.trusted_networks` (10/8 و 172.16/12 افتراضيًا) مع أثر Cloudflare،
ولا CIDR صريح في `security.trusted_proxies`. طلب جاي من الإنترنت بهيدر
`CF-Connecting-IP` مزيّف ما يتصدّقش.
"""

from __future__ import annotations

import ipaddress
from typing import Optional

from fastapi import Request

from core import security

# Cloudflare يحطّ IP الحقيقي هنا؛ true-client-ip تستعملها CDN أخرى.
_CLIENT_IP_HEADERS = ("cf-connecting-ip", "true-client-ip")


def _valid_ip(value: str) -> Optional[str]:
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def peer_host(request: Request) -> str:
    return (request.client.host if request.client else "") or ""


def _engine(request: Request):
    """المحرّك من scope الطلب — منّو تتقرا إعدادات الثقة."""
    app = request.scope.get("app")
    return getattr(getattr(app, "state", None), "engine", None)


def engine(request: Request):
    """نفس `_engine` للـ routes اللي تحتاج إعدادات الثقة (ماشي هيدرات)."""
    return _engine(request)


def trusted_peer(request: Request) -> bool:
    """نصدّقو هيدرات البروكسي؟

    loopback، ولا شبكة داخلية مع أثر Cloudflare (tunnel/docker/nginx)،
    ولا CIDR معرّف في security.trusted_proxies.
    """
    return security.client_is_trusted(request, _engine(request))


def client_ip(request: Request) -> str:
    """IP الحقيقي متاع الزائر، مع fallback آمن على IP الـ peer."""
    peer = peer_host(request)
    if not trusted_peer(request):
        return peer

    for header in _CLIENT_IP_HEADERS:
        raw = request.headers.get(header) or ""
        found = _valid_ip(raw.split(",")[0])
        if found:
            return found

    forwarded = request.headers.get("x-forwarded-for") or ""
    for candidate in forwarded.split(","):
        found = _valid_ip(candidate)
        if found:
            return found
    return peer


def is_https(request: Request) -> bool:
    """الطلب كان HTTPS عند المتصفّح حتى لو uvicorn يشوف http؟"""
    if request.url.scheme == "https":
        return True
    if not trusted_peer(request):
        # طلب مباشر من الشبكة: هيدراته ما تتصدّقش
        return False

    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto in {"https", "wss"}:
        return True
    if forwarded_proto == "http":
        return False

    if "https" in (request.headers.get("cf-visitor") or "").lower():
        return True
    # Cloudflare دايمًا يكسّر TLS قبل الأصل، و يحطّ CF-Connecting-IP
    return bool(request.headers.get("cf-connecting-ip"))
