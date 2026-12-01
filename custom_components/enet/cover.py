"""Support for eNet Smart Home cover devices (blinds/jalousies)."""
import logging
from typing import Any

from homeassistant.components.cover import CoverEntity, CoverDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_CLOSED, STATE_OPEN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN
from .command_tracking import (
    COVER_COMMAND_TIMEOUT,
    EnetCommandTrackingMixin,
    Observation,
    moving_toward,
)
from .enet import EnetClient

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up eNet cover entities from config entry."""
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
            if channel.channel_type in ("CT_1F03", "CT_1F10"):  # Blinds
                location = device.location.split(":")[-1]
                entities.append(
                    EnetCover(client, channel, f"Jalousie {location}")
                )

    async_add_entities(entities)


class EnetCover(EnetCommandTrackingMixin, CoverEntity):
    """Representation of an eNet blinds/jalousie cover."""

    _attr_device_class = CoverDeviceClass.BLIND
    _attr_has_entity_name = True
    _enet_command_timeout = COVER_COMMAND_TIMEOUT

    def __init__(self, client: EnetClient, channel: Any, name: str) -> None:
        """Initialize the cover."""
        self._client = client
        self._channel = channel
        self._attr_name = name
        self._attr_unique_id = channel.uid
        self._position: int | None = None

    def _enet_snapshot(self) -> Observation | None:
        if self._position is None:
            return None
        return Observation(self._position, f"position={self._position}", self._position)

    async def async_update(self) -> None:
        """Fetch the current cover position."""
        previous = self._enet_snapshot()
        value = await self._channel.get_value()

        try:
            enet_position = int(value)
        except (TypeError, ValueError):
            self._position = None
            return

        # eNet: 0=open, 100=closed
        # Home Assistant: 0=closed, 100=open
        self._position = 100 - max(0, min(100, enet_position))
        self._enet_handle_observation(previous, self._enet_snapshot())

    async def _send(self, action: str, position: int) -> None:
        """Send a command; position uses the Home Assistant scale."""
        await self._enet_send_command(
            action,
            f"position={position}",
            100 - position,
            lambda observed: observed == position,
            moving_toward(position),
        )

    @property
    def current_cover_position(self) -> int:
        """Return current position (0-100, where 100 is fully open)."""
        return self._position

    @property
    def is_closed(self) -> bool:
        """Return True if cover is closed."""
        return self._position == 0

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the cover."""
        await self._send("close_cover", 0)

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the cover."""
        await self._send("open_cover", 100)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Set cover to specific position."""
        position = kwargs.get("position", 0)
        await self._send("set_cover_position", position)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Stop the cover."""
        # eNet doesn't support stop, just update position
        self.async_write_ha_state()
