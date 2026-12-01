"""Activity log and control audit log REST endpoints."""

from typing import Optional

from fastapi import APIRouter, Depends

from app.schemas import AuditLogResponse, LogsResponse
from app.services.controller import controller
from app.services.security import audit_log, require_read

router = APIRouter(prefix="/api", tags=["logs"], dependencies=[Depends(require_read)])


@router.get("/logs", response_model=LogsResponse)
async def get_logs(level: Optional[str] = None, limit: int = 100) -> LogsResponse:
    """Return recent log events, newest first, optionally filtered by level."""
    all_logs = controller.recent_logs()
    items = list(reversed(all_logs))  # newest first
    if level:
        items = [e for e in items if e.level == level]
    return LogsResponse(
        items=items[:limit],
        total=len(all_logs),
        dropped=controller.logs_dropped,
    )


@router.get("/audit", response_model=AuditLogResponse)
async def get_audit(limit: int = 100) -> AuditLogResponse:
    """Return recent control-action and access-denial audit entries (newest first)."""
    items = list(reversed(audit_log.recent(limit=limit)))
    return AuditLogResponse(items=items)
