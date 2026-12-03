"""First-start setup wizard API routes (no auth required).

These endpoints are only meaningful when the DB contains zero users. After
the first successful ``/complete`` call the wizard is disabled (guarded
server-side, not just in the UI).

Claiming the first admin account needs a setup token, so whoever reaches
a freshly deployed instance first cannot take it over. The token is
``ASCLEPIUS_SETUP_TOKEN`` when set, otherwise a random one printed to the
core container's log at startup while the database has no users. A
populated database never asks for it.
"""

import hmac
import logging
import os
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

import aiosqlite
from asclepius.auth.cookies import set_auth_cookie
from asclepius.auth.session import COOKIE_NAME, create_session, hash_password
from asclepius.config import get_config
from asclepius.db.connection import get_db
from asclepius.patients.service import slugify

router = APIRouter()
logger = logging.getLogger(__name__)

_generated_token: str | None = None


def setup_token() -> str:
    """The token ``/complete`` requires: env override or a per-process random one."""
    global _generated_token
    configured = os.environ.get("ASCLEPIUS_SETUP_TOKEN", "").strip()
    if configured:
        return configured
    if _generated_token is None:
        _generated_token = secrets.token_urlsafe(18)
    return _generated_token


async def announce_setup_token_if_needed(db: aiosqlite.Connection) -> None:
    """Log the setup token at startup when the wizard is still open."""
    cursor = await db.execute("SELECT COUNT(*) FROM users")
    if (await cursor.fetchone())[0] > 0:
        return
    if os.environ.get("ASCLEPIUS_SETUP_TOKEN", "").strip():
        logger.warning("Setup wizard is open: use the ASCLEPIUS_SETUP_TOKEN value to finish it.")
        return
    logger.warning(
        "Setup wizard is open. Setup token (needed to create the first admin): %s",
        setup_token(),
    )


class SetupRequest(BaseModel):
    # Account
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=1024)
    display_name: str = Field(min_length=0, max_length=200)
    # Patient — kept minimal since DOB + sex are the only fields that feed
    # downstream LLM extraction; see schema.sql for the patients columns.
    patient_name: str = Field(min_length=0, max_length=200)
    patient_date_of_birth: str | None = Field(default=None, max_length=40)
    patient_sex: str | None = Field(default=None, max_length=20)
    # One-time setup token from the core container log (or
    # ASCLEPIUS_SETUP_TOKEN).
    setup_token: str = Field(default="", max_length=200)


@router.get("/status")
async def setup_status(db: aiosqlite.Connection = Depends(get_db)):
    """Check if initial setup is needed (no users exist)."""
    cursor = await db.execute("SELECT COUNT(*) FROM users")
    count = (await cursor.fetchone())[0]
    return {"needs_setup": count == 0, "token_required": count == 0}


@router.post("/complete")
async def setup_complete(
    body: SetupRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
):
    """Create the first admin user and first patient."""
    config = get_config()
    if not body.username.strip() or not body.password.strip():
        raise HTTPException(status_code=400, detail="Username and password are required")
    if len(body.password) < config.auth.min_password_length:
        raise HTTPException(
            status_code=400,
            detail=f"Password must be at least {config.auth.min_password_length} characters",
        )

    # Cheap pre-check so a populated install answers as before.
    cursor = await db.execute("SELECT COUNT(*) FROM users")
    if (await cursor.fetchone())[0] > 0:
        raise HTTPException(status_code=400, detail="Setup already completed")
    if not hmac.compare_digest(body.setup_token.strip().encode(), setup_token().encode()):
        raise HTTPException(
            status_code=403,
            detail="Invalid setup token (see the asclepius-core log, or ASCLEPIUS_SETUP_TOKEN)",
        )

    patient_name = body.patient_name.strip()
    if not patient_name:
        patient_name = body.display_name.strip() or body.username.strip()
    slug = slugify(patient_name)

    # Check-and-insert in one write transaction: the conditional INSERT only
    # adds the admin while ``users`` is empty, so two concurrent requests
    # cannot both create one. The first account is always an admin.
    try:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "INSERT INTO users (username, password_hash, display_name, role) "
            "SELECT ?, ?, ?, 'admin' WHERE NOT EXISTS (SELECT 1 FROM users)",
            (
                body.username.strip(),
                hash_password(body.password),
                body.display_name.strip() or body.username.strip(),
            ),
        )
        if cursor.rowcount != 1:
            await db.rollback()
            raise HTTPException(status_code=400, detail="Setup already completed")
        user_id = cursor.lastrowid

        cursor = await db.execute(
            """INSERT INTO patients (slug, display_name, date_of_birth, sex)
               VALUES (?, ?, ?, ?)""",
            (slug, patient_name, body.patient_date_of_birth, body.patient_sex),
        )
        patient_id = cursor.lastrowid

        # Grant owner access
        await db.execute(
            "INSERT INTO user_patient_access (user_id, patient_id, role) VALUES (?, ?, 'owner')",
            (user_id, patient_id),
        )
        await db.commit()
    except HTTPException:
        raise
    except Exception:
        await db.rollback()
        raise

    patient_dir = Path(config.vault.patients_path) / slug
    patient_dir.mkdir(parents=True, exist_ok=True)

    # Create session token so user is auto-logged in
    from fastapi.responses import JSONResponse

    token = await create_session(db, user_id, request)
    response = JSONResponse(
        content={
            "ok": True,
            "user_id": user_id,
            "patient_id": patient_id,
        }
    )
    set_auth_cookie(
        response,
        COOKIE_NAME,
        token,
        config=config,
        max_age=config.auth.session_ttl_hours * 3600,
    )
    return response
