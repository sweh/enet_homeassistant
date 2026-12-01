"""eNet Smart Home integration for Home Assistant."""
import logging
from typing import Final

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .enet import EnetClient

_LOGGER: logging.Logger = logging.getLogger(__name__)

DOMAIN: Final = "enet"
PLATFORMS = [Platform.COVER, Platform.LIGHT, Platform.SENSOR]

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_USERNAME): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up eNet component."""
    hass.data[DOMAIN] = {}
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up eNet from a config entry."""
    try:
        client = EnetClient(
            entry.data[CONF_HOST],
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
        )
        await client.simple_login()
    except Exception as err:
        _LOGGER.error("Failed to connect to eNet server: %s", err, exc_info=True)
        raise ConfigEntryNotReady from err

    hass.data[DOMAIN][entry.entry_id] = client

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Entities have subscribed to their output functions by now. Polling stays
    # active as a fallback while events are not flowing.
    _start_events(hass, entry, client)
    return True


def _start_events(hass: HomeAssistant, entry: ConfigEntry, client: EnetClient) -> None:
    client.start_events(
        lambda coro, name: entry.async_create_background_task(hass, coro, name)
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    client = hass.data[DOMAIN].get(entry.entry_id)
    if client is not None:
        await client.stop_events()
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS
    )
    if unload_ok:
        client = hass.data[DOMAIN].pop(entry.entry_id)
        await client._close_session()
    elif client is not None:
        # The entities stay loaded, so they keep receiving events.
        _start_events(hass, entry, client)
    return unload_ok
