"""Boundary tests for public Sonic Atlas & Station Vault HTTP routes."""

from __future__ import annotations

import json
import pathlib
import re

import pytest
from fastapi.testclient import TestClient

from neuralcast.admin_api.app import create_app
from neuralcast.pipelines.episode_producer import publication
from neuralcast.pipelines.sonic_atlas import TOP_ARTISTS_LIMIT, clear_atlas_cache
from neuralcast.pipelines.sonic_atlas import indexer as atlas_indexer

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")


@pytest.fixture(autouse=True)
def _reset_atlas_cache():
    clear_atlas_cache()
    yield
    clear_atlas_cache()


def _seed_station_fixture(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    nc_dir = tmp_path / "NeuralCast"
    nf_dir = tmp_path / "NeuralForge"
    cat_dir = tmp_path / "catalogue"

    (nc_dir / "playlists").mkdir(parents=True)
    (nc_dir / "playlists" / "Classic Rock.csv").write_text(
        "Artist,Title,Year,Album,Validated\n"
        "Queen,Bohemian Rhapsody,1975,A Night at the Opera,True\n"
        "[https://youtu.be/xyz123] Pink Floyd,Wish You Were Here,1975,Wish You Were Here,True\n"
        "[DEL] Bad Entry,Ignore Me,1990,None,False\n",
        encoding="utf-8",
    )
    (nc_dir / "playlists" / "Aspen Vibes.csv").write_text(
        "Artist,Title,Year,Album,Validated\n"
        "Queen,Bohemian Rhapsody,1975,A Night at the Opera,True\n"
        "Toto,Africa,1982,Toto IV,True\n",
        encoding="utf-8",
    )
    (nc_dir / "playlist_descriptions.md").write_text(
        "## Playlist catalog\n\n"
        "### Classic Rock\n\n"
        "Guitar-led rock classics. Prefer Aspen Vibes for soft ballads.\n\n"
        "### Aspen Vibes\n\n"
        "Soft-ish familiar listening. Overlap with other playlists is intentional here.\n",
        encoding="utf-8",
    )

    (nf_dir / "playlists").mkdir(parents=True)
    (nf_dir / "playlists" / "Classic Metal.csv").write_text(
        "Artist,Title,Year,Album,Validated\n"
        "Iron Maiden,Hallowed Be Thy Name,1982,The Number of the Beast,True\n",
        encoding="utf-8",
    )

    ep_dir = cat_dir / "neuralcast" / "rock-story"
    ep_dir.mkdir(parents=True)
    (ep_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "id": "rock-story",
                "station": "neuralcast",
                "channel": "neuralcast-es",
                "language": "es-AR",
                "title": "Rock Stories",
                "episode_number": 1,
                "description": "Inside classic rock epics.",
                "published_at": "2026-11-01T10:00:00+00:00",
                "duration": 1500.0,
                "chapters": [
                    {
                        "kind": "music",
                        "id": "queen-bohemian",
                        "artist": "Queen",
                        "title": "Bohemian Rhapsody",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return tmp_path, cat_dir


def test_atlas_public_endpoints_slim_vault_artist_playlist_headers_etag_head_and_404s(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, cat_dir = _seed_station_fixture(tmp_path)
    monkeypatch.setenv("NEURALCAST_ADMIN_HTTP_TOKEN", "super-secret-admin-token")
    monkeypatch.setattr(
        atlas_indexer,
        "station_dir_from_slug",
        lambda slug: root / ("NeuralCast" if slug == "neuralcast" else "NeuralForge"),
    )
    monkeypatch.setattr(publication, "catalogue_root", lambda: cat_dir)

    client = TestClient(create_app())

    # 1. Slim core atlas (uncompressed identity + gzip check).
    res = client.get(
        "/public/atlas/neuralcast", headers={"Accept-Encoding": "identity"}
    )
    assert res.status_code == 200
    assert res.headers["cache-control"] == "public, max-age=120"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["access-control-allow-origin"] == "*"
    assert res.headers["content-type"].startswith("application/json")
    etag = res.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')

    payload = res.json()
    assert payload["station"] == "neuralcast"
    assert payload["station_name"] == "NeuralCast"
    assert payload["accent"] == "#1f8a78"
    assert payload["stats"]["playlist_count"] == 2
    assert payload["stats"]["unique_tracks"] == 3
    assert payload["stats"]["bridge_count"] == 1
    assert payload["stats"]["episode_count"] == 1
    assert "artists" not in payload
    assert len(payload["top_artists"]) == 3
    assert all("tracks" not in a for a in payload["top_artists"])
    assert len(payload["clusters"]) == 2

    # GZip encoding over responses >= 1024 bytes.
    gz_res = client.get(
        "/public/atlas/neuralcast", headers={"Accept-Encoding": "gzip"}
    )
    assert gz_res.status_code == 200
    assert gz_res.headers.get("content-encoding") == "gzip"
    assert gz_res.json() == payload

    # HEAD returns empty body with Content-Length and matching ETag.
    head_res = client.head(
        "/public/atlas/neuralcast", headers={"Accept-Encoding": "identity"}
    )
    assert head_res.status_code == 200
    assert head_res.content == b""
    assert head_res.headers["etag"] == etag
    assert int(head_res.headers["content-length"]) == len(res.content)
    assert head_res.headers["cache-control"] == "public, max-age=120"
    assert head_res.headers["x-content-type-options"] == "nosniff"
    assert head_res.headers["access-control-allow-origin"] == "*"

    # Conditional GET with ETag (exact, weak, and wildcard) -> 304.
    for if_none_match in (etag, f"W/{etag}", "*"):
        not_mod = client.get(
            "/public/atlas/neuralcast", headers={"If-None-Match": if_none_match}
        )
        assert not_mod.status_code == 304
        assert not_mod.content == b""
        assert not_mod.headers["etag"] == etag
        assert not_mod.headers["cache-control"] == "public, max-age=120"

    # 2. Lazy full Vault endpoint (/public/atlas/{station}/vault).
    vault_res = client.get(
        "/public/atlas/neuralcast/vault", headers={"Accept-Encoding": "identity"}
    )
    assert vault_res.status_code == 200
    assert vault_res.headers["cache-control"] == "public, max-age=120"
    assert vault_res.headers["x-content-type-options"] == "nosniff"
    assert vault_res.headers["access-control-allow-origin"] == "*"
    vault_etag = vault_res.headers["etag"]
    vault_data = vault_res.json()
    assert vault_data["station"] == "neuralcast"
    assert vault_data["generated_at"] == payload["generated_at"]
    assert {a["slug"] for a in vault_data["artists"]} == {
        "queen",
        "pink-floyd",
        "toto",
    }
    queen_vault = next(a for a in vault_data["artists"] if a["slug"] == "queen")
    assert len(queen_vault["tracks"]) == 1
    assert queen_vault["tracks"][0]["title"] == "Bohemian Rhapsody"

    vault_head = client.head(
        "/public/atlas/neuralcast/vault", headers={"Accept-Encoding": "identity"}
    )
    assert vault_head.status_code == 200
    assert vault_head.content == b""
    assert vault_head.headers["etag"] == vault_etag
    assert int(vault_head.headers["content-length"]) == len(vault_res.content)

    assert (
        client.get(
            "/public/atlas/neuralcast/vault",
            headers={"If-None-Match": vault_etag},
        ).status_code
        == 304
    )

    # 3. Individual Artist detail endpoint (/public/atlas/{station}/artist/{slug}).
    artist_res = client.get(
        "/public/atlas/neuralcast/artist/queen",
        headers={"Accept-Encoding": "identity"},
    )
    assert artist_res.status_code == 200
    assert artist_res.headers["cache-control"] == "public, max-age=120"
    assert artist_res.headers["x-content-type-options"] == "nosniff"
    assert artist_res.headers["access-control-allow-origin"] == "*"
    artist_etag = artist_res.headers["etag"]
    artist_data = artist_res.json()
    assert artist_data["station"] == "neuralcast"
    assert artist_data["artist"]["slug"] == "queen"
    assert [p["slug"] for p in artist_data["related_playlists"]] == [
        "aspen-vibes",
        "classic-rock",
    ]
    assert [e["id"] for e in artist_data["episodes"]] == ["rock-story"]

    artist_head = client.head(
        "/public/atlas/neuralcast/artist/queen",
        headers={"Accept-Encoding": "identity"},
    )
    assert artist_head.status_code == 200
    assert artist_head.content == b""
    assert artist_head.headers["etag"] == artist_etag
    assert int(artist_head.headers["content-length"]) == len(artist_res.content)

    assert (
        client.get(
            "/public/atlas/neuralcast/artist/queen",
            headers={"If-None-Match": artist_etag},
        ).status_code
        == 304
    )

    # 4. Playlist detail endpoint GET / HEAD / 304.
    detail_res = client.get(
        "/public/atlas/neuralcast/playlist/classic-rock",
        headers={"Accept-Encoding": "identity"},
    )
    assert detail_res.status_code == 200
    assert detail_res.headers["cache-control"] == "public, max-age=120"
    assert detail_res.headers["x-content-type-options"] == "nosniff"
    assert detail_res.headers["access-control-allow-origin"] == "*"
    detail_etag = detail_res.headers["etag"]

    detail = detail_res.json()
    assert detail["station"] == "neuralcast"
    assert detail["playlist"]["slug"] == "classic-rock"
    assert len(detail["tracks"]) == 2
    assert detail["bridges"][0]["playlist_slug"] == "aspen-vibes"
    assert detail["decades"] == [{"decade": 1970, "label": "1970s", "track_count": 2}]
    assert detail["episodes"][0]["id"] == "rock-story"
    assert detail["episodes"][0]["matched_tracks"] == [
        {"artist": "Queen", "title": "Bohemian Rhapsody"}
    ]

    detail_head = client.head(
        "/public/atlas/neuralcast/playlist/classic-rock",
        headers={"Accept-Encoding": "identity"},
    )
    assert detail_head.status_code == 200
    assert detail_head.content == b""
    assert detail_head.headers["etag"] == detail_etag
    assert int(detail_head.headers["content-length"]) == len(detail_res.content)

    assert (
        client.get(
            "/public/atlas/neuralcast/playlist/classic-rock",
            headers={"If-None-Match": detail_etag},
        ).status_code
        == 304
    )

    # 5. 404 cases across all routes.
    assert client.get("/public/atlas/unknown-station").status_code == 404
    assert client.head("/public/atlas/unknown-station").status_code == 404
    assert client.get("/public/atlas/unknown-station/vault").status_code == 404
    assert client.head("/public/atlas/unknown-station/vault").status_code == 404
    assert (
        client.get("/public/atlas/unknown-station/artist/queen").status_code == 404
    )
    assert (
        client.get("/public/atlas/neuralcast/artist/nonexistent-artist").status_code
        == 404
    )
    assert (
        client.head("/public/atlas/neuralcast/artist/nonexistent-artist").status_code
        == 404
    )
    assert (
        client.get("/public/atlas/unknown-station/playlist/classic-rock").status_code
        == 404
    )
    assert (
        client.get("/public/atlas/neuralcast/playlist/nonexistent-slug").status_code
        == 404
    )
    assert (
        client.head("/public/atlas/neuralcast/playlist/nonexistent-slug").status_code
        == 404
    )


def test_real_station_files_smoke_index_cleanly() -> None:
    """Read-only smoke check against the real NeuralCast and NeuralForge data."""
    client = TestClient(create_app())

    expected_stations = {
        "neuralcast": ("NeuralCast", "#1f8a78", 6, 85_000),
        "neuralforge": ("NeuralForge", "#b55748", 4, 45_000),
    }

    for station, (
        expected_name,
        expected_accent,
        expected_clusters,
        max_slim_bytes,
    ) in expected_stations.items():
        res = client.get(
            f"/public/atlas/{station}", headers={"Accept-Encoding": "identity"}
        )
        assert res.status_code == 200
        assert len(res.content) < max_slim_bytes, (
            f"Slim payload for {station} exceeded {max_slim_bytes} bytes: {len(res.content)}"
        )

        gz_res = client.get(
            f"/public/atlas/{station}", headers={"Accept-Encoding": "gzip"}
        )
        assert gz_res.status_code == 200
        assert gz_res.headers.get("content-encoding") == "gzip"

        data = res.json()
        assert data["station"] == station
        assert data["station_name"] == expected_name
        assert data["accent"] == expected_accent
        assert "artists" not in data
        assert data["stats"]["playlist_count"] > 0
        assert data["stats"]["unique_tracks"] > 0
        assert data["stats"]["unique_artists"] > 0
        assert len(data["playlists"]) == data["stats"]["playlist_count"]
        assert len(data["bridges"]) == data["stats"]["bridge_count"]
        assert len(data["decades"]) > 0
        assert len(data["top_artists"]) == TOP_ARTISTS_LIMIT
        assert len(data["clusters"]) == expected_clusters

        clustered_slugs = {
            slug for c in data["clusters"] for slug in c["playlist_slugs"]
        }
        assert clustered_slugs == {pl["slug"] for pl in data["playlists"]}

        for pl in data["playlists"]:
            assert SLUG_RE.match(pl["slug"]), f"Invalid slug: {pl['slug']}"
            assert 0.08 <= pl["x"] <= 0.92
            assert 0.08 <= pl["y"] <= 0.92
            assert pl["rotation_role"] in {"themed", "open_only", "reserved_window"}
            assert pl["description"], f"Missing editorial description for {pl['name']}"

        # Verify lazy vault endpoint returns full artist roster cleanly.
        vault_res = client.get(f"/public/atlas/{station}/vault")
        assert vault_res.status_code == 200
        assert vault_res.headers.get("content-encoding") == "gzip"
        vault_data = vault_res.json()
        assert len(vault_data["artists"]) == data["stats"]["unique_artists"]
        for artist in vault_data["artists"]:
            assert SLUG_RE.match(artist["slug"]), f"Invalid artist slug: {artist['slug']}"
            assert "youtu" not in artist["name"].casefold()

        # Verify individual artist detail endpoint.
        top_slug = data["top_artists"][0]["slug"]
        artist_res = client.get(f"/public/atlas/{station}/artist/{top_slug}")
        assert artist_res.status_code == 200
        artist_payload = artist_res.json()
        assert artist_payload["station"] == station
        assert artist_payload["artist"]["slug"] == top_slug
        assert len(artist_payload["related_playlists"]) == len(
            artist_payload["artist"]["playlists"]
        )

        # Verify first playlist detail route succeeds cleanly.
        first_slug = data["playlists"][0]["slug"]
        detail_res = client.get(f"/public/atlas/{station}/playlist/{first_slug}")
        assert detail_res.status_code == 200
        detail = detail_res.json()
        assert detail["station"] == station
        assert detail["playlist"]["slug"] == first_slug
        assert len(detail["tracks"]) == data["playlists"][0]["track_count"]
