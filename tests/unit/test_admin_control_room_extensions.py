"""Unit tests for companion audio replay, host policy, library, health, and SSE routes."""

from __future__ import annotations

import json
import pathlib
import shutil

import pytest
from fastapi.testclient import TestClient

from neuralcast.admin_api.app import create_app, require_admin_token
from neuralcast.admin_api.health import health_router
from neuralcast.admin_api.host_policy import host_policy_router
from neuralcast.admin_api.jobs import (
    JOB_OPERATION_SYNC_PLAYLISTS,
    JOB_OPERATION_UPDATE_NEW_RELEASES,
    JobManager,
    build_job_command,
)
from neuralcast.admin_api.library import library_router
from neuralcast.pipelines.host_orchestrator.archetype_policies import (
    ARCHETYPE_POLICY_CONFIG_PATH,
)
from neuralcast.pipelines.host_orchestrator.channels import CHANNEL_CONFIG_PATH
from neuralcast.pipelines.host_orchestrator.companion import (
    current_companion,
    publish_companion,
    resolve_companion_audio,
)
from neuralcast.pipelines.host_orchestrator.models import Archetype


@pytest.fixture()
def auth_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setenv("NEURALCAST_ADMIN_HTTP_TOKEN", "test-secret-token")
    return {"Authorization": "Bearer test-secret-token"}


def test_companion_audio_publish_and_resolve(tmp_path: pathlib.Path) -> None:
    companion_file = tmp_path / "host_companion.json"
    snippets_root = tmp_path / "snippets"
    mp3_path = snippets_root / "neuralcast-es" / "2026-11-30" / "story.mp3"
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    mp3_path.write_bytes(b"ID3fake-mp3-data")

    publish_companion(
        "neuralcast-es",
        archetype=Archetype.SHORT_STORY,
        content={"title": "Test story", "summary": "Short summary.", "key_points": [], "items": []},
        transcript="Hola oyentes.",
        media_id="media-123",
        expected_start=1000.0,
        duration=45.0,
        now=990.0,
        audio_path=mp3_path,
        path=companion_file,
        snippets_root=snippets_root,
    )

    card = current_companion(
        "neuralcast-es", 1010.0, path=companion_file, snippets_root=snippets_root
    )
    assert card is not None
    assert card["audio_available"] is True
    assert "audio_rel_path" not in card

    resolved = resolve_companion_audio(
        "neuralcast-es",
        "media-123",
        1010.0,
        path=companion_file,
        snippets_root=snippets_root,
    )
    assert resolved == mp3_path.resolve()

    # Expired cards cannot resolve audio
    assert (
        resolve_companion_audio(
            "neuralcast-es",
            "media-123",
            5000.0,
            path=companion_file,
            snippets_root=snippets_root,
        )
        is None
    )


def test_companion_audio_endpoint_and_sse_job_stream(
    tmp_path: pathlib.Path, auth_headers: dict[str, str]
) -> None:
    mp3_path = tmp_path / "snippet.mp3"
    mp3_path.write_bytes(b"ID3snippet-bytes")

    manager = JobManager(
        base_dir=tmp_path / "admin_http",
        runner_launcher=lambda _job_path: 999999,
        process_checker=lambda _pid: False,
    )
    job = manager.enqueue_sync_playlists(station="neuralcast", dry_run=True)

    app = create_app(
        job_manager=manager,
        companion_audio_resolver=lambda channel, media_id, _now: (
            mp3_path if (channel == "neuralcast-es" and media_id == "m1") else None
        ),
    )
    client = TestClient(app)

    audio_resp = client.get(
        "/admin/host-channels/neuralcast-es/companion/m1/audio", headers=auth_headers
    )
    assert audio_resp.status_code == 200
    assert audio_resp.content == b"ID3snippet-bytes"
    assert audio_resp.headers["content-type"].startswith("audio/mpeg")

    missing_resp = client.get(
        "/admin/host-channels/neuralcast-es/companion/other/audio", headers=auth_headers
    )
    assert missing_resp.status_code == 404

    with client.stream(
        "GET", f"/admin/jobs/{job.job_id}/stream", headers=auth_headers
    ) as stream_resp:
        assert stream_resp.status_code == 200
        body = "".join(stream_resp.iter_text())
    assert "event: status" in body
    assert job.job_id in body
    assert '"operation": "sync_playlists"' in body


def test_host_policy_read_and_atomic_switch(
    tmp_path: pathlib.Path, auth_headers: dict[str, str]
) -> None:
    channels_copy = tmp_path / "host_channels.json"
    policy_copy = tmp_path / "archetype_profiles.json"
    shutil.copyfile(CHANNEL_CONFIG_PATH, channels_copy)
    shutil.copyfile(ARCHETYPE_POLICY_CONFIG_PATH, policy_copy)

    app = create_app(
        job_manager=JobManager(
            base_dir=tmp_path / "admin_http",
            runner_launcher=lambda _job_path: 999999,
            process_checker=lambda _pid: False,
        )
    )
    # Replace with isolated temp-file router for safe mutation testing.
    from fastapi import FastAPI

    isolated_app = FastAPI()
    isolated_app.include_router(
        host_policy_router(
            require_admin_token,
            channel_config_path=channels_copy,
            policy_config_path=policy_copy,
            state_loader=lambda _key: {
                "songs_since_last_spoken": 2,
                "songs_until_next_speak": 5,
                "recent_archetypes": ["short_story"],
                "cooldown_until": {"news": 0.0},
            },
        )
    )
    client = TestClient(isolated_app)

    res = client.get("/admin/host-policy", headers=auth_headers)
    assert res.status_code == 200
    data = res.json()
    assert [p["id"] for p in data["profiles"]] == [
        "minimal",
        "relaxed",
        "normal",
        "frequent",
    ]

    put_res = client.put(
        "/admin/host-policy/channels/neuralcast-es",
        headers=auth_headers,
        json={"host_profile": "frequent"},
    )
    assert put_res.status_code == 200
    assert put_res.json()["channel"]["host_profile"] == "frequent"

    persisted = json.loads(channels_copy.read_text(encoding="utf-8"))
    assert persisted["channels"]["neuralcast-es"]["host_profile"] == "frequent"

    bad_res = client.put(
        "/admin/host-policy/channels/neuralcast-es",
        headers=auth_headers,
        json={"host_profile": "does-not-exist"},
    )
    assert bad_res.status_code == 422


def test_library_playlists_override_and_sync_jobs(
    tmp_path: pathlib.Path, auth_headers: dict[str, str]
) -> None:
    station_root = tmp_path / "NeuralCast"
    playlists_dir = station_root / "playlists"
    songs_dir = station_root / "songs" / "Favorites"
    playlists_dir.mkdir(parents=True, exist_ok=True)
    songs_dir.mkdir(parents=True, exist_ok=True)

    csv_path = playlists_dir / "Favorites.csv"
    csv_path.write_text(
        "Artist,Title,Year,Album,Validated\n"
        "Pink Floyd,Time,1973,The Dark Side of the Moon,True\n",
        encoding="utf-8",
    )
    (songs_dir / "Pink Floyd - Time.mp3").write_bytes(b"mp3")

    from fastapi import FastAPI

    manager = JobManager(
        base_dir=tmp_path / "admin_http",
        runner_launcher=lambda _job_path: 999999,
        process_checker=lambda _pid: False,
    )
    app = FastAPI()
    app.state.job_manager = manager
    app.include_router(
        library_router(
            require_admin_token,
            station_dir_resolver=lambda _slug: station_root,
        )
    )
    client = TestClient(app)

    list_resp = client.get("/admin/library/neuralcast/playlists", headers=auth_headers)
    assert list_resp.status_code == 200
    assert list_resp.json()["playlists"][0]["name"] == "Favorites"
    assert list_resp.json()["playlists"][0]["track_count"] == 1

    tracks_resp = client.get(
        "/admin/library/neuralcast/playlists/Favorites", headers=auth_headers
    )
    assert tracks_resp.status_code == 200
    track = tracks_resp.json()["tracks"][0]
    assert track["artist"] == "Pink Floyd"
    assert track["mp3_exists"] is True

    # Reject non-YouTube URLs
    bad_url = client.post(
        "/admin/library/neuralcast/youtube-override",
        headers=auth_headers,
        json={
            "playlist": "Favorites",
            "artist": "Pink Floyd",
            "title": "Time",
            "youtube_url": "https://example.com/video",
        },
    )
    assert bad_url.status_code == 422

    ok_url = client.post(
        "/admin/library/neuralcast/youtube-override",
        headers=auth_headers,
        json={
            "playlist": "Favorites",
            "artist": "Pink Floyd",
            "title": "Time",
            "youtube_url": "https://youtu.be/JwYX52BP2Sk",
        },
    )
    assert ok_url.status_code == 200
    assert ok_url.json()["track"]["youtube_override"] == "https://youtu.be/JwYX52BP2Sk"
    assert ok_url.json()["track"]["validated"] is False
    assert "[https://youtu.be/JwYX52BP2Sk] Pink Floyd" in csv_path.read_text(
        encoding="utf-8"
    )

    sync_resp = client.post(
        "/admin/library/neuralcast/sync",
        headers=auth_headers,
        json={"dry_run": True},
    )
    assert sync_resp.status_code == 202
    job = manager.get_job(sync_resp.json()["job_id"])
    assert job.operation == JOB_OPERATION_SYNC_PLAYLISTS
    argv, _, _ = build_job_command(job)
    assert "neuralcast.cli.sync_playlists" in argv
    assert "--dry-run" in argv

    nr_job = manager.enqueue_update_new_releases(station="neuralforge", dry_run=False)
    assert nr_job.operation == JOB_OPERATION_UPDATE_NEW_RELEASES
    nr_argv, _, _ = build_job_command(nr_job)
    assert "neuralcast.cli.update_new_releases" in nr_argv
    assert "--dry-run" not in nr_argv


def test_health_endpoint_reports_services_and_alerts(
    tmp_path: pathlib.Path, auth_headers: dict[str, str]
) -> None:
    from fastapi import FastAPI

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "catalog_maintenance.log").write_text("ok\n", encoding="utf-8")

    app = FastAPI()
    app.state.job_manager = JobManager(
        base_dir=tmp_path / "admin_http",
        runner_launcher=lambda _job_path: 999999,
        process_checker=lambda _pid: False,
    )
    app.include_router(
        health_router(
            require_admin_token,
            service_checker=lambda unit: "inactive" if unit == "cloudflared" else "active",
            logs_dir=logs_dir,
        )
    )
    client = TestClient(app)

    resp = client.get("/admin/health", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "degraded"
    assert any(alert["source"] == "cloudflared" for alert in data["alerts"])
    assert data["system"]["disk"]["total_gb"] is not None
