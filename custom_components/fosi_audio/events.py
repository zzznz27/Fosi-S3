"""Push updates via the device's event queue.

Subscriptions provide timely updates for track changes and remote control
actions between periodic polls.

    POST /api/event/modifyQueue  {queueId, subscribe[], unsubscribe[]}
    GET  /api/event/pollQueue?queueId=&timeout=

An empty queueId creates a queue. Events come back as a list of
{path, itemValue} where itemValue is the usual tagged union - the player
node uses a "playLogicData" type, which decode() already handles.

Polling continues underneath this as a safety net. If the stream dies
silently the entities degrade to the old behaviour rather than freezing,
which matters on a device that sleeps its radio on wifi.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .api import NsdkClient, NsdkError, decode
from .const import DEFAULT_VOLUME_STEPS, POLL_PATHS
from .values import UNKNOWN_PLAY_TIME, stream_changed, valid_value

if TYPE_CHECKING:
    from .coordinator import FosiCoordinator

_LOGGER = logging.getLogger(__name__)

# How long the device holds an idle poll open before answering empty.
POLL_TIMEOUT_MS = 30000

# Reconnect backoff. The device's own web client waits a flat second; grow it
# so an unreachable device is not hammered, but stay short enough that a brief
# blip recovers quickly.
BACKOFF_START = 1.0
BACKOFF_MAX = 60.0
RELEASE_TIMEOUT = 2.0
MIN_EMPTY_POLL_INTERVAL = 1.0

SUBSCRIBE_TYPE = "itemWithValue"

# Rebuild the queue this often even when nothing has gone wrong.
#
# A queue can stop delivering without ever failing: the device keeps answering
# pollQueue with nothing, which is indistinguishable from an idle system. That
# leaves no error to react to and makes silence useless as a signal - seen in
# practice after switching inputs and resuming AirPlay without disconnecting
# the phone, where the stream went quiet and only the poll ever corrected the
# input.
#
# A flat recycle needs no heuristic to decide whether the stream is healthy,
# and unlike watching for disagreement between the poll and the stream it
# cannot be fooled by an optimistic write the device has not reflected yet, or
# by an event that lands mid-poll. It also heals a queue that died while
# nothing was happening, which a change-triggered check never sees.
QUEUE_MAX_AGE = 900.0


class FosiEventListener:
    """Keeps an event subscription alive and feeds the coordinator."""

    def __init__(self, coordinator: FosiCoordinator, client: NsdkClient) -> None:
        self._coordinator = coordinator
        self._client = client
        self._task: asyncio.Task | None = None
        self.subscribed = False
        self.failures = 0
        self.last_failure_type: str | None = None
        self.last_failure_time: str | None = None
        # Reverse of POLL_PATHS, so an event path maps back to a data key.
        self._paths = {path: key for key, path in POLL_PATHS.items()}

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = self._coordinator.config_entry.async_create_background_task(
            self._coordinator.hass,
            self._run(),
            name=f"fosi_audio events {self._client.host}",
        )

    async def async_stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    # ------------------------------------------------------------ internals

    @property
    def _subscriptions(self) -> list[dict[str, str]]:
        return [{"path": path, "type": SUBSCRIBE_TYPE} for path in POLL_PATHS.values()]

    @staticmethod
    def expired(created: float, now: float) -> bool:
        """Whether a queue created at `created` is due to be recycled."""
        return now - created >= QUEUE_MAX_AGE

    async def _release(
        self, queue_id: str, subscriptions: list[dict[str, str]]
    ) -> None:
        """Unsubscribe a queue we are about to abandon.

        Best effort only - it is being dropped either way, and a queue the
        device has already forgotten will refuse this. Worth attempting so
        recycled queues do not pile up on a small embedded webserver.
        """
        try:
            async with asyncio.timeout(RELEASE_TIMEOUT):
                await self._client.modify_queue(queue_id, [], subscriptions)
        except Exception:
            # A closed HTTP session during shutdown can raise RuntimeError.
            # Never let cleanup replace the task's pending cancellation.
            _LOGGER.debug("%s: queue cleanup failed", self._client.host, exc_info=True)

    async def _run(self) -> None:
        """Subscribe, then long-poll forever, re-subscribing on failure."""
        backoff = BACKOFF_START
        while True:
            dead_paths = self._coordinator.dead_paths
            subscriptions = [
                sub for sub in self._subscriptions if sub["path"] not in dead_paths
            ]
            try:
                if not subscriptions:
                    raise NsdkError("Waiting for device paths to recover")
                queue_id = await self._client.modify_queue("", subscriptions)
                self.subscribed = True
                try:
                    created = time.monotonic()
                    # An idle player may not send a new event after reconnecting.
                    if self.failures and not self._coordinator.last_update_success:
                        await self._coordinator.async_request_refresh()
                    while not self.expired(created, time.monotonic()):
                        # The initial subscription omitted these paths. Once
                        # any return, renew without waiting for scheduled expiry.
                        if dead_paths - self._coordinator.dead_paths:
                            break
                        started = time.monotonic()
                        events = await self._client.poll_queue(
                            queue_id, POLL_TIMEOUT_MS
                        )
                        if events is not None and not isinstance(events, list):
                            raise NsdkError("Invalid pollQueue reply")
                        if not events or not self._apply(events):
                            # Some firmware returns empty immediately on expiry.
                            # Avoid spinning on the device or starving the HA loop.
                            elapsed = time.monotonic() - started
                            if elapsed < MIN_EMPTY_POLL_INTERVAL:
                                await asyncio.sleep(MIN_EMPTY_POLL_INTERVAL - elapsed)
                        backoff = BACKOFF_START
                finally:
                    self.subscribed = False
                    await self._release(queue_id, subscriptions)
                continue  # Scheduled queue rotation needs no backoff.
            except NsdkError as exc:
                self.last_failure_type = type(exc.__cause__ or exc).__name__
                _LOGGER.debug(
                    "%s: event stream failed (%s); retrying in %.0fs",
                    self._client.host,
                    exc,
                    backoff,
                )
            except Exception as exc:  # noqa: BLE001
                self.last_failure_type = type(exc).__name__
                _LOGGER.exception(
                    "%s: unexpected error in event stream; retrying in %.0fs",
                    self._client.host,
                    backoff,
                )
            self.failures += 1
            self.last_failure_time = dt_util.utcnow().isoformat()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    def _apply(self, events: Any) -> bool:
        """Publish a batch and indicate whether it contained usable state."""
        updates = self.parse(
            events,
            self._paths,
            self._coordinator.volume_steps,
            previous_player=(self._coordinator.data or {}).get("player"),
        )
        if updates:
            _LOGGER.debug("%s: pushed %s", self._client.host, list(updates))
            self._coordinator.apply_update(**updates)
        return bool(updates)

    @staticmethod
    def parse(
        events: Any,
        paths: dict[str, str],
        volume_steps: int = DEFAULT_VOLUME_STEPS,
        *,
        previous_player: Any = None,
    ) -> dict[str, Any]:
        """Extract {data key: value} from a pollQueue reply.

        Events for paths we do not track are ignored rather than dropped
        loudly - subscribing is cheap and the device may volunteer extras.
        """
        if not isinstance(events, list):
            return {}
        updates: dict[str, Any] = {}
        for event in events:
            if not isinstance(event, dict):
                continue
            path = event.get("path")
            if not isinstance(path, str):
                continue
            key = paths.get(path)
            if key is None or "itemValue" not in event:
                continue
            value = decode(event["itemValue"])
            if valid_value(key, value, volume_steps):
                # Process stream boundaries in queue order. A position before
                # the change belongs to the old stream. A later one wins.
                if key == "player" and stream_changed(
                    updates.get("player", previous_player), value
                ):
                    updates["play_time"] = UNKNOWN_PLAY_TIME
                updates[key] = value
        return updates
