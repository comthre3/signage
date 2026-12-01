"""NiuPay KNET HTTP client.

Follows NiuPay's published guide (github.com/sreejesh-s/niupay, README):

- POST api/requestKnet starts a payment (form fields, JSON answer);
- NiuPay POSTs a signed notification to our responseUrl;
- GET api/payments is "the only answer to trust before you deliver".

The API key, the notification secret and the mode come from what the
platform owner saved on /platform.html, else from .env (platform_settings).
Never logs a key or a raw body.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Any

import httpx

import platform_settings

NIUPAY_BASE = "https://niupay.me/api"
NIUPAY_URL = f"{NIUPAY_BASE}/requestKnet"

# README: "Reject a timestamp more than 5 minutes from your clock."
SIGNATURE_MAX_SKEW_SECONDS = 300
# NiuPay waits 15 s for our answer to a notification, and the notification
# handler makes one status check: keep that check well inside the budget.
STATUS_TIMEOUT_SECONDS = 8.0


class NiuPayError(Exception):
    """The status check got no usable answer: network, 5xx, or a bad body."""


class NiuPayAuthError(NiuPayError):
    """NiuPay answered 401: the API key is wrong or missing."""


def api_key() -> str:
    return platform_settings.get("niupay_api_key")


def notify_secret() -> str:
    """NiuPay's notification secret: the key its notifications are signed with."""
    return platform_settings.get("niupay_notify_secret")


def mode() -> int:
    """1 = KNET test terminal, 2 = live. Anything else is test."""
    return 2 if platform_settings.get("niupay_mode") == "2" else 1


def create_knet_request(
    *,
    trackid: str,
    amount_kwd: int,
    response_url: str,
    success_url: str,
    error_url: str,
) -> dict[str, Any]:
    """POST to NiuPay /api/requestKnet. Returns the parsed JSON body.

    Raises httpx.HTTPStatusError on non-2xx, httpx.RequestError on network failure.
    """
    key = api_key()
    if not key:
        raise RuntimeError("no NiuPay API key configured")
    payload = {
        "apikey":      key,
        "type":        mode(),
        "trackid":     trackid,
        "amount":      f"{amount_kwd}.000",
        "language":    1,
        "responseUrl": response_url,
        "successUrl":  success_url,
        "errorUrl":    error_url,
    }
    # NiuPay expects application/x-www-form-urlencoded, NOT application/json.
    # Sending JSON returns {"status": false, "message": "The apikey field is required."}
    res = httpx.post(NIUPAY_URL, data=payload, timeout=15.0)
    res.raise_for_status()
    return res.json()


def get_payment(
    *,
    payment_id: str | None = None,
    trackid: str | None = None,
    timeout: float = STATUS_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    """GET api/payments: one payment by its paymentID, or the latest with a trackid.

    Returns the payment's `data` object, or None when NiuPay has no such
    payment (404). Raises NiuPayAuthError on 401 and NiuPayError on anything
    else that is not a clear answer, so a caller never mistakes "couldn't ask"
    for "not paid".
    """
    if (payment_id is None) == (trackid is None):
        raise ValueError("pass exactly one of payment_id, trackid")
    if payment_id is not None:
        url, params = f"{NIUPAY_BASE}/payments/{payment_id}", None
    else:
        url, params = f"{NIUPAY_BASE}/payments", {"trackid": trackid}
    key = api_key()
    if not key:
        raise NiuPayAuthError("no NiuPay API key configured")
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    try:
        res = httpx.get(url, params=params, headers=headers, timeout=timeout)
    except httpx.HTTPError as exc:
        raise NiuPayError(f"request failed: {exc.__class__.__name__}") from exc
    if res.status_code == 404:
        return None
    if res.status_code == 401:
        raise NiuPayAuthError("NiuPay rejected the API key")
    if res.status_code != 200:
        raise NiuPayError(f"HTTP {res.status_code}")
    try:
        body = res.json()
    except ValueError as exc:
        raise NiuPayError("answer is not JSON") from exc
    data = body.get("data") if isinstance(body, dict) else None
    if not (isinstance(body, dict) and body.get("status") is True and isinstance(data, dict)):
        raise NiuPayError("answer has no payment")
    return data


def verify_notification(
    raw_body: bytes,
    timestamp: str,
    signature: str,
    secret: str,
    *,
    now: float | None = None,
) -> bool:
    """Check X-NiuPay-Signature as the README specifies.

    The signature is base64 of HMAC-SHA256 over the X-NiuPay-Timestamp value,
    a ".", and the raw body, keyed with the notification secret exactly as
    given (its text, not hex-decoded). A timestamp more than five minutes from
    our clock fails even with a good signature.
    """
    if not (secret and timestamp and signature):
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((time.time() if now is None else now) - ts) > SIGNATURE_MAX_SKEW_SECONDS:
        return False
    expected = base64.b64encode(
        hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).digest()
    )
    # Bytes, not str: compare_digest raises on a non-ASCII str, and a header
    # is whatever the sender put there.
    return hmac.compare_digest(expected, signature.encode("utf-8", "surrogateescape"))
