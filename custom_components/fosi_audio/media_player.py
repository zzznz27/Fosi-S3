"""Media player entity for the Fosi Audio S3."""

from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FosiConfigEntry
from .api import NsdkError
from .const import (
    CONF_VOLUME_BUTTONS,
    CONTROL_KEY_NEXT,
    CONTROL_KEY_PAUSE,
    CONTROL_KEY_PLAY,
    CONTROL_KEY_PREVIOUS,
    CONTROL_NEXT,
    CONTROL_PLAY,
    CONTROL_PREVIOUS,
    CONTROL_STOP,
    CONTROL_TOGGLE,
    DEFAULT_VOLUME_BUTTONS,
    MUTE_PATH,
    PLAYER_CONTROL_PATH,
    PLAYER_STATE_PAUSED,
    PLAYER_STATE_PLAYING,
    PLAYER_STATE_STOPPED,
    VOLUME_PATH,
)
from .coordinator import FosiCoordinator
from .entity import FosiSourceEntity, player_metadata
from .values import valid_value

# Commands share a per-device lock across all platforms.
PARALLEL_UPDATES = 0
VOLUME_SETTLE_SECONDS = 0.65

STATE_MAP: dict[str, MediaPlayerState] = {
    PLAYER_STATE_PLAYING: MediaPlayerState.PLAYING,
    PLAYER_STATE_PAUSED: MediaPlayerState.PAUSED,
    PLAYER_STATE_STOPPED: MediaPlayerState.IDLE,
}
DEVICE_STATE: dict[MediaPlayerState, str] = {
    MediaPlayerState.PLAYING: PLAYER_STATE_PLAYING,
    MediaPlayerState.PAUSED: PLAYER_STATE_PAUSED,
    MediaPlayerState.IDLE: PLAYER_STATE_STOPPED,
}


def dig(node: Any, *keys: str) -> Any:
    """Walk a nested dict, returning None at the first thing that is not one.

    The whole trackRoles tree is absent when the device is stopped, so every
    lookup has to tolerate the parent missing rather than the leaf.
    """
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def clean(value: Any) -> str | None:
    """Empty strings render as blank rows on the media card - drop them.

    albumArtist comes back as "" on a live Cast stream.
    """
    return value if isinstance(value, str) and value.strip() else None


def ms_to_seconds(value: Any) -> float | None:
    """Device reports milliseconds; Home Assistant wants seconds."""
    if type(value) not in (int, float) or not 0 <= value <= 2**63 - 1:
        return None
    return value / 1000


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FosiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([FosiMediaPlayer(entry.runtime_data.coordinator, entry)])


class FosiMediaPlayer(FosiSourceEntity, MediaPlayerEntity):
    """Source, volume, mute and transport.

    Transport works for whatever is streaming to the device - AirPlay,
    Spotify, Tidal, Bluetooth - none of which Home Assistant can otherwise
    control. For a Cast session the `cast` integration carries richer session
    metadata, but both control the same playback.
    """

    _attr_name = None  # use the device name
    _attr_media_content_type = MediaType.MUSIC
    _volume_settle_until = 0.0

    def __init__(self, coordinator: FosiCoordinator, entry: FosiConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_media_player"

    # ------------------------------------------------------------ player data

    @property
    def _volume_buttons_only(self) -> bool:
        """Show +/- buttons instead of the slider, if the user asked for it."""
        return bool(
            self._entry.options.get(CONF_VOLUME_BUTTONS, DEFAULT_VOLUME_BUTTONS)
        )

    @property
    def _player(self) -> dict[str, Any]:
        player = self.coordinator.data.get("player")
        return player if isinstance(player, dict) else {}

    @property
    def _controls(self) -> dict[str, Any]:
        """What the *current source* supports, as the device reports it.

        Absent for HDMI, optical and line-in, which is exactly right - there
        is no player behind those, so no transport is offered.

        Values matter as well as keys: a truthy value means supported, and an
        empty object means the key exists but the action is not available.
        """
        controls = self._player.get("controls")
        return controls if isinstance(controls, dict) else {}

    @property
    def _metadata(self) -> dict[str, Any]:
        return player_metadata(self._player)

    # ------------------------------------------------------------ properties

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        features = MediaPlayerEntityFeature.SELECT_SOURCE
        if self.coordinator.data.get("mute") is not None:
            features |= MediaPlayerEntityFeature.VOLUME_MUTE
        if self.coordinator.data.get("volume") is not None:
            # VOLUME_STEP is always advertised - the volume_up/volume_down
            # services should work regardless of what the card draws. Whether
            # VOLUME_SET rides along decides which control HA renders, because
            # the slider suppresses the buttons. See CONF_VOLUME_BUTTONS.
            features |= MediaPlayerEntityFeature.VOLUME_STEP
            if not self._volume_buttons_only:
                features |= MediaPlayerEntityFeature.VOLUME_SET

        # Test the VALUE, not just the key. A Cast source reports
        # "playMode": {} - the key is present but the empty object means
        # unsupported, and sending changePlayMode there is rejected with
        # "Play mode is not supported". Confirmed on hardware.
        controls = self._controls
        # One verb serves both directions, so "pause" grants PLAY and PAUSE.
        if controls.get(CONTROL_KEY_PAUSE):
            features |= (
                MediaPlayerEntityFeature.PLAY | MediaPlayerEntityFeature.PAUSE
            )
        elif controls.get(CONTROL_KEY_PLAY):
            features |= MediaPlayerEntityFeature.PLAY
        if controls.get(CONTROL_KEY_NEXT):
            features |= MediaPlayerEntityFeature.NEXT_TRACK
        if controls.get(CONTROL_KEY_PREVIOUS):
            features |= MediaPlayerEntityFeature.PREVIOUS_TRACK
        # TURN_OFF is what puts a power icon in the transport row, which is
        # how every other Cast device offers "end the session". It maps to the
        # same stop verb - the device has no standby to switch off, so there
        # is deliberately no TURN_ON to pair with it.
        if controls:
            features |= MediaPlayerEntityFeature.TURN_OFF
        # STOP is the one exception to trusting `controls`: it is accepted on a
        # Cast source that does not advertise it (verified on hardware), so
        # gating strictly would hide a button that works. Offer it whenever a
        # player is running at all.
        if controls:
            features |= MediaPlayerEntityFeature.STOP
        return features

    @property
    def state(self) -> MediaPlayerState:
        """Player state, or plain ON when the device has no player running.

        CoordinatorEntity already reports the entity unavailable when polling
        fails, so there is no off state to represent.
        """
        return STATE_MAP.get(clean(self._player.get("state")), MediaPlayerState.ON)

    @property
    def source_list(self) -> list[str]:
        return self._source_options

    @property
    def source(self) -> str | None:
        return self._active_source

    @property
    def is_volume_muted(self) -> bool | None:
        return self.coordinator.data.get("mute")

    @property
    def volume_level(self) -> float | None:
        return self.coordinator.volume_to_level(self.coordinator.data.get("volume"))

    @property
    def media_title(self) -> str | None:
        return clean(dig(self._player, "trackRoles", "title"))

    @property
    def media_artist(self) -> str | None:
        return clean(self._metadata.get("artist"))

    @property
    def media_album_name(self) -> str | None:
        return clean(self._metadata.get("album"))

    @property
    def media_album_artist(self) -> str | None:
        return clean(self._metadata.get("albumArtist"))

    @property
    def media_image_url(self) -> str | None:
        # Skin references like "skin:iconGooglecast" are device-internal and
        # not fetchable by the frontend.
        icon = clean(dig(self._player, "trackRoles", "icon"))
        return icon if isinstance(icon, str) and icon.startswith("http") else None

    @property
    def app_name(self) -> str | None:
        """Which service is streaming - "YouTube Music", "Spotify"..."""
        return clean(self._metadata.get("externalAppName")) or clean(
            self._metadata.get("serviceName")
        )

    @property
    def media_duration(self) -> float | None:
        # NOT in metaData - the device puts it under status.
        return ms_to_seconds(dig(self._player, "status", "duration"))

    @property
    def media_position(self) -> float | None:
        return ms_to_seconds(self.coordinator.data.get("play_time"))

    @property
    def media_position_updated_at(self) -> datetime | None:
        return self.coordinator.last_updated

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Source attributes, plus the dB the current volume actually produces.

        The device's curve is steep - half the slider is below -30 dB - so the
        raw dB is worth surfacing to explain why 50% sounds so quiet. Read
        straight off the device's own volumeMap, never calculated.
        """
        return {
            **super().extra_state_attributes,
            "volume_db": self.coordinator.volume_to_db(
                self.coordinator.data.get("volume")
            ),
        }

    # ------------------------------------------------------------ commands

    async def _async_control(self, **payload: Any) -> None:
        """Invoke player:player/control with a plain JSON argument.

        activate() passes dicts through encode() untouched, which is the shape
        this node wants.
        """
        try:
            await self.coordinator.client.activate(PLAYER_CONTROL_PATH, payload)
        except NsdkError as exc:
            raise HomeAssistantError(f"Command failed: {exc}") from exc

    def _optimistic_state(self, state: MediaPlayerState, revision: int) -> None:
        player = dict(self._player)
        player["state"] = DEVICE_STATE[state]
        self.coordinator.predict("player", player, revision)

    async def async_media_play(self) -> None:
        # "pause" is a toggle, so playing again would pause. Guard on state to
        # keep the service idempotent.
        async with self.coordinator.command_lock:
            if self.state is MediaPlayerState.PLAYING:
                return
            if not (self._controls.get(CONTROL_KEY_PLAY)
                    or self._controls.get(CONTROL_KEY_PAUSE)):
                raise HomeAssistantError("Play is unavailable for the current source")
            verb = (
                CONTROL_PLAY if self._controls.get(CONTROL_KEY_PLAY) else CONTROL_TOGGLE
            )
            revision = self.coordinator.push_id("player")
            await self._async_control(control=verb)
            self._optimistic_state(MediaPlayerState.PLAYING, revision)

    async def async_media_pause(self) -> None:
        async with self.coordinator.command_lock:
            if self.state is not MediaPlayerState.PLAYING:
                return
            if not self._controls.get(CONTROL_KEY_PAUSE):
                raise HomeAssistantError("Pause is unavailable for the current source")
            revision = self.coordinator.push_id("player")
            await self._async_control(control=CONTROL_TOGGLE)
            self._optimistic_state(MediaPlayerState.PAUSED, revision)

    async def async_turn_off(self) -> None:
        """End the streaming session.

        The device is an amplifier with no standby node, so this is not a
        power switch - it does what the power icon does on a Cast device,
        which is quit whatever is streaming. Same verb as stop.
        """
        await self.async_media_stop()

    async def async_media_stop(self) -> None:
        async with self.coordinator.command_lock:
            revision = self.coordinator.push_id("player")
            await self._async_control(control=CONTROL_STOP)
            self._optimistic_state(MediaPlayerState.IDLE, revision)

    async def async_media_next_track(self) -> None:
        async with self.coordinator.command_lock:
            await self._async_control(control=CONTROL_NEXT)

    async def async_media_previous_track(self) -> None:
        async with self.coordinator.command_lock:
            await self._async_control(control=CONTROL_PREVIOUS)

    async def async_select_source(self, source: str) -> None:
        await self._async_apply_source(source)

    async def async_mute_volume(self, mute: bool) -> None:
        async with self.coordinator.command_lock:
            revision = self.coordinator.push_id("mute")
            try:
                await self.coordinator.client.write(MUTE_PATH, mute)
            except NsdkError as exc:
                raise HomeAssistantError(f"Could not set mute: {exc}") from exc
            self.coordinator.predict("mute", mute, revision)

    async def async_set_volume_level(self, volume: float) -> None:
        if not math.isfinite(volume) or not 0 <= volume <= 1:
            raise HomeAssistantError("Invalid volume level")
        async with self.coordinator.command_lock:
            await self._async_write_volume(self.coordinator.level_to_volume(volume))

    async def async_volume_up(self) -> None:
        await self._step(1)

    async def async_volume_down(self) -> None:
        await self._step(-1)

    async def _read_volume(self) -> int:
        """Require a live device reading before calculating an absolute target."""
        co = self.coordinator
        revision = co.push_id("volume")
        try:
            current = await co.client.read(VOLUME_PATH)
        except NsdkError as exc:
            raise HomeAssistantError("Could not verify current volume") from exc
        if revision != co.push_id("volume"):
            current = co.data.get("volume")
        if not valid_value("volume", current, co.volume_steps):
            raise HomeAssistantError("Device returned an invalid volume")
        return current

    async def _step(self, direction: int) -> None:
        """Never derive a relative step solely from cached or optimistic state."""
        async with self.coordinator.command_lock:
            co = self.coordinator
            current = await self._read_volume()
            # The device can take about half a second to reflect the previous
            # command. If it still disagrees, wait once and use the latest read.
            remaining = self._volume_settle_until - time.monotonic()
            if remaining > 0 and current != co.data.get("volume"):
                await asyncio.sleep(remaining)
                current = await self._read_volume()
            target = max(0, min(co.volume_steps, current + direction))
            if target == current:
                co.apply_update(volume=current)
                return
            await self._async_write_volume(target)

    async def _async_write_volume(self, target: int) -> None:
        revision = self.coordinator.push_id("volume")
        try:
            await self.coordinator.client.write(VOLUME_PATH, target)
        except NsdkError as exc:
            raise HomeAssistantError(f"Could not set volume: {exc}") from exc
        self._volume_settle_until = time.monotonic() + VOLUME_SETTLE_SECONDS
        self.coordinator.predict("volume", target, revision)
