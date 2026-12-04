"""At-rest protection for share secrets that must stay recoverable.

Two share values have to be read back in clear by the admin: the URL
token (so the admin can copy the link again) and a manual-delivery OTP
(so the admin can read it to the doctor). They are stored encrypted, so
a copy of a database file alone (a backup, a stray export) does not
yield a working share link or code.

Two independent keys:

* The URL token (``token_clear``) is encrypted under a key derived from
  the core ``ASCLEPIUS_SECRET_KEY``. Only core ever reads or writes it;
  it is never exported to the share container.
* The OTP keyed hash (:func:`otp_digest`) and the encrypted manual OTP
  (``otp_clear``) use keys derived from ``ASCLEPIUS_SHARE_SECRET_KEY``.
  The share container issues and verifies codes with it, and core
  decrypts a manual code for the admin with the same key. The share
  container never holds the core key.

OTP verification uses a keyed hash for the same reason as the
encryption: an unsalted SHA-256 of a 6-digit code is reversed by trying
all 10^6 candidates. Each digest carries a short key id, so a digest
made under another key (an older ``SECRET_KEY``-based one, or before a
share key rotation) is recognised and burned instead of compared.

Leaf module: depends only on config, so other share modules can import
it without a cycle.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging

from cryptography.fernet import Fernet, InvalidToken

from asclepius.config import get_config, get_share_secret_key

logger = logging.getLogger(__name__)

_ENC_PREFIX = "enc:v1:"
_FERNET_CONTEXT = b"asclepius-share-at-rest-v1"
_OTP_CONTEXT = b"asclepius-share-otp-v1"
_KEY_ID_CONTEXT = b"asclepius-share-key-id-v1"


def _derive_from(secret: str, context: bytes) -> bytes:
    return hmac.new(secret.encode("utf-8"), context, hashlib.sha256).digest()


def _core_derive(context: bytes) -> bytes:
    return _derive_from(get_config().auth.secret_key, context)


def _share_derive(context: bytes) -> bytes:
    return _derive_from(get_share_secret_key(), context)


def _fernet_for(key: bytes) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(key))


def _encrypt(fernet: Fernet, raw: str | None) -> str | None:
    if raw is None:
        return None
    token = fernet.encrypt(raw.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{token}"


def _decrypt(fernet: Fernet, stored: str | None) -> str | None:
    if not stored or not stored.startswith(_ENC_PREFIX):
        return None
    try:
        return fernet.decrypt(stored[len(_ENC_PREFIX) :].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        logger.warning("share secret no longer decrypts (key changed?)")
        return None


# ── URL token: core key ─────────────────────────────────────────────


def encrypt_secret(raw: str | None) -> str | None:
    """Encrypt a share URL token for storage (core key). ``None`` passes
    through."""
    return _encrypt(_fernet_for(_core_derive(_FERNET_CONTEXT)), raw)


def decrypt_secret(stored: str | None) -> str | None:
    """Reverse :func:`encrypt_secret`.

    Returns ``None`` for a missing value, for a legacy plaintext value
    (the migration encrypts those; anything left is treated as unusable
    rather than served), and for a value that no longer decrypts because
    the secret key changed. The admin UI already handles ``None`` by
    hiding the copy-link / read-back affordance.
    """
    return _decrypt(_fernet_for(_core_derive(_FERNET_CONTEXT)), stored)


def is_encrypted(stored: str | None) -> bool:
    return bool(stored) and stored.startswith(_ENC_PREFIX)


# ── Manual OTP and OTP hash: share key ──────────────────────────────


def encrypt_otp_clear(raw: str | None) -> str | None:
    """Encrypt a manual-delivery OTP for the admin read-back (share key)."""
    return _encrypt(_fernet_for(_share_derive(_FERNET_CONTEXT)), raw)


def decrypt_otp_clear(stored: str | None) -> str | None:
    """Reverse :func:`encrypt_otp_clear`. ``None`` when the value is
    missing or was encrypted under another key (for example the core key
    before the share key existed): the admin view then shows no code."""
    return _decrypt(_fernet_for(_share_derive(_FERNET_CONTEXT)), stored)


def _key_id() -> str:
    return _share_derive(_KEY_ID_CONTEXT).hex()[:8]


def otp_digest(code: str) -> str:
    """Keyed hash of an OTP code: ``<key id>:<HMAC-SHA256 hex>`` under a
    key derived from the share key."""
    mac = hmac.new(_share_derive(_OTP_CONTEXT), code.encode("utf-8"), hashlib.sha256)
    return f"{_key_id()}:{mac.hexdigest()}"


def otp_digest_is_current(stored: str | None) -> bool:
    """True when ``stored`` was made by :func:`otp_digest` under the
    current share key. A digest from another key can never match, so the
    caller burns its row rather than counting attempts against it."""
    if not stored:
        return False
    kid, sep, _ = stored.partition(":")
    return bool(sep) and hmac.compare_digest(kid, _key_id())
