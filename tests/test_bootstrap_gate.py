"""أوّل حساب = أوّل مالك: الباب ماشي مفتوح لأي peer.

كان: `/api/auth/bootstrap` في `PUBLIC_PATHS`، و `enforce` يرجع بلا جلسة كي
`user_count == 0`. يعني أي peer موثوق (شبكة داخلية، tunnel، عضو في نفس تطبيق
Access) ينجّم يخلق `owner` و يستعمل `/api` كامل قبل ما يوجد حتى حساب.

توّا: الإنشاء من loopback برك، ولا من بعيد بتوكن `GENIO_BOOTSTRAP_TOKEN`
(`/etc/genio-os/genio.env`، 600) في هيدر `X-Genio-Bootstrap-Token`.
و قبل الـ bootstrap، الـ peer الموثوق يشوف غير الواجهة (`/api/auth/*`،
`/api/i18n/*`) — البيانات مسدودة عليه حتى هو.

كل طلب يمشي على البوّابة الحقيقية: peer = 172.17.0.2 (شبكة الـ tunnel) +
هيدرات Cloudflare، في وضع header_only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from conftest import api_client

ROOT = Path(__file__).resolve().parent.parent
TUNNEL_PEER = "172.17.0.2"
CF = {"CF-Connecting-IP": "41.226.10.7"}
TOKEN = "9c1f4a7e2b5d8f0a3c6e9b2d5f8a1c4e7b0d3f6a9c2e5b8d1f4a7c0e3b6d9f2a"
OWNER = {"email": "owner@hitech.tn", "password": "genio-test-pass", "display_name": "Owner"}


@pytest.fixture(autouse=True)
def _header_only_trust(legacy_header_trust):
    """هالملف يختبر البوّابة + الهيدرات في الوضع header_only."""
    return legacy_header_trust


def _tunnel(server):
    return TestClient(server.app, client=(TUNNEL_PEER, 50000))


def test_a_trusted_tunnel_peer_cannot_create_the_owner(server):
    client = _tunnel(server)
    # البوّابة عدّاتو: هيدرات Cloudflare من شبكة داخلية = peer موثوق
    assert client.get("/api/i18n/fr", headers=CF).status_code == 200

    refused = client.post("/api/auth/bootstrap", json=OWNER, headers=CF)
    assert refused.status_code == 403, refused.text
    assert "loopback" in refused.json()["error"]

    # ما تخلقش حتى حساب: الواجهة مازالت تعرض «أوّل حساب»
    assert api_client(server).get("/api/auth/status").json()["bootstrapped"] is False


def test_the_data_api_is_closed_before_bootstrap_for_a_trusted_tunnel_peer(server):
    client = _tunnel(server)
    # واجهة الدخول: status + i18n لازم يوصلو بلا جلسة
    assert client.get("/api/auth/status", headers=CF).status_code == 200
    assert client.get("/api/i18n/fr", headers=CF).status_code == 200

    # البيانات: لا. (كانت 200 قبل هالمصلحة — bootstrap mode مفتوح للكل)
    blocked = client.get("/api/memory", headers=CF)
    assert blocked.status_code == 403
    assert "loopback" in blocked.json()["error"]

    # و loopback كيما كان: المشغّل على الجهاز يخدم قبل ما يخلق حساب
    assert api_client(server).get("/api/memory").status_code == 200


def test_the_token_allows_a_remote_bootstrap(server, monkeypatch):
    monkeypatch.setenv("GENIO_BOOTSTRAP_TOKEN", TOKEN)
    client = _tunnel(server)

    created = client.post(
        "/api/auth/bootstrap", json=OWNER, headers={**CF, "X-Genio-Bootstrap-Token": TOKEN}
    )
    assert created.status_code == 200, created.text
    assert created.json()["user"]["role"] == "owner"

    # الحساب صالح: الدخول العادي يخدم (كوكي الجلسة الأولى Secure خاطر الطلب
    # https عبر Cloudflare)
    login = api_client(server).post(
        "/api/auth/login", json={"email": OWNER["email"], "password": OWNER["password"]}
    )
    assert login.status_code == 200, login.text
    assert login.json()["user"]["role"] == "owner"


def test_the_token_also_opens_the_data_api_before_bootstrap(server, monkeypatch):
    monkeypatch.setenv("GENIO_BOOTSTRAP_TOKEN", TOKEN)
    assert (
        _tunnel(server).get(
            "/api/memory", headers={**CF, "X-Genio-Bootstrap-Token": TOKEN}
        ).status_code
        == 200
    )


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Genio-Bootstrap-Token": "wrong-token"},
        {"X-Genio-Bootstrap-Token": ""},
    ],
)
def test_a_wrong_or_missing_token_is_refused(server, monkeypatch, headers):
    monkeypatch.setenv("GENIO_BOOTSTRAP_TOKEN", TOKEN)
    refused = _tunnel(server).post("/api/auth/bootstrap", json=OWNER, headers={**CF, **headers})
    assert refused.status_code == 403, refused.text
    assert api_client(server).get("/api/auth/status").json()["bootstrapped"] is False


def test_no_token_configured_means_no_remote_door(server):
    # بلا GENIO_BOOTSTRAP_TOKEN: حتى هيدر معمّر ما يفتحش الباب
    refused = _tunnel(server).post(
        "/api/auth/bootstrap", json=OWNER, headers={**CF, "X-Genio-Bootstrap-Token": TOKEN}
    )
    assert refused.status_code == 403


def test_an_explicit_api_token_still_reaches_the_data_api_before_bootstrap(server, monkeypatch):
    """`api_token` = إذن صريح من المشغّل (تحقّقت منّو البوّابة): ما نحبسوهش،

    أما إنشاء المالك يبقى loopback ولا توكن الإنستال.
    """
    monkeypatch.setenv("GENIO_API_TOKEN", "s3cret-token")
    auth = {**CF, "X-Genio-Token": "s3cret-token"}
    client = _tunnel(server)

    assert client.get("/api/memory", headers=auth).status_code == 200

    refused = client.post("/api/auth/bootstrap", json=OWNER, headers=auth)
    assert refused.status_code == 403
    assert client.get("/api/auth/status", headers=auth).json()["bootstrapped"] is False


def test_the_token_is_ignored_once_the_owner_exists(server, monkeypatch):
    monkeypatch.setenv("GENIO_BOOTSTRAP_TOKEN", TOKEN)
    assert api_client(server).post("/api/auth/bootstrap", json=OWNER).status_code == 200

    again = _tunnel(server).post(
        "/api/auth/bootstrap",
        json={**OWNER, "email": "second@hitech.tn"},
        headers={**CF, "X-Genio-Bootstrap-Token": TOKEN},
    )
    assert again.status_code == 409


def test_the_shipped_env_template_documents_the_bootstrap_token():
    """الإنستالر يكتب genio.env من هالقالب (600): التوكن لازم يبان فيه."""
    template = (ROOT / "deployment" / "genio.env.template").read_text(encoding="utf-8")
    assert "GENIO_BOOTSTRAP_TOKEN" in template
    assert "X-Genio-Bootstrap-Token" in template
    assert "openssl rand" in template
