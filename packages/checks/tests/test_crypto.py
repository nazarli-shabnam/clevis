"""Round-trip and backward-compatibility tests for token encryption (checks.crypto)."""

import base64
import hashlib

import pytest
from cryptography.fernet import Fernet, InvalidToken

from checks.crypto import decrypt_job_token, encrypt_job_token

_KEY = "test-job-secret-key"


def _legacy_encrypt(token: str, key: str) -> str:
    """Legacy unsalted SHA-256 derivation, to prove old ciphertext still decrypts."""
    derived = base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest())
    return Fernet(derived).encrypt(token.encode()).decode()


def test_round_trip_new_format():
    encrypted = encrypt_job_token("ghp_supersecret", _KEY)
    assert encrypted.startswith("v2:")
    assert decrypt_job_token(encrypted, _KEY) == "ghp_supersecret"


def test_decrypts_legacy_unprefixed_ciphertext():
    legacy_ciphertext = _legacy_encrypt("ghp_oldtoken", _KEY)
    assert decrypt_job_token(legacy_ciphertext, _KEY) == "ghp_oldtoken"


def test_wrong_key_fails_new_format():
    encrypted = encrypt_job_token("ghp_supersecret", _KEY)
    with pytest.raises(InvalidToken):
        decrypt_job_token(encrypted, "wrong-key")


def test_wrong_key_fails_legacy_format():
    with pytest.raises(InvalidToken):
        decrypt_job_token(_legacy_encrypt("ghp_oldtoken", _KEY), "wrong-key")


def test_the_v2_key_is_derived_once_per_key_not_on_every_call(monkeypatch):
    from checks import crypto

    monkeypatch.delenv("JOB_SECRET_KEY_PREVIOUS", raising=False)  # a retired key would add derivations
    crypto._fernet_v2.cache_clear()
    calls = []
    real = crypto.PBKDF2HMAC

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(crypto, "PBKDF2HMAC", counting)
    for i in range(3):
        assert decrypt_job_token(encrypt_job_token(f"ghp_{i}", _KEY), _KEY) == f"ghp_{i}"
    assert len(calls) == 1
    # A different key still gets its own derivation (and so cannot decrypt the first key's ciphertext).
    with pytest.raises(InvalidToken):
        decrypt_job_token(encrypt_job_token("ghp_x", _KEY), "another-key")
    assert len(calls) == 2


def test_a_value_written_with_a_retired_key_still_decrypts_while_it_is_listed(monkeypatch):
    old = encrypt_job_token("ghp_before_rotation", "old-key")
    monkeypatch.delenv("JOB_SECRET_KEY_PREVIOUS", raising=False)  # an inherited retired key would make this decrypt
    with pytest.raises(InvalidToken):
        decrypt_job_token(old, "new-key")
    monkeypatch.setenv("JOB_SECRET_KEY_PREVIOUS", "older-key, old-key")
    assert decrypt_job_token(old, "new-key") == "ghp_before_rotation"
    assert decrypt_job_token(_legacy_encrypt("ghp_legacy", "old-key"), "new-key") == "ghp_legacy"


def test_new_values_are_always_encrypted_with_the_current_key(monkeypatch):
    monkeypatch.setenv("JOB_SECRET_KEY_PREVIOUS", "old-key")
    fresh = encrypt_job_token("ghp_new", "new-key")
    monkeypatch.delenv("JOB_SECRET_KEY_PREVIOUS")
    assert decrypt_job_token(fresh, "new-key") == "ghp_new"


def test_a_key_that_is_neither_current_nor_retired_still_fails(monkeypatch):
    monkeypatch.setenv("JOB_SECRET_KEY_PREVIOUS", "old-key,")
    with pytest.raises(InvalidToken):
        decrypt_job_token(encrypt_job_token("ghp_x", "unrelated-key"), "new-key")


def test_a_retired_key_that_equals_the_current_one_is_not_tried_again(monkeypatch):
    """Listing the current key in JOB_SECRET_KEY_PREVIOUS (easy to do mid-rotation) must still fail cleanly."""
    monkeypatch.setenv("JOB_SECRET_KEY_PREVIOUS", "new-key, new-key")
    with pytest.raises(InvalidToken):
        decrypt_job_token(encrypt_job_token("ghp_x", "unrelated-key"), "new-key")
    assert decrypt_job_token(encrypt_job_token("ghp_y", "new-key"), "new-key") == "ghp_y"
