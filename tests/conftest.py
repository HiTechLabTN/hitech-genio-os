"""Fixtures partagées — brique de vérification de la Phase 0 / Sprint 0."""

from __future__ import annotations

import base64
import copy
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Les tests pilotent la sécurité par variables d'environnement : on part propre.
for _var in (
    "GENIO_API_TOKEN",
    "GENIO_HOST",
    "GENIO_ENABLE_SHELL",
    "GENIO_ENABLE_UPDATE",
    "GENIO_CF_ACCESS_TEAM_DOMAIN",
    "GENIO_CF_ACCESS_AUD",
    "GENIO_BOOTSTRAP_TOKEN",
    "GENIO_OWNER_EMAILS",
):
    os.environ.pop(_var, None)


# --- أدوات Cloudflare Access مشتركة ---------------------------------------
# التوقيع و الـ JWKS يتستعملو في عدّة ملفات (test_cloudflare_jwt،
# test_shipped_cloudflare_config، test_cf_access_env): التعريف الوحيد هنا باش
# ما يتناسخوش بفروق صغيرة، و كل ملف يبقى يعطي غير ثوابتو (team / aud / kid).


def b64url_uint(value: int) -> str:
    """عدد صحيح بصيغة base64url بلا padding (الجزء `n`/`e` متاع JWK)."""
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def jwks_for(public_key, kid: str) -> dict:
    """JWKS متاع مفتاح واحد: يعوّض نداء Cloudflare في الاختبارات."""
    numbers = public_key.public_numbers()
    return {
        "keys": [
            {
                "kty": "RSA",
                "kid": kid,
                "alg": "RS256",
                "use": "sig",
                "n": b64url_uint(numbers.n),
                "e": b64url_uint(numbers.e),
            }
        ]
    }


def jwt_token(key, *, team: str, audience, kid: str, **overrides) -> str:
    """JWT موقّع RS256 صالح 5 دقائق؛ `overrides` للسيناريوهات السالبة."""
    import jwt as pyjwt

    now = int(time.time())
    claims = {
        "iss": f"https://{team}",
        "aud": audience,
        "iat": now,
        "exp": now + 300,
        "email": "operator@example.tn",
    }
    claims.update(overrides)
    return pyjwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def api_client(server, peer: str = "127.0.0.1", port: int = 50000):
    """TestClient بعنوان peer و منفذ محدّدين: loopback، tunnel ولا الإنترنت."""
    from starlette.testclient import TestClient

    return TestClient(server.app, client=(peer, port))


def reset_jwks_cache() -> None:
    """بلا JWKS، بلا فشل، بلا ثروتل تجاوز، و بلا تحذير مخزّن من اختبار آخر."""
    from core import security

    security._JWKS_CACHE.clear()
    security._JWKS_FAILURES.clear()
    security._JWKS_REFRESHED.clear()
    security._JWKS_WARNED.clear()
    security._JWKS_INFLIGHT.clear()


@pytest.fixture(scope="session")
def signing_key():
    """مفتاح RS256 واحد للجلسة: التوليد غالي و الاختبارات ما تبدّلوش."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path, monkeypatch):
    """كل اختبار عندو قاعدة SQLite جديدة: صفر حسابات، بلا حالة مشتركة."""
    monkeypatch.setenv("GENIO_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture(scope="session")
def server():
    """Importe l'application FastAPI réelle (engine + routes)."""
    import web.server as server_module

    return server_module


@pytest.fixture()
def legacy_header_trust(server, monkeypatch):
    """وضع header_only القديم: الهيدرات وحدها دليل، بلا توقيع Cf-Access.

    `config.json` المشحون يفعّل التحقّق من `Cf-Access-Jwt-Assertion`، أما
    الاختبارات اللي تخصّ قاعدة الشبكة + الهيدرات كاينين في الوضع القديم،
    فـ ترجّعو الكونفيغ ليه صراحةً. التحقّق من التوقيع عندو اختباراتو في
    `test_cloudflare_jwt.py` و `test_shipped_cloudflare_config.py`.
    """
    config = copy.deepcopy(server.engine.config)
    config.setdefault("security", {})["cloudflare_access"] = {
        "team_domain": "",
        "audience": [],
        "jwks_url": "",
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)
    return config


@pytest.fixture()
def loopback(server):
    """Client dont l'IP source est 127.0.0.1."""
    from starlette.testclient import TestClient

    return TestClient(server.app, client=("127.0.0.1", 50000))


@pytest.fixture()
def remote(server):
    """Client dont l'IP source est publique (simule Internet)."""
    from starlette.testclient import TestClient

    return TestClient(server.app, client=("203.0.113.5", 50000))
