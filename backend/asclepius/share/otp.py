"""OTP generation, verification, and the share-level failure lockout.

``verify_otp`` is the OTP trust boundary: its attempt-counting, expiry,
and burn-on-stale-state logic is moved here verbatim. Do not make it
atomic or change the attempt logic here — that is a separate change.

OTP rows (``otps``), the failure counter and timed lock (``share_state``)
and the audit rows the daily email cap counts (``audit``) all live in the
share state store. Every helper takes the share connection, or for the
admin read-back a plain state connection.
"""

from __future__ import annotations

import hmac
from datetime import datetime

import aiosqlite

from asclepius.share.atrest import (
    decrypt_otp_clear,
    encrypt_otp_clear,
    otp_digest,
    otp_digest_is_current,
)
from asclepius.share.tokens import (
    generate_otp_code,
    in_minutes,
    utcnow_iso,
)

# ── OTP ──────────────────────────────────────────────────────────


class OtpCooldownError(Exception):
    """Raised by :func:`issue_otp` when an email-delivery share asks for
    a new OTP before the configured cooldown has elapsed. Carries the
    number of seconds the caller should wait before retrying so the
    public endpoint can surface a useful ``Retry-After`` value."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"OTP resend cooldown active; retry in {retry_after_seconds}s")
        self.retry_after_seconds = max(1, retry_after_seconds)


async def _last_otp_age_seconds(db: aiosqlite.Connection, share_id: int) -> int | None:
    """Seconds since the most recent (consumed or not) OTP for the share.

    Returns ``None`` if no OTP has ever been issued. Used for the
    email-resend cooldown check; we deliberately measure against any OTP
    (not only unconsumed ones) so that a quick consume + re-request
    cycle still respects the cooldown.
    """
    cursor = await db.execute(
        """SELECT CAST((julianday('now') - julianday(created_at)) * 86400 AS INTEGER)
             FROM otps
            WHERE share_id = ?
            ORDER BY id DESC LIMIT 1""",
        (share_id,),
    )
    row = await cursor.fetchone()
    if not row or row[0] is None:
        return None
    return int(row[0])


async def issue_otp(
    db: aiosqlite.Connection,
    *,
    share_id: int,
    ttl_minutes: int,
    delivery: str = "manual",
    cooldown_seconds: int = 0,
) -> str:
    """Generate, store, and return a fresh OTP code.

    Older unconsumed codes for this share are invalidated so only one
    pending code is ever live — prevents accidental verification of a
    code the admin already discarded.

    When ``delivery == 'email'`` the code is NOT persisted in
    ``otp_clear`` — the doctor receives it by mail and the admin's
    read-back path (``/active-otp``) returns ``None``. Closes the
    "rogue admin reads the OTP they just emailed" hole. For manual
    delivery ``otp_clear`` holds the code encrypted (see ``atrest``),
    and ``otp_hash`` is a keyed hash, so a copy of the DB alone yields
    neither the code nor a cheap way to brute-force it.

    When ``cooldown_seconds > 0`` and the previous OTP for this share
    is younger than that threshold, raises :class:`OtpCooldownError`.
    The check is skipped for ``cooldown_seconds == 0`` (current default
    for the manual flow, which has its own per-IP rate limit upstream).
    """
    if cooldown_seconds > 0:
        last_age = await _last_otp_age_seconds(db, share_id)
        if last_age is not None and last_age < cooldown_seconds:
            raise OtpCooldownError(cooldown_seconds - last_age)

    await db.execute(
        """UPDATE otps
              SET consumed_at = CURRENT_TIMESTAMP, otp_clear = NULL
            WHERE share_id = ? AND consumed_at IS NULL""",
        (share_id,),
    )
    code = generate_otp_code()
    stored_clear: str | None = None if delivery == "email" else encrypt_otp_clear(code)
    await db.execute(
        """INSERT INTO otps
              (share_id, otp_hash, otp_clear, expires_at)
           VALUES (?, ?, ?, ?)""",
        (share_id, otp_digest(code), stored_clear, in_minutes(ttl_minutes)),
    )
    await db.commit()
    return code


# ── Share-level consecutive-failure lockout ──────────────────────


async def bump_consecutive_failures(db: aiosqlite.Connection, share_id: int) -> int:
    """Increment the per-share failure counter and return the new value.

    Used by the verify-OTP path to drive the share-level lockout: every
    ``share.share_lockout_after_failed`` failures the caller locks the
    share for a while, and at ``share.share_revoke_after_failed`` it
    revokes it.
    """
    await db.execute(
        """INSERT INTO share_state (share_id, consecutive_otp_failures) VALUES (?, 1)
           ON CONFLICT(share_id) DO UPDATE
              SET consecutive_otp_failures = COALESCE(consecutive_otp_failures, 0) + 1""",
        (share_id,),
    )
    await db.commit()
    cursor = await db.execute(
        "SELECT consecutive_otp_failures FROM share_state WHERE share_id = ?",
        (share_id,),
    )
    row = await cursor.fetchone()
    return int((row[0] if row and row[0] is not None else 0))


async def reset_consecutive_failures(db: aiosqlite.Connection, share_id: int) -> None:
    """Zero the per-share failure counter and clear any timed lock — call
    on successful verify."""
    await db.execute(
        """UPDATE share_state
              SET consecutive_otp_failures = 0, otp_locked_until = NULL
            WHERE share_id = ?
              AND (consecutive_otp_failures != 0 OR otp_locked_until IS NOT NULL)""",
        (share_id,),
    )
    await db.commit()


async def lock_share_otp(db: aiosqlite.Connection, share_id: int, minutes: int) -> str:
    """Lock OTP request/verify on a share for ``minutes``. Returns the
    lock expiry (UTC ISO, same format as the other share timestamps).

    Any pending code is burned so a lock cannot be waited out with the
    same code still live.
    """
    until = in_minutes(minutes)
    await db.execute(
        """INSERT INTO share_state (share_id, otp_locked_until) VALUES (?, ?)
           ON CONFLICT(share_id) DO UPDATE SET otp_locked_until = excluded.otp_locked_until""",
        (share_id, until),
    )
    await db.execute(
        """UPDATE otps
              SET consumed_at = CURRENT_TIMESTAMP, otp_clear = NULL
            WHERE share_id = ? AND consumed_at IS NULL""",
        (share_id,),
    )
    await db.commit()
    return until


async def self_revoke_share(db: aiosqlite.Connection, share_id: int) -> None:
    """Revoke a share from the share side (failure ceiling reached).

    Sets ``share_state.self_revoked_at``, which makes the share inactive
    on the next lookup, and revokes its live sessions. Core ingests the
    flag, revokes the share in its own DB and rebuilds the export.
    """
    await db.execute(
        """INSERT INTO share_state (share_id, self_revoked_at) VALUES (?, ?)
           ON CONFLICT(share_id) DO UPDATE
              SET self_revoked_at = COALESCE(self_revoked_at, excluded.self_revoked_at)""",
        (share_id, utcnow_iso()),
    )
    await db.execute(
        """UPDATE sessions
              SET revoked_at = CURRENT_TIMESTAMP
            WHERE share_id = ? AND revoked_at IS NULL""",
        (share_id,),
    )
    await db.commit()


def otp_lock_remaining_seconds(share: dict) -> int:
    """Seconds left on a share's timed OTP lock, 0 when not locked."""
    until = share.get("otp_locked_until")
    if not until:
        return 0
    try:
        remaining = datetime.fromisoformat(str(until)) - datetime.fromisoformat(utcnow_iso())
    except ValueError:
        return 0
    return max(0, int(remaining.total_seconds()))


async def count_email_otps_today(db: aiosqlite.Connection, share_id: int) -> int:
    """Count ``otp_email_sent`` audit rows for this share in the last 24 h.

    Used to enforce ``share.email_otp_daily_cap``. SQLite's
    ``datetime('now','-1 day')`` and the state ``audit.created_at`` are
    both in UTC, so no timezone gymnastics are needed. Core keeps ingested
    audit rows in the state store for 25 h so this count stays whole.
    """
    cursor = await db.execute(
        """SELECT COUNT(*) FROM audit
            WHERE share_id = ?
              AND action = 'otp_email_sent'
              AND created_at >= datetime('now', '-1 day')""",
        (share_id,),
    )
    row = await cursor.fetchone()
    return int(row[0] if row and row[0] is not None else 0)


async def verify_otp(
    db: aiosqlite.Connection,
    *,
    share_id: int,
    code: str,
    max_attempts: int,
) -> bool:
    """Verify a code and mark it consumed on success.

    Returns True iff the code matches a non-expired, non-consumed row whose
    attempt count is below the cap. Every call (success or failure)
    increments ``attempts`` so a correct code presented after the cap also
    rejects.
    """
    cursor = await db.execute(
        """SELECT id, otp_hash, expires_at, attempts, consumed_at
             FROM otps
            WHERE share_id = ?
              AND consumed_at IS NULL
            ORDER BY id DESC LIMIT 1""",
        (share_id,),
    )
    row = await cursor.fetchone()
    if not row:
        return False
    otp_id, otp_hash, expires_at, attempts, consumed_at = row
    now = utcnow_iso()
    # A digest made under another share key (or the core key before the
    # share key existed) can never match: burn it like an expired code.
    if (
        expires_at < now
        or attempts >= max_attempts
        or consumed_at is not None
        or not otp_digest_is_current(otp_hash)
    ):
        # Burn the row regardless — no replay through stale state.
        await db.execute(
            """UPDATE otps
                  SET consumed_at = CURRENT_TIMESTAMP, otp_clear = NULL
                WHERE id = ?""",
            (otp_id,),
        )
        await db.commit()
        return False

    await db.execute(
        """UPDATE otps
              SET attempts = attempts + 1
            WHERE id = ?""",
        (otp_id,),
    )
    await db.commit()

    if not hmac.compare_digest(otp_digest(code), otp_hash):
        return False

    await db.execute(
        """UPDATE otps
              SET consumed_at = CURRENT_TIMESTAMP, otp_clear = NULL
            WHERE id = ?""",
        (otp_id,),
    )
    await db.commit()
    return True


async def get_active_otp_clear(db: aiosqlite.Connection, share_id: int) -> dict | None:
    """For the admin audit panel: return the live OTP code (if any) for a
    share, alongside its expiry. Returns ``None`` once the code is
    consumed or expired."""
    cursor = await db.execute(
        """SELECT otp_clear, expires_at, attempts
             FROM otps
            WHERE share_id = ?
              AND consumed_at IS NULL
              AND otp_clear IS NOT NULL
              AND expires_at > ?
            ORDER BY id DESC LIMIT 1""",
        (share_id, utcnow_iso()),
    )
    row = await cursor.fetchone()
    if not row:
        return None
    code = decrypt_otp_clear(row[0])
    if code is None:
        return None
    return {
        "code": code,
        "expires_at": row[1],
        "attempts": row[2],
    }
