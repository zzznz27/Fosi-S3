"""Minimal stand-ins for homeassistant / aiohttp / voluptuous.

Just enough surface for fosi_audio to import so the pure logic can be exercised
without a Home Assistant install.
"""

import sys
import types
from dataclasses import dataclass
from enum import IntFlag, StrEnum


def _mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


class _Generic:
    def __class_getitem__(cls, item):
        return cls


# ----------------------------------------------------------------- aiohttp
class ClientError(Exception): ...
class ClientTimeout:
    def __init__(self, total=None): self.total = total
class ClientSession: ...

if "aiohttp" not in sys.modules:
    _mod("aiohttp", ClientError=ClientError, ClientTimeout=ClientTimeout,
         ClientSession=ClientSession)
if "yarl" not in sys.modules:
    _mod("yarl", URL=lambda url, **kwargs: url)


# -------------------------------------------------------------- voluptuous
class Invalid(Exception): ...
class Schema:
    def __init__(self, schema, **kw): self.schema = schema
class Required:
    def __init__(self, key, default=None): self.key, self.default = key, default
class All:
    def __init__(self, *validators): self.validators = validators
class Coerce:
    def __init__(self, type_): self.type = type_
class Range:
    def __init__(self, min=None, max=None): self.min, self.max = min, max

_mod("voluptuous", Schema=Schema, Required=Required, All=All, Coerce=Coerce,
     Range=Range, Invalid=Invalid)


# --------------------------------------------------------- homeassistant.*
class Platform(StrEnum):
    BUTTON = "button"
    MEDIA_PLAYER = "media_player"
    NUMBER = "number"
    SELECT = "select"
    SENSOR = "sensor"
    SWITCH = "switch"


class EntityCategory:
    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"

class ConfigEntry(_Generic):
    def __init__(self, entry_id="e1", title="S3", data=None, options=None):
        self.entry_id, self.title = entry_id, title
        self.data, self.options = data or {}, options or {}

    def async_create_background_task(self, hass, target, name):
        return hass.async_create_background_task(target, name=name)

class ConfigFlowResult(dict): ...
class ConfigFlow:
    def __init_subclass__(cls, **kw): super().__init_subclass__()
class OptionsFlow:
    config_entry = None

class HomeAssistantError(Exception): ...
class ConfigEntryNotReady(HomeAssistantError): ...
class ConfigEntryError(HomeAssistantError): ...

class DeviceInfo(dict):
    def __init__(self, **kw): super().__init__(**kw)

def format_mac(mac): return str(mac).lower().replace("-", ":")

class UpdateFailed(Exception): ...

class DataUpdateCoordinator(_Generic):
    def __init__(
        self, hass, logger, name=None, update_interval=None, config_entry=None
    ):
        self.hass, self.logger, self.name = hass, logger, name
        self.config_entry = config_entry
        self.data = {}
        self.last_update_success = True
        self.refreshes = 0
    async def async_request_refresh(self): self.refreshes += 1
    def async_set_updated_data(self, data): self.data = data
    def async_update_listeners(self): pass

class CoordinatorEntity(_Generic):
    def __init__(self, coordinator): self.coordinator = coordinator
    @property
    def available(self): return self.coordinator.last_update_success

class SelectEntity: ...


class MediaPlayerEntity:
    """Mirrors HA's _attr_* -> property fallback for the bits we rely on."""

    _attr_media_content_type = None

    @property
    def media_content_type(self):
        return self._attr_media_content_type
class _Str(str):
    pass

class MediaPlayerState:
    ON = _Str("on")
    OFF = _Str("off")
    IDLE = _Str("idle")
    PLAYING = _Str("playing")
    PAUSED = _Str("paused")
    BUFFERING = _Str("buffering")

class MediaType:
    MUSIC = "music"

class RepeatMode(str):
    OFF = "off"
    ONE = "one"
    ALL = "all"
    def __new__(cls, value): return str.__new__(cls, value)

class MediaPlayerEntityFeature(IntFlag):
    SELECT_SOURCE = 1
    VOLUME_MUTE = 2
    VOLUME_SET = 4
    VOLUME_STEP = 8
    PLAY = 16
    PAUSE = 32
    STOP = 64
    NEXT_TRACK = 128
    PREVIOUS_TRACK = 256
    SEEK = 512
    SHUFFLE_SET = 1024
    REPEAT_SET = 2048
    TURN_ON = 4096
    TURN_OFF = 8192

_mod("homeassistant")
_mod("homeassistant.config_entries", ConfigEntry=ConfigEntry, ConfigFlow=ConfigFlow,
     ConfigFlowResult=ConfigFlowResult, OptionsFlow=OptionsFlow)
_mod("homeassistant.const", CONF_HOST="host", CONF_SCAN_INTERVAL="scan_interval",
     Platform=Platform, EntityCategory=EntityCategory)
_mod("homeassistant.core", HomeAssistant=object, callback=lambda f: f)
_mod("homeassistant.exceptions", HomeAssistantError=HomeAssistantError,
     ConfigEntryNotReady=ConfigEntryNotReady, ConfigEntryError=ConfigEntryError)
_mod("homeassistant.helpers")
_dr = _mod("homeassistant.helpers.device_registry", DeviceInfo=DeviceInfo,
           format_mac=format_mac, CONNECTION_NETWORK_MAC="mac")
sys.modules["homeassistant.helpers"].device_registry = _dr
_mod("homeassistant.helpers.aiohttp_client",
     async_get_clientsession=lambda hass: ClientSession())
_er = _mod("homeassistant.helpers.entity_registry",
           async_get=lambda hass: None,
           async_entries_for_config_entry=lambda reg, entry_id: [])
sys.modules["homeassistant.helpers"].entity_registry = _er
_mod("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
_mod("homeassistant.helpers.update_coordinator",
     DataUpdateCoordinator=DataUpdateCoordinator, UpdateFailed=UpdateFailed,
     CoordinatorEntity=CoordinatorEntity)
_mod("homeassistant.components")
_mod("homeassistant.components.select", SelectEntity=SelectEntity)


@dataclass(frozen=True, kw_only=True)
class EntityDescription:
    """Mirrors HA's frozen kw_only dataclass, which subclasses extend."""

    key: str
    translation_key: str | None = None
    icon: str | None = None
    name: str | None = None
    entity_category: object | None = None


class SensorEntity: ...


@dataclass(frozen=True, kw_only=True)
class SensorEntityDescription(EntityDescription):
    device_class: object | None = None
    native_unit_of_measurement: str | None = None
    state_class: object | None = None


class ButtonEntity: ...


class NumberEntity:
    """HA reads native_value off the property; nothing else is relied on."""

    entity_description = None


@dataclass(frozen=True, kw_only=True)
class NumberEntityDescription(EntityDescription):
    device_class: object | None = None
    native_unit_of_measurement: str | None = None


class NumberMode:
    AUTO = "auto"
    BOX = "box"
    SLIDER = "slider"


class SwitchEntity: ...


_mod("homeassistant.components.button", ButtonEntity=ButtonEntity)
_mod("homeassistant.components.number", NumberEntity=NumberEntity,
     NumberEntityDescription=NumberEntityDescription, NumberMode=NumberMode)
_mod("homeassistant.components.switch", SwitchEntity=SwitchEntity)
_mod("homeassistant.components.sensor", SensorEntity=SensorEntity,
     SensorEntityDescription=SensorEntityDescription)
def async_redact_data(data, keys):
    """Mirrors HA's redactor closely enough for the shape we rely on."""
    return {k: ("**REDACTED**" if k in keys else v) for k, v in (data or {}).items()}


_mod("homeassistant.components.diagnostics", async_redact_data=async_redact_data)
_mod("homeassistant.helpers.service_info")
_zc = _mod("homeassistant.helpers.service_info.zeroconf", ZeroconfServiceInfo=object)
sys.modules["homeassistant.helpers.service_info"].zeroconf = _zc
_mod("homeassistant.components.media_player", MediaPlayerEntity=MediaPlayerEntity,
     MediaPlayerEntityFeature=MediaPlayerEntityFeature,
     MediaPlayerState=MediaPlayerState, MediaType=MediaType, RepeatMode=RepeatMode)


class _Platform:
    def async_register_entity_service(self, *a, **kw): ...


_er = _mod("homeassistant.helpers.entity_registry",
           async_get=lambda hass: None,
           async_entries_for_config_entry=lambda reg, entry_id: [])
sys.modules["homeassistant.helpers"].entity_registry = _er
_mod("homeassistant.helpers.entity_platform", AddEntitiesCallback=object,
     async_get_current_platform=lambda: _Platform())
_mod("homeassistant.util")
_dt = _mod("homeassistant.util.dt", utcnow=lambda: __import__("datetime").datetime(
    2026, 8, 13, 12, 0, 0))
sys.modules["homeassistant.util"].dt = _dt
