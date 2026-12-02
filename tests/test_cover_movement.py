"""Native opening/closing states inferred from push position events."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta

from homeassistant.components.cover import CoverEntityFeature
from homeassistant.helpers.entity_component import async_update_entity
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.enet.cover import (
    MOVEMENT_MAX_DURATION,
    MOVEMENT_QUIET_WINDOW,
    _log_function_types,
)
from tests.test_context_tracking import COVER, call, changes


async def at(env, events, position):
    """Known stationary position (Home Assistant scale), then push mode on."""
    cover = env.channels["cover"]
    cover.device_value = 100 - position  # eNet: 0 = open
    await env.poll()
    env.client.push_on = True
    events.clear()
    cover.reads = 0


async def push(env, position, block=True):
    env.channels["cover"].device_value = 100 - position  # the device's reality
    env.client.emit("out-c1", 100 - position)
    if block:
        await env.hass.async_block_till_done()
    else:
        await asyncio.sleep(0)


async def advance(env, seconds, block=True):
    env.freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(env.hass, dt_util.utcnow())
    if block:
        await env.hass.async_block_till_done()
    else:  # a read is held in flight: only let the loop run
        for _ in range(20):
            await asyncio.sleep(0)


def summary(events):
    return [
        (
            e.data["new_state"].state,
            e.data["new_state"].attributes.get("current_position"),
            e.context.user_id,
        )
        for e in changes(events, COVER)
    ]


def state(env):
    return env.hass.states.get(COVER).state


async def test_opening_from_intermediate_position(env, events):
    await at(env, events, 20)
    for position in (40, 60, 80):
        await push(env, position)
        assert state(env) == "opening"
    await push(env, 100)
    assert state(env) == "open"
    assert [s[:2] for s in summary(events)] == [
        ("opening", 40),
        ("opening", 60),
        ("opening", 80),
        ("open", 100),
    ]
    assert env.channels["cover"].reads == 0


async def test_closing_from_fully_open(env, events):
    await at(env, events, 100)
    await push(env, 80)
    assert state(env) == "closing"
    await push(env, 50)
    await push(env, 0)
    assert state(env) == "closed"


async def test_opening_from_fully_closed(env, events):
    await at(env, events, 0)
    assert state(env) == "closed"
    await push(env, 20)
    assert state(env) == "opening"


async def test_closing_to_partial_position_between_open_states(env, events):
    await at(env, events, 80)
    await push(env, 60)
    assert state(env) == "closing"
    await advance(env, MOVEMENT_QUIET_WINDOW + 1)
    assert state(env) == "open"
    assert env.hass.states.get(COVER).attributes["current_position"] == 60


async def test_wall_switch_movement_is_unattributed(env, events):
    await at(env, events, 90)
    for position in (70, 49, 29, 9, 0):
        await push(env, position)
    states = summary(events)
    assert [s[0] for s in states] == ["closing"] * 4 + ["closed"]
    assert all(user is None for _, _, user in states)
    assert len({e.context.id for e in changes(events, COVER)}) == 5  # all fresh


async def test_poll_never_starts_a_movement(env, events):
    await at(env, events, 20)
    env.channels["cover"].device_value = 60  # poll shows 40
    env.client.push_on = False
    await env.poll()
    assert env.hass.states.get(COVER).attributes["current_position"] == 40
    assert state(env) == "open"


async def test_command_alone_does_not_start_movement(uctx, env, events):
    await at(env, events, 20)
    await call(env.hass, "cover", "open_cover", COVER, await uctx("u"))
    assert state(env) == "open"
    assert changes(events, COVER) == []
    await advance(env, 3 * MOVEMENT_QUIET_WINDOW)
    assert state(env) == "open"


async def test_home_assistant_command_is_attributed(uctx, env, events):
    await at(env, events, 20)
    ctx = await uctx("user-1")
    await call(env.hass, "cover", "open_cover", COVER, ctx)
    for position in (40, 60, 80, 100):
        await advance(env, 4.3)
        await push(env, position)
    states = summary(events)
    assert [s[0] for s in states] == ["opening"] * 3 + ["open"]
    assert {user for _, _, user in states} == {ctx.user_id}
    assert changes(events, COVER)[0].context.id == ctx.id
    assert changes(events, COVER)[-1].context.id == ctx.id


async def test_partial_target_ends_movement_at_target(uctx, env, events):
    await at(env, events, 20)
    ctx = await uctx("user-1")
    await call(env.hass, "cover", "set_cover_position", COVER, ctx, position=60)
    await push(env, 40)
    await push(env, 60)
    assert state(env) == "open"
    assert summary(events) == [
        ("opening", 40, ctx.user_id),
        ("open", 60, ctx.user_id),
    ]
    env.channels["cover"].reads = 0
    await advance(env, 3 * MOVEMENT_QUIET_WINDOW)
    assert env.channels["cover"].reads == 0  # nothing left to confirm
    assert len(changes(events, COVER)) == 2


async def test_duplicate_values_do_not_rearm_or_write(env, events):
    await at(env, events, 20)
    env.channels["cover"].device_value = 60  # the confirming read: still 40
    await push(env, 40)
    await advance(env, 6)
    await push(env, 40)
    await push(env, 40)
    assert len(changes(events, COVER)) == 1  # no extra writes
    await advance(env, 6)  # 12 s after the last real progress
    assert env.channels["cover"].reads == 1
    assert state(env) == "open"


async def test_direction_reversal(uctx, env, events):
    await at(env, events, 20)
    ctx = await uctx("user-1")
    await call(env.hass, "cover", "open_cover", COVER, ctx)
    await push(env, 40)
    assert state(env) == "opening"
    await push(env, 30)  # reversed by a wall switch
    assert state(env) == "closing"
    reversal = changes(events, COVER)[-1]
    assert reversal.context.user_id is None
    await push(env, 0)
    assert state(env) == "closed"
    assert changes(events, COVER)[-1].context.user_id is None


async def test_new_command_invalidates_attribution(uctx, env, events):
    await at(env, events, 20)
    first, second = await uctx("user-1"), await uctx("user-2")
    await call(env.hass, "cover", "open_cover", COVER, first)
    await push(env, 40)
    assert changes(events, COVER)[-1].context.user_id == first.user_id
    # A contradicting command is dropped by the tracker at the next step, but
    # it already made the cause of the running movement doubtful.
    await call(env.hass, "cover", "close_cover", COVER, second)
    await push(env, 60)
    assert changes(events, COVER)[-1].context.user_id is None


async def test_command_during_external_movement_is_not_blamed(uctx, env, events):
    await at(env, events, 20)
    await push(env, 40)  # wall switch
    await call(env.hass, "cover", "open_cover", COVER, await uctx("user-1"))
    await push(env, 60)
    assert all(user is None for _, _, user in summary(events))


async def test_quiet_window_confirming_read_ends_movement(uctx, env, events):
    await at(env, events, 20)
    ctx = await uctx("user-1")
    await call(env.hass, "cover", "set_cover_position", COVER, ctx, position=90)
    env.channels["cover"].device_value = 40  # the cover stopped at 60
    await push(env, 40)
    await push(env, 60)
    env.channels["cover"].reads = 0
    await advance(env, MOVEMENT_QUIET_WINDOW - 1)
    assert state(env) == "opening"
    assert env.channels["cover"].reads == 0
    await advance(env, 2)
    assert env.channels["cover"].reads == 1
    assert state(env) == "open"
    end = changes(events, COVER)[-1]
    assert end.context.user_id is None  # timer based, never the command's
    # The unconfirmed command is forgotten: a later movement is not blamed.
    await push(env, 70)
    await push(env, 80)
    assert changes(events, COVER)[-1].context.user_id is None


async def test_confirming_read_with_further_movement_keeps_moving(env, events):
    await at(env, events, 20)
    cover = env.channels["cover"]
    await push(env, 40)
    cover.device_value = 100 - 60  # still travelling
    await advance(env, MOVEMENT_QUIET_WINDOW + 1)
    assert cover.reads == 1
    assert state(env) == "opening"
    assert env.hass.states.get(COVER).attributes["current_position"] == 60
    await advance(env, MOVEMENT_QUIET_WINDOW + 1)  # now it really stopped
    assert cover.reads == 2
    assert state(env) == "open"


async def test_push_during_confirming_read_wins(env, events):
    await at(env, events, 20)
    cover = env.channels["cover"]
    await push(env, 40)
    cover.read_gate = gate = asyncio.Event()
    cover.read_entered.clear()
    await advance(env, MOVEMENT_QUIET_WINDOW + 1, block=False)
    await asyncio.wait_for(cover.read_entered.wait(), 5)  # captured: 40
    await push(env, 60, block=False)
    cover.read_gate = None
    gate.set()
    await env.hass.async_block_till_done()
    assert env.hass.states.get(COVER).attributes["current_position"] == 60
    assert state(env) == "opening"


async def test_reversal_during_confirming_read_discards_result(env, events):
    await at(env, events, 20)
    cover = env.channels["cover"]
    await push(env, 40)
    cover.read_gate = gate = asyncio.Event()
    cover.read_entered.clear()
    await advance(env, MOVEMENT_QUIET_WINDOW + 1, block=False)
    await asyncio.wait_for(cover.read_entered.wait(), 5)
    await push(env, 30)
    cover.read_gate = None
    gate.set()
    await env.hass.async_block_till_done()
    assert state(env) == "closing"
    assert env.hass.states.get(COVER).attributes["current_position"] == 30


async def test_stale_timers_do_nothing_after_the_movement_ended(env, events):
    await at(env, events, 20)
    await push(env, 40)
    await push(env, 100)
    assert state(env) == "open"
    count = len(changes(events, COVER))
    await advance(env, MOVEMENT_MAX_DURATION + 10)
    assert env.channels["cover"].reads == 0
    assert len(changes(events, COVER)) == count


async def test_absolute_movement_timeout(env, events):
    await at(env, events, 5)
    position = 5
    elapsed = 0.0
    while elapsed + 4 < MOVEMENT_MAX_DURATION:
        await advance(env, 4)
        elapsed += 4
        position += 1
        await push(env, position)
        assert state(env) == "opening"
    # The cap counts from the first step (after 4 s), not from the last one.
    await advance(env, MOVEMENT_MAX_DURATION - (elapsed - 4) + 1)
    assert state(env) == "open"
    assert env.channels["cover"].reads == 0  # no confirming read for the cap
    assert env.hass.states.get(COVER).attributes["current_position"] == position


async def test_confirming_read_failure_clears_movement(env, events):
    await at(env, events, 20)
    cover = env.channels["cover"]
    await push(env, 40)
    cover.read_error = RuntimeError("down")
    await advance(env, MOVEMENT_QUIET_WINDOW + 1)
    assert state(env) == "open"
    assert env.hass.states.get(COVER).attributes["current_position"] == 40  # kept


async def test_unusable_confirming_read_clears_movement(env, events):
    await at(env, events, 20)
    await push(env, 40)
    env.channels["cover"].device_value = "garbage"
    await advance(env, MOVEMENT_QUIET_WINDOW + 1)
    assert state(env) == "open"
    assert env.hass.states.get(COVER).attributes["current_position"] == 40


async def test_session_change_during_confirming_read_rejects_the_answer(
    uctx, env, events
):
    await at(env, events, 20)
    cover = env.channels["cover"]
    ctx = await uctx("user-1")
    await call(env.hass, "cover", "set_cover_position", COVER, ctx, position=60)
    await push(env, 40)
    cover.device_value = 100 - 60  # the answer would match the command's target
    cover.read_gate = gate = asyncio.Event()
    cover.read_entered.clear()
    await advance(env, MOVEMENT_QUIET_WINDOW + 1, block=False)
    await asyncio.wait_for(cover.read_entered.wait(), 5)
    env.client.push_since_ts = time.monotonic() + 1  # the stream was re-registered meanwhile
    cover.read_gate = None
    gate.set()
    await env.hass.async_block_till_done()
    attrs = env.hass.states.get(COVER).attributes
    assert attrs["current_position"] == 40  # nothing of the answer was used
    assert state(env) == "open"  # events may have been missed: no guessing
    assert summary(events)[-1] == ("open", 40, None)  # no command matched
    # No freshness was recorded either: the next poll really reads.
    cover.reads = 0
    await async_update_entity(env.hass, COVER)
    assert cover.reads == 1
    assert env.hass.states.get(COVER).attributes["current_position"] == 60


async def test_stream_loss_clears_movement_at_once(uctx, env, events):
    await at(env, events, 20)
    await call(env.hass, "cover", "open_cover", COVER, await uctx("user-1"))
    await push(env, 40)
    assert state(env) == "opening"
    count = len(changes(events, COVER))
    env.client.lose_stream()  # failure, re-login or recovery
    await env.hass.async_block_till_done()
    assert state(env) == "open"
    assert len(changes(events, COVER)) == count + 1
    assert changes(events, COVER)[-1].context.user_id is None
    assert env.channels["cover"].reads == 1  # only the service call's read
    env.client.lose_stream()  # nothing to clear any more
    await env.hass.async_block_till_done()
    assert len(changes(events, COVER)) == count + 1
    await advance(env, 3 * MOVEMENT_QUIET_WINDOW)
    assert env.channels["cover"].reads == 1  # timers are gone
    # The forgotten command cannot be blamed for what happens next.
    await push(env, 60)
    await push(env, 80)
    assert changes(events, COVER)[-1].context.user_id is None


async def test_failed_confirming_read_ignored_after_newer_push(env, events):
    await at(env, events, 20)
    cover = env.channels["cover"]
    await push(env, 40)
    cover.read_gate = gate = asyncio.Event()
    cover.read_error = RuntimeError("down")
    cover.read_entered.clear()
    await advance(env, MOVEMENT_QUIET_WINDOW + 1, block=False)
    await asyncio.wait_for(cover.read_entered.wait(), 5)
    await push(env, 60, block=False)  # newer than the read
    cover.read_gate = None
    gate.set()
    await env.hass.async_block_till_done()
    assert state(env) == "opening"  # the failure said nothing about the cover


async def test_in_flight_command_cannot_claim_a_later_movement(uctx, env, events):
    await at(env, events, 20)
    cover = env.channels["cover"]
    ctx = await uctx("user-1")
    cover.gate = gate = asyncio.Event()
    task = asyncio.create_task(
        call(env.hass, "cover", "open_cover", COVER, ctx)
    )
    await asyncio.wait_for(cover.entered.wait(), 5)  # request still in flight
    await push(env, 40, block=False)  # something (the wall switch) moves it
    await push(env, 50, block=False)
    await advance(env, MOVEMENT_QUIET_WINDOW + 1, block=False)
    for _ in range(20):
        await asyncio.sleep(0)
    assert state(env) == "open"  # the inferred movement ended
    cover.gate = None
    gate.set()  # the server now accepts the old request
    await task
    await push(env, 60)
    await push(env, 70)
    assert all(user is None for _, _, user in summary(events))


async def test_expired_command_invalidates_attribution(uctx, env, events):
    await at(env, events, 10)
    ctx = await uctx("user-1")
    await call(env.hass, "cover", "set_cover_position", COVER, ctx, position=90)
    await advance(env, 60)
    position = 10
    users = []
    for _ in range(5):  # one step every 9 s: the command expires on the way
        position += 10
        await push(env, position)
        users.append(changes(events, COVER)[-1].context.user_id)
        await advance(env, 9)
    assert users[0] == ctx.user_id  # attributed while the command was alive
    assert users[-1] is None  # expired: no longer blamed


async def test_stale_stream_poll_does_not_interrupt_movement(env, events):
    await at(env, events, 20)
    await push(env, 40)
    env.channels["cover"].device_value = 60  # poll agrees: 40
    env.client.push_on = False  # stream stale: the regular poll reads
    await async_update_entity(env.hass, COVER)
    assert env.channels["cover"].reads == 1
    assert state(env) == "opening"


async def test_entity_removal_cancels_everything(env, events):
    await at(env, events, 20)
    await push(env, 40)
    assert await env.hass.config_entries.async_unload(env.entry.entry_id)
    await env.hass.async_block_till_done()
    env.channels["cover"].reads = 0
    await advance(env, MOVEMENT_MAX_DURATION + 10)
    assert env.channels["cover"].reads == 0


async def test_removal_during_confirming_read(env, events):
    await at(env, events, 20)
    cover = env.channels["cover"]
    await push(env, 40)
    cover.read_gate = gate = asyncio.Event()
    cover.read_entered.clear()
    await advance(env, MOVEMENT_QUIET_WINDOW + 1, block=False)
    await asyncio.wait_for(cover.read_entered.wait(), 5)
    assert await env.hass.config_entries.async_unload(env.entry.entry_id)
    gate.set()
    await env.hass.async_block_till_done()


async def test_idle_cover_causes_no_traffic(env, events):
    await at(env, events, 20)
    cover = env.channels["cover"]
    for _ in range(5):
        await env.poll(advance=15)
    await advance(env, 3 * MOVEMENT_QUIET_WINDOW)
    assert cover.reads == 0
    assert changes(events, COVER) == []


async def test_stop_is_not_advertised(env):
    features = env.hass.states.get(COVER).attributes["supported_features"]
    assert not features & CoverEntityFeature.STOP
    assert features & CoverEntityFeature.SET_POSITION


def test_function_discovery_log_has_types_only(caplog):
    class Channel:
        channel_type = "CT_1F03"
        channel = {  # noqa: RUF012
            "outputDeviceFunctions": [
                {
                    "uid": "secret-uid",
                    "typeID": "FT_INBA.CAPBP",
                    "currentValues": [{"valueTypeID": "VT_X", "value": 55}],
                }
            ],
            "inputDeviceFunctions": [{"uid": "secret-uid2", "typeID": "FT_INBA.SAPBP"}],
        }

    caplog.set_level(logging.DEBUG, logger="custom_components.enet")
    _log_function_types(Channel())
    assert "FT_INBA.CAPBP(VT_X)" in caplog.text
    assert "FT_INBA.SAPBP" in caplog.text
    assert "secret" not in caplog.text
    assert "55" not in caplog.text


async def test_cap_cannot_be_bypassed_by_continued_events(env, events):
    await at(env, events, 5)
    position = 5
    for _ in range(30):  # one step every 4 s: 120 s of continuous activity
        await advance(env, 4)
        position += 1
        await push(env, position)
    assert state(env) == "open"  # capped at 90 s, not restarted by the events
    states = [s[0] for s in summary(events)]
    assert states.count("opening") == 23 and states[-1] == "open"
    # A real pause ends the activity; a new movement may start afterwards.
    await advance(env, MOVEMENT_QUIET_WINDOW + 1)
    await push(env, position + 5)
    assert state(env) == "opening"


async def test_cap_cannot_be_bypassed_by_reversals(env, events):
    await at(env, events, 40)
    position = 40
    for step in range(30):
        await advance(env, 4)
        position += 2 if step % 2 == 0 else -1
        await push(env, position)
    assert state(env) == "open"
    assert changes(events, COVER)[-1].data["new_state"].state == "open"
