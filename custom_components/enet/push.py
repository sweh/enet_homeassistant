"""Push (event) updates for eNet entities.

The eNet server reports changed output device function values through a
long-polling event stream (see EnetClient.run_events). Entities that mix this
in apply those values immediately. Regular Home Assistant polling stays in
place as a safety net: ``async_update`` only talks to the server when

* events are not flowing for this entity (stream stale, registration failed
  or made in an older login session),
* the entity has not read its state since the events were (re)registered, so
  changes missed during an outage are recovered by the next normal poll,
* a command of this entity is still unconfirmed (the command tracker expires
  it after 45 s / 90 s, long before the 5 minute resync), or
* the last real read is older than RESYNC_INTERVAL.

A poll result that was requested before a push event arrived is discarded:
it may describe an older device state than the event. Event semantics
(whether outputDeviceFunctionCalled always reports the confirmed physical
state) have not been verified on real hardware.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.core import callback

_LOGGER = logging.getLogger(__name__)

RESYNC_INTERVAL = 300.0

INVALID = object()  # returned by _parse() for values that must not be used


class EnetPushMixin:
    """Mixin: subscribe to server events for the entity's output functions.

    Entities implement ``_parse(raw)`` (validate and convert, or INVALID) and
    ``_commit(value)`` (store the converted value, run command tracking and
    return True if the published state changed). Poll and push share both.
    """

    _last_read: float | None = None  # start time of the last accepted poll
    _obs_generation = 0  # bumped by every valid push observation
    _push_closed = False
    _invalid_logged = False

    def _push_function_uids(self) -> list[str]:
        uid = getattr(self._channel, "main_function_uid", None)
        return [uid] if uid else []

    def _parse(self, raw: Any) -> Any:
        raise NotImplementedError

    def _commit(self, value: Any) -> bool:
        raise NotImplementedError

    def _push_is_current(self) -> bool:
        """True if events keep this entity current and polling can be skipped."""
        uids = self._push_function_uids()
        if not uids or self._last_read is None:
            return False
        if time.monotonic() - self._last_read > RESYNC_INTERVAL:
            return False
        has_pending = getattr(self, "_enet_has_pending", None)
        if has_pending is not None and has_pending():
            return False  # confirm the command by polling if no event arrives
        for uid in uids:
            since = self._client.push_since(uid)
            if since is None or self._last_read < since:
                return False
        return True

    async def _poll(self, fetch: Callable[[], Awaitable[Any]]) -> None:
        """Poll the server unless push is current; ignore stale results."""
        if self._push_is_current():
            return
        generation = self._obs_generation
        started = time.monotonic()
        raw = await fetch()
        if generation != self._obs_generation:
            # Not counted as a resync either: _last_read stays unchanged.
            _LOGGER.debug(
                "Discarding stale eNet poll result for %s: a push event arrived "
                "during the request",
                self.entity_id,
            )
            return
        if self._parse(raw) is not INVALID:
            self._last_read = started  # only a valid read counts as resync
        self._observe(raw, from_push=False)

    def _observe(self, raw: Any, from_push: bool) -> bool:
        """Validate and apply one observation; True if the state changed.

        No await between here and the state write, so the context chosen by
        the command tracker belongs to exactly this update.
        """
        value = self._parse(raw)
        if value is INVALID:
            self._note_invalid(raw, from_push)
            if from_push:
                return False  # an unusable event never touches the state
            value = None  # an unusable authoritative read means "unknown"
        else:
            self._invalid_logged = False
            if from_push:
                self._obs_generation += 1
        return self._commit(value)

    def _note_invalid(self, raw: Any, from_push: bool) -> None:
        level = logging.DEBUG if self._invalid_logged else logging.WARNING
        self._invalid_logged = True
        _LOGGER.log(
            level,
            "Ignoring invalid %s value of type %s for %s",
            "pushed" if from_push else "polled",
            type(raw).__name__,
            self.entity_id,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._push_closed = False
        self._push_unsubscribe = [
            self._client.async_subscribe(
                uid, lambda values, uid=uid: self._handle_push(uid, values)
            )
            for uid in self._push_function_uids()
        ]

    async def async_will_remove_from_hass(self) -> None:
        self._push_closed = True  # events already queued must not reach us
        for unsubscribe in getattr(self, "_push_unsubscribe", []):
            unsubscribe()
        self._push_unsubscribe = []
        await super().async_will_remove_from_hass()

    @callback
    def _handle_push(self, function_uid: str, values: Any) -> None:
        if self._push_closed:
            return
        try:
            raw = values[0]["value"]
        except (KeyError, IndexError, TypeError):
            _LOGGER.debug("Ignoring eNet event without value for %s", self.entity_id)
            return
        if self._observe(raw, from_push=True):
            self.async_write_ha_state()
