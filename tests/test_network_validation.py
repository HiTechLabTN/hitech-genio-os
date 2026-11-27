"""تحقّق من مدخلات CIDR: غلطة كتابة ما تولّيش 403 بلا سبب.

`security.invalid_networks()` تحسب المدخلات الغالطة في `trusted_proxies` و
`trusted_networks`، `warn_invalid_networks()` تكتبها في السجل وقت الإقلاع، و
`/api/diag` يعرضها (`invalid_networks`) للـ peer الموثوق برك.
"""

from __future__ import annotations

import logging

import pytest
from starlette.testclient import TestClient

from core import security

PROTECTED = "/api/i18n/fr"
LOOPBACK = "127.0.0.1"


@pytest.fixture(autouse=True)
def _header_only_trust(legacy_header_trust):
    """هالملف يختبر قاعدة الشبكة + الهيدرات في الوضع header_only."""
    return legacy_header_trust
TUNNEL = "172.17.0.2"
PUBLIC = "203.0.113.5"
CF_HEADERS = {"CF-Connecting-IP": "41.226.10.7", "CF-Ray": "8f3d2c1a9b7e6f5d-TUN"}


def _client(server, peer: str) -> TestClient:
    return TestClient(server.app, client=(peer, 50000))


def _config(server, monkeypatch, **security_block):
    config = dict(server.engine.config)
    config["security"] = {**config["security"], **security_block}
    monkeypatch.setattr(server.engine, "config", config, raising=False)
    return config


@pytest.fixture(autouse=True)
def _fresh_warning_cache(monkeypatch):
    monkeypatch.setattr(security, "_WARNED_NETWORKS", set())


def test_default_config_has_no_invalid_networks(server):
    assert security.invalid_networks(server.engine) == {}
    body = _client(server, LOOPBACK).get("/api/diag").json()
    assert body["trusted"] is True
    assert body["invalid_networks"] == {}


def test_malformed_entries_are_reported_per_key(server, monkeypatch):
    _config(
        server,
        monkeypatch,
        trusted_networks=["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/33", "not-a-cidr"],
        trusted_proxies=["172.17.0.2/33"],
    )
    assert security.invalid_networks(server.engine) == {
        "trusted_proxies": ["172.17.0.2/33"],
        "trusted_networks": ["192.168.0.0/33", "not-a-cidr"],
    }


def test_boot_warns_about_the_typo(server, monkeypatch, caplog):
    _config(server, monkeypatch, trusted_networks=["10.0.0.0/8", "10.0.0.0/99"])
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        broken = security.warn_invalid_networks(server.engine)
    assert broken == {"trusted_networks": ["10.0.0.0/99"]}
    assert any("10.0.0.0/99" in record.message for record in caplog.records)


def test_boot_warning_is_logged_once_per_configuration(server, monkeypatch, caplog):
    _config(server, monkeypatch, trusted_networks=["10.0.0.0/8", "bad-entry"])
    with caplog.at_level(logging.WARNING, logger="genio.security"):
        security.warn_invalid_networks(server.engine)
        security.warn_invalid_networks(server.engine)
        security.warn_invalid_networks(server.engine)
    mentions = [r for r in caplog.records if "bad-entry" in r.message]
    assert len(mentions) == 1


def test_diag_exposes_the_typo_to_a_trusted_peer_only(server, monkeypatch):
    _config(server, monkeypatch, trusted_networks=["10.0.0.0/8", "172.16.0.0/12", "oops"])
    trusted_body = _client(server, LOOPBACK).get("/api/diag").json()
    assert trusted_body["trusted"] is True
    assert trusted_body["invalid_networks"] == {"trusted_networks": ["oops"]}

    public_body = _client(server, PUBLIC).get("/api/diag").json()
    assert public_body["trusted"] is False
    assert "invalid_networks" not in public_body
    assert "trusted_networks" not in public_body


def test_a_typo_does_not_silently_widen_trust(server, monkeypatch):
    """قائمة فيها غير مدخل غالط = ما فمّاش fallback، و الـ peer يتفش 403."""
    _config(server, monkeypatch, trusted_networks=["10.0.0.0/33"])
    client = _client(server, "10.0.0.5")
    assert client.get(PROTECTED, headers=CF_HEADERS).status_code == 403

    diag = _client(server, LOOPBACK).get("/api/diag").json()
    assert diag["invalid_networks"] == {"trusted_networks": ["10.0.0.0/33"]}


def test_valid_entries_next_to_a_typo_still_work(server, monkeypatch):
    _config(server, monkeypatch, trusted_networks=["10.0.0.0/8", "10.0.0.0/33"])
    client = _client(server, "10.0.0.5")
    protected = client.get(PROTECTED, headers=CF_HEADERS)
    diag = client.get("/api/diag", headers=CF_HEADERS).json()
    assert protected.status_code == 200
    assert diag["trusted"] is True and diag["rule"] == "trusted_networks+cloudflare"
    assert diag["invalid_networks"] == {"trusted_networks": ["10.0.0.0/33"]}
