"""Support for eNet Smart Home sensor entities."""
from __future__ import annotations

import logging
import math
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN
from .enet import EnetClient
from .push import INVALID, EnetPushMixin

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up eNet sensor entities from config entry."""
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
            # Light sensors
            if channel.channel_type == "CT_1F18":
                location = device.location.split(":")[-1]
                entities.append(
                    EnetLightSensor(client, channel, f"Light Level {location}")
                )
            # Energy sensors (Gira 5471 00 / 5472 02 / 5473 00): one entity per
            # output device function of the channel
            elif channel.channel_type == "CT_1F19":
                location = device.location.split(":")[-1]
                for sensor_cls in ENERGY_SENSOR_CLASSES:
                    if channel.output_function_uid(sensor_cls.function_type):
                        entities.append(sensor_cls(client, channel, location))
            # Temperature sensors
            elif channel.channel_type in ("CT_TADO_ZH", "CT_TADO_ZAC", "CT_TADO_ZHW"):
                location = device.location.split(":")[-1]
                entities.append(
                    EnetTemperatureSensor(client, channel, f"Temperature {location}")
                )

    async_add_entities(entities)


class EnetLightSensor(EnetPushMixin, SensorEntity):
    """Representation of an eNet light sensor."""

    _attr_device_class = SensorDeviceClass.ILLUMINANCE
    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "lx"

    def __init__(self, client: EnetClient, channel: Any, name: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._channel = channel
        self._attr_name = name
        self._attr_unique_id = channel.uid

    def _parse(self, raw: Any) -> Any:
        value = parse_measurement(raw, allow_negative=False)
        return INVALID if value is None else value

    def _commit(self, value: Any) -> bool:
        changed = value != self._attr_native_value
        self._attr_native_value = value
        return changed

    async def async_update(self) -> None:
        """Fetch the current value (skipped while push events keep it current)."""
        await self._poll(self._channel.get_value)


def parse_measurement(value: Any, allow_negative: bool) -> float | None:
    """Return a finite float, or None for missing or invalid values.

    Invalid values must never become 0: a 0 would look like a meter reset
    to Home Assistant's long-term statistics.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or (number < 0 and not allow_negative):
        return None
    return number


class EnetElectricalSensor(EnetPushMixin, SensorEntity):
    """One measurement (output device function) of an eNet energy sensor channel.

    The unit is the one declared by the eNet value type of the function
    (Wh, W, var, VA, mV, mA); Home Assistant converts mV/mA for display.
    """

    function_type: str
    name_prefix: str
    allow_negative = False
    # The energy counter keeps the unique ID that older versions assigned to
    # this channel, so the existing entity registry entry is reused.
    legacy_unique_id = False
    _attr_has_entity_name = True

    def __init__(self, client: EnetClient, channel: Any, location: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._channel = channel
        self._attr_name = f"{self.name_prefix} {location}"
        self._attr_unique_id = (
            channel.uid
            if self.legacy_unique_id
            else f"{channel.uid}-{self.function_type}"
        )

    def _push_function_uids(self) -> list[str]:
        uid = self._channel.output_function_uid(self.function_type)
        return [uid] if uid else []

    def _parse(self, raw: Any) -> Any:
        value = parse_measurement(raw, self.allow_negative)
        return INVALID if value is None else value

    def _commit(self, value: Any) -> bool:
        changed = value != self._attr_native_value
        self._attr_native_value = value
        return changed

    async def async_update(self) -> None:
        """Fetch the current value (skipped while push events keep it current)."""
        await self._poll(lambda: self._channel.get_function_value(self.function_type))


class EnetEnergySensor(EnetElectricalSensor):
    """Absolute active energy (FT_INES.ABAE), a cumulative counter in Wh."""

    function_type = "FT_INES.ABAE"
    name_prefix = "Energy"
    legacy_unique_id = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR


class EnetPowerSensor(EnetElectricalSensor):
    """Active power (FT_INES.ACPW) in W."""

    function_type = "FT_INES.ACPW"
    name_prefix = "Power"
    allow_negative = True
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Enabled by default only if the channel has no energy counter.

        Only applies when the entity is first registered; later user choices
        in the entity registry are never overridden.
        """
        return self._channel.output_function_uid(EnetEnergySensor.function_type) is None


class EnetReactivePowerSensor(EnetElectricalSensor):
    """Reactive power (FT_INES.REPW) in var."""

    function_type = "FT_INES.REPW"
    name_prefix = "Reactive Power"
    allow_negative = True
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.REACTIVE_POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "var"


class EnetApparentPowerSensor(EnetElectricalSensor):
    """Apparent power (FT_INES.APPW) in VA."""

    function_type = "FT_INES.APPW"
    name_prefix = "Apparent Power"
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.APPARENT_POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "VA"


class EnetVoltageSensor(EnetElectricalSensor):
    """Voltage (FT_INES.VOLT), declared by the protocol in mV."""

    function_type = "FT_INES.VOLT"
    name_prefix = "Voltage"
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricPotential.MILLIVOLT
    _attr_suggested_unit_of_measurement = UnitOfElectricPotential.VOLT


class EnetCurrentSensor(EnetElectricalSensor):
    """Current (FT_INES.CURR), declared by the protocol in mA."""

    function_type = "FT_INES.CURR"
    name_prefix = "Current"
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.MILLIAMPERE
    _attr_suggested_unit_of_measurement = UnitOfElectricCurrent.AMPERE


ENERGY_SENSOR_CLASSES = (
    EnetEnergySensor,
    EnetPowerSensor,
    EnetReactivePowerSensor,
    EnetApparentPowerSensor,
    EnetVoltageSensor,
    EnetCurrentSensor,
)


class EnetTemperatureSensor(EnetPushMixin, SensorEntity):
    """Representation of an eNet temperature sensor."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "°C"

    def __init__(self, client: EnetClient, channel: Any, name: str) -> None:
        """Initialize the sensor."""
        self._client = client
        self._channel = channel
        self._attr_name = name
        self._attr_unique_id = channel.uid

    def _parse(self, raw: Any) -> Any:
        value = parse_measurement(raw, allow_negative=True)
        return INVALID if value is None else value

    def _commit(self, value: Any) -> bool:
        changed = value != self._attr_native_value
        self._attr_native_value = value
        return changed

    async def async_update(self) -> None:
        """Fetch the current value (skipped while push events keep it current)."""
        await self._poll(self._channel.get_value)
