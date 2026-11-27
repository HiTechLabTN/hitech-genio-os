"""الإعداد المشحون: تحقّق Cf-Access مفعّل، و تحذير كي الثقة تبقى header_only.

`config.json` المشحون فيه `team_domain` (hightechtn.cloudflareaccess.com) ⇒
طلب من الـ tunnel بلا `Cf-Access-Jwt-Assertion` صالح = 403، حتى كان الـ peer
داخل `security.trusted_networks`. و `warn_trust_mode` تكتب في السجل كي
التحقّق يرجع للوضع القديم (team_domain فارغ) ولا كي `audience` فارغة.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from core import security

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
CF = SHIPPED["security"]["cloudflare_access"]
TEAM = CF["team_domain"]
PROTECTED = "/api/i18n/fr"
TUNNEL_PEER = "172.17.0.2"
KID = "shipped-kid"
DEFAULT_NETWORKS = ("127.0.0.1/8", "::1", "10.0.0.0/8", "172.16.0.0/12")


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwks_for(public_key) -> dict:
    numbers = public_key.public_numbers()
    return {
        "keys": [
            {
                "kty": "RSA",
                "kid": KID,
                "alg": "RS256",
                "use": "sig",
                "n": _b64(numbers.n),
                "e": _b64(numbers.e),
            }
        ]
    }


def _token(key) -> str:
    now = int(time.time())
    claims = {
        "iss": f"https://{TEAM}",
        "aud": CF["audience"] or ["any-app"],
        "iat": now,
        "exp": now + 300,
        "email": "operator@example.tn",
    }
    return pyjwt.encode(claims, key, algorithm="RS256", headers={"kid": KID})


def _engine(config: dict) -> SimpleNamespace:
    return SimpleNamespace(config=config)


def _config_for(**cf_access) -> dict:
    return {
        "security": {
            "trusted_networks": list(DEFAULT_NETWORKS),
            "cloudflare_access": {
                "team_domain": cf_access.get("team_domain", ""),
                "audience": list(cf_access.get("audience", ())),
                "jwks_url": "",
            },
        }
    }


def _use_shipped(server, monkeypatch) -> None:
    config = json.loads(json.dumps(SHIPPED))
    monkeypatch.setattr(server.engine, "config", config, raising=False)
    security._JWKS_CACHE.clear()
    security._JWKS_FAILURES.clear()


# ---------------------------------------------------------------------------
# الإعداد المشحون
# ---------------------------------------------------------------------------
def test_the_shipped_config_turns_on_signature_verification():
    conf = security.cloudflare_access(_engine(SHIPPED))
    assert TEAM, "config.json لازم يكون فيه team_domain — بلاه الثقة مازالت header_only"
    # الفريق الحقيقي متاع hitech.tn: `hightechtn` كانت غلطة كتابة و الـ JWKS متاعها 404
    assert TEAM == "hitech.cloudflareaccess.com", TEAM
    assert conf["jwks_url"] == f"https://{TEAM}/cdn-cgi/access/certs"
    # ما فمّاش شبكة تتوكّل على هيدرات بلا توقيع
    assert security.header_only_networks(_engine(SHIPPED)) == []


def test_the_tunnel_needs_a_signed_jwt_with_the_shipped_config(server, monkeypatch):
    _use_shipped(server, monkeypatch)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(security, "_jwks", lambda url: _jwks_for(key.public_key()))
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))

    # هيدرات Cloudflare وحدها ما عادش تكفي
    header_only = client.get(PROTECTED, headers={"CF-Connecting-IP": "41.226.10.7"})
    assert header_only.status_code == 403, header_only.text
    assert "missing" in header_only.json()["error"]
    diag = client.get("/api/diag", headers={"CF-Connecting-IP": "41.226.10.7"}).json()
    assert diag["cf_access_configured"] is True
    assert diag["cf_jwt"] == "missing"

    # JWT موقّع من نفس الـ team: يعدّي من نفس الـ peer
    signed = client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": _token(key)})
    assert signed.status_code == 200, signed.text
    signed_diag = client.get("/api/diag", headers={"Cf-Access-Jwt-Assertion": _token(key)}).json()
    assert signed_diag["cf_jwt"] == "valid"
    assert signed_diag["rule"] == "trusted_networks+cloudflare"


def test_loopback_still_works_without_a_jwt(server, monkeypatch):
    _use_shipped(server, monkeypatch)
    assert TestClient(server.app, client=("127.0.0.1", 50000)).get(PROTECTED).status_code == 200


# ---------------------------------------------------------------------------
# تحذير الإقلاع
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _fresh_warning_cache(monkeypatch):
    monkeypatch.setattr(security, "_WARNED_TRUST_MODE", set())


def test_header_only_warning_names_the_internal_networks(server, monkeypatch, caplog):
    monkeypatch.setattr(server.engine, "config", _config_for(team_domain=""), raising=False)
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary["header_only_networks"] == ["10.0.0.0/8", "172.16.0.0/12"]
    assert summary["audience_unchecked"] is False
    message = " ".join(record.message for record in caplog.records)
    assert "header_only" in message
    assert "10.0.0.0/8" in message and "172.16.0.0/12" in message
    assert "team_domain" in message  # و كيفاش يتصلّح


def test_no_header_only_warning_once_the_team_domain_is_set(server, monkeypatch, caplog):
    monkeypatch.setattr(
        server.engine,
        "config",
        _config_for(team_domain="tn.cloudflareaccess.com", audience=["aud-tag"]),
        raising=False,
    )
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary == {"header_only_networks": [], "audience_unchecked": False}
    assert not [r for r in caplog.records if "header_only" in r.message]


def test_loopback_only_networks_are_not_header_only(server, monkeypatch, caplog):
    monkeypatch.setattr(
        server.engine,
        "config",
        {
            "security": {
                "trusted_networks": ["127.0.0.1/8", "::1"],
                "cloudflare_access": {"team_domain": "", "audience": []},
            }
        },
        raising=False,
    )
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary["header_only_networks"] == []
    assert not caplog.records


def test_invalid_cidr_entries_do_not_raise_a_header_only_warning(server, monkeypatch, caplog):
    """مدخل غالط ما يعطيش ثقة، فما يستحقش تحذير header_only (عندو تحذير آخر)."""
    monkeypatch.setattr(
        server.engine,
        "config",
        {
            "security": {
                "trusted_networks": ["127.0.0.1/8", "::1", "10.0.0.0/33"],
                "cloudflare_access": {"team_domain": "", "audience": []},
            }
        },
        raising=False,
    )
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary["header_only_networks"] == []
    assert not caplog.records


def test_header_only_warning_is_logged_once_per_configuration(server, monkeypatch, caplog):
    monkeypatch.setattr(server.engine, "config", _config_for(team_domain=""), raising=False)
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        security.warn_trust_mode(server.engine)
        security.warn_trust_mode(server.engine)
        security.warn_trust_mode(server.engine)
    mentions = [r for r in caplog.records if "header_only" in r.message]
    assert len(mentions) == 1


def test_missing_audience_is_reported_and_warned(server, monkeypatch, caplog):
    monkeypatch.setattr(
        server.engine,
        "config",
        _config_for(team_domain="tn.cloudflareaccess.com"),
        raising=False,
    )
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary["audience_unchecked"] is True
    message = " ".join(record.message for record in caplog.records)
    assert "audience" in message and "aud" in message


def test_audience_set_clears_the_warning(server, monkeypatch, caplog):
    monkeypatch.setattr(
        server.engine,
        "config",
        _config_for(team_domain="tn.cloudflareaccess.com", audience=["aud-tag"]),
        raising=False,
    )
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary == {"header_only_networks": [], "audience_unchecked": False}
    assert not caplog.records
