"""Public, read-only Sonic Atlas & Station Vault JSON endpoints."""

from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, HTTPException, Request, Response

from neuralcast.pipelines.sonic_atlas import (
    get_artist_detail,
    get_playlist_detail,
    get_station_atlas,
    get_station_vault,
)

JSON_MEDIA_TYPE = "application/json; charset=utf-8"


def _document(request: Request, content: bytes, media_type: str) -> Response:
    etag = '"' + hashlib.sha256(content).hexdigest() + '"'
    headers = {
        "Cache-Control": "public, max-age=120",
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        "Access-Control-Allow-Origin": "*",
    }
    candidates = request.headers.get("if-none-match", "").split(",")
    if any(value.strip().removeprefix("W/") in (etag, "*") for value in candidates):
        return Response(status_code=304, headers=headers)
    headers["Content-Length"] = str(len(content))
    return Response(
        b"" if request.method == "HEAD" else content,
        media_type=media_type,
        headers=headers,
    )


def _serialize_json(payload: object) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def atlas_router() -> APIRouter:
    router = APIRouter()

    @router.get("/public/atlas/{station}")
    @router.head("/public/atlas/{station}", include_in_schema=False)
    def station_atlas(station: str, request: Request) -> Response:
        try:
            payload = get_station_atlas(station)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Unknown station") from exc
        return _document(
            request,
            _serialize_json(payload.model_dump(mode="json")),
            JSON_MEDIA_TYPE,
        )

    @router.get("/public/atlas/{station}/vault")
    @router.head("/public/atlas/{station}/vault", include_in_schema=False)
    def station_vault(station: str, request: Request) -> Response:
        try:
            payload = get_station_vault(station)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Unknown station") from exc
        return _document(
            request,
            _serialize_json(payload.model_dump(mode="json")),
            JSON_MEDIA_TYPE,
        )

    @router.get("/public/atlas/{station}/artist/{slug}")
    @router.head("/public/atlas/{station}/artist/{slug}", include_in_schema=False)
    def artist_detail(station: str, slug: str, request: Request) -> Response:
        try:
            payload = get_artist_detail(station, slug)
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail="Unknown artist") from exc
        return _document(
            request,
            _serialize_json(payload.model_dump(mode="json")),
            JSON_MEDIA_TYPE,
        )

    @router.get("/public/atlas/{station}/playlist/{slug}")
    @router.head("/public/atlas/{station}/playlist/{slug}", include_in_schema=False)
    def playlist_detail(station: str, slug: str, request: Request) -> Response:
        try:
            payload = get_playlist_detail(station, slug)
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail="Unknown playlist") from exc
        return _document(
            request,
            _serialize_json(payload.model_dump(mode="json")),
            JSON_MEDIA_TYPE,
        )

    return router
