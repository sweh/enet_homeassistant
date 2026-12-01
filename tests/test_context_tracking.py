"""Context attribution and logging tests for eNet command tracking."""
from __future__ import annotations

import asyncio
import logging
import math

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.enet import DOMAIN
from tests.conftest import FakeChannel
from custom_components.enet.command_tracking import (
    COVER_COMMAND_TIMEOUT,
    LIGHT_COMMAND_TIMEOUT,
    MAX_PENDING_COMMANDS,
)
from custom_components.enet.enet import Channel, EnetCommandError
from custom_components.enet.light import EnetLight

LIGHT_A = "light.light_room_a"
LIGHT_B = "light.light_room_b"
DIMMER = "light.light_dimmer"
COVER = "cover.jalousie_blind"


async def call(hass, domain, service, entity_id, context=None, **data):
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data},
        blocking=True, context=context,
    )
    await hass.async_block_till_done()


def changes(events, entity_id):
    return [e for e in events if e.data["entity_id"] == entity_id]


async def start_on(env, events):
    """Bring light A to a known 'on' state via a first poll."""
    env.channels["light"].device_value = True
    await env.poll()
    assert env.hass.states.get(LIGHT_A).state == "on"
    events.clear()


async def test_manual_user_context(uctx, env, events, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.enet")
    await start_on(env, events)
    ctx = await uctx("user-1")

    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    # Service-call poll ran before the device applied the change.
    assert changes(events, LIGHT_A) == []
    assert env.hass.states.get(LIGHT_A).state == "on"

    env.channels["light"].device_value = False
    await env.poll()

    (event,) = changes(events, LIGHT_A)
    assert event.data["new_state"].state == "off"
    assert event.context.id == ctx.id
    assert event.context.user_id == ctx.user_id is not None
    assert env.hass.states.get(LIGHT_A).context.id == ctx.id

    text = caplog.text
    assert "Outgoing eNet command" in text
    assert f"entity={LIGHT_A}" in text
    assert "action=turn_off previous_state=on requested_state=off" in text
    assert "device_function_uid=fn-l1" in text
    assert f"context_id={ctx.id} user_id={ctx.user_id} parent_id=None" in text
    assert "Confirmed eNet state change" in text
    assert "confirmation_delay_ms=" in text


async def test_automation_parent_context(uctx, env, events):
    await start_on(env, events)
    parent = await uctx("user-2")
    ctx = Context(parent_id=parent.id)

    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    env.channels["light"].device_value = False
    await env.poll()

    (event,) = changes(events, LIGHT_A)
    assert event.context.id == ctx.id
    assert event.context.parent_id == parent.id


async def test_script_context_with_immediate_confirmation(env, events):
    await start_on(env, events)
    env.channels["light"].auto_apply = True
    ctx = Context(parent_id="script-run", user_id=None)

    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)

    # The poll right after the service call already sees the change.
    (event,) = changes(events, LIGHT_A)
    assert event.context.id == ctx.id
    assert event.context.parent_id == "script-run"


async def test_external_change_is_unattributed(env, events, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.enet")
    await start_on(env, events)

    env.channels["light"].device_value = False
    await env.poll()

    (event,) = changes(events, LIGHT_A)
    assert event.context.user_id is None
    assert event.context.parent_id is None
    assert "Unsolicited eNet state change" in caplog.text
    assert "origin=unknown" in caplog.text


async def test_external_change_after_confirmed_command(uctx, env, events):
    await start_on(env, events)
    ctx = await uctx("user-5")
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    env.channels["light"].device_value = False
    await env.poll()
    events.clear()

    env.channels["light"].device_value = True  # wall switch
    await env.poll()

    (event,) = changes(events, LIGHT_A)
    assert event.data["new_state"].state == "on"
    assert event.context.id != ctx.id
    assert event.context.user_id is None


async def test_failed_command_discards_pending(uctx, env, events, caplog):
    await start_on(env, events)
    env.channels["light"].fail_with = EnetCommandError("boom")
    ctx = await uctx("user-7")

    with pytest.raises(EnetCommandError):
        await env.hass.services.async_call(
            "light", "turn_off", {"entity_id": LIGHT_A}, blocking=True, context=ctx
        )
    assert "eNet command failed" in caplog.text
    assert f"context_id={ctx.id}" in caplog.text

    # A later external "off" must not pick up the failed command's context.
    env.channels["light"].device_value = False
    await env.poll()
    (event,) = changes(events, LIGHT_A)
    assert event.context.id != ctx.id


async def test_rapid_on_off_same_entity(uctx, env, events):
    await start_on(env, events)
    c_off, c_on = await uctx("u-off"), await uctx("u-on")
    await call(env.hass, "light", "turn_off", LIGHT_A, c_off)
    await call(env.hass, "light", "turn_on", LIGHT_A, c_on)

    # Device went off, then on again (out-of-order observation first).
    env.channels["light"].device_value = False
    await env.poll()
    (first,) = changes(events, LIGHT_A)
    assert first.data["new_state"].state == "off"
    assert first.context.id == c_off.id

    env.channels["light"].device_value = True
    await env.poll()
    second = changes(events, LIGHT_A)[-1]
    assert second.data["new_state"].state == "on"
    assert second.context.id == c_on.id


async def test_concurrent_commands_different_entities(uctx, env, events):
    await start_on(env, events)
    env.channels["light2"].device_value = True
    await env.poll()
    events.clear()
    ca, cb = await uctx("ua"), await uctx("ub")
    await call(env.hass, "light", "turn_off", LIGHT_A, ca)
    await call(env.hass, "light", "turn_off", LIGHT_B, cb)

    env.channels["light2"].device_value = False
    env.channels["light"].device_value = False
    await env.poll()

    (ea,) = changes(events, LIGHT_A)
    (eb,) = changes(events, LIGHT_B)
    assert ea.context.id == ca.id
    assert eb.context.id == cb.id


async def test_repeated_polling_is_quiet(env, events, caplog):
    await start_on(env, events)
    caplog.clear()
    caplog.set_level(logging.INFO, logger="custom_components.enet")
    for _ in range(3):
        await env.poll()
    assert events == []
    assert [r for r in caplog.records if r.name.startswith("custom_components.enet")] == []


async def test_cover_context(uctx, env, events):
    env.channels["cover"].device_value = 100  # eNet closed -> HA position 0
    await env.poll()
    events.clear()
    ctx = await uctx("user-c")

    await call(env.hass, "cover", "open_cover", COVER, ctx)
    assert changes(events, COVER) == []
    env.channels["cover"].device_value = 0
    await env.poll()

    (event,) = changes(events, COVER)
    assert event.data["new_state"].state == "open"
    assert event.context.id == ctx.id
    assert env.channels["cover"].sent == [0]


async def test_dimmer_brightness_context(uctx, env, events):
    env.channels["dimmer"].device_value = 0
    await env.poll()
    events.clear()
    ctx = await uctx("user-d")
    await call(env.hass, "light", "turn_on", DIMMER, ctx, brightness=128)
    env.channels["dimmer"].device_value = 50
    await env.poll()
    (event,) = changes(events, DIMMER)
    assert event.context.id == ctx.id
    assert event.data["new_state"].attributes["brightness"] == 127


async def test_unload_clears_pending_and_entry(uctx, env, events, caplog):
    await start_on(env, events)
    entity = next(
        e for e in env.hass.data["light"].entities if e.entity_id == LIGHT_A
    )
    await call(env.hass, "light", "turn_off", LIGHT_A, await uctx("x"))
    assert entity._pending_commands

    assert await env.hass.config_entries.async_unload(env.entry.entry_id)
    await env.hass.async_block_till_done()

    assert entity._pending_commands == []
    assert env.entry.entry_id not in env.hass.data[DOMAIN]
    assert env.client.closed


def bri(pct):
    """Home Assistant brightness (0-255) that maps to pct on the 0-100 scale."""
    return math.ceil(pct * 2.55)


def entity_of(env, entity_id):
    domain = entity_id.split(".")[0]
    return next(e for e in env.hass.data[domain].entities if e.entity_id == entity_id)


async def set_dimmer(env, events, value):
    env.channels["dimmer"].device_value = value
    await env.poll()
    events.clear()


def start_call(env, domain, service, entity_id, context, **data):
    """Run a service call as a separate task so tests can interleave."""
    return asyncio.ensure_future(
        env.hass.services.async_call(
            domain, service, {"entity_id": entity_id, **data},
            blocking=True, context=context,
        )
    )


# --- dimmer matching -------------------------------------------------------


def _dimmer_entity(dimmable=True):
    channel = FakeChannel("x", brightness=dimmable)
    return EnetLight(None, channel, "x", dimmable)


@pytest.mark.parametrize(
    ("target", "observed", "expected"),
    [
        (0, 0, True), (0, 1, False), (0, 2, False), (0, 3, False),
        (1, 0, False), (1, 1, True), (1, 3, True), (1, 4, False),
        (50, 47, False), (50, 48, True), (50, 52, True), (50, 53, False),
        (50, 0, False),
        (100, 98, True), (100, 97, False),
    ],
)
def test_dimmer_matcher_boundaries(target, observed, expected):
    assert _dimmer_entity()._matcher(target)(observed) is expected


def test_switch_matcher_is_binary():
    entity = _dimmer_entity(dimmable=False)
    assert entity._matcher(100)(True) and not entity._matcher(100)(False)
    assert entity._matcher(0)(False) and not entity._matcher(0)(True)
    assert not entity._matcher(100)(None)


async def test_off_command_not_confirmed_by_one_percent(uctx, env, events):
    await set_dimmer(env, events, 50)
    ctx = await uctx("u")
    await call(env.hass, "light", "turn_off", DIMMER, ctx)
    env.channels["dimmer"].device_value = 1  # dimmed down, not off
    await env.poll()
    (event,) = changes(events, DIMMER)
    assert event.data["new_state"].state == "on"
    assert event.context.id != ctx.id


async def test_minimum_brightness_never_sends_off(uctx, env, events):
    await set_dimmer(env, events, 0)
    await call(env.hass, "light", "turn_on", DIMMER, await uctx("u"), brightness=1)
    assert env.channels["dimmer"].sent == [1]


async def test_brightness_change_detected_and_attributed(uctx, env, events):
    await set_dimmer(env, events, 50)
    ctx = await uctx("u")
    await call(env.hass, "light", "turn_on", DIMMER, ctx, brightness=bri(80))
    env.channels["dimmer"].device_value = 80  # still "on": only brightness changes
    await env.poll()
    (event,) = changes(events, DIMMER)
    assert event.context.id == ctx.id
    assert event.data["new_state"].attributes["brightness"] == 204


# --- ambiguity and stale correlations -----------------------------------------


async def test_two_users_same_state_is_ambiguous(uctx, env, events, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.enet")
    await start_on(env, events)
    c1, c2 = await uctx("one"), await uctx("two")
    await call(env.hass, "light", "turn_off", LIGHT_A, c1)
    await call(env.hass, "light", "turn_off", LIGHT_A, c2)
    env.channels["light"].device_value = False
    await env.poll()

    (event,) = changes(events, LIGHT_A)
    assert event.context.id not in (c1.id, c2.id)
    assert event.context.user_id is None
    assert "Ambiguous eNet state change" in caplog.text
    assert c1.id in caplog.text and c2.id in caplog.text

    # Nothing is left to attribute a later external change to.
    events.clear()
    env.channels["light"].device_value = True
    await env.poll()
    assert changes(events, LIGHT_A)[0].context.user_id is None
    assert entity_of(env, LIGHT_A)._pending_commands == []


async def test_same_context_twice_is_not_ambiguous(uctx, env, events):
    await start_on(env, events)
    ctx = await uctx("u")
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    env.channels["light"].device_value = False
    await env.poll()
    assert changes(events, LIGHT_A)[0].context.id == ctx.id


async def test_off_on_off_sequence_is_ambiguous(uctx, env, events):
    await start_on(env, events)
    a, b, c = await uctx("a"), await uctx("b"), await uctx("c")
    await call(env.hass, "light", "turn_off", LIGHT_A, a)
    await call(env.hass, "light", "turn_on", LIGHT_A, b)
    await call(env.hass, "light", "turn_off", LIGHT_A, c)
    env.channels["light"].device_value = False
    await env.poll()
    (event,) = changes(events, LIGHT_A)
    assert event.context.id not in (a.id, b.id, c.id)
    assert entity_of(env, LIGHT_A)._pending_commands == []


async def test_overlapping_brightness_targets_are_ambiguous(uctx, env, events):
    await set_dimmer(env, events, 0)
    a, b = await uctx("a"), await uctx("b")
    await call(env.hass, "light", "turn_on", DIMMER, a, brightness=bri(50))
    await call(env.hass, "light", "turn_on", DIMMER, b, brightness=bri(52))
    env.channels["dimmer"].device_value = 51
    await env.poll()
    (event,) = changes(events, DIMMER)
    assert event.context.id not in (a.id, b.id)


async def test_distinct_brightness_targets_stay_attributed(uctx, env, events):
    await set_dimmer(env, events, 0)
    a, b = await uctx("a"), await uctx("b")
    await call(env.hass, "light", "turn_on", DIMMER, a, brightness=bri(30))
    await call(env.hass, "light", "turn_on", DIMMER, b, brightness=bri(80))
    env.channels["dimmer"].device_value = 30
    await env.poll()
    env.channels["dimmer"].device_value = 80
    await env.poll()
    first, second = changes(events, DIMMER)
    assert (first.context.id, second.context.id) == (a.id, b.id)


async def test_superseded_command_is_dropped(uctx, env, events):
    await set_dimmer(env, events, 0)
    a, b = await uctx("a"), await uctx("b")
    await call(env.hass, "light", "turn_on", DIMMER, a, brightness=bri(80))
    await call(env.hass, "light", "turn_on", DIMMER, b, brightness=bri(20))
    env.channels["dimmer"].device_value = 20  # skipped 80 entirely
    await env.poll()
    (event,) = changes(events, DIMMER)
    assert event.context.id == b.id

    events.clear()
    env.channels["dimmer"].device_value = 80  # later external change
    await env.poll()
    (event,) = changes(events, DIMMER)
    assert event.context.id not in (a.id, b.id)


async def test_skipped_device_states_expire_without_attribution(uctx, env, events):
    await start_on(env, events)
    a, b = await uctx("a"), await uctx("b")
    await call(env.hass, "light", "turn_off", LIGHT_A, a)
    await call(env.hass, "light", "turn_on", LIGHT_A, b)
    # The device may have run both commands between two polls (or be lagging):
    # unchanged polls neither consume nor attribute anything.
    await env.poll()
    assert changes(events, LIGHT_A) == []

    env.channels["light"].device_value = False
    await env.poll(advance=LIGHT_COMMAND_TIMEOUT + 1)
    (event,) = changes(events, LIGHT_A)
    assert event.context.id not in (a.id, b.id)


async def test_contradictory_observation_invalidates_pending(uctx, env, events):
    await set_dimmer(env, events, 50)
    ctx = await uctx("u")
    await call(env.hass, "light", "turn_on", DIMMER, ctx, brightness=255)
    env.channels["dimmer"].device_value = 20  # moved away from the target
    await env.poll()
    env.channels["dimmer"].device_value = 100  # a later external change
    await env.poll()
    first, second = changes(events, DIMMER)
    assert first.context.id != ctx.id
    assert second.context.id != ctx.id
    assert entity_of(env, DIMMER)._pending_commands == []


async def test_dimmer_transition_keeps_pending_command(uctx, env, events):
    await set_dimmer(env, events, 0)
    ctx = await uctx("u")
    await call(env.hass, "light", "turn_on", DIMMER, ctx, brightness=255)
    env.channels["dimmer"].device_value = 40
    await env.poll()
    env.channels["dimmer"].device_value = 100
    await env.poll()
    ramp, final = changes(events, DIMMER)
    assert ramp.context.id != ctx.id  # intermediate step is not attributed
    assert final.context.id == ctx.id


async def test_cover_travel_keeps_pending_command(uctx, env, events):
    env.channels["cover"].device_value = 100
    await env.poll()
    events.clear()
    ctx = await uctx("u")
    await call(env.hass, "cover", "open_cover", COVER, ctx)
    env.channels["cover"].device_value = 50  # halfway
    await env.poll(advance=20)
    env.channels["cover"].device_value = 0
    await env.poll(advance=20)
    halfway, done = changes(events, COVER)
    assert halfway.context.id != ctx.id
    assert done.context.id == ctx.id


# --- timeouts and bounds ------------------------------------------------------


async def test_delayed_confirmation_beyond_context_retention(uctx, env, events):
    await start_on(env, events)
    ctx = await uctx("u")
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    entity = entity_of(env, LIGHT_A)
    for _ in range(3):
        await env.poll(advance=10)
    # Home Assistant itself discarded the service-call context (5s retention)
    # on the first write after it expired.
    assert entity._context is None
    assert changes(events, LIGHT_A) == []

    env.channels["light"].device_value = False
    await env.poll(advance=5)
    (event,) = changes(events, LIGHT_A)
    assert event.context.id == ctx.id


async def test_light_command_expires(uctx, env, events, caplog):
    await start_on(env, events)
    ctx = await uctx("u")
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    env.channels["light"].device_value = False
    await env.poll(advance=LIGHT_COMMAND_TIMEOUT + 1)
    (event,) = changes(events, LIGHT_A)
    assert event.context.id != ctx.id
    assert "eNet command confirmation timed out" in caplog.text
    assert "requested_state=off" in caplog.text


async def test_cover_gets_longer_timeout(uctx, env, events):
    env.channels["cover"].device_value = 100
    await env.poll()
    events.clear()
    ctx = await uctx("u")
    await call(env.hass, "cover", "open_cover", COVER, ctx)
    env.channels["cover"].device_value = 0
    # Beyond the light timeout, within the cover timeout.
    await env.poll(advance=LIGHT_COMMAND_TIMEOUT + 10)
    (event,) = changes(events, COVER)
    assert event.context.id == ctx.id
    assert COVER_COMMAND_TIMEOUT > LIGHT_COMMAND_TIMEOUT


async def test_pending_limit_logs_discarded(uctx, env, events, caplog):
    await start_on(env, events)
    for i in range(MAX_PENDING_COMMANDS + 1):
        service = "turn_off" if i % 2 == 0 else "turn_on"
        await call(env.hass, "light", service, LIGHT_A, await uctx(f"u{i}"))
    assert len(entity_of(env, LIGHT_A)._pending_commands) == MAX_PENDING_COMMANDS
    assert "Too many pending eNet commands, discarding oldest" in caplog.text


# --- in-flight, failed and cancelled requests -----------------------------------


async def test_poll_during_request_without_change_keeps_attribution(uctx, env, events):
    await start_on(env, events)
    channel = env.channels["light"]
    channel.gate = asyncio.Event()
    ctx = await uctx("u")
    task = start_call(env, "light", "turn_off", LIGHT_A, ctx)
    await channel.entered.wait()

    await env.poll(block=False)  # poll runs while the request is in flight
    assert changes(events, LIGHT_A) == []
    channel.gate.set()
    await task
    await env.hass.async_block_till_done()

    channel.device_value = False
    await env.poll()
    (event,) = changes(events, LIGHT_A)
    assert event.context.id == ctx.id


async def test_state_change_while_request_in_flight_is_published_unattributed(
    uctx, env, events
):
    await start_on(env, events)
    channel = env.channels["light"]
    channel.gate = asyncio.Event()
    ctx = await uctx("u")
    task = start_call(env, "light", "turn_off", LIGHT_A, ctx)
    await channel.entered.wait()

    channel.device_value = False
    await env.poll(block=False)
    # Published immediately, never held back to wait for the response...
    (event,) = changes(events, LIGHT_A)
    assert event.data["new_state"].state == "off"
    # ...but not attributed to a request the server has not accepted yet.
    assert event.context.id != ctx.id

    channel.gate.set()
    await task
    await env.hass.async_block_till_done()
    assert entity_of(env, LIGHT_A)._pending_commands == []

    events.clear()
    channel.device_value = True
    await env.poll()
    assert changes(events, LIGHT_A)[0].context.id != ctx.id


async def test_contradictory_observation_during_request_invalidates_it(
    uctx, env, events
):
    await set_dimmer(env, events, 50)
    channel = env.channels["dimmer"]
    channel.gate = asyncio.Event()
    ctx = await uctx("u")
    task = start_call(env, "light", "turn_on", DIMMER, ctx, brightness=255)
    await channel.entered.wait()

    channel.device_value = 20  # moves away from the requested 100%
    await env.poll(block=False)
    assert entity_of(env, DIMMER)._pending_commands == []

    channel.gate.set()
    await task
    await env.hass.async_block_till_done()

    events.clear()
    channel.device_value = 100  # coincidentally the requested value, later
    await env.poll()
    (event,) = changes(events, DIMMER)
    assert event.context.id != ctx.id


async def test_transition_during_request_keeps_command(uctx, env, events):
    await set_dimmer(env, events, 0)
    channel = env.channels["dimmer"]
    channel.gate = asyncio.Event()
    ctx = await uctx("u")
    task = start_call(env, "light", "turn_on", DIMMER, ctx, brightness=255)
    await channel.entered.wait()

    channel.device_value = 40  # ramping toward the target
    await env.poll(block=False)
    assert len(entity_of(env, DIMMER)._pending_commands) == 1

    channel.gate.set()
    await task
    await env.hass.async_block_till_done()
    channel.device_value = 100
    await env.poll()
    assert changes(events, DIMMER)[-1].context.id == ctx.id


async def test_failed_request_with_concurrent_poll(uctx, env, events, caplog):
    await start_on(env, events)
    channel = env.channels["light"]
    channel.gate = asyncio.Event()
    channel.fail_with = EnetCommandError("rejected")
    ctx = await uctx("u")
    task = start_call(env, "light", "turn_off", LIGHT_A, ctx)
    await channel.entered.wait()

    channel.device_value = False  # e.g. a wall switch, while we are failing
    await env.poll(block=False)
    (event,) = changes(events, LIGHT_A)
    assert event.context.id != ctx.id

    channel.gate.set()
    with pytest.raises(EnetCommandError):
        await task
    assert "eNet command failed" in caplog.text
    assert entity_of(env, LIGHT_A)._pending_commands == []


async def test_cancelled_request_is_cleaned_up(uctx, env, events):
    await start_on(env, events)
    channel = env.channels["light"]
    channel.gate = asyncio.Event()
    ctx = await uctx("u")
    task = start_call(env, "light", "turn_off", LIGHT_A, ctx)
    await channel.entered.wait()
    assert len(entity_of(env, LIGHT_A)._pending_commands) == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert entity_of(env, LIGHT_A)._pending_commands == []

    channel.device_value = False
    await env.poll()
    (event,) = changes(events, LIGHT_A)
    assert event.context.id != ctx.id


async def test_concurrent_requests_different_entities_with_gates(uctx, env, events):
    await start_on(env, events)
    env.channels["light2"].device_value = True
    await env.poll()
    events.clear()
    for key in ("light", "light2"):
        env.channels[key].gate = asyncio.Event()
    ca, cb = await uctx("a"), await uctx("b")
    ta = start_call(env, "light", "turn_off", LIGHT_A, ca)
    tb = start_call(env, "light", "turn_off", LIGHT_B, cb)
    await env.channels["light"].entered.wait()
    await env.channels["light2"].entered.wait()
    env.channels["light2"].gate.set()
    await tb
    env.channels["light"].gate.set()
    await ta
    await env.hass.async_block_till_done()

    env.channels["light"].device_value = False
    env.channels["light2"].device_value = False
    await env.poll()
    assert changes(events, LIGHT_A)[0].context.id == ca.id
    assert changes(events, LIGHT_B)[0].context.id == cb.id


class _StubClient:
    def __init__(self, result):
        self.result = result

    async def request(self, *args, **kwargs):
        return self.result


class _Resp:
    status = 500


def _channel(result):
    raw = {
        "channelTypeID": "CT_1F01",
        "no": "1",
        "effectArea": "Area",
        "outputDeviceFunctions": [
            {"uid": "o", "typeID": "FT_INSA.IOO",
             "currentValues": [{"valueTypeID": "VT_SWITCH", "value": False}]}
        ],
        "inputDeviceFunctions": [{"uid": "i", "typeID": "FT_INSA.SOO"}],
    }

    class Dev:
        uid = "dev"
        client = _StubClient(result)

    return Channel(Dev(), raw)


async def test_channel_set_value_http_error_raises():
    channel = _channel(_Resp())
    assert channel.input_function_uid == "i"
    with pytest.raises(EnetCommandError):
        await channel.set_value(100)


async def test_channel_set_value_success():
    await _channel({"ok": True}).set_value(100)


class _FakeResponse:
    status = 200

    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, payload):
        self.payload = payload

    def post(self, url, json=None):
        return _FakeResponse(self.payload)


def _client(payload):
    from custom_components.enet.enet import EnetClient

    client = EnetClient("http://enet.local", "admin", "hunter2-password")
    client._session = _FakeSession(payload)
    client._debug_requests = True
    return client


async def test_debug_logging_never_exposes_secrets(caplog):
    from custom_components.enet.enet import URL_MANAGEMENT, URL_VIZ

    caplog.set_level(logging.DEBUG)
    login = _client({"result": {"sessionToken": "tok-123", "cookie": "ck-456"}})
    await login.simple_login()
    other = _client({"result": {"authToken": "tok-789", "devices": [1]}})
    await other.request(URL_VIZ, "getLocations", {})
    err = _client(
        {"error": {"code": -1, "message": "bad", "data": {"sessionId": "sid-000"}}}
    )
    with pytest.raises(Exception) as exc_info:
        await err.request(URL_MANAGEMENT, "someMethod", {})

    exposed = caplog.text + str(exc_info.value)
    for secret in ("tok-123", "ck-456", "tok-789", "sid-000", "hunter2-password"):
        assert secret not in exposed
    assert "devices" in caplog.text  # useful payload is still logged
