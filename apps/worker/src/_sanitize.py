import re

from pydantic import ValidationError

# Job.result is exposed verbatim via GET /jobs; cap length and strip token-like
# fragments in case GitHub error text echoes request details.
_MAX_ERROR_LENGTH = 500
_TRUNCATION_SUFFIX = "...(truncated)"

_REDACT_PATTERNS = [
    re.compile(r"gh[oprsu]_[A-Za-z0-9]{20,}"),  # GitHub PAT/OAuth/app token prefixes
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"[Bb]earer\s+\S+"),
    re.compile(r"[Aa]uthorization:\s*\S+"),
    re.compile(r"v\d+:[A-Za-z0-9_\-=]{20,}"),  # the job payload's Fernet ciphertext (defence in depth)
]


def _validation_summary(error: ValidationError) -> str:
    """Where and why validation failed, without the offending input: pydantic's own text echoes a repr of the
    payload (`input_value=...`), which holds fragments of the job's encrypted token."""
    problems = "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'payload'}: {e['msg']}"
        for e in error.errors(include_input=False, include_url=False, include_context=False)
    )
    return f"{error.error_count()} validation error(s) for {error.title}: {problems}"


def sanitize_error(error: Exception) -> str:
    # Some exceptions carry no message (cryptography's InvalidToken); a blank reason tells the user nothing.
    text = _validation_summary(error) if isinstance(error, ValidationError) else str(error) or type(error).__name__
    for pattern in _REDACT_PATTERNS:
        text = pattern.sub("[redacted]", text)
    if len(text) > _MAX_ERROR_LENGTH:
        text = text[: _MAX_ERROR_LENGTH - len(_TRUNCATION_SUFFIX)] + _TRUNCATION_SUFFIX
    return text
