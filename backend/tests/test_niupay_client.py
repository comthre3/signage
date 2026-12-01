"""billing.py against NiuPay's published API (github.com/sreejesh-s/niupay README).

No network: respx answers every call to niupay.me.
"""
import base64
import hashlib
import hmac
import time
from urllib.parse import parse_qs

import httpx
import pytest
import respx

import billing

KEY = "test-api-key-0123456789abcdef0123"
NOTIFY_SECRET = "a1" * 32            # NiuPay's notification secret: 64 hex characters


@pytest.fixture(autouse=True)
def niupay_env(monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", KEY)
    monkeypatch.setenv("NIUPAY_MODE", "1")


def _readme_signature(secret: str, ts: str, body: bytes) -> str:
    """The README's PHP, line for line:
    base64_encode(hash_hmac('sha256', $ts . '.' . $body, SECRET, true))"""
    return base64.b64encode(
        hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).digest()
    ).decode()


# ── POST api/requestKnet: form fields, not JSON ───────────────────────

@respx.mock
def test_request_knet_sends_the_readme_form_fields():
    route = respx.post("https://niupay.me/api/requestKnet").mock(return_value=httpx.Response(
        200, json={"status": True, "message": "Proceed to Knet",
                   "paymentID": 1882600000000001, "paymentLink": "https://www.kpay.com.kw/x"}))
    out = billing.create_knet_request(
        trackid="pay_abc", amount_kwd=3,
        response_url="https://api.example.com/billing/callback/pay_abc",
        success_url="https://api.example.com/billing/return/pay_abc/success",
        error_url="https://api.example.com/billing/return/pay_abc/error",
    )
    req = route.calls.last.request
    assert req.headers["content-type"].startswith("application/x-www-form-urlencoded")
    sent = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
    assert sent == {
        "apikey": KEY, "type": "1", "trackid": "pay_abc", "amount": "3.000", "language": "1",
        "responseUrl": "https://api.example.com/billing/callback/pay_abc",
        "successUrl": "https://api.example.com/billing/return/pay_abc/success",
        "errorUrl": "https://api.example.com/billing/return/pay_abc/error",
    }
    assert out["paymentID"] == 1882600000000001


# ── GET api/payments: the check to trust before delivering ────────────

PAYMENT = {
    "paymentID": "1882600000000001", "trackid": "pay_abc", "amount": "3.000",
    "currency": "KWD", "result": "CAPTURED", "tranid": "600000000000001",
    "ref": "600000000001", "auth": "000001", "postdate": "1122",
    "niutrack": "100000000000000001", "udf1": "", "udf5": None,
    "created_at": "2026-11-22T10:15:00+03:00",
}


@respx.mock
def test_get_payment_by_payment_id_uses_the_bearer_key():
    route = respx.get("https://niupay.me/api/payments/1882600000000001").mock(
        return_value=httpx.Response(200, json={"status": True, "data": PAYMENT}))
    assert billing.get_payment(payment_id="1882600000000001") == PAYMENT
    assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY}"


@respx.mock
def test_get_payment_by_trackid_asks_for_the_latest_with_that_trackid():
    route = respx.get("https://niupay.me/api/payments", params={"trackid": "pay_abc"}).mock(
        return_value=httpx.Response(200, json={"status": True, "data": PAYMENT}))
    assert billing.get_payment(trackid="pay_abc") == PAYMENT
    assert route.called


@respx.mock
def test_get_payment_not_found_is_none():
    respx.get("https://niupay.me/api/payments", params={"trackid": "pay_nope"}).mock(
        return_value=httpx.Response(404, json={"message": "Payment not found"}))
    assert billing.get_payment(trackid="pay_nope") is None


@respx.mock
def test_get_payment_with_a_wrong_key_raises_auth_error():
    respx.get("https://niupay.me/api/payments/1").mock(
        return_value=httpx.Response(401, json={"message": "Unauthorized"}))
    with pytest.raises(billing.NiuPayAuthError):
        billing.get_payment(payment_id="1")


@respx.mock
def test_get_payment_server_error_raises():
    respx.get("https://niupay.me/api/payments/1").mock(return_value=httpx.Response(500))
    with pytest.raises(billing.NiuPayError):
        billing.get_payment(payment_id="1")


@respx.mock
def test_get_payment_network_failure_raises_niupay_error():
    respx.get("https://niupay.me/api/payments/1").mock(side_effect=httpx.ConnectError("EAI_AGAIN"))
    with pytest.raises(billing.NiuPayError):
        billing.get_payment(payment_id="1")


def test_get_payment_needs_exactly_one_lookup_key():
    with pytest.raises(ValueError):
        billing.get_payment()
    with pytest.raises(ValueError):
        billing.get_payment(payment_id="1", trackid="pay_abc")


# ── Notification signature ────────────────────────────────────────────

BODY = b"result=CAPTURED&paymentID=1882600000000001&trackid=pay_abc&tranid=1&ref=2&niutrack=3"


def test_signature_made_as_the_readme_says_verifies():
    ts = str(int(time.time()))
    assert billing.verify_notification(BODY, ts, _readme_signature(NOTIFY_SECRET, ts, BODY), NOTIFY_SECRET)


def test_signature_over_other_bytes_fails():
    ts = str(int(time.time()))
    sig = _readme_signature(NOTIFY_SECRET, ts, BODY)
    assert not billing.verify_notification(BODY + b"&x=1", ts, sig, NOTIFY_SECRET)


def test_signature_with_another_secret_fails():
    ts = str(int(time.time()))
    sig = _readme_signature("b2" * 32, ts, BODY)
    assert not billing.verify_notification(BODY, ts, sig, NOTIFY_SECRET)


def test_signature_does_not_cover_a_different_timestamp():
    ts = str(int(time.time()))
    sig = _readme_signature(NOTIFY_SECRET, ts, BODY)
    assert not billing.verify_notification(BODY, str(int(ts) - 1), sig, NOTIFY_SECRET)


@pytest.mark.parametrize("skew", [-301, 301])
def test_timestamp_more_than_five_minutes_off_fails(skew):
    now = time.time()
    ts = str(int(now) + skew)
    sig = _readme_signature(NOTIFY_SECRET, ts, BODY)
    assert not billing.verify_notification(BODY, ts, sig, NOTIFY_SECRET, now=now)


@pytest.mark.parametrize("skew", [-300, 300])
def test_timestamp_within_five_minutes_passes(skew):
    now = time.time()
    ts = str(int(now) + skew)
    sig = _readme_signature(NOTIFY_SECRET, ts, BODY)
    assert billing.verify_notification(BODY, ts, sig, NOTIFY_SECRET, now=int(now))


@pytest.mark.parametrize("ts,sig", [("", "x"), ("abc", "x"), ("1", ""), ("", "")])
def test_missing_or_malformed_headers_fail(ts, sig):
    assert not billing.verify_notification(BODY, ts, sig, NOTIFY_SECRET)


def test_no_secret_never_verifies():
    ts = str(int(time.time()))
    assert not billing.verify_notification(BODY, ts, _readme_signature("", ts, BODY), "")


def test_non_ascii_signature_fails_instead_of_raising():
    ts = str(int(time.time()))
    assert not billing.verify_notification(BODY, ts, "é" * 44, NOTIFY_SECRET)


def test_get_payment_without_a_key_is_an_auth_error(monkeypatch):
    monkeypatch.delenv("NIUPAY_API_KEY")
    with pytest.raises(billing.NiuPayAuthError):
        billing.get_payment(payment_id="1")
