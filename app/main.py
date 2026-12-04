"""FastAPI application entrypoint.

Wires CORS, the REST + WebSocket routers, and runs the control loop as a
background task for the lifetime of the app.
"""

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.models import HealthResponse
from app.routers import controller as controller_router
from app.routers import demo, economics, history, logs, miners, plc, scenario, site, tide, ws
from app.routers.ws import broadcast_snapshot
from app.schemas import WatchdogStateResponse
from app.services.controller import controller
from app.services.security import audit_log, require_read, validate_startup_config
from app.services.storage import historian_store
from app.services.telemetry import OutboundTelemetryPublisher
from app.services.watchdog import ControllerSupervisor, ControllerWatchdog

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
LAB_DIR = os.path.join(STATIC_DIR, "lab")

watchdog = ControllerWatchdog(
    controller,
    timeout_s=settings.watchdog_timeout_s,
    heartbeat_path=settings.watchdog_heartbeat_path,
    audit=audit_log,
    store=historian_store,
)
controller.watchdog = watchdog


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Validate config, supervise control loop + watchdog + telemetry, stop cleanly."""
    warnings = validate_startup_config(settings)
    audit_log.configure_path(settings.audit_log_path)
    historian_store.reconfigure(settings.historian_db_path)
    watchdog.configure(
        timeout_s=settings.watchdog_timeout_s,
        heartbeat_path=settings.watchdog_heartbeat_path,
    )
    watchdog.beat()
    for warn in warnings:
        controller.log("WARN", f"Startup warning: {warn}")
    # Seed a believable recent log history so the Logs page isn't empty.
    controller.seed_history()
    # Start supervised control loop and watchdog monitor.
    controller.set_tick_hook(broadcast_snapshot)
    supervisor = ControllerSupervisor(
        controller,
        watchdog,
        max_restarts=settings.watchdog_max_restarts,
        backoff_initial_s=settings.watchdog_backoff_initial_s,
        backoff_max_s=settings.watchdog_backoff_max_s,
    )
    task = asyncio.create_task(supervisor.run())
    watchdog_task = asyncio.create_task(watchdog.monitor())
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

    tide_task = None
    if settings.tide_enabled:
        tide.tide_store.reconfigure(settings.tide_db_path)

        async def _run_tide_loop() -> None:
            while True:
                sig = tide.build_headroom_signal_from_controller()
                tide.tide_governor.evaluate(sig, dt_s=1.0)
                await tide.tide_governor.drain_once()
                await asyncio.sleep(1.0)

        tide_task = asyncio.create_task(_run_tide_loop())
    try:
        yield
    finally:
        if tide_task is not None:
            tide.tide_governor.stop()
            tide_task.cancel()
            try:
                await tide_task
            except asyncio.CancelledError:
                pass
        if telemetry_pub is not None and telemetry_task is not None:
            telemetry_pub.stop()
            telemetry_task.cancel()
            try:
                await telemetry_task
            except asyncio.CancelledError:
                pass
        watchdog.stop()
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass
        supervisor.stop()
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
app.include_router(tide.router)
app.include_router(ws.router)


@app.get("/health", response_model=HealthResponse, tags=["system"])
async def health() -> HealthResponse:
    """Liveness probe used by the dashboard and orchestration."""
    return HealthResponse(status="ok")


@app.get("/health/ready", tags=["system"])
async def health_ready():
    """Readiness probe: 200 when healthy, 503 if watchdog safe state is active."""
    st = watchdog.status()
    if not st.healthy:
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "reason": st.safe_state_reason or "watchdog timeout"},
        )
    return {"status": "ready"}


@app.get(
    "/api/watchdog",
    response_model=WatchdogStateResponse,
    tags=["system"],
    dependencies=[Depends(require_read)],
)
async def watchdog_state() -> WatchdogStateResponse:
    """Return watchdog heartbeat freshness, safe-state status, and restart count."""
    st = watchdog.status()
    return WatchdogStateResponse(
        healthy=st.healthy,
        safeStateActive=st.safe_state_active,
        safeStateReason=st.safe_state_reason,
        lastBeatAgeS=st.last_beat_age_s,
        timeoutS=st.timeout_s,
        beatCount=st.beat_count,
        restartCount=st.restart_count,
        minersHeld=st.miners_held,
        gpuUntouched=st.gpu_untouched,
    )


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
