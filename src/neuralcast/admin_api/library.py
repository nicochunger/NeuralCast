"""Authenticated playlist catalog, YouTube override, and sync job routes."""

from __future__ import annotations

import pathlib
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from neuralcast.config import station_dir_from_slug
from neuralcast.models import Song
from neuralcast.playlists.catalog import (
    CatalogFormatError,
    StationPlaylistCatalog,
    playlist_song_key,
)
from neuralcast.playlists.library import sanitize_filename_component

from .jobs import (
    JOB_OPERATION_SYNC_PLAYLISTS,
    JOB_OPERATION_UPDATE_NEW_RELEASES,
    JobConflictError,
    JobManager,
    SUPPORTED_STATIONS,
)

ALLOWED_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }
)


class LibraryJobRequest(BaseModel):
    """Request body for triggering sync_playlists or update_new_releases."""

    model_config = ConfigDict(extra="forbid")

    dry_run: bool = True


class YouTubeOverrideRequest(BaseModel):
    """Request body for setting or clearing a track's forced YouTube replacement URL."""

    model_config = ConfigDict(extra="forbid")

    playlist: str = Field(min_length=1, max_length=200)
    artist: str = Field(min_length=1, max_length=300)
    title: str = Field(min_length=1, max_length=300)
    youtube_url: str | None = Field(default=None, max_length=500)

    @field_validator("youtube_url")
    @classmethod
    def validate_youtube_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        parsed = urlsplit(cleaned)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"} or host not in ALLOWED_YOUTUBE_HOSTS:
            raise ValueError(
                "Replacement URL must be a valid youtube.com or youtu.be link."
            )
        if any(ch in cleaned for ch in ("\n", "\r", "[", "]")):
            raise ValueError("Replacement URL contains invalid characters.")
        return cleaned


def _require_station(station: str) -> str:
    if station not in SUPPORTED_STATIONS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown station '{station}'.",
        )
    return station


def _station_paths(
    station: str, station_dir_resolver: Any
) -> tuple[pathlib.Path, pathlib.Path]:
    root = pathlib.Path(station_dir_resolver(station))
    return root / "playlists", root / "songs"


def _resolve_playlist_csv(playlists_dir: pathlib.Path, playlist: str) -> pathlib.Path:
    stem = playlist[:-4] if playlist.lower().endswith(".csv") else playlist
    if not stem or "/" in stem or "\\" in stem or ".." in stem:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid playlist name.",
        )
    base = playlists_dir.resolve()
    candidate = (playlists_dir / f"{stem}.csv").resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid playlist name.",
        ) from exc
    if not candidate.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Playlist '{stem}' was not found.",
        )
    return candidate


def _mp3_exists(songs_dir: pathlib.Path, playlist_name: str, song: Song) -> bool:
    artist = sanitize_filename_component(song.artist)
    title = sanitize_filename_component(song.title)
    candidate = songs_dir / playlist_name / f"{artist} - {title}.mp3"
    return candidate.is_file()


def library_router(
    auth_dependency: Any,
    *,
    station_dir_resolver: Any = station_dir_from_slug,
) -> APIRouter:
    """Build the authenticated router for playlist management and sync operations."""

    router = APIRouter(
        prefix="/admin/library",
        dependencies=[Depends(auth_dependency)],
    )

    @router.get("/{station}/playlists")
    def list_station_playlists(
        station: str,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        _require_station(station)
        response.headers["Cache-Control"] = "no-store"
        playlists_dir, _ = _station_paths(station, station_dir_resolver)
        catalog = StationPlaylistCatalog(playlists_dir, log=lambda _msg: None)
        summaries: list[dict[str, Any]] = []

        if playlists_dir.is_dir():
            for csv_path in sorted(playlists_dir.glob("*.csv")):
                try:
                    snapshot = catalog.load(csv_path)
                except CatalogFormatError:
                    continue
                summaries.append(
                    {
                        "name": snapshot.name,
                        "track_count": len(snapshot.songs),
                        "unvalidated_count": sum(
                            1 for song in snapshot.songs if not song.validated
                        ),
                        "override_count": sum(
                            1 for song in snapshot.songs if bool(song.override_url)
                        ),
                        "deletion_count": len(snapshot.deletion_requests),
                    }
                )

        manager: JobManager = request.app.state.job_manager
        return {
            "station": station,
            "playlists": summaries,
            "latest_job": manager.latest_library_job(station),
        }

    @router.get("/{station}/playlists/{playlist}")
    def get_playlist_tracks(
        station: str,
        playlist: str,
        response: Response,
    ) -> dict[str, Any]:
        _require_station(station)
        response.headers["Cache-Control"] = "no-store"
        playlists_dir, songs_dir = _station_paths(station, station_dir_resolver)
        csv_path = _resolve_playlist_csv(playlists_dir, playlist)
        catalog = StationPlaylistCatalog(playlists_dir, log=lambda _msg: None)

        try:
            snapshot = catalog.load(csv_path)
        except CatalogFormatError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(exc),
            ) from exc

        tracks = [
            {
                "artist": song.artist,
                "title": song.title,
                "album": song.album,
                "year": song.year,
                "validated": song.validated,
                "youtube_override": song.override_url,
                "mp3_exists": _mp3_exists(songs_dir, snapshot.name, song),
            }
            for song in snapshot.songs
        ]
        return {
            "station": station,
            "playlist": snapshot.name,
            "track_count": len(tracks),
            "tracks": tracks,
        }

    @router.post("/{station}/youtube-override")
    def set_youtube_override(
        station: str,
        payload: YouTubeOverrideRequest,
        response: Response,
    ) -> dict[str, Any]:
        _require_station(station)
        response.headers["Cache-Control"] = "no-store"
        playlists_dir, songs_dir = _station_paths(station, station_dir_resolver)
        csv_path = _resolve_playlist_csv(playlists_dir, payload.playlist)
        catalog = StationPlaylistCatalog(playlists_dir, log=lambda _msg: None)

        try:
            snapshot = catalog.load(csv_path)
        except CatalogFormatError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(exc),
            ) from exc

        target_key = (payload.artist.lower().strip(), payload.title.lower().strip())
        updated_song: Song | None = None
        next_songs: list[Song] = []
        for song in snapshot.songs:
            if playlist_song_key(song) == target_key:
                updated_song = song.model_copy(
                    update={
                        "override_url": payload.youtube_url,
                        "validated": False if payload.youtube_url else song.validated,
                    }
                )
                next_songs.append(updated_song)
            else:
                next_songs.append(song)

        if updated_song is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Track was not found in the selected playlist.",
            )

        catalog.save(snapshot, next_songs)
        return {
            "station": station,
            "playlist": snapshot.name,
            "track": {
                "artist": updated_song.artist,
                "title": updated_song.title,
                "album": updated_song.album,
                "year": updated_song.year,
                "validated": updated_song.validated,
                "youtube_override": updated_song.override_url,
                "mp3_exists": _mp3_exists(songs_dir, snapshot.name, updated_song),
            },
        }

    @router.post("/{station}/sync", status_code=status.HTTP_202_ACCEPTED)
    def run_sync_playlists(
        station: str,
        payload: LibraryJobRequest,
        request: Request,
    ) -> dict[str, Any]:
        _require_station(station)
        manager: JobManager = request.app.state.job_manager
        try:
            job = manager.enqueue_sync_playlists(
                station=station,
                dry_run=payload.dry_run,
            )
        except JobConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": str(exc),
                    "job_id": exc.job_id,
                    "station": exc.station,
                    "operation": JOB_OPERATION_SYNC_PLAYLISTS,
                },
            ) from exc
        return {"job_id": job.job_id, "status": "accepted"}

    @router.post("/{station}/new-releases", status_code=status.HTTP_202_ACCEPTED)
    def run_update_new_releases(
        station: str,
        payload: LibraryJobRequest,
        request: Request,
    ) -> dict[str, Any]:
        _require_station(station)
        manager: JobManager = request.app.state.job_manager
        try:
            job = manager.enqueue_update_new_releases(
                station=station,
                dry_run=payload.dry_run,
            )
        except JobConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": str(exc),
                    "job_id": exc.job_id,
                    "station": exc.station,
                    "operation": JOB_OPERATION_UPDATE_NEW_RELEASES,
                },
            ) from exc
        return {"job_id": job.job_id, "status": "accepted"}

    return router
