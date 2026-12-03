"""At-rest protection for share secrets that must stay recoverable.

Two share values have to be read back in clear by the admin: the URL
token (so the admin can copy the link again) and a manual-delivery OTP
(so the admin can read it to the doctor). They are stored encrypted with
a key derived from ``ASCLEPIUS_SECRET_KEY``, so a copy of the database
file alone (a backup, a stray export) does not yield a working share
link or code.

OTP verification uses a keyed hash (:func:`otp_digest`) for the same
reason: an unsalted SHA-256 of a 6-digit code is reversed by trying all
10^6 candidates.

Leaf module: depends only on config, so other share modules can import
it without a cycle.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging

from cryptography.fernet import Fernet, InvalidToken

from asclepius.config import get_config

logger = logging.getLogger(__name__)

_ENC_PREFIX = "enc:v1:"
_FERNET_CONTEXT = b"asclepius-share-at-rest-v1"
_OTP_CONTEXT = b"asclepius-share-otp-v1"


def _derive(context: bytes) -> bytes:
    secret = get_config().auth.secret_key.encode("utf-8")
    return hmac.new(secret, context, hashlib.sha256).digest()


def _fernet() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(_derive(_FERNET_CONTEXT)))


def encrypt_secret(raw: str | None) -> str | None:
    """Encrypt a recoverable share secret for storage. ``None`` passes through."""
    if raw is None:
        return None
    token = _fernet().encrypt(raw.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{token}"


def decrypt_secret(stored: str | None) -> str | None:
    """Reverse :func:`encrypt_secret`.

    Returns ``None`` for a missing value, for a legacy plaintext value
    (the migration encrypts those; anything left is treated as unusable
    rather than served), and for a value that no longer decrypts because
    the secret key changed. The admin UI already handles ``None`` by
    hiding the copy-link / read-back affordance.
    """
    if not stored or not stored.startswith(_ENC_PREFIX):
        return None
    try:
        return _fernet().decrypt(stored[len(_ENC_PREFIX) :].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        logger.warning("share secret no longer decrypts (secret key changed?)")
        return None


def is_encrypted(stored: str | None) -> bool:
    return bool(stored) and stored.startswith(_ENC_PREFIX)


def otp_digest(code: str) -> str:
    """Keyed hash of an OTP code (HMAC-SHA256 under a derived key)."""
    return hmac.new(_derive(_OTP_CONTEXT), code.encode("utf-8"), hashlib.sha256).hexdigest()
