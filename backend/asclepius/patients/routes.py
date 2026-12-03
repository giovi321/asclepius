"""Patient API routes."""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import aiosqlite
from asclepius.auth.session import get_current_user
from asclepius.config import get_config
from asclepius.db.connection import get_db
from asclepius.patients.service import (
    check_patient_access,
    get_patients_for_user,
    slugify,
    unique_patient_slug,
)

router = APIRouter()


class PatientCreate(BaseModel):
    display_name: str
    date_of_birth: str | None = None
    sex: str | None = None


class PatientUpdate(BaseModel):
    display_name: str | None = None
    date_of_birth: str | None = None
    sex: str | None = None


class PatientSummary(BaseModel):
    id: int
    slug: str
    display_name: str
    date_of_birth: str | None = None
    sex: str | None = None
    created_at: str | None = None
    role: str | None = None


class PatientDetail(PatientSummary):
    document_count: int = 0


class PatientDeleteResponse(BaseModel):
    status: str
    patient_id: int


@router.get("", response_model=list[PatientSummary])
async def list_patients(
    current_user: dict = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    return await get_patients_for_user(db, current_user["id"], user_role=current_user.get("role"))


@router.get("/{patient_id}", response_model=PatientDetail)
async def get_patient(
    patient_id: int,
    current_user: dict = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Get a single patient's details."""
    if current_user.get("role") == "admin":
        role = "admin"
    else:
        role = await check_patient_access(db, current_user["id"], patient_id)
        if not role:
            raise HTTPException(status_code=403, detail="No access to this patient")

    cursor = await db.execute(
        """SELECT id, slug, display_name, date_of_birth, sex, created_at
           FROM patients WHERE id = ?""",
        (patient_id,),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Patient not found")

    patient = dict(row)
    patient["role"] = role

    # Get document count
    cursor = await db.execute("SELECT COUNT(*) FROM documents WHERE patient_id = ?", (patient_id,))
    patient["document_count"] = (await cursor.fetchone())[0]

    return patient


@router.post("", status_code=201, response_model=PatientSummary)
async def create_patient(
    body: PatientCreate,
    current_user: dict = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    # display_name is what the user sees; slug is an internal handle used for
    # folder names and joins, and must be globally unique. When two users
    # independently add "Mario Rossi" we auto-disambiguate the slug so both
    # succeed; display_name can freely repeat.
    base = slugify(body.display_name) or "patient"
    slug = await unique_patient_slug(db, base)
    config = get_config()

    # Create patient directory
    patient_dir = Path(config.vault.patients_path) / slug
    patient_dir.mkdir(parents=True, exist_ok=True)

    try:
        cursor = await db.execute(
            """INSERT INTO patients (slug, display_name, date_of_birth, sex)
               VALUES (?, ?, ?, ?)""",
            (slug, body.display_name, body.date_of_birth, body.sex),
        )
        patient_id = cursor.lastrowid

        # Grant owner access
        await db.execute(
            "INSERT INTO user_patient_access (user_id, patient_id, role) VALUES (?, ?, 'owner')",
            (current_user["id"], patient_id),
        )
        await db.commit()
    except aiosqlite.IntegrityError:
        # Shouldn't happen given unique_patient_slug above, but if there's a
        # race between two simultaneous creates, surface a clean 409.
        raise HTTPException(status_code=409, detail="Patient slug already exists")

    return {
        "id": patient_id,
        "slug": slug,
        "display_name": body.display_name,
        "date_of_birth": body.date_of_birth,
        "sex": body.sex,
        "role": "owner",
    }


@router.patch("/{patient_id}", response_model=PatientSummary)
async def update_patient(
    patient_id: int,
    body: PatientUpdate,
    current_user: dict = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    # Admins have implicit owner access to every patient.
    if current_user.get("role") != "admin":
        role = await check_patient_access(db, current_user["id"], patient_id)
        if not role:
            raise HTTPException(status_code=403, detail="No access to this patient")
        if role != "owner":
            raise HTTPException(status_code=403, detail="Only owners can edit patient info")

    updates = {}
    for field in ("display_name", "date_of_birth", "sex"):
        value = getattr(body, field, None)
        if value is not None:
            updates[field] = value

    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [patient_id]
    await db.execute(f"UPDATE patients SET {set_clause} WHERE id = ?", values)
    await db.commit()

    cursor = await db.execute(
        """SELECT id, slug, display_name, date_of_birth, sex
           FROM patients WHERE id = ?""",
        (patient_id,),
    )
    row = await cursor.fetchone()
    return dict(row)


@router.delete("/{patient_id}", response_model=PatientDeleteResponse)
async def delete_patient(
    patient_id: int,
    current_user: dict = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Delete a patient and disassociate their documents."""
    # Admins have implicit owner access to every patient.
    if current_user.get("role") != "admin":
        role = await check_patient_access(db, current_user["id"], patient_id)
        if not role:
            raise HTTPException(status_code=403, detail="No access to this patient")
        if role != "owner":
            raise HTTPException(status_code=403, detail="Only owners can delete patients")

    # One transaction: either every dependent row is handled and the
    # patient is gone, or nothing changes. Documents are kept but
    # unassigned (as before); the patient's extracted records cannot be
    # unassigned (patient_id is NOT NULL) and are deleted with the patient.
    # Without this the lab_results / encounters / ... foreign keys made
    # the final DELETE fail with a 500.
    try:
        await db.execute(
            "UPDATE documents SET event_id = NULL "
            "WHERE event_id IN (SELECT id FROM medical_events WHERE patient_id = ?)",
            (patient_id,),
        )
        await db.execute(
            "UPDATE documents SET patient_id = NULL, updated_at = CURRENT_TIMESTAMP "
            "WHERE patient_id = ?",
            (patient_id,),
        )
        for table in (
            "lab_results",
            "encounters",
            "medications",
            "vaccinations",
            "imaging_studies",
            "chat_history",
        ):
            await db.execute(f"DELETE FROM {table} WHERE patient_id = ?", (patient_id,))
        await db.execute(
            "UPDATE invoice_items SET patient_id = NULL WHERE patient_id = ?", (patient_id,)
        )
        # medical_events, document_shares and user_patient_access cascade.
        await db.execute("DELETE FROM user_patient_access WHERE patient_id = ?", (patient_id,))
        await db.execute("DELETE FROM patients WHERE id = ?", (patient_id,))
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return {"status": "deleted", "patient_id": patient_id}
