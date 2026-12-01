"""Historian time-series and operational alerts REST endpoints."""

from __future__ import annotations

import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse

from app.schemas import AlertResponse, AlertsResponse, HistoryResponse
from app.services.security import Actor, audit_log, require_control, require_read
from app.services.storage import historian_store

router = APIRouter(prefix="/api", tags=["history"])


@router.get("/history", response_model=HistoryResponse, dependencies=[Depends(require_read)])
async def get_history(
    limit: int = 300,
    since_seconds: Optional[float] = None,
) -> HistoryResponse:
    """Return persisted SQLite time-series samples (oldest to newest)."""
    since_epoch = time.time() - since_seconds if since_seconds is not None else None
    items = historian_store.query_samples(since_epoch=since_epoch, limit=limit)
    return HistoryResponse(count=len(items), items=items)


@router.get(
    "/history/export.csv",
    response_class=PlainTextResponse,
    dependencies=[Depends(require_read)],
)
async def export_history_csv(limit: int = 1000) -> PlainTextResponse:
    """Download persisted telemetry samples as study-compatible CSV."""
    csv_text = historian_store.export_csv(limit=limit)
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="mithra-historian.csv"'},
    )


@router.get("/alerts", response_model=AlertsResponse, dependencies=[Depends(require_read)])
async def get_alerts(active_only: bool = False, limit: int = 100) -> AlertsResponse:
    """Return operational alerts (newest first) plus count of active alerts."""
    items = historian_store.list_alerts(active_only=active_only, limit=limit)
    active = sum(1 for a in historian_store.list_alerts(active_only=True, limit=500))
    return AlertsResponse(activeCount=active, items=items)


@router.post("/alerts/{alert_id}/ack", response_model=AlertResponse)
async def ack_alert(
    alert_id: int,
    request: Request,
    actor: Actor = Depends(require_control),
) -> AlertResponse:
    """Acknowledge an operational alert (audited control action)."""
    updated = historian_store.acknowledge_alert(alert_id)
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found")
    audit_log.record(
        actor=actor.label,
        action="ALERT_ACK",
        target=f"alert:{alert_id}",
        outcome="EXECUTED",
        detail=f"code={updated.code}",
        source_ip=request.client.host if request.client else None,
    )
    return AlertResponse(alert=updated)
