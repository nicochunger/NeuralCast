"""Disk-backed job management for the NeuralCast admin HTTP API."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from neuralcast.config import ALLOWED_STATION_SLUGS, PROJECT_ROOT, RUNTIME_ROOT
from neuralcast.pipelines.host_orchestrator.channels import host_channel_keys
from neuralcast.pipelines.host_orchestrator.models import (
    Archetype,
    TrackFocus,
    supports_track_focus,
)
from neuralcast.pipelines.schedule_generator.generation import (
    SCHEDULE_SEED_MODE_FRESH,
    SCHEDULE_SEED_MODE_STABLE_WEEK,
    SUPPORTED_SCHEDULE_SEED_MODES,
)

EXPECTED_SUPPORTED_STATIONS = ("neuralcast", "neuralforge")
SUPPORTED_STATIONS = tuple(ALLOWED_STATION_SLUGS)
SUPPORTED_HOST_CHANNELS = host_channel_keys()
if SUPPORTED_STATIONS != EXPECTED_SUPPORTED_STATIONS:
    raise RuntimeError(
        "Admin API station allowlist drifted from the expected "
        f"{EXPECTED_SUPPORTED_STATIONS!r}: {SUPPORTED_STATIONS!r}"
    )

SUPPORTED_ARCHETYPES = tuple(archetype.value for archetype in Archetype)
SUPPORTED_TRACK_FOCUSES = tuple(focus.value for focus in TrackFocus)
SUPPORTED_TRACK_FOCUS_ARCHETYPES = tuple(
    archetype.value for archetype in Archetype if supports_track_focus(archetype)
)
JOB_OPERATION_FORCE_ARCHETYPE = "force_archetype"
JOB_OPERATION_SCHEDULE_GENERATOR = "schedule_generator"
JOB_OPERATION_DISCOVERY_GENERATE = "discovery_generate"
JOB_OPERATION_DISCOVERY_PROCESS = "discovery_process"
JOB_OPERATION_EPISODE = "episode_workspace"
JOB_OPERATION_SYNC_PLAYLISTS = "sync_playlists"
JOB_OPERATION_UPDATE_NEW_RELEASES = "update_new_releases"
SUPPORTED_JOB_OPERATIONS = (
    JOB_OPERATION_EPISODE,
    JOB_OPERATION_FORCE_ARCHETYPE,
    JOB_OPERATION_SCHEDULE_GENERATOR,
    JOB_OPERATION_DISCOVERY_GENERATE,
    JOB_OPERATION_DISCOVERY_PROCESS,
    JOB_OPERATION_SYNC_PLAYLISTS,
    JOB_OPERATION_UPDATE_NEW_RELEASES,
)
DEFAULT_ADMIN_HTTP_HOST = "127.0.0.1"
DEFAULT_ADMIN_HTTP_PORT = 8787
DEFAULT_ADMIN_SCHEDULE_SEED_MODE = SCHEDULE_SEED_MODE_FRESH
SUPPORTED_SCHEDULE_TUNING_FIELDS = (
    "open_ratio_min",
    "open_ratio_max",
    "min_open_slots",
    "max_open_slots",
    "min_block_minutes",
    "max_block_minutes",
)
ADMIN_HTTP_ROOT = RUNTIME_ROOT / "admin_http"
ADMIN_HTTP_JOBS_DIR = ADMIN_HTTP_ROOT / "jobs"
ADMIN_HTTP_LOGS_DIR = ADMIN_HTTP_ROOT / "logs"
LOG_TAIL_LINES = 20
LOG_TAIL_CHARS = 4000


class JobConflictError(RuntimeError):
    """Raised when a station already has a running admin job."""

    def __init__(self, station: str, job_id: str) -> None:
        super().__init__(
            f"Station '{station}' already has a running admin job: {job_id}."
        )
        self.station = station
        self.job_id = job_id


class JobNotFoundError(FileNotFoundError):
    """Raised when a requested admin job record does not exist."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"Admin job '{job_id}' was not found.")
        self.job_id = job_id


@dataclass
class JobRecord:
    """Persisted state for one admin-triggered orchestrator run."""

    job_id: str
    operation: str
    station: str
    archetype: str | None
    track_focus: str | None
    dry_run: bool
    status: str
    accepted_at: str
    started_at: str | None
    finished_at: str | None
    exit_code: int | None
    schedule_options: dict[str, object] | None
    log_path: str
    runner_pid: int | None = None
    orchestrator_pid: int | None = None
    command: list[str] | None = None
    discovery_options: dict[str, object] | None = None
    episode_options: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> "JobRecord":
        return cls(
            job_id=str(payload["job_id"]),
            operation=str(payload.get("operation") or JOB_OPERATION_FORCE_ARCHETYPE),
            station=str(payload["station"]),
            archetype=_optional_str(payload.get("archetype")),
            track_focus=_optional_str(payload.get("track_focus")),
            dry_run=bool(payload["dry_run"]),
            status=str(payload["status"]),
            accepted_at=str(payload["accepted_at"]),
            started_at=_optional_str(payload.get("started_at")),
            finished_at=_optional_str(payload.get("finished_at")),
            exit_code=_optional_int(payload.get("exit_code")),
            schedule_options=_optional_mapping(payload.get("schedule_options")),
            log_path=str(payload["log_path"]),
            runner_pid=_optional_int(payload.get("runner_pid")),
            orchestrator_pid=_optional_int(payload.get("orchestrator_pid")),
            command=_optional_str_list(payload.get("command")),
            discovery_options=_optional_mapping(payload.get("discovery_options")),
            episode_options=_optional_mapping(payload.get("episode_options")),
        )


RunnerLauncher = Callable[[Path], int]
ProcessChecker = Callable[[int], bool]


def utc_now_iso() -> str:
    """Return the current UTC timestamp formatted for job records."""

    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def build_job_id(station: str, label: str, *, now: datetime | None = None) -> str:
    """Build a stable, human-readable job identifier."""

    timestamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return f"{timestamp}-{station}-{label}"


def build_force_archetype_command(
    station: str,
    archetype: str,
    track_focus: str | None,
    dry_run: bool,
    *,
    project_root: Path = PROJECT_ROOT,
) -> tuple[list[str], dict[str, str], Path]:
    """Return the argv, environment, and cwd for the real host-orchestrator CLI."""

    python_executable = project_root / ".venv" / "bin" / "python"
    if not python_executable.exists():
        python_executable = Path(sys.executable)

    target_option = "--channel" if station in SUPPORTED_HOST_CHANNELS else "-s"
    argv = [
        str(python_executable),
        "-m",
        "neuralcast.cli.host_orchestrator",
        target_option,
        station,
        "--force-archetype",
        archetype,
    ]
    if track_focus:
        argv.extend(["--force-track-focus", track_focus])
    if dry_run:
        argv.append("--dry-run")

    env = os.environ.copy()
    src_path = str((project_root / "src").resolve())
    current_pythonpath = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = (
        f"{src_path}:{current_pythonpath}" if current_pythonpath else src_path
    )
    return argv, env, project_root


def build_schedule_generator_command(
    station: str,
    dry_run: bool,
    *,
    force_apply: bool = False,
    week_start_date: str | None = None,
    seed_mode: str = SCHEDULE_SEED_MODE_STABLE_WEEK,
    seed_salt: str | None = None,
    open_ratio_min: float | None = None,
    open_ratio_max: float | None = None,
    min_open_slots: int | None = None,
    max_open_slots: int | None = None,
    min_block_minutes: int | None = None,
    max_block_minutes: int | None = None,
    project_root: Path = PROJECT_ROOT,
) -> tuple[list[str], dict[str, str], Path]:
    """Return the argv, environment, and cwd for the real schedule-generator CLI."""

    python_executable = project_root / ".venv" / "bin" / "python"
    if not python_executable.exists():
        python_executable = Path(sys.executable)

    argv = [
        str(python_executable),
        "-m",
        "neuralcast.cli.schedule_generator",
        "-s",
        station,
    ]
    if dry_run:
        argv.append("--dry-run")
    if force_apply:
        argv.append("--force-apply")
    if week_start_date:
        argv.extend(["--week-start-date", week_start_date])
    if seed_mode:
        argv.extend(["--seed-mode", seed_mode])
    if seed_salt:
        argv.extend(["--seed-salt", seed_salt])
    if open_ratio_min is not None:
        argv.extend(["--open-ratio-min", str(open_ratio_min)])
    if open_ratio_max is not None:
        argv.extend(["--open-ratio-max", str(open_ratio_max)])
    if min_open_slots is not None:
        argv.extend(["--min-open-slots", str(min_open_slots)])
    if max_open_slots is not None:
        argv.extend(["--max-open-slots", str(max_open_slots)])
    if min_block_minutes is not None:
        argv.extend(["--min-block-minutes", str(min_block_minutes)])
    if max_block_minutes is not None:
        argv.extend(["--max-block-minutes", str(max_block_minutes)])

    env = os.environ.copy()
    src_path = str((project_root / "src").resolve())
    current_pythonpath = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = (
        f"{src_path}:{current_pythonpath}" if current_pythonpath else src_path
    )
    return argv, env, project_root


def build_job_command(
    job: JobRecord,
    *,
    project_root: Path = PROJECT_ROOT,
) -> tuple[list[str], dict[str, str], Path]:
    """Return the argv, environment, and cwd for one persisted admin job."""

    if job.operation == JOB_OPERATION_EPISODE:
        from pydantic import TypeAdapter
        from neuralcast.pipelines.episode_producer.models import Identifier

        if job.station not in SUPPORTED_STATIONS or job.dry_run:
            raise ValueError("Invalid episode job target")
        request_id = TypeAdapter(Identifier).validate_python(
            (job.episode_options or {}).get("request_id")
        )
        python = project_root / ".venv" / "bin" / "python"
        argv = [
            str(python if python.exists() else Path(sys.executable)),
            "-m",
            "neuralcast.cli.episode_workspace",
            "execute",
            "-s",
            job.station,
            "--request-id",
            request_id,
        ]
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONPATH"] = str(project_root / "src") + (
            ":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        return argv, env, project_root

    if job.operation in {
        JOB_OPERATION_DISCOVERY_GENERATE,
        JOB_OPERATION_DISCOVERY_PROCESS,
    }:
        if job.station not in SUPPORTED_STATIONS or job.dry_run:
            raise ValueError("Invalid discovery job target or mode")
        python = project_root / ".venv" / "bin" / "python"
        action = (
            "generate"
            if job.operation == JOB_OPERATION_DISCOVERY_GENERATE
            else "process"
        )
        argv = [
            str(python if python.exists() else Path(sys.executable)),
            "-m",
            "neuralcast.cli.music_discovery",
            action,
            "-s",
            job.station,
        ]
        if action == "process":
            from pydantic import TypeAdapter
            from neuralcast.pipelines.music_discovery.models import Identifier

            batch_id = TypeAdapter(Identifier).validate_python(
                (job.discovery_options or {}).get("batch_id")
            )
            argv.extend(["--batch-id", batch_id])
        env = os.environ.copy()
        env["PYTHONPATH"] = str(project_root / "src") + (
            ":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        return argv, env, project_root

    if job.operation == JOB_OPERATION_FORCE_ARCHETYPE:
        if not job.archetype:
            raise RuntimeError(
                f"Admin job '{job.job_id}' is missing an archetype for force_archetype."
            )
        return build_force_archetype_command(
            station=job.station,
            archetype=job.archetype,
            track_focus=job.track_focus,
            dry_run=job.dry_run,
            project_root=project_root,
        )

    if job.operation == JOB_OPERATION_SCHEDULE_GENERATOR:
        schedule_options = job.schedule_options or {}
        return build_schedule_generator_command(
            station=job.station,
            dry_run=job.dry_run,
            force_apply=bool(schedule_options.get("force_apply", False)),
            week_start_date=_optional_str(schedule_options.get("week_start_date")),
            seed_mode=str(
                schedule_options.get("seed_mode", SCHEDULE_SEED_MODE_STABLE_WEEK)
            ),
            seed_salt=_optional_str(schedule_options.get("seed_salt")),
            open_ratio_min=_optional_float(schedule_options.get("open_ratio_min")),
            open_ratio_max=_optional_float(schedule_options.get("open_ratio_max")),
            min_open_slots=_optional_int(schedule_options.get("min_open_slots")),
            max_open_slots=_optional_int(schedule_options.get("max_open_slots")),
            min_block_minutes=_optional_int(schedule_options.get("min_block_minutes")),
            max_block_minutes=_optional_int(schedule_options.get("max_block_minutes")),
            project_root=project_root,
        )

    if job.operation in {
        JOB_OPERATION_SYNC_PLAYLISTS,
        JOB_OPERATION_UPDATE_NEW_RELEASES,
    }:
        if job.station not in SUPPORTED_STATIONS:
            raise ValueError(f"Unsupported station '{job.station}'.")
        python = project_root / ".venv" / "bin" / "python"
        if job.operation == JOB_OPERATION_SYNC_PLAYLISTS:
            argv = [
                str(python if python.exists() else Path(sys.executable)),
                "-m",
                "neuralcast.cli.sync_playlists",
                "--station",
                job.station,
            ]
        else:
            argv = [
                str(python if python.exists() else Path(sys.executable)),
                "-m",
                "neuralcast.cli.update_new_releases",
                "-s",
                job.station,
            ]
        if job.dry_run:
            argv.append("--dry-run")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONPATH"] = str(project_root / "src") + (
            ":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        return argv, env, project_root

    raise RuntimeError(
        f"Admin job '{job.job_id}' has unsupported operation '{job.operation}'."
    )


def read_log_tail(
    log_path: Path,
    *,
    max_lines: int = LOG_TAIL_LINES,
    max_chars: int = LOG_TAIL_CHARS,
) -> str:
    """Read a short tail of a job log file for status responses."""

    if not log_path.exists():
        return ""

    with log_path.open("r", encoding="utf-8", errors="replace") as handle:
        lines = handle.readlines()

    tail = "".join(lines[-max_lines:])
    if len(tail) <= max_chars:
        return tail
    return tail[-max_chars:]


def is_process_alive(pid: int) -> bool:
    """Best-effort process liveness check for persisted runner PIDs."""

    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def load_job_record(job_path: Path) -> JobRecord:
    """Load one persisted job record from disk."""

    with job_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    return JobRecord.from_dict(payload)


def save_job_record(job_path: Path, job: JobRecord) -> None:
    """Persist a job record atomically."""

    job_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = job_path.with_suffix(f"{job_path.suffix}.tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(job.to_dict(), handle, indent=2, sort_keys=True)
        handle.write("\n")
    temp_path.replace(job_path)


def append_job_log(log_path: Path, message: str) -> None:
    """Append one line to a job log file."""

    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(message.rstrip("\n"))
        handle.write("\n")


def runner_module_argv(job_path: Path) -> list[str]:
    """Build the detached runner argv used by the HTTP service."""

    return [
        sys.executable,
        "-m",
        "neuralcast.admin_api.runner",
        "--job-file",
        str(job_path),
    ]


def launch_runner_process(job_path: Path) -> int:
    """Launch the detached runner that executes and tracks one orchestrator job."""

    process = subprocess.Popen(  # noqa: S603
        runner_module_argv(job_path),
        cwd=str(PROJECT_ROOT),
        env=build_runner_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return int(process.pid)


def build_runner_environment() -> dict[str, str]:
    """Prepare the environment used for the detached runner module."""

    env = os.environ.copy()
    src_path = str((PROJECT_ROOT / "src").resolve())
    current_pythonpath = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = (
        f"{src_path}:{current_pythonpath}" if current_pythonpath else src_path
    )
    return env


class JobManager:
    """Manage persisted admin API jobs and spawn background runner processes."""

    def __init__(
        self,
        *,
        base_dir: Path = ADMIN_HTTP_ROOT,
        runner_launcher: RunnerLauncher | None = None,
        process_checker: ProcessChecker | None = None,
    ) -> None:
        self.base_dir = base_dir
        self.jobs_dir = base_dir / "jobs"
        self.logs_dir = base_dir / "logs"
        self._runner_launcher = runner_launcher or launch_runner_process
        self._process_checker = process_checker or is_process_alive
        self._lock = threading.Lock()
        self.ensure_directories()

    def ensure_directories(self) -> None:
        """Create the admin API state directories if they do not exist."""

        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    def job_path(self, job_id: str) -> Path:
        """Return the persisted JSON path for one job."""

        return self.jobs_dir / f"{job_id}.json"

    def log_path(self, job_id: str) -> Path:
        """Return the log path for one job."""

        return self.logs_dir / f"{job_id}.log"

    def options(self) -> dict[str, list[str]]:
        """Return the admin API allowlist exposed by `/admin/options`."""

        return {
            "stations": list(SUPPORTED_STATIONS),
            "host_channels": list(host_channel_keys(enabled_only=True)),
            "archetypes": list(SUPPORTED_ARCHETYPES),
        }

    def capabilities(self) -> dict[str, object]:
        """Return the richer admin API capability payload."""

        return {
            "stations": list(SUPPORTED_STATIONS),
            "host_channels": list(host_channel_keys(enabled_only=True)),
            "archetypes": list(SUPPORTED_ARCHETYPES),
            "track_focus_values": list(SUPPORTED_TRACK_FOCUSES),
            "track_focus_archetypes": list(SUPPORTED_TRACK_FOCUS_ARCHETYPES),
            "operations": {
                JOB_OPERATION_DISCOVERY_GENERATE: {
                    "dry_run_supported": False,
                    "track_focus_supported": False,
                },
                JOB_OPERATION_DISCOVERY_PROCESS: {
                    "dry_run_supported": False,
                    "track_focus_supported": False,
                },
                JOB_OPERATION_FORCE_ARCHETYPE: {
                    "dry_run_supported": True,
                    "track_focus_supported": True,
                },
                JOB_OPERATION_SYNC_PLAYLISTS: {
                    "dry_run_supported": True,
                    "track_focus_supported": False,
                },
                JOB_OPERATION_UPDATE_NEW_RELEASES: {
                    "dry_run_supported": True,
                    "track_focus_supported": False,
                },
                JOB_OPERATION_SCHEDULE_GENERATOR: {
                    "dry_run_supported": True,
                    "track_focus_supported": False,
                    "force_apply_supported": True,
                    "week_start_date_supported": True,
                    "supported_seed_modes": list(SUPPORTED_SCHEDULE_SEED_MODES),
                    "default_seed_mode": DEFAULT_ADMIN_SCHEDULE_SEED_MODE,
                    "supported_tuning_fields": list(SUPPORTED_SCHEDULE_TUNING_FIELDS),
                },
            },
        }

    def enqueue_force_archetype(
        self,
        *,
        station: str,
        archetype: str,
        track_focus: str | None,
        dry_run: bool,
    ) -> JobRecord:
        """Create and launch a background orchestrator job."""

        return self._enqueue_job(
            operation=JOB_OPERATION_FORCE_ARCHETYPE,
            station=station,
            label=archetype,
            archetype=archetype,
            track_focus=track_focus,
            dry_run=dry_run,
        )

    def enqueue_schedule_generator(
        self,
        *,
        station: str,
        dry_run: bool,
        force_apply: bool = False,
        week_start_date: str | None = None,
        seed_mode: str = DEFAULT_ADMIN_SCHEDULE_SEED_MODE,
        seed_salt: str | None = None,
        open_ratio_min: float | None = None,
        open_ratio_max: float | None = None,
        min_open_slots: int | None = None,
        max_open_slots: int | None = None,
        min_block_minutes: int | None = None,
        max_block_minutes: int | None = None,
    ) -> JobRecord:
        """Create and launch a background schedule-generator job."""

        return self._enqueue_job(
            operation=JOB_OPERATION_SCHEDULE_GENERATOR,
            station=station,
            label=JOB_OPERATION_SCHEDULE_GENERATOR,
            archetype=None,
            track_focus=None,
            dry_run=dry_run,
            schedule_options=_normalize_schedule_options(
                force_apply=force_apply,
                week_start_date=week_start_date,
                seed_mode=seed_mode,
                seed_salt=seed_salt,
                open_ratio_min=open_ratio_min,
                open_ratio_max=open_ratio_max,
                min_open_slots=min_open_slots,
                max_open_slots=max_open_slots,
                min_block_minutes=min_block_minutes,
                max_block_minutes=max_block_minutes,
            ),
        )

    def enqueue_discovery(
        self, *, station: str, action: str, batch_id: str | None = None
    ) -> JobRecord:
        """Launch a bounded discovery or frozen-feedback operation."""
        if station not in SUPPORTED_STATIONS or action not in {"generate", "process"}:
            raise ValueError("Invalid discovery operation")
        if action == "process" and not batch_id:
            raise ValueError("Feedback processing requires a frozen batch")
        return self._enqueue_job(
            operation=(
                JOB_OPERATION_DISCOVERY_GENERATE
                if action == "generate"
                else JOB_OPERATION_DISCOVERY_PROCESS
            ),
            station=station,
            label=f"discovery-{action}",
            archetype=None,
            track_focus=None,
            dry_run=False,
            discovery_options={"batch_id": batch_id} if batch_id else None,
        )

    def enqueue_episode(self, *, station: str, request_id: str) -> JobRecord:
        from pydantic import TypeAdapter
        from neuralcast.pipelines.episode_producer.models import Identifier

        if station not in SUPPORTED_STATIONS:
            raise ValueError("Unknown station")
        request_id = TypeAdapter(Identifier).validate_python(request_id)
        return self._enqueue_job(
            operation=JOB_OPERATION_EPISODE,
            station=station,
            label="episode",
            archetype=None,
            track_focus=None,
            dry_run=False,
            episode_options={"request_id": request_id},
        )

    def enqueue_sync_playlists(self, *, station: str, dry_run: bool = True) -> JobRecord:
        """Create and launch a background playlist synchronization job."""
        if station not in SUPPORTED_STATIONS:
            raise ValueError(f"Unsupported station '{station}'.")
        return self._enqueue_job(
            operation=JOB_OPERATION_SYNC_PLAYLISTS,
            station=station,
            label="sync-playlists",
            archetype=None,
            track_focus=None,
            dry_run=bool(dry_run),
        )

    def enqueue_update_new_releases(
        self, *, station: str, dry_run: bool = True
    ) -> JobRecord:
        """Create and launch a background New Releases discovery job."""
        if station not in SUPPORTED_STATIONS:
            raise ValueError(f"Unsupported station '{station}'.")
        return self._enqueue_job(
            operation=JOB_OPERATION_UPDATE_NEW_RELEASES,
            station=station,
            label="new-releases",
            archetype=None,
            track_focus=None,
            dry_run=bool(dry_run),
        )

    def latest_library_job(self, station: str) -> dict[str, object] | None:
        """Return the latest library sync or new-releases job for one station."""
        matching = []
        for path in self.jobs_dir.glob("*.json"):
            try:
                job = load_job_record(path)
            except (OSError, ValueError, KeyError):
                continue
            if job.station == station and job.operation in {
                JOB_OPERATION_SYNC_PLAYLISTS,
                JOB_OPERATION_UPDATE_NEW_RELEASES,
            }:
                matching.append(job)
        if not matching:
            return None
        latest = max(matching, key=lambda item: (item.accepted_at, item.job_id))
        return self.job_status_payload(latest.job_id)

    def recent_jobs(self, *, limit: int = 20) -> list[JobRecord]:
        """Return recent persisted admin jobs ordered newest first."""
        records: list[JobRecord] = []
        for path in self.jobs_dir.glob("*.json"):
            try:
                job = load_job_record(path)
            except (OSError, ValueError, KeyError):
                continue
            refreshed = self._refresh_job(job)
            records.append(refreshed or job)
        records.sort(key=lambda item: (item.accepted_at, item.job_id), reverse=True)
        return records[: max(1, limit)]

    def latest_episode_job(self, station: str) -> dict[str, object] | None:
        matching = [load_job_record(p) for p in self.jobs_dir.glob("*.json")]
        matching = [
            j
            for j in matching
            if j.station == station and j.operation == JOB_OPERATION_EPISODE
        ]
        if not matching:
            return None
        latest = max(matching, key=lambda j: j.accepted_at)
        return self.job_status_payload(latest.job_id)

    def _enqueue_job(
        self,
        *,
        operation: str,
        station: str,
        label: str,
        archetype: str | None,
        track_focus: str | None,
        dry_run: bool,
        schedule_options: dict[str, object] | None = None,
        discovery_options: dict[str, object] | None = None,
        episode_options: dict[str, object] | None = None,
    ) -> JobRecord:
        """Create and launch one background admin job."""

        with self._lock:
            self._refresh_running_jobs()
            active_job = self._running_job_for_station(station)
            if active_job is not None:
                raise JobConflictError(station, active_job.job_id)

            accepted_at = utc_now_iso()
            job_id = self._next_job_id(station, label)
            job = JobRecord(
                job_id=job_id,
                operation=operation,
                station=station,
                archetype=archetype,
                track_focus=track_focus,
                dry_run=dry_run,
                status="running",
                accepted_at=accepted_at,
                started_at=None,
                finished_at=None,
                exit_code=None,
                schedule_options=schedule_options,
                log_path=str(self.log_path(job_id)),
                discovery_options=discovery_options,
                episode_options=episode_options,
            )
            job_path = self.job_path(job_id)
            save_job_record(job_path, job)

            try:
                runner_pid = self._runner_launcher(job_path)
            except Exception:
                job.status = "failed"
                job.finished_at = utc_now_iso()
                save_job_record(job_path, job)
                raise
            latest = load_job_record(job_path)
            latest.runner_pid = latest.runner_pid or runner_pid
            save_job_record(job_path, latest)
            return latest

    def get_job(self, job_id: str) -> JobRecord:
        """Return one job record after refreshing any stale running state."""

        job_path = self.job_path(job_id)
        if not job_path.exists():
            raise JobNotFoundError(job_id)

        job = load_job_record(job_path)
        refreshed = self._refresh_job(job)
        if refreshed is not None:
            job = refreshed
        return job

    def latest_discovery_job(self, station: str) -> dict[str, object] | None:
        """Recover the latest discovery progress after page or API restarts."""
        matching = []
        for path in self.jobs_dir.glob("*.json"):
            job = load_job_record(path)
            if job.station == station and job.operation in {
                JOB_OPERATION_DISCOVERY_GENERATE,
                JOB_OPERATION_DISCOVERY_PROCESS,
            }:
                matching.append(job)
        if not matching:
            return None
        job = max(matching, key=lambda item: (item.accepted_at, item.job_id))
        return self.job_status_payload(job.job_id)

    def job_status_payload(self, job_id: str) -> dict[str, object]:
        """Return the external job status payload including a short log tail."""

        job = self.get_job(job_id)
        return {
            "job_id": job.job_id,
            "operation": job.operation,
            "station": job.station,
            "archetype": job.archetype,
            "track_focus": job.track_focus,
            "dry_run": job.dry_run,
            "schedule_options": job.schedule_options,
            "episode_options": job.episode_options,
            "status": job.status,
            "accepted_at": job.accepted_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "exit_code": job.exit_code,
            "log_path": job.log_path,
            "log_tail": read_log_tail(Path(job.log_path)),
        }

    def _refresh_running_jobs(self) -> None:
        for job_path in sorted(self.jobs_dir.glob("*.json")):
            job = load_job_record(job_path)
            self._refresh_job(job)

    def _running_job_for_station(self, station: str) -> JobRecord | None:
        for job_path in sorted(self.jobs_dir.glob("*.json")):
            job = load_job_record(job_path)
            if job.station == station and job.status == "running":
                return job
        return None

    def _refresh_job(self, job: JobRecord) -> JobRecord | None:
        if job.status != "running":
            return None
        if job.runner_pid is None:
            return None
        if self._process_checker(job.runner_pid):
            return None

        job.status = "failed"
        job.finished_at = job.finished_at or utc_now_iso()
        save_job_record(self.job_path(job.job_id), job)
        return job

    def _next_job_id(self, station: str, label: str) -> str:
        base_job_id = build_job_id(station, label)
        if not self.job_path(base_job_id).exists():
            return base_job_id

        suffix = 2
        while True:
            candidate = f"{base_job_id}-{suffix}"
            if not self.job_path(candidate).exists():
                return candidate
            suffix += 1


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    return int(value)


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def _optional_str_list(value: object) -> list[str] | None:
    if value is None:
        return None
    return [str(item) for item in value]


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    return float(value)


def _optional_mapping(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        return None
    return {str(key): item for key, item in value.items()}


def _normalize_schedule_options(
    *,
    force_apply: bool,
    week_start_date: str | None,
    seed_mode: str,
    seed_salt: str | None,
    open_ratio_min: float | None,
    open_ratio_max: float | None,
    min_open_slots: int | None,
    max_open_slots: int | None,
    min_block_minutes: int | None,
    max_block_minutes: int | None,
) -> dict[str, object]:
    normalized_seed_mode = (
        str(seed_mode or DEFAULT_ADMIN_SCHEDULE_SEED_MODE).strip().lower()
    )
    normalized_seed_salt = str(seed_salt).strip() if seed_salt is not None else None
    if normalized_seed_salt == "":
        normalized_seed_salt = None
    if (
        normalized_seed_mode == SCHEDULE_SEED_MODE_FRESH
        and normalized_seed_salt is None
    ):
        normalized_seed_salt = secrets.token_hex(8)

    options: dict[str, object] = {
        "force_apply": bool(force_apply),
        "seed_mode": normalized_seed_mode,
    }
    if week_start_date:
        options["week_start_date"] = week_start_date
    if normalized_seed_salt is not None:
        options["seed_salt"] = normalized_seed_salt
    if open_ratio_min is not None:
        options["open_ratio_min"] = float(open_ratio_min)
    if open_ratio_max is not None:
        options["open_ratio_max"] = float(open_ratio_max)
    if min_open_slots is not None:
        options["min_open_slots"] = int(min_open_slots)
    if max_open_slots is not None:
        options["max_open_slots"] = int(max_open_slots)
    if min_block_minutes is not None:
        options["min_block_minutes"] = int(min_block_minutes)
    if max_block_minutes is not None:
        options["max_block_minutes"] = int(max_block_minutes)
    return options
