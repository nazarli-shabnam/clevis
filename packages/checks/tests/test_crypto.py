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
