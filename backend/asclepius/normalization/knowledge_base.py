"""Read-only lookup from drug/lab/diagnosis names to canonical external codes.

The auto-merge feature uses this layer BEFORE asking the LLM to find
duplicates. Entries that resolve to the same external code (ATC for drugs,
LOINC for lab tests, ICD-10 for diagnoses) are merged deterministically; the
LLM sees only the residual that lookup couldn't decide.

Knowledge files live under ``bundled_config/knowledge/{kind}.json`` (Docker
image), with a per-install override at ``<config>/knowledge/{kind}.json`` if
the user wants to ship their own. Same precedence as the seed loader.

File shape mirrors ``config/seeds/medications.json`` so future tooling can
treat seeds and knowledge interchangeably::

    [
      {
        "canonical_code": "amoxicillin",
        "external_code": "J01CA04",
        "canonical_display": "Amoxicillin",
        "aliases": [
          {"alias": "Amoxicillin", "language": "en"},
          {"alias": "Zimox", "language": "it"},
          ...
        ]
      }
    ]
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

# Mirrors db/init.py's SEEDS_DIR / BUNDLED_SEEDS_DIR pattern: the per-install
# override (under the user's config dir) wins, falling back to the bundled
# copy inside the Docker image.
_USER_KNOWLEDGE_DIR = (
    Path(os.environ.get("ASCLEPIUS_CONFIG_PATH", "/data/config/settings.yaml")).parent / "knowledge"
)
# In Docker the package installs into ``/app/asclepius`` and the JSON files
# land at ``/app/bundled_config/knowledge`` (see Dockerfile). Three parents
# from this file (``backend/asclepius/normalization/knowledge_base.py``)
# resolves to ``/app`` in Docker and ``backend/`` in the dev tree — same
# pattern as ``BUNDLED_SEEDS_DIR`` in ``db/init.py``.
_BUNDLED_KNOWLEDGE_DIR = Path(__file__).parent.parent.parent / "bundled_config" / "knowledge"
# Repo top-level fallback for developers running outside Docker — the JSON
# files live at ``<repo>/bundled_config/knowledge``, which the dev tree
# pattern above doesn't reach.
_REPO_KNOWLEDGE_DIR = Path(__file__).parent.parent.parent.parent / "bundled_config" / "knowledge"

Kind = Literal["medications", "lab_tests", "diagnoses"]

_CODE_LABEL: dict[str, str] = {
    "medications": "ATC",
    "lab_tests": "LOINC",
    "diagnoses": "ICD-10",
}

# Maps from the auto_merge.py main_table name to the knowledge kind.
_TABLE_TO_KIND: dict[str, Kind] = {
    "norm_medications": "medications",
    "norm_lab_tests": "lab_tests",
    "norm_diagnoses": "diagnoses",
}


# --- normalisation -----------------------------------------------------------

# Strip trailing dosage tokens like "500mg", "10 mg", "200 ui", "5%".
_DOSAGE_TAIL = re.compile(
    r"\s+\d+(?:[.,]\d+)?\s*(?:mg|mcg|µg|ug|g|ml|l|ui|iu|%)\b.*$",
    re.IGNORECASE,
)
# Strip parenthesised content: "ibuprofen (oral)" -> "ibuprofen".
_PAREN = re.compile(r"\s*\([^)]*\)")
_NONALNUM_EDGES = re.compile(r"^[^0-9a-z]+|[^0-9a-z]+$")
_WS = re.compile(r"\s+")


def _normalize(text: str) -> str:
    """Casefold + strip punctuation/dosage so name variants collapse."""
    if not text:
        return ""
    s = text.casefold()
    s = _PAREN.sub("", s)
    s = _DOSAGE_TAIL.sub("", s)
    # Replace any non-alphanumeric inner chars with a space, then collapse.
    s = re.sub(r"[^0-9a-z]+", " ", s)
    s = _WS.sub(" ", s).strip()
    return s


# Words that name the specimen of a lab test, in the languages of the bundled
# data. Checked in order: blood comes last because it also appears in the names
# of tests on other specimens ("Red Blood Cells (urine)").
_SPECIMEN_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("urine", re.compile(r"urin\w*|orina|ur|\w+uri[ae]")),
    ("csf", re.compile(r"csf|spinal|cerebrospinal|liquor\w*|\w*rachid\w*|cefalorraqu\w*")),
    ("stool", re.compile(r"stool\w*|stuhl\w*|fa?ec\w*|féc\w*|selles|heces")),
    ("saliva", re.compile(r"saliva\w*|salive|speichel\w*")),
    (
        "blood",
        re.compile(
            r"blood|blut\w*|sang|sangue|sangre|sanguin\w*|bld\w*|ser|serpl|plas|plasma\w*"
            r"|serum|sérum|siero|sieric\w*|suero|sérique"
        ),
    ),
)
# "U-Calcium" and "Calcium (U)".
_URINE_ABBREVIATION = re.compile(r"^\s*u\s*-|\(\s*u\s*\)")


def stated_specimen(name: str) -> str | None:
    """Return the specimen a lab test name mentions, or None if it names none."""
    text = (name or "").casefold()
    if _URINE_ABBREVIATION.search(text):
        return "urine"
    words = re.findall(r"[^\W_]+", text)
    for specimen, pattern in _SPECIMEN_WORDS:
        if any(pattern.fullmatch(w) for w in words):
            return specimen
    return None


# What a lab value measures, as far as merging is concerned: a share of a whole
# or an amount per volume. Everything else is unknown, including ratios such as
# mmol/mol, which reports use next to "%" for the same test (HbA1c).
PERCENTAGE = "percentage"
AMOUNT = "amount"

_PERCENT = re.compile(
    r"%|\bpercent|\bper cent\b|\bprozent|\bpourcent|\bporcent"
    r"|/\s*100\s*(?:leu[ck]|wbc|white|er[iy]t|rbc|red|cell)"
    r"|\b[nmva]fr\b"  # LOINC short names: number, mass, volume, arbitrary fraction
)
_PER_VOLUME = re.compile(
    r"/\s*(?:100\s*)?(?:[dcmnfpu\u00b5\u03bc]|mu|mc)?l\b|/\s*(?:c\.?mm|mm\s*(?:\^?3|\u00b3))|/volume\]"
)
_VOLUME_PER_VOLUME = re.compile(r"(?:^|[\s(])[dcmu\u00b5\u03bc]?l\s*/")
# "mg%" is an old spelling of mg/dL.
_GRAM_PERCENT = re.compile(r"\b[mu\u00b5\u03bc]?g\s*%")
_ABSOLUTE = re.compile(r"\babsol|\bassolut|\babs\.|\(\s*abs\s*\)|#")


def unit_quantity(unit: str | None) -> str | None:
    """Return PERCENTAGE or AMOUNT for a unit, or None when it is neither or both."""
    text = re.sub(r"<[^>]*>|\\", "", (unit or "").casefold())
    amount = bool(_PER_VOLUME.search(text)) and not _VOLUME_PER_VOLUME.search(text)
    if _GRAM_PERCENT.search(text):
        return AMOUNT
    percentage = bool(_PERCENT.search(text))
    if percentage == amount:
        return None
    return PERCENTAGE if percentage else AMOUNT


def stated_quantity(name: str) -> str | None:
    """Return what a lab test name says it measures, or None if it does not say."""
    text = (name or "").casefold()
    quantity = unit_quantity(text)
    if _ABSOLUTE.search(text):
        return None if quantity == PERCENTAGE else AMOUNT
    return quantity


# --- loader ------------------------------------------------------------------


class KnowledgeBase:
    """In-memory lookup from name -> external code, for one normalization kind."""

    def __init__(self, kind: Kind):
        self.kind = kind
        self.code_label = _CODE_LABEL[kind]
        self._lookup: dict[str, str] = {}
        self._code_specimen: dict[str, str] = {}
        self._code_quantity: dict[str, str] = {}
        self._entry_count = 0
        self._loaded_from: Path | None = None

    def _key(self, text: str) -> str:
        """Lookup key for a name.

        For lab tests, parentheses that hold a specimen are part of the name:
        "pH (urine)" is looked up as "ph urine", never as plain "ph".
        """
        if self.kind == "lab_tests" and text:
            text = _PAREN.sub(
                lambda m: re.sub(r"[()]", " ", m[0]) if stated_specimen(m[0]) else m[0], text
            )
        return _normalize(text)

    def resolve(
        self, text: str, specimen: str | None = None, quantity: str | None = None
    ) -> str | None:
        """Return the external code (ATC / LOINC / ICD-10) for a name, or None.

        ``specimen`` and ``quantity`` are those of the entry the name belongs
        to. A code for another specimen or quantity is then not a match. A plain
        name usually means blood, so for any other specimen the code has to
        state it.
        """
        key = self._key(text)
        code = self._lookup.get(key) if key else None
        if code is None:
            return None
        if quantity and self._code_quantity.get(code, quantity) != quantity:
            return None
        if specimen is None:
            return code
        code_specimen = self._code_specimen.get(code)
        if code_specimen == specimen or (code_specimen is None and specimen == "blood"):
            return code
        return None

    @property
    def entry_count(self) -> int:
        return self._entry_count

    @property
    def alias_count(self) -> int:
        return len(self._lookup)

    def _load(self) -> None:
        """Read the knowledge JSON. Silently no-op if the file is missing."""
        path = self._resolve_path()
        if path is None:
            # WARNING (not INFO) so deployments notice — when this fires
            # auto-merge falls back to LLM-only, which is the very failure
            # mode this module exists to prevent.
            logger.warning(
                "knowledge_base[%s]: no data file found (looked in %s, %s, %s); "
                "auto-merge will skip deterministic resolution and rely on the LLM only",
                self.kind,
                _USER_KNOWLEDGE_DIR,
                _BUNDLED_KNOWLEDGE_DIR,
                _REPO_KNOWLEDGE_DIR,
            )
            return

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("knowledge_base[%s]: failed to load %s: %s", self.kind, path, e)
            return

        if not isinstance(data, list):
            logger.warning("knowledge_base[%s]: %s root is not a list", self.kind, path)
            return

        # Build the lookup. If two entries claim the same normalized alias, drop
        # it so we never falsely collapse — the LLM can still try.
        seen: dict[str, str] = {}
        conflicts: set[str] = set()
        for entry in data:
            if not isinstance(entry, dict):
                continue
            code = (
                entry.get("external_code")
                or entry.get("atc_code")
                or entry.get("loinc_code")
                or entry.get("icd10_code")
            )
            if not code:
                continue
            self._entry_count += 1
            names: list[str] = []
            if entry.get("canonical_display"):
                names.append(entry["canonical_display"])
            for a in entry.get("aliases", []) or []:
                if isinstance(a, dict) and a.get("alias"):
                    names.append(a["alias"])
                elif isinstance(a, str):
                    names.append(a)
            if self.kind == "lab_tests":
                specimen = next(filter(None, map(stated_specimen, names)), None)
                if specimen:
                    self._code_specimen[code] = specimen
                quantity = next(filter(None, map(stated_quantity, names)), None)
                if quantity:
                    self._code_quantity[code] = quantity
            for n in names:
                key = self._key(n)
                if not key:
                    continue
                existing = seen.get(key)
                if existing is None:
                    seen[key] = code
                elif existing != code:
                    conflicts.add(key)

        for k in conflicts:
            seen.pop(k, None)

        self._lookup = seen
        self._loaded_from = path
        logger.info(
            "knowledge_base[%s] loaded from %s: %d entries, %d unique aliases" "%s",
            self.kind,
            path,
            self._entry_count,
            len(self._lookup),
            f", {len(conflicts)} ambiguous aliases dropped" if conflicts else "",
        )

    @staticmethod
    def _resolve_path_for(kind: Kind) -> Path | None:
        for base in (_USER_KNOWLEDGE_DIR, _BUNDLED_KNOWLEDGE_DIR, _REPO_KNOWLEDGE_DIR):
            candidate = base / f"{kind}.json"
            if candidate.is_file():
                return candidate
        return None

    def _resolve_path(self) -> Path | None:
        return self._resolve_path_for(self.kind)


# Module-level cache, populated lazily on first use.
_CACHE: dict[Kind, KnowledgeBase] = {}


def get_knowledge_base(kind_or_table: str) -> KnowledgeBase | None:
    """Return the cached KB for a kind or main-table name, or None if N/A.

    Accepts either ``"medications"`` / ``"lab_tests"`` / ``"diagnoses"`` or
    the SQL table name (``"norm_medications"`` etc.) so callers in
    auto_merge.py can pass whatever they have in hand.
    """
    kind = _TABLE_TO_KIND.get(kind_or_table, kind_or_table)
    if kind not in _CODE_LABEL:
        return None  # doctors / facilities / specialties — no public KB applies
    cached = _CACHE.get(kind)  # type: ignore[arg-type]
    if cached is not None:
        return cached
    kb = KnowledgeBase(kind)  # type: ignore[arg-type]
    kb._load()
    _CACHE[kind] = kb  # type: ignore[index]
    return kb


def reset_cache() -> None:
    """Test hook: clear the module-level cache."""
    _CACHE.clear()
