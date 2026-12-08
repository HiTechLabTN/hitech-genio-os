"""الوصول عبر الدومين: البروكسي المحلي لازم يتعامل كـ loopback، أما غيره لا.

السيناريو الحقيقي (go.hitech.tn): Cloudflare → tunnel/nginx/docker → uvicorn،
فالـ peer ماشي 127.0.0.1، و المنصّة كانت ترد 403 و الواجهة
تبقى على شاشة الدخول بلا كاتالوغ.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import api_client
from core import security

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _header_only_trust(legacy_header_trust):
    """هالملف يختبر قاعدة الشبكة + الهيدرات في الوضع header_only."""
    return legacy_header_trust


def test_config_ships_with_no_trusted_proxies():
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    assert config["security"].get("trusted_proxies") == []


def test_config_ships_with_loopback_and_the_tunnel_networks():
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    assert config["security"]["trusted_networks"] == [
        "127.0.0.1/8",
        "::1",
        "10.0.0.0/8",
        "172.16.0.0/12",
    ]


def test_default_networks_apply_when_config_is_silent(server, monkeypatch):
    monkeypatch.setattr(server.engine, "config", {"security": {}}, raising=False)
    monkeypatch.delenv("GENIO_TRUSTED_NETWORKS", raising=False)
    assert security.trusted_networks(server.engine) == list(security.DEFAULT_TRUSTED_NETWORKS)


def test_unknown_peer_is_rejected_with_an_actionable_message(server):
    client = api_client(server, "203.0.113.5")
    response = client.get("/api/i18n/fr")
    assert response.status_code == 403
    error = response.json()["error"]
    assert "203.0.113.5" in error
    assert "trusted_proxies" in error or "GENIO_TRUSTED_PROXIES" in error


def test_proxy_cidr_is_allowed_when_configured(server, monkeypatch):
    monkeypatch.setenv("GENIO_TRUSTED_PROXIES", "172.17.0.0/16")
    client = api_client(server, "172.17.0.2")
    response = client.get("/api/i18n/fr")
    assert response.status_code == 200
    assert response.json()["dir"] == "ltr"


def test_cidr_does_not_widen_to_other_networks(server, monkeypatch):
    monkeypatch.setenv("GENIO_TRUSTED_PROXIES", "172.17.0.0/16")
    outsider = api_client(server, "203.0.113.5")
    assert outsider.get("/api/i18n/fr").status_code == 403


def test_ipv6_default_loopback_still_works(server):
    client = api_client(server, "::1")
    assert client.get("/api/i18n/ar-TN").status_code == 200


def test_loopback_is_always_trusted(server):
    client = api_client(server, "127.0.0.1")
    assert client.get("/api/i18n/en").status_code == 200


def test_tunnel_peer_from_10_x_with_access_jwt_is_allowed(server):
    """Cf-Access-Jwt-Assertion كافي كأثر (بلا ما نعرفو الـ CIDR بالضبط)."""
    client = api_client(server, "10.0.0.5")
    response = client.get(
        "/api/i18n/ar-TN", headers={"Cf-Access-Jwt-Assertion": "eyJhbGciOi.test.token"}
    )
    assert response.status_code == 200
    assert response.json()["dir"] == "rtl"


@pytest.mark.parametrize("peer", ["172.16.0.2", "172.31.255.254", "10.0.0.5", "10.255.1.2"])
def test_trusted_network_peer_with_cloudflare_headers_is_allowed(server, peer):
    """الشبكات الافتراضية (10/8، 172.16/12) + هيدر CF ⇒ يعدّي."""
    response = api_client(server, peer).get("/api/i18n/fr", headers={"CF-Connecting-IP": "41.226.10.7"})
    assert response.status_code == 200, peer


@pytest.mark.parametrize("peer", ["192.168.0.113", "100.64.1.2", "169.254.1.1", "fd00::1", "fe80::1"])
def test_networks_outside_the_default_list_stay_blocked(server, peer):
    """ما عادش فمّا trust ضمني: الشبكة لازم تكون مصرّح بيها في الإعدادات."""
    response = api_client(server, peer).get("/api/i18n/fr", headers={"CF-Connecting-IP": "41.226.10.7"})
    assert response.status_code == 403, peer


def test_trusted_networks_come_from_the_config_not_from_the_code(server, monkeypatch):
    """القائمة تتقرا من config.json: نبدّلوها، و الثقة تتبعها في الزوز الاتجاهات."""
    monkeypatch.delenv("GENIO_TRUSTED_NETWORKS", raising=False)
    monkeypatch.setattr(
        server.engine,
        "config",
        {"security": {"trusted_networks": ["127.0.0.1/8", "::1", "192.168.5.0/24"]}},
        raising=False,
    )
    headers = {"CF-Connecting-IP": "41.226.10.7"}

    # شبكة من الإعدادات ⇒ مقبولة
    assert api_client(server, "192.168.5.9").get("/api/i18n/fr", headers=headers).status_code == 200
    # 172.17.0.2 كان في الافتراضي، أما الإعدادات ما فيهاش ⇒ مرفوض
    assert api_client(server, "172.17.0.2").get("/api/i18n/fr", headers=headers).status_code == 403


def test_trusted_networks_are_configurable(server, monkeypatch):
    monkeypatch.setenv(
        "GENIO_TRUSTED_NETWORKS", "127.0.0.1/8,::1,10.0.0.0/8,172.16.0.0/12,192.168.5.0/24"
    )
    response = api_client(server, "192.168.5.9").get(
        "/api/i18n/fr", headers={"CF-Connecting-IP": "41.226.10.7"}
    )
    assert response.status_code == 200


def test_forwarded_for_alone_is_not_cloudflare_evidence(server):
    client = api_client(server, "172.17.0.2")
    response = client.get("/api/i18n/fr", headers={"X-Forwarded-For": "41.226.10.7"})
    assert response.status_code == 403


def test_internet_peer_with_forged_cloudflare_headers_is_blocked(server):
    """طلب من الإنترنت ما يولي موثوق حتى لو زيّد هيدرات CF."""
    client = api_client(server, "203.0.113.5")
    response = client.get(
        "/api/i18n/fr",
        headers={"CF-Connecting-IP": "127.0.0.1", "CF-Ray": "85abc", "Cf-Access-Jwt-Assertion": "x"},
    )
    assert response.status_code == 403
    assert "203.0.113.5" in response.json()["error"]


def test_diag_shows_the_rule_that_let_the_peer_in(server):
    """دياغنوستيك: نفس الـ peer، و أي قاعدة حلّت الثقة، و IP اللي تتشدّ."""
    response = api_client(server, "172.17.0.2").get(
        "/api/diag", headers={"CF-Connecting-IP": "41.226.10.7"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["rule"] == "trusted_networks+cloudflare"
    assert body["peer"] == "172.17.0.2"
    assert body["client_ip"] == "41.226.10.7"
    assert body["trusted"] is True


@pytest.mark.parametrize(
    "peer, env, expected",
    [("127.0.0.1", None, "loopback"), ("172.30.5.4", "172.30.0.0/16", "trusted_proxies")],
)
def test_diag_names_loopback_and_configured_proxy_cidrs(server, monkeypatch, peer, env, expected):
    if env:
        monkeypatch.setenv("GENIO_TRUSTED_PROXIES", env)
    assert api_client(server, peer).get("/api/diag").json()["rule"] == expected


def test_diag_answers_a_blocked_peer_without_leaking_the_networks(server):
    """الـ peer المبلوكّي يشوف السبب (200) بدل 403 — أما بلا قائمة الشبكات."""
    response = api_client(server, "203.0.113.5").get(
        "/api/diag", headers={"CF-Connecting-IP": "127.0.0.1"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["rule"] == "blocked"
    assert body["trusted"] is False
    assert body["peer"] == "203.0.113.5" and body["client_ip"] == "203.0.113.5"
    assert "trusted_networks" not in body
    # نفس الحساسية: قائمة CIDR ما تتسرّبش لـ peer مبلوكّي، أما الحكم البولياني يتعرض
    assert "header_only_networks" not in body
    assert "audience_unchecked" in body


def test_matches_handles_plain_ips_and_garbage():
    assert security._matches("172.17.0.2", ["172.17.0.0/16"]) is True
    assert security._matches("10.1.2.3", ["172.17.0.0/16"]) is False
    assert security._matches("10.1.2.3", ["10.1.2.3"]) is True
    assert security._matches("not-an-ip", ["10.0.0.0/8"]) is False
    assert security._matches("10.1.2.3", ["garbage", "10.0.0.0/8"]) is True


def test_env_wins_over_config(server, monkeypatch):
    monkeypatch.setattr(server.engine, "config", {"security": {"trusted_proxies": ["10.0.0.0/8"]}}, raising=False)
    assert security.trusted_proxies(server.engine) == ["10.0.0.0/8"]
    monkeypatch.setenv("GENIO_TRUSTED_PROXIES", "172.17.0.0/16, 192.168.0.0/16")
    assert security.trusted_proxies(server.engine) == ["172.17.0.0/16", "192.168.0.0/16"]
