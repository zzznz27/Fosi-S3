"""The Fosi S3 (StreamUnlimited StreamSDK) integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_SCAN_INTERVAL, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import NsdkClient, NsdkError, NsdkUnsupportedError
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN
from .coordinator import FosiCoordinator
from .events import FosiEventListener

_LOGGER = logging.getLogger(__name__)

# unique_id suffixes of entities this integration used to create. Registry
# entries outlive the code that made them, so they need naming to be swept.
REMOVED_ENTITY_SUFFIXES = ("_like", "_dislike", "_stop_streaming")

PLATFORMS: list[Platform] = [
    Platform.MEDIA_PLAYER,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


@dataclass
class FosiRuntimeData:
    """Objects shared across platforms for one config entry."""

    client: NsdkClient
    coordinator: FosiCoordinator
    listener: FosiEventListener


type FosiConfigEntry = ConfigEntry[FosiRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: FosiConfigEntry) -> bool:
    """Set up from a config entry."""
    session = async_get_clientsession(hass)
    client = NsdkClient(entry.data[CONF_HOST], session)

    scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    coordinator = FosiCoordinator(hass, entry, client, scan_interval)

    try:
        await coordinator.async_load_static()
    except NsdkUnsupportedError as exc:
        # A previously verified unit can expose an empty tree during boot.
        # Discovery still rejects unknown servers before creating an entry.
        raise ConfigEntryNotReady(
            f"No StreamSDK identity at {client.host} yet. Check the device address"
        ) from exc
    except NsdkError as exc:
        # Very likely just asleep on wifi - HA will retry.
        raise ConfigEntryNotReady(f"Cannot reach {client.host}: {exc}") from exc

    await coordinator.async_config_entry_first_refresh()

    # Push updates. Polling stays on underneath as a safety net, so a stream
    # that dies silently degrades to slow rather than freezing the entities.
    listener = FosiEventListener(coordinator, client)
    entry.runtime_data = FosiRuntimeData(
        client=client, coordinator=coordinator, listener=listener
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_remove_stale_entities(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    # Own a queue only after all platforms have loaded successfully.
    listener.start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: FosiConfigEntry) -> bool:
    """Unload a config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.listener.async_stop()
    return True


@callback
def _async_remove_stale_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove only this entry's retired buttons, preserving unknown platforms."""
    registry = er.async_get(hass)
    retired = {entry.entry_id + suffix for suffix in REMOVED_ENTITY_SUFFIXES}
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            entity.platform == DOMAIN
            and entity.domain == Platform.BUTTON
            and entity.unique_id in retired
        ):
            _LOGGER.debug("Removing stale entity %s", entity.entity_id)
            registry.async_remove(entity.entity_id)


async def _async_reload_entry(hass: HomeAssistant, entry: FosiConfigEntry) -> None:
    """Reload when options (source map, poll interval) change."""
    await hass.config_entries.async_reload(entry.entry_id)
