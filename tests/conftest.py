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
        self.device_value = 0  # what the physical device currently reports
        self.auto_apply = False  # apply set_value immediately
        self.fail_with: Exception | None = None
        self.sent: list = []
        self.gate: asyncio.Event | None = None  # hold requests in flight
        self.entered = asyncio.Event()

    async def get_value(self):
        return self.device_value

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

    async def simple_login(self):
        return None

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
