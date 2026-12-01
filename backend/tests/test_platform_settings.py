"""Platform-wide settings the owner pastes in (NiuPay's keys): encrypted at rest.

The table holds ciphertext only. The key comes from SECRET_KEY, each value is
bound to its own setting name, and .env is the fallback when nothing is stored
or what is stored can no longer be read.
"""
import pytest

import platform_settings as ps
from db import execute, query_one

KEY = "live-api-key-0123456789abcdefWXYZ"


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-fixed")
    monkeypatch.delenv("NIUPAY_API_KEY", raising=False)
    execute("DELETE FROM platform_settings")
    yield
    execute("DELETE FROM platform_settings")


# ── Encryption ────────────────────────────────────────────────────────

def test_a_value_decrypts_to_what_was_encrypted():
    token = ps.encrypt("niupay_api_key", KEY)
    assert ps.decrypt("niupay_api_key", token) == KEY


def test_ciphertext_hides_the_value_and_differs_every_time():
    a = ps.encrypt("niupay_api_key", KEY)
    b = ps.encrypt("niupay_api_key", KEY)
    assert KEY not in a and "WXYZ" not in a
    assert a != b


def test_a_value_cannot_be_moved_to_another_setting():
    token = ps.encrypt("niupay_api_key", KEY)
    with pytest.raises(ps.SettingUnreadable):
        ps.decrypt("niupay_notify_secret", token)


def test_a_changed_secret_key_makes_old_values_unreadable(monkeypatch):
    token = ps.encrypt("niupay_api_key", KEY)
    monkeypatch.setenv("SECRET_KEY", "another-secret-key")
    with pytest.raises(ps.SettingUnreadable):
        ps.decrypt("niupay_api_key", token)


def test_tampered_ciphertext_is_unreadable():
    token = ps.encrypt("niupay_api_key", KEY)
    flipped = token[:-2] + ("A" if token[-2] != "A" else "B") + token[-1]
    with pytest.raises(ps.SettingUnreadable):
        ps.decrypt("niupay_api_key", flipped)
    with pytest.raises(ps.SettingUnreadable):
        ps.decrypt("niupay_api_key", "not a token")


def test_no_secret_key_refuses_to_encrypt(monkeypatch):
    monkeypatch.delenv("SECRET_KEY")
    with pytest.raises(RuntimeError):
        ps.encrypt("niupay_api_key", KEY)


# ── Storage and lookup ────────────────────────────────────────────────

def test_put_stores_ciphertext_only():
    ps.put("niupay_api_key", KEY, user_id=None)
    row = query_one("SELECT * FROM platform_settings WHERE name = 'niupay_api_key'")
    assert row is not None
    assert all(KEY not in str(v) for v in row.values())


def test_a_stored_value_wins_over_env(monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", "from-env")
    ps.put("niupay_api_key", KEY, user_id=None)
    assert ps.get("niupay_api_key") == KEY


def test_env_is_the_fallback(monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", " from-env ")
    assert ps.get("niupay_api_key") == "from-env"


def test_nothing_anywhere_is_empty():
    assert ps.get("niupay_api_key") == ""


def test_put_twice_keeps_the_latest():
    ps.put("niupay_api_key", "first-key-000000", user_id=None)
    ps.put("niupay_api_key", KEY, user_id=None)
    assert ps.get("niupay_api_key") == KEY


def test_an_unreadable_stored_value_falls_back_to_env(monkeypatch):
    ps.put("niupay_api_key", KEY, user_id=None)
    monkeypatch.setenv("SECRET_KEY", "another-secret-key")
    monkeypatch.setenv("NIUPAY_API_KEY", "from-env")
    assert ps.get("niupay_api_key") == "from-env"


def test_clear_goes_back_to_env(monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", "from-env")
    ps.put("niupay_api_key", KEY, user_id=None)
    assert ps.clear("niupay_api_key") is True
    assert ps.get("niupay_api_key") == "from-env"
    assert ps.clear("niupay_api_key") is False


def test_unknown_setting_names_are_refused():
    with pytest.raises(KeyError):
        ps.get("anything_else")
    with pytest.raises(KeyError):
        ps.put("anything_else", "x", user_id=None)


# ── What the owner's page may see ─────────────────────────────────────

def test_describe_a_stored_value_shows_only_its_last_four():
    ps.put("niupay_api_key", KEY, user_id=None)
    d = ps.describe("niupay_api_key")
    assert d["set"] is True and d["source"] == "dashboard"
    assert d["ends_with"] == "WXYZ"
    assert d["updated_at"]
    assert d["unreadable"] is False
    assert KEY not in str(d)


def test_describe_an_env_value(monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", "env-key-00000000abcd")
    d = ps.describe("niupay_api_key")
    assert d == {"set": True, "source": "env", "ends_with": "abcd",
                 "updated_at": None, "unreadable": False}


def test_describe_nothing_set():
    assert ps.describe("niupay_api_key") == {
        "set": False, "source": None, "ends_with": None, "updated_at": None, "unreadable": False}


def test_describe_never_shows_part_of_a_short_value(monkeypatch):
    monkeypatch.setenv("NIUPAY_API_KEY", "short")
    assert ps.describe("niupay_api_key")["ends_with"] is None


def test_describe_flags_an_unreadable_stored_value(monkeypatch):
    ps.put("niupay_api_key", KEY, user_id=None)
    monkeypatch.setenv("SECRET_KEY", "another-secret-key")
    d = ps.describe("niupay_api_key")
    assert d["unreadable"] is True
    assert d["set"] is False and d["source"] is None
