"""Security controls: role-based API tokens, audit log, and startup validation.

Provides four core protections:
  1. Constant-time API token authentication with separate ``readonly`` and
     ``control`` roles (``control`` supersedes ``readonly``).
  2. Append-only ``AuditLog`` recording every control action and auth denial
     (with hashed token fingerprints — raw secrets are never logged).
  3. FastAPI dependencies (`require_read`, `require_control`) and WebSocket
     token checking.
  4. `validate_startup_config(settings)` failing fast on unsafe or inconsistent
     configuration (including requiring auth in ``MODE=LIVE``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Deque, Literal, Optional
from urllib.parse import urlparse

from fastapi import HTTPException, Request, WebSocket

from app.config import Settings, settings as default_settings
from app.models import AuditEntry
from app.services.genset import resolve_map
from app.services.relay import resolve_relay_map

Role = Literal["anonymous", "readonly", "control"]


def token_fingerprint(token: str) -> str:
    """Return a short non-reversible SHA-256 fingerprint for audit logs."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]


@dataclass(frozen=True)
class Actor:
    """Authenticated caller identity for an API request."""

    role: Role
    token_id: str = "anon"

    @property
    def label(self) -> str:
        """Human-readable audit actor string (never contains raw secrets)."""
        if self.role == "anonymous":
            return "api:anonymous"
        return f"api:{self.role}:{self.token_id}"


def _split_tokens(raw: str) -> tuple[str, ...]:
    """Parse a comma-separated token string into stripped non-empty tokens."""
    return tuple(t.strip() for t in raw.split(",") if t.strip())


def _extract_token_from_headers(headers) -> Optional[str]:
    """Read bearer token from ``Authorization`` or ``X-API-Token`` headers."""
    auth = headers.get("authorization") or headers.get("Authorization")
    if auth:
        parts = auth.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    x_tok = headers.get("x-api-token") or headers.get("X-API-Token")
    if x_tok and x_tok.strip():
        return x_tok.strip()
    return None


def _matches_any(candidate: str, allowed: tuple[str, ...]) -> bool:
    """Constant-time membership check across ``allowed`` tokens."""
    matched = False
    for secret in allowed:
        if hmac.compare_digest(candidate, secret):
            matched = True
    return matched


class AuditLog:
    """Bounded in-memory + optional append-only JSONL audit log."""

    def __init__(
        self,
        *,
        max_entries: int = 1000,
        path: str | Path = "",
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Create an audit log with optional JSON-lines file persistence."""
        self._entries: Deque[AuditEntry] = deque(maxlen=max_entries)
        self._path: Optional[Path] = Path(path) if str(path).strip() else None
        self._logger = logger or logging.getLogger(__name__)

    def configure_path(self, path: str | Path) -> None:
        """Set or clear the append-only JSONL file path."""
        self._path = Path(path) if str(path).strip() else None

    def record(
        self,
        *,
        actor: str,
        action: str,
        target: str,
        outcome: Literal["ALLOWED", "DENIED", "EXECUTED", "FAILED"],
        detail: str = "",
        source_ip: Optional[str] = None,
    ) -> AuditEntry:
        """Append one audit entry to memory and (if configured) JSONL file."""
        entry = AuditEntry(
            actor=actor,
            action=action,
            target=target,
            outcome=outcome,
            detail=detail,
            source_ip=source_ip,
        )
        self._entries.append(entry)
        if self._path is not None:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                line = json.dumps(entry.model_dump(by_alias=True, mode="json"))
                with self._path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError as exc:  # pragma: no cover - disk error
                self._logger.error("Failed writing audit entry to %s: %s", self._path, exc)
        return entry

    def recent(self, limit: int = 100) -> list[AuditEntry]:
        """Return up to ``limit`` most recent audit entries."""
        items = list(self._entries)
        return items[-limit:] if limit > 0 else []

    def clear(self) -> None:
        """Clear in-memory entries (used by tests)."""
        self._entries.clear()


# Shared application audit log (configured from settings at startup).
audit_log = AuditLog(path=default_settings.audit_log_path)


def is_auth_active(cfg: Settings = default_settings) -> bool:
    """Return True when API token auth is explicitly enabled or tokens are configured."""
    return bool(
        cfg.api_auth_enabled
        or _split_tokens(cfg.api_readonly_tokens)
        or _split_tokens(cfg.api_control_tokens)
    )


def authenticate_token(
    token: Optional[str], cfg: Settings = default_settings
) -> Optional[Actor]:
    """Authenticate ``token`` against configured control and read-only tokens."""
    if not is_auth_active(cfg):
        return Actor(role="anonymous")
    if not token:
        return None
    control_tokens = _split_tokens(cfg.api_control_tokens)
    readonly_tokens = _split_tokens(cfg.api_readonly_tokens)
    if _matches_any(token, control_tokens):
        return Actor(role="control", token_id=token_fingerprint(token))
    if _matches_any(token, readonly_tokens):
        return Actor(role="readonly", token_id=token_fingerprint(token))
    return None


def _client_ip(request: Request) -> Optional[str]:
    return request.client.host if request.client is not None else None


def require_read(request: Request) -> Actor:
    """Enforce at least ``readonly`` role when API token auth is active."""
    token = _extract_token_from_headers(request.headers)
    actor = authenticate_token(token, default_settings)
    if actor is None:
        audit_log.record(
            actor="api:unauthenticated",
            action=f"{request.method} {request.url.path}",
            target=request.url.path,
            outcome="DENIED",
            detail="missing or invalid API token",
            source_ip=_client_ip(request),
        )
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return actor


def require_control(request: Request) -> Actor:
    """Enforce ``control`` role on mutating/control API endpoints."""
    token = _extract_token_from_headers(request.headers)
    actor = authenticate_token(token, default_settings)
    if actor is None:
        audit_log.record(
            actor="api:unauthenticated",
            action=f"{request.method} {request.url.path}",
            target=request.url.path,
            outcome="DENIED",
            detail="missing or invalid API token",
            source_ip=_client_ip(request),
        )
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if is_auth_active(default_settings) and actor.role != "control":
        audit_log.record(
            actor=actor.label,
            action=f"{request.method} {request.url.path}",
            target=request.url.path,
            outcome="DENIED",
            detail="read-only token cannot invoke control endpoint",
            source_ip=_client_ip(request),
        )
        raise HTTPException(
            status_code=403,
            detail="Control token required for this endpoint",
        )
    return actor


def authenticate_websocket(
    websocket: WebSocket, cfg: Settings = default_settings
) -> Optional[Actor]:
    """Authenticate a WebSocket via ``Authorization`` / ``X-API-Token`` or ``?token=``."""
    token = _extract_token_from_headers(websocket.headers)
    if not token:
        token = websocket.query_params.get("token")
    return authenticate_token(token, cfg)


def _is_loopback_host(hostname: Optional[str]) -> bool:
    return (hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def validate_startup_config(cfg: Settings) -> list[str]:
    """Validate runtime settings at startup. Raises ``ValueError`` on hard errors.

    Returns a list of non-fatal warning strings (e.g. unverified register maps).
    """
    errors: list[str] = []
    warnings: list[str] = []

    # Control-loop & safety bounds
    if not (0.0 < cfg.buffer_factor <= 1.0):
        errors.append(f"BUFFER_FACTOR must be in (0, 1.0], got {cfg.buffer_factor}")
    if not (0.0 <= cfg.hysteresis < 0.5):
        errors.append(f"HYSTERESIS must be in [0, 0.5), got {cfg.hysteresis}")
    if cfg.loop_interval < 1:
        errors.append(f"LOOP_INTERVAL must be >= 1 s, got {cfg.loop_interval}")
    if cfg.nominal_hz not in (50.0, 60.0):
        errors.append(f"NOMINAL_HZ must be 50.0 or 60.0, got {cfg.nominal_hz}")
    if not (0.0 < cfg.hz_add_margin < cfg.hz_shed_margin < cfg.hz_trip_margin):
        errors.append(
            "Frequency margins must satisfy 0 < HZ_ADD_MARGIN < HZ_SHED_MARGIN < HZ_TRIP_MARGIN"
        )
    if cfg.stale_after_s <= 0:
        errors.append(f"STALE_AFTER_S must be > 0, got {cfg.stale_after_s}")
    if not (0.0 <= cfg.bess_min_soc_pct <= 100.0):
        errors.append(f"BESS_MIN_SOC_PCT must be in [0, 100], got {cfg.bess_min_soc_pct}")
    if cfg.gpu_release_step_kw <= 0:
        errors.append(f"GPU_RELEASE_STEP_KW must be > 0, got {cfg.gpu_release_step_kw}")
    if cfg.reclose_healthy_seconds < 0:
        errors.append(
            f"RECLOSE_HEALTHY_SECONDS must be >= 0, got {cfg.reclose_healthy_seconds}"
        )

    # Token & LIVE-mode authentication invariants
    ro_tokens = _split_tokens(cfg.api_readonly_tokens)
    ctl_tokens = _split_tokens(cfg.api_control_tokens)
    overlap = set(ro_tokens) & set(ctl_tokens)
    if overlap:
        errors.append("API tokens must not appear in both READONLY and CONTROL token lists")
    if cfg.api_auth_enabled and not ctl_tokens:
        errors.append("API_AUTH_ENABLED=true requires at least one token in API_CONTROL_TOKENS")
    if cfg.mode == "LIVE":
        if not ctl_tokens:
            if cfg.allow_insecure_live:
                warnings.append(
                    "MODE=LIVE running without API_CONTROL_TOKENS (ALLOW_INSECURE_LIVE=true)"
                )
            else:
                errors.append(
                    "MODE=LIVE requires API_CONTROL_TOKENS (or set ALLOW_INSECURE_LIVE=true)"
                )

    # Register maps & hardware driver configuration
    try:
        gmap = resolve_map(cfg)
        if cfg.mode == "LIVE" and not gmap.verified:
            warnings.append(f"GENSET_MAP={gmap.name!r} is not hardware-verified")
    except ValueError as exc:
        errors.append(str(exc))

    try:
        rmap = resolve_relay_map(cfg)
        if cfg.relay_backend == "MODBUS" and not rmap.verified:
            warnings.append(f"RELAY_MAP={rmap.name!r} is not hardware-verified")
    except ValueError as exc:
        errors.append(str(exc))

    if cfg.gpu_backend == "DCGM" and not cfg.gpu_dcgm_exporter_urls.strip():
        errors.append("GPU_BACKEND=DCGM requires GPU_DCGM_EXPORTER_URLS")
    if cfg.gpu_backend == "REDFISH" and (
        not cfg.gpu_redfish_url.strip() or not cfg.gpu_redfish_chassis.strip()
    ):
        errors.append("GPU_BACKEND=REDFISH requires GPU_REDFISH_URL and GPU_REDFISH_CHASSIS")

    # Outbound-only telemetry validation
    if cfg.telemetry_url.strip():
        parsed = urlparse(cfg.telemetry_url.strip())
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            errors.append(f"TELEMETRY_URL must be a valid https:// URL, got {cfg.telemetry_url!r}")
        elif (
            parsed.scheme == "http"
            and not _is_loopback_host(parsed.hostname)
            and not cfg.telemetry_allow_insecure_http
        ):
            errors.append(
                "TELEMETRY_URL must use https:// for remote hosts "
                "(set TELEMETRY_ALLOW_INSECURE_HTTP=true to override)"
            )
        if cfg.telemetry_interval_s < 1.0:
            errors.append(f"TELEMETRY_INTERVAL_S must be >= 1.0, got {cfg.telemetry_interval_s}")

    if errors:
        raise ValueError("Invalid startup configuration: " + "; ".join(errors))
    return warnings
