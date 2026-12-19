"""Authenticated host-profile and live cadence policy routes."""

from __future__ import annotations

import json
import os
import pathlib
import tempfile
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict

from neuralcast.pipelines.host_orchestrator.archetype_policies import (
    ARCHETYPE_POLICY_CONFIG_PATH,
    ArchetypePolicyRegistry,
    load_archetype_policy_registry,
)
from neuralcast.pipelines.host_orchestrator.channels import (
    CHANNEL_CONFIG_PATH,
    HostChannel,
    load_channel_registry,
)
from neuralcast.pipelines.host_orchestrator.models import Archetype
from neuralcast.pipelines.host_orchestrator.utils import station_state_paths


class UpdateChannelProfileRequest(BaseModel):
    """Request body for updating a channel's selected host profile."""

    model_config = ConfigDict(extra="forbid")

    host_profile: str


def _read_channel_state(channel_key: str) -> dict[str, Any]:
    _, state_path, _ = station_state_paths(channel_key)
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _serialize_channel(
    channel: HostChannel,
    state: dict[str, Any],
    now: float,
) -> dict[str, Any]:
    policy = channel.archetype_policy
    cadence = policy.cadence
    cooldown_until_raw = state.get("cooldown_until")
    cooldown_until = cooldown_until_raw if isinstance(cooldown_until_raw, dict) else {}

    songs_since = _int_or_none(state.get("songs_since_last_spoken"))
    songs_until = _int_or_none(state.get("songs_until_next_speak"))
    songs_remaining = (
        max(0, songs_until - songs_since)
        if songs_since is not None and songs_until is not None
        else None
    )
    deadline_ts = _float_or_none(state.get("next_speak_deadline_ts"))
    seconds_until_deadline = (
        max(0, int(round(deadline_ts - now))) if deadline_ts is not None else None
    )
    last_spoken_ts = _float_or_none(state.get("last_spoken_ts"))

    archetypes = []
    for archetype in Archetype:
        rule = policy.archetypes[archetype]
        effective_cooldown = int(round(rule.cooldown_seconds * cadence.cooldown_multiplier))
        until_ts = _float_or_none(cooldown_until.get(archetype.value)) or 0.0
        remaining = max(0, int(round(until_ts - now)))
        archetypes.append(
            {
                "archetype": archetype.value,
                "enabled": rule.enabled,
                "automatic": rule.automatic,
                "weight": rule.weight,
                "cooldown_seconds": effective_cooldown,
                "cooldown_until": until_ts if until_ts > 0 else None,
                "remaining_seconds": remaining,
            }
        )

    recent = state.get("recent_archetypes")
    recent_archetypes = (
        [str(item) for item in recent[-5:]] if isinstance(recent, list) else []
    )

    return {
        "channel": channel.key,
        "brand": channel.brand.key,
        "locale": channel.locale.tag,
        "enabled": channel.enabled,
        "azuracast_station": channel.azuracast_station,
        "host_profile": channel.host_profile,
        "cadence": {
            "wait_range_songs": list(cadence.wait_range_songs),
            "speak_deadline_minutes": cadence.speak_deadline_minutes,
            "cooldown_multiplier": cadence.cooldown_multiplier,
        },
        "runtime": {
            "songs_since_last_spoken": songs_since,
            "songs_until_next_speak": songs_until,
            "songs_remaining": songs_remaining,
            "last_spoken_ts": last_spoken_ts,
            "next_speak_deadline_ts": deadline_ts,
            "seconds_until_deadline": seconds_until_deadline,
            "recent_archetypes": recent_archetypes,
        },
        "archetypes": archetypes,
    }


def _serialize_profiles(policy_registry: ArchetypePolicyRegistry) -> list[dict[str, Any]]:
    profiles = []
    for profile_id in policy_registry.profiles:
        resolved = policy_registry.resolve(profile_id)
        enabled_auto = [
            arch.value
            for arch, rule in resolved.archetypes.items()
            if rule.enabled and rule.automatic
        ]
        disabled = [
            arch.value
            for arch, rule in resolved.archetypes.items()
            if not rule.enabled
        ]
        profiles.append(
            {
                "id": profile_id,
                "cadence": {
                    "wait_range_songs": list(resolved.cadence.wait_range_songs),
                    "speak_deadline_minutes": resolved.cadence.speak_deadline_minutes,
                    "cooldown_multiplier": resolved.cadence.cooldown_multiplier,
                },
                "enabled_automatic_archetypes": enabled_auto,
                "disabled_archetypes": disabled,
            }
        )
    profiles.sort(
        key=lambda item: (
            -item["cadence"]["speak_deadline_minutes"],
            -item["cadence"]["wait_range_songs"][0],
            -item["cadence"]["cooldown_multiplier"],
            item["id"],
        )
    )
    return profiles


def _write_json_atomic(path: pathlib.Path, payload: dict[str, Any]) -> None:
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        pathlib.Path(tmp_name).unlink(missing_ok=True)


def host_policy_router(
    auth_dependency: Any,
    *,
    channel_config_path: pathlib.Path = CHANNEL_CONFIG_PATH,
    policy_config_path: pathlib.Path = ARCHETYPE_POLICY_CONFIG_PATH,
    state_loader: Any = None,
) -> APIRouter:
    """Build the authenticated router for host profile & cadence inspection/switching."""

    router = APIRouter(
        prefix="/admin/host-policy",
        dependencies=[Depends(auth_dependency)],
    )
    read_state = state_loader or _read_channel_state

    def _load_registries():
        policy_registry = load_archetype_policy_registry(
            contents=policy_config_path.read_bytes()
        )
        channel_registry = load_channel_registry(
            contents=channel_config_path.read_bytes(),
            policy_registry=policy_registry,
        )
        return policy_registry, channel_registry

    @router.get("")
    def get_host_policy(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        now = time.time()
        policy_registry, channel_registry = _load_registries()
        return {
            "generated_at": now,
            "profiles": _serialize_profiles(policy_registry),
            "channels": [
                _serialize_channel(channel, read_state(channel.key), now)
                for channel in channel_registry.channels.values()
            ],
        }

    @router.put("/channels/{channel_key}")
    def update_channel_profile(
        channel_key: str,
        payload: UpdateChannelProfileRequest,
        response: Response,
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        profile_id = payload.host_profile.strip()
        policy_registry, channel_registry = _load_registries()

        if channel_key not in channel_registry.channels:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unknown host channel '{channel_key}'.",
            )
        if profile_id not in policy_registry.profiles:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unknown host profile '{profile_id}'.",
            )

        raw_config = json.loads(channel_config_path.read_text(encoding="utf-8"))
        raw_channels = raw_config.get("channels")
        if not isinstance(raw_channels, dict) or channel_key not in raw_channels:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Host channel configuration could not be updated.",
            )

        raw_channels[channel_key]["host_profile"] = profile_id
        candidate_bytes = (
            json.dumps(raw_config, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")

        try:
            validated_registry = load_channel_registry(
                contents=candidate_bytes,
                policy_registry=policy_registry,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Profile change failed validation: {exc}",
            ) from exc

        _write_json_atomic(channel_config_path, raw_config)
        now = time.time()
        return {
            "updated": True,
            "channel": _serialize_channel(
                validated_registry.channels[channel_key],
                read_state(channel_key),
                now,
            ),
        }

    return router


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
