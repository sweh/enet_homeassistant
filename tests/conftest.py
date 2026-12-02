"""Fixtures for the eNet context-tracking tests."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import Context
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.enet import DOMAIN


@pytest.fixture(autouse=True)
def _enable_custom_integrations(enable_custom_integrations):
    yield


class FakeChannel:
    """Stand-in for enet.Channel whose device state is controlled by tests."""

    def __init__(self, uid, channel_type="CT_1F01", name="Room", brightness=False):
        self.uid = uid
        self.channel_type = channel_type
        self.has_brightness = brightness
        self.input_function_uid = f"fn-{uid}"
        self.main_function_uid = f"out-{uid}"
        self.device_value = 0  # what the physical device currently reports
        self.auto_apply = False  # apply set_value immediately
        self.fail_with: Exception | None = None
        self.sent: list = []
        self.gate: asyncio.Event | None = None  # hold requests in flight
        self.entered = asyncio.Event()
        self.reads = 0
        self.read_gate: asyncio.Event | None = None  # hold polls in flight
        self.read_entered = asyncio.Event()
        self.read_error: Exception | None = None

    async def get_value(self):
        value = self.device_value  # the answer reflects the moment of the request
        self.reads += 1
        if self.read_gate is not None:
            self.read_entered.set()
            await self.read_gate.wait()
        if self.read_error is not None:
            raise self.read_error
        return value

    async def set_value(self, value):
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append(value)
        if self.auto_apply:
            self.device_value = value


class FakeDevice:
    def __init__(self, location, channels):
        self.location = location
        self.channels = channels


class FakeClient:
    def __init__(self, devices):
        self._devices = devices
        self.closed = False
        self.subs = {}
        self.push_on = False  # tests switch push mode on explicitly
        self.push_since_ts = 0.0  # when events became active (monotonic)
        self.stream_listeners = []

    async def simple_login(self):
        return None

    def start_events(self, create_task=None):
        pass

    async def stop_events(self):
        pass

    def async_subscribe(self, function_uid, callback):
        self.subs.setdefault(function_uid, []).append(callback)
        return lambda: self.subs[function_uid].remove(callback)

    def async_add_stream_listener(self, callback):
        self.stream_listeners.append(callback)
        return lambda: self.stream_listeners.remove(callback)

    def lose_stream(self):
        """The stream failed or the session changed (as the real client reports)."""
        for callback in list(self.stream_listeners):
            callback()

    def push_active(self, function_uid):
        return self.push_on

    def push_since(self, function_uid):
        return self.push_since_ts if self.push_on else None

    def emit(self, function_uid, value):
        for cb in list(self.subs.get(function_uid, [])):
            cb([{"value": value, "valueTypeID": "VT"}])

    async def get_devices(self):
        return self._devices

    async def _close_session(self):
        self.closed = True


class Env:
    def __init__(self, hass, entry, channels, freezer):
        self.hass = hass
        self.entry = entry
        self.channels = channels
        self.freezer = freezer
        self._polls = 0

    async def poll(self, advance=10, block=True):
        """Advance the (frozen) clock and fire the platform's scheduled poll.

        Scheduled polls carry no service-call context. The clock advance
        moves time.time()/monotonic, i.e. Home Assistant's 5s context
        retention and the tracker's timeouts, not just the timer.
        """
        self.freezer.tick(timedelta(seconds=advance))
        self._polls += 1
        async_fire_time_changed(
            self.hass, dt_util.utcnow() + timedelta(seconds=31 * self._polls)
        )
        if block:
            await self.hass.async_block_till_done()
        else:
            for _ in range(20):
                await asyncio.sleep(0)


@pytest.fixture
async def env(hass, freezer):
    light = FakeChannel("l1", name="Light A")
    light2 = FakeChannel("l2", name="Light B")
    dimmer = FakeChannel("d1", "CT_1F02", brightness=True)
    cover = FakeChannel("c1", "CT_1F03")
    channels = {"light": light, "light2": light2, "dimmer": dimmer, "cover": cover}
    client = FakeClient(
        [
            FakeDevice("Home:Room A", [light]),
            FakeDevice("Home:Room B", [light2]),
            FakeDevice("Home:Dimmer", [dimmer]),
            FakeDevice("Home:Blind", [cover]),
        ]
    )
    entry = MockConfigEntry(
        domain=DOMAIN, data={"host": "h", "username": "u", "password": "p"}
    )
    entry.add_to_hass(hass)
    with patch("custom_components.enet.EnetClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        e = Env(hass, entry, channels, freezer)
        e.client = client
        yield e


@pytest.fixture
def uctx(hass):
    """Create a real user and return a Context for it."""

    async def make(name):
        user = await hass.auth.async_create_user(name, group_ids=["system-admin"])
        return Context(user_id=user.id)

    return make


@pytest.fixture
def events(hass):
    return async_capture_events(hass, "state_changed")
