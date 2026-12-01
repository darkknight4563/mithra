"""Scripted demo endpoints for live investor / accelerator demonstrations."""

import asyncio

from fastapi import APIRouter, Depends, Request

from app.services.controller import controller
from app.services.security import Actor, audit_log, require_control

router = APIRouter(prefix="/api/demo", tags=["demo"])


@router.post("/run")
async def run(request: Request, actor: Actor = Depends(require_control)) -> dict:
    """Kick off the full scripted demo sequence (non-blocking, ~74s)."""
    if controller.demo_active:
        return {"started": False, "reason": "a demo is already running"}
    audit_log.record(
        actor=actor.label,
        action="DEMO_RUN",
        target="sim:demo",
        outcome="EXECUTED",
        detail="started full demo",
        source_ip=request.client.host if request.client else None,
    )
    asyncio.create_task(controller.run_demo())
    return {"started": True, "durationSeconds": 82}


@router.post("/failsafe")
async def failsafe(request: Request, actor: Actor = Depends(require_control)) -> dict:
    """Kick off the standalone generator-fault / failsafe demonstration (~19s)."""
    if controller.demo_active:
        return {"started": False, "reason": "a demo is already running"}
    audit_log.record(
        actor=actor.label,
        action="DEMO_FAILSAFE",
        target="sim:failsafe",
        outcome="EXECUTED",
        detail="started failsafe demo",
        source_ip=request.client.host if request.client else None,
    )
    asyncio.create_task(controller.demo_failsafe())
    return {"started": True, "durationSeconds": 19}
