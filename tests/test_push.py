"""Push (event) update tests for the eNet entities."""
from __future__ import annotations

import logging
import time

from custom_components.enet.push import RESYNC_INTERVAL
from tests.test_context_tracking import (
    COVER,
    LIGHT_A,
    DIMMER,
    call,
    changes,
    start_on,
)


async def test_event_updates_state_without_poll(env, events):
    await start_on(env, events)
    env.client.push_on = True
    env.channels["light"].device_value = True  # a poll would not change anything
    env.client.emit("out-l1", False)
    await env.hass.async_block_till_done()
    assert env.hass.states.get(LIGHT_A).state == "off"
    assert len(changes(events, LIGHT_A)) == 1
    assert changes(events, LIGHT_A)[0].context.user_id is None


async def test_event_keeps_command_context(uctx, env, events):
    await start_on(env, events)
    env.client.push_on = True
    ctx = await uctx("user-1")
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    assert env.hass.states.get(LIGHT_A).state == "on"  # no optimistic update
    env.client.emit("out-l1", False)
    await env.hass.async_block_till_done()
    (event,) = changes(events, LIGHT_A)
    assert event.context.id == ctx.id
    assert event.context.user_id == ctx.user_id


async def test_unchanged_event_writes_nothing(env, events):
    await start_on(env, events)
    env.client.push_on = True
    env.client.emit("out-l1", True)
    await env.hass.async_block_till_done()
    assert changes(events, LIGHT_A) == []


async def test_poll_skipped_while_push_current(env, events):
    await start_on(env, events)
    env.client.push_on = True
    env.channels["light"].device_value = False
    await env.poll()
    assert env.hass.states.get(LIGHT_A).state == "on"  # not read


async def test_poll_resumes_when_push_unhealthy(env, events):
    await start_on(env, events)
    env.channels["light"].device_value = False
    await env.poll()  # push_on is False
    assert env.hass.states.get(LIGHT_A).state == "off"


async def test_poll_resyncs_after_interval(env, events):
    await start_on(env, events)
    env.client.push_on = True
    env.channels["light"].device_value = False
    await env.poll(advance=RESYNC_INTERVAL + 1)
    assert env.hass.states.get(LIGHT_A).state == "off"


async def test_cover_and_dimmer_events(env, events):
    env.client.emit("out-c1", 30)
    env.client.emit("out-d1", 50)
    await env.hass.async_block_till_done()
    assert env.hass.states.get(COVER).attributes["current_position"] == 70
    assert env.hass.states.get(DIMMER).state == "on"


async def test_malformed_event_is_ignored(env, events):
    await start_on(env, events)
    for cb in env.client.subs["out-l1"]:
        cb(None)
        cb([])
        cb([{}])
    await env.hass.async_block_till_done()
    assert changes(events, LIGHT_A) == []


async def test_unload_unsubscribes(env):
    assert env.client.subs["out-l1"]
    assert await env.hass.config_entries.async_unload(env.entry.entry_id)
    assert not env.client.subs["out-l1"]


# ---- stale polls, pending commands, validation, lifecycle -----------------

import asyncio
import logging
import math
import time

import pytest

from custom_components.enet.enet import EnetCommandError
from tests.test_context_tracking import LIGHT_B


def user_events(events, entity_id):
    return [(e.data["new_state"].state, e.context.user_id) for e in changes(events, entity_id)]


async def hold_poll(env, channel):
    """Start a poll whose server answer is held until the returned gate opens."""
    gate = channel.read_gate = asyncio.Event()
    channel.read_entered.clear()
    await env.poll(block=False)
    await asyncio.wait_for(channel.read_entered.wait(), 5)
    return gate


async def test_push_during_inflight_poll_discards_stale_poll(env, events):
    await start_on(env, events)
    light = env.channels["light"]
    gate = await hold_poll(env, light)  # the poll captured "on"
    env.client.emit("out-l1", False)  # newer information arrives meanwhile
    assert env.hass.states.get(LIGHT_A).state == "off"
    light.read_gate = None
    gate.set()
    await env.hass.async_block_till_done()
    assert env.hass.states.get(LIGHT_A).state == "off"  # stale "on" not applied
    assert [s for s, _ in user_events(events, LIGHT_A)] == ["off"]  # no flip-flop


async def test_stale_poll_is_not_counted_as_resync(env, events):
    await start_on(env, events)
    light = env.channels["light"]
    env.client.push_on = True
    env.freezer.tick(RESYNC_INTERVAL + 1)  # a full read is due
    gate = await hold_poll(env, light)
    env.client.emit("out-l1", False)
    light.read_gate = None
    gate.set()
    await env.hass.async_block_till_done()
    entity = env.hass.data["light"].get_entity(LIGHT_A)
    light.reads = 0
    await entity.async_update()  # still due: the discarded poll was no resync
    assert light.reads == 1
    await entity.async_update()
    assert light.reads == 1  # now it counts


async def test_stale_poll_after_attributed_push_keeps_context(uctx, env, events):
    await start_on(env, events)
    env.client.push_on = True
    ctx = await uctx("user-1")
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    light = env.channels["light"]
    gate = await hold_poll(env, light)  # pending command forces polling; reads "on"
    env.client.emit("out-l1", False)
    light.read_gate = None
    gate.set()
    await env.hass.async_block_till_done()
    assert user_events(events, LIGHT_A) == [("off", ctx.user_id)]
    light.device_value = False
    await env.poll()
    assert len(changes(events, LIGHT_A)) == 1  # nothing re-published


async def test_cover_stale_poll_is_discarded(env, events):
    cover = env.channels["cover"]
    cover.device_value = 0
    await env.poll()
    events.clear()
    gate = await hold_poll(env, cover)  # captured eNet 0 = fully open
    env.client.emit("out-c1", 100)  # now closed
    cover.read_gate = None
    gate.set()
    await env.hass.async_block_till_done()
    assert env.hass.states.get(COVER).attributes["current_position"] == 0


async def test_failed_poll_does_not_break_later_push(env, events):
    await start_on(env, events)
    light = env.channels["light"]
    light.read_error = RuntimeError("down")
    await env.poll()
    light.read_error = None
    env.client.emit("out-l1", False)
    await env.hass.async_block_till_done()
    assert env.hass.states.get(LIGHT_A).state == "off"


async def test_pending_command_keeps_polling_without_events(uctx, env, events):
    await start_on(env, events)
    light = env.channels["light"]
    env.client.push_on = True
    ctx = await uctx("user-1")
    light.reads = 0
    await env.poll()
    assert light.reads == 0  # push current, nothing pending: no poll

    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    reads_after_command = light.reads
    await env.poll()  # no event arrived, but the command is unconfirmed
    assert light.reads > reads_after_command
    light.device_value = False  # applied by the device; no event ever comes
    await env.poll()
    assert user_events(events, LIGHT_A) == [("off", ctx.user_id)]  # still attributed
    light.reads = 0
    await env.poll()
    assert light.reads == 0  # confirmed: normal push behaviour resumes


async def test_push_confirmation_stops_command_polling(uctx, env, events):
    await start_on(env, events)
    light = env.channels["light"]
    env.client.push_on = True
    ctx = await uctx("user-1")
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    env.client.emit("out-l1", False)
    await env.hass.async_block_till_done()
    assert user_events(events, LIGHT_A) == [("off", ctx.user_id)]
    light.reads = 0
    await env.poll()
    assert light.reads == 0


async def test_expired_command_resumes_push_and_is_not_reused(uctx, env, events, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.enet")
    await start_on(env, events)
    light = env.channels["light"]
    env.client.push_on = True
    ctx = await uctx("user-1")
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    await env.poll(advance=50)  # past the 45 s light timeout; device never changed
    assert "confirmation timed out" in caplog.text
    light.reads = 0
    await env.poll()
    assert light.reads == 0  # expired: back to push
    env.client.emit("out-l1", False)  # a later, external change
    await env.hass.async_block_till_done()
    assert user_events(events, LIGHT_A) == [("off", None)]


async def test_reconnect_requires_fresh_read(env, events):
    await start_on(env, events)
    light = env.channels["light"]
    env.client.push_on = True
    light.reads = 0
    await env.poll()
    assert light.reads == 0
    # Stream outage: the change below is never delivered as an event.
    env.client.push_on = False
    light.device_value = False
    env.freezer.tick(5)
    # Events come back (re-registered now); no five minute wait for the resync.
    env.client.push_on = True
    env.client.push_since_ts = time.monotonic()
    await env.poll()
    assert env.hass.states.get(LIGHT_A).state == "off"
    light.reads = 0
    await env.poll()
    assert light.reads == 0  # once synced, polling is suppressed again


@pytest.mark.parametrize(
    "bad", [None, "on", "50", math.nan, math.inf, -math.inf, -1, 101, [], {}, object()]
)
async def test_invalid_light_events_change_nothing(uctx, env, events, bad):
    await start_on(env, events)
    ctx = await uctx("user-1")
    await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    env.client.emit("out-l1", bad)
    await env.hass.async_block_till_done()
    assert env.hass.states.get(LIGHT_A).state == "on"
    assert changes(events, LIGHT_A) == []
    env.client.emit("out-l1", False)  # the pending command was not consumed
    await env.hass.async_block_till_done()
    assert user_events(events, LIGHT_A) == [("off", ctx.user_id)]


@pytest.mark.parametrize("bad", [None, True, "x", math.nan, math.inf, -1, 101])
async def test_invalid_cover_events_change_nothing(env, events, bad):
    env.client.emit("out-c1", 40)
    await env.hass.async_block_till_done()
    events.clear()
    env.client.emit("out-c1", bad)
    await env.hass.async_block_till_done()
    assert env.hass.states.get(COVER).attributes["current_position"] == 60
    assert changes(events, COVER) == []


async def test_valid_boundaries_are_accepted(env, events):
    for value, state in ((0, "off"), (100, "on"), (0.0, "off"), (True, "on"), (False, "off")):
        env.client.emit("out-l1", value)
        await env.hass.async_block_till_done()
        assert env.hass.states.get(LIGHT_A).state == state
    env.client.emit("out-c1", 0)
    env.client.emit("out-d1", 50)
    await env.hass.async_block_till_done()
    assert env.hass.states.get(COVER).attributes["current_position"] == 100
    env.client.emit("out-c1", 100)
    await env.hass.async_block_till_done()
    assert env.hass.states.get(COVER).attributes["current_position"] == 0


async def test_mixed_valid_and_invalid_events_in_one_batch(env, events):
    await start_on(env, events)
    for value in (None, "junk", False, math.nan, True):  # as one response would
        env.client.emit("out-l1", value)
    await env.hass.async_block_till_done()
    assert env.hass.states.get(LIGHT_A).state == "on"
    assert [s for s, _ in user_events(events, LIGHT_A)] == ["off", "on"]


async def test_push_during_inflight_command_is_unattributed(uctx, env, events):
    await start_on(env, events)
    light = env.channels["light"]
    light.gate = asyncio.Event()
    ctx = await uctx("user-1")
    task = env.hass.async_create_task(
        env.hass.services.async_call(
            "light", "turn_off", {"entity_id": LIGHT_A}, blocking=True, context=ctx
        )
    )
    await asyncio.wait_for(light.entered.wait(), 5)
    env.client.emit("out-l1", False)  # event overtakes the HTTP response
    light.device_value = False
    light.gate.set()
    await task
    await env.hass.async_block_till_done()
    assert user_events(events, LIGHT_A) == [("off", None)]  # conservative


async def test_concurrent_command_push_and_poll_on_different_entities(uctx, env, events):
    await start_on(env, events)
    light, light2 = env.channels["light"], env.channels["light2"]
    light2.device_value = True
    await env.poll()
    events.clear()
    ctx_a, ctx_b = await uctx("a"), await uctx("b")
    await call(env.hass, "light", "turn_off", LIGHT_B, ctx_b)  # accepted
    light.gate = asyncio.Event()
    task = env.hass.async_create_task(
        env.hass.services.async_call(
            "light", "turn_off", {"entity_id": LIGHT_A}, blocking=True, context=ctx_a
        )
    )
    await asyncio.wait_for(light.entered.wait(), 5)  # A's request is open
    env.client.emit("out-l2", False)  # B confirmed meanwhile
    env.client.emit("out-l1", False)  # A's event overtakes its own response
    light.device_value = light2.device_value = False
    light.gate.set()
    await task
    await env.hass.async_block_till_done()
    assert user_events(events, LIGHT_B) == [("off", ctx_b.user_id)]
    assert user_events(events, LIGHT_A) == [("off", None)]  # conservative


async def test_failed_command_then_push_is_unattributed(uctx, env, events):
    await start_on(env, events)
    env.client.push_on = True
    light = env.channels["light"]
    light.fail_with = EnetCommandError("rejected")
    ctx = await uctx("user-1")
    with pytest.raises(EnetCommandError):
        await call(env.hass, "light", "turn_off", LIGHT_A, ctx)
    light.reads = 0
    await env.poll()
    assert light.reads == 0  # failed command left nothing pending
    env.client.emit("out-l1", False)
    await env.hass.async_block_till_done()
    assert user_events(events, LIGHT_A) == [("off", None)]


async def test_event_after_unload_is_ignored(env, events):
    callback = env.client.subs["out-l1"][0]
    assert await env.hass.config_entries.async_unload(env.entry.entry_id)
    await env.hass.async_block_till_done()
    callback([{"value": False}])  # an event dispatched from an old snapshot
    assert env.hass.states.get(LIGHT_A) is None or env.hass.states.get(
        LIGHT_A
    ).state == "unavailable"


async def test_failed_unload_restarts_events(env):
    from unittest.mock import AsyncMock, patch

    started = []
    env.client.start_events = lambda create_task=None: started.append(1)
    with patch.object(
        env.hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)
    ):
        from custom_components.enet import async_unload_entry

        assert not await async_unload_entry(env.hass, env.entry)
    assert started == [1]


async def test_invalid_poll_is_not_a_resync(env, events):
    await start_on(env, events)
    light = env.channels["light"]
    entity = env.hass.data["light"].get_entity(LIGHT_A)
    env.client.push_on = True
    entity._last_read = None
    light.device_value = "garbage"
    await entity.async_update()
    assert entity._last_read is None  # an invalid read is no resync
    light.reads = 0
    light.device_value = False
    await entity.async_update()  # polling was not suppressed
    assert light.reads == 1 and entity._last_read is not None


async def test_stream_recovery_requires_fresh_read(env, events):
    """Heartbeat expiry without re-registration: push_since moves forward."""
    await start_on(env, events)
    light = env.channels["light"]
    entity = env.hass.data["light"].get_entity(LIGHT_A)
    env.client.push_on = True
    await entity.async_update()
    light.reads = 0
    await entity.async_update()
    assert light.reads == 0  # push current
    light.device_value = False  # change during the stalled stream
    env.freezer.tick(120)
    env.client.push_since_ts = time.monotonic()  # stream recovered just now
    await entity.async_update()
    assert light.reads == 1
    assert entity.is_on is False


async def test_invalid_values_are_not_logged(env, events, caplog):
    await start_on(env, events)
    entity = env.hass.data["light"].get_entity(LIGHT_A)
    secret = "token=SECRET-TOKEN-123 password=hunter2"
    with caplog.at_level(logging.DEBUG):
        env.client.emit("out-l1", secret)
        env.client.emit("out-l1", {"cookie": secret})
        env.channels["light"].device_value = secret
        await entity.async_update()
        await env.hass.async_block_till_done()
    assert "SECRET-TOKEN-123" not in caplog.text and "hunter2" not in caplog.text
    assert "str" in caplog.text and LIGHT_A in caplog.text
