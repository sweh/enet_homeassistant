"""Command/confirmation tracking for controllable eNet entities.

eNet actuators are polled, so a Home Assistant service call usually cannot
observe its own effect immediately. The service call's ``Context`` would
therefore be gone (Home Assistant forgets an entity context after 5 seconds)
by the time a poll confirms the change, and the Logbook shows "No cause was
recorded". This mixin remembers the context per command and re-applies it only
when a polled state change can be matched to that command unambiguously.

Attribution is an inference. The eNet protocol exposes no correlation ID, so
a poll that shows the requested state does not prove the command caused it.
Whenever the evidence is ambiguous the change is published with a fresh,
unattributed ``Context`` instead.
"""
from __future__ import annotations

import asyncio
import enum
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import Context

_LOGGER = logging.getLogger(__name__)

# Default polling intervals come from Home Assistant core (lights 30s,
# covers 15s) and are not set by this integration. Timeouts are expressed
# relative to them and are only evaluated when the tracker runs (on a new
# command, a poll or removal); there is no timer.
LIGHT_COMMAND_TIMEOUT = 45.0
COVER_COMMAND_TIMEOUT = 90.0  # blinds need time to travel
MAX_PENDING_COMMANDS = 10


class CommandState(enum.Enum):
    """Lifecycle of a pending command (failed/cancelled ones are removed)."""

    IN_FLIGHT = "in_flight"  # request sent, server has not answered yet
    ACCEPTED = "accepted"  # server accepted the request, awaiting confirmation


@dataclass
class Observation:
    """What a poll (or the entity before it) knows about the device state."""

    key: Any  # compared to detect a change of the published state
    label: str  # human readable, logging only
    raw: Any  # value handed to the command matchers


class Outcome(enum.Enum):
    """How an observation relates to the pending commands."""

    UNCHANGED = "unchanged"
    CONFIRMED = "confirmed"  # one command attributed, its target was reached
    MATCHED_UNATTRIBUTED = "matched_unattributed"  # target reached, cause unclear
    PROGRESS = "progress"  # on the way to at least one pending target
    UNSOLICITED = "unsolicited"  # no pending command explains the change


@dataclass
class HandledObservation:
    """Result of ``_enet_handle_observation``."""

    outcome: Outcome
    command: PendingCommand | None = None  # CONFIRMED: the attributed command
    # PROGRESS: commands that stay pending because the change is on the way
    # to their target.
    candidates: list[PendingCommand] = field(default_factory=list)


@dataclass(eq=False)
class PendingCommand:
    """A command sent to the eNet server that is not yet confirmed."""

    action: str
    previous_state: str
    requested_state: str
    matches: Callable[[Any], bool]
    in_progress: Callable[[Any, Any], bool]
    context: Context | None
    created: float
    state: CommandState = CommandState.IN_FLIGHT
    # The device already reported the requested state and nothing else was
    # in flight when the command was issued: it may be a no-op.
    noop_candidate: bool = False
    # Issued while the entity already observed a movement: that movement
    # cannot have been caused by this command.
    moving_at_issue: bool = False


def moving_toward(target: Any) -> Callable[[Any, Any], bool]:
    """Return a check for "observed lies strictly between previous and target"."""

    def check(previous: Any, observed: Any) -> bool:
        try:
            low, high = sorted((previous, target))
            return low < observed < high
        except TypeError:
            return False

    return check


def never_in_progress(previous: Any, observed: Any) -> bool:
    """Binary devices have no meaningful intermediate state."""
    return False


def context_fields(context: Context | None) -> str:
    """Format the identifying parts of a context for log messages."""
    if context is None:
        return "context_id=None user_id=None parent_id=None"
    return (
        f"context_id={context.id} user_id={context.user_id} "
        f"parent_id={context.parent_id}"
    )


class EnetCommandTrackingMixin:
    """Mixin for entities that send commands and learn the result by polling.

    Subclasses provide ``_channel``, ``_enet_snapshot`` and call
    ``_enet_send_command`` for outgoing commands and
    ``_enet_handle_observation`` from ``async_update``.
    """

    _enet_command_timeout: float = LIGHT_COMMAND_TIMEOUT

    @staticmethod
    def _clock() -> float:
        return time.monotonic()

    def _enet_snapshot(self) -> Observation | None:
        """Current published state of the entity, or None if unknown."""
        raise NotImplementedError

    def _enet_movement_active(self) -> bool:
        """True while the entity observes a movement (covers override this)."""
        return False

    def _enet_command_issued(self, command: PendingCommand) -> None:
        """Hook called synchronously for every new command."""

    @property
    def _pending_commands(self) -> list[PendingCommand]:
        pending = self.__dict__.get("_enet_pending")
        if pending is None:
            pending = self.__dict__["_enet_pending"] = []
        return pending

    def _log_name(self) -> str:
        return f"entity={self.entity_id} name={self.name!r}"

    async def _enet_send_command(
        self,
        action: str,
        requested_state: str,
        value: Any,
        matches: Callable[[Any], bool],
        in_progress: Callable[[Any, Any], bool] = never_in_progress,
    ) -> None:
        """Send a command; track it until a poll confirms or contradicts it."""
        # Captured synchronously: another service call may replace
        # self._context while we await the network.
        context = self._context
        now = self._clock()
        self._expire(now)
        pending = self._pending_commands
        snapshot = self._enet_snapshot()
        command = PendingCommand(
            action=action,
            previous_state=snapshot.label if snapshot else "unknown",
            requested_state=requested_state,
            matches=matches,
            in_progress=in_progress,
            context=context,
            created=now,
            noop_candidate=bool(snapshot) and not pending and matches(snapshot.raw),
            moving_at_issue=self._enet_movement_active(),
        )
        pending.append(command)
        self._enet_command_issued(command)
        while len(pending) > MAX_PENDING_COMMANDS:
            dropped = pending.pop(0)
            _LOGGER.warning(
                "Too many pending eNet commands, discarding oldest: %s "
                "action=%s requested_state=%s %s",
                self._log_name(),
                dropped.action,
                dropped.requested_state,
                context_fields(dropped.context),
            )

        _LOGGER.info(
            "Outgoing eNet command: %s action=%s previous_state=%s "
            "requested_state=%s device_function_uid=%s %s",
            self._log_name(),
            action,
            command.previous_state,
            requested_state,
            getattr(self._channel, "input_function_uid", None),
            context_fields(context),
        )
        try:
            # Registered (as IN_FLIGHT) before the await so a poll that runs
            # meanwhile knows about it, but it cannot be attributed until the
            # server has accepted the request.
            await self._channel.set_value(value)
        except asyncio.CancelledError:
            self._discard(command)
            _LOGGER.info(
                "eNet command cancelled: %s action=%s requested_state=%s %s",
                self._log_name(),
                action,
                requested_state,
                context_fields(context),
            )
            raise
        except Exception as err:
            self._discard(command)
            _LOGGER.warning(
                "eNet command failed: %s action=%s requested_state=%s %s "
                "error=%s: %s",
                self._log_name(),
                action,
                requested_state,
                context_fields(context),
                type(err).__name__,
                err,
            )
            raise
        if command in pending:
            command.state = CommandState.ACCEPTED
        else:
            _LOGGER.debug(
                "eNet command was settled before the server accepted it: %s "
                "action=%s",
                self._log_name(),
                action,
            )

    def _enet_has_pending(self) -> bool:
        """True while a command is unconfirmed (expiring stale ones first)."""
        self._expire(self._clock())
        return bool(self._pending_commands)

    def _discard(self, command: PendingCommand) -> None:
        if command in self._pending_commands:
            self._pending_commands.remove(command)

    def _expire(self, now: float) -> None:
        pending = self._pending_commands
        timeout = self._enet_command_timeout
        for command in [c for c in pending if now - c.created > timeout]:
            pending.remove(command)
            _LOGGER.warning(
                "eNet command confirmation timed out: %s requested_state=%s %s",
                self._log_name(),
                command.requested_state,
                context_fields(command.context),
            )

    def _enet_drop_commands_until(self, moment: float) -> None:
        """Forget unconfirmed commands issued at or before ``moment``.

        Used when an observed movement ended without confirming them, so
        their context cannot leak into a later, unrelated movement. Commands
        still in flight are dropped too: when their request finishes they
        find themselves settled and are never attributable.
        """
        pending = self._pending_commands
        for command in [c for c in pending if c.created <= moment]:
            pending.remove(command)
            _LOGGER.debug(
                "Discarding eNet command not confirmed by the ended movement: "
                "%s action=%s requested_state=%s %s",
                self._log_name(),
                command.action,
                command.requested_state,
                context_fields(command.context),
            )

    def _enet_handle_observation(
        self, previous: Observation | None, new: Observation
    ) -> HandledObservation:
        """Correlate a polled state with pending commands.

        Must be called from ``async_update`` with no ``await`` between this
        call and return: Home Assistant writes the state right after
        ``async_update`` returns, and the context set here must still be the
        entity's context for that write.
        """
        now = self._clock()
        self._expire(now)
        pending = self._pending_commands

        if previous is None or previous.key == new.key:
            self._handle_unchanged(new)
            return HandledObservation(Outcome.UNCHANGED)

        matched = [c for c in pending if c.matches(new.raw)]
        if not matched:
            return self._handle_unmatched(previous, new)

        newest = max(pending.index(c) for c in matched)
        superseded = [c for c in pending[:newest] if c not in matched]
        del pending[: newest + 1]  # matched and older commands are settled
        for command in superseded:
            _LOGGER.debug(
                "eNet command superseded: %s action=%s requested_state=%s %s",
                self._log_name(),
                command.action,
                command.requested_state,
                context_fields(command.context),
            )

        contexts = {c.context.id if c.context else None for c in matched}
        if any(c.state is CommandState.IN_FLIGHT for c in matched):
            self._publish_unattributed(
                "Unattributed eNet state change (command request still in "
                "flight)", previous, new, matched
            )
            return HandledObservation(Outcome.MATCHED_UNATTRIBUTED)
        elif len(contexts) > 1 or None in contexts:
            self._publish_unattributed(
                "Ambiguous eNet state change, several commands match"
                if len(contexts) > 1
                else "Unattributed eNet state change (command had no context)",
                previous,
                new,
                matched,
            )
            return HandledObservation(Outcome.MATCHED_UNATTRIBUTED)
        else:
            command = matched[-1]
            self.async_set_context(command.context)
            _LOGGER.info(
                "Confirmed eNet state change: %s previous_state=%s "
                "new_state=%s %s confirmation_delay_ms=%d",
                self._log_name(),
                previous.label,
                new.label,
                context_fields(command.context),
                (now - command.created) * 1000,
            )
            return HandledObservation(Outcome.CONFIRMED, command)

    def _handle_unchanged(self, new: Observation) -> None:
        pending = self._pending_commands
        # An unchanged state only settles commands that were already
        # satisfied when issued. Anything else may still be in flight on a
        # lagging device, so it stays pending until confirmed or expired.
        for command in pending:
            if command.noop_candidate and command.matches(new.raw):
                pending.remove(command)
                _LOGGER.debug(
                    "eNet command already reflected, no state change: %s "
                    "state=%s %s",
                    self._log_name(),
                    new.label,
                    context_fields(command.context),
                )
                return
        _LOGGER.debug("eNet state unchanged: %s state=%s", self._log_name(), new.label)

    def _handle_unmatched(
        self, previous: Observation, new: Observation
    ) -> HandledObservation:
        pending = self._pending_commands
        # Replace any context still "recent" from an earlier service call so
        # this change cannot inherit it.
        self.async_set_context(Context())
        progressing: list[PendingCommand] = []
        for command in list(pending):
            # In-flight commands are judged like accepted ones: a contradicted
            # request must not become attributable once the server accepts it.
            if command.in_progress(previous.raw, new.raw):
                progressing.append(command)
            else:
                # Contradicted: keeping it could attribute a later change.
                pending.remove(command)
                _LOGGER.debug(
                    "Discarding contradicted eNet command: %s action=%s "
                    "requested_state=%s %s",
                    self._log_name(),
                    command.action,
                    command.requested_state,
                    context_fields(command.context),
                )
        if progressing:
            _LOGGER.info(
                "eNet state change on the way to a requested state: %s "
                "previous_state=%s new_state=%s origin=unattributed",
                self._log_name(),
                previous.label,
                new.label,
            )
            return HandledObservation(Outcome.PROGRESS, candidates=progressing)
        _LOGGER.info(
            "Unsolicited eNet state change: %s previous_state=%s "
            "new_state=%s origin=unknown",
            self._log_name(),
            previous.label,
            new.label,
        )
        return HandledObservation(Outcome.UNSOLICITED)

    def _publish_unattributed(
        self,
        message: str,
        previous: Observation,
        new: Observation,
        candidates: list[PendingCommand],
    ) -> None:
        self.async_set_context(Context())
        _LOGGER.info(
            "%s: %s previous_state=%s new_state=%s candidates=[%s]",
            message,
            self._log_name(),
            previous.label,
            new.label,
            "; ".join(
                f"{c.action}->{c.requested_state} "
                f"{context_fields(c.context)} {c.state.value}"
                for c in candidates
            ),
        )

    async def async_will_remove_from_hass(self) -> None:
        """Drop pending commands when the entity or config entry is unloaded."""
        pending = self._pending_commands
        if pending:
            _LOGGER.debug(
                "Discarding %d pending eNet command(s): %s",
                len(pending),
                self._log_name(),
            )
            pending.clear()
        await super().async_will_remove_from_hass()
