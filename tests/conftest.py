"""Fixtures partagées — brique de vérification de la Phase 0 / Sprint 0."""

from __future__ import annotations

import copy
import os
import sys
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
):
    os.environ.pop(_var, None)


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
