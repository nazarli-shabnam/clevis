import base64
import functools
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_PBKDF2_SALT = b"clevis-job-token-fernet-v2"
_PBKDF2_ITERATIONS = 480_000
_V2_PREFIX = "v2:"


def _legacy_fernet(raw_key: str) -> Fernet:
    derived = base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode()).digest())
    return Fernet(derived)


# Deriving the key costs 480k PBKDF2 rounds (a few hundred ms), and every encrypt/decrypt needs it; the key
# is fixed for the life of the process, so derive it once. The bound leaves room for the current key and a few retired ones (JOB_SECRET_KEY_PREVIOUS).
@functools.lru_cache(maxsize=8)
def _fernet_v2(raw_key: str) -> Fernet:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=_PBKDF2_SALT, iterations=_PBKDF2_ITERATIONS)
    derived = base64.urlsafe_b64encode(kdf.derive(raw_key.encode()))
    return Fernet(derived)


def encrypt_job_token(token: str, key: str) -> str:
    return _V2_PREFIX + _fernet_v2(key).encrypt(token.encode()).decode()


def _decrypt_with(encrypted: str, key: str) -> str:
    if encrypted.startswith(_V2_PREFIX):
        return _fernet_v2(key).decrypt(encrypted[len(_V2_PREFIX):].encode()).decode()
    return _legacy_fernet(key).decrypt(encrypted.encode()).decode()


def previous_keys() -> tuple[str, ...]:
    """Keys retired by a rotation, from JOB_SECRET_KEY_PREVIOUS (comma-separated, newest first). They are only
    ever used to decrypt: everything is encrypted with the current key."""
    return tuple(k for k in (part.strip() for part in os.environ.get("JOB_SECRET_KEY_PREVIOUS", "").split(",")) if k)


def decrypt_job_token(encrypted: str, key: str) -> str:
    """Decrypt with `key`, else with a retired key (see previous_keys), so values written before a rotation keep
    working until they are re-encrypted. Raises InvalidToken when no key opens the value."""
    try:
        return _decrypt_with(encrypted, key)
    except InvalidToken as error:
        for old in previous_keys():
            if old == key:
                continue
            try:
                return _decrypt_with(encrypted, old)
            except InvalidToken:
                continue
        raise error
