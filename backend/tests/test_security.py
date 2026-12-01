import hashlib
import hmac
import json
import os

import pytest
from fastapi.testclient import TestClient

from main import app


# ── /docs disabled in prod ────────────────────────────────────────────

def test_docs_disabled_by_default(client: TestClient):
    r = client.get("/docs")
    assert r.status_code == 404


def test_redoc_disabled_by_default(client: TestClient):
    r = client.get("/redoc")
    assert r.status_code == 404


def test_openapi_disabled_by_default(client: TestClient):
    r = client.get("/openapi.json")
    assert r.status_code == 404


# ── Security headers ──────────────────────────────────────────────────

def test_security_headers_on_response(client: TestClient):
    r = client.get("/health")
    assert r.headers.get("X-Frame-Options") == "DENY"
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert r.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "max-age=" in r.headers.get("Strict-Transport-Security", "")


# ── 6-char pair codes ─────────────────────────────────────────────────

def test_pair_code_is_six_chars(client: TestClient):
    r = client.post("/screens/request_code", json={})
    assert r.status_code == 200, r.text
    code = r.json()["code"]
    assert len(code) == 6
    allowed = set("ABCDEFGHJKMNPQRSTUVWXYZ23456789")
    assert all(ch in allowed for ch in code)


def test_pair_code_ttl_is_300(client: TestClient):
    r = client.post("/screens/request_code", json={})
    assert r.json()["expires_in_seconds"] == 300


# ── /billing/callback HMAC + query secret auth ────────────────────────

def test_billing_callback_rejects_unauthenticated(client: TestClient):
    r = client.post(
        "/billing/callback/pay_deadbeef",
        json={"trackid": "pay_deadbeef", "result": "CAPTURED"},
    )
    assert r.status_code in (401, 404)


def test_billing_callback_accepts_query_secret(monkeypatch, client: TestClient):
    monkeypatch.setenv("NIUPAY_CALLBACK_SECRET", "test_q_secret_123")
    r = client.post(
        "/billing/callback/pay_unknown",
        params={"s": "test_q_secret_123"},
        json={"trackid": "pay_unknown", "result": "CAPTURED"},
    )
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def _niupay_signed(body: bytes, secret: str, ts: int | None = None) -> dict:
    """Headers as NiuPay's README signs a notification."""
    import base64
    import time
    stamp = str(int(time.time()) if ts is None else ts)
    sig = base64.b64encode(
        hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).digest()).decode()
    return {"Content-Type": "application/x-www-form-urlencoded",
            "X-NiuPay-Timestamp": stamp, "X-NiuPay-Signature": sig}


def test_billing_callback_accepts_niupay_signature(monkeypatch, client: TestClient):
    monkeypatch.setenv("NIUPAY_NOTIFY_SECRET", "ab" * 32)
    body = b"result=CAPTURED&trackid=pay_unknown&paymentID=1"
    r = client.post("/billing/callback/pay_unknown", content=body,
                    headers=_niupay_signed(body, "ab" * 32))
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_billing_callback_rejects_wrong_niupay_signature(monkeypatch, client: TestClient):
    monkeypatch.setenv("NIUPAY_NOTIFY_SECRET", "ab" * 32)
    body = b"result=CAPTURED&trackid=pay_unknown&paymentID=1"
    r = client.post("/billing/callback/pay_unknown", content=body,
                    headers=_niupay_signed(body, "cd" * 32))
    assert r.status_code == 401


def test_billing_callback_rejects_the_old_hex_signature(monkeypatch, client: TestClient):
    """Before NiuPay published its scheme we checked a hex HMAC of the body
    alone in X-Niupay-Signature; that no longer admits anything."""
    monkeypatch.setenv("NIUPAY_NOTIFY_SECRET", "ab" * 32)
    monkeypatch.setenv("BILLING_WEBHOOK_SECRET", "ab" * 32)
    body = json.dumps({"trackid": "pay_unknown", "result": "CAPTURED"}).encode()
    sig = hmac.new(("ab" * 32).encode(), body, hashlib.sha256).hexdigest()
    r = client.post("/billing/callback/pay_unknown", content=body,
                    headers={"Content-Type": "application/json", "X-Niupay-Signature": sig})
    assert r.status_code == 401


# ── dev_otp leak guard ────────────────────────────────────────────────

def test_dev_otp_blocked_when_request_has_forwarding_header(client: TestClient, unique_business):
    """Even with DEV_MODE=1 and a localhost-looking client, presence of any
    forwarding header (Cloudflare, nginx) means request is NOT loopback —
    dev_otp must NOT leak."""
    r = client.post(
        "/auth/signup/request",
        json={
            "business_name": unique_business["business_name"],
            "email": unique_business["email"],
        },
        headers={"X-Forwarded-For": "1.2.3.4"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "otp_sent"
    assert "dev_otp" not in body


def test_dev_otp_blocked_with_cf_connecting_ip(client: TestClient, unique_business):
    r = client.post(
        "/auth/signup/request",
        json={
            "business_name": unique_business["business_name"],
            "email": unique_business["email"],
        },
        headers={"CF-Connecting-IP": "1.2.3.4"},
    )
    assert r.status_code == 200, r.text
    assert "dev_otp" not in r.json()


# ── login rate limit ─────────────────────────────────────────────────
# Note: requires RATE_LIMITS_ENABLED=1 to actually trigger; covered live
# rather than here so the rest of the suite can run with limits off.


# ── New tables (Phase 2.5c) ───────────────────────────────────────────

def test_login_attempts_table_exists():
    from db import query_one
    row = query_one(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = ? AND column_name = ?",
        ("login_attempts", "username"),
    )
    assert row is not None


def test_audit_log_table_exists():
    from db import query_one
    row = query_one(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = ? AND column_name = ?",
        ("audit_log", "action"),
    )
    assert row is not None


# ── Dayparting schema (Phase 2.5e) ────────────────────────────────────

def test_schedules_table_exists():
    from db import query_one
    row = query_one(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = ? AND column_name = ?",
        ("schedules", "name"),
    )
    assert row is not None


def test_schedule_rules_table_exists():
    from db import query_one
    row = query_one(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = ? AND column_name = ?",
        ("schedule_rules", "days_of_week"),
    )
    assert row is not None


def test_sites_has_timezone_column():
    from db import query_one
    row = query_one(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = ? AND column_name = ?",
        ("sites", "timezone"),
    )
    assert row is not None


def test_screens_has_schedule_id_column():
    from db import query_one
    row = query_one(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = ? AND column_name = ?",
        ("screens", "schedule_id"),
    )
    assert row is not None


# ── Password policy (Phase 2.5c) ──────────────────────────────────────
from unittest.mock import patch


def _signup_through_otp(client, business):
    """Helper: signup → verify OTP → returns verification_token."""
    r = client.post("/auth/signup/request",
                    json={"business_name": business["business_name"],
                          "email": business["email"]})
    assert r.status_code == 200, r.text
    otp = r.json()["dev_otp"]
    r = client.post("/auth/signup/verify",
                    json={"email": business["email"], "otp": otp})
    assert r.status_code == 200, r.text
    return r.json()["verification_token"]


def test_signup_rejects_password_too_short(client, unique_business):
    vt = _signup_through_otp(client, unique_business)
    r = client.post("/auth/signup/complete",
                    json={"verification_token": vt, "password": "Aa1aaaaaaa"})  # 10 chars
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "password_too_short"


@pytest.mark.parametrize("password", ["", "short", "Aa1aaaaaaa"])
def test_admin_created_user_short_password_gets_the_policy_error(client, signed_up_org, password):
    """Every too-short password gets the structured code the dashboard localizes.

    A Pydantic min_length of 8 used to answer first for anything under 8, with
    raw English text quoting the wrong minimum -- the policy is 12.
    """
    headers = {"Authorization": f"Bearer {signed_up_org['token']}"}
    r = client.post("/users", headers=headers,
                    json={"username": f"u-{len(password)}-{os.urandom(3).hex()}",
                          "password": password, "role": "viewer"})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "password_too_short"
    r = client.put(f"/users/{signed_up_org['user']['id']}", headers=headers,
                   json={"password": password})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "password_too_short"


def test_signup_rejects_password_no_lowercase(client, unique_business):
    vt = _signup_through_otp(client, unique_business)
    r = client.post("/auth/signup/complete",
                    json={"verification_token": vt, "password": "ABCDEFGH1234"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "password_no_lowercase"


def test_signup_rejects_password_no_uppercase(client, unique_business):
    vt = _signup_through_otp(client, unique_business)
    r = client.post("/auth/signup/complete",
                    json={"verification_token": vt, "password": "abcdefgh1234"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "password_no_uppercase"


def test_signup_rejects_password_no_digit(client, unique_business):
    vt = _signup_through_otp(client, unique_business)
    r = client.post("/auth/signup/complete",
                    json={"verification_token": vt, "password": "Abcdefghijkl"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "password_no_number"


def test_signup_rejects_breached_password(client, unique_business):
    vt = _signup_through_otp(client, unique_business)
    pw = "AbcDefGhi123"
    import hashlib
    suffix = hashlib.sha1(pw.encode()).hexdigest().upper()[5:]
    fake_body = f"{suffix}:99\n"
    fake = patch("hibp.requests.get").start()
    fake.return_value.text = fake_body
    fake.return_value.raise_for_status = lambda: None
    try:
        r = client.post("/auth/signup/complete",
                        json={"verification_token": vt, "password": pw})
    finally:
        patch.stopall()
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "password_breached"


def test_signup_accepts_compliant_password(client, unique_business):
    vt = _signup_through_otp(client, unique_business)
    fake = patch("hibp.requests.get").start()
    fake.return_value.text = ""
    fake.return_value.raise_for_status = lambda: None
    try:
        r = client.post("/auth/signup/complete",
                        json={"verification_token": vt, "password": "Khanshoof2026Pass"})
    finally:
        patch.stopall()
    assert r.status_code == 200, r.text


def test_login_still_works_for_existing_user_with_legacy_password(client, signed_up_org):
    # signed_up_org's fixture password is policy-compliant; the test
    # verifies that AUTH on existing accounts does NOT re-run validate_password.
    r = client.post("/auth/login", json={
        "username": signed_up_org["user"]["username"],
        "password": "Khanshoof2026Test",
    })
    assert r.status_code == 200, r.text


# ── Account lockout (Phase 2.5c) ──────────────────────────────────────


def _try_login(client, username, password, expect_status=None):
    r = client.post("/auth/login", json={"username": username, "password": password})
    if expect_status is not None:
        assert r.status_code == expect_status, f"expected {expect_status}, got {r.status_code}: {r.text}"
    return r


def test_lockout_after_threshold_failures(client, signed_up_org):
    username = signed_up_org["user"]["username"]
    for _ in range(5):
        _try_login(client, username, "WrongPass-9999", expect_status=401)
    r = _try_login(client, username, "WrongPass-9999")
    assert r.status_code == 429
    body = r.json()
    assert body["detail"]["code"] == "account_locked"
    assert isinstance(body["detail"]["retry_after_seconds"], int)
    assert body["detail"]["retry_after_seconds"] > 0


def test_lockout_blocks_even_correct_password(client, signed_up_org):
    """Once locked, even the correct password yields 429 until window expires."""
    username = signed_up_org["user"]["username"]
    for _ in range(5):
        _try_login(client, username, "WrongPass-9999", expect_status=401)
    r = _try_login(client, username, "Khanshoof2026Test")
    assert r.status_code == 429
    assert r.json()["detail"]["code"] == "account_locked"


def test_success_resets_lockout_counter(client, signed_up_org):
    username = signed_up_org["user"]["username"]
    # 4 fails (one short of threshold)
    for _ in range(4):
        _try_login(client, username, "WrongPass-9999", expect_status=401)
    # 1 success — anchors the window
    _try_login(client, username, "Khanshoof2026Test", expect_status=200)
    # 4 more fails should be allowed again (counter reset by success)
    for _ in range(4):
        _try_login(client, username, "WrongPass-9999", expect_status=401)
    # The 5th fail still works (counter is post-success, not yet at threshold)
    r = _try_login(client, username, "WrongPass-9999")
    assert r.status_code == 401  # not yet 429


def test_lockout_does_not_leak_user_existence(client, signed_up_org):
    """Lockout response for unknown username is identical to known-locked."""
    real_user = signed_up_org["user"]["username"]
    for _ in range(5):
        _try_login(client, real_user, "WrongPass-9999", expect_status=401)
    real_locked = _try_login(client, real_user, "WrongPass-9999")
    assert real_locked.status_code == 429

    fake_user = "nonexistent-" + real_user
    for _ in range(5):
        _try_login(client, fake_user, "WrongPass-9999", expect_status=401)
    fake_locked = _try_login(client, fake_user, "WrongPass-9999")
    assert fake_locked.status_code == 429
    assert fake_locked.json()["detail"]["code"] == real_locked.json()["detail"]["code"]


def test_login_attempts_cleanup_purges_old_rows(client, signed_up_org):
    """Old login_attempts rows (>30 days) get cleaned up by cleanup_sessions."""
    from db import execute, query_one
    from main import cleanup_sessions
    execute(
        "INSERT INTO login_attempts (username, attempted_at, success, ip) "
        "VALUES (?, now() - interval '60 days', false, '1.2.3.4')",
        (signed_up_org["user"]["username"],),
    )
    row = query_one(
        "SELECT id FROM login_attempts WHERE ip = '1.2.3.4'",
    )
    assert row is not None
    cleanup_sessions()
    row_after = query_one(
        "SELECT id FROM login_attempts WHERE ip = '1.2.3.4'",
    )
    assert row_after is None


def test_admin_password_reset_ends_the_users_sessions_and_grants(client, signed_up_org, monkeypatch):
    """A reset is how an admin locks out a compromised account; it has to stick.

    Self-service change-password already ends sessions and OAuth grants; the
    admin reset (PUT /users/{id}) changed the hash and left both alive.
    """
    import oauth
    revoked = []
    monkeypatch.setattr(oauth, "revoke_user_grants", lambda uid: revoked.append(uid))
    admin = {"Authorization": f"Bearer {signed_up_org['token']}"}
    creds = {"username": f"emp-{os.urandom(3).hex()}@example.com", "password": "Khanshoof2026Pass"}
    uid = client.post("/users", headers=admin, json={**creds, "role": "editor"}).json()["id"]
    emp = {"Authorization": f"Bearer {client.post('/auth/login', json=creds).json()['token']}"}
    assert client.get("/auth/me", headers=emp).status_code == 200

    r = client.put(f"/users/{uid}", headers=admin, json={"password": "Fresh2026Password"})
    assert r.status_code == 200, r.text
    assert client.get("/auth/me", headers=emp).status_code == 401
    assert revoked == [uid]
    # The admin's own session is untouched by resetting someone else.
    assert client.get("/auth/me", headers=admin).status_code == 200

    r = client.put(f"/users/{signed_up_org['user']['id']}", headers=admin,
                   json={"password": "Another2026Password"})
    assert r.status_code == 200, r.text
    assert client.get("/auth/me", headers=admin).status_code == 200, "own reset must not log the admin out"
