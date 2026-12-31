"""Optional heating devices that follow the final source decision.

A follower is a heating-only thermostat outside the commissioned source profile
(for example a second boiler). It never takes part in the decision. While the
decision is ``electric`` its scheduled target is lowered to a floor; for every
other decision it keeps its own schedule.

Followers have their own serialized command lane (a second ``ClimateController``
running in a background task), so a slow or refused follower write can neither
delay nor block the profile devices, and the reverse.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from math import isfinite
from typing import Any

from .source_profile import ENABLED_KEY as SOURCE_ENABLED, MIN_DWELL_KEY, profile

_LOGGER = logging.getLogger(__name__)

ENABLED_KEY = 'follow_source_enabled'
DEVICES_KEY = 'follow_source_devices'
FLOOR_KEY = 'follow_source_floor'
FLOOR_DEFAULT = 17.0
FLOOR_MIN = 10.0
FLOOR_MAX = 25.0
FLOOR_STEP = 0.5

HEATING_MODES = frozenset(('heat', 'auto'))
DWELL_DEFAULT = 1800
KINDS = ('apply', 'source', 'reset')  # rising strength; the strongest wins
CLOCK_SLACK = 5  # the profile and the follower read the clock moments apart


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def valid_floor(value) -> bool:
    return (_number(value) and FLOOR_MIN <= value <= FLOOR_MAX
            and float(value / FLOOR_STEP).is_integer())


def eligible(entities, config) -> list[str]:
    """Managed devices that may follow: never a member of the source profile."""
    members = profile(config).members
    return [e for e in (entities or []) if isinstance(e, str) and e not in members]


@dataclass(frozen=True)
class Settings:
    enabled: bool
    devices: tuple[str, ...]
    floor: float
    economic: bool

    @property
    def active(self) -> bool:
        return self.enabled and self.economic and bool(self.devices)


def settings(config) -> Settings:
    """Validated view of the options; anything invalid means 'not following'."""
    config = config if isinstance(config, Mapping) else {}
    raw = config.get(DEVICES_KEY)
    raw = raw if isinstance(raw, (list, tuple)) else ()
    managed = set(eligible(config.get('climate_devices'), config))
    floor = config.get(FLOOR_KEY, FLOOR_DEFAULT)
    return Settings(
        enabled=config.get(ENABLED_KEY) is True,
        devices=tuple(dict.fromkeys(e for e in raw if isinstance(e, str) and e in managed)),
        floor=float(floor) if valid_floor(floor) else FLOOR_DEFAULT,
        economic=config.get(SOURCE_ENABLED) is True,
    )


def heating(decision) -> bool:
    return (decision is not None and decision.should_be_active
            and decision.hvac_mode in HEATING_MODES and _number(decision.target_temp))


def reduced_target(scheduled: float, floor: float, minimum=None) -> float:
    """min(schedule, floor); a device minimum can raise the floor, never the schedule."""
    if _number(minimum):
        floor = max(floor, minimum)
    return min(scheduled, floor)


def _attribute(state, key):
    try:
        value = float(state.attributes.get(key))
    except (AttributeError, TypeError, ValueError):
        return None
    return value if isfinite(value) else None


def _available(state) -> bool:
    return state is not None and state.state not in ('unknown', 'unavailable')


class FollowerLane:
    """Policy state plus the background command queue of all followers."""

    def __init__(self, hass, controller) -> None:
        self._hass = hass
        self.controller = controller
        self.members: frozenset[str] = frozenset()
        self._reduced: bool | None = None  # None until the first plan
        self._restored_at: float | None = None
        self._queue: dict[str, tuple[Any, str]] = {}
        self._task: asyncio.Task | None = None
        self._timed_out: set[str] = set()
        self._open_transition = None

    # -- policy -------------------------------------------------------------

    def _advance(self, source, dwell, now) -> tuple[bool, bool, bool]:
        """Return (reduced, changed, waiting).

        Restoring the schedule is immediate. Reducing again waits for the dwell
        time, because a short 'legacy' interruption of the profile resets the
        profile's own dwell and would otherwise cause a down/up/down of writes.
        """
        wanted = source == 'electric'
        waiting = (wanted and not self._reduced and self._restored_at is not None
                   and 0 <= now - self._restored_at < dwell - CLOCK_SLACK)
        reduced = wanted and not waiting
        changed = self._reduced is not None and reduced != self._reduced
        if self._reduced and not reduced:
            self._restored_at = now
        elif reduced:
            self._restored_at = None
        self._reduced = reduced
        return reduced, changed, waiting

    def plan(self, config, options: Settings, decisions, source, source_reason,
             *, apply: bool, reset: bool, transition, auto_enabled: bool):
        """Return (applied decisions, diagnostics) and queue due commands."""
        now = time.time()
        self.members = frozenset(e for e in options.devices if e in decisions)
        dwell = config.get(MIN_DWELL_KEY, DWELL_DEFAULT)
        if not (_number(dwell) and 60 <= dwell <= 86400):
            dwell = DWELL_DEFAULT
        reduced, changed, waiting = self._advance(source, dwell, now)
        if reset:
            # A cycle that failed after planning is detected again as the same
            # transition; it must not write to the followers a second time.
            if self._open_transition == transition:
                reset = False
            self._open_transition = transition
        # Refused, lost or missed commands; the controller tracks and paces them.
        due = set() if self._busy() else self.controller.take_due_undelivered()
        applied, info = {}, {}
        for entity in self.members:
            scheduled = decisions[entity]
            state = self._hass.states.get(entity)
            result = scheduled
            if scheduled.hvac_mode is None:
                reason = 'automatic_control_off'
            elif not auto_enabled:
                reason = 'master_off'
            elif not heating(scheduled):
                reason = 'no_heating_schedule'
            elif waiting:
                reason = 'schedule:waiting_min_dwell'
            elif not reduced:
                reason = f'schedule:{source}:{source_reason}'
            else:
                target = reduced_target(scheduled.target_temp, options.floor,
                                        _attribute(state, 'min_temp'))
                if target < scheduled.target_temp:
                    result = replace(scheduled, target_temp=target)
                    reason = 'reduced_to_floor'
                else:
                    reason = 'schedule_at_or_below_floor'
            applied[entity] = result
            info[entity] = {
                'following': heating(scheduled) and auto_enabled,
                'current_source': source, 'reason': reason, 'floor': options.floor,
                'scheduled_target': scheduled.target_temp, 'applied_target': result.target_temp,
                'observed_target': _attribute(state, 'temperature'),
                'available': _available(state),
            }
            kind = ('reset' if reset else 'source' if changed and heating(result)
                    else 'apply' if apply else None)
            if kind is None and entity in due and result.hvac_mode is not None:
                kind = 'source'
            if kind is not None:
                waiting_kind = self._queue.get(entity, (None, kind))[1]
                self._queue[entity] = (result, max(kind, waiting_kind, key=KINDS.index))
        self._start()
        return applied, info

    def cycle_completed(self) -> None:
        self._open_transition = None

    # -- commands -----------------------------------------------------------

    def queue_reconcile(self, decision) -> None:
        self._queue[decision.entity_id] = (decision, 'reset')
        self._start()

    def _busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def _start(self) -> None:
        if not self._queue or self._busy():
            return
        create = getattr(self._hass, 'async_create_task', None) or asyncio.create_task
        self._task = create(self._run())

    def _take(self) -> dict[str, tuple[Any, str]]:
        """Newest wish per device, taken only once the lane may really send."""
        batch, self._queue = self._queue, {}
        return batch

    async def _run(self) -> None:
        try:
            while self._queue:
                self._timed_out.update(await self.controller.async_apply_events(self._take))
        except Exception:  # never reaches the profile's update cycle
            _LOGGER.exception('Follower command lane failed')

    def take_timed_out(self) -> set[str]:
        result, self._timed_out = self._timed_out, set()
        return result

    def forget(self, entity) -> None:
        """Explicit manual intent: revoke queued, unseen and undelivered commands."""
        self._queue.pop(entity, None)
        self.controller.forget_undelivered([entity])
        self.controller.clear_history([entity])

    async def async_master_off(self, entities) -> list[str]:
        self._queue.clear()
        return await self.controller.async_master_off(entities)

    async def async_shutdown(self) -> None:
        self._queue.clear()
        await self.controller.async_shutdown()

    async def async_drain(self) -> None:
        """Wait for queued commands (tests)."""
        while self._busy():
            await self._task
