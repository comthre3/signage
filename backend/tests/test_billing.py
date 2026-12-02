import base64
import hashlib
import hmac
import itertools
import time
import uuid
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

import billing
from db import execute, query_one


@pytest.fixture(autouse=True)
def billing_env(monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", "test-key")
    monkeypatch.setenv("NIUPAY_MODE", "1")
    monkeypatch.setenv("NIUPAY_CALLBACK_SECRET", "deadbeef" * 8)
    monkeypatch.delenv("NIUPAY_NOTIFY_SECRET", raising=False)


_payment_ids = itertools.count(1882600000000001 + uuid.uuid4().int % 10**9 * 1000)


@pytest.fixture
def mock_niupay():
    """Patch main.create_knet_request to answer like NiuPay's requestKnet:
    a new 16-digit paymentID (a JSON number) for every payment."""
    with patch("main.create_knet_request") as m:
        m.side_effect = lambda **kw: {
            "status": True,
            "message": "Proceed to Knet",
            "paymentID": next(_payment_ids),
            "paymentLink": "https://www.knetpaytest.com.kw/hppaction/fake",
        }
        yield m


class FakeNiuPay:
    """GET api/payments as NiuPay answers it, for the payments our checkout
    started: PENDING until a test says the customer paid (or didn't)."""

    def __init__(self):
        self.results: dict[str, str] = {}
        self.fields: dict[str, dict] = {}
        self.lookups: list[str] = []
        self.error: Exception | None = None

    def pay(self, trackid: str, result: str = "CAPTURED", /, **fields) -> None:
        self.results[trackid] = result
        self.fields[trackid] = fields

    def get_payment(self, *, payment_id=None, trackid=None, timeout=None):
        self.lookups.append(payment_id or trackid)
        if self.error:
            raise self.error
        col, key = ("niupay_payment_id", payment_id) if payment_id is not None else ("trackid", trackid)
        row = query_one(
            f"SELECT trackid, amount_kwd, niupay_payment_id FROM payments WHERE {col} = ?", (key,))
        if not row or not row["niupay_payment_id"]:
            return None
        return {
            "paymentID": row["niupay_payment_id"], "trackid": row["trackid"],
            "amount": f"{row['amount_kwd']}.000", "currency": "KWD",
            "result": self.results.get(row["trackid"], "PENDING"),
            "tranid": "600000000000001", "ref": "600000000001", "auth": "000001",
            "niutrack": "100000000000000001",
            **self.fields.get(row["trackid"], {}),
        }


@pytest.fixture(autouse=True)
def niupay(monkeypatch) -> FakeNiuPay:
    fake = FakeNiuPay()
    monkeypatch.setattr(billing, "get_payment", fake.get_payment)
    return fake


def test_checkout_happy_path_creates_pending_row(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    token = signed_up_org["token"]
    r = client.post(
        "/billing/checkout",
        json={"tier": "starter", "term_months": 1},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["payment_url"] == "https://www.knetpaytest.com.kw/hppaction/fake"
    assert data["trackid"].startswith("pay_")
    # Niupay called exactly once with our canonical payload
    assert mock_niupay.call_count == 1
    kwargs = mock_niupay.call_args.kwargs
    assert kwargs["amount_kwd"] == 3
    assert kwargs["response_url"].startswith("https://api.khanshoof.com/billing/callback/")
    assert "?s=" in kwargs["response_url"]
    # README: successUrl and errorUrl carry no '?': NiuPay appends ?paymentID=...
    trackid = data["trackid"]
    assert kwargs["success_url"] == f"https://api.khanshoof.com/billing/return/{trackid}/success"
    assert kwargs["error_url"] == f"https://api.khanshoof.com/billing/return/{trackid}/error"
    # README: paymentID is a 16-digit number; store it as text.
    stored = query_one("SELECT niupay_payment_id FROM payments WHERE trackid = ?", (trackid,))
    assert isinstance(stored["niupay_payment_id"], str) and len(stored["niupay_payment_id"]) == 16


def test_checkout_rejects_unknown_tier(client: TestClient, signed_up_org: dict):
    r = client.post(
        "/billing/checkout",
        json={"tier": "platinum", "term_months": 1},
        headers={"Authorization": f"Bearer {signed_up_org['token']}"},
    )
    assert r.status_code == 422


def test_checkout_rejects_unknown_term(client: TestClient, signed_up_org: dict):
    r = client.post(
        "/billing/checkout",
        json={"tier": "starter", "term_months": 3},
        headers={"Authorization": f"Bearer {signed_up_org['token']}"},
    )
    assert r.status_code == 422


def test_checkout_requires_auth(client: TestClient):
    r = client.post("/billing/checkout", json={"tier": "starter", "term_months": 1})
    assert r.status_code == 401


def test_checkout_rate_limits_duplicate_pending(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    token = signed_up_org["token"]
    first = client.post(
        "/billing/checkout",
        json={"tier": "growth", "term_months": 6},
        headers={"Authorization": f"Bearer {token}"},
    )
    second = client.post(
        "/billing/checkout",
        json={"tier": "growth", "term_months": 6},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["trackid"] == second.json()["trackid"]
    assert mock_niupay.call_count == 1   # second call reused first row's URL


def _pending_payment(client: TestClient, signed_up_org: dict, tier: str, term: int, mock_niupay) -> str:
    r = client.post(
        "/billing/checkout",
        json={"tier": tier, "term_months": term},
        headers={"Authorization": f"Bearer {signed_up_org['token']}"},
    )
    assert r.status_code == 200
    return r.json()["trackid"]


def test_callback_rejects_wrong_secret(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    r = client.post(
        f"/billing/callback/{trackid}?s=wrong",
        json={"result": "CAPTURED", "trackid": trackid, "paymentID": "x", "tranid": "t", "ref": "r", "niutrack": "n"},
    )
    assert r.status_code == 404


def test_callback_unknown_trackid_is_200_noop(client: TestClient):
    secret = "deadbeef" * 8
    r = client.post(
        f"/billing/callback/pay_nope?s={secret}",
        json={"result": "CAPTURED", "trackid": "pay_nope"},
    )
    assert r.status_code == 200


def test_callback_captured_transitions_payment_and_org(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 6, mock_niupay)
    niupay.pay(trackid)
    secret = "deadbeef" * 8
    r = client.post(
        f"/billing/callback/{trackid}?s={secret}",
        json={"result": "CAPTURED", "trackid": trackid, "paymentID": _payment_id(trackid), "tranid": "t", "ref": "r", "niutrack": "n"},
    )
    assert r.status_code == 200
    status = client.get(
        f"/billing/status/{trackid}",
        headers={"Authorization": f"Bearer {signed_up_org['token']}"},
    )
    data = status.json()
    assert data["status"] == "captured"
    assert data["tier"] == "starter"
    assert data["term_months"] == 6
    assert data["paid_through_at"] is not None


def test_callback_non_captured_marks_failed(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "growth", 1, mock_niupay)
    niupay.pay(trackid, "HOST_TIMEOUT")     # any word but CAPTURED or PENDING: not paid
    secret = "deadbeef" * 8
    r = client.post(
        f"/billing/callback/{trackid}?s={secret}",
        json={"result": "HOST_TIMEOUT", "trackid": trackid, "paymentID": _payment_id(trackid), "tranid": "t", "ref": "r", "niutrack": "n"},
    )
    assert r.status_code == 200
    status = client.get(
        f"/billing/status/{trackid}",
        headers={"Authorization": f"Bearer {signed_up_org['token']}"},
    )
    assert status.json()["status"] == "failed"


def test_callback_captured_is_idempotent(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "pro", 12, mock_niupay)
    niupay.pay(trackid)
    secret = "deadbeef" * 8
    body = {"result": "CAPTURED", "trackid": trackid, "paymentID": _payment_id(trackid), "tranid": "t", "ref": "r", "niutrack": "n"}
    first  = client.post(f"/billing/callback/{trackid}?s={secret}", json=body)
    second = client.post(f"/billing/callback/{trackid}?s={secret}", json=body)
    assert first.status_code == 200
    assert second.status_code == 200
    status = client.get(
        f"/billing/status/{trackid}",
        headers={"Authorization": f"Bearer {signed_up_org['token']}"},
    ).json()
    paid_through = status["paid_through_at"]
    assert paid_through is not None
    assert status["status"] == "captured"


# ── Renewals and plan changes keep the time already paid for ──────────

SECRET = "deadbeef" * 8


_NIUPAY: list[FakeNiuPay] = []


@pytest.fixture(autouse=True)
def _current_niupay(niupay):
    _NIUPAY[:] = [niupay]


def _capture(client: TestClient, trackid: str) -> None:
    """The customer pays, then NiuPay's notification arrives."""
    _NIUPAY[0].pay(trackid)
    r = client.post(
        f"/billing/callback/{trackid}?s={SECRET}",
        json={"result": "CAPTURED", "trackid": trackid, "paymentID": _payment_id(trackid), "tranid": "t", "ref": "r", "niutrack": "n"},
    )
    assert r.status_code == 200, r.text


def _org_billing(org_id: int) -> dict:
    return query_one(
        "SELECT plan, screen_limit, subscription_status, paid_through_at, now() AS db_now "
        "FROM organizations WHERE id = ?",
        (org_id,),
    )


def _set_org(org_id: int, *, plan: str, status: str, paid_through_sql: str) -> None:
    execute(
        "UPDATE organizations SET plan = ?, subscription_status = ?, "
        f"paid_through_at = {paid_through_sql} WHERE id = ?",
        (plan, status, org_id),
    )


def _assert_about(actual, expected) -> None:
    assert actual is not None
    assert abs(actual - expected) < timedelta(minutes=1), (actual, expected)


def test_early_renewal_keeps_the_days_still_paid_for(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    org_id = signed_up_org["org"]["id"]
    _capture(client, _pending_payment(client, signed_up_org, "starter", 1, mock_niupay))
    first = _org_billing(org_id)["paid_through_at"]

    # Renewing a week early (what the renewal_7day email asks for) adds the
    # new month on top of the current one instead of restarting from today.
    _capture(client, _pending_payment(client, signed_up_org, "starter", 1, mock_niupay))
    second = _org_billing(org_id)["paid_through_at"]
    _assert_about(second, first + timedelta(days=30))


def test_renewal_after_lapse_starts_from_now(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    org_id = signed_up_org["org"]["id"]
    _set_org(org_id, plan="starter", status="active", paid_through_sql="now() - interval '10 days'")
    _capture(client, _pending_payment(client, signed_up_org, "starter", 1, mock_niupay))
    org = _org_billing(org_id)
    _assert_about(org["paid_through_at"], org["db_now"] + timedelta(days=30))


def test_upgrade_converts_remaining_time_at_tier_prices(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    org_id = signed_up_org["org"]["id"]
    # 60 days of Starter (3 KWD/month) left are worth 12 days of Pro (15 KWD/month).
    _set_org(org_id, plan="starter", status="active", paid_through_sql="now() + interval '60 days'")
    _capture(client, _pending_payment(client, signed_up_org, "pro", 1, mock_niupay))
    org = _org_billing(org_id)
    assert org["plan"] == "pro"
    assert org["screen_limit"] == 25
    _assert_about(org["paid_through_at"], org["db_now"] + timedelta(days=12 + 30))


def test_downgrade_converts_remaining_time_at_tier_prices(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    org_id = signed_up_org["org"]["id"]
    # 30 days of Pro (15 KWD/month) left are worth 150 days of Starter (3 KWD/month).
    _set_org(org_id, plan="pro", status="active", paid_through_sql="now() + interval '30 days'")
    _capture(client, _pending_payment(client, signed_up_org, "starter", 1, mock_niupay))
    org = _org_billing(org_id)
    assert org["plan"] == "starter"
    _assert_about(org["paid_through_at"], org["db_now"] + timedelta(days=150 + 30))


def test_purchase_does_not_give_a_no_expiry_org_an_expiry(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    org_id = signed_up_org["org"]["id"]
    # 'active' with paid_through_at NULL = no expiry (first-run org, admin override).
    _set_org(org_id, plan="pro", status="active", paid_through_sql="NULL")
    _capture(client, _pending_payment(client, signed_up_org, "pro", 1, mock_niupay))
    org = _org_billing(org_id)
    assert org["subscription_status"] == "active"
    assert org["paid_through_at"] is None


def test_callback_replay_does_not_extend_twice(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    org_id = signed_up_org["org"]["id"]
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    _capture(client, trackid)
    once = _org_billing(org_id)["paid_through_at"]
    _capture(client, trackid)
    assert _org_billing(org_id)["paid_through_at"] == once


def test_callback_that_lost_a_race_does_not_extend_again(
    client: TestClient, signed_up_org: dict, mock_niupay, monkeypatch
):
    """Two deliveries of one callback can both read the row while it is still
    pending; only the one that moves it out of pending may extend the org."""
    import main
    org_id = signed_up_org["org"]["id"]
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    _capture(client, trackid)
    once = _org_billing(org_id)["paid_through_at"]

    real_query_one = main.query_one

    def stale_read(sql, params=()):
        row = real_query_one(sql, params)
        if row and sql.strip().startswith("SELECT * FROM payments WHERE trackid"):
            row["status"] = "pending"
        return row

    monkeypatch.setattr(main, "query_one", stale_read)
    _capture(client, trackid)
    assert _org_billing(org_id)["paid_through_at"] == once


# ── Payments outlive the user who made them ───────────────────────────

def test_deleting_a_user_who_paid_keeps_the_payment(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    owner = {"Authorization": f"Bearer {signed_up_org['token']}"}
    username = f"payer-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/users", headers=owner,
                    json={"username": username, "password": "Khanshoof2026Payer", "role": "admin"})
    assert r.status_code == 200, r.text
    payer_id = r.json()["id"]
    r = client.post("/auth/login", json={"username": username, "password": "Khanshoof2026Payer"})
    assert r.status_code == 200, r.text
    trackid = _pending_payment(client, {"token": r.json()["token"]}, "starter", 1, mock_niupay)
    _capture(client, trackid)

    r = client.delete(f"/users/{payer_id}", headers=owner)
    assert r.status_code == 200, r.text
    payment = query_one("SELECT status, user_id FROM payments WHERE trackid = ?", (trackid,))
    assert payment == {"status": "captured", "user_id": None}
    history = client.get("/billing/history", headers=owner).json()
    assert [p["trackid"] for p in history] == [trackid]


# ── NiuPay may post its callback form-encoded, like its request API ───

def _payment_id(trackid: str) -> str | None:
    row = query_one("SELECT niupay_payment_id FROM payments WHERE trackid = ?", (trackid,))
    return row["niupay_payment_id"] if row else None


def _callback_fields(trackid: str, result: str = "CAPTURED") -> dict:
    return {"result": result, "trackid": trackid, "paymentID": _payment_id(trackid) or "1882600000000000",
            "tranid": "t", "ref": "r", "niutrack": "n"}


def _payment(trackid: str) -> dict:
    return query_one(
        "SELECT status, niupay_result, niupay_payment_id FROM payments WHERE trackid = ?",
        (trackid,),
    )


def test_callback_accepts_form_encoded_body(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "growth", 6, mock_niupay)
    niupay.pay(trackid)
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}", data=_callback_fields(trackid))
    assert r.status_code == 200, r.text
    assert _payment(trackid) == {"status": "captured", "niupay_result": "CAPTURED",
                                 "niupay_payment_id": _payment_id(trackid)}
    org = _org_billing(signed_up_org["org"]["id"])
    assert org["plan"] == "growth"
    assert org["subscription_status"] == "active"


def test_callback_accepts_multipart_form_body(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid)
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}",
                    files={k: (None, v) for k, v in _callback_fields(trackid).items()})
    assert r.status_code == 200, r.text
    assert _payment(trackid)["status"] == "captured"


def test_form_encoded_failure_marks_payment_failed(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid, "NOT CAPTURED")
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}",
                    data=_callback_fields(trackid, result="NOT CAPTURED"))
    assert r.status_code == 200, r.text
    assert _payment(trackid)["status"] == "failed"


def test_form_encoded_callback_with_wrong_trackid_is_rejected(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}", data=_callback_fields("pay_other"))
    assert r.status_code == 400
    assert _payment(trackid)["status"] == "pending"


def test_form_encoded_callback_with_wrong_secret_is_404(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    r = client.post(f"/billing/callback/{trackid}?s=wrong", data=_callback_fields(trackid))
    assert r.status_code == 404
    assert _payment(trackid)["status"] == "pending"


def test_json_callback_with_numeric_ids_is_accepted(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid)
    payment_id = _payment_id(trackid)
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}",
                    json={**_callback_fields(trackid), "paymentID": int(payment_id), "tranid": 42})
    assert r.status_code == 200, r.text
    assert _payment(trackid) == {"status": "captured", "niupay_result": "CAPTURED",
                                 "niupay_payment_id": payment_id}


def test_callback_body_that_is_not_an_object_is_rejected(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}", json=["CAPTURED", trackid])
    assert r.status_code == 400
    assert _payment(trackid)["status"] == "pending"


# ── The billing view's "paid through" date ────────────────────────────

def test_org_endpoints_report_paid_through_at(
    client: TestClient, signed_up_org: dict, mock_niupay
):
    headers = {"Authorization": f"Bearer {signed_up_org['token']}"}
    assert client.get("/auth/me", headers=headers).json()["organization"]["paid_through_at"] is None

    _capture(client, _pending_payment(client, signed_up_org, "starter", 1, mock_niupay))
    paid_through = client.get("/organization", headers=headers).json()["paid_through_at"]
    assert paid_through is not None
    assert client.get("/auth/me", headers=headers).json()["organization"]["paid_through_at"] == paid_through


# ── NiuPay README: the customer's return (successUrl / errorUrl) ──────
# NiuPay sends the browser to successUrl?paymentID=... or errorUrl?paymentID=...,
# so those URLs must carry no '?' of their own. They land on the API, which
# hands the browser to the billing page with the query string it reads.

APP = "https://app.example.test"


def test_return_after_paying_lands_on_the_billing_page(client: TestClient, monkeypatch):
    monkeypatch.setenv("APP_URL", APP)
    trackid = "pay_" + "ab" * 16
    r = client.get(f"/billing/return/{trackid}/success?paymentID=1882600000000001",
                   follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"{APP}/billing?status=success&trackid={trackid}"


def test_return_from_knet_without_a_payment_id_lands_on_the_billing_page(
    client: TestClient, monkeypatch
):
    monkeypatch.setenv("APP_URL", APP)
    trackid = "pay_" + "cd" * 16
    r = client.get(f"/billing/return/{trackid}/error", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"{APP}/billing?status=error&trackid={trackid}"


def test_return_with_a_malformed_trackid_drops_it(client: TestClient, monkeypatch):
    monkeypatch.setenv("APP_URL", APP)
    r = client.get("/billing/return/pay_x%3Fevil%3D1/success", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"{APP}/billing"


def test_return_with_an_unknown_outcome_is_404(client: TestClient):
    r = client.get("/billing/return/pay_" + "ab" * 16 + "/maybe", follow_redirects=False)
    assert r.status_code == 404


# ── NiuPay README: signed notifications ───────────────────────────────

NOTIFY_SECRET = "5e" * 32


def _signed(body: bytes, secret: str = NOTIFY_SECRET, ts: int | None = None) -> dict:
    stamp = str(int(time.time()) if ts is None else ts)
    sig = base64.b64encode(
        hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).digest()).decode()
    return {"Content-Type": "application/x-www-form-urlencoded",
            "X-NiuPay-Timestamp": stamp, "X-NiuPay-Signature": sig}


def test_signed_notification_is_accepted(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay, monkeypatch
):
    monkeypatch.setenv("NIUPAY_NOTIFY_SECRET", NOTIFY_SECRET)
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid)
    body = urlencode(_callback_fields(trackid)).encode()
    r = client.post(f"/billing/callback/{trackid}", content=body, headers=_signed(body))
    assert r.status_code == 200, r.text
    assert _payment(trackid)["status"] == "captured"


def test_notification_signed_over_other_bytes_is_401(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay, monkeypatch
):
    monkeypatch.setenv("NIUPAY_NOTIFY_SECRET", NOTIFY_SECRET)
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid)
    body = urlencode(_callback_fields(trackid)).encode()
    r = client.post(f"/billing/callback/{trackid}", content=body + b"&x=1", headers=_signed(body))
    assert r.status_code == 401
    assert _payment(trackid)["status"] == "pending"
    assert niupay.lookups == []


def test_notification_with_a_stale_timestamp_is_401(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay, monkeypatch
):
    monkeypatch.setenv("NIUPAY_NOTIFY_SECRET", NOTIFY_SECRET)
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    body = urlencode(_callback_fields(trackid)).encode()
    r = client.post(f"/billing/callback/{trackid}", content=body,
                    headers=_signed(body, ts=int(time.time()) - 301))
    assert r.status_code == 401


def test_with_a_notify_secret_the_url_secret_alone_is_not_enough(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay, monkeypatch
):
    monkeypatch.setenv("NIUPAY_NOTIFY_SECRET", NOTIFY_SECRET)
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid)
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}", data=_callback_fields(trackid))
    assert r.status_code == 401
    assert _payment(trackid)["status"] == "pending"


def test_with_a_notify_secret_the_response_url_carries_no_secret(
    client: TestClient, signed_up_org: dict, mock_niupay, monkeypatch
):
    monkeypatch.setenv("NIUPAY_NOTIFY_SECRET", NOTIFY_SECRET)
    monkeypatch.delenv("NIUPAY_CALLBACK_SECRET")
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    assert mock_niupay.call_args.kwargs["response_url"] == \
        f"https://api.khanshoof.com/billing/callback/{trackid}"


# ── NiuPay README: deliver only on a CAPTURED confirmed by GET api/payments ──

def test_notification_saying_captured_is_not_trusted_alone(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    org_id = signed_up_org["org"]["id"]
    before = _org_billing(org_id)
    trackid = _pending_payment(client, signed_up_org, "pro", 12, mock_niupay)
    # NiuPay's own record still says PENDING (the default): not paid yet.
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}", data=_callback_fields(trackid))
    assert r.status_code == 200, r.text
    assert _payment(trackid)["status"] == "pending"
    assert _org_billing(org_id)["plan"] == before["plan"]
    assert niupay.lookups == [_payment_id(trackid)]       # asked by paymentID


def test_notification_result_is_overruled_by_the_status_check(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "growth", 1, mock_niupay)
    niupay.pay(trackid, "CAPTURED")
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}",
                    data=_callback_fields(trackid, result="NOT CAPTURED"))
    assert r.status_code == 200, r.text
    assert _payment(trackid)["status"] == "captured"
    assert _org_billing(signed_up_org["org"]["id"])["plan"] == "growth"


def test_capture_records_niupays_own_fields(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid)
    client.post(f"/billing/callback/{trackid}?s={SECRET}", data=_callback_fields(trackid))
    row = query_one("SELECT niupay_result, niupay_tranid, niupay_ref FROM payments WHERE trackid = ?",
                    (trackid,))
    assert row == {"niupay_result": "CAPTURED", "niupay_tranid": "600000000000001",
                   "niupay_ref": "600000000001"}


@pytest.mark.parametrize("wrong", [{"amount": "1.000"}, {"trackid": "pay_someone_else"},
                                   {"currency": "USD"}])
def test_captured_payment_that_does_not_match_ours_is_not_delivered(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay, wrong
):
    trackid = _pending_payment(client, signed_up_org, "pro", 1, mock_niupay)
    niupay.pay(trackid, "CAPTURED", **wrong)
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}", data=_callback_fields(trackid))
    assert r.status_code == 200, r.text
    assert _payment(trackid)["status"] == "failed"
    assert _org_billing(signed_up_org["org"]["id"])["plan"] != "pro"


def test_notification_when_niupay_cannot_be_asked_is_503(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid)
    niupay.error = billing.NiuPayError("EAI_AGAIN")
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}", data=_callback_fields(trackid))
    assert r.status_code == 503          # NiuPay retries, when retries are on for us
    assert _payment(trackid)["status"] == "pending"


def test_notification_for_another_payment_id_is_rejected(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid)
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}",
                    data={**_callback_fields(trackid), "paymentID": "1111111111111111"})
    assert r.status_code == 400
    assert _payment(trackid)["status"] == "pending"


def test_late_capture_of_an_expired_payment_is_still_delivered(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    """Money taken is service owed: a payment we gave up on (PENDING too long)
    that NiuPay later reports CAPTURED, and confirms, is delivered."""
    trackid = _pending_payment(client, signed_up_org, "growth", 1, mock_niupay)
    execute("UPDATE payments SET status = 'failed', niupay_result = 'PENDING' WHERE trackid = ?",
            (trackid,))
    niupay.pay(trackid)
    r = client.post(f"/billing/callback/{trackid}?s={SECRET}", data=_callback_fields(trackid))
    assert r.status_code == 200, r.text
    assert _payment(trackid)["status"] == "captured"
    assert _org_billing(signed_up_org["org"]["id"])["plan"] == "growth"


# ── The return page's poll asks NiuPay when the notification is missing ──

def _status(client: TestClient, signed_up_org: dict, trackid: str) -> dict:
    r = client.get(f"/billing/status/{trackid}",
                   headers={"Authorization": f"Bearer {signed_up_org['token']}"})
    assert r.status_code == 200, r.text
    return r.json()


def test_status_poll_settles_a_paid_payment_whose_notification_never_came(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 6, mock_niupay)
    niupay.pay(trackid)
    data = _status(client, signed_up_org, trackid)
    assert data["status"] == "captured"
    assert data["paid_through_at"] is not None


def test_status_poll_asks_niupay_at_most_every_few_seconds(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    assert _status(client, signed_up_org, trackid)["status"] == "pending"
    assert _status(client, signed_up_org, trackid)["status"] == "pending"
    assert len(niupay.lookups) == 1


def test_status_poll_survives_niupay_being_unreachable(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.error = billing.NiuPayError("EAI_AGAIN")
    assert _status(client, signed_up_org, trackid)["status"] == "pending"


def test_status_poll_marks_a_declined_payment_failed(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    niupay.pay(trackid, "CANCELED")
    assert _status(client, signed_up_org, trackid)["status"] == "failed"


# ── Background reconcile: no payment stays pending forever ────────────

def _age(trackid: str, interval: str) -> None:
    execute(f"UPDATE payments SET created_at = now() - interval '{interval}' WHERE trackid = ?",
            (trackid,))


def test_reconcile_settles_a_paid_payment(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    import main
    trackid = _pending_payment(client, signed_up_org, "growth", 1, mock_niupay)
    _age(trackid, "5 minutes")
    niupay.pay(trackid)
    main._billing_reconcile_once()
    assert _payment(trackid)["status"] == "captured"
    assert _org_billing(signed_up_org["org"]["id"])["plan"] == "growth"


def test_reconcile_leaves_a_brand_new_payment_alone(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    import main
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    main._billing_reconcile_once()
    assert trackid not in niupay.lookups and _payment_id(trackid) not in niupay.lookups


def test_reconcile_gives_up_on_a_payment_pending_for_hours(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    """README: one still PENDING an hour after it started was not paid."""
    import main
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    _age(trackid, "3 hours")
    main._billing_reconcile_once()
    assert _payment(trackid)["status"] == "failed"
    assert _payment(trackid)["niupay_result"] == "PENDING"


def test_reconcile_keeps_waiting_on_a_payment_pending_for_minutes(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    import main
    trackid = _pending_payment(client, signed_up_org, "starter", 1, mock_niupay)
    _age(trackid, "30 minutes")
    main._billing_reconcile_once()
    assert _payment(trackid)["status"] == "pending"


# ── NiuPay README: check before charging again ───────────────────────

def test_checkout_does_not_charge_again_for_a_payment_that_went_through(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "growth", 6, mock_niupay)
    _age(trackid, "5 minutes")
    niupay.pay(trackid)                       # paid, but no notification reached us
    r = client.post("/billing/checkout", json={"tier": "growth", "term_months": 6},
                    headers={"Authorization": f"Bearer {signed_up_org['token']}"})
    assert r.status_code == 409, r.text
    assert mock_niupay.call_count == 1        # no second payment started
    assert _payment(trackid)["status"] == "captured"


def test_checkout_starts_a_new_payment_when_the_earlier_one_was_not_paid(
    client: TestClient, signed_up_org: dict, mock_niupay, niupay
):
    trackid = _pending_payment(client, signed_up_org, "growth", 6, mock_niupay)
    _age(trackid, "5 minutes")
    niupay.pay(trackid, "CANCELED")
    r = client.post("/billing/checkout", json={"tier": "growth", "term_months": 6},
                    headers={"Authorization": f"Bearer {signed_up_org['token']}"})
    assert r.status_code == 200, r.text
    assert r.json()["trackid"] != trackid
    assert mock_niupay.call_count == 2
    assert _payment(trackid)["status"] == "failed"
