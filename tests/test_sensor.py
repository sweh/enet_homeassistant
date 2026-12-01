"""Sensor tests driven through the real client, device discovery and platform setup.

Only the JSON-RPC transport (EnetClient._do_request) is replaced. The raw device
JSON mirrors the structure of the eNet server's getDevicesWithParameterFilter
response and the value types published in the eNet type definitions.
Values and units have NOT been captured from a real Gira 547100/547202.
"""
from __future__ import annotations

import asyncio
import math
from unittest.mock import patch

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.enet import DOMAIN
from custom_components.enet.enet import (
    AuthError,
    EnetClient,
    EnetIdleTimeout,
    EnetRequestError,
)
from custom_components.enet.sensor import parse_measurement

ES = "dev-es1"
UID = {
    "VOLT": "f-volt",
    "CURR": "f-curr",
    "ACPW": "f-acpw",
    "REPW": "f-repw",
    "APPW": "f-appw",
    "ABAE": "f-abae",
}
VALUE_TYPES = {
    "VOLT": "VT_VALUE_VOLT_RANGE_0.0_670760.97",
    "CURR": "VT_VALUE_CURR_RANGE_0.0_670760.97",
    "ACPW": "VT_VALUE_POWER_-100000_100000",
    "REPW": "VT_REACTIVE_POWER_-100000_100000",
    "APPW": "VT_APPARENT_POWER_0_100000",
    "ABAE": "VT_ACTIVE_ENERGY_-1073741823_1073741823_DEF_0",
}
FULL_VALUES = {
    UID["ABAE"]: 12345,
    UID["ACPW"]: -150,
    UID["REPW"]: 40,
    UID["APPW"]: 160,
    UID["VOLT"]: 230500,
    UID["CURR"]: 650,
}


def _function(code, prefix=""):
    return {
        "uid": prefix + UID[code],
        "typeID": f"FT_INES.{code}",
        "currentValues": [{"valueTypeID": VALUE_TYPES[code], "value": 0}],
    }


def _device(uid, device_type, channels):
    return {
        "uid": uid,
        "typeID": device_type,
        "installationArea": uid,
        "batteryState": "OK",
        "isSoftwareUpdateAvailable": False,
        "deviceChannelConfigurationGroups": [{"deviceChannels": channels}],
    }


def energy_channel(codes=tuple(UID), no=1, prefix=""):
    return {
        "no": no,
        "channelTypeID": "CT_1F19",
        "effectArea": "Meter",
        "inputDeviceFunctions": [],
        "outputDeviceFunctions": [_function(c, prefix) for c in codes],
    }


class FakeServer:
    script: list = []  # default requestEvents script, set by tests

    """Answers the JSON-RPC calls used by discovery and sensor polling."""

    def __init__(self, devices, values):
        self.devices = devices
        self.values = values
        self.reads = []
        self.registrations = []
        self.long_polls = 0
        self.event_script = list(FakeServer.script)  # requestEvents outcomes
        self.overrides = {}  # function UID -> raw response or exception to raise

    def patched(self):
        async def do_request(client, url, method, params, get_raw=False):
            return await self.handle(method, params)

        return patch.object(EnetClient, "_do_request", new=do_request)

    async def handle(self, method, params):
        if method in ("userLogin", "setClientRole"):
            return {}
        if method == "getLocations":
            uids = [{"deviceUID": d["uid"]} for d in self.devices]
            return {
                "locations": [
                    {
                        "name": "Home",
                        "deviceUIDs": [],
                        "childLocations": [
                            {"name": "Cellar", "deviceUIDs": uids, "childLocations": []}
                        ],
                    }
                ]
            }
        if method == "getDevicesWithParameterFilter":
            return {"devices": self.devices}
        if method == "registerEventOutputDeviceFunctionCalled":
            self.registrations.append(params["deviceFunctionUID"])
            return {}
        if method == "requestEvents":
            self.long_polls += 1
            if self.event_script:
                step = self.event_script.pop(0)
                if step == "idle":  # server timeout of an idle long poll (-29999)
                    raise EnetIdleTimeout
                raise step
            await asyncio.Event().wait()  # long poll that never delivers
        if method == "getCurrentValuesFromOutputDeviceFunction":
            uid = params["deviceFunctionUID"]
            self.reads.append(uid)
            override = self.overrides.get(uid)
            response = {"currentValues": [{"valueTypeID": "VT", "value": self.values[uid]}]}
            if getattr(self, "gate", None) is not None:  # answer reflects request time
                self.entered.set()
                await self.gate.wait()
            if isinstance(override, Exception):
                raise override
            if uid in self.overrides:
                return override
            return response
        raise AssertionError(f"unexpected call {method}")


def make_entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, data={"host": "h", "username": "u", "password": "p"}
    )
    entry.add_to_hass(hass)
    return entry


async def setup_integration(hass, devices, values, enable_optional=False):
    server = FakeServer(devices, values)
    entry = make_entry(hass)
    with server.patched():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        if enable_optional:
            # What a user does in the UI: enable the optional entities.
            reg = er.async_get(hass)
            for e in er.async_entries_for_config_entry(reg, entry.entry_id):
                reg.async_update_entity(e.entity_id, disabled_by=None)
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
    await refresh_all(hass, server)
    return server, entry


async def refresh_all(hass, server):
    """Run the first poll (Home Assistant polls entities 30 s after adding them)."""
    for state in list(hass.states.async_all("sensor")):
        await refresh(hass, server, state.entity_id)


async def refresh(hass, server, entity_id):
    await async_setup_component(hass, "homeassistant", {})
    with server.patched():
        await hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": entity_id}, blocking=True
        )
    return hass.states.get(entity_id)


@pytest.fixture(params=["DVT_ES1M", "DVT_ES1Z"])  # Gira 547100 / 547202
def es_devices(request):
    return [_device(ES, request.param, [energy_channel()])]


async def test_energy_discovery_state_and_attributes(hass, es_devices):
    server, _ = await setup_integration(hass, es_devices, dict(FULL_VALUES))
    state = hass.states.get("sensor.energy_cellar")
    assert float(state.state) == 12345
    assert state.attributes["device_class"] == "energy"
    assert state.attributes["state_class"] == "total_increasing"
    assert state.attributes["unit_of_measurement"] == "Wh"
    assert not [s for s in hass.states.async_all("sensor") if "temperature" in s.entity_id]
    # Only the energy function is read: no additional requests by default.
    assert server.reads == [UID["ABAE"]]


async def test_unique_ids_and_optional_entities_disabled_by_default(hass, es_devices):
    _, entry = await setup_integration(hass, es_devices, dict(FULL_VALUES))
    reg = er.async_get(hass)
    entries = {e.unique_id: e for e in er.async_entries_for_config_entry(reg, entry.entry_id)}
    assert set(entries) == {
        f"{ES}-1",  # unchanged ID of the formerly mis-typed entity
        f"{ES}-1-FT_INES.VOLT",
        f"{ES}-1-FT_INES.CURR",
        f"{ES}-1-FT_INES.ACPW",
        f"{ES}-1-FT_INES.REPW",
        f"{ES}-1-FT_INES.APPW",
    }
    assert entries[f"{ES}-1"].disabled_by is None
    for uid, e in entries.items():
        if uid != f"{ES}-1":
            assert e.disabled_by == er.RegistryEntryDisabler.INTEGRATION


async def test_all_measurements_when_enabled(hass, es_devices):
    server, _ = await setup_integration(hass, es_devices, dict(FULL_VALUES), enable_optional=True)
    expect = {
        "FT_INES.ABAE": (12345, "energy", "Wh", "total_increasing"),
        "FT_INES.ACPW": (-150, "power", "W", "measurement"),
        "FT_INES.REPW": (40, "reactive_power", "var", "measurement"),
        "FT_INES.APPW": (160, "apparent_power", "VA", "measurement"),
        "FT_INES.VOLT": (230.5, "voltage", "V", "measurement"),  # 230500 mV
        "FT_INES.CURR": (0.65, "current", "A", "measurement"),  # 650 mA
    }
    reg = er.async_get(hass)
    for fn, (value, dclass, unit, sclass) in expect.items():
        uid = f"{ES}-1" if fn == "FT_INES.ABAE" else f"{ES}-1-{fn}"
        state = hass.states.get(reg.async_get_entity_id("sensor", DOMAIN, uid))
        assert state is not None, fn
        assert float(state.state) == pytest.approx(value), fn
        assert state.attributes["device_class"] == dclass, fn
        assert state.attributes["unit_of_measurement"] == unit, fn
        assert state.attributes["state_class"] == sclass, fn
    assert sorted(server.reads) == sorted(UID.values())  # one read per function


async def test_counter_increase_and_reset_are_passed_through(hass, es_devices):
    server, _ = await setup_integration(hass, es_devices, dict(FULL_VALUES))
    for value in (12345, 12400, 5):  # 5 is a meter reset
        server.values[UID["ABAE"]] = value
        assert float((await refresh(hass, server, "sensor.energy_cellar")).state) == value


@pytest.mark.parametrize(
    "bad", [None, "abc", "", float("nan"), float("inf"), float("-inf"), -1, True]
)
async def test_invalid_energy_value_is_unknown_not_zero(hass, es_devices, bad):
    server, _ = await setup_integration(hass, es_devices, dict(FULL_VALUES))
    server.values[UID["ABAE"]] = bad
    assert (await refresh(hass, server, "sensor.energy_cellar")).state == STATE_UNKNOWN
    server.values[UID["ABAE"]] = 20000  # recovers on the next valid reading
    assert float((await refresh(hass, server, "sensor.energy_cellar")).state) == 20000


@pytest.mark.parametrize(
    ("value", "allow_negative", "expected"),
    [
        (5, False, 5.0),
        ("7.5", False, 7.5),
        (0, False, 0.0),
        (-5, True, -5.0),
        (-5, False, None),
        (None, True, None),
        ("x", True, None),
        (math.nan, True, None),
        (math.inf, True, None),
        (False, True, None),
        ([], True, None),
    ],
)
def test_parse_measurement(value, allow_negative, expected):
    assert parse_measurement(value, allow_negative) == expected


async def test_channels_without_some_functions(hass):
    devices = [
        _device(ES, "DVT_ES1M", [energy_channel(("ABAE",))]),
        _device("dev-es2", "DVT_ES1Z", [energy_channel(("ACPW",))]),
    ]
    _, entry = await setup_integration(hass, devices, {UID["ABAE"]: 1, UID["ACPW"]: 2})
    reg = er.async_get(hass)
    uids = {e.unique_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)}
    assert uids == {f"{ES}-1", "dev-es2-1-FT_INES.ACPW"}
    # Without an energy counter the active power sensor is enabled by default.
    assert hass.states.get("sensor.power_cellar").state == "2.0"


def _single(device_uid, device_type, channel_type, area, fn_type, fn_uid, value):
    return _device(
        device_uid,
        device_type,
        [
            {
                "no": 1,
                "channelTypeID": channel_type,
                "effectArea": area,
                "inputDeviceFunctions": [],
                "outputDeviceFunctions": [
                    {
                        "uid": fn_uid,
                        "typeID": fn_type,
                        "currentValues": [{"valueTypeID": "VT", "value": value}],
                    }
                ],
            }
        ],
    )


async def test_temperature_and_illuminance_sensors_unchanged(hass):
    devices = [
        _single("dev-tado", "DVT_TADO", "CT_TADO_ZH", "Heating",
                "FT_TADOZH.INSIDE_TEMP", "f-temp", 21.5),
        _single("dev-lux", "DVT_SF1S", "CT_1F18", "Outdoor",
                "FT_INThScS.CAVTH1", "f-lux", 300),
    ]
    _, entry = await setup_integration(hass, devices, {"f-temp": 21.5, "f-lux": 300})
    temp = hass.states.get("sensor.temperature_cellar")
    assert float(temp.state) == 21.5
    assert temp.attributes["device_class"] == "temperature"
    assert temp.attributes["unit_of_measurement"] == "°C"
    lux = hass.states.get("sensor.light_level_cellar")
    assert float(lux.state) == 300
    assert lux.attributes["unit_of_measurement"] == "lx"
    reg = er.async_get(hass)
    uids = {e.unique_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)}
    assert uids == {"dev-tado-1", "dev-lux-1"}


async def test_upgrade_reuses_existing_registry_entry(hass, es_devices):
    """The entity that 2.0.0 created as a temperature sensor keeps its identity."""
    entry = make_entry(hass)
    reg = er.async_get(hass)
    old = reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{ES}-1",
        config_entry=entry,
        suggested_object_id="temperature_cellar",
        original_name="Temperature Cellar",
        original_device_class="temperature",
        unit_of_measurement="°C",
    )
    assert old.entity_id == "sensor.temperature_cellar"

    server = FakeServer(es_devices, dict(FULL_VALUES))
    with server.patched():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await refresh_all(hass, server)

    new = reg.async_get(old.entity_id)
    assert new.id == old.id  # same registry entry, nothing deleted
    assert new.entity_id == "sensor.temperature_cellar"  # entity ID is preserved
    assert new.original_device_class == "energy"
    state = hass.states.get("sensor.temperature_cellar")
    assert state.attributes["device_class"] == "energy"
    assert state.attributes["unit_of_measurement"] == "Wh"
    assert float(state.state) == 12345


async def test_power_enabled_by_default_only_without_energy(hass):
    devices = [
        _device("dev-p", "DVT_ES1Z", [energy_channel(("ACPW", "VOLT"), prefix="p-")]),
        _device("dev-e", "DVT_ES1Z", [energy_channel(("ABAE", "ACPW"), prefix="e-")]),
    ]
    _, entry = await setup_integration(hass, devices, {
        "p-f-acpw": 5, "p-f-volt": 1, "e-f-abae": 1, "e-f-acpw": 2})
    reg = er.async_get(hass)
    disabled = {
        e.unique_id: e.disabled_by
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
    }
    assert disabled["dev-p-1-FT_INES.ACPW"] is None
    assert disabled["dev-p-1-FT_INES.VOLT"] == er.RegistryEntryDisabler.INTEGRATION
    assert disabled["dev-e-1"] is None
    assert disabled["dev-e-1-FT_INES.ACPW"] == er.RegistryEntryDisabler.INTEGRATION


async def test_user_choice_for_power_sensor_is_not_overridden(hass):
    devices = [_device("dev-p", "DVT_ES1Z", [energy_channel(("ACPW",), prefix="p-")])]
    entry = make_entry(hass)
    reg = er.async_get(hass)
    reg.async_get_or_create(
        "sensor", DOMAIN, "dev-p-1-FT_INES.ACPW", config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    server = FakeServer(devices, {"p-f-acpw": 5})
    with server.patched():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    entity_id = reg.async_get_entity_id("sensor", DOMAIN, "dev-p-1-FT_INES.ACPW")
    assert reg.async_get(entity_id).disabled_by == er.RegistryEntryDisabler.USER
    assert hass.states.get(entity_id) is None


@pytest.mark.parametrize(
    "response",
    [
        {},
        None,
        "oops",
        {"currentValues": []},
        {"currentValues": None},
        {"currentValues": [{}]},
        {"currentValues": [None]},
        {"currentValues": [{"valueTypeID": "VT"}]},
        {"currentValues": [{"valueTypeID": "VT", "value": None}]},
    ],
)
async def test_malformed_response_is_unknown_not_zero(hass, es_devices, response):
    server, _ = await setup_integration(hass, es_devices, dict(FULL_VALUES))
    assert float(hass.states.get("sensor.energy_cellar").state) == 12345
    server.overrides[UID["ABAE"]] = response
    assert (await refresh(hass, server, "sensor.energy_cellar")).state == STATE_UNKNOWN
    del server.overrides[UID["ABAE"]]
    assert float((await refresh(hass, server, "sensor.energy_cellar")).state) == 12345


@pytest.mark.parametrize("error", [EnetRequestError("rpc"), AuthError(), OSError("down")])
async def test_communication_errors_are_not_hidden(hass, es_devices, caplog, error):
    server, _ = await setup_integration(hass, es_devices, dict(FULL_VALUES))
    server.overrides[UID["ABAE"]] = error
    state = await refresh(hass, server, "sensor.energy_cellar")
    # Home Assistant logs the failed update and keeps the last confirmed
    # reading; the error is neither swallowed nor turned into a 0 reading.
    assert "Update for sensor.energy_cellar fails" in caplog.text
    assert float(state.state) == 12345


async def test_es4r_four_channels_have_no_collisions(hass):
    prefixes = {no: f"c{no}-" for no in (1, 2, 3, 4)}
    devices = [
        _device(
            "dev-es4",
            "DVT_ES4R",
            [energy_channel(no=no, prefix=pre) for no, pre in prefixes.items()],
        )
    ]
    values = {}
    for no, pre in prefixes.items():
        for code, uid in UID.items():
            values[pre + uid] = no * 1000 + list(UID).index(code)
    server, entry = await setup_integration(hass, devices, values, enable_optional=True)
    reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(reg, entry.entry_id)
    unique_ids = [e.unique_id for e in entries]
    assert len(unique_ids) == len(set(unique_ids)) == 24
    assert {u for u in unique_ids if "FT_INES" not in u} == {
        f"dev-es4-{no}" for no in prefixes
    }
    assert len(server.reads) == len(set(server.reads)) == 24  # one read per function
    for no, pre in prefixes.items():
        for code in UID:
            uid = f"dev-es4-{no}" if code == "ABAE" else f"dev-es4-{no}-FT_INES.{code}"
            state = hass.states.get(reg.async_get_entity_id("sensor", DOMAIN, uid))
            raw = no * 1000 + list(UID).index(code)
            scale = {"VOLT": 1000, "CURR": 1000}.get(code, 1)
            assert float(state.state) == pytest.approx(raw / scale), (no, code)


async def test_energy_sensor_updates_from_push_event(hass, es_devices):
    server, entry = await setup_integration(hass, es_devices, dict(FULL_VALUES))
    client = hass.data["enet"][entry.entry_id]

    def push(value):
        client._dispatch_events(
            {"events": [{"event": "outputDeviceFunctionCalled", "eventData": {
                "deviceFunctionUID": UID["ABAE"],
                "values": [{"value": value, "valueTypeID": "VT_ENERGY"}]}}]}
        )

    push(12400)
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.energy_cellar").state) == 12400
    # An unusable event is ignored; only an authoritative read may make it unknown.
    for bad in (None, "x", float("nan"), float("inf"), -5, True):
        push(bad)
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.energy_cellar").state) == 12400


async def test_stale_poll_does_not_overwrite_push(hass, es_devices):
    server, entry = await setup_integration(hass, es_devices, dict(FULL_VALUES))
    client = hass.data["enet"][entry.entry_id]
    server.gate = asyncio.Event()
    server.entered = asyncio.Event()
    poll = asyncio.ensure_future(refresh(hass, server, "sensor.energy_cellar"))
    await asyncio.wait_for(server.entered.wait(), 5)  # poll holds the old 12345
    client._dispatch_events(
        {"events": [{"event": "outputDeviceFunctionCalled", "eventData": {
            "deviceFunctionUID": UID["ABAE"], "values": [{"value": 12500}]}}]}
    )
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.energy_cellar").state) == 12500
    server.gate.set()
    await poll
    assert float(hass.states.get("sensor.energy_cellar").state) == 12500


async def test_negative_illuminance_is_unknown(hass):
    devices = [
        _single("dev-lux", "DVT_SF1S", "CT_1F18", "Outdoor",
                "FT_INThScS.CAVTH1", "f-lux", 300),
    ]
    server, _ = await setup_integration(hass, devices, {"f-lux": 300})
    assert float(hass.states.get("sensor.light_level_cellar").state) == 300
    server.values["f-lux"] = -5
    await refresh(hass, server, "sensor.light_level_cellar")
    assert hass.states.get("sensor.light_level_cellar").state == "unknown"


async def _settle(n=200):
    for _ in range(n):
        await asyncio.sleep(0)


async def _idle_stream(hass, es_devices, monkeypatch, script):
    """Real client event loop against a server whose long polls time out idle."""
    sleeps = []

    async def fake_sleep(self, seconds):
        sleeps.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(FakeServer, "script", script)
    monkeypatch.setattr(EnetClient, "_sleep", fake_sleep)
    server = FakeServer(es_devices, dict(FULL_VALUES))
    entry = make_entry(hass)
    patcher = server.patched()
    patcher.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await _settle()
        yield server, entry, sleeps
    finally:
        patcher.stop()


async def test_idle_long_poll_timeouts_keep_push_healthy_and_polling_off(
    hass, es_devices, monkeypatch
):
    """Hardware: every idle requestEvents ends after ~30 s with -29999."""
    async for server, entry, sleeps in _idle_stream(
        hass, es_devices, monkeypatch, ["idle"] * 4
    ):
        client = hass.data["enet"][entry.entry_id]
        uid = UID["ABAE"]
        assert server.long_polls == 5  # 4 idle timeouts, the 5th is waiting
        assert server.registrations == [uid]  # registered once, never repeated
        assert client.push_active(uid)  # healthy without a single real event
        assert set(sleeps) == {1}  # no error back-off (2, 4, 6, ...)
        assert client._login_generation == 1
        # Initial synchronization, then polling is suppressed.
        entity = hass.data["sensor"].get_entity("sensor.energy_cellar")
        await refresh(hass, server, "sensor.energy_cellar")
        reads = len(server.reads)
        assert reads >= 1
        for _ in range(3):
            await refresh(hass, server, "sensor.energy_cellar")
        assert len(server.reads) == reads
        # The periodic five minute resync still works.
        entity._last_read -= 301
        await refresh(hass, server, "sensor.energy_cellar")
        assert len(server.reads) == reads + 1
        await refresh(hass, server, "sensor.energy_cellar")
        assert len(server.reads) == reads + 1


async def test_genuine_failure_activates_polling_fallback(
    hass, es_devices, monkeypatch
):
    async for server, entry, sleeps in _idle_stream(
        hass, es_devices, monkeypatch, ["idle", ConnectionError("down")]
    ):
        client = hass.data["enet"][entry.entry_id]
        uid = UID["ABAE"]
        assert not client.push_active(uid)  # the failure marks push unhealthy
        assert 2 in sleeps  # error back-off applies to real failures
        before = len(server.reads)
        for _ in range(2):
            await refresh(hass, server, "sensor.energy_cellar")
        assert len(server.reads) == before + 2  # polling fallback is active
