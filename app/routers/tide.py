"""OpenAI Batch-compatible REST API and Tide governor endpoints.

Endpoints:
  * ``POST /v1/files`` — upload raw or gzipped JSONL batch input (control role)
  * ``GET /v1/files/{file_id}`` — file metadata (read role)
  * ``GET /v1/files/{file_id}/content`` — raw or gzip-compressed JSONL (read role)
  * ``POST /v1/batches`` — enqueue a durable store-and-forward batch (control role)
  * ``GET /v1/batches`` & ``GET /v1/batches/{batch_id}`` — batch status (read role)
  * ``POST /v1/batches/{batch_id}/cancel`` — cancel pending requests (control role)
  * ``GET /api/tide/status`` — governor headroom, concurrency, merit-order state
  * ``POST /api/tide/dispatch-config`` — update live hashprice / token-price inputs
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as email_default_policy
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.config import settings
from app.services.controller import controller
from app.services.security import Actor, audit_log, require_control, require_read
from app.tide.dispatcher import DispatchConfig, MeritOrderDispatcher
from app.tide.governor import HeadroomSignal, TideGovernor
from app.tide.store import TideStore
from app.tide.workers import build_worker

router = APIRouter(tags=["tide"])

# Module-level singleton services (reconfigured in app lifespan or tests).
tide_store = TideStore(settings.tide_db_path)
tide_dispatcher = MeritOrderDispatcher(
    DispatchConfig(
        hashprice_usd_ph_day=settings.tide_hashprice_usd_ph_day,
        fleet_j_per_th=settings.tide_fleet_j_per_th,
        token_price_usd_per_m=settings.tide_token_price_usd_per_m,
        gpu_amortisation_usd_per_kwh=settings.tide_gpu_amortisation_usd_per_kwh,
        ai_min_kw=settings.tide_ai_min_kw,
        ai_max_kw=settings.tide_ai_max_kw,
    )
)
tide_worker = build_worker(
    settings.tide_worker_backend,
    base_url=settings.tide_worker_url,
    api_key=settings.tide_worker_api_key,
    max_concurrency=settings.tide_max_concurrency,
)
tide_governor = TideGovernor(
    tide_store,
    tide_worker,
    dispatcher=tide_dispatcher,
    gpu_tier=controller.gpu,
    stale_after_s=settings.tide_stale_after_s,
    max_concurrency_ceiling=settings.tide_max_concurrency,
)


def build_headroom_signal_from_controller() -> HeadroomSignal:
    """Construct a 1 s ``HeadroomSignal`` from Mithra's live ``controller``."""
    readings = controller.recent_readings()
    plc = readings[-1] if readings else controller.plc.read_power()
    cap_kw = controller.available_capacity_kw(plc)
    dispatchable = max(0.0, 0.85 * cap_kw - settings.aux_priority_kw)
    units = plc.units_online if plc.units_online is not None else controller.gensets_installed
    ramp_kw_s = max(1, units) * 0.25 * controller.genset_rated_kw
    relay_open = bool(controller.last_relay and not controller.last_relay.breaker_52m_closed)
    safe_state = bool(controller.watchdog and controller.watchdog.status().safe_state_active)
    return HeadroomSignal(
        timestamp=plc.timestamp if plc.timestamp else datetime.now(timezone.utc),
        available_headroom_kw=dispatchable,
        genset_ramp_kw_s=ramp_kw_s,
        bus_hz=controller.state.latest_hz,
        nominal_hz=controller.nominal_hz,
        bess_kw=controller.state.bess_kw or 0.0,
        bess_soc_pct=controller.state.bess_soc_pct,
        safe_state=safe_state,
        breaker_52m_open=relay_open,
    )


class CreateBatchRequest(BaseModel):
    """OpenAI ``POST /v1/batches`` request body."""

    input_file_id: str
    endpoint: str = "/v1/chat/completions"
    completion_window: str = "24h"
    metadata: Optional[dict[str, Any]] = None


class DispatchConfigUpdate(BaseModel):
    """Runtime economic update for merit-order hash-vs-tokens dispatch."""

    hashprice_usd_ph_day: Optional[float] = Field(default=None, ge=0.0)
    fleet_j_per_th: Optional[float] = Field(default=None, gt=0.0)
    token_price_usd_per_m: Optional[float] = Field(default=None, ge=0.0)
    gpu_amortisation_usd_per_kwh: Optional[float] = Field(default=None, ge=0.0)
    ai_min_kw: Optional[float] = Field(default=None, ge=0.0)
    ai_max_kw: Optional[float] = Field(default=None, ge=0.0)


def _extract_upload(
    content_type: str, body: bytes, default_filename: str, default_purpose: str
) -> tuple[str, str, bytes]:
    """Parse multipart/form-data (stdlib, no python-multipart) or raw JSONL/gzip."""
    if "multipart/form-data" in content_type.lower():
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
        msg = BytesParser(policy=email_default_policy).parsebytes(header + body)
        filename = default_filename
        purpose = default_purpose
        file_bytes = b""
        if msg.is_multipart():
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                payload = part.get_payload(decode=True) or b""
                if name == "file":
                    file_bytes = payload
                    fn = part.get_filename()
                    if fn:
                        filename = fn
                elif name == "purpose" and payload:
                    purpose = payload.decode("utf-8", errors="replace").strip()
        return filename, purpose, file_bytes
    return default_filename, default_purpose, body


@router.post("/v1/files")
async def upload_batch_file(
    request: Request,
    filename: str = Query(default="batch.jsonl"),
    purpose: str = Query(default="batch"),
    actor: Actor = Depends(require_control),
) -> dict[str, Any]:
    """Upload a raw, gzipped, or multipart JSONL batch file (OpenAI Files shape)."""
    body = await request.body()
    ctype = request.headers.get("content-type", "")
    fn, purp, raw = _extract_upload(ctype, body, filename, purpose)
    if not raw:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    rec = tide_store.save_file(fn, raw, purpose=purp)
    audit_log.record(
        actor=actor.label,
        action="TIDE_FILE_UPLOAD",
        target=rec.id,
        outcome="EXECUTED",
        detail=f"bytes={rec.bytes}",
        source_ip=request.client.host if request.client else None,
    )
    return {
        "id": rec.id,
        "object": "file",
        "bytes": rec.bytes,
        "created_at": rec.created_at,
        "filename": rec.filename,
        "purpose": rec.purpose,
    }


@router.get("/v1/files/{file_id}", dependencies=[Depends(require_read)])
async def get_batch_file(file_id: str) -> dict[str, Any]:
    """Return metadata for a stored Tide batch file."""
    rec = tide_store.get_file(file_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="File not found")
    return {
        "id": rec.id,
        "object": "file",
        "bytes": rec.bytes,
        "created_at": rec.created_at,
        "filename": rec.filename,
        "purpose": rec.purpose,
    }


@router.get("/v1/files/{file_id}/content", dependencies=[Depends(require_read)])
async def get_batch_file_content(
    file_id: str,
    compress: Optional[str] = Query(default=None, description="Set 'gzip' for compressed uplink."),
) -> Response:
    """Download stored JSONL file content, optionally gzip-compressed."""
    use_gz = (compress or "").lower() == "gzip"
    data = tide_store.get_file_content(file_id, compress=use_gz)
    if data is None:
        raise HTTPException(status_code=404, detail="File not found")
    headers = {"Content-Encoding": "gzip"} if use_gz else {}
    media = "application/gzip" if use_gz else "application/jsonl"
    return Response(content=data, media_type=media, headers=headers)


@router.post("/v1/batches")
async def create_batch(
    payload: CreateBatchRequest,
    request: Request,
    actor: Actor = Depends(require_control),
) -> dict[str, Any]:
    """Create a durable store-and-forward batch inference job."""
    try:
        job = tide_store.create_batch(
            input_file_id=payload.input_file_id,
            endpoint=payload.endpoint,
            completion_window=payload.completion_window,
            metadata=payload.metadata,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_log.record(
        actor=actor.label,
        action="TIDE_BATCH_CREATE",
        target=job.id,
        outcome="EXECUTED",
        detail=f"requests={job.request_counts['total']}",
        source_ip=request.client.host if request.client else None,
    )
    return job.to_openai_dict()


@router.get("/v1/batches", dependencies=[Depends(require_read)])
async def list_batches(limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    """List recent Tide batch jobs."""
    jobs = tide_store.list_batches(limit=limit)
    return {"object": "list", "data": [j.to_openai_dict() for j in jobs]}


@router.get("/v1/batches/{batch_id}", dependencies=[Depends(require_read)])
async def get_batch(batch_id: str) -> dict[str, Any]:
    """Fetch one Tide batch job and its completion counts."""
    job = tide_store.get_batch(batch_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    return job.to_openai_dict()


@router.post("/v1/batches/{batch_id}/cancel")
async def cancel_batch(
    batch_id: str,
    request: Request,
    actor: Actor = Depends(require_control),
) -> dict[str, Any]:
    """Cancel remaining pending requests in a batch job."""
    job = tide_store.cancel_batch(batch_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    audit_log.record(
        actor=actor.label,
        action="TIDE_BATCH_CANCEL",
        target=batch_id,
        outcome="EXECUTED",
        detail=f"status={job.status}",
        source_ip=request.client.host if request.client else None,
    )
    return job.to_openai_dict()


@router.get("/api/tide/status", dependencies=[Depends(require_read)])
async def tide_status() -> dict[str, Any]:
    """Return Tide governor state, queue depth, and merit-order dispatch split."""
    if tide_governor.last_decision is None:
        tide_governor.evaluate(build_headroom_signal_from_controller())
    return tide_governor.status_dict()


@router.post("/api/tide/dispatch-config")
async def update_tide_dispatch_config(
    payload: DispatchConfigUpdate,
    request: Request,
    actor: Actor = Depends(require_control),
) -> dict[str, Any]:
    """Update live merit-order economic inputs (hashprice, J/TH, token price)."""
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    cfg = tide_dispatcher.update_config(**updates)
    tide_governor.evaluate(build_headroom_signal_from_controller())
    audit_log.record(
        actor=actor.label,
        action="TIDE_DISPATCH_CONFIG",
        target="tide:dispatcher",
        outcome="EXECUTED",
        detail=str(updates),
        source_ip=request.client.host if request.client else None,
    )
    return {
        "ok": True,
        "config": {
            "hashprice_usd_ph_day": cfg.hashprice_usd_ph_day,
            "fleet_j_per_th": cfg.fleet_j_per_th,
            "token_price_usd_per_m": cfg.token_price_usd_per_m,
            "gpu_amortisation_usd_per_kwh": cfg.gpu_amortisation_usd_per_kwh,
            "ai_min_kw": cfg.ai_min_kw,
            "ai_max_kw": cfg.ai_max_kw,
        },
        "status": tide_governor.status_dict(),
    }
