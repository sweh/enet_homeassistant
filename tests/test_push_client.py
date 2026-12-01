"""Tests for the EnetClient event loop (registration, long poll, health).

The client's clock and sleeps are injected and the server is scripted through
queues, so nothing here depends on real time.
"""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import patch

import pytest

from custom_components.enet.enet import (
    STREAM_MAX_AGE,
    AuthError,
    EnetClient,
    EnetIdleTimeout,
    EnetRequestError,
)

PASSWORD = "hunter2-secret"
COOKIE = "SESSIONCOOKIE123"
HANG = object()  # requestEvents never answers


def event(uid, value, name="outputDeviceFunctionCalled", **extra):
    return {
        "sequenceNumber": 1,
        "event": name,
        "eventData": {
            "deviceFunctionUID": uid,
            "values": [{"value": value, "valueTypeID": "VT_X"}],
            **extra,
        },
    }


def batch(*events):
    return {"events": list(events)}


HEARTBEAT = batch()


async def settle(n=100):
    for _ in range(n):
        await asyncio.sleep(0)


class Harness:
    def __init__(self):
        self.client = EnetClient("h", "u", PASSWORD)
        self.client._cookie = COOKIE
        self.now = 1000.0
        self.sleeps = []
        self.requests = []
        self.responses = asyncio.Queue()  # answers of requestEvents
        self.register_hook = None  # called with the uid on each registration
        self.register_errors = {}  # uid -> exception to raise once
        self.client._now = lambda: self.now
        self.client._sleep = self._sleep
        self.client.request = self._request

    async def _sleep(self, seconds):
        self.sleeps.append(seconds)
        await asyncio.sleep(0)

    async def _request(self, url, method, params=None, **kw):
        self.requests.append((method, params))
        if method == "registerEventOutputDeviceFunctionCalled":
            uid = params["deviceFunctionUID"]
            if self.register_hook:
                self.register_hook(uid)
            error = self.register_errors.get(uid)
            if error:
                raise error
            return {}
        assert method == "requestEvents"
        item = await self.responses.get()
        if item is HANG:
            await asyncio.Event().wait()
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item()
        return item

    def registrations(self, uid=None):
        return [
            p["deviceFunctionUID"]
            for m, p in self.requests
            if m == "registerEventOutputDeviceFunctionCalled"
            and (uid is None or p["deviceFunctionUID"] == uid)
        ]

    async def feed(self, *items):
        for item in items:
            self.responses.put_nowait(item)
        await settle()


@pytest.fixture
async def h():
    harness = Harness()
    yield harness
    await harness.client.stop_events()


async def start(h, *uids):
    got = {}
    for uid in uids:
        got[uid] = []
        h.client.async_subscribe(uid, lambda values, uid=uid: got[uid].append(values[0]["value"]))
    h.client.start_events()
    await settle()
    return got


async def test_empty_response_is_a_heartbeat_and_events_are_dispatched(h):
    got = await start(h, "u1")
    assert not h.client.push_active("u1")  # no valid response yet
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1") and got["u1"] == []
    await h.feed(batch(event("u1", True), event("u2", 1), event("u1", 5, "other")))
    assert got["u1"] == [True]  # u2 not subscribed, "other" ignored
    assert h.registrations() == ["u1"]  # registered exactly once


async def test_stream_freshness_is_monotonic_and_recovers(h):
    await start(h, "u1")
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")
    h.now += STREAM_MAX_AGE + 1  # stalled stream: no valid response for too long
    assert not h.client.push_active("u1") and h.client.push_since("u1") is None
    await h.feed(HEARTBEAT)  # the stream delivers again
    assert h.client.push_active("u1")


async def test_invalid_response_is_a_failure_and_recovery_reregisters(h, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.enet.enet")
    await start(h, "u1")
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")
    # Invalid shapes, repeated: one warning per outage, bounded back-off.
    await h.feed({"unexpected": 1}, {"events": None}, "garbage")
    assert not h.client.push_active("u1")
    assert [s for s in h.sleeps if s > 1] == [2, 4, 6]
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "falling back to polling" in warnings[0].message
    # Recovery: push_active really becomes true again, after re-registration.
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")
    assert len(h.registrations("u1")) > 1  # every failure re-registers
    assert any("recovered" in r.message for r in caplog.records if r.levelno == logging.INFO)


async def test_exception_marks_unhealthy_then_recovers(h):
    await start(h, "u1")
    await h.feed(HEARTBEAT)
    await h.feed(RuntimeError("boom"))
    assert not h.client.push_active("u1")
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")


async def test_hung_long_poll_times_out(h):
    h.client._long_poll_timeout = 0.01
    await start(h, "u1")
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")
    h.responses.put_nowait(HANG)
    await asyncio.sleep(0.1)  # the only real-time wait: the bounded long poll
    assert not h.client.push_active("u1")
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")


async def test_relogin_during_registration_discards_it(h):
    bumped = []

    def hook(uid):
        if not bumped:
            bumped.append(uid)
            h.client._login_generation += 1  # simple_login ran meanwhile

    h.register_hook = hook
    await start(h, "u1")
    await h.feed(HEARTBEAT)
    assert len(h.registrations("u1")) == 2  # redone in the new session
    entry = h.client._registered["u1"]
    assert entry[0] == h.client._login_generation
    assert h.client.push_active("u1")


async def test_relogin_during_long_poll_discards_response(h):
    got = await start(h, "u1")
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")

    def relogin():
        h.client._login_generation += 1
        return batch(event("u1", True))

    await h.feed(relogin)
    assert got["u1"] == []  # belongs to an obsolete session
    assert not h.client.push_active("u1")  # old registration is not trusted
    assert len(h.registrations("u1")) == 2  # registered again in the new session
    assert not h.client.push_active("u1")  # ...but needs a valid response first
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")


async def test_registration_failure_of_one_function(h, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.enet.enet")
    h.register_errors["u1"] = RuntimeError("nope")
    await start(h, "u1", "u2")
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u2") and not h.client.push_active("u1")
    await h.feed(HEARTBEAT)  # retried next cycle, still failing
    assert not h.client.push_active("u1")
    warnings = [r for r in caplog.records if "Could not register" in r.message]
    assert [r.levelno for r in warnings] == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    del h.register_errors["u1"]
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")


async def test_subscriptions_changing_during_registration(h):
    got = {}
    unsub = h.client.async_subscribe("u1", lambda v: got.setdefault("u1", v))

    def hook(uid):
        if uid == "u1":
            unsub()  # removed while its registration is in flight
            h.client.async_subscribe("u2", lambda v: got.setdefault("u2", v))

    h.register_hook = hook
    h.client.start_events()
    await settle()
    await h.feed(HEARTBEAT)
    assert not h.client.push_active("u1")  # not recorded after unsubscribe
    assert h.client.push_active("u2")  # picked up in the next cycle


async def test_stop_and_restart(h):
    got = await start(h, "u1")
    await h.feed(HEARTBEAT)
    task = h.client._events_task
    h.client.start_events()
    assert h.client._events_task is task  # idempotent
    await h.client.stop_events()
    assert task.done() and not h.client.push_active("u1")
    h.responses.put_nowait(batch(event("u1", True)))
    await settle()
    assert got["u1"] == []  # a stopped loop dispatches nothing
    h.responses = asyncio.Queue()
    h.client.start_events()
    await settle()
    await h.feed(batch(event("u1", False)))
    assert got["u1"] == [False] and h.client.push_active("u1")


async def test_malformed_event_does_not_block_valid_ones(h, caplog):
    got = await start(h, "u1")
    seen = []

    def failing(values):
        seen.append(values)
        raise ValueError("callback broke")

    h.client.async_subscribe("u1", failing)
    await h.feed(
        batch(
            "not-an-object",
            {"event": "outputDeviceFunctionCalled"},
            {"event": "outputDeviceFunctionCalled", "eventData": {"deviceFunctionUID": "u1", "values": []}},
            {"event": "outputDeviceFunctionCalled", "eventData": {"deviceFunctionUID": 5, "values": [1]}},
            event("u1", 1),
            event("u1", 2),
        )
    )
    assert got["u1"] == [1, 2]
    assert len(seen) == 2  # a failing callback neither stops the others nor the loop
    assert h.client.push_active("u1")


async def test_logs_contain_no_secrets_and_routine_events_are_debug(h, caplog):
    caplog.set_level(logging.DEBUG)
    leaky = f"login failed password={PASSWORD} cookie={COOKIE}"
    h.register_errors["u1"] = RuntimeError(leaky)
    h.client.async_subscribe("u1", lambda v: (_ for _ in ()).throw(ValueError(leaky)))
    h.client.start_events()
    await settle()
    caplog.clear()
    secret_event = event("u1", 1)
    secret_event["eventData"]["values"][0].update(sessionToken="TOKEN-XYZ", cookie=COOKIE)
    await h.feed(HEARTBEAT, batch(secret_event), RuntimeError(leaky), HEARTBEAT)
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (PASSWORD, COOKIE, "TOKEN-XYZ"):
        assert secret not in text
    # Routine events and heartbeats alone never log above DEBUG.
    caplog.clear()
    await h.feed(HEARTBEAT, batch(event("u2", 1)))
    assert [r for r in caplog.records if r.levelno > logging.DEBUG] == []


async def test_simultaneous_auth_errors_log_in_once():
    client = EnetClient("h", "u", "p")
    logins = []

    async def login():
        logins.append(1)
        client._login_generation += 1

    async def do_request(url, method, params, get_raw=False):
        if client._login_generation == 0:
            await asyncio.sleep(0)
            raise AuthError
        return {"ok": method}

    client.simple_login = login
    client._do_request = do_request
    results = await asyncio.gather(
        *(client.request("/x", f"m{i}", None) for i in range(3))
    )
    assert results == [{"ok": "m0"}, {"ok": "m1"}, {"ok": "m2"}]
    assert len(logins) == 1


async def test_recovery_after_stall_moves_push_since_without_reregistration(h):
    await start(h, "u1")
    await h.feed(HEARTBEAT)
    registered_at = h.client.push_since("u1")
    h.now += STREAM_MAX_AGE + 10  # long poll answered late, session unchanged
    await h.feed(HEARTBEAT)
    assert h.registrations() == ["u1"]  # no re-registration happened
    assert h.client.push_since("u1") == h.now > registered_at  # fresh read needed


async def test_partial_login_is_not_an_established_session():
    client = EnetClient("h", "u", "p")
    client._registered["u1"] = (client._login_generation, 1.0)
    client._last_stream_ok = client._now()
    client._stream_generation = client._login_generation
    calls = []

    async def do_request(url, method, params, get_raw=False):
        calls.append(method)
        if method == "setClientRole":
            assert client.push_since("u1") is None  # mid-login: not established
            raise RuntimeError("role failed")
        return {}

    client._do_request = do_request
    with pytest.raises(RuntimeError):
        await client.simple_login()
    assert calls == ["userLogin", "setClientRole"]
    assert not client._login_complete
    assert client.push_since("u1") is None  # old registrations are obsolete
    # The next request after a failed login logs in again instead of trusting it.
    logins = []

    async def login():
        logins.append(1)
        client._login_complete = True

    client.simple_login = login

    async def failing(url, method, params, get_raw=False):
        if not logins:
            raise AuthError
        return {"ok": True}

    client._do_request = failing
    assert await client.request("/x", "m", None) == {"ok": True}
    assert logins == [1]


async def test_idle_timeouts_are_heartbeats_and_keep_everything(h, caplog):
    got = await start(h, "u1")
    await h.feed(HEARTBEAT)
    registered_at = h.client.push_since("u1")
    generation = h.client._login_generation
    h.sleeps.clear()
    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            h.now += 30  # each idle long poll lasts ~30 s
            await h.feed(EnetIdleTimeout())
            assert h.client.push_active("u1")
    assert h.client.push_since("u1") == registered_at  # no recovery resync
    assert h.client._login_generation == generation
    assert h.registrations() == ["u1"]  # registrations untouched
    assert all(s != 2 and s < 5 for s in h.sleeps)  # no error back-off
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    await h.feed(batch(event("u1", True)))  # events still arrive afterwards
    assert got["u1"] == [True]


async def test_idle_timeout_refreshes_stream_health(h):
    await start(h, "u1")
    await h.feed(HEARTBEAT)
    h.now += STREAM_MAX_AGE - 5
    await h.feed(EnetIdleTimeout())
    h.now += STREAM_MAX_AGE - 5  # stale without the refresh by the timeout
    assert h.client.push_active("u1")


async def test_instant_repeated_idle_timeouts_do_not_spin(h):
    await start(h, "u1")
    h.sleeps.clear()
    for _ in range(5):
        await h.feed(EnetIdleTimeout())  # clock does not advance: instant answers
    assert len(h.sleeps) >= 5 and set(h.sleeps) == {1}


async def test_genuine_failures_still_fall_back(h, caplog):
    await start(h, "u1")
    await h.feed(HEARTBEAT)
    for error in (
        EnetRequestError("other json-rpc error"),
        AuthError(),
        asyncio.TimeoutError(),
        ConnectionError("down"),
    ):
        await h.feed(error)
        assert not h.client.push_active("u1")
        await h.feed(HEARTBEAT)  # recovery with re-registration
        assert h.client.push_active("u1")
    assert len(h.registrations("u1")) == 5


class _Resp:
    status = 200

    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return self.payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def _raw_request(method, payload, caplog):
    client = EnetClient("h", "u", "p")

    class Session:
        def post(self, url, json):
            return _Resp(payload)

    async def session():
        return Session()

    client._get_session = session
    with caplog.at_level(logging.DEBUG):
        return await client._do_request("/x", method, None)


async def test_29999_is_idle_only_for_request_events(caplog):
    payload = {"error": {"code": -29999, "message": "Service timeout"}}
    with pytest.raises(EnetIdleTimeout):
        await _raw_request("requestEvents", payload, caplog)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    caplog.clear()
    with pytest.raises(EnetRequestError):
        await _raw_request("getLocations", payload, caplog)
    assert [r for r in caplog.records if r.levelno == logging.WARNING]
    other = {"error": {"code": -1, "message": "boom"}}
    with pytest.raises(EnetRequestError):
        await _raw_request("requestEvents", other, caplog)


async def test_idle_timeout_of_obsolete_session_is_not_healthy(h):
    await start(h, "u1")
    await h.feed(HEARTBEAT)

    def relogin_then_idle():
        h.client._login_generation += 1  # session changed during the long poll
        raise EnetIdleTimeout

    await h.feed(relogin_then_idle)
    assert not h.client.push_active("u1")  # old-session answer proves nothing
    await h.feed(HEARTBEAT)  # registered again in the new session
    assert h.client.push_active("u1") and len(h.registrations("u1")) == 2


async def test_http_error_response_is_a_failure(h):
    await start(h, "u1")
    await h.feed(HEARTBEAT)
    await h.feed(object())  # what _do_request returns for HTTP status >= 400
    assert not h.client.push_active("u1")
    await h.feed(HEARTBEAT)
    assert h.client.push_active("u1")
