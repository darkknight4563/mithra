"""FastAPI application entrypoint.

Wires CORS, the REST + WebSocket routers, and runs the control loop as a
background task for the lifetime of the app.
"""

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.models import HealthResponse
from app.routers import controller as controller_router
from app.routers import demo, economics, history, logs, miners, plc, scenario, site, ws
from app.routers.ws import broadcast_snapshot
from app.services.controller import controller
from app.services.security import audit_log, validate_startup_config
from app.services.storage import historian_store
from app.services.telemetry import OutboundTelemetryPublisher

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
LAB_DIR = os.path.join(STATIC_DIR, "lab")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Validate config, start control loop + optional outbound telemetry, stop cleanly."""
    warnings = validate_startup_config(settings)
    audit_log.configure_path(settings.audit_log_path)
    historian_store.reconfigure(settings.historian_db_path)
    for warn in warnings:
        controller.log("WARN", f"Startup warning: {warn}")
    # Seed a believable recent log history so the Logs page isn't empty.
    controller.seed_history()
    # Start the control loop and have each tick push WS updates.
    controller.set_tick_hook(broadcast_snapshot)
    task = asyncio.create_task(controller.run())
    telemetry_pub = None
    telemetry_task = None
    if settings.telemetry_url.strip():
        telemetry_pub = OutboundTelemetryPublisher(
            controller,
            settings.telemetry_url,
            token=settings.telemetry_token,
            interval_s=settings.telemetry_interval_s,
            allow_insecure_http=settings.telemetry_allow_insecure_http,
        )
        telemetry_task = asyncio.create_task(telemetry_pub.run())
    try:
        yield
    finally:
        if telemetry_pub is not None and telemetry_task is not None:
            telemetry_pub.stop()
            telemetry_task.cancel()
            try:
                await telemetry_task
            except asyncio.CancelledError:
                pass
        controller.stop()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title=settings.app_name, version=settings.version, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_origin_regex=settings.allowed_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(plc.router)
app.include_router(miners.router)
app.include_router(controller_router.router)
app.include_router(logs.router)
app.include_router(scenario.router)
app.include_router(demo.router)
app.include_router(economics.router)
app.include_router(site.router)
app.include_router(history.router)
app.include_router(ws.router)


@app.get("/health", response_model=HealthResponse, tags=["system"])
async def health() -> HealthResponse:
    """Liveness probe used by the dashboard and orchestration."""
    return HealthResponse(status="ok")


@app.get("/", include_in_schema=False)
async def dashboard() -> FileResponse:
    """Serve the bundled control-room dashboard (now incl. the ROI panel)."""
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/lab", include_in_schema=False)
async def lab_redirect() -> RedirectResponse:
    """Send /lab to /lab/ so relative asset paths resolve."""
    return RedirectResponse(url="/lab/", status_code=307)


# Island Lab: static concept demo (3D plant sim) plus the explainer film.
# Mounted last so it never shadows the API routes. StaticFiles serves
# index.html for /lab/ and supports HTTP range requests for the MP4.
app.mount("/lab", StaticFiles(directory=LAB_DIR, html=True), name="lab")
