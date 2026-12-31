"""Validate decoded device state consistently for polls and pushes."""

from __future__ import annotations

import math
from typing import Any

from .const import DEFAULT_VOLUME_STEPS, EQ_ENABLED_KEY, EQ_MAX, EQ_MIN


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
        return type(value) in (int, float) and 0 <= value <= 2**63 - 1
    if key.startswith("eq_"):
        return type(value) in (int, float) and EQ_MIN <= value <= EQ_MAX
    return False
