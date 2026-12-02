"""The platform owner's page for NiuPay's keys: /platform/niupay.

Only the user ids in PLATFORM_OWNER_USER_IDS may use it, and only with a
dashboard session. Everyone else, org admins included, gets a 404. Keys go in
and never come back out: the page sees "set, ending in …WXYZ".
"""
import base64
import hashlib
import hmac
import time
import uuid
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

import billing
from db import execute, query_all

API_KEY = "live-api-key-0123456789abcdefWXYZ"
NOTIFY_SECRET = "c3" * 32


def _signup(client: TestClient) -> dict:
    suffix = uuid.uuid4().hex[:8]
    email = f"owner-{suffix}@example.com"
    r = client.post("/auth/signup/request",
                    json={"business_name": f"Biz {suffix}", "email": email})
    assert r.status_code == 200, r.text
    r = client.post("/auth/signup/verify", json={"email": email, "otp": r.json()["dev_otp"]})
    assert r.status_code == 200, r.text
    r = client.post("/auth/signup/complete", json={
        "verification_token": r.json()["verification_token"], "password": "Khanshoof2026Test"})
    assert r.status_code == 200, r.text
    data = r.json()
    return {"token": data["token"], "user": data["user"],
            "headers": {"Authorization": f"Bearer {data['token']}"}}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-fixed")
    for name in ("NIUPAY_API_KEY", "NIUPAY_NOTIFY_SECRET", "NIUPAY_MODE", "PLATFORM_OWNER_USER_IDS"):
        monkeypatch.delenv(name, raising=False)
    execute("DELETE FROM platform_settings")
    yield
    execute("DELETE FROM platform_settings")


@pytest.fixture
def owner(client, monkeypatch) -> dict:
    o = _signup(client)
    monkeypatch.setenv("PLATFORM_OWNER_USER_IDS", f"999999, {o['user']['id']}")
    return o


@pytest.fixture
def stranger(client) -> dict:
    """An org admin of some other organization: not the platform owner."""
    return _signup(client)


# ── Who may use it ────────────────────────────────────────────────────

ROUTES = [
    ("GET", "/platform/niupay", None),
    ("PUT", "/platform/niupay", {"api_key": API_KEY}),
    ("DELETE", "/platform/niupay/api_key", None),
    ("POST", "/platform/niupay/test", None),
]


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_an_org_admin_who_is_not_the_owner_gets_404(client, owner, stranger, method, path, body):
    r = client.request(method, path, json=body, headers=stranger["headers"])
    assert r.status_code == 404


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_no_session_gets_401(client, owner, method, path, body):
    assert client.request(method, path, json=body).status_code == 401


def test_nobody_is_the_owner_when_the_env_line_is_missing(client, monkeypatch, owner):
    monkeypatch.delenv("PLATFORM_OWNER_USER_IDS")
    assert client.get("/platform/niupay", headers=owner["headers"]).status_code == 404


def test_junk_in_the_env_line_is_ignored(client, monkeypatch, owner):
    monkeypatch.setenv("PLATFORM_OWNER_USER_IDS", f"abc,,{owner['user']['id']};x")
    assert client.get("/platform/niupay", headers=owner["headers"]).status_code == 200


def test_the_owners_api_key_cannot_use_it(client, owner):
    r = client.post("/api-keys", json={"name": "script", "scope": "api:rw"}, headers=owner["headers"])
    assert r.status_code == 201, r.text
    r = client.get("/platform/niupay", headers={"Authorization": f"Bearer {r.json()['key']}"})
    assert r.status_code == 401


# ── What the page sees ────────────────────────────────────────────────

def test_with_nothing_set_the_page_says_so(client, owner):
    r = client.get("/platform/niupay", headers=owner["headers"])
    assert r.status_code == 200
    body = r.json()
    assert body["api_key"]["set"] is False
    assert body["notify_secret"]["set"] is False
    assert body["mode"] == {"value": "test", "source": "default"}


def test_env_values_show_as_from_env(client, owner, monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", "env-key-00000000abcd")
    monkeypatch.setenv("NIUPAY_MODE", "2")
    body = client.get("/platform/niupay", headers=owner["headers"]).json()
    assert body["api_key"]["source"] == "env" and body["api_key"]["ends_with"] == "abcd"
    assert body["mode"] == {"value": "live", "source": "env"}
    assert "env-key-00000000abcd" not in str(body)


def test_saved_keys_come_back_as_last_four_only(client, owner):
    r = client.put("/platform/niupay", json={"api_key": API_KEY, "notify_secret": NOTIFY_SECRET},
                   headers=owner["headers"])
    assert r.status_code == 200, r.text
    assert API_KEY not in r.text and NOTIFY_SECRET not in r.text
    body = client.get("/platform/niupay", headers=owner["headers"])
    assert API_KEY not in body.text and NOTIFY_SECRET not in body.text
    body = body.json()
    assert body["api_key"] == {"set": True, "source": "dashboard", "ends_with": "WXYZ",
                               "updated_at": body["api_key"]["updated_at"], "unreadable": False}
    assert body["notify_secret"]["ends_with"] == "c3c3"


def test_keys_are_trimmed(client, owner):
    client.put("/platform/niupay", json={"api_key": f"  {API_KEY}\n"}, headers=owner["headers"])
    import platform_settings
    assert platform_settings.get("niupay_api_key") == API_KEY


# ── What may be saved ─────────────────────────────────────────────────

@pytest.mark.parametrize("body", [
    {},
    {"api_key": ""},
    {"api_key": "   "},
    {"api_key": "short"},
    {"api_key": "has a space in it 0123"},
    {"api_key": "x" * 600},
    {"notify_secret": "not-hex" * 9},
    {"notify_secret": "ab" * 31},
    {"notify_secret": API_KEY},
    {"mode": "production"},
])
def test_bad_input_is_refused_and_nothing_is_saved(client, owner, body):
    r = client.put("/platform/niupay", json=body, headers=owner["headers"])
    assert r.status_code in (400, 422)
    assert query_all("SELECT name FROM platform_settings") == []


def test_switching_to_live_and_back(client, owner):
    r = client.put("/platform/niupay", json={"mode": "live"}, headers=owner["headers"])
    assert r.status_code == 200
    assert r.json()["mode"] == {"value": "live", "source": "dashboard"}
    r = client.put("/platform/niupay", json={"mode": "test"}, headers=owner["headers"])
    assert r.json()["mode"] == {"value": "test", "source": "dashboard"}


def test_removing_a_saved_key_goes_back_to_env(client, owner, monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", "env-key-00000000abcd")
    client.put("/platform/niupay", json={"api_key": API_KEY}, headers=owner["headers"])
    r = client.delete("/platform/niupay/api_key", headers=owner["headers"])
    assert r.status_code == 200
    assert r.json()["api_key"]["source"] == "env"


def test_removing_an_unknown_field_is_404(client, owner):
    assert client.delete("/platform/niupay/password", headers=owner["headers"]).status_code == 404


# ── Every change is audit-logged, without the keys ───────────────────

def test_saving_is_audit_logged_without_the_keys(client, owner):
    client.put("/platform/niupay", json={"api_key": API_KEY, "mode": "live"}, headers=owner["headers"])
    rows = query_all("SELECT * FROM audit_log WHERE action = 'platform.niupay.update' "
                     "AND actor_user_id = ?", (owner["user"]["id"],))
    assert len(rows) == 1
    assert rows[0]["details"] == {"changed": ["api_key", "mode"], "mode": "live"}
    assert API_KEY not in str(rows[0]) and "WXYZ" not in str(rows[0])


def test_removing_is_audit_logged(client, owner):
    client.put("/platform/niupay", json={"notify_secret": NOTIFY_SECRET}, headers=owner["headers"])
    client.delete("/platform/niupay/notify_secret", headers=owner["headers"])
    rows = query_all("SELECT details FROM audit_log WHERE action = 'platform.niupay.clear' "
                     "AND actor_user_id = ?", (owner["user"]["id"],))
    assert [r["details"] for r in rows] == [{"field": "notify_secret"}]


def test_a_refused_attempt_by_a_stranger_changes_nothing(client, owner, stranger):
    client.put("/platform/niupay", json={"api_key": API_KEY}, headers=stranger["headers"])
    assert query_all("SELECT name FROM platform_settings") == []


# ── Billing uses what the owner saved ─────────────────────────────────

@respx.mock
def test_the_status_check_uses_the_saved_key(client, owner, monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", "env-key-00000000abcd")
    client.put("/platform/niupay", json={"api_key": API_KEY}, headers=owner["headers"])
    route = respx.get("https://niupay.me/api/payments/1").mock(return_value=httpx.Response(404))
    billing.get_payment(payment_id="1")
    assert route.calls.last.request.headers["authorization"] == f"Bearer {API_KEY}"


@respx.mock
def test_new_payments_use_the_saved_key_and_mode(client, owner):
    client.put("/platform/niupay", json={"api_key": API_KEY, "mode": "live"}, headers=owner["headers"])
    route = respx.post("https://niupay.me/api/requestKnet").mock(return_value=httpx.Response(
        200, json={"status": True, "paymentID": 1, "paymentLink": "https://x"}))
    billing.create_knet_request(trackid="pay_x", amount_kwd=3, response_url="https://a/c",
                                success_url="https://a/s", error_url="https://a/e")
    sent = parse_qs(route.calls.last.request.content.decode())
    assert sent["apikey"] == [API_KEY] and sent["type"] == ["2"]


def test_notifications_are_checked_with_the_saved_secret(client, owner):
    client.put("/platform/niupay", json={"notify_secret": NOTIFY_SECRET}, headers=owner["headers"])
    body = b"result=CAPTURED&trackid=pay_unknown&paymentID=1"
    stamp = str(int(time.time()))

    def post(secret):
        sig = base64.b64encode(hmac.new(secret.encode(), stamp.encode() + b"." + body,
                                        hashlib.sha256).digest()).decode()
        return client.post("/billing/callback/pay_unknown", content=body, headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-NiuPay-Timestamp": stamp, "X-NiuPay-Signature": sig})

    assert post(NOTIFY_SECRET).status_code == 200
    assert post("d4" * 32).status_code == 401


# ── Test connection: a read-only lookup, no money moves ───────────────

def _lookup_route():
    return respx.get("https://niupay.me/api/payments", params={"trackid": "khanshoof-connection-test"})


@respx.mock
def test_connection_ok_when_niupay_knows_the_key(client, owner):
    client.put("/platform/niupay", json={"api_key": API_KEY}, headers=owner["headers"])
    route = _lookup_route().mock(return_value=httpx.Response(404, json={"message": "Payment not found"}))
    r = client.post("/platform/niupay/test", headers=owner["headers"])
    assert r.status_code == 200
    assert r.json()["result"] == "key_ok" and r.json()["ok"] is True
    assert route.calls.last.request.headers["authorization"] == f"Bearer {API_KEY}"
    assert len(respx.calls) == 1          # the lookup alone: nothing that starts a payment


@respx.mock
def test_connection_reports_a_rejected_key(client, owner):
    client.put("/platform/niupay", json={"api_key": API_KEY}, headers=owner["headers"])
    _lookup_route().mock(return_value=httpx.Response(401, json={"message": "Unauthorized"}))
    r = client.post("/platform/niupay/test", headers=owner["headers"]).json()
    assert r["ok"] is False and r["result"] == "key_rejected"


@respx.mock
def test_connection_reports_niupay_unreachable(client, owner):
    client.put("/platform/niupay", json={"api_key": API_KEY}, headers=owner["headers"])
    _lookup_route().mock(side_effect=httpx.ConnectError("EAI_AGAIN"))
    r = client.post("/platform/niupay/test", headers=owner["headers"]).json()
    assert r["ok"] is False and r["result"] == "unreachable"


def test_connection_without_a_key(client, owner):
    r = client.post("/platform/niupay/test", headers=owner["headers"]).json()
    assert r["ok"] is False and r["result"] == "no_key"
