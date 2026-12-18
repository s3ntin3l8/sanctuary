"""Settings → AI & models (global, admin-only): endpoints, roles, index, workers."""

from __future__ import annotations

import logging
import shutil
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.v1.errors import ApiError
from app.core.rate_limit import limiter
from app.core.safe_error import describe_exception
from app.core.timezone import now_utc
from app.dependencies import get_current_admin, get_db
from app.models.database import Case, Document
from app.models.enums import AuditEventType
from app.schemas.settings import (
    AiHealth,
    AiHost,
    AiInstance,
    AiInstanceInput,
    AiRole,
    AiSettingsView,
    DebugCaptureUpdate,
    DebugLogFacets,
    DebugLogList,
    DebugLogRow,
    DebugLogView,
    EmbedIndex,
    ExtractionEngineUpdate,
    HoldPacketsUpdate,
    HostLimitResult,
    HostLimitUpdate,
    ModelsView,
    ReindexJob,
    Role,
    RoleHealthView,
    RoleUpdate,
    RoleUpdateResult,
    VerifierUpdate,
    VerifierView,
)
from app.services import audit_service
from app.services.ai_config import (
    VerifierSettings,
    _get_ai_section,
    _make_id,
    delete_instance,
    get_embed_config,
    get_instance,
    get_verifier_settings,
    hosts_in_use,
    list_instances,
    publish_host_limits,
    save_instance,
    save_verifier_settings,
    set_active,
    set_host_limit,
)
from app.services.ai_provider import (
    chat_provider,
    embed_provider,
    is_external_endpoint,
    normalize_base_url,
    ocr_provider,
)
from app.services.ai_settings_service import (
    AI_DEBUG_ROOT,
    ROLE_FIELD,
    ROLE_HINT,
    ROLE_LABEL,
    ROLES,
    debug_log_path,
    extract_call_section,
    fetch_models,
    probe_embed_dim,
    probe_instance,
    probe_role_health,
    provider_for,
    query_runs,
    read_debug_log,
    resolve_roles,
)
from app.services.embeddings import verify_embedding_dim
from app.services.intelligence.verifier_batch import batch_supported, pending_count
from app.services.user_settings_service import (
    get_ai_debug_capture,
    get_extraction_engine,
    get_hold_packets,
    get_reindex_job,
    set_ai_debug_capture,
    set_extraction_engine,
    set_hold_packets,
    set_reindex_running,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/settings/ai",
    tags=["settings"],
    dependencies=[Depends(get_current_admin)],
)

NO_KEY = "not-needed"


def _instance(inst: dict[str, Any]) -> AiInstance:
    key = inst.get("api_key") or NO_KEY
    return AiInstance(
        id=inst["id"],
        label=inst.get("label", ""),
        base_url=inst.get("base_url", ""),
        has_api_key=key != NO_KEY,
        is_external=is_external_endpoint(inst.get("base_url", "")),
        summary_model=inst.get("summary_model", "") or "",
        embed_model=inst.get("embed_model", "") or "",
        embed_dim=inst.get("embed_dim"),
        ocr_model=inst.get("ocr_model", "") or "",
        host_name=str(inst.get("host_name") or ""),
    )


def _role(role: str, inst: dict[str, Any]) -> AiRole:
    return AiRole(
        role=role,  # type: ignore[arg-type]
        label=ROLE_LABEL[role],
        hint=ROLE_HINT[role],
        active_id=inst.get("id") or None,
        model=inst.get(ROLE_FIELD[role], "") or "",
        embed_dim=inst.get("embed_dim") if role == "embed" else None,
    )


def _embed_index(db: Session) -> EmbedIndex:
    cfg = get_embed_config(db)
    ok, actual = verify_embedding_dim(db, cfg.embed_dim)
    return EmbedIndex(
        dim=cfg.embed_dim,
        model=cfg.embed_model or "",
        index_dim=actual,
        mismatch=not ok and actual is not None,
    )


# How long a finished (done/failed) reindex stays on the settings page. The
# stored record is only the last run's result; showing "Reindex failed" for a
# run that ended days ago just hides whether anything is wrong now.
_REINDEX_RESULT_VISIBLE = timedelta(hours=24)


def _reindex_job(db: Session) -> ReindexJob | None:
    job = get_reindex_job(db)
    if not job or not job.get("status"):
        return None
    if job["status"] != "running" and job.get("ended_at"):
        try:
            ended = datetime.fromisoformat(job["ended_at"])
        except TypeError, ValueError:
            return None
        if ended.tzinfo is None:  # a legacy/hand-written value: read it as UTC
            ended = ended.replace(tzinfo=UTC)
        if now_utc() - ended > _REINDEX_RESULT_VISIBLE:
            return None
    return ReindexJob(**job)


def _resync_workers(db: Session) -> bool:
    """Publish the host limits and resize the workers to them (after a limit,
    an active endpoint or a "Runs on" changed). True when a worker answered."""
    from app.services.worker_control import apply_pool_sizes

    try:
        publish_host_limits(db)
        res = apply_pool_sizes(db)
    except Exception as exc:  # broker down: the saved value applies at worker start
        logger.warning("Could not resize the workers: %s", describe_exception(exc))
        return False
    return any(r["live"] for r in res.values())


def _reload_providers(db: Session) -> None:
    for provider in (chat_provider, embed_provider, ocr_provider):
        provider.reload_from_db(db)


@router.get("", response_model=AiSettingsView)
def ai_settings(db: Session = Depends(get_db)):
    """Configuration only — no network probes (see /health and /models)."""
    resolved = resolve_roles(db)
    return AiSettingsView(
        instances=[_instance(i) for i in list_instances(db)],
        roles=[_role(r, resolved[r]) for r in ROLES],
        extraction_engine=get_extraction_engine(db),  # type: ignore[arg-type]
        hold_packets=get_hold_packets(db),
        tesseract_available=shutil.which("tesseract") is not None,
        hosts=[AiHost(**h) for h in hosts_in_use(db)],
        embed_index=_embed_index(db),
        reindex_job=_reindex_job(db),
    )


@router.get("/health", response_model=RoleHealthView)
async def role_health(db: Session = Depends(get_db)):
    health = await probe_role_health(db)
    return RoleHealthView(**{r: AiHealth(**health[r]) for r in ROLES})


# --- Endpoints (instances) ---------------------------------------------------


@router.post("/instances", response_model=AiInstance, status_code=201)
def create_instance(body: AiInstanceInput, db: Session = Depends(get_db)):
    instance = {
        "id": _make_id(),
        "label": body.label.strip(),
        "base_url": normalize_base_url(body.base_url),
        # API shape is auto-detected at call time; never set manually.
        "provider": "auto",
        "api_key": (body.api_key or "").strip() or NO_KEY,
        "summary_model": "",
        "embed_model": "",
        "embed_dim": None,
        "ocr_model": "",
        "host_name": body.host_name.strip(),
    }
    save_instance(db, instance)
    return _instance(instance)


@router.put("/instances/{instance_id}", response_model=AiInstance)
def update_instance(
    instance_id: str, body: AiInstanceInput, db: Session = Depends(get_db)
):
    existing = get_instance(db, instance_id)
    if not existing:
        raise ApiError(404, "not_found", "Endpoint not found.")
    api_key = existing.get("api_key", NO_KEY)
    if body.api_key is not None:
        api_key = body.api_key.strip() or NO_KEY
    instance = {
        **existing,
        "label": body.label.strip(),
        "base_url": normalize_base_url(body.base_url),
        "provider": "auto",
        "api_key": api_key,
        "host_name": body.host_name.strip(),
    }
    save_instance(db, instance)
    _reload_providers(db)
    _resync_workers(db)  # "Runs on" may have moved a role to another host
    return _instance(instance)


@router.delete("/instances/{instance_id}", status_code=204)
def remove_instance(instance_id: str, db: Session = Depends(get_db)):
    if get_instance(db, instance_id) is None:
        raise ApiError(404, "not_found", "Endpoint not found.")
    ai = _get_ai_section(db)
    if instance_id in (
        ai.get("active_chat_id"),
        ai.get("active_embed_id"),
        ai.get("active_ocr_id"),
        ai.get("active_verifier_id"),
    ):
        raise ApiError(
            409,
            "instance_active",
            "Cannot delete an endpoint in use — switch the role or the verifier "
            "to another first.",
        )
    delete_instance(db, instance_id)


@router.post("/instances/{instance_id}/test", response_model=AiHealth)
@limiter.limit("20/minute")
async def test_instance(
    instance_id: str, request: Request, db: Session = Depends(get_db)
):
    inst = get_instance(db, instance_id)
    if not inst:
        raise ApiError(404, "not_found", "Endpoint not found.")
    return AiHealth(**await probe_instance(inst))


@router.get("/instances/{instance_id}/models", response_model=ModelsView)
async def instance_models(instance_id: str, db: Session = Depends(get_db)):
    inst = get_instance(db, instance_id)
    if not inst:
        raise ApiError(404, "not_found", "Endpoint not found.")
    return ModelsView(**await fetch_models(inst))


# --- Roles -------------------------------------------------------------------


@router.put("/roles/{role}", response_model=RoleUpdateResult)
async def set_role(role: Role, body: RoleUpdate, db: Session = Depends(get_db)):
    """Point a role at an endpoint and, if ``model`` is set, pick its model."""
    inst = get_instance(db, body.instance_id)
    if not inst:
        raise ApiError(404, "not_found", "Endpoint not found.")

    field = ROLE_FIELD[role]
    model = body.model.strip()
    set_active(db, role, body.instance_id)

    warning: str | None = None
    if model:
        inst = {**inst, field: model}
        if role == "embed":
            dim, err = await probe_embed_dim(inst)
            if dim:
                inst["embed_dim"] = dim
            elif not inst.get("embed_dim"):
                # Keep the user's pick; embeddings stay gated on a known dim.
                warning = (
                    "Model saved, but the embedding dimension could not be "
                    f"detected: {err}. Embeddings stay disabled until the endpoint "
                    "is reachable — re-select the model to retry."
                )
        save_instance(db, inst)

    provider = provider_for(role)
    provider.reload_from_db(db)
    await run_in_threadpool(_resync_workers, db)  # another host may be active now
    try:
        health = await provider.probe_health()
        if health.get("ok"):
            health["provider"] = str(await provider.get_type())
    except Exception as exc:  # unreachable endpoint: report, don't fail the save
        health = {"ok": False, "detail": str(exc)}

    return RoleUpdateResult(
        role=_role(role, inst),
        health=AiHealth(**health),
        warning=warning,
        embed_index=_embed_index(db),
    )


# --- Verifier ----------------------------------------------------------------


def _verifier_view(db: Session) -> VerifierView:
    vs = get_verifier_settings(db)
    inst = get_instance(db, vs.instance_id) if vs.instance_id else None
    return VerifierView(
        enabled=vs.enabled,
        instance_id=vs.instance_id if inst else None,
        endpoint_label=inst.get("label") if inst else None,
        model=vs.model,
        groups=list(vs.groups),  # type: ignore[arg-type]
        all_cases=vs.all_cases,
        case_ids=list(vs.case_ids),
        is_external=inst is not None and is_external_endpoint(inst.get("base_url", "")),
        batch=vs.batch,
        batch_supported=batch_supported(db),
        batch_pending=pending_count(db),
    )


@router.get("/verifier", response_model=VerifierView)
def verifier_settings(db: Session = Depends(get_db)):
    """The opt-in verifier (a second model checking the local AI's output)."""
    return _verifier_view(db)


@router.put("/verifier", response_model=VerifierView)
def update_verifier(body: VerifierUpdate, db: Session = Depends(get_db)):
    """Switch the verifier, pick its endpoint and model, its groups and cases.

    Turning it on needs an endpoint, a model, a group and a case scope; while
    it is off the rest may be saved incomplete.
    """
    instance_id = (body.instance_id or "").strip() or None
    if instance_id and get_instance(db, instance_id) is None:
        raise ApiError(404, "not_found", "Endpoint not found.")
    case_ids: list[str] = []
    for raw in body.case_ids:
        case_id = raw.strip()
        if case_id in case_ids:
            continue
        case = db.get(Case, case_id) if case_id else None
        if case is None or case.id == "_TRIAGE":
            raise ApiError(422, "unknown_case", f"Case {case_id!r} does not exist.")
        case_ids.append(case.id)
    groups = list(dict.fromkeys(body.groups))
    model = body.model.strip()
    if body.enabled and not (
        instance_id and model and groups and (body.all_cases or case_ids)
    ):
        raise ApiError(
            422,
            "verifier_incomplete",
            "Pick an endpoint, a model, at least one stage and the cases to check "
            "before turning the verifier on.",
        )
    current = get_verifier_settings(db)
    save_verifier_settings(
        db,
        VerifierSettings(
            enabled=body.enabled,
            instance_id=instance_id,
            model=model,
            groups=tuple(groups),
            all_cases=body.all_cases,
            case_ids=tuple(case_ids),
            batch=current.batch if body.batch is None else body.batch,
        ),
    )
    return _verifier_view(db)


# --- Embedding index ---------------------------------------------------------


def _start_reindex(db: Session, *, embed_dim: int) -> ReindexJob:
    from app.tasks.dispatch import dispatch_task
    from app.tasks.generate_embedding import reindex_all_embeddings_task

    total = db.query(Document).filter(Document.content.isnot(None)).count()
    set_reindex_running(db, total=total, embed_dim=embed_dim)
    db.commit()
    dispatch_task(reindex_all_embeddings_task)
    job = _reindex_job(db)
    assert job is not None
    return job


def _refuse_if_running(db: Session) -> None:
    existing = get_reindex_job(db)
    if existing and existing.get("status") == "running":
        raise ApiError(409, "reindex_running", "A reindex is already in flight.")


@router.post("/reindex", response_model=ReindexJob)
@limiter.limit("5/minute")
def reindex(request: Request, db: Session = Depends(get_db)):
    """Re-embed every document with the current settings (no column change)."""
    _refuse_if_running(db)
    embed_provider.reload_from_db(db)
    cfg = get_embed_config(db)
    audit_service.record(db, AuditEventType.MAINTENANCE_REINDEX_DOCUMENTS)
    return _start_reindex(db, embed_dim=cfg.embed_dim)


@router.post("/rebuild-index", response_model=ReindexJob)
@limiter.limit("5/minute")
def rebuild_index(request: Request, db: Session = Depends(get_db)):
    """Resize both pgvector columns to the configured dimension, then re-embed."""
    cfg = get_embed_config(db)
    embed_dim = cfg.embed_dim
    if not (64 <= embed_dim <= 4096):
        raise ApiError(
            400, "embed_dim_out_of_range", f"embed_dim={embed_dim} out of range 64–4096"
        )
    _refuse_if_running(db)
    embed_provider.reload_from_db(db)
    try:
        # A pgvector column can only change dimension once every row is
        # NULL/empty: chunks are purely derived (delete them); claims are
        # domain data (clear only the embedding column).
        db.execute(text("DELETE FROM document_chunks"))
        db.execute(
            text(
                f"ALTER TABLE document_chunks ALTER COLUMN embedding TYPE vector({embed_dim})"
            )
        )
        db.execute(text("UPDATE claims SET embedding = NULL"))
        db.execute(
            text(f"ALTER TABLE claims ALTER COLUMN embedding TYPE vector({embed_dim})")
        )
        audit_service.record(db, AuditEventType.MAINTENANCE_REBUILD_INDEX)
        db.commit()
    except Exception as exc:
        logger.error(
            "Failed to resize embedding columns to dim=%s: %s",
            embed_dim,
            describe_exception(exc),
        )
        db.rollback()
        raise ApiError(
            500, "index_resize_failed", "Index resize failed — see server log"
        ) from exc
    return _start_reindex(db, embed_dim=embed_dim)


@router.get("/reindex/status", response_model=ReindexJob | None)
def reindex_status(db: Session = Depends(get_db)):
    return _reindex_job(db)


# --- Workers and engines -----------------------------------------------------


@router.put("/extraction-engine", response_model=ExtractionEngineUpdate)
def set_engine(body: ExtractionEngineUpdate, db: Session = Depends(get_db)):
    set_extraction_engine(db, body.engine)
    return body


@router.put("/hold-packets", response_model=HoldPacketsUpdate)
def hold_packets(body: HoldPacketsUpdate, db: Session = Depends(get_db)):
    """Switch the packet hold. Turning it off releases every document held."""
    from app.services.ingestion import packet_hold

    set_hold_packets(db, body.enabled)
    if not body.enabled:
        packet_hold.release_all(db)
    return body


@router.put("/hosts", response_model=HostLimitResult)
def host_limit(body: HostLimitUpdate, db: Session = Depends(get_db)):
    """Set how many requests a host takes at once; its workers follow live."""
    host = body.host.strip().lower()
    if host not in {h["host"] for h in hosts_in_use(db)}:
        raise ApiError(404, "not_found", "No active role runs on that host.")
    set_host_limit(db, host, body.limit)
    applied = _resync_workers(db)
    return HostLimitResult(host=host, limit=body.limit, applied_live=applied)


@router.put("/debug-capture", response_model=DebugCaptureUpdate)
def debug_capture(body: DebugCaptureUpdate, db: Session = Depends(get_db)):
    set_ai_debug_capture(db, body.enabled)
    return body


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) else None


@router.get("/logs", response_model=DebugLogList)
def ai_logs(
    limit: int = Query(100, ge=1, le=500),
    kind: str | None = None,
    stage: str | None = None,
    model: str | None = None,
    status: str | None = Query(None, pattern="^(ok|error)$"),
    doc_id: int | None = None,
    batch_id: int | None = None,
    q: str | None = Query(None, max_length=200),
    db: Session = Depends(get_db),
):
    """Recent AI calls from the local runs index, newest first, optionally filtered."""
    rows, facets = query_runs(
        AI_DEBUG_ROOT / "runs.jsonl",
        limit=limit,
        kind=kind,
        stage=stage,
        model=model,
        status=status,
        doc_id=doc_id,
        batch_id=batch_id,
        q=q,
    )
    return DebugLogList(
        rows=[
            DebugLogRow(
                ts=r.get("ts"),
                kind=r.get("kind"),
                scope_id=None if r.get("scope_id") is None else str(r.get("scope_id")),
                stage=r.get("stage"),
                model=r.get("model"),
                provider=r.get("provider"),
                duration_ms=_opt_int(r.get("duration_ms")),
                ttfb_ms=_opt_int(r.get("ttfb_ms")),
                status=r.get("status"),
                error=r.get("error"),
                doc_id=_opt_int(r.get("doc_id")),
                batch_id=_opt_int(r.get("batch_id")),
                case_id=r.get("case_id"),
                prompt_tokens=_opt_int(r.get("prompt_tokens")),
                completion_tokens=_opt_int(r.get("completion_tokens")),
                reasoning_tokens=_opt_int(r.get("reasoning_tokens")),
                watchdog=r.get("watchdog"),
                path=debug_log_path(r),
            )
            for r in rows
        ],
        facets=DebugLogFacets(**facets),
        log_root=str(AI_DEBUG_ROOT),
        ai_debug_capture=get_ai_debug_capture(db),
    )


@router.get("/logs/view", response_model=DebugLogView)
def ai_log_view(
    path: str = Query(min_length=1, max_length=500),
    stage: str | None = Query(None, max_length=100),
    ts: str | None = Query(None, max_length=64),
):
    """A call's debug log. With ``stage`` and ``ts`` only that call's block is returned."""
    try:
        body = read_debug_log(path)
    except ValueError as exc:
        raise ApiError(422, "invalid_path", str(exc)) from exc
    if body is None:
        raise ApiError(404, "not_found", "Log file not found.")
    if stage and ts:
        body = extract_call_section(body, stage, ts) or body
    return DebugLogView(path=path, body=body)
