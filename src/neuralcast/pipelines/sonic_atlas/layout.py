"""Deterministic 2D constellation layout and semantic cluster territories."""

from __future__ import annotations

import hashlib
import math
import random
from dataclasses import dataclass
from typing import Mapping, Sequence

from .models import AtlasClusterRegion

COORD_MIN = 0.08
COORD_MAX = 0.92


@dataclass(frozen=True)
class ClusterSpec:
    """Thematic sonic cluster definition for a station."""

    id: str
    label: str
    name_keywords: tuple[str, ...]
    description_keywords: tuple[str, ...] = ()


STATION_CLUSTER_SPECS: dict[str, tuple[ClusterSpec, ...]] = {
    "neuralcast": (
        ClusterSpec(
            id="rock-metal",
            label="Rock & Metal",
            name_keywords=(
                "classic rock",
                "heavy metal",
                "soft metal",
                "progressive rock",
                "neo-prog",
                "neo prog",
                "punk",
                "indie",
                "acoustic",
                "singer-songwriter",
                "metal",
                "prog",
            ),
            description_keywords=(
                "guitar-led",
                "progressive rock",
                "heavy metal",
                "power ballads",
                "punk",
                "indie",
                "acoustic",
            ),
        ),
        ClusterSpec(
            id="pop-nostalgia",
            label="Pop & Nostalgia",
            name_keywords=(
                "classic pop",
                "contemporary pop",
                "millennial nostalgia",
                "aspen vibes",
                "christmas",
                "global classics",
                "nostalgia",
                "pop",
            ),
            description_keywords=(
                "mainstream pop",
                "soft rock",
                "holiday",
                "eurodance",
                "adult contemporary",
            ),
        ),
        ClusterSpec(
            id="latin-folklore",
            label="Latin & World",
            name_keywords=(
                "latin pop",
                "rock nacional",
                "cuarteto",
                "cumbia",
                "folklore",
                "chamame",
                "romanticismo",
                "tango",
                "irish folk",
                "argentin",
                "folk",
            ),
            description_keywords=(
                "argentine",
                "spanish-language",
                "buenos aires",
                "irish traditional",
                "córdoba",
                "bailanta",
            ),
        ),
        ClusterSpec(
            id="reggae-groove",
            label="Reggae & Groove",
            name_keywords=(
                "reggae",
                "funk",
                "soul",
                "hiphop",
                "hip-hop",
                "hip hop",
                "eclectic discovery",
                "groove",
            ),
            description_keywords=(
                "jamaican",
                "roots",
                "funk",
                "soul",
                "hip-hop",
                "boom-bap",
                "grooves",
            ),
        ),
        ClusterSpec(
            id="electronic-chill",
            label="Electronic & Chill",
            name_keywords=(
                "deep house",
                "melodic edm",
                "tropical house",
                "synthwave",
                "house",
                "edm",
                "electronic",
                "synth",
            ),
            description_keywords=(
                "house music",
                "electronic music",
                "trance",
                "retro-futurist",
                "dance-pop",
            ),
        ),
        ClusterSpec(
            id="jazz-classics",
            label="Classics, Jazz & Cinema",
            name_keywords=(
                "bossa nova",
                "jazz",
                "mid-century",
                "soundtrack",
                "symphonic",
                "classical",
                "cinema",
            ),
            description_keywords=(
                "bossa nova",
                "late-night jazz",
                "orchestral",
                "film and television",
                "crooner",
                "swing",
            ),
        ),
    ),
    "neuralforge": (
        ClusterSpec(
            id="classic-hard",
            label="Classic & Hard Rock",
            name_keywords=(
                "classic metal",
                "hard rock",
                "nwobhm",
                "new releases",
                "thrash",
                "speed metal",
            ),
            description_keywords=(
                "traditional heavy metal",
                "hard rock",
                "arena rock",
                "british heavy metal",
                "recent releases",
            ),
        ),
        ClusterSpec(
            id="power-fantasy",
            label="Power, Symphonic & Fantasy",
            name_keywords=(
                "power metal",
                "symphonic metal",
                "fantasy metal",
                "gothic metal",
                "epic cinematic",
                "orchestral",
                "symphonic",
                "fantasy",
                "gothic",
            ),
            description_keywords=(
                "power metal",
                "orchestral drama",
                "mythical worlds",
                "gothic",
                "cinematic",
            ),
        ),
        ClusterSpec(
            id="prog-technical",
            label="Prog & Technical",
            name_keywords=(
                "prog metal",
                "progressive",
                "neo classical",
                "neoclassical",
                "technical",
            ),
            description_keywords=(
                "progressive metal",
                "virtuosity",
                "neoclassical",
                "developed songwriting",
            ),
        ),
        ClusterSpec(
            id="melodic-folk",
            label="Melodic Death & Folk",
            name_keywords=(
                "melodic death",
                "folk metal",
                "celtic metal",
                "folk rock",
                "celtic",
                "folk",
                "death",
            ),
            description_keywords=(
                "melodic death metal",
                "folk melodies",
                "celtic",
                "shanties",
                "pagan",
            ),
        ),
    ),
}

_DEFAULT_CLUSTER_ID: dict[str, str] = {
    "neuralcast": "pop-nostalgia",
    "neuralforge": "classic-hard",
}


def cluster_specs_for_station(station_slug: str) -> tuple[ClusterSpec, ...]:
    """Return ordered ClusterSpec definitions for a station."""
    return STATION_CLUSTER_SPECS.get(
        station_slug.strip().lower(),
        STATION_CLUSTER_SPECS["neuralcast"],
    )


def assign_playlist_cluster(
    station_slug: str,
    playlist_name: str,
    playlist_slug: str,
    description: str = "",
) -> ClusterSpec:
    """Assign a playlist deterministically to its best thematic cluster."""
    specs = cluster_specs_for_station(station_slug)
    name_haystack = f"{playlist_name} {playlist_slug.replace('-', ' ')}".casefold()

    # Handle specific compound names cleanly before generic keywords (e.g.
    # "Reggae Argentino" -> reggae-groove, "Rock Nacional" -> latin-folklore,
    # "Latin Pop" -> latin-folklore).
    best_spec: ClusterSpec | None = None
    best_score = 0
    for spec in specs:
        score = 0
        for kw in spec.name_keywords:
            if kw in name_haystack:
                # Longer, more specific phrase matches outweigh generic single words.
                score = max(score, len(kw) * 10)
        if score > best_score:
            best_score = score
            best_spec = spec

    if best_spec is not None:
        return best_spec

    desc_haystack = (description or "").casefold()
    if desc_haystack:
        for spec in specs:
            score = sum(len(kw) for kw in spec.description_keywords if kw in desc_haystack)
            if score > best_score:
                best_score = score
                best_spec = spec
        if best_spec is not None:
            return best_spec

    fallback_id = _DEFAULT_CLUSTER_ID.get(station_slug.strip().lower())
    for spec in specs:
        if spec.id == fallback_id:
            return spec
    return specs[0]


def compute_constellation_layout(
    station_slug: str,
    node_slugs: Sequence[str],
    edges: Sequence[tuple[str, str, float]],
    node_weights: Mapping[str, float] | None = None,
    node_clusters: Mapping[str, str] | None = None,
) -> dict[str, tuple[float, float]]:
    """Compute stable, well-spaced 2D coordinates in [0.08, 0.92] for each node.

    Uses a deterministic seed derived from ``station_slug``, optionally biases
    initial sector positions and gentle cohesion by semantic cluster, runs
    force-directed refinement with bridge attraction and pairwise repulsion,
    enforces minimum pairwise separation so no nodes stack, and normalizes
    into ``[0.08, 0.92]``.
    """
    ordered_slugs = sorted(set(node_slugs))
    count = len(ordered_slugs)
    if count == 0:
        return {}
    if count == 1:
        return {ordered_slugs[0]: (0.5, 0.5)}
    if count == 2:
        return {ordered_slugs[0]: (0.3, 0.5), ordered_slugs[1]: (0.7, 0.5)}

    index_by_slug = {slug: idx for idx, slug in enumerate(ordered_slugs)}
    weighted_edges: list[tuple[int, int, float]] = []
    degree_weight = [0.0] * count
    for src, dst, raw_weight in edges:
        if src == dst or src not in index_by_slug or dst not in index_by_slug:
            continue
        weight = max(0.05, float(raw_weight))
        u = index_by_slug[src]
        v = index_by_slug[dst]
        weighted_edges.append((u, v, weight))
        degree_weight[u] += weight
        degree_weight[v] += weight

    seed_digest = hashlib.sha256(
        f"sonic-atlas-layout-v2:{station_slug}".encode("utf-8")
    ).digest()
    rng = random.Random(int.from_bytes(seed_digest[:8], "big"))

    pos_x = [0.0] * count
    pos_y = [0.0] * count

    # Map nodes to cluster indices when semantic clusters are provided.
    cluster_indices: list[int] | None = None
    cluster_members: dict[int, list[int]] = {}
    cluster_anchors: dict[int, tuple[float, float]] = {}

    if node_clusters:
        spec_order = [spec.id for spec in cluster_specs_for_station(station_slug)]
        present_clusters = sorted(
            {node_clusters[slug] for slug in ordered_slugs if slug in node_clusters},
            key=lambda cid: (
                spec_order.index(cid) if cid in spec_order else len(spec_order),
                cid,
            ),
        )
        cluster_id_to_idx = {cid: i for i, cid in enumerate(present_clusters)}
        num_clusters = max(1, len(present_clusters))
        cluster_indices = []
        for idx, slug in enumerate(ordered_slugs):
            c_idx = cluster_id_to_idx.get(node_clusters.get(slug, ""), 0)
            cluster_indices.append(c_idx)
            cluster_members.setdefault(c_idx, []).append(idx)

        base_angle = -math.pi * 0.72
        for c_idx in range(num_clusters):
            sector_angle = base_angle + (2.0 * math.pi * c_idx) / num_clusters
            anchor_r = 1.45 if num_clusters > 1 else 0.0
            ax = math.cos(sector_angle) * anchor_r * 1.38
            ay = math.sin(sector_angle) * anchor_r
            cluster_anchors[c_idx] = (ax, ay)

        golden_angle = math.pi * (3.0 - math.sqrt(5.0))
        for c_idx, members in cluster_members.items():
            ax, ay = cluster_anchors[c_idx]
            sorted_members = sorted(
                members,
                key=lambda i: (
                    -degree_weight[i],
                    -(
                        float(node_weights.get(ordered_slugs[i], 1.0))
                        if node_weights
                        else 1.0
                    ),
                    ordered_slugs[i],
                ),
            )
            m_count = len(sorted_members)
            for local_rank, idx in enumerate(sorted_members):
                local_r = (0.18 + 0.55 * math.sqrt((local_rank + 0.5) / max(1, m_count)))
                local_angle = local_rank * golden_angle + rng.uniform(-0.18, 0.18)
                pos_x[idx] = ax + math.cos(local_angle) * local_r * 1.25
                pos_y[idx] = ay + math.sin(local_angle) * local_r
    else:
        rank_order = sorted(
            range(count),
            key=lambda idx: (
                -degree_weight[idx],
                -(
                    float(node_weights.get(ordered_slugs[idx], 1.0))
                    if node_weights
                    else 1.0
                ),
                ordered_slugs[idx],
            ),
        )
        golden_angle = math.pi * (3.0 - math.sqrt(5.0))
        phase = rng.uniform(0.0, 2.0 * math.pi)
        for rank, idx in enumerate(rank_order):
            radius = 0.22 + 0.78 * math.sqrt((rank + 0.5) / count)
            angle = phase + rank * golden_angle + rng.uniform(-0.08, 0.08)
            pos_x[idx] = math.cos(angle) * radius * 1.35
            pos_y[idx] = math.sin(angle) * radius

    area = 5.2 * 3.4
    ideal_k = math.sqrt(area / count)
    iterations = 180
    max_edge_weight = max((w for _, _, w in weighted_edges), default=1.0)

    for step in range(iterations):
        disp_x = [0.0] * count
        disp_y = [0.0] * count
        temperature = 0.42 * (1.0 - step / iterations) ** 1.3 + 0.01

        # Pairwise repulsion across all nodes (prevents overlap and stacking).
        for i in range(count):
            xi, yi = pos_x[i], pos_y[i]
            for j in range(i + 1, count):
                dx = xi - pos_x[j]
                dy = yi - pos_y[j]
                dist_sq = dx * dx + dy * dy
                if dist_sq < 1e-8:
                    angle = rng.uniform(0.0, 2.0 * math.pi)
                    dx = math.cos(angle) * 1e-3
                    dy = math.sin(angle) * 1e-3
                    dist = 1e-3
                else:
                    dist = math.sqrt(dist_sq)
                same_cluster = (
                    cluster_indices is not None
                    and cluster_indices[i] == cluster_indices[j]
                )
                repulse_scale = 0.85 if same_cluster else 1.15
                force = (ideal_k * ideal_k * repulse_scale) / dist
                fx = (dx / dist) * force
                fy = (dy / dist) * force
                disp_x[i] += fx
                disp_y[i] += fy
                disp_x[j] -= fx
                disp_y[j] -= fy

        # Attractive spring forces along shared-track bridges.
        for u, v, weight in weighted_edges:
            dx = pos_x[u] - pos_x[v]
            dy = pos_y[u] - pos_y[v]
            dist = math.hypot(dx, dy)
            if dist < 1e-6:
                continue
            strength = 0.35 + 1.25 * (weight / max_edge_weight)
            force = (dist * dist / ideal_k) * strength * 0.40
            fx = (dx / dist) * force
            fy = (dy / dist) * force
            disp_x[u] -= fx
            disp_y[u] -= fy
            disp_x[v] += fx
            disp_y[v] += fy

        # Gentle cluster anchor & centroid cohesion keeps sonic families cohesive
        # without overriding strong bridge links.
        if cluster_indices is not None:
            for c_idx, members in cluster_members.items():
                if not members:
                    continue
                cx = sum(pos_x[m] for m in members) / len(members)
                cy = sum(pos_y[m] for m in members) / len(members)
                ax, ay = cluster_anchors[c_idx]
                for m in members:
                    disp_x[m] += (cx - pos_x[m]) * 0.34 + (ax - pos_x[m]) * 0.22
                    disp_y[m] += (cy - pos_y[m]) * 0.34 + (ay - pos_y[m]) * 0.22

        # Gentle centering gravity so disconnected components stay framed.
        for i in range(count):
            gravity = 0.08 if degree_weight[i] > 0 else 0.12
            disp_x[i] -= pos_x[i] * gravity * 0.82
            disp_y[i] -= pos_y[i] * gravity * 1.18

            disp_len = math.hypot(disp_x[i], disp_y[i])
            if disp_len > 1e-9:
                scale = min(disp_len, temperature) / disp_len
                pos_x[i] += disp_x[i] * scale
                pos_y[i] += disp_y[i] * scale

    norm_x, norm_y = _normalize_coordinates(pos_x, pos_y)

    # Final de-overlap pass in normalized space so labels & orbs never stack.
    min_dist = min(0.11, 0.72 / math.sqrt(count))
    for _ in range(45):
        moved = False
        for i in range(count):
            for j in range(i + 1, count):
                dx = norm_x[i] - norm_x[j]
                dy = norm_y[i] - norm_y[j]
                dist = math.hypot(dx, dy)
                if dist < min_dist:
                    if dist < 1e-6:
                        angle = (i * 2.39996 + j * 0.7) % (2.0 * math.pi)
                        ux, uy = math.cos(angle), math.sin(angle)
                    else:
                        ux, uy = dx / dist, dy / dist
                    push = (min_dist - dist) * 0.52
                    norm_x[i] = _clamp(norm_x[i] + ux * push)
                    norm_y[i] = _clamp(norm_y[i] + uy * push)
                    norm_x[j] = _clamp(norm_x[j] - ux * push)
                    norm_y[j] = _clamp(norm_y[j] - uy * push)
                    moved = True
        if not moved:
            break

    norm_x, norm_y = _normalize_coordinates(norm_x, norm_y)
    return {
        slug: (round(_clamp(norm_x[idx]), 4), round(_clamp(norm_y[idx]), 4))
        for idx, slug in enumerate(ordered_slugs)
    }


def compute_cluster_regions(
    station_slug: str,
    cluster_members_by_id: Mapping[str, Sequence[str]],
    coords: Mapping[str, tuple[float, float]],
) -> list[AtlasClusterRegion]:
    """Compute padded normalized ellipses [0.0, 1.0] around each non-empty cluster."""
    specs = cluster_specs_for_station(station_slug)
    spec_by_id = {spec.id: spec for spec in specs}

    ordered_ids = [spec.id for spec in specs if cluster_members_by_id.get(spec.id)]
    for cid in sorted(cluster_members_by_id):
        if cid not in ordered_ids and cluster_members_by_id.get(cid):
            ordered_ids.append(cid)

    regions: list[AtlasClusterRegion] = []
    for cid in ordered_ids:
        slugs = sorted(
            slug for slug in cluster_members_by_id.get(cid, ()) if slug in coords
        )
        if not slugs:
            continue
        xs = [coords[s][0] for s in slugs]
        ys = [coords[s][1] for s in slugs]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)

        cx = max(0.06, min(0.94, (min_x + max_x) / 2.0))
        cy = max(0.06, min(0.94, (min_y + max_y) / 2.0))

        # Cover every member cleanly with comfortable atmospheric halo padding.
        half_w = (max_x - min_x) / 2.0
        half_h = (max_y - min_y) / 2.0
        rx = max(0.09, min(0.36, half_w + 0.075))
        ry = max(0.09, min(0.34, half_h + 0.075))

        # Ensure ellipses stay nicely within [0.0, 1.0].
        rx = min(rx, cx, 1.0 - cx) if min(cx, 1.0 - cx) >= 0.07 else rx
        ry = min(ry, cy, 1.0 - cy) if min(cy, 1.0 - cy) >= 0.07 else ry

        spec = spec_by_id.get(cid)
        label = spec.label if spec is not None else cid.replace("-", " ").title()
        regions.append(
            AtlasClusterRegion(
                id=cid,
                label=label,
                playlist_slugs=slugs,
                cx=round(cx, 4),
                cy=round(cy, 4),
                rx=round(max(0.06, rx), 4),
                ry=round(max(0.06, ry), 4),
            )
        )
    return regions


def _normalize_coordinates(
    xs: Sequence[float], ys: Sequence[float]
) -> tuple[list[float], list[float]]:
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max_x - min_x
    span_y = max_y - min_y
    target_span = COORD_MAX - COORD_MIN

    if span_x < 1e-9:
        out_x = [0.5 for _ in xs]
    else:
        out_x = [COORD_MIN + ((x - min_x) / span_x) * target_span for x in xs]

    if span_y < 1e-9:
        out_y = [0.5 for _ in ys]
    else:
        out_y = [COORD_MIN + ((y - min_y) / span_y) * target_span for y in ys]

    return out_x, out_y


def _clamp(value: float) -> float:
    return max(COORD_MIN, min(COORD_MAX, value))
