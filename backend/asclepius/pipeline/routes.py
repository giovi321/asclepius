"""Pipeline status and control API routes."""

import asyncio
import logging

import aiosqlite
from fastapi import APIRouter, Depends, Request

from asclepius.auth.session import get_current_user, require_role
from asclepius.authz import accessible_patient_ids
from asclepius.config import get_config
from asclepius.db.connection import get_db

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/status")
async def get_pipeline_status(
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    from asclepius.pipeline.processor import pipeline_status as status
    from asclepius.llm.gate import snapshot as gate_snapshot
    from asclepius.config import get_config

    app_state = request.app.state
    task = getattr(app_state, "pipeline_task", None)
    watcher_active = task is not None and not task.done()
    worker = getattr(app_state, "pipeline_worker", None)
    worker_alive = worker is not None and worker.is_alive()

    # Enrich the gate snapshot with user-chosen display names, so the top-bar
    # chip reads "Chandra" instead of "fredrezones55/chandra-ocr-2". Matching
    # on (credential_id, raw_model) against the three provider lists.
    queues = gate_snapshot()
    config = get_config()
    for q in queues:
        cred_id = q.get("credential_id", "")
        kind = q.get("kind", "llm")
        labels = []
        for raw_model in q.get("models", []):
            labels.append(
                _resolve_model_display_name(config, kind, cred_id, raw_model) or raw_model
            )
        q["display_names"] = labels
        q["display_name"] = labels[0] if labels else q.get("model", "")

    # Annotate current_job + queued_jobs with display names for the provider
    # IDs they reference, so the dashboard widget can render the user's
    # friendly name (e.g. "Chandra OCR") instead of the synthetic config id
    # ("ocr-1777371050725"). Additive — the original ``providers`` dict is
    # left in place because it's still used to match the active stage by id.
    enriched = dict(status)
    current_job = enriched.get("current_job")
    if isinstance(current_job, dict) and current_job.get("providers"):
        current_job = dict(current_job)
        current_job["provider_names"] = _provider_display_names(config, current_job["providers"])
        enriched["current_job"] = current_job
    queued_jobs = enriched.get("queued_jobs")
    if isinstance(queued_jobs, list):
        new_queued = []
        for entry in queued_jobs:
            if isinstance(entry, dict) and entry.get("providers"):
                entry = dict(entry)
                entry["provider_names"] = _provider_display_names(config, entry["providers"])
            new_queued.append(entry)
        enriched["queued_jobs"] = new_queued

    allowed = await accessible_patient_ids(db, current_user["id"])
    if allowed is not None:
        enriched = await _redact_status_for(db, enriched, allowed)

    return {
        **enriched,
        "watcher_active": watcher_active,
        "worker_alive": worker_alive,
        "auto_stopped": getattr(app_state, "pipeline_auto_stopped", False),
        "auto_stop_reason": getattr(app_state, "pipeline_auto_stop_reason", ""),
        "llm_queues": queues,
    }


async def _redact_status_for(db: aiosqlite.Connection, status: dict, allowed: set[int]) -> dict:
    """Strip file names a non-admin may not see from the status payload.

    Filenames of jobs on documents of accessible patients stay (the
    document page shows its own job); every other name is blanked. Counts
    and stage progress are kept so the global activity strip still works.
    """
    out = dict(status)
    doc_ids = set()
    jobs = [out.get("current_job")] + list(out.get("queued_jobs") or [])
    for job in jobs:
        if isinstance(job, dict) and isinstance(job.get("doc_id"), int):
            doc_ids.add(job["doc_id"])
    if out.get("processing_doc_id") is not None:
        doc_ids.add(out["processing_doc_id"])
    visible: set[int] = set()
    if doc_ids and allowed:
        ids = sorted(doc_ids)
        cur = await db.execute(
            f"SELECT id, patient_id FROM documents WHERE id IN ({','.join('?' * len(ids))})",
            ids,
        )
        visible = {r[0] for r in await cur.fetchall() if r[1] in allowed}

    def redact_job(job):
        if not isinstance(job, dict) or job.get("doc_id") in visible:
            return job
        job = dict(job)
        for key in ("filename", "label"):
            if key in job:
                job[key] = None
        return job

    out["current_job"] = redact_job(out.get("current_job"))
    out["queued_jobs"] = [redact_job(j) for j in out.get("queued_jobs") or []]
    if out.get("processing_doc_id") not in visible:
        out["processing"] = None
    out["last_processed"] = None
    out["queued_files"] = [
        {**f, "filename": None} if isinstance(f, dict) else None
        for f in out.get("queued_files") or []
    ]
    out["recent_errors"] = [
        {**e, "file": None, "error": None} if isinstance(e, dict) else None
        for e in out.get("recent_errors") or []
    ]
    return out


def _provider_display_names(config, providers: dict) -> dict:
    """Map a job's ``{family: provider_id}`` dict to ``{family: display_name}``.

    Looks each id up in the matching config provider list; falls back to the
    raw model string and finally to the id itself when nothing better is set.
    """
    family_to_list = {
        "ocr": config.ocr.providers,
        "llm": config.llm.providers,
        "vision": config.vision.providers,
    }
    out: dict[str, str] = {}
    for family, provider_id in providers.items():
        if not provider_id:
            continue
        candidates = family_to_list.get(family) or []
        match = next((p for p in candidates if p.id == provider_id), None)
        if match:
            label = (match.name or "").strip()
            if not label:
                # OCR llm_vision entries store the model on ``llm_model``,
                # everything else on ``model``.
                label = (
                    getattr(match, "model", "") or getattr(match, "llm_model", "") or ""
                ).strip()
            out[family] = label or provider_id
        else:
            out[family] = provider_id
    return out


def _resolve_model_display_name(config, kind: str, credential_id: str, raw_model: str) -> str:
    """Return the user-chosen ``name`` for a (credential, model) tuple in the
    given kind's provider list, or ``""`` if no entry matches.

    Falls back through progressively looser matches so edge cases — legacy
    entries without a ``credential_id``, synthetic ``legacy-vision-*``
    credential ids registered by the OCR wrapper, or unusual
    configurations — still land on the user's friendly name whenever a
    single entry unambiguously owns the raw model string.
    """
    if not raw_model:
        return ""
    if kind == "llm":
        candidates = config.llm.providers
        key = "model"
    elif kind == "vision":
        candidates = config.vision.providers
        key = "model"
    elif kind == "ocr":
        # LLM-vision OCR entries register with their llm_model as the "model"
        # string in the gate; the user-chosen display name is on entry.name.
        candidates = config.ocr.providers
        key = "llm_model"
    else:
        return ""

    # 1. Strict match: same credential + same raw model.
    for p in candidates:
        if p.credential_id == credential_id and getattr(p, key, "") == raw_model:
            if p.name:
                return p.name

    # 2. Loose match on model alone — handles (a) OCR entries registered
    #    under a synthetic "legacy-vision-*" credential id because the
    #    entry had no credential_id set, and (b) configs where the OCR
    #    entry's credential_id drifted from the actual credential in use.
    named = [p for p in candidates if getattr(p, key, "") == raw_model and p.name]
    if len(named) == 1:
        return named[0].name

    if len(named) == 0:
        logger.debug(
            "display-name lookup miss: kind=%s credential=%s model=%s",
            kind,
            credential_id,
            raw_model,
        )
    return ""


@router.post("/start")
async def start_pipeline(request: Request, current_user: dict = Depends(require_role("admin"))):
    """Start the pipeline watcher at runtime."""
    app_state = request.app.state
    task = getattr(app_state, "pipeline_task", None)

    if task is not None and not task.done():
        return {"status": "already_running"}

    config = get_config()
    from asclepius.pipeline.watcher import start_watcher

    app_state.pipeline_task = asyncio.create_task(start_watcher(config, app_state))
    return {"status": "started"}


@router.post("/stop")
async def stop_pipeline(request: Request, current_user: dict = Depends(require_role("admin"))):
    """Stop the pipeline watcher at runtime."""
    app_state = request.app.state
    task = getattr(app_state, "pipeline_task", None)

    if task is None or task.done():
        return {"status": "already_stopped"}

    task.cancel()
    app_state.pipeline_task = None
    app_state.pipeline_auto_stopped = False
    app_state.pipeline_auto_stop_reason = ""
    return {"status": "stopped"}
