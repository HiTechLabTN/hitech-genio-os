"""مصفوفة `CLOUDFLARE_HEADERS`: كل هيدر وحدو، و الكل مع بعضو، من زوز peers.

القاعدة (بلا `team_domain`): الأثر = وجود أي هيدر من الستة، أما الثقة فمازالت
محتاجة الـ peer داخل `security.trusted_networks`. المصفوفة تثبّت الزوز جهات:
- peer عمومي + أي هيدر (ولا الكل) ⇒ 403 و `diag.trusted == false`
- peer داخلي + أي هيدر ⇒ 200 و `diag.trusted == true`، بلا هيدر ⇒ 403

و في كل خانة: `diag.trusted is (status == 200)`، بلا استثناء.
`test_header_matrix_covers_every_cloudflare_header` تطيح كي يتزاد هيدر جديد في
`core/security.py` بلا قيمة في المصفوفة — يعني ما ينجّمش يتعدّى بلا تست.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from core import security

PROTECTED = "/api/i18n/fr"
TRUSTED_PEER = "172.17.0.2"


@pytest.fixture(autouse=True)
def _header_only_trust(legacy_header_trust):
    """المصفوفة تخصّ الوضع header_only (بلا team_domain)."""
    return legacy_header_trust
PUBLIC_PEER = "203.0.113.5"

# قيمة واقعية لكل هيدر معروف (بلا `team_domain` التوقيع ما يتفحّصش: الوضع header_only)
HEADER_VALUES = {
    "cf-connecting-ip": "41.226.10.7",
    "cf-access-jwt-assertion": "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJ0ZXN0In0.c2ln",
    "cf-access-client-id": "0123456789abcdef.access",
    "cf-ray": "8f3d2c1a9b7e6f5d-TUN",
    "cf-visitor": '{"scheme":"https"}',
    "true-client-ip": "41.226.10.7",
}

COMBOS = (
    [("only:" + name, {name: value}) for name, value in HEADER_VALUES.items()]
    + [("all", dict(HEADER_VALUES)), ("none", {})]
)
COMBO_IDS = [name for name, _ in COMBOS]


def _verdict(server, peer: str, headers: dict):
    """حكم الـ route المحمي + حكم `/api/diag` لنفس الطلب بالضبط."""
    client = TestClient(server.app, client=(peer, 50000))
    protected = client.get(PROTECTED, headers=headers)
    diag = client.get("/api/diag", headers=headers)
    assert diag.status_code == 200, diag.text
    body = diag.json()
    # invariant المصفوفة: كيما الـ diag كيما البوّابة
    assert body["trusted"] is (protected.status_code == 200), (peer, headers, body, protected.status_code)
    return protected.status_code, body


def test_header_matrix_covers_every_cloudflare_header():
    """حارس: كل هيدر في الكود عندو قيمة هنا، و لا واحد زايد هنا."""
    assert set(HEADER_VALUES) == set(security.CLOUDFLARE_HEADERS)


@pytest.mark.parametrize("name,headers", COMBOS, ids=COMBO_IDS)
def test_public_peer_never_passes_whatever_cloudflare_header_it_sends(server, name, headers):
    status, body = _verdict(server, PUBLIC_PEER, headers)
    assert status == 403, (name, body)
    assert body["trusted"] is False and body["rule"] == "blocked", (name, body)
    # الهيدر وحدو ما يكفيش من برّه: الأثر موجود أما الشبكة ماشي موثوقة
    assert body["cf_jwt"] == ("header_only" if headers else "missing"), (name, body)


@pytest.mark.parametrize("name,headers", COMBOS, ids=COMBO_IDS)
def test_trusted_peer_passes_only_with_at_least_one_cloudflare_header(server, name, headers):
    status, body = _verdict(server, TRUSTED_PEER, headers)
    if not headers:
        assert status == 403, (name, body)
        assert body["trusted"] is False and body["cf_jwt"] == "missing", (name, body)
        return
    assert status == 200, (name, body)
    assert body["trusted"] is True, (name, body)
    assert body["rule"] == "trusted_networks+cloudflare", (name, body)
    assert body["cf_jwt"] == "header_only", (name, body)


@pytest.mark.parametrize("name,headers", COMBOS, ids=COMBO_IDS)
def test_diag_trusted_matches_the_gateway_in_every_cell(server, name, headers):
    """كل خانة مرّتين (زوز peers) بنفس التناسب، حتى كي الهيدرات مخلوطة."""
    for peer in (PUBLIC_PEER, TRUSTED_PEER):
        status, body = _verdict(server, peer, headers)
        assert body["allowed"] is (status == 200), (peer, name, body)
