"""Polling coordinator for the Fosi S3."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

try:
    from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
except ImportError:  # Older Home Assistant versions only provide UpdateFailed.
    UpdateFailedUnreachable = UpdateFailed

from .api import NsdkClient, NsdkConnectionError, NsdkError, NsdkPathError
from .const import (
    DEFAULT_VOLUME_STEPS,
    DOMAIN,
    POLL_PATHS,
    VOLUME_MAP_PATH,
)
from .values import UNKNOWN_PLAY_TIME, stream_changed, valid_value, volume_curve

_LOGGER = logging.getLogger(__name__)

# A single dropped request should not fail all 17 reads. Bound the cost
# when the device is really offline, including intermittent timeouts.
MAX_CONNECTION_FAILURES = 2
RECONNECT_DELAY = 1.0
POLL_BUDGET = 20.0
PATH_RETRY_INTERVAL = 300.0


class FosiCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll a fixed set of nSDK nodes.

    The device is frequently unreachable when idle on wifi, so a failed poll
    is treated as "temporarily unavailable" rather than an error worth
    logging loudly on every cycle.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: NsdkClient,
        scan_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {client.host}",
            update_interval=timedelta(seconds=scan_interval),
            config_entry=entry,
        )
        self.client = client
        self.command_lock = asyncio.Lock()
        self._push_ids: dict[str, int] = {}
        self.last_poll_errors: dict[str, str] = {}
        self.last_poll_reads = 0
        self.last_poll_truncated = False
        self.poll_count = 0
        self.polls_with_errors = 0
        self.failed_updates = 0
        self.last_poll_issue: datetime | None = None
        # Device identity as returned by async_verify. Deliberately not called
        # device_info - that name belongs to the entity-side DeviceInfo built
        # from this in entity.py, and confusing the two is easy.
        self.identity: dict[str, Any] = {}
        self.volume_map: list[float] = []
        # When the most recent valid position was received.
        self.last_updated: datetime | None = None
        # Keys that arrived while a poll was mid-flight - see _merge.
        self._poll_in_flight = False
        self._pushed_during_poll: set[str] = set()
        # False until we know whether this device has a usable volume curve.
        # A read that merely timed out must not be mistaken for "no curve".
        self._volume_map_settled = False
        # Re-probe temporarily missing paths after a cooldown. An S3 can
        # return invalidPath while part of its settings tree is starting.
        self._dead_paths: set[str] = set()
        self._retry_paths_at = time.monotonic() + PATH_RETRY_INTERVAL

    async def async_load_static(self) -> None:
        """Fetch things that do not change: identity and the volume curve."""
        self.identity = await self.client.async_verify()
        await self._async_load_volume_map()
        # One line at setup so "why is there no volume slider" is answerable
        # without turning on debug logging.
        _LOGGER.info(
            "%s: identified as %s, volume curve %s",
            self.client.host,
            self.identity.get("model") or "unknown model",
            f"{len(self.volume_map)} points" if self.volume_map else "UNAVAILABLE",
        )

    async def _async_load_volume_map(self) -> None:
        """Read the device's own dB curve, if it has one.

        Without a valid curve we use the fallback volume scale. Two entries
        are the minimum because the mapping divides by len - 1.
        """
        try:
            volume_map = await self.client.read(VOLUME_MAP_PATH)
        except NsdkPathError:
            # Genuinely absent on this firmware. Settled - stop asking.
            self._volume_map_settled = True
            _LOGGER.debug("No volumeMap node; using the default volume scale")
            return
        except NsdkError as exc:
            # A temporarily unavailable curve can recover on the next poll.
            _LOGGER.debug("volumeMap read failed (%s); will retry", exc)
            return

        curve = volume_curve(volume_map)
        if not curve:
            _LOGGER.debug("Invalid volumeMap; will retry")
            return
        self.volume_map = curve
        self._volume_map_settled = True

    def _merge(
        self, values: dict[str, Any], position_time: datetime | None = None,
        *, keep_pushed_time: bool = False,
    ) -> dict[str, Any]:
        data = dict(self.data or {})
        if (
            not keep_pushed_time
            and "play_time" not in values
            and stream_changed(data.get("player"), values.get("player"))
        ):
            # Include the invalidation in the poll race guard below. A late
            # result for the previous stream must not restore its position.
            values = {**values, "play_time": UNKNOWN_PLAY_TIME}
        data.update(values)
        if "play_time" in values:
            # Clear the pair together so HA cannot extrapolate from an old
            # timestamp. Zero is a real position at the start of a track.
            if values["play_time"] == UNKNOWN_PLAY_TIME:
                data["play_time"] = None
                self.last_updated = None
            else:
                self.last_updated = position_time or dt_util.utcnow()
        if self._poll_in_flight:
            # A poll is part-way through reading these same nodes. Whatever it
            # already read is older than what just arrived, so record the keys
            # and let it leave them alone rather than reverting them.
            self._pushed_during_poll.update(values)
        return data

    def push_id(self, key: str) -> int:
        """Revision of one field, independent of frequent play-time updates."""
        return self._push_ids.get(key, 0)

    def apply_update(self, **values: Any) -> None:
        """Publish values pushed by the device.

        Deliberately notifies listeners WITHOUT rescheduling the poll.

        async_set_updated_data resets the update interval, and the device
        pushes playTime about once a second - so using it here meant the
        scheduled poll never ran at all while anything was playing. That made
        the event stream the only path for every value, and a single missed
        event permanent: the input select sat on "HDMI In" through an entire
        AirPlay session because it never saw the one event that changed it,
        and nothing came along afterwards to correct it.

        Keeping the timer running means the poll stays a real safety net,
        which is the whole reason it is still here.
        """
        for key in values:
            self._push_ids[key] = self.push_id(key) + 1
            if key in POLL_PATHS:
                self._dead_paths.discard(POLL_PATHS[key])
        self.data = self._merge(values)
        # A push is proof the device is reachable, so it has to clear the
        # unavailable flag as well. CoordinatorEntity.available is exactly
        # this attribute: without the line, one failed poll greys out every
        # entity and they stay grey - with fresh data streaming in behind
        # them - until a whole scan interval later a poll happens to succeed.
        self.last_update_success = True
        self.async_update_listeners()

    def predict(self, key: str, value: Any, revision: int) -> None:
        """Only predict a command result if the device hasn't answered first."""
        if self.push_id(key) == revision:
            self.apply_optimistic(**{key: value})

    def apply_optimistic(self, **values: Any) -> None:
        """Show an expected value immediately, before the device confirms it.

        The device reflects a write about half a second late, so a refresh
        fired straight after a command reads back the *old* value. Assume the
        command worked and publish that.

        Unlike a pushed event this DOES reset the interval, pushing the
        confirming read a full cycle away so it cannot race the value just
        published.
        """
        self.async_set_updated_data(self._merge(values))

    async def _async_update_data(self) -> dict[str, Any]:
        """Keep successful reads and fail a cycle with no usable state."""
        polled: dict[str, Any] = {}
        position_time = None
        failures: dict[str, str] = {}
        connection_failures = 0
        truncated = False
        self._pushed_during_poll.clear()
        self._poll_in_flight = True
        try:
            probe_missing = (
                len(self._dead_paths) == len(POLL_PATHS)
                or time.monotonic() >= self._retry_paths_at
            )
            if probe_missing:
                self._retry_paths_at = time.monotonic() + PATH_RETRY_INTERVAL
                if not self.volume_map:
                    self._volume_map_settled = False
            async with asyncio.timeout(POLL_BUDGET):
                # Sequential reads keep the embedded HTTP server responsive.
                for key, path in POLL_PATHS.items():
                    if path in self._dead_paths and not probe_missing:
                        continue
                    started = asyncio.get_running_loop().time()
                    try:
                        value = await self.client.read(path)
                        if not valid_value(key, value, self.volume_steps):
                            failures[key] = "invalid_value"
                            continue
                    except NsdkPathError:
                        if key in self._pushed_during_poll:
                            continue
                        _LOGGER.debug("Node %s absent on this firmware", path)
                        self._dead_paths.add(path)
                    except NsdkError as exc:
                        # Record the cause without saving addresses or response data.
                        failures[key] = type(exc.__cause__ or exc).__name__
                        _LOGGER.debug("Read of %s failed: %s", path, exc)
                        if isinstance(exc, NsdkConnectionError):
                            connection_failures += 1
                            if connection_failures >= MAX_CONNECTION_FAILURES:
                                truncated = True
                                break
                            # Two refused connections can otherwise occur within
                            # milliseconds during a brief network interruption.
                            elapsed = asyncio.get_running_loop().time() - started
                            if not polled and elapsed < RECONNECT_DELAY:
                                await asyncio.sleep(RECONNECT_DELAY - elapsed)
                    else:
                        self._dead_paths.discard(path)
                        polled[key] = value
                        if key == "play_time":
                            position_time = dt_util.utcnow()

                # A missing optional curve must never delay the main reads.
                if polled and not truncated and not self._volume_map_settled:
                    await self._async_load_volume_map()
        except TimeoutError:
            truncated = True
            _LOGGER.debug("Reached the %.0fs poll budget", POLL_BUDGET)
        finally:
            self._poll_in_flight = False

        self.last_poll_errors = failures
        self.last_poll_reads = len(polled)
        self.last_poll_truncated = truncated
        self.poll_count += 1
        if failures or truncated or not polled:
            self.polls_with_errors += 1
            self.last_poll_issue = dt_util.utcnow()
        if not polled and not self._pushed_during_poll:
            self.failed_updates += 1
            # Retry missing nodes immediately on the next recovery poll,
            # even if a push restores availability before that poll starts.
            self._retry_paths_at = 0.0
            error = UpdateFailedUnreachable if connection_failures else UpdateFailed
            reason = ", ".join(sorted(set(failures.values()))) or "no readable paths"
            raise error(
                f"No valid state from {self.client.host}: {reason} "
                f"({len(failures)} failed reads, {len(self._dead_paths)} absent)"
            )

        # Anything pushed while we were reading is newer than what we read.
        for key in self._pushed_during_poll:
            polled.pop(key, None)

        return self._merge(
            polled, position_time,
            keep_pushed_time="play_time" in self._pushed_during_poll,
        )

    # ------------------------------------------------------------ mapping

    @property
    def dead_paths(self) -> frozenset[str]:
        """Paths this firmware has explicitly rejected."""
        return frozenset(self._dead_paths)

    @property
    def volume_steps(self) -> int:
        """Highest valid player:volume value.

        The curve defines the range - 101 entries means 0..100 - so take it
        from the device rather than assuming a scale.
        """
        if len(self.volume_map) >= 2:
            return len(self.volume_map) - 1
        return DEFAULT_VOLUME_STEPS

    def volume_to_level(self, volume: int | None) -> float | None:
        """Device volume index -> HA's 0.0-1.0."""
        if volume is None:
            return None
        return max(0.0, min(1.0, volume / self.volume_steps))

    def level_to_volume(self, level: float) -> int:
        """HA's 0.0-1.0 -> device volume index."""
        return max(0, min(self.volume_steps, round(level * self.volume_steps)))

    def volume_to_db(self, volume: int | None) -> float | None:
        """dB the curve maps a volume index to. Display only."""
        if volume is None or not 0 <= volume < len(self.volume_map):
            return None
        return self.volume_map[volume]
