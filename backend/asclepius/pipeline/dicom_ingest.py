"""DICOM file processing and metadata extraction."""

import hashlib
import json
import logging
import os
import re
import shutil
from pathlib import Path

import aiosqlite

from asclepius.config import AppConfig

logger = logging.getLogger(__name__)

# DICOM tag values end up in vault paths, so only shapes that are known to be
# path-safe are accepted. Modality is a DICOM code string (CS, ``CT``, ``MR``,
# ``US`` ...); StudyDate is a DA (``YYYYMMDD``); SeriesNumber an IS integer.
_MODALITY_RE = re.compile(r"^[A-Z0-9]{1,16}$")
_STUDY_DATE_RAW_RE = re.compile(r"^\d{8}$")
_STUDY_DATE_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def read_user_hint(path: Path) -> int | None:
    """Read and remove the ``.user_hint`` sidecar next to ``path``."""
    hint = Path(str(path) + ".user_hint")
    if not hint.exists():
        return None
    try:
        return int(hint.read_text().strip())
    except (ValueError, OSError):
        return None
    finally:
        hint.unlink(missing_ok=True)


def clean_modality(value: str | None) -> str | None:
    """Return ``value`` upper-cased if it is a plain DICOM code string, else None."""
    if not value:
        return None
    candidate = value.strip().upper()
    return candidate if _MODALITY_RE.match(candidate) else None


def clean_series_number(value) -> int | None:
    """Return ``SeriesNumber`` as a non-negative int, or None if it is not one."""
    if value is None:
        return None
    text = str(value).strip()
    if not text.isdigit():
        return None
    return int(text)


def study_base_path(
    *,
    patient_slug: str | None,
    study_date: str | None,
    institution: str | None,
    modality: str | None,
) -> str:
    """Canonical vault path for the study folder of a DICOM exam.

    Single source of truth for the formula. ``process_dicom`` files
    frames under this path; ``inbox_sweep`` rebuilds it to compute the
    same fallback hash when a DICOM has no StudyInstanceUID.
    """
    from asclepius.patients.service import slugify

    # Every component is re-validated here, the single source of truth for
    # the path, so no caller can hand in a ``../`` from a crafted DICOM tag.
    if study_date and not _STUDY_DATE_ISO_RE.match(study_date):
        study_date = None
    modality = clean_modality(modality)
    year = study_date[:4] if study_date else "unknown"
    facility_slug = (slugify(institution) if institution else "") or "unknown"
    study_folder_name = f"{study_date or 'unknown'}_{facility_slug}_{modality or 'unknown'}"
    if patient_slug:
        return f"patients/{patient_slug}/{year}/{study_folder_name}"
    return f"unclassified/{year}/{study_folder_name}"


def parse_dicom_pn(raw: str) -> str:
    """Convert DICOM Person Name (PN) syntax to a plain "First Last" string.

    DICOM PN is ``Family^Given^Middle^Prefix^Suffix`` (each component is
    optional; the caret separators are mandatory). pydicom returns the raw
    string verbatim, so a name like ``WUILLERET^GUILLAUME^^DR. MED.^DR. MED.``
    ends up stored exactly that way unless we parse it. We assemble
    ``Given Middle Family`` (the natural Western order), drop the prefix /
    suffix components (titles like "Dr. med." are handled by
    ``strip_doctor_title`` later), and return an empty string when the
    parse yields nothing.
    """
    if not raw:
        return ""
    # Some scanners use multiple `=` separators for ideographic / phonetic
    # forms ("Alphabetic=Ideographic=Phonetic"). We only care about the
    # alphabetic component (the first one).
    raw = raw.split("=", 1)[0]
    if "^" not in raw:
        return raw.strip()
    parts = raw.split("^")
    # Pad to 5 components so indexing is safe regardless of trailing carets.
    parts += [""] * (5 - len(parts))
    family, given, middle = parts[0].strip(), parts[1].strip(), parts[2].strip()
    pieces = [p for p in (given, middle, family) if p]
    return " ".join(pieces)


async def process_dicom(
    file_path: str,
    config: AppConfig,
    db: aiosqlite.Connection,
) -> int | None:
    """Process a DICOM file: extract metadata, organize, and write to DB.

    Returns: document ID or None on failure.
    """
    try:
        import pydicom
    except ImportError:
        logger.error("pydicom not installed, cannot process DICOM files")
        return None

    path = Path(file_path)

    # Sidecars from the upload route. ``patient_hint`` reflects an explicit
    # user choice on the upload form and should outrank whatever PatientName
    # the DICOM file carries (lab exports often store the name in a format
    # that ``_match_patient`` cannot reconcile, which would otherwise leave
    # the study in unclassified/).
    patient_hint_path = Path(str(path) + ".patient_hint")
    hinted_patient_id: int | None = None
    if patient_hint_path.exists():
        try:
            hinted_patient_id = int(patient_hint_path.read_text().strip())
        except (ValueError, OSError):
            hinted_patient_id = None

    event_hint_path = Path(str(path) + ".event_hint")
    hinted_event_id: int | None = None
    if event_hint_path.exists():
        try:
            hinted_event_id = int(event_hint_path.read_text().strip())
        except (ValueError, OSError):
            hinted_event_id = None

    # Uploader (``.user_hint`` from the upload route). It bounds which
    # patients the study may be filed under and is stamped on the study's
    # document so the uploader keeps access to an unclassified study.
    uploader_id = read_user_hint(path)

    try:
        ds = pydicom.dcmread(str(path), stop_before_pixels=True)
    except Exception:
        logger.exception("Failed to read DICOM file: %s", path.name)
        # Drop the sidecars so they do not pile up in the inbox.
        patient_hint_path.unlink(missing_ok=True)
        event_hint_path.unlink(missing_ok=True)
        return None

    # Extract metadata. PatientName and ReferringPhysicianName arrive in
    # DICOM PN syntax (Family^Given^Middle^Prefix^Suffix); convert them to
    # the natural "Given Family" form before downstream entity matching
    # treats them as plain strings.
    patient_name = parse_dicom_pn(str(getattr(ds, "PatientName", ""))) or None
    study_date_raw = str(getattr(ds, "StudyDate", "")) or None
    modality = clean_modality(str(getattr(ds, "Modality", "")) or None)
    body_part = str(getattr(ds, "BodyPartExamined", "")) or None
    study_desc = str(getattr(ds, "StudyDescription", "")) or None
    institution = str(getattr(ds, "InstitutionName", "")) or None
    referring = parse_dicom_pn(str(getattr(ds, "ReferringPhysicianName", ""))) or None
    accession = str(getattr(ds, "AccessionNumber", "")) or None
    study_uid = str(getattr(ds, "StudyInstanceUID", "")) or None
    series_uid = str(getattr(ds, "SeriesInstanceUID", "")) or None
    series_number = clean_series_number(getattr(ds, "SeriesNumber", None))
    series_desc = str(getattr(ds, "SeriesDescription", "")) or None

    # Format study date
    study_date = None
    if study_date_raw and _STUDY_DATE_RAW_RE.match(study_date_raw.strip()):
        study_date_raw = study_date_raw.strip()
        study_date = f"{study_date_raw[:4]}-{study_date_raw[4:6]}-{study_date_raw[6:8]}"

    # Try to match patient. An explicit upload-form selection wins over any
    # heuristic match against the DICOM PatientName tag.
    # Both the hint and the PatientName match are limited to the patients
    # the uploader may write; a crafted PatientName must not file the
    # study into someone else's chart.
    from asclepius.authz import accessible_patient_ids

    allowed_patients = await accessible_patient_ids(db, uploader_id, write=True)
    patient_id: int | None = None
    if hinted_patient_id and (allowed_patients is None or hinted_patient_id in allowed_patients):
        cursor = await db.execute(
            "SELECT id FROM patients WHERE id = ?",
            (hinted_patient_id,),
        )
        if await cursor.fetchone():
            patient_id = hinted_patient_id
    if patient_id is None and patient_name:
        from asclepius.pipeline.extractor import _match_patient

        patient_id = await _match_patient(db, patient_name, allowed_patients)

    # Upsert facility from institution name
    facility_id = None
    if institution:
        from asclepius.pipeline.extractor import _upsert_facility

        facility_id = await _upsert_facility(db, {"name": institution, "type": "imaging_center"})

    # Upsert doctor from referring physician. Strip honorific titles ("Dr.",
    # "Dr. med.") and normalise capitalisation so the doctor table holds the
    # raw person name only — matches the pattern used by the OCR/LLM path.
    doctor_id = None
    if referring:
        from asclepius.pipeline.extractor import _upsert_doctor
        from asclepius.pipeline.entity_matching import (
            strip_doctor_title,
            normalize_name,
        )

        cleaned = normalize_name(strip_doctor_title(referring))
        if cleaned:
            doctor_id = await _upsert_doctor(db, {"name": cleaned}, facility_id)

    # Determine destination path. Imaging studies live at the same level
    # as document files: directly under the patient's ``{year}/`` folder.
    # Each study is its own subfolder (peer to document PDFs / event
    # subfolders), with frame files nested in ``series-N/`` and any
    # auxiliary bundle files (the old DICOMDIR / JPEG previews) under
    # ``bundle/``.
    if patient_id:
        cursor = await db.execute("SELECT slug FROM patients WHERE id = ?", (patient_id,))
        row = await cursor.fetchone()
        patient_slug = row[0] if row else "unknown"
    else:
        patient_slug = None

    base_path = study_base_path(
        patient_slug=patient_slug,
        study_date=study_date,
        institution=institution,
        modality=modality,
    )

    # Real-world DICOM exports almost always put each series in its own
    # subfolder. When SeriesInstanceUID is missing (raw IVR LE streams,
    # legacy media), the upstream zip-extracted folder name is the
    # strongest signal that two frames belong to the same series.
    #
    # We use that folder name as the on-disk series folder so two source
    # series with the same SeriesNumber don't write into the same disk
    # path: previously both would land in ``series-1/`` and the second
    # series' frames would either silently overwrite the first's (when
    # filenames collided) or pile up alongside but be matched as one
    # series row, so the user only saw 3 of their 7 series.
    source_folder_hint = path.parent.name if path.parent else ""
    if series_uid:
        # With a real SeriesInstanceUID the row lookup is unambiguous, so
        # a numeric folder is fine and keeps the disk layout tidy.
        series_folder = f"series-{series_number or '001'}"
    elif source_folder_hint:
        # No UID — anchor the disk folder to the source folder name so
        # different source series stay separated even with overlapping
        # SeriesNumbers. Sanitise to avoid path traversal.
        from asclepius.patients.service import slugify

        slug = slugify(source_folder_hint) or f"series-{series_number or '001'}"
        series_folder = slug
    else:
        series_folder = f"series-{series_number or '001'}"
    relative_path = f"{base_path}/{series_folder}/{path.name}"

    # Assert containment before creating anything: the path is built from
    # file-supplied tags, so a value that slipped past validation must not
    # turn into a write outside the vault.
    from asclepius.util.paths import UnsafePathError, safe_vault_join

    vault_root = Path(config.vault.root_path)
    try:
        if any(part == ".." for part in relative_path.split("/")):
            raise UnsafePathError(f"'..' in {relative_path!r}")
        dest = safe_vault_join(vault_root, relative_path)
    except UnsafePathError:
        logger.error("DICOM destination escapes the vault, skipping: %r", relative_path)
        patient_hint_path.unlink(missing_ok=True)
        event_hint_path.unlink(missing_ok=True)
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)

    try:
        frame_size = os.path.getsize(str(path))
    except OSError:
        logger.exception("Could not stat DICOM file %s", path.name)
        patient_hint_path.unlink(missing_ok=True)
        event_hint_path.unlink(missing_ok=True)
        return None

    # Idempotent re-ingest: a frame that is already at its destination with
    # the same byte count was almost certainly written by a previous run of
    # this pipeline (re-uploaded zip, replayed inbox). Skip the counter
    # bumps so num_images does not inflate on repeat ingest.
    frame_already_ingested = dest.exists() and dest.stat().st_size == frame_size

    # Deterministic ``file_hash`` for the documents row. We model an imaging
    # study as ONE document (regardless of how many frames it carries), so
    # subsequent frames must find the same row instead of creating a new
    # one. Hashing the StudyInstanceUID gives a stable key; for the rare
    # case where a DICOM file has no UID we fall back to a hash of the
    # study folder, which is also unique per study.
    study_key = study_uid or base_path
    study_doc_hash = hashlib.sha256(
        f"asclepius-imaging-study:{study_key}".encode("utf-8")
    ).hexdigest()

    if not frame_already_ingested:
        shutil.copy2(str(path), str(dest))
    path.unlink(missing_ok=True)

    # Find or create the canonical PARENT document row for this study.
    # The parent document represents the radiology REPORT (PDF). For zip
    # uploads that arrive without a report attached, the document is a
    # placeholder: file_path stays NULL until the user uploads the PDF.
    # The first DICOM frame creates the placeholder row; every subsequent
    # frame just looks it up by the deterministic study hash.
    cursor = await db.execute(
        "SELECT id FROM documents WHERE file_hash = ?",
        (study_doc_hash,),
    )
    existing_doc = await cursor.fetchone()
    if existing_doc:
        doc_id = existing_doc[0]
    else:
        bits = [b for b in (modality or "", body_part or "", study_date or "") if b]
        placeholder_label = " ".join(bits) or "Imaging"
        placeholder_name = f"{placeholder_label} (report pending)"
        # ``file_path`` is empty (not NULL) because schema.sql declares
        # the column NOT NULL. Empty string is the placeholder marker; a
        # real PDF arriving via POST /api/imaging/{id}/report rewrites
        # it later.
        # The event hint was validated against the hinted patient at upload
        # time; it only applies if the study really landed on that patient.
        event_for_doc = hinted_event_id if patient_id and patient_id == hinted_patient_id else None
        cursor = await db.execute(
            """INSERT INTO documents
               (patient_id, event_id, file_path, original_filename, doc_type, event_date,
                doctor_id, facility_id, file_hash, file_size,
                status, ocr_engine, ocr_text, uploaded_by_user_id)
               VALUES (?, ?, '', ?, 'imaging_report', ?, ?, ?, ?, NULL, 'done', 'dicom', ?, ?)""",
            (
                patient_id,
                event_for_doc,
                placeholder_name,
                study_date,
                doctor_id,
                facility_id,
                study_doc_hash,
                f"DICOM: {modality or ''} {body_part or ''} {study_desc or ''}".strip(),
                uploader_id,
            ),
        )
        doc_id = cursor.lastrowid

    # Create or find imaging study
    study_id: int | None = None
    study_is_new = False
    if study_uid:
        cursor = await db.execute(
            "SELECT id FROM imaging_studies WHERE study_instance_uid = ?", (study_uid,)
        )
        row = await cursor.fetchone()
        if row:
            study_id = row[0]
            # Bump the image counter on the existing study row only for
            # FIRST-TIME frames — never on a repeat-ingest of an existing
            # frame. ``num_series`` is updated below when a NEW series row
            # appears.
            if not frame_already_ingested:
                await db.execute(
                    "UPDATE imaging_studies SET num_images = num_images + 1 WHERE id = ?",
                    (study_id,),
                )

    if study_id is None:
        # Note: study_date is NOT written here — it lives on the parent
        # ``documents.event_date`` column (set above on the documents
        # INSERT). Single source of truth for the timeline anchor.
        cursor = await db.execute(
            """INSERT INTO imaging_studies
               (document_id, patient_id, doctor_id, facility_id,
                modality, body_part,
                study_description, accession_number, study_instance_uid,
                num_series, num_images, folder_path)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?)""",
            (
                doc_id,
                patient_id,
                doctor_id,
                facility_id,
                modality,
                body_part,
                study_desc,
                accession,
                study_uid,
                base_path,
            ),
        )
        study_id = cursor.lastrowid
        study_is_new = True

    # Create or find imaging series. With a SeriesInstanceUID the lookup
    # is unambiguous. Without one we use the on-disk ``folder_path`` as
    # the unique key, since the path is now derived from the source
    # folder hint above (so two distinct source series never share a
    # folder, even when their SeriesNumber collides).
    series_folder_path = f"{base_path}/{series_folder}"
    if series_uid:
        cursor = await db.execute(
            "SELECT id FROM imaging_series WHERE study_id = ? AND series_instance_uid = ?",
            (study_id, series_uid),
        )
    else:
        cursor = await db.execute(
            "SELECT id FROM imaging_series WHERE study_id = ? AND series_instance_uid IS NULL "
            "AND folder_path = ?",
            (study_id, series_folder_path),
        )
    row = await cursor.fetchone()
    if row:
        # Only bump per-series image counter for FIRST-TIME frames.
        if not frame_already_ingested:
            await db.execute(
                "UPDATE imaging_series SET num_images = num_images + 1 WHERE id = ?",
                (row[0],),
            )
    else:
        # When there's no SeriesInstanceUID, fall back to the source folder
        # name as a synthesized description so the user can still tell
        # series apart in the picker. Real description still wins if the
        # DICOM tag carried one.
        effective_desc = series_desc or (source_folder_hint if not series_uid else None)
        await db.execute(
            """INSERT INTO imaging_series
               (study_id, series_number, series_description, modality,
                num_images, series_instance_uid, folder_path)
               VALUES (?, ?, ?, ?, 1, ?, ?)""",
            (study_id, series_number, effective_desc, modality, series_uid, series_folder_path),
        )
        # First frame of a brand-new series under an EXISTING study — bump
        # the parent's series counter. For a brand-new study the counter
        # already starts at 1, so do not double-count.
        if not study_is_new:
            await db.execute(
                "UPDATE imaging_studies SET num_series = num_series + 1 WHERE id = ?",
                (study_id,),
            )

    await db.commit()
    # Clean up sidecars now that the file has been ingested.
    patient_hint_path.unlink(missing_ok=True)
    event_hint_path.unlink(missing_ok=True)
    logger.info("DICOM processed: doc=%d study=%d %s %s", doc_id, study_id, modality, body_part)
    return doc_id


async def process_zip_member(
    file_path: str,
    config: AppConfig,
    db: aiosqlite.Connection,
) -> int | None:
    """Store a non-DICOM file extracted from a zip upload.

    Used for DICOMDIR manifests, JPEG previews, LOCKFILE, VERSION and any
    other bundle bookkeeping kept alongside the imaging study. These files
    are NOT given their own ``documents`` row (one DICOM bundle = one
    document; the DICOM frames already cover that) — they live on disk
    under ``imaging-bundles/{zip_stem}/`` and the imaging detail UI lists
    them via a dedicated bundle-files endpoint.
    """
    path = Path(file_path)
    sidecar_path = Path(str(path) + ".zip_member")
    if not sidecar_path.exists():
        logger.warning("zip_member sidecar missing for %s — skipping", path.name)
        return None

    try:
        meta = json.loads(sidecar_path.read_text())
    except Exception:
        logger.exception("Failed to read zip_member sidecar for %s", path.name)
        meta = {}

    original_name = meta.get("original_name") or path.stem
    zip_stem = meta.get("zip_stem") or "bundle"

    # Patient hint sidecar (written by upload route, same format used by the
    # standard pipeline path).
    patient_hint_path = Path(str(path) + ".patient_hint")
    patient_id: int | None = None
    if patient_hint_path.exists():
        try:
            patient_id = int(patient_hint_path.read_text().strip())
        except (ValueError, OSError):
            patient_id = None

    # The event-hint sidecar is read by process_dicom on the parent
    # study; bundle files do not get their own documents row, so we
    # only need the path for cleanup at the end.
    event_hint_path = Path(str(path) + ".event_hint")

    # Resolve destination: alongside the imaging bundle for this study.
    from asclepius.patients.service import slugify  # local import to avoid cycles

    if patient_id:
        cursor = await db.execute("SELECT slug FROM patients WHERE id = ?", (patient_id,))
        row = await cursor.fetchone()
        patient_slug = row[0] if row else None
    else:
        patient_slug = None

    bundle_slug = slugify(zip_stem) or "bundle"
    if patient_slug:
        relative_dir = f"patients/{patient_slug}/imaging-bundles/{bundle_slug}"
    else:
        relative_dir = f"unclassified/imaging-bundles/{bundle_slug}"

    from asclepius.util.paths import UnsafePathError, safe_filename, safe_vault_join

    vault_root = Path(config.vault.root_path)
    try:
        dest_dir = safe_vault_join(vault_root, relative_dir)
    except UnsafePathError:
        logger.error("Bundle folder escapes the vault, skipping: %r", relative_dir)
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Restore original filename. If a same-named file already exists from a
    # prior extraction, suffix-counter so we never overwrite.
    safe_original = safe_filename(original_name, fallback="bundle-file")
    dest = dest_dir / safe_original
    counter = 1
    while dest.exists():
        stem = Path(safe_original).stem
        suffix = Path(safe_original).suffix
        dest = dest_dir / f"{stem}_{counter}{suffix}"
        counter += 1
        if counter > 10_000:
            logger.error("Could not allocate filename for %s", safe_original)
            return None

    relative_path = f"{relative_dir}/{dest.name}"

    # Bundle files are NOT given a documents row; they belong to the
    # parent imaging study and are listed via the imaging detail UI.
    # The destination still needs a stable copy on disk so the UI can
    # serve them (e.g. JPEG previews next to the DICOM frames).
    if dest.exists():
        path.unlink(missing_ok=True)
        sidecar_path.unlink(missing_ok=True)
        patient_hint_path.unlink(missing_ok=True)
        event_hint_path.unlink(missing_ok=True)
        return None

    shutil.copy2(str(path), str(dest))
    path.unlink(missing_ok=True)
    sidecar_path.unlink(missing_ok=True)
    patient_hint_path.unlink(missing_ok=True)
    event_hint_path.unlink(missing_ok=True)

    logger.info("Zip member stored: %s", relative_path)
    return None
