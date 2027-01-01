"""Validate decoded device state consistently for polls and pushes."""

from __future__ import annotations

import math
from typing import Any

from .const import DEFAULT_VOLUME_STEPS, EQ_ENABLED_KEY, EQ_MAX, EQ_MIN

# StreamSDK reports this while switching streams or without a seek position.
UNKNOWN_PLAY_TIME = -1


def player_metadata(player: Any) -> dict[str, Any]:
    """The metaData block, or {} if anything on the way down is missing."""
    node: Any = player
    for key in ("trackRoles", "mediaData", "metaData"):
        if not isinstance(node, dict):
            return {}
        node = node.get(key)
    return node if isinstance(node, dict) else {}


def _stream_label(meta: dict[str, Any], key: str) -> str:
    value = meta.get(key)
    return value.strip().casefold() if isinstance(value, str) else ""


def stream_changed(previous: Any, current: Any) -> bool:
    """A new transport or Cast app has its own position clock."""
    if not isinstance(previous, dict) or not isinstance(current, dict):
        return False
    if current.get("state") == "stopped" and previous.get("state") != "stopped":
        return True
    old = player_metadata(previous)
    new = player_metadata(current)
    for key in ("serviceID", "externalAppName", "serviceName"):
        if key == "serviceName" and _stream_label(old, "serviceID"):
            continue
        before = _stream_label(old, key)
        if before and before != _stream_label(new, key):
            return True
    return False


def volume_curve(value: Any) -> list[float]:
    """Return a usable volume map or an empty list for a malformed reply."""
    if not isinstance(value, list) or len(value) < 2:
        return []
    if any(isinstance(v, bool) for v in value):
        return []
    try:
        curve = [float(v) for v in value]
    except (TypeError, ValueError, OverflowError):
        return []
    return curve if all(math.isfinite(v) for v in curve) else []


def valid_value(
    key: str, value: Any, volume_steps: int = DEFAULT_VOLUME_STEPS
) -> bool:
    """Keep bad replies out of the coordinator and preserve the previous value."""
    if key in ("mute", "output_mode", EQ_ENABLED_KEY):
        return isinstance(value, bool)
    if key == "volume":
        return type(value) is int and 0 <= value <= volume_steps
    if key == "source":
        # Custom source maps may use a string instead of the S3's i32.
        return type(value) in (int, str) and value != ""
    if key == "player":
        # StreamSDK 1.0.278 includes an "error" string even when stopped.
        # An API error envelope instead has an object under that name.
        return (
            isinstance(value, dict)
            and "type" not in value
            and not isinstance(value.get("error"), dict)
            and ("state" not in value or isinstance(value["state"], str))
        )
    if key == "play_time":
        return type(value) in (int, float) and (
            value == UNKNOWN_PLAY_TIME or 0 <= value <= 2**63 - 1
        )
    if key.startswith("eq_"):
        return type(value) in (int, float) and EQ_MIN <= value <= EQ_MAX
    return False
