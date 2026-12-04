"""Field allowlists for the doctor-share surface.

The single contract for what an outside doctor may read. The share routes
project every document and child row through these sets, and the share
export (built by core for the share container) holds exactly these
columns. A column not named here never leaves core.
"""

from __future__ import annotations

# Document columns the doctor share surface is allowed to return on the
# detail endpoint. Mirrors the allow-list approach already used by
# ``share_me`` for the document list. Deliberately excludes:
#   - file_path / file_hash      (vault internals)
#   - ocr_text / ocr_text_en     (full text would bypass the watermark)
#   - insurance_* / cost_*       (patient billing / insurance PII)
#   - tags / notes-adjacent meta the outside clinician has no need for
#   - raw_extraction, llm_provider, ocr_engine, *_model (infra/internal)
#   - patient_id / patient_slug / *_id FKs, uploaded_by_user_id, retry_*,
#     process_at, error_message, status timestamps
# ``notes`` IS included: it is admin-authored context attached to this
# specific shared document and the doctor UI renders it.
DOCTOR_DOC_FIELDS = frozenset(
    {
        "id",
        "doc_type",
        "original_filename",
        "event_date",
        "issued_date",
        "date_received",
        "doctor_name",
        "facility_name",
        "specialty_display",
        "specialty_canonical_display",
        "summary_en",
        "summary_original",
        "notes",
        "language_source",
        "page_count",
    }
)


# Child-table columns the doctor surface may return, per table. Same
# allow-list contract as ``DOCTOR_DOC_FIELDS``: clinical content only.
# Internal keys (``patient_id``, ``document_id``, ``norm_*_id``), batch
# identifiers (vaccination ``lot_number``) and any column added later stay
# server-side unless named here.
DOCTOR_CHILD_FIELDS: dict[str, frozenset[str]] = {
    "lab_results": frozenset(
        {
            "id",
            "test_name_original",
            "test_name_canonical",
            "value",
            "value_text",
            "unit",
            "reference_range_low",
            "reference_range_high",
            "is_abnormal",
            "sample_type",
            "panel_name",
            "test_date",
        }
    ),
    "medications": frozenset(
        {
            "id",
            "brand_name",
            "active_ingredient_original",
            "medication_canonical_display",
            "dosage",
            "form",
            "frequency",
            "duration",
            "quantity",
            "prescribed_date",
        }
    ),
    "vaccinations": frozenset(
        {
            "id",
            "vaccine_name",
            "manufacturer",
            "dose_number",
            "date_administered",
        }
    ),
}


def project(rows: list[dict], fields: frozenset[str]) -> list[dict]:
    return [{k: row[k] for k in fields if k in row} for row in rows]


# Fields of each entry in the ``/api/share/me`` document list. A subset of
# ``DOCTOR_DOC_FIELDS``.
DOCTOR_LIST_FIELDS: tuple[str, ...] = (
    "id",
    "doc_type",
    "event_date",
    "issued_date",
    "summary_en",
    "summary_original",
    "doctor_name",
    "facility_name",
    "specialty_display",
    "language_source",
    "page_count",
    "original_filename",
)
