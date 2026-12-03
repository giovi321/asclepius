"""LLM / OCR / Vision provider and credential endpoints, plus connectivity tests."""

import os
from pathlib import Path

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from asclepius.auth.session import get_current_user, require_role
from asclepius.config import (
    CredentialEntry,
    GeneralLlmConfig,
    LlmProviderEntry,
    OcrProviderEntry,
    VisionLlmProviderEntry,
    get_config,
    resolve_credential,
)
from asclepius.config.resolver import _new_credential_id
from asclepius.util.net import (
    UnsafeUrlError,
    assert_url_resolves_safely,
    same_url,
    validate_outbound_url,
)

router = APIRouter()

# Which URL each stored secret is sent to. A stored secret is only kept
# (blank-means-unchanged) while that URL stays the same; changing the URL
# requires typing the secret again, so a saved key can never be redirected
# to a new host without knowing it.
_LLM_SECRET_URLS = {"api_key": "base_url"}
_OCR_SECRET_URLS = {"remote_api_key": "remote_url", "llm_api_key": "llm_base_url"}
_OCR_URL_FIELDS = ("remote_url", "llm_base_url")

# Fields a non-admin needs to pick a provider in the reprocess / translate
# menus. Base URLs, credential links and key flags stay admin-only.
_PUBLIC_PROVIDER_FIELDS = ("id", "name", "type", "model", "enabled", "llm_provider", "llm_model")


def _is_admin(user: dict) -> bool:
    return user.get("role") == "admin"


def _public_provider_view(entry: dict) -> dict:
    return {k: entry[k] for k in _PUBLIC_PROVIDER_FIELDS if k in entry}


def _check_urls(raw: dict, fields) -> None:
    for field in fields:
        try:
            validate_outbound_url(raw.get(field), field=field)
        except UnsafeUrlError as exc:
            raise HTTPException(status_code=400, detail=str(exc))


def _carry_secrets(raw: dict, existing, secret_urls: dict[str, str], label: str) -> None:
    """Fill blank secrets from ``existing`` when their URL is unchanged.

    Raises 400 when a stored secret exists, the request leaves it blank and
    its URL changed.
    """
    if existing is None:
        return
    for secret_field, url_field in secret_urls.items():
        if raw.get(secret_field):
            continue
        stored = getattr(existing, secret_field, "") or ""
        if not stored:
            continue
        if not same_url(raw.get(url_field), getattr(existing, url_field, "")):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{label}: re-enter the {secret_field} when changing {url_field}; "
                    "a saved key is not sent to a new address"
                ),
            )
        raw[secret_field] = stored


# ── Metadata-only connectivity probes ────────────────────────────
#
# Connectivity tests used to send a real "Reply with exactly: OK" prompt to
# every backend, which validated end-to-end inference but cost tokens
# (Anthropic / OpenAI) and tied up the same Ollama GPU the pipeline was
# trying to use. The probes below hit each provider's free metadata
# endpoint instead — list-models / list-tags. They confirm:
#   1. the base URL is reachable,
#   2. the API key (if any) is valid,
#   3. the configured model is actually available on the server.
#
# What they DON'T catch: the model is installed but its weights are corrupt,
# the prompt template is broken, or the inference path errors. For that
# the user can run a real reprocess.


def _resolve_test_connection(
    entry,
    *,
    kind: str,
) -> tuple[str, str, str, str, str]:
    """Resolve the effective ``(type, base_url, api_key, model, label)`` for
    a test request, mirroring how the real provider builders treat the
    entry's ``credential_id`` (when set) as the source of truth for type /
    base_url / api_key, with the entry's inline fields as fallback.

    ``kind`` selects which inline fields to read:
      - ``"llm"``   → entry.type / base_url / api_key / model
      - ``"vision"``→ same fields, on a VisionLlmProviderEntry
      - ``"llm_vision"`` → entry.llm_provider / llm_base_url / llm_api_key / llm_model
    """
    config = get_config()
    cred = resolve_credential(config, getattr(entry, "credential_id", "") or "")

    if kind == "llm_vision":
        eff_type = (cred.type if cred else None) or entry.llm_provider
        eff_base_url = (cred.base_url if cred and cred.base_url else None) or (
            entry.llm_base_url or ""
        )
        eff_api_key = (cred.api_key if cred and cred.api_key else None) or (entry.llm_api_key or "")
        eff_model = entry.llm_model or ""
    else:
        eff_type = (cred.type if cred else None) or getattr(entry, "type", "")
        eff_base_url = (cred.base_url if cred and cred.base_url else None) or (
            getattr(entry, "base_url", "") or ""
        )
        eff_api_key = (cred.api_key if cred and cred.api_key else None) or (
            getattr(entry, "api_key", "") or ""
        )
        eff_model = getattr(entry, "model", "") or ""

    label = (cred.name if cred else "") or getattr(entry, "name", "") or eff_type
    return eff_type, eff_base_url, eff_api_key, eff_model, label


async def _probe_metadata(
    eff_type: str,
    base_url: str,
    api_key: str,
    model: str,
    *,
    timeout: float = 10.0,
) -> dict:
    """Hit the provider's free metadata endpoint to verify connectivity, auth
    and model availability — without consuming any inference tokens.

    Returns ``{"ok": True, "detail": "..."}`` on success or
    ``{"ok": False, "error": "..."}`` on failure.
    """
    eff_type = (eff_type or "").lower()

    try:
        if eff_type == "ollama":
            # ``GET /api/tags`` lists installed models. Free, instant. We then
            # check that the configured model is actually pulled — a typo in
            # the model name is the most common Ollama-side test failure.
            url = (base_url or "http://ollama:11434").rstrip("/") + "/api/tags"
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                tags = resp.json().get("models", []) or []
            available = [t.get("name", "") for t in tags]
            if model and not _model_in_list(model, available):
                return {
                    "ok": False,
                    "error": (
                        f"Server reachable but model '{model}' not found. "
                        f"Available: {', '.join(available[:10]) or '(none)'}"
                    ),
                }
            return {"ok": True, "detail": f"Ollama reachable · {len(available)} model(s) installed"}

        if eff_type in ("openai", "vllm"):
            # Standard OpenAI-compatible ``GET /v1/models``. vLLM and most
            # local OpenAI-compatible servers expose this too.
            base = (base_url or "https://api.openai.com/v1").rstrip("/")
            url = f"{base}/models"
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json() or {}
            available = [m.get("id", "") for m in data.get("data", [])]
            if model and not _model_in_list(model, available):
                return {
                    "ok": False,
                    "error": (
                        f"Server reachable, key valid, but model '{model}' not listed. "
                        f"Available: {', '.join(available[:10]) or '(none)'}"
                    ),
                }
            return {
                "ok": True,
                "detail": f"{eff_type.upper()} reachable · {len(available)} model(s) accessible",
            }

        if eff_type == "claude":
            # Anthropic SDK exposes ``client.models.list()`` — free, validates
            # the API key. Catches the most common test failure (bad key).
            from anthropic import AsyncAnthropic

            client = AsyncAnthropic(api_key=api_key)
            try:
                listing = await client.models.list()
            finally:
                # Older SDK versions don't have aclose; ignore if missing.
                aclose = getattr(client, "aclose", None)
                if aclose is not None:
                    try:
                        await aclose()
                    except Exception:
                        pass
            ids = [m.id for m in getattr(listing, "data", []) or []]
            if model and not _model_in_list(model, ids):
                return {
                    "ok": False,
                    "error": (
                        f"API key valid but model '{model}' not in Anthropic's model list. "
                        f"Available: {', '.join(ids[:8]) or '(none)'}"
                    ),
                }
            return {
                "ok": True,
                "detail": f"Anthropic API key valid · {len(ids)} model(s) accessible",
            }

        return {"ok": False, "error": f"Unknown provider type: {eff_type}"}

    except httpx.HTTPStatusError as e:
        # Status only: the response body of whatever answered is never
        # echoed back, so the test cannot be used to read other services.
        return {"ok": False, "error": f"HTTP {e.response.status_code}"}
    except httpx.HTTPError as e:
        return {"ok": False, "error": type(e).__name__}
    except Exception as e:  # pragma: no cover — SDK errors vary
        status = getattr(e, "status_code", None)
        suffix = f" (HTTP {status})" if isinstance(status, int) else ""
        return {"ok": False, "error": f"{type(e).__name__}{suffix}"}


def _model_in_list(model: str, available: list[str]) -> bool:
    """Tolerant model-name comparison.

    Ollama tags often carry an explicit ``:latest`` suffix even when the
    user wrote the bare name (and vice versa); OpenAI lists model ids
    verbatim. We accept exact match, suffix-stripped match, or
    case-insensitive match so the test doesn't false-fail on a trivial
    naming discrepancy.
    """
    if not model:
        return True
    m = model.strip()
    m_low = m.lower()
    m_bare = m.split(":", 1)[0].lower()
    for entry in available or []:
        e = (entry or "").strip()
        if not e:
            continue
        if e == m:
            return True
        e_low = e.lower()
        if e_low == m_low:
            return True
        if e_low.split(":", 1)[0] == m_bare:
            return True
    return False


# --- LLM Providers ---


@router.get("/llm-providers")
async def get_llm_providers(current_user: dict = Depends(get_current_user)):
    """Get the ordered list of LLM providers.

    Non-admins get only what the provider pickers need (id, name, model).
    """
    config = get_config()
    if not _is_admin(current_user):
        return [_public_provider_view(p.model_dump()) for p in config.llm.providers]
    providers = []
    for p in config.llm.providers:
        entry = p.model_dump()
        if entry.get("api_key"):
            entry["has_api_key"] = True
            entry["api_key"] = ""
        else:
            entry["has_api_key"] = False
        providers.append(entry)
    return providers


@router.put("/llm-providers")
async def update_llm_providers(
    providers: list[dict],
    current_user: dict = Depends(require_role("admin")),
):
    """Replace the full list of LLM providers. API keys sent as empty string are preserved."""
    config_path = os.environ.get("ASCLEPIUS_CONFIG_PATH", "config/settings.yaml")
    path = Path(config_path)
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text()) or {}

    config = get_config()

    existing_by_id = {p.id: p for p in config.llm.providers}

    new_providers: list[LlmProviderEntry] = []
    for i, raw in enumerate(providers):
        pid = raw.get("id", f"llm-{i}")
        _check_urls(raw, ("base_url",))
        _carry_secrets(raw, existing_by_id.get(pid), _LLM_SECRET_URLS, raw.get("name") or pid)
        raw["id"] = pid
        new_providers.append(LlmProviderEntry(**raw))

    config.llm.providers = new_providers

    data["llm"] = data.get("llm", {})
    data["llm"]["providers"] = [p.model_dump() for p in new_providers]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump(data, default_flow_style=False, allow_unicode=True))

    return {"status": "saved", "count": len(new_providers)}


# --- OCR Providers ---


@router.get("/ocr-providers")
async def get_ocr_providers(current_user: dict = Depends(get_current_user)):
    """Get the ordered list of OCR providers (picker fields only for non-admins)."""
    config = get_config()
    if not _is_admin(current_user):
        return [_public_provider_view(p.model_dump()) for p in config.ocr.providers]
    providers = []
    for p in config.ocr.providers:
        entry = p.model_dump()
        for key_field in ("remote_api_key", "llm_api_key", "google_vision_key"):
            if entry.get(key_field):
                entry[f"has_{key_field}"] = True
                entry[key_field] = ""
            else:
                entry[f"has_{key_field}"] = False
        providers.append(entry)
    return providers


@router.put("/ocr-providers")
async def update_ocr_providers(
    providers: list[dict],
    current_user: dict = Depends(require_role("admin")),
):
    """Replace the full list of OCR providers."""
    config_path = os.environ.get("ASCLEPIUS_CONFIG_PATH", "config/settings.yaml")
    path = Path(config_path)
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text()) or {}

    config = get_config()
    existing_by_id = {p.id: p for p in config.ocr.providers}

    new_providers: list[OcrProviderEntry] = []
    for i, raw in enumerate(providers):
        pid = raw.get("id", f"ocr-{i}")
        _check_urls(raw, _OCR_URL_FIELDS)
        existing = existing_by_id.get(pid)
        _carry_secrets(raw, existing, _OCR_SECRET_URLS, raw.get("name") or pid)
        # The Google Vision endpoint is fixed, so its key carries over as before.
        if existing is not None and not raw.get("google_vision_key"):
            raw["google_vision_key"] = existing.google_vision_key
        raw["id"] = pid
        new_providers.append(OcrProviderEntry(**raw))

    config.ocr.providers = new_providers

    data["ocr"] = data.get("ocr", {})
    data["ocr"]["providers"] = [p.model_dump() for p in new_providers]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump(data, default_flow_style=False, allow_unicode=True))

    return {"status": "saved", "count": len(new_providers)}


# --- Vision-LLM Providers ---


@router.get("/vision-providers")
async def get_vision_providers(current_user: dict = Depends(get_current_user)):
    """Get the ordered list of Vision-LLM providers (picker fields only for non-admins)."""
    config = get_config()
    if not _is_admin(current_user):
        return [_public_provider_view(p.model_dump()) for p in config.vision.providers]
    providers = []
    for p in config.vision.providers:
        entry = p.model_dump()
        if entry.get("api_key"):
            entry["has_api_key"] = True
            entry["api_key"] = ""
        else:
            entry["has_api_key"] = False
        providers.append(entry)
    return providers


@router.put("/vision-providers")
async def update_vision_providers(
    providers: list[dict],
    current_user: dict = Depends(require_role("admin")),
):
    """Replace the full list of Vision-LLM providers. API keys sent as empty string are preserved."""
    config_path = os.environ.get("ASCLEPIUS_CONFIG_PATH", "config/settings.yaml")
    path = Path(config_path)
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text()) or {}

    config = get_config()
    existing_by_id = {p.id: p for p in config.vision.providers}

    new_providers: list[VisionLlmProviderEntry] = []
    for i, raw in enumerate(providers):
        pid = raw.get("id", f"vision-{i}")
        _check_urls(raw, ("base_url",))
        _carry_secrets(raw, existing_by_id.get(pid), _LLM_SECRET_URLS, raw.get("name") or pid)
        raw["id"] = pid
        new_providers.append(VisionLlmProviderEntry(**raw))

    config.vision.providers = new_providers

    data["vision"] = data.get("vision", {})
    data["vision"]["providers"] = [p.model_dump() for p in new_providers]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump(data, default_flow_style=False, allow_unicode=True))

    return {"status": "saved", "count": len(new_providers)}


# --- Credentials ---


def _count_credential_references(config, credential_id: str) -> dict:
    """Count how many LLM / Vision / OCR entries reference a credential."""
    llm_n = sum(1 for p in config.llm.providers if p.credential_id == credential_id)
    vision_n = sum(1 for p in config.vision.providers if p.credential_id == credential_id)
    ocr_n = sum(1 for p in config.ocr.providers if p.credential_id == credential_id)
    general_n = 1 if config.llm.general.credential_id == credential_id else 0
    return {
        "llm": llm_n,
        "vision": vision_n,
        "ocr": ocr_n,
        "general": general_n,
        "total": llm_n + vision_n + ocr_n + general_n,
    }


@router.get("/credentials")
async def get_credentials(current_user: dict = Depends(require_role("admin"))):
    """Return the shared credentials list with api_key masked + reference counts."""
    config = get_config()
    out = []
    for c in config.credentials:
        entry = c.model_dump()
        if entry.get("api_key"):
            entry["has_api_key"] = True
            entry["api_key"] = ""
        else:
            entry["has_api_key"] = False
        entry["references"] = _count_credential_references(config, c.id)
        if not entry.get("retry_backoff_seconds"):
            entry["retry_backoff_seconds"] = [30, 60, 120]
        out.append(entry)
    return out


@router.put("/credentials")
async def update_credentials(
    credentials: list[dict],
    current_user: dict = Depends(require_role("admin")),
):
    """Replace the full credentials list. Missing ids are generated; missing
    api_key values preserve the stored secret."""
    config_path = os.environ.get("ASCLEPIUS_CONFIG_PATH", "config/settings.yaml")
    path = Path(config_path)
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text()) or {}

    config = get_config()
    existing_by_id = {c.id: c for c in config.credentials}

    new_creds: list[CredentialEntry] = []
    new_ids: set[str] = set()
    for raw in credentials:
        cid = raw.get("id") or _new_credential_id()
        _check_urls(raw, ("base_url",))
        _carry_secrets(raw, existing_by_id.get(cid), _LLM_SECRET_URLS, raw.get("name") or cid)
        raw["id"] = cid
        new_creds.append(CredentialEntry(**raw))
        new_ids.add(cid)

    for cid, existing in existing_by_id.items():
        if cid in new_ids:
            continue
        refs = _count_credential_references(config, cid)
        if refs["total"] > 0:
            raise HTTPException(
                status_code=409,
                detail=f"Credential '{existing.name}' is in use ({refs['total']} references); remove references first.",
            )

    config.credentials = new_creds

    data["credentials"] = [c.model_dump() for c in new_creds]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump(data, default_flow_style=False, allow_unicode=True))

    return {"status": "saved", "count": len(new_creds)}


# --- General LLM ---


@router.get("/general-llm")
async def get_general_llm(current_user: dict = Depends(require_role("admin"))):
    """Return the general (non-pipeline) LLM configuration. Concurrency
    comes from the referenced credential."""
    config = get_config()
    g = config.llm.general
    return {
        "credential_id": g.credential_id,
        "type": g.type,
        "model": g.model,
        "timeout": g.timeout,
        "configured": bool(g.credential_id and g.model),
    }


class GeneralLlmUpdate(BaseModel):
    credential_id: str = ""
    type: str = "ollama"
    model: str = ""
    timeout: int = 120


@router.put("/general-llm")
async def update_general_llm(
    body: GeneralLlmUpdate,
    current_user: dict = Depends(require_role("admin")),
):
    """Replace the general LLM settings."""
    config_path = os.environ.get("ASCLEPIUS_CONFIG_PATH", "config/settings.yaml")
    path = Path(config_path)
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text()) or {}

    config = get_config()

    if body.credential_id and not any(c.id == body.credential_id for c in config.credentials):
        raise HTTPException(status_code=400, detail="Unknown credential_id")

    config.llm.general = GeneralLlmConfig(**body.model_dump())

    data.setdefault("llm", {})["general"] = config.llm.general.model_dump()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump(data, default_flow_style=False, allow_unicode=True))

    return {"status": "saved"}


# --- Translation defaults ---


@router.get("/translation-defaults")
async def get_translation_defaults(current_user: dict = Depends(require_role("admin"))):
    """Return the system-wide default OCR + LLM provider IDs used by
    translation flows. Empty string means "fall through to first
    enabled"; the doctor's translate-region endpoint applies these
    after per-share overrides."""
    config = get_config()
    return {
        "ocr_provider_id": config.ocr.translation_provider_id or "",
        "llm_provider_id": config.llm.translation_provider_id or "",
    }


class TranslationDefaultsUpdate(BaseModel):
    ocr_provider_id: str = ""
    llm_provider_id: str = ""


@router.put("/translation-defaults")
async def update_translation_defaults(
    body: TranslationDefaultsUpdate,
    current_user: dict = Depends(require_role("admin")),
):
    """Persist the system translation provider defaults to settings.yaml.

    Validates that any non-empty IDs reference real provider entries so
    the dashboard can't write a stale ID that nothing resolves later.
    """
    config = get_config()

    if body.ocr_provider_id and not any(p.id == body.ocr_provider_id for p in config.ocr.providers):
        raise HTTPException(
            status_code=400, detail=f"Unknown OCR provider id: {body.ocr_provider_id}"
        )
    if body.llm_provider_id and not any(p.id == body.llm_provider_id for p in config.llm.providers):
        raise HTTPException(
            status_code=400, detail=f"Unknown LLM provider id: {body.llm_provider_id}"
        )

    config_path = os.environ.get("ASCLEPIUS_CONFIG_PATH", "config/settings.yaml")
    path = Path(config_path)
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text()) or {}

    config.ocr.translation_provider_id = body.ocr_provider_id
    config.llm.translation_provider_id = body.llm_provider_id

    data.setdefault("ocr", {})["translation_provider_id"] = body.ocr_provider_id
    data.setdefault("llm", {})["translation_provider_id"] = body.llm_provider_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump(data, default_flow_style=False, allow_unicode=True))

    return {"status": "saved"}


# --- Provider testing ---


class TestProviderRequest(BaseModel):
    """Test-connection request.

    Either pass ``provider_id`` (tests the persisted entry with that id) or
    pass ``provider`` (an inline, possibly-unsaved entry). When both are set
    the inline entry wins — this lets the UI test pending edits before the
    user clicks Save.
    """

    provider_id: str | None = None
    provider: dict | None = None


def _resolve_test_entry(
    body: TestProviderRequest,
    saved_providers,
    entry_cls,
    *,
    preserve_secret_fields: tuple[str, ...],
    secret_urls: dict[str, str] | None = None,
) -> object:
    """Resolve which provider entry to test.

    If the request carries an inline ``provider``, build an entry from it,
    merging in secret fields from the matching saved entry when the inline
    value is blank and the secret's URL is unchanged. Otherwise look up the
    saved entry by id.
    """
    secret_urls = secret_urls or {}
    if body.provider is not None:
        raw = dict(body.provider)
        pid = raw.get("id")
        existing = next((p for p in saved_providers if p.id == pid), None) if pid else None
        if existing is not None:
            for field in preserve_secret_fields:
                if raw.get(field):
                    continue
                url_field = secret_urls.get(field)
                # A stored secret is only reused against the URL it was
                # saved with; a changed URL needs the secret typed again.
                if url_field and not same_url(raw.get(url_field), getattr(existing, url_field, "")):
                    continue
                raw[field] = getattr(existing, field, "")
        return entry_cls(**raw)
    if body.provider_id:
        entry = next((p for p in saved_providers if p.id == body.provider_id), None)
        if entry is None:
            raise HTTPException(status_code=404, detail="Provider not found")
        return entry
    raise HTTPException(status_code=400, detail="Either provider_id or provider must be supplied")


async def _guarded_test_target(
    body: TestProviderRequest,
    entry,
    saved_providers,
    *,
    kind: str,
) -> tuple[str, str, str, str]:
    """Resolve ``(type, base_url, api_key, model)`` for a test and refuse
    targets a stored secret must not be sent to.

    - The base URL must pass :func:`assert_url_resolves_safely`.
    - For an inline (unsaved) entry, a key that did not come with the
      request (the saved entry's or a shared credential's) is only used
      against the URL it is stored with.
    """
    eff_type, base_url, api_key, model, _ = _resolve_test_connection(entry, kind=kind)
    if (eff_type or "").lower() != "claude":  # the Anthropic SDK ignores base_url
        try:
            await assert_url_resolves_safely(base_url, field="base_url")
        except UnsafeUrlError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if body.provider is not None and api_key:
            secret_field = "llm_api_key" if kind == "llm_vision" else "api_key"
            if api_key != (body.provider.get(secret_field) or ""):
                pid = body.provider.get("id")
                saved = next((p for p in saved_providers if p.id == pid), None) if pid else None
                if saved is not None:
                    stored_url = _resolve_test_connection(saved, kind=kind)[1]
                else:
                    cred = resolve_credential(get_config(), getattr(entry, "credential_id", ""))
                    stored_url = cred.base_url if cred else ""
                if not same_url(base_url, stored_url):
                    raise HTTPException(
                        status_code=400,
                        detail="Re-enter the API key to test against a changed base URL",
                    )
    return eff_type, base_url, api_key, model


@router.post("/test-llm-provider")
async def test_llm_provider(
    body: TestProviderRequest,
    current_user: dict = Depends(require_role("admin")),
):
    """Test connectivity to an LLM provider via its metadata endpoint.

    Hits ``GET /api/tags`` (Ollama), ``GET /v1/models`` (OpenAI-compatible),
    or ``client.models.list()`` (Anthropic). Free, instant, validates auth
    and that the configured model is available — without acquiring an
    inference slot or burning tokens.
    """
    config = get_config()
    entry = _resolve_test_entry(
        body,
        config.llm.providers,
        LlmProviderEntry,
        preserve_secret_fields=("api_key",),
        secret_urls=_LLM_SECRET_URLS,
    )
    eff_type, base_url, api_key, model = await _guarded_test_target(
        body, entry, config.llm.providers, kind="llm"
    )
    return await _probe_metadata(eff_type, base_url, api_key, model)


@router.post("/test-ocr-provider")
async def test_ocr_provider(
    body: TestProviderRequest,
    current_user: dict = Depends(require_role("admin")),
):
    """Test connectivity to an OCR provider."""
    config = get_config()
    entry = _resolve_test_entry(
        body,
        config.ocr.providers,
        OcrProviderEntry,
        preserve_secret_fields=("remote_api_key", "llm_api_key", "google_vision_key"),
        secret_urls=_OCR_SECRET_URLS,
    )

    if entry.type == "tesseract_remote":
        try:
            await assert_url_resolves_safely(entry.remote_url, field="remote_url")
        except UnsafeUrlError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    elif entry.type == "llm_vision":
        eff = await _guarded_test_target(body, entry, config.ocr.providers, kind="llm_vision")

    try:
        if entry.type == "tesseract":
            import subprocess

            result = subprocess.run(
                ["tesseract", "--version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            version = (
                result.stdout.split("\n")[0] if result.stdout else result.stderr.split("\n")[0]
            )
            return {"ok": True, "detail": f"Tesseract {version}"}

        elif entry.type == "tesseract_remote":
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(entry.remote_url.rstrip("/") + "/")
                return {"ok": True, "detail": f"Remote OCR reachable (HTTP {resp.status_code})"}

        elif entry.type == "llm_vision":
            return await _probe_metadata(*eff)

        elif entry.type == "google_vision":
            if not entry.google_vision_key:
                return {"ok": False, "error": "No Google Vision API key configured"}
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    f"https://vision.googleapis.com/v1/images:annotate?key={entry.google_vision_key}",
                    json={"requests": []},
                )
                if resp.status_code in (200, 400):
                    return {"ok": True, "detail": "Google Vision API key is valid"}
                return {"ok": False, "error": f"HTTP {resp.status_code}"}

        else:
            return {"ok": False, "error": f"Unknown provider type: {entry.type}"}

    except Exception as e:
        # Class name only: exception text can carry the remote's response.
        return {"ok": False, "error": type(e).__name__}


@router.post("/test-vision-provider")
async def test_vision_provider(
    body: TestProviderRequest,
    current_user: dict = Depends(require_role("admin")),
):
    """Test connectivity to a Vision-LLM provider via its metadata endpoint.

    Same probe as ``test-llm-provider``: ``GET /api/tags`` (Ollama),
    ``GET /v1/models`` (OpenAI), or ``client.models.list()`` (Anthropic).
    No image is uploaded, no inference is run.
    """
    config = get_config()
    entry = _resolve_test_entry(
        body,
        config.vision.providers,
        VisionLlmProviderEntry,
        preserve_secret_fields=("api_key",),
        secret_urls=_LLM_SECRET_URLS,
    )
    eff_type, base_url, api_key, model = await _guarded_test_target(
        body, entry, config.vision.providers, kind="vision"
    )
    return await _probe_metadata(eff_type, base_url, api_key, model)
