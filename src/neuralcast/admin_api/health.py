"""Authenticated system, service, and station health telemetry route."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import time
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from neuralcast.config import RUNTIME_ROOT
from neuralcast.pipelines.host_orchestrator.channels import get_channel_registry
from neuralcast.pipelines.host_orchestrator.utils import station_state_paths

from .jobs import JobManager

MONITORED_SERVICES = (
    ("neuralcast-web", "Web app"),
    ("neuralcast-admin-api", "Admin API"),
    ("cloudflared", "Cloudflare tunnel"),
)

MAINTENANCE_LOGS = (
    ("catalog_maintenance", "Catalog sync", "catalog_maintenance.log"),
    ("host_retention", "Snippet retention", "host_retention.log"),
    ("admin_api_bridge_repair", "Bridge check", "admin_api_bridge_repair.log"),
)


def _check_systemd_service(unit_name: str) -> str:
    try:
        result = subprocess.run(  # noqa: S603, S607
            ["systemctl", "is-active", unit_name],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        state = result.stdout.strip()
        if state:
            return state
        return "inactive" if result.returncode != 0 else "active"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _read_memory_info() -> dict[str, Any]:
    meminfo = pathlib.Path("/proc/meminfo")
    if not meminfo.is_file():
        return {"total_mb": None, "used_mb": None, "percent": None}
    values: dict[str, int] = {}
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(":"):
                values[parts[0][:-1]] = int(parts[1])
    except (OSError, ValueError):
        return {"total_mb": None, "used_mb": None, "percent": None}

    total_kb = values.get("MemTotal")
    avail_kb = values.get("MemAvailable", values.get("MemFree"))
    if not total_kb or avail_kb is None:
        return {"total_mb": None, "used_mb": None, "percent": None}
    used_kb = max(0, total_kb - avail_kb)
    return {
        "total_mb": round(total_kb / 1024),
        "used_mb": round(used_kb / 1024),
        "percent": round((used_kb / total_kb) * 100, 1),
    }


def _read_disk_info(path: str = "/") -> dict[str, Any]:
    try:
        usage = shutil.disk_usage(path)
        used_gb = round(usage.used / (1024**3), 1)
        total_gb = round(usage.total / (1024**3), 1)
        percent = round((usage.used / usage.total) * 100, 1) if usage.total else 0.0
        return {
            "used_gb": used_gb,
            "total_gb": total_gb,
            "free_gb": round(usage.free / (1024**3), 1),
            "percent": percent,
        }
    except OSError:
        return {"used_gb": None, "total_gb": None, "free_gb": None, "percent": None}


def _read_uptime_seconds() -> int | None:
    uptime_path = pathlib.Path("/proc/uptime")
    try:
        raw = uptime_path.read_text(encoding="utf-8").split()[0]
        return int(float(raw))
    except (OSError, ValueError, IndexError):
        return None


def _read_load_average() -> list[float]:
    try:
        return [round(value, 2) for value in os.getloadavg()]
    except OSError:
        return []


def _read_log_status(logs_dir: pathlib.Path, filename: str) -> dict[str, Any]:
    path = logs_dir / filename
    if not path.is_file():
        return {"present": False, "updated_at": None, "age_hours": None}
    try:
        stat = path.stat()
    except OSError:
        return {"present": False, "updated_at": None, "age_hours": None}
    updated_at = dt.datetime.fromtimestamp(stat.st_mtime, tz=dt.timezone.utc)
    age_hours = round(max(0.0, (time.time() - stat.st_mtime) / 3600.0), 1)
    return {
        "present": True,
        "updated_at": updated_at.isoformat().replace("+00:00", "Z"),
        "age_hours": age_hours,
        "size_bytes": stat.st_size,
    }


def _parse_iso_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp()
    except ValueError:
        return None


def health_router(
    auth_dependency: Any,
    *,
    service_checker: Any = _check_systemd_service,
    logs_dir: pathlib.Path | None = None,
) -> APIRouter:
    """Build the authenticated Control Room health & alerting router."""

    router = APIRouter(
        prefix="/admin/health",
        dependencies=[Depends(auth_dependency)],
    )
    resolved_logs_dir = logs_dir or (RUNTIME_ROOT / "logs")

    @router.get("")
    def get_health(request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        now = time.time()
        alerts: list[dict[str, str]] = []

        services = []
        for unit, label in MONITORED_SERVICES:
            state = str(service_checker(unit))
            healthy = state == "active"
            services.append(
                {
                    "id": unit,
                    "label": label,
                    "status": state,
                    "healthy": healthy,
                }
            )
            if state not in {"active", "unknown"}:
                alerts.append(
                    {
                        "level": "error",
                        "source": unit,
                        "message": f"{label} service is {state}.",
                    }
                )

        disk = _read_disk_info("/")
        memory = _read_memory_info()
        if isinstance(disk.get("percent"), (int, float)) and disk["percent"] >= 85:
            alerts.append(
                {
                    "level": "error" if disk["percent"] >= 92 else "warning",
                    "source": "disk",
                    "message": f"VPS disk usage is {disk['percent']}% ({disk['free_gb']} GB free).",
                }
            )
        if isinstance(memory.get("percent"), (int, float)) and memory["percent"] >= 90:
            alerts.append(
                {
                    "level": "warning",
                    "source": "memory",
                    "message": f"VPS memory usage is {memory['percent']}%.",
                }
            )

        channels_info = []
        registry = get_channel_registry()
        for channel in registry.channels.values():
            if not channel.enabled:
                continue
            _, state_path, _ = station_state_paths(channel.key)
            state: dict[str, Any] = {}
            try:
                raw = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    state = raw
            except (OSError, ValueError):
                pass
            last_spoken_ts = state.get("last_spoken_ts")
            last_spoken_age_min = (
                round(max(0.0, (now - float(last_spoken_ts)) / 60.0), 1)
                if isinstance(last_spoken_ts, (int, float))
                else None
            )
            songs_since = state.get("songs_since_last_spoken")
            songs_until = state.get("songs_until_next_speak")
            songs_remaining = (
                max(0, int(songs_until) - int(songs_since))
                if isinstance(songs_since, int) and isinstance(songs_until, int)
                else None
            )
            channels_info.append(
                {
                    "channel": channel.key,
                    "brand": channel.brand.key,
                    "locale": channel.locale.tag,
                    "host_profile": channel.host_profile,
                    "last_spoken_ts": last_spoken_ts,
                    "last_spoken_age_minutes": last_spoken_age_min,
                    "songs_remaining": songs_remaining,
                }
            )

        maintenance = [
            {
                "id": key,
                "label": label,
                **_read_log_status(resolved_logs_dir, filename),
            }
            for key, label, filename in MAINTENANCE_LOGS
        ]

        manager: JobManager = request.app.state.job_manager
        recent = manager.recent_jobs(limit=20)
        cutoff = now - 24 * 3600
        failed_recent = []
        running_jobs = []
        for job in recent:
            if job.status == "running":
                running_jobs.append(
                    {
                        "job_id": job.job_id,
                        "operation": job.operation,
                        "station": job.station,
                        "accepted_at": job.accepted_at,
                    }
                )
            elif job.status == "failed":
                ts = _parse_iso_timestamp(job.finished_at or job.accepted_at)
                if ts is not None and ts >= cutoff:
                    failed_recent.append(
                        {
                            "job_id": job.job_id,
                            "operation": job.operation,
                            "station": job.station,
                            "finished_at": job.finished_at,
                        }
                    )

        if failed_recent:
            alerts.append(
                {
                    "level": "warning",
                    "source": "jobs",
                    "message": f"{len(failed_recent)} admin job(s) failed in the last 24 hours.",
                }
            )

        has_error = any(alert["level"] == "error" for alert in alerts)
        overall = "degraded" if has_error else ("warning" if alerts else "healthy")

        return {
            "status": overall,
            "checked_at": dt.datetime.fromtimestamp(now, tz=dt.timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
            "alerts": alerts,
            "system": {
                "disk": disk,
                "memory": memory,
                "load_average": _read_load_average(),
                "uptime_seconds": _read_uptime_seconds(),
            },
            "services": services,
            "channels": channels_info,
            "maintenance": maintenance,
            "jobs": {
                "running_count": len(running_jobs),
                "running": running_jobs,
                "failed_24h_count": len(failed_recent),
                "failed_24h": failed_recent[:5],
            },
        }

    return router
