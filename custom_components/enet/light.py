"""Support for eNet Smart Home light entities."""
import logging
import math
from typing import Any

from homeassistant.components.light import LightEntity, ColorMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN
from .command_tracking import (
    EnetCommandTrackingMixin,
    Observation,
    moving_toward,
    never_in_progress,
)
from .enet import EnetClient
from .push import INVALID, EnetPushMixin

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up eNet light entities from config entry."""
    client: EnetClient = hass.data[DOMAIN][config_entry.entry_id]

    try:
        devices = await client.get_devices()
    except Exception as err:
        _LOGGER.error("Failed to fetch eNet devices: %s", err)
        return

    entities = []
    for device in devices:
        if not device.channels:
            continue

        for channel in device.channels:
            # Dimmers and switches
            if channel.channel_type in ("CT_1F01", "CT_1F02", "CT_1F05", "CT_1F08", "CT_1F09", "CT_1F0B"):
                location = device.location.split(":")[-1]
                is_dimmable = channel.has_brightness
                entities.append(
                    EnetLight(client, channel, f"Light {location}", is_dimmable)
                )

    async_add_entities(entities)


class EnetLight(EnetPushMixin, EnetCommandTrackingMixin, LightEntity):
    """Representation of an eNet light/switch."""

    _attr_has_entity_name = True

    def __init__(
        self,
        client: EnetClient,
        channel: Any,
        name: str,
        is_dimmable: bool = False,
    ) -> None:
        """Initialize the light."""
        self._client = client
        self._channel = channel
        self._attr_name = name
        self._attr_unique_id = channel.uid
        self._is_dimmable = is_dimmable
        self._value: float | None = None

        if is_dimmable:
            self._attr_color_mode = ColorMode.BRIGHTNESS
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        else:
            self._attr_color_mode = ColorMode.ONOFF
            self._attr_supported_color_modes = {ColorMode.ONOFF}

    def _enet_snapshot(self) -> Observation | None:
        if self._value is None:
            return None
        # The key mirrors the published state and brightness attribute.
        return Observation(
            (self.is_on, self.brightness), self._state_label(self._value), self._value
        )

    def _state_label(self, value: Any) -> str:
        """Describe a raw eNet value as on/off (with brightness if dimmable)."""
        if not value > 0:
            return "off"
        if self._is_dimmable:
            return f"on({round(value)}%)"
        return "on"

    def _parse(self, raw: Any) -> Any:
        """Validate a raw eNet value; returns 0-100 or INVALID."""
        if isinstance(raw, bool):
            return 100 if raw else 0
        if isinstance(raw, (int, float)) and math.isfinite(raw) and 0 <= raw <= 100:
            return raw
        return INVALID

    def _commit(self, value: Any) -> bool:
        previous = self._enet_snapshot()
        self._value = value
        new = self._enet_snapshot()
        if new is not None:
            self._enet_handle_observation(previous, new)
        return (previous.key if previous else None) != (new.key if new else None)

    async def async_update(self) -> None:
        """Fetch the current state (skipped while push events keep it current)."""
        await self._poll(self._channel.get_value)

    @property
    def brightness(self) -> int | None:
        """Return brightness level (0-255)."""
        if not self._is_dimmable or self._value is None:
            return None

        return int(self._value * 255 / 100)

    @property
    def is_on(self) -> bool:
        """Return true if light is on."""
        return self._value is not None and self._value > 0

    def _matcher(self, target: int):
        """Build a predicate telling whether a polled value reflects a command."""
        if target == 0:
            # OFF only ever matches the actual OFF state.
            return lambda value: value is not None and not value > 0
        if not self._is_dimmable:
            return lambda value: value is not None and value > 0
        # ON never matches OFF; dimmers may round brightness slightly
        # differently than we do, so allow +-2% around non-zero targets.
        return lambda value: (
            value is not None and value > 0 and abs(value - target) <= 2
        )

    async def _send(self, action: str, target: int) -> None:
        if target == 0:
            requested = "off"
        else:
            requested = f"on({target}%)" if self._is_dimmable else "on"
        await self._enet_send_command(
            action,
            requested,
            target,
            self._matcher(target),
            moving_toward(target) if self._is_dimmable else never_in_progress,
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the light."""
        if "brightness" in kwargs:
            brightness = kwargs["brightness"]
            # Convert from 0-255 to 0-100; a non-zero brightness must not
            # round down to 0, which would switch the light off.
            value = int(brightness * 100 / 255)
            await self._send("turn_on", max(1, value) if brightness > 0 else 0)
        else:
            await self._send("turn_on", 100)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the light."""
        await self._send("turn_off", 0)
