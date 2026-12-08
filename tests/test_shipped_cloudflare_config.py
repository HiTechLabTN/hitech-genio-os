"""الإعداد المشحون: تحقّق Cf-Access مفعّل، و تحذير كي الثقة تبقى header_only.

`config.json` المشحون فيه `team_domain` (hitechtn.cloudflareaccess.com) ⇒
طلب من الـ tunnel بلا `Cf-Access-Jwt-Assertion` صالح = 403، حتى كان الـ peer
داخل `security.trusted_networks`.

الـ `audience` ماشي في الريبو (قيمة متاع التطبيق، تختلف من نشر لآخر):
تمشي في `genio.env` (600) عبر `GENIO_CF_ACCESS_AUD`. بلاها التحقّق ناقص و
البوّابة ترفض (`config_invalid`) — ما نخلّيوش «توقيع بلا فحص aud» يعدّي.
و `warn_trust_mode` تكتب سطر واحد: تحذير كي الثقة ترجع header_only
(team_domain فارغ)، ولا خطأ كي الإعداد ناقص.
"""

from __future__ import annotations

import json
import os
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from conftest import jwks_for, jwt_token, reset_jwks_cache
from core import security

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
CF = SHIPPED["security"]["cloudflare_access"]
TEAM = CF["team_domain"]
PROTECTED = "/api/i18n/fr"
TUNNEL_PEER = "172.17.0.2"
KID = "shipped-kid"
# AUD متاع التطبيق: في النشر يمشي في genio.env (600)، ماشي في الريبو
SHIPPED_AUD = "shipped-aud-tag"
DEFAULT_NETWORKS = ("127.0.0.1/8", "::1", "10.0.0.0/8", "172.16.0.0/12")


def _token(key) -> str:
    """توكن صالح متاع الإعداد المشحون: نفس `aud` المنشور في genio.env."""
    return jwt_token(key, team=TEAM, audience=[SHIPPED_AUD], kid=KID)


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
    # نفس اللي يدير النشر: AUD من genio.env — الريبو ما فيهش قيمة التطبيق
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", SHIPPED_AUD)
    reset_jwks_cache()


# ---------------------------------------------------------------------------
# الإعداد المشحون
# ---------------------------------------------------------------------------
def test_the_shipped_config_turns_on_signature_verification():
    conf = security.cloudflare_access(_engine(SHIPPED))
    assert TEAM, "config.json لازم يكون فيه team_domain — بلاه الثقة مازالت header_only"
    # الفريق الحقيقي متاع hitech.tn: `hitech.cloudflareaccess.com` كانت غلطة
    # كتابة قديمة (الـ JWKS متاعها كان يرد 404)، والآن `config.json` فيه
    # `hitechtn.cloudflareaccess.com`.
    assert TEAM == "hitechtn.cloudflareaccess.com", TEAM
    assert conf["jwks_url"] == f"https://{TEAM}/cdn-cgi/access/certs"
    # ما فمّاش شبكة تتوكّل على هيدرات بلا توقيع
    assert security.header_only_networks(_engine(SHIPPED)) == []
    # الـ AUD ماشي في الريبو: بلا genio.env، التحقّق ناقص و يرفض (ماشي يعدّي)
    assert conf["configured"] is False
    assert any("audience" in error for error in conf["errors"]), conf["errors"]


def test_the_tunnel_needs_a_signed_jwt_with_the_shipped_config(server, monkeypatch, signing_key):
    _use_shipped(server, monkeypatch)
    monkeypatch.setattr(
        security, "_jwks", lambda url, **_kwargs: jwks_for(signing_key.public_key(), KID)
    )
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))

    # هيدرات Cloudflare وحدها ما عادش تكفي
    header_only = client.get(PROTECTED, headers={"CF-Connecting-IP": "41.226.10.7"})
    assert header_only.status_code == 403, header_only.text
    assert "missing" in header_only.json()["error"]
    diag = client.get("/api/diag", headers={"CF-Connecting-IP": "41.226.10.7"}).json()
    assert diag["cf_access_configured"] is True
    assert diag["cf_jwt"] == "missing"

    # JWT موقّع من نفس الـ team: يعدّي من نفس الـ peer
    signed = client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": _token(signing_key)})
    assert signed.status_code == 200, signed.text
    signed_diag = client.get("/api/diag", headers={"Cf-Access-Jwt-Assertion": _token(signing_key)}).json()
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

    assert summary["header_only_networks"] == []
    assert summary["config_errors"] == []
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


def test_requests_do_not_repeat_the_header_only_warning(
    server, monkeypatch, caplog, legacy_header_trust
):
    """الوضع header_only: سطر واحد في السجل، ماشي سطر لكل طلب.

    3 طلبات حقيقية من الـ tunnel + إعادة فحص الإعداد بعد كل طلب: التحذير
    يبقى سطر واحد. التحذير الصامت ولا المتكرر في كل طلب يخلّي العطب يتخبّى.
    """
    headers = {"CF-Connecting-IP": "41.226.10.7", "CF-Ray": "8a1b2c3d4e5f-TUN"}
    client = TestClient(server.app, client=(TUNNEL_PEER, 50000))

    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)
        for _ in range(3):
            assert client.get(PROTECTED, headers=headers).status_code == 200
            security.warn_trust_mode(server.engine)

    mentions = [r.getMessage() for r in caplog.records if "header_only" in r.getMessage()]
    assert summary["header_only_networks"], "التست لازم يمشي في وضع header_only"
    assert len(mentions) == 1, mentions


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
    assert "GENIO_CF_ACCESS_AUD" in message  # اسم المتغيّر اللي يعمّر الناقص
    # الإعداد الناقص ما يسدّش الباب على المشغّل المحلي، و الرسالة تقولها
    assert "loopback" in message


def test_the_header_only_warning_is_a_warn_level_structured_record(server, monkeypatch, caplog):
    """التحذير منظّم (`code`/`level`/`networks`) و مستواه WARNING، ماشي سطر ضايع."""
    monkeypatch.setattr(server.engine, "config", _config_for(team_domain=""), raising=False)
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    warning = summary["warnings"][0]
    assert warning["code"] == "header_only"
    assert warning["level"] == "warning"
    assert warning["networks"] == ["10.0.0.0/8", "172.16.0.0/12"]
    records = [r for r in caplog.records if "header_only" in r.getMessage()]
    assert [r.levelno for r in records] == [logging.WARNING]


def test_diag_carries_the_warning_in_header_only_mode_only(server, monkeypatch):
    """نفس التحذير في `/api/diag` في وضع header_only، و لا حاجة فيه كي JWT متحقّق."""
    client = TestClient(server.app, client=("127.0.0.1", 50000))

    monkeypatch.setattr(server.engine, "config", _config_for(team_domain=""), raising=False)
    header_only = client.get("/api/diag").json()
    assert header_only["trust_mode"] == "header_only"
    assert [w["code"] for w in header_only["trust_warnings"]] == ["header_only"]
    assert header_only["trust_warnings"][0]["networks"] == header_only["header_only_networks"]

    monkeypatch.setattr(
        server.engine,
        "config",
        _config_for(team_domain="tn.cloudflareaccess.com", audience=["aud-tag"]),
        raising=False,
    )
    verified = client.get("/api/diag").json()
    assert verified["trust_mode"] == "jwt"
    assert verified["trust_warnings"] == []
    assert verified["header_only_networks"] == []


def test_audience_set_clears_the_warning(server, monkeypatch, caplog):
    monkeypatch.setattr(
        server.engine,
        "config",
        _config_for(team_domain="tn.cloudflareaccess.com", audience=["aud-tag"]),
        raising=False,
    )
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary["header_only_networks"] == []
    assert summary["config_errors"] == []
    assert not caplog.records



# ---------------------------------------------------------------------------
# Divergence guard: الإعداد المشحون لازم يطابق ما يشتغل فعّالًا في النشر
# ---------------------------------------------------------------------------
def test_the_shipped_team_domain_matches_the_production_environment():
    """config.jsonteam_domain لازم يطابق ما يشتغل فعّالًا في النشر
    (GENIO_CF_ACCESS_TEAM_DOMAIN في ملف genio.env 600)، كي لا يعاد
    نفس الغلطة — config.json فيه hitech.cloudflareaccess.com بينما
    القيمة الفعلية للنشر هي hitechtn.cloudflareaccess.com.

    هذا الاختبار يمنع أي تعديل على config.json ما يطابق ملف
    الإعداد الفعلي (genio.env.template)، حتى لو الاختبارات الأخرى تمر.
    """
    shipped_team = TEAM
    assert shipped_team, "config.json يجب أن يكون فيه team_domain"

    genio_env = ROOT / "genio.env"  # الملف الفعلي الذي يقراها الخدمة (600)
    if not genio_env.exists():
        # genio.env ما يجيش في الريبو (600، فيه AUD الحقيقي): الحارس يخدم
        # غير على السيرفر المنشور، و في checkout عادي ما فمّاش ما يتقارن.
        pytest.skip("genio.env is deployment-only (600): divergence guard not verifiable here")
    live_team = None
    for line in genio_env.read_text(encoding="utf-8").splitlines():
        if line.startswith("GENIO_CF_ACCESS_TEAM_DOMAIN="):
            candidate = line.split("=", 1)[1].strip()
            if candidate:
                live_team = candidate
                break

    assert live_team, (
        "لا يمكن التحقق: genio.env.template لا يحتوي على "
        "GENIO_CF_ACCESS_TEAM_DOMAIN معرّى. السطر يجب أن يكون: "
        "GENIO_CF_ACCESS_TEAM_DOMAIN=hitechtn.cloudflareaccess.com"
    )

    assert shipped_team == live_team, (
        f"config.json team_domain={shipped_team!r} لا يطابق "
        f"GENIO_CF_ACCESS_TEAM_DOMAIN={live_team!r} الذي في "
        f"genio.env.template (القيمة الفعلية للنشر)."
    )
