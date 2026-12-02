"""Support for eNet Smart Home cover devices (blinds/jalousies)."""
import asyncio
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from . import DOMAIN
from .command_tracking import (
    COVER_COMMAND_TIMEOUT,
    CommandState,
    EnetCommandTrackingMixin,
    HandledObservation,
    Observation,
    Outcome,
    PendingCommand,
    moving_toward,
)
from .enet import EnetClient
from .push import INVALID, EnetPushMixin

_LOGGER = logging.getLogger(__name__)

# Observed on real hardware: push position events arrive about every 4.3 s
# while a blind travels. No event for this long means the movement stopped.
MOVEMENT_QUIET_WINDOW = 10.0
# A movement is never reported longer than this, whatever events arrive.
MOVEMENT_MAX_DURATION = 90.0

OPENING = 1
CLOSING = -1


@dataclass(eq=False)
class Movement:
    """A movement inferred from consecutive position-changing observations."""

    direction: int  # OPENING or CLOSING
    # Start of the continuous activity: kept across reversals so that the
    # absolute lifetime cannot be extended by changing direction.
    started: float
    last_progress: float
    progress: int = 0  # number of further position changes seen
    # Pending command the movement is attributed to; None when the cause is
    # unknown or the evidence was invalidated.
    command: PendingCommand | None = None
    cancel_quiet: Callable[[], None] | None = None
    cancel_cap: Callable[[], None] | None = None


def _log_function_types(channel: Any) -> None:
    """Log the function types of a cover channel (DEBUG, no UIDs or values)."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return
    raw = getattr(channel, "channel", None)
    if not isinstance(raw, dict):
        return

    def describe(functions: Any, with_value_type: bool) -> list[str]:
        result = []
        for function in functions if isinstance(functions, list) else []:
            if not isinstance(function, dict):
                continue
            text = str(function.get("typeID"))
            if with_value_type:
                try:
                    text += f"({function['currentValues'][0]['valueTypeID']})"
                except (KeyError, IndexError, TypeError):
                    pass
            result.append(text)
        return result

    _LOGGER.debug(
        "eNet cover channel type=%s output functions=%s input functions=%s",
        getattr(channel, "channel_type", None),
        describe(raw.get("outputDeviceFunctions"), True),
        describe(raw.get("inputDeviceFunctions"), False),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up eNet cover entities from config entry."""
    client: EnetClient = hass.data[DOMAIN][config_entry.entry_id]

    try:
        devices = await client.get_devices()
    except Exception as err:
        _LOGGER.error("Failed to fetch eNet devices: %s", err)
        return

    entities = []
    for device in devices:
        if not device.channels:
            continue

        for channel in device.channels:
            if channel.channel_type in ("CT_1F03", "CT_1F10"):  # Blinds
                _log_function_types(channel)
                location = device.location.split(":")[-1]
                entities.append(
                    EnetCover(client, channel, f"Jalousie {location}")
                )

    async_add_entities(entities)


class EnetCover(EnetPushMixin, EnetCommandTrackingMixin, CoverEntity):
    """Representation of an eNet blinds/jalousie cover."""

    _attr_device_class = CoverDeviceClass.BLIND
    _attr_has_entity_name = True
    # eNet offers no stop command, so it is not advertised.
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.SET_POSITION
    )
    _enet_command_timeout = COVER_COMMAND_TIMEOUT

    def __init__(self, client: EnetClient, channel: Any, name: str) -> None:
        """Initialize the cover."""
        self._client = client
        self._channel = channel
        self._attr_name = name
        self._attr_unique_id = channel.uid
        self._position: int | None = None
        self._movement: Movement | None = None
        self._confirm_task: asyncio.Task | None = None
        self._observing_push = False
        # Time of the last event after the maximum duration was hit: events of
        # the same continuous activity must not start a new movement.
        self._cap_block: float | None = None
        self._unsubscribe_stream: Callable[[], None] | None = None

    def _enet_snapshot(self) -> Observation | None:
        if self._position is None:
            return None
        return Observation(self._position, f"position={self._position}", self._position)

    def _parse(self, raw: Any) -> Any:
        """Validate an eNet position (0=open, 100=closed); returns the HA position."""
        if (
            isinstance(raw, (int, float))
            and not isinstance(raw, bool)
            and math.isfinite(raw)
            and 0 <= raw <= 100
        ):
            return 100 - int(raw)  # Home Assistant: 0=closed, 100=open
        return INVALID

    def _observe(self, raw: Any, from_push: bool) -> bool:
        self._observing_push = from_push
        try:
            return super()._observe(raw, from_push)
        finally:
            self._observing_push = False

    def _commit(self, value: Any) -> bool:
        previous = self._enet_snapshot()
        direction_before = self._direction
        self._position = value
        new = self._enet_snapshot()
        if new is None:
            # Unknown position: an inferred movement cannot be kept.
            if self._movement is not None:
                self._movement_end(self._movement)
                self.async_set_context(Context())
        else:
            handled = self._enet_handle_observation(previous, new)
            if previous is not None and previous.raw != new.raw:
                self._movement_step(previous.raw, new.raw, handled)
        return (previous.key if previous else None) != (
            new.key if new else None
        ) or direction_before != self._direction

    # ---- movement inference ------------------------------------------------
    #
    # Direction is inferred from position-changing observations; eNet reports
    # neither direction nor completion. Only push events start a movement (a
    # poll is too coarse), a command alone never does. A movement ends at an
    # endpoint, when a pending command's target is confirmed, or when no
    # position progress was seen for MOVEMENT_QUIET_WINDOW and one confirming
    # read shows no further movement. MOVEMENT_MAX_DURATION bounds it in all
    # cases, so a missed event can never leave the cover opening/closing.

    @property
    def _direction(self) -> int | None:
        return self._movement.direction if self._movement else None

    @property
    def is_opening(self) -> bool:
        """Return True while a movement towards open was observed."""
        return self._direction == OPENING

    @property
    def is_closing(self) -> bool:
        """Return True while a movement towards closed was observed."""
        return self._direction == CLOSING

    def _enet_movement_active(self) -> bool:
        return self._movement is not None

    def _enet_command_issued(self, command: PendingCommand) -> None:
        # A new command during a movement makes the cause ambiguous.
        if self._movement is not None and self._movement.command is not None:
            _LOGGER.debug(
                "eNet movement attribution invalidated by a new command: %s",
                self._log_name(),
            )
            self._movement.command = None

    @staticmethod
    def _attributable(candidates: list[PendingCommand]) -> bool:
        """True if the candidates identify exactly one cause for a movement."""
        if not candidates:
            return False
        contexts = {c.context.id if c.context else None for c in candidates}
        return (
            len(contexts) == 1
            and None not in contexts
            and all(
                c.state is CommandState.ACCEPTED and not c.moving_at_issue
                for c in candidates
            )
        )

    def _movement_step(
        self, previous: int, new: int, handled: HandledObservation
    ) -> None:
        """Update the inferred movement for one position change.

        Runs without awaiting, so the context chosen here belongs to the state
        write that follows.
        """
        mv = self._movement
        now = self._clock()
        direction = OPENING if new > previous else CLOSING
        from_push = self._observing_push
        arrived = new in (0, 100) or handled.outcome is Outcome.CONFIRMED
        if arrived:
            self._cap_block = None
        if mv is None:
            if from_push and not arrived and self.hass is not None:
                if (
                    self._cap_block is not None
                    and now - self._cap_block <= MOVEMENT_QUIET_WINDOW
                ):
                    # Still the same overlong activity: no new movement.
                    self._cap_block = now
                    return
                self._cap_block = None
                self._movement_start(direction, handled, attribute=True)
            return
        if direction != mv.direction:
            # Reversal (or a read contradicting the movement): the old
            # attribution is void, whatever the new one is.
            self._movement_end(mv)
            if from_push and not arrived:
                if now - mv.started >= MOVEMENT_MAX_DURATION:
                    self._cap_block = now
                else:
                    self._movement_start(
                        direction, handled, attribute=False, started=mv.started
                    )
            return
        if arrived:
            self._movement_end(mv)
            return
        mv.progress += 1
        mv.last_progress = self._clock()
        self._arm_quiet(mv)
        if mv.command is not None:
            candidates = handled.candidates
            if (
                handled.outcome is Outcome.PROGRESS
                and mv.command in candidates
                and self._attributable(candidates)
                and candidates[0].context.id == mv.command.context.id
            ):
                self.async_set_context(mv.command.context)
            else:
                _LOGGER.debug(
                    "eNet movement attribution invalidated: %s", self._log_name()
                )
                mv.command = None

    def _movement_start(
        self,
        direction: int,
        handled: HandledObservation,
        attribute: bool,
        started: float | None = None,
    ) -> None:
        now = self._clock()
        started = now if started is None else started
        mv = self._movement = Movement(direction, started, now)
        mv.cancel_cap = async_call_later(
            self.hass,
            max(MOVEMENT_MAX_DURATION - (now - started), 0),
            callback(lambda _: self._movement_cap(mv)),
        )
        self._arm_quiet(mv)
        if (
            attribute
            and handled.outcome is Outcome.PROGRESS
            and self._attributable(handled.candidates)
        ):
            mv.command = handled.candidates[0]
            self.async_set_context(mv.command.context)
        _LOGGER.debug(
            "eNet movement started: %s direction=%s attributed=%s",
            self._log_name(),
            "opening" if direction == OPENING else "closing",
            mv.command is not None,
        )

    def _arm_quiet(self, mv: Movement) -> None:
        if mv.cancel_quiet is not None:
            mv.cancel_quiet()
        mv.cancel_quiet = async_call_later(
            self.hass,
            MOVEMENT_QUIET_WINDOW,
            callback(lambda _: self._movement_quiet(mv)),
        )

    def _movement_end(self, mv: Movement) -> None:
        """Forget a movement and its timers (no state write, no context)."""
        if self._movement is mv:
            self._movement = None
        for cancel in (mv.cancel_quiet, mv.cancel_cap):
            if cancel is not None:
                cancel()
        mv.cancel_quiet = mv.cancel_cap = None
        task, self._confirm_task = self._confirm_task, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _movement_finish(self, mv: Movement, reason: str) -> None:
        """End a movement without a confirming event and publish the state.

        The end is inferred, not reported, so it never carries the context of
        a command, and commands that did not confirm it are forgotten.
        """
        _LOGGER.debug(
            "eNet movement ended (%s): %s position=%s",
            reason,
            self._log_name(),
            self._position,
        )
        self._movement_end(mv)
        self._enet_drop_commands_until(mv.last_progress)
        self.async_set_context(Context())
        if self.hass is not None and not self._push_closed:
            self.async_write_ha_state()

    @callback
    def _movement_cap(self, mv: Movement) -> None:
        if self._movement is mv and not self._push_closed:
            self._cap_block = self._clock()
            self._movement_finish(mv, "maximum duration")

    @callback
    def _stream_lost(self) -> None:
        """The event stream failed, recovered or changed session."""
        mv = self._movement
        if mv is not None and not self._push_closed:
            self._movement_finish(mv, "event stream or session changed")

    @callback
    def _movement_quiet(self, mv: Movement) -> None:
        mv.cancel_quiet = None
        if self._movement is not mv or self._push_closed:
            return
        # Captured now: whatever happens before the read returns is "newer".
        self._confirm_task = self.hass.async_create_task(
            self._movement_confirm(
                mv,
                self._obs_generation,
                mv.progress,
                self._client.push_since(self._channel.main_function_uid),
            )
        )

    def _movement_current(self, mv: Movement, generation: int) -> bool:
        return (
            not self._push_closed
            and self._movement is mv
            and generation == self._obs_generation
        )

    async def _movement_confirm(
        self, mv: Movement, generation: int, progress: int, session: Any
    ) -> None:
        """One confirming read after a quiet window."""
        uid = self._channel.main_function_uid
        started = time.monotonic()
        try:
            raw = await self._channel.get_value()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            if self._movement_current(mv, generation):
                self._movement_finish(
                    mv, f"confirming read failed: {type(err).__name__}"
                )
            return
        if not self._movement_current(mv, generation):
            return  # overtaken by a newer observation, reversal or removal
        if session != self._client.push_since(uid):
            # The answer cannot be tied to the event session the movement was
            # observed in: use nothing from it, not even for freshness.
            self._movement_finish(mv, "event session changed during the read")
            return
        if self._parse(raw) is INVALID:
            self._movement_finish(mv, "confirming read unusable")
            return
        self._last_read = started
        changed = self._observe(raw, from_push=False)
        if self._movement is mv and mv.progress == progress:
            self._movement_finish(mv, "no further movement")
        elif changed:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._unsubscribe_stream = self._client.async_add_stream_listener(
            self._stream_lost
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsubscribe_stream is not None:
            self._unsubscribe_stream()
            self._unsubscribe_stream = None
        if self._movement is not None:
            self._movement_end(self._movement)
        await super().async_will_remove_from_hass()

    async def async_update(self) -> None:
        """Fetch the current cover position (skipped while push keeps it current)."""
        await self._poll(self._channel.get_value)

    async def _send(self, action: str, position: int) -> None:
        """Send a command; position uses the Home Assistant scale."""
        await self._enet_send_command(
            action,
            f"position={position}",
            100 - position,
            lambda observed: observed == position,
            moving_toward(position),
        )

    @property
    def current_cover_position(self) -> int:
        """Return current position (0-100, where 100 is fully open)."""
        return self._position

    @property
    def is_closed(self) -> bool:
        """Return True if cover is closed."""
        return self._position == 0

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the cover."""
        await self._send("close_cover", 0)

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the cover."""
        await self._send("open_cover", 100)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Set cover to specific position."""
        position = kwargs.get("position", 0)
        await self._send("set_cover_position", position)
