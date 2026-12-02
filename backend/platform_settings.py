"""Platform-wide settings the platform owner pastes in: NiuPay's keys.

Not per-organization. Stored encrypted (AES-256-GCM) with a key derived from
SECRET_KEY by HKDF, each value bound to its setting name, so the table alone
reveals nothing and a value can't be moved into another setting. The matching
.env variable is the fallback: when nothing is stored, or what is stored can no
longer be read because SECRET_KEY changed.

Values never leave this module except to the code that uses them. The owner's
page sees describe(): set or not, where from, and the last four characters.
"""
from __future__ import annotations

import base64
import logging
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from db import execute, query_one

logger = logging.getLogger("signage.platform_settings")

# Setting name -> the .env variable it falls back to.
SETTINGS = {
    "niupay_api_key":       "NIUPAY_API_KEY",
    "niupay_notify_secret": "NIUPAY_NOTIFY_SECRET",
    "niupay_mode":          "NIUPAY_MODE",
}

_TOKEN_PREFIX = "v1."
_HKDF_INFO = b"khanshoof platform settings v1"
# Shorter values are shown as "set" only: four characters of a short secret
# is too much of it.
_HINT_MIN_LENGTH = 12


class SettingUnreadable(Exception):
    """A stored value that does not decrypt: SECRET_KEY changed, or the row was altered."""


def _check(name: str) -> None:
    if name not in SETTINGS:
        raise KeyError(name)


def _aead() -> AESGCM:
    secret_key = os.environ.get("SECRET_KEY", "")
    if not secret_key:
        raise RuntimeError("SECRET_KEY env var must be set")
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=_HKDF_INFO).derive(secret_key.encode())
    return AESGCM(key)


def encrypt(name: str, value: str) -> str:
    _check(name)
    nonce = secrets.token_bytes(12)
    sealed = _aead().encrypt(nonce, value.encode(), name.encode())
    return _TOKEN_PREFIX + base64.urlsafe_b64encode(nonce + sealed).decode()


def decrypt(name: str, token: str) -> str:
    _check(name)
    if not token.startswith(_TOKEN_PREFIX):
        raise SettingUnreadable(name)
    try:
        raw = base64.urlsafe_b64decode(token[len(_TOKEN_PREFIX):].encode())
        return _aead().decrypt(raw[:12], raw[12:], name.encode()).decode()
    except (InvalidTag, ValueError, RuntimeError) as exc:
        raise SettingUnreadable(name) from exc


def put(name: str, value: str, *, user_id: int | None) -> None:
    token = encrypt(name, value)
    execute(
        """
        INSERT INTO platform_settings (name, value_enc, updated_at, updated_by_user_id)
        VALUES (?, ?, now(), ?)
        ON CONFLICT (name) DO UPDATE
          SET value_enc = EXCLUDED.value_enc,
              updated_at = EXCLUDED.updated_at,
              updated_by_user_id = EXCLUDED.updated_by_user_id
        """,
        (name, token, user_id),
    )


def clear(name: str) -> bool:
    """Forget the stored value, so .env applies again. False if none was stored."""
    _check(name)
    return bool(execute("DELETE FROM platform_settings WHERE name = ?", (name,)))


def _stored(name: str) -> tuple[str | None, str | None, bool]:
    """(value, updated_at, unreadable) for what the table holds."""
    row = query_one(
        "SELECT value_enc, updated_at FROM platform_settings WHERE name = ?", (name,))
    if not row:
        return None, None, False
    try:
        return decrypt(name, row["value_enc"]), row["updated_at"].isoformat(), False
    except SettingUnreadable:
        logger.warning("platform_setting_unreadable name=%s", name)
        return None, None, True


def get(name: str) -> str:
    """The value in effect: stored if readable, else .env, else ""."""
    _check(name)
    value, _, _ = _stored(name)
    if value:
        return value
    return os.environ.get(SETTINGS[name], "").strip()


def describe(name: str) -> dict:
    """What the owner's page may know about a setting: never the value."""
    _check(name)
    value, updated_at, unreadable = _stored(name)
    source = "dashboard" if value else None
    if not value:
        value = os.environ.get(SETTINGS[name], "").strip()
        source = "env" if value else None
    return {
        "set": bool(value),
        "source": source,
        "ends_with": value[-4:] if len(value) >= _HINT_MIN_LENGTH else None,
        "updated_at": updated_at,
        "unreadable": unreadable,
    }
