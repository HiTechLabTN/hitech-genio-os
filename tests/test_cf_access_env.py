"""team_domain / audience: من `config.json` و من الـ env — و الـ env يغلب.

الـ env هو مسار النشر على TN (`EnvironmentFile=-/etc/genio-os/genio.env` في
`deployment/genio-os.service`)، فـ ما يكفيش يتقرا في `security.cloudflare_access`
برك: القيمة لازم تتستعمل فعلاً في التحقّق، و `warn_trust_mode` ما تعاودش تحذّر
كي الـ env يعمّر الناقص. و كي الـ env يغطّي `team_domain`، الوضع `header_only`
لازم يسكت — كان ما سكتش، المشغّل يشوف تحذير على إعداد سليم و يتعوّد يتجاهلو.

الـ JWT و الـ JWKS جايين من `conftest` (تعريف واحد لكل الملفات الأمنية)؛ هنا
غير الثوابت متاع هالملف. كل تست يمرّي الـ env بـ `monkeypatch.setenv`
(conftest ينقّي هالمتغيّرات قبل المجموعة، و monkeypatch يرجّعها بعد كل تست).
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path

import pytest

from conftest import api_client, jwks_for, jwt_token, reset_jwks_cache
from core import security

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
CONFIG_TEAM = SHIPPED["security"]["cloudflare_access"]["team_domain"]
ENV_TEAM = "env-team.cloudflareaccess.com"
ENV_AUD = "env-aud-tag"
KID = "env-kid"
PROTECTED = "/api/i18n/fr"
TUNNEL_PEER = "172.17.0.2"


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """بلا cache قديم، و بلا تحذيرات محفوظة من تست آخر."""
    reset_jwks_cache()
    monkeypatch.setattr(security, "_WARNED_TRUST_MODE", set())
    yield
    reset_jwks_cache()


def _config(server, monkeypatch, **cf_access) -> dict:
    """كونفيغ الاختبار: `cloudflare_access` صريح، بلا كتابة على `config.json`."""
    config = copy.deepcopy(server.engine.config)
    config["security"] = {
        **config["security"],
        "trusted_networks": ["127.0.0.1/8", "::1", "10.0.0.0/8", "172.16.0.0/12"],
        "cloudflare_access": {
            "team_domain": cf_access.get("team_domain", ""),
            "audience": list(cf_access.get("audience", ())),
            "jwks_url": "",
        },
    }
    monkeypatch.setattr(server.engine, "config", config, raising=False)
    return config


# ---------------------------------------------------------------------------
# قراءة القيم: الـ env يغلب الـ config
# ---------------------------------------------------------------------------
def test_env_team_domain_overrides_the_config(server, monkeypatch):
    """`team_domain` فارغ في الكونفيغ + env معمّر ⇒ الـ env هو النافذ."""
    engine_config = _config(server, monkeypatch, team_domain="")
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", ENV_TEAM)

    assert security.cloudflare_access(server.engine)["team_domain"] == ENV_TEAM
    # الـ config ما تبدّلش في الذاكرة
    assert engine_config["security"]["cloudflare_access"]["team_domain"] == ""


def test_env_team_domain_wins_over_a_configured_one(server, monkeypatch):
    _config(server, monkeypatch, team_domain="config-team.cloudflareaccess.com", audience=["c"])
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", ENV_TEAM)
    assert security.cloudflare_access(server.engine)["team_domain"] == ENV_TEAM


def test_env_audience_replaces_the_configured_list(server, monkeypatch):
    """الـ env يبدّل، ماشي يزيد: قائمة الـ config ما تبقاش نافذة."""
    _config(server, monkeypatch, team_domain=CONFIG_TEAM, audience=["config-aud"])
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", ENV_AUD)

    assert security.cloudflare_access(server.engine)["audience"] == [ENV_AUD]


def test_env_audience_accepts_a_comma_separated_list(server, monkeypatch):
    _config(server, monkeypatch, team_domain=CONFIG_TEAM)
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", " app-one , app-two ,, app-three ")
    assert security.cloudflare_access(server.engine)["audience"] == [
        "app-one",
        "app-two",
        "app-three",
    ]


def test_env_audience_is_not_written_into_config_json(server, monkeypatch):
    """بلا قيمة مكتوبة: الـ env ما يلمسش الكونفيغ، لا في الذاكرة لا على القرص."""
    _config(server, monkeypatch, team_domain=CONFIG_TEAM, audience=[])
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", ENV_AUD)

    security.cloudflare_access(server.engine)
    assert server.engine.config["security"]["cloudflare_access"]["audience"] == []
    assert json.loads((ROOT / "config.json").read_text(encoding="utf-8"))[
        "security"
    ]["cloudflare_access"]["audience"] == []


def test_empty_env_values_fall_back_to_the_config(server, monkeypatch):
    """`Environment=GENIO_CF_ACCESS_TEAM_DOMAIN=` فارغة ما تعطّلش التحقّق."""
    _config(server, monkeypatch, team_domain=CONFIG_TEAM, audience=["config-aud"])
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", "")
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", "")

    conf = security.cloudflare_access(server.engine)
    assert conf["team_domain"] == CONFIG_TEAM
    assert conf["audience"] == ["config-aud"]


# ---------------------------------------------------------------------------
# التحذير: الـ env يسكّت الناقص، و التحذير باقي كي الزوز فارغين
# ---------------------------------------------------------------------------
def test_env_audience_silences_the_empty_audience_warning(server, monkeypatch, caplog):
    _config(server, monkeypatch, team_domain=CONFIG_TEAM, audience=[])
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", ENV_AUD)

    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary["header_only_networks"] == []
    assert summary["config_errors"] == []
    assert not caplog.records


def test_env_team_domain_silences_the_header_only_warning(server, monkeypatch, caplog):
    _config(server, monkeypatch, team_domain="", audience=[])
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", ENV_TEAM)
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", ENV_AUD)

    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary["header_only_networks"] == []
    assert summary["config_errors"] == []
    assert not caplog.records


def test_without_env_the_header_only_warning_still_fires(server, monkeypatch, caplog):
    """التحذير ما راحش: بلا env و بلا team_domain، `header_only` يتحذّر.

    تحذير الـ `audience` عندو تست متاعو في `test_shipped_cloudflare_config.py`
    (`test_missing_audience_is_reported_and_warned`) — ما نعاودوهش هنا.
    """
    _config(server, monkeypatch, team_domain="", audience=[])
    monkeypatch.delenv("GENIO_CF_ACCESS_TEAM_DOMAIN", raising=False)
    monkeypatch.delenv("GENIO_CF_ACCESS_AUD", raising=False)

    with caplog.at_level(logging.WARNING, logger="genio.security"):
        summary = security.warn_trust_mode(server.engine)

    assert summary["header_only_networks"] == ["10.0.0.0/8", "172.16.0.0/12"]
    assert summary["audience_unchecked"] is False  # team_domain فارغ: ما فمّاش توقيع
    assert any("header_only" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# الاستعمال: الـ env يوصل للبوّابة، ماشي غير للعرض
# ---------------------------------------------------------------------------
def test_env_team_domain_turns_on_verification_for_the_tunnel(server, monkeypatch, signing_key):
    """كونفيغ `header_only` + env ⇒ هيدرات وحدها ما عادش تكفي من الـ tunnel."""
    _config(server, monkeypatch, team_domain="", audience=[])
    monkeypatch.setenv("GENIO_CF_ACCESS_TEAM_DOMAIN", ENV_TEAM)
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", ENV_AUD)
    monkeypatch.setattr(security, "_jwks", lambda url: jwks_for(signing_key.public_key(), KID))
    token = jwt_token(signing_key, team=ENV_TEAM, audience=[ENV_AUD], kid=KID)
    client = api_client(server, TUNNEL_PEER)

    headers_only = client.get(PROTECTED, headers={"CF-Connecting-IP": "41.226.10.7"})
    assert headers_only.status_code == 403, headers_only.text
    assert "missing" in headers_only.json()["error"]

    assert client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": token}).status_code == 200

    # القيم النافذة في الـ diag هي متاع الـ env، ماشي متاع الكونفيغ
    diag = client.get("/api/diag", headers={"Cf-Access-Jwt-Assertion": token}).json()
    assert diag["cf_access"]["team_domain"] == ENV_TEAM
    assert diag["cf_access"]["audience"] == [ENV_AUD]


def test_env_audience_is_enforced_on_the_tunnel(server, monkeypatch, signing_key):
    """الـ audience من الـ env يتفحّص فعلاً: `aud` آخر ⇒ 403 `bad_audience`."""
    _config(server, monkeypatch, team_domain=CONFIG_TEAM, audience=[])
    monkeypatch.setenv("GENIO_CF_ACCESS_AUD", ENV_AUD)
    monkeypatch.setattr(
        security, "_jwks", lambda url, **_kwargs: jwks_for(signing_key.public_key(), KID)
    )
    client = api_client(server, TUNNEL_PEER)

    good = jwt_token(signing_key, team=CONFIG_TEAM, audience=[ENV_AUD], kid=KID)
    assert client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": good}).status_code == 200

    other = jwt_token(signing_key, team=CONFIG_TEAM, audience=["another-app"], kid=KID)
    denied = client.get(PROTECTED, headers={"Cf-Access-Jwt-Assertion": other})
    assert denied.status_code == 403, denied.text
    assert "bad_audience" in denied.json()["error"]


# ---------------------------------------------------------------------------
# النشر: الـ env لازم يوصل للخدمة عبر EnvironmentFile
# ---------------------------------------------------------------------------
def test_the_unit_file_loads_the_cf_access_env_file():
    """`deployment/genio-os.service` يقرا `/etc/genio-os/genio.env`.

    بلا هالسطر، `GENIO_CF_ACCESS_AUD` (و أي إعداد في الملف المحمي) ما يوصلش
    للعملية، و التحقّق يرجع للـ `config.json` بلا ما يبان شي في الشجرة.
    """
    unit = (ROOT / "deployment" / "genio-os.service").read_text(encoding="utf-8")
    directives = [
        line.strip()
        for line in unit.splitlines()
        if line.strip().startswith("EnvironmentFile=")
    ]
    assert directives, "genio-os.service بلا EnvironmentFile: genio.env ما يتقراش"
    paths = [directive.split("=", 1)[1].strip().lstrip("-") for directive in directives]
    assert "/etc/genio-os/genio.env" in paths, paths
