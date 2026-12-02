"""Native Logbook attribution, using the real Recorder and Logbook components."""
from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import Context
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

LIGHT_A = "light.light_room_a"
COVER = "cover.jalousie_blind"


@pytest.fixture(autouse=True)
def _enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """Overrides conftest: the recorder must be set up before hass."""
    yield


@pytest.fixture
async def logbook_env(hass, env):
    hass.config.components.add("frontend")  # not installed; logbook only needs it present
    assert await async_setup_component(hass, "logbook", {})
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "alias": "Night off",
                "id": "night_off",
                "trigger": {"platform": "event", "event_type": "enet_test_trigger"},
                "action": {
                    "service": "light.turn_off",
                    "target": {"entity_id": LIGHT_A},
                },
            }
        },
    )
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "lights_out": {
                    "alias": "Lights out",
                    "sequence": [
                        {"service": "light.turn_off", "target": {"entity_id": LIGHT_A}}
                    ],
                }
            }
        },
    )
    await hass.async_block_till_done()
    # Light on, known to the recorder.
    env.channels["light"].device_value = True
    await env.poll()
    return env


async def logbook_entries(hass, hass_ws_client, entity_id=LIGHT_A):
    await async_wait_recording_done(hass)
    client = await hass_ws_client(hass)
    await client.send_json(
        {
            "id": 1,
            "type": "logbook/get_events",
            "start_time": (dt_util.utcnow() - timedelta(days=1)).isoformat(),
            "end_time": (dt_util.utcnow() + timedelta(days=1)).isoformat(),
            "entity_ids": [entity_id],
        }
    )
    response = await client.receive_json()
    assert response["success"], response
    return response["result"]


def off_entries(entries):
    return [e for e in entries if e["state"] == "off"]


async def test_manual_service_call_resolves_to_user(
    logbook_env, hass, hass_ws_client, uctx
):
    user_ctx = await uctx("Alice")
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": LIGHT_A}, blocking=True, context=user_ctx
    )
    logbook_env.channels["light"].device_value = False
    await logbook_env.poll()  # confirmed later by polling, after the context expired

    (entry,) = off_entries(await logbook_entries(hass, hass_ws_client))
    assert entry["context_user_id"] == user_ctx.user_id
    assert entry["context_event_type"] == "call_service"
    assert (entry["context_domain"], entry["context_service"]) == ("light", "turn_off")


async def test_automation_run_resolves_to_automation(
    logbook_env, hass, hass_ws_client, uctx
):
    user_ctx = await uctx("Alice")
    hass.bus.async_fire("enet_test_trigger", context=user_ctx)
    await hass.async_block_till_done()
    logbook_env.channels["light"].device_value = False
    await logbook_env.poll()

    (entry,) = off_entries(await logbook_entries(hass, hass_ws_client))
    assert entry["context_event_type"] == "automation_triggered"
    assert entry["context_entity_id"] == "automation.night_off"
    assert entry["context_name"] == "Night off"


async def test_script_run_keeps_causal_chain(
    logbook_env, hass, hass_ws_client, uctx
):
    user_ctx = await uctx("Alice")
    await hass.services.async_call(
        "script", "lights_out", {}, blocking=True, context=user_ctx
    )
    logbook_env.channels["light"].device_value = False
    await logbook_env.poll()

    (entry,) = off_entries(await logbook_entries(hass, hass_ws_client))
    # The user's call of the script is the resolved cause of the light change.
    assert entry["context_user_id"] == user_ctx.user_id
    assert (entry["context_domain"], entry["context_service"]) == (
        "script",
        "lights_out",
    )


async def test_external_change_has_no_cause_and_no_duplicates(
    logbook_env, hass, hass_ws_client, uctx
):
    user_ctx = await uctx("Alice")
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": LIGHT_A}, blocking=True, context=user_ctx
    )
    channel = logbook_env.channels["light"]
    channel.device_value = False
    await logbook_env.poll()
    channel.device_value = True  # wall switch
    await logbook_env.poll()
    await logbook_env.poll()  # repeated polling adds nothing
    await logbook_env.poll()

    entries = await logbook_entries(hass, hass_ws_client)
    assert [e["state"] for e in entries] == ["on", "off", "on"]
    assert entries[1]["context_user_id"] == user_ctx.user_id
    assert not any(key.startswith("context_") for key in entries[2])


async def test_push_event_resolves_to_user(logbook_env, hass, hass_ws_client, uctx):
    logbook_env.client.push_on = True
    user_ctx = await uctx("Alice")
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": LIGHT_A}, blocking=True, context=user_ctx
    )
    logbook_env.client.emit("out-l1", False)  # reported by the event stream
    await hass.async_block_till_done()

    (entry,) = off_entries(await logbook_entries(hass, hass_ws_client))
    assert entry["context_user_id"] == user_ctx.user_id


async def test_polling_fallback_without_event_resolves_to_user(
    logbook_env, hass, hass_ws_client, uctx
):
    logbook_env.client.push_on = True  # healthy stream that never reports this change
    user_ctx = await uctx("Alice")
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": LIGHT_A}, blocking=True, context=user_ctx
    )
    logbook_env.channels["light"].device_value = False
    await logbook_env.poll()  # the pending command keeps polling alive

    (entry,) = off_entries(await logbook_entries(hass, hass_ws_client))
    assert entry["context_user_id"] == user_ctx.user_id


async def test_external_push_event_stays_unattributed(
    logbook_env, hass, hass_ws_client, uctx
):
    logbook_env.client.push_on = True
    user_ctx = await uctx("Alice")
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": LIGHT_A}, blocking=True, context=user_ctx
    )
    logbook_env.client.emit("out-l1", False)
    logbook_env.client.emit("out-l1", True)  # wall switch afterwards
    await hass.async_block_till_done()

    entries = await logbook_entries(hass, hass_ws_client)
    assert [e["state"] for e in entries] == ["on", "off", "on"]
    assert entries[1]["context_user_id"] == user_ctx.user_id
    assert not any(key.startswith("context_") for key in entries[2])


async def cover_at(env, position):
    env.channels["cover"].device_value = 100 - position
    await env.poll()
    env.client.push_on = True


async def cover_push(env, position):
    env.channels["cover"].device_value = 100 - position
    env.client.emit("out-c1", 100 - position)
    await env.hass.async_block_till_done()


async def test_cover_movement_between_partial_positions_is_logged(
    logbook_env, hass, hass_ws_client, uctx
):
    await cover_at(logbook_env, 55)
    user_ctx = await uctx("Alice")
    await hass.services.async_call(
        "cover",
        "set_cover_position",
        {"entity_id": COVER, "position": 85},
        blocking=True,
        context=user_ctx,
    )
    for position in (70, 85):
        await cover_push(logbook_env, position)

    # Both ends are partial positions: only the movement state reveals it.
    entries = await logbook_entries(hass, hass_ws_client, COVER)
    assert [e["state"] for e in entries] == ["opening", "open"]
    assert all(e["context_user_id"] == user_ctx.user_id for e in entries)


async def test_cover_partial_to_partial_stop_is_logged_without_cause(
    logbook_env, hass, hass_ws_client, uctx
):
    await cover_at(logbook_env, 80)
    await hass.services.async_call(
        "cover",
        "set_cover_position",
        {"entity_id": COVER, "position": 30},
        blocking=True,
        context=await uctx("Alice"),
    )
    await cover_push(logbook_env, 60)
    await cover_push(logbook_env, 45)  # stopped here by a wall switch
    logbook_env.freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()

    entries = await logbook_entries(hass, hass_ws_client, COVER)
    assert [e["state"] for e in entries] == ["closing", "open"]
    assert entries[0]["context_user_id"] is not None
    # Inferred end of movement: never attributed to the earlier command.
    assert not any(key.startswith("context_") for key in entries[1])


async def test_external_cover_movement_stays_unattributed(
    logbook_env, hass, hass_ws_client
):
    await cover_at(logbook_env, 20)
    for position in (40, 60, 100):
        await cover_push(logbook_env, position)

    entries = await logbook_entries(hass, hass_ws_client, COVER)
    assert [e["state"] for e in entries] == ["opening", "open"]
    assert not any(key.startswith("context_") for e in entries for key in e)
