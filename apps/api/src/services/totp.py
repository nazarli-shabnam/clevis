"""RFC 6238 time-based one-time passwords (SHA-1, 6 digits, 30 s) and single-use recovery codes (#1509).

Standard library only: the algorithm is a dozen lines and every authenticator app speaks it. The secret is stored
Fernet-encrypted (``JOB_SECRET_KEY``); recovery codes are stored only as SHA-256 hashes: each is 80 random bits, far past
what an offline guess of an unsalted fast hash can reach, so no slow KDF is needed."""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from src.core._crypto import decrypt_job_token, encrypt_job_token
from src.core.config import settings

STEP_SECONDS = 30
DIGITS = 6
RECOVERY_CODE_COUNT = 10
_ISSUER = "Clevis"


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def seal(secret: str) -> str:
    return encrypt_job_token(secret, settings.job_secret_key.get_secret_value())


def unseal(sealed: str) -> str:
    return decrypt_job_token(sealed, settings.job_secret_key.get_secret_value())


def _code_at(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def current_step(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def verify(secret: str, code: str, *, after_step: int | None = None, now: float | None = None) -> int | None:
    """The step ``code`` is valid for (this one or one either side, for clock drift), or None. A step at or
    before ``after_step`` (the newest already accepted) is refused, so a code works once."""
    code = "".join(code.split())
    # isdigit() alone also accepts digits of other scripts, which compare_digest() raises a TypeError for.
    if len(code) != DIGITS or not (code.isascii() and code.isdigit()):
        return None
    here = current_step(now)
    for step in (here, here - 1, here + 1):
        if after_step is not None and step <= after_step:
            continue
        if hmac.compare_digest(_code_at(secret, step), code):
            return step
    return None


def otpauth_uri(secret: str, account: str) -> str:
    label = quote(f"{_ISSUER}:{account}", safe="")
    return f"otpauth://totp/{label}?secret={secret}&issuer={_ISSUER}&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}"


def new_recovery_codes() -> list[str]:
    """Ten codes shown once, as ``xxxxx-xxxxx-xxxxx-xxxxx`` (80 random bits each)."""
    out = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = secrets.token_hex(10)
        out.append("-".join(raw[i : i + 5] for i in range(0, 20, 5)))
    return out


def hash_recovery(code: str) -> str:
    return hashlib.sha256("".join(code.lower().split()).replace("-", "").encode()).hexdigest()


def consume_recovery(hashes: list[str] | None, code: str) -> list[str] | None:
    """The hashes left after ``code`` is used, or None when it is not one of them."""
    wanted = hash_recovery(code)
    for h in hashes or []:
        if hmac.compare_digest(h, wanted):
            return [x for x in hashes if x != h]
    return None
