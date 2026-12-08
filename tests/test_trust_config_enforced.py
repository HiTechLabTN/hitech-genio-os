"""إعداد الثقة من الكونفيغ/الـ env يوصل للتحقّق — و الإعداد الناقص يرفض.

النصف الثاني من #1: `team_domain` / `audience` ماشي غير محفوظين في
`config.json` — يتقراو (الـ env يغلب)، يتحقّقو وقت القراءة
(`security.cloudflare_access`)، و يمشيو فعلاً لـ PyJWT (`iss` + `aud`).

- قيمة صحيحة ⇒ الطلب يعدّي (200) و `/api/diag` يعرض نفس القيم النافذة.
- `aud` غالط ولا `iss` متاع team آخر ⇒ 403 (`bad_audience` / `bad_issuer`).
- إعداد ناقص (`team_domain` بلا `audience`) ولا placeholder ⇒ `config_invalid`
  ⇒ 403 برسالة فيها اسم المتغيّر اللي يعمّرو، ماشي «توقيع بلا فحص aud»
  يعدّي بالسكات.

و الإقلاع: `_log_trust_posture` (نفس المسار متاع import في `web/server.py`)
يكتب تحذير `header_only` مرّة وحدة، و يسكت كي الثقة متحقّقة.
"""

from __future__ import annotations

import copy
import logging

import pytest

from conftest import api_client, jwks_for, jwt_token, reset_jwks_cache
from core import security

TEAM = "enforced.cloudflareaccess.com"
AUD = "enforced-aud-tag"
KID = "enforced-kid"
PROTECTED = "/api/i18n/fr"
TUNNEL_PEER = "172.17.0.2"
NETWORKS = ["127.0.0.1/8", "::1", "10.0.0.0/8", "172.16.0.0/12"]


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """بلا JWKS محفوظ، و بلا تحذير مسجّل من تست آخر."""
    reset_jwks_cache()
    monkeypatch.setattr(security, "_WARNED_TRUST_MODE", set())


def _config(server, monkeypatch, team_domain: str, audience) -> None:
    """كونفيغ الاختبار: `cloudflare_access` صريح، بلا كتابة على `config.json`."""
    config = copy.deepcopy(server.engine.config)
    config["security"] = {
        **config["security"],
        "trusted_networks": list(NETWORKS),
        "cloudflare_access": {
            "team_domain": team_domain,
            "audience": list(audience),
            "jwks_url": "",
        },
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)


@pytest.fixture()
def jwks(monkeypatch, signing_key):
    """الـ JWKS متاعنا: بلا شبكة، و نفس المفتاح لكل التستات."""
    monkeypatch.setattr(
        security, "_jwks", lambda url, **_kwargs: jwks_for(signing_key.public_key(), KID)
    )
    return signing_key


# ---------------------------------------------------------------------------
# (a) القيم توصل للتحقّق: صحيحة ⇒ 200، غالطة ⇒ 403
# ---------------------------------------------------------------------------
def test_the_team_domain_and_audience_come_from_the_environment(server, monkeypatch, jwks):
    """كونفيغ فارغ + `GENIO_CF_ACCESS_*` ⇒ الـ env هو النافذ، في العرض و في التحقّق."""
    _config(server, monkeypatch, team_domain="", audience=[])
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", AUD)

    conf = security.cloudflare_access(server.engine)
    assert conf["team_domain"] == TEAM
    assert conf["audience"] == [AUD]
    assert conf["errors"] == []
    assert conf["configured"] is True

    token = jwt_token(jwks, team=TEAM, audience=[AUD], kid=KID)
    client = api_client(server, TUNNEL_PEER)
    assert client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": token}).status_code == 200
    diag = client.get("/api/diag", headers={"Cf-Access-Jwt-Assertion": token}).json()
    assert diag["cf_jwt"] == "valid"
    assert diag["cf_access"]["team_domain"] == TEAM
    assert diag["cf_access"]["audience"] == [AUD]
    assert diag["config_errors"] == []


def test_the_configured_team_and_audience_are_enforced(server, monkeypatch, jwks):
    """القيم من `config.json`: `aud` و `iss` مطابقين ⇒ 200، team آخر ⇒ 403."""
    _config(server, monkeypatch, team_domain=TEAM, audience=[AUD])
    client = api_client(server, TUNNEL_PEER)

    good = jwt_token(jwks, team=TEAM, audience=[AUD], kid=KID)
    assert client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": good}).status_code == 200

    other_issuer = jwt_token(jwks, team="other.cloudflareaccess.com", audience=[AUD], kid=KID)
    denied = client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": other_issuer})
    assert denied.status_code == 403, denied.text
    diag = client.get("/api/diag", headers={"Cf-Access-Jwt-Assertion": other_issuer}).json()
    assert diag["cf_jwt"] == "bad_issuer"


def test_a_mismatched_audience_is_refused(server, monkeypatch, jwks):
    _config(server, monkeypatch, team_domain=TEAM, audience=[AUD])
    token = jwt_token(jwks, team=TEAM, audience=["another-app"], kid=KID)

    denied = api_client(server, TUNNEL_PEER).get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": token}
    )
    assert denied.status_code == 403, denied.text
    assert "bad_audience" in denied.json()["error"]


# ---------------------------------------------------------------------------
# (a) الإعداد الناقص/الغالط: رفض مفهوم، ماشي عدّان
# ---------------------------------------------------------------------------
def test_a_wrong_audience_error_names_the_audience_setting(server, monkeypatch, jwks):
    """توكن موقّع صحيح أما `aud` غالط: 403 تقول `cloudflare_access.audience`."""
    _config(server, monkeypatch, team_domain=TEAM, audience=[AUD])
    token = jwt_token(jwks, team=TEAM, audience=["another-app"], kid=KID)

    denied = api_client(server, TUNNEL_PEER).get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": token}
    )
    assert denied.status_code == 403, denied.text
    message = denied.json()["error"]
    assert "bad_audience" in message
    # السبب و الإعداد المسؤول، ماشي «عنوان غير موثوق»
    assert "cloudflare_access.audience" in message, message
    assert "does not match" in message, message


def test_a_wrong_team_domain_error_names_the_issuer_setting(server, monkeypatch, jwks):
    """توكن من team آخر: 403 تقول `cloudflare_access.team_domain` (iss)."""
    _config(server, monkeypatch, team_domain=TEAM, audience=[AUD])
    token = jwt_token(jwks, team="other.cloudflareaccess.com", audience=[AUD], kid=KID)

    denied = api_client(server, TUNNEL_PEER).get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": token}
    )
    assert denied.status_code == 403, denied.text
    message = denied.json()["error"]
    assert "bad_issuer" in message
    assert "cloudflare_access.team_domain" in message, message


def test_a_missing_audience_with_verification_on_is_refused(server, monkeypatch, jwks):
    """`team_domain` معمّر و `audience` فارغة: التحقّق ناقص ⇒ 403 + كيفاش يتصلّح."""
    _config(server, monkeypatch, team_domain=TEAM, audience=[])
    token = jwt_token(jwks, team=TEAM, audience=[AUD], kid=KID)
    client = api_client(server, TUNNEL_PEER)

    denied = client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": token})
    assert denied.status_code == 403, denied.text
    message = denied.json()["error"]
    assert "audience" in message
    assert "GENIO_CF_ACCESS_AUD" in message  # العلاج، ماشي غير «blocked»

    diag = client.get("/api/diag", headers={"Cf-Access-Jwt-Assertion": token}).json()
    assert diag["cf_jwt"] == "config_invalid"
    assert any("audience" in error for error in diag["config_errors"])
    assert diag["audience_unchecked"] is True


def test_a_placeholder_audience_is_refused(server, monkeypatch, jwks):
    """`CHANGE_ME` ماشي AUD: التحقّق ما يخدمش بها، فما يعدّيش."""
    _config(server, monkeypatch, team_domain=TEAM, audience=["CHANGE_ME"])
    conf = security.cloudflare_access(server.engine)
    assert conf["configured"] is False
    assert any("placeholder" in error for error in conf["errors"]), conf["errors"]

    token = jwt_token(jwks, team=TEAM, audience=["CHANGE_ME"], kid=KID)
    denied = api_client(server, TUNNEL_PEER).get(
        PROTECTED, headers={"Cf-Access-Jwt-Assertion": token}
    )
    assert denied.status_code == 403, denied.text


def test_a_malformed_team_domain_is_refused(server, monkeypatch):
    _config(server, monkeypatch, team_domain="not a team", audience=[AUD])
    conf = security.cloudflare_access(server.engine)
    assert conf["configured"] is False
    assert any("team_domain" in error for error in conf["errors"]), conf["errors"]

    denied = api_client(server, TUNNEL_PEER).get(
        PROTECTED, headers={"CF-Connecting-IP": "41.226.10.7"}
    )
    assert denied.status_code == 403, denied.text
    assert "team_domain" in denied.json()["error"]

    # الرفض من الإعداد نفسو، ماشي من «توكن غايب»: الحكم `config_invalid`
    diag = api_client(server, TUNNEL_PEER).get("/api/diag", headers={"CF-Connecting-IP": "41.226.10.7"}).json()
    assert diag["cf_jwt"] == "config_invalid"


def test_a_non_https_jwks_url_is_refused(server, monkeypatch):
    """JWKS ماشي https = توقيع ينجّم يتزوّر وسط الطريق."""
    _config(server, monkeypatch, team_domain=TEAM, audience=[AUD])
    config = copy.deepcopy(server.engine.config)
    config["security"]["cloudflare_access"]["jwks_url"] = f"http://{TEAM}/cdn-cgi/access/certs"
    monkeypatch.setattr(server.engine, "config", config, raising=False)

    conf = security.cloudflare_access(server.engine)
    assert any("https" in error for error in conf["errors"]), conf["errors"]


# ---------------------------------------------------------------------------
# (c) الشبكات الموثوقة: من الكونفيغ للقرار و للـ diag
# ---------------------------------------------------------------------------
def test_configured_trusted_networks_drive_the_trust_decision_and_diag(
    server, monkeypatch, jwks
):
    """`trusted_networks` من الكونفيغ: peer داخل المدى يعدّي، برّاه 403، و الـ diag يوريهم."""
    config = copy.deepcopy(server.engine.config)
    networks = ["127.0.0.1/8", "::1", "10.0.0.0/8", "198.51.100.0/24"]
    config["security"] = {
        **config["security"],
        "trusted_networks": list(networks),
        "cloudflare_access": {"team_domain": TEAM, "audience": [AUD], "jwks_url": ""},
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)
    token = jwt_token(jwks, team=TEAM, audience=[AUD], kid=KID)
    headers = {"Cf-Access-Jwt-Assertion": token}

    inside = api_client(server, "198.51.100.7").get(PROTECTED, headers=headers)
    assert inside.status_code == 200, inside.text
    diag = api_client(server, "198.51.100.7").get("/api/diag", headers=headers).json()
    assert diag["rule"] == "trusted_networks+cloudflare"
    # نفس الـ CIDR المضبوطين، ماشي قائمة مدمجة ولا وحدة فارغة
    assert diag["trusted_networks"] == networks
    assert diag["cf_access"] == {
        "team_domain": TEAM,
        "audience": [AUD],
        "jwks_url": f"https://{TEAM}/cdn-cgi/access/certs",
    }
    assert diag["cf_jwt"] == "valid"
    assert diag["trust_mode"] == "jwt"
    assert diag["trust_warnings"] == []

    # نفس التوكن الصالح، من peer برّا كل المدى المعمّر: 403 (ما فمّاش fail-open)
    outside = api_client(server, "192.0.2.9").get(PROTECTED, headers=headers)
    assert outside.status_code == 403, outside.text
    assert api_client(server, "192.0.2.9").get("/api/diag").json()["gate"] == "blocked"


def test_blank_trust_config_is_never_fail_open(server, monkeypatch):
    """كونفيغ ثقة فارغ: loopback + الشبكات المعمّرة، أما الإنترنت 403 حتى بهيدرات مزوّرة."""
    config = copy.deepcopy(server.engine.config)
    config["security"] = {
        **config["security"],
        "trusted_networks": ["127.0.0.1/8", "::1", "10.0.0.0/8"],
        "cloudflare_access": {"team_domain": "", "audience": [], "jwks_url": ""},
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)
    forged = {"CF-Connecting-IP": "41.226.10.7", "CF-Ray": "8a1b2c3d4e5f-TUN"}

    # الإنترنت: مرفوض، الهيدر وحدو ما يعطيش ثقة
    denied = api_client(server, "203.0.113.5").get(PROTECTED, headers=forged)
    assert denied.status_code == 403, denied.text

    # الـ diag (من loopback) يبيّن الوضع و التحذير
    diag = api_client(server, "127.0.0.1").get("/api/diag").json()
    assert diag["gate"] == "trust"
    assert diag["trust_mode"] == "header_only"
    assert diag["header_only_networks"] == ["10.0.0.0/8"]
    warning = diag["trust_warnings"][0]
    assert warning["code"] == "header_only"
    assert warning["level"] == "warning"
    assert warning["networks"] == ["10.0.0.0/8"]
    assert "unverified" in warning["message"]


def test_an_audience_without_a_team_domain_is_flagged(server, monkeypatch):
    """AUD معمّرة بلا team: قيمة تبدو مفعّلة أما التحقّق ميت — تتصرّح، ما تتخبّاش."""
    config = copy.deepcopy(server.engine.config)
    config["security"] = {
        **config["security"],
        "trusted_networks": list(NETWORKS),
        "cloudflare_access": {"team_domain": "", "audience": [AUD], "jwks_url": ""},
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)

    summary = security.trust_mode_summary(server.engine)
    codes = [warning["code"] for warning in summary["warnings"]]
    assert "audience_without_team" in codes, summary["warnings"]
    assert summary["mode"] == "header_only"
    assert security.cloudflare_access(server.engine)["configured"] is False

    diag = api_client(server, "127.0.0.1").get("/api/diag").json()
    assert diag["cf_access"]["audience"] == [AUD]
    assert diag["cf_access"]["team_domain"] is None  # ما فمّاش team، ماشي قيمة مخمّنة
    assert "audience_without_team" in [w["code"] for w in diag["trust_warnings"]]


def test_blank_trusted_networks_are_reported_not_silent(server, monkeypatch):
    """بلا `trusted_networks`: القائمة المدمجة تتصرّح (تحذير + diag)، ما تتخبّاش."""
    config = copy.deepcopy(server.engine.config)
    config["security"] = {
        "host": "127.0.0.1",
        "cloudflare_access": {"team_domain": "", "audience": [], "jwks_url": ""},
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)

    summary = security.trust_mode_summary(server.engine)
    codes = [warning["code"] for warning in summary["warnings"]]
    assert "trusted_networks_default" in codes, summary["warnings"]

    diag = api_client(server, "127.0.0.1").get("/api/diag").json()
    # الـ diag يعرض المجموعة النافذة فعلاً، ماشي قائمة فارغة
    assert diag["trusted_networks"] == list(security.DEFAULT_TRUSTED_NETWORKS)
    warning = next(w for w in diag["trust_warnings"] if w["code"] == "trusted_networks_default")
    assert warning["level"] == "warning"
    assert "10.0.0.0/8" in warning["message"]


# ---------------------------------------------------------------------------
# (b) الإقلاع: تحذير header_only مرّة وحدة، و سكوت كي الثقة متحقّقة
# ---------------------------------------------------------------------------
def test_startup_warns_once_when_the_trust_is_header_only(server, monkeypatch, caplog):
    _config(server, monkeypatch, team_domain="", audience=[])
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        first = server._log_trust_posture(server.engine)
        server._log_trust_posture(server.engine)
        server._log_trust_posture(server.engine)

    assert first["header_only_networks"] == ["10.0.0.0/8", "172.16.0.0/12"]
    mentions = [record for record in caplog.records if "header_only" in record.getMessage()]
    assert len(mentions) == 1, [record.getMessage() for record in caplog.records]
    # الرسالة تفهّم الخطر: هيدر يتزوّر، ماشي «وضع قديم» بلا شرح
    message = mentions[0].getMessage()
    assert "يتزوّر" in message, message
    assert "بلا توقيع" in message, message


def test_startup_is_silent_when_the_trust_is_verified(server, monkeypatch, caplog):
    """`team_domain` + `audience` صالحين: المعنى «متحقّق»، ماشي «header_only»."""
    _config(server, monkeypatch, team_domain=TEAM, audience=[AUD])
    with caplog.at_level(logging.DEBUG, logger="genio.security"):
        summary = server._log_trust_posture(server.engine)

    assert summary["header_only_networks"] == []
    assert summary["config_errors"] == []
    assert summary["audience_unchecked"] is False
    assert caplog.records == [], [record.getMessage() for record in caplog.records]


def test_startup_reports_a_missing_audience_once(server, monkeypatch, caplog):
    _config(server, monkeypatch, team_domain=TEAM, audience=[])
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        server._log_trust_posture(server.engine)
        server._log_trust_posture(server.engine)

    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1, [record.getMessage() for record in caplog.records]
    message = errors[0].getMessage()
    assert "GENIO_CF_ACCESS_AUD" in message
    # تحذير الوضع القديم ماشي هو اللي تبعث: الإعداد ناقص، ماشي header_only
    assert "trust is still header_only" not in message
