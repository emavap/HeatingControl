"""Test bench: the real coordinator and controllers in simulated time.

Nothing of the integration is replaced except its clock, its storage and Home
Assistant itself. Settle times, verification polls and resend intervals all run
on a virtual event loop, so a day takes about a second.
"""
from __future__ import annotations

import asyncio
import copy
import selectors
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.heating_control import controller as controller_module
from custom_components.heating_control import coordinator as coordinator_module
from custom_components.heating_control import device_economics, follow_source
from bench.profile import GAS, ROOMS, PROFILE

TZ = ZoneInfo('Europe/Brussels')
LIVING, MASTER, OFFICE, BATHROOM = (ROOMS[r] for r in ('living', 'master', 'office', 'bathroom'))


class VirtualLoop(asyncio.SelectorEventLoop):
    """Jumps to the next timer instead of waiting for it."""

    def __init__(self, start: float) -> None:
        self.now = start
        super().__init__(_JumpSelector(self))
        # An epoch-sized float swallows the default 1e-9: due timers never fired.
        self._clock_resolution = 1e-5

    def time(self) -> float:
        return self.now


class _JumpSelector(selectors.DefaultSelector):
    def __init__(self, loop) -> None:
        super().__init__()
        self._owner = loop

    def select(self, timeout=None):
        if timeout is None:
            raise RuntimeError('bench deadlock: nothing is scheduled')
        if timeout > 0:
            self._owner.now += timeout
        return super().select(0)


class State:
    def __init__(self, entity_id, state, attributes, changed, reported=None):
        self.entity_id, self.state, self.attributes = entity_id, state, attributes
        self.last_changed = self.last_updated = changed
        self.last_reported = reported or changed


class Device:
    """A climate device. ``fault``: None, offline, deaf (accepts, ignores),
    refuse (raises), hang (never answers). ``hanging`` lists single services that
    never answer while the others work; with ``lands`` they still take effect."""

    def __init__(self, entity, state, temperature, modes, low=5, high=30, step=.5, delay=2.0, fans=()):
        self.entity, self.state, self.temperature = entity, state, temperature
        self.modes, self.low, self.high, self.step = list(modes), low, high, step
        self.delay, self.fans, self.fan = delay, list(fans), (fans[0] if fans else None)
        self.fault = None
        self.hanging, self.lands = (), False

    def attributes(self):
        result = {'hvac_modes': self.modes, 'min_temp': self.low, 'max_temp': self.high,
                  'target_temp_step': self.step, 'temperature': self.temperature}
        if self.fans:
            result.update(fan_modes=self.fans, fan_mode=self.fan)
        return result


class Bench:
    """One simulated installation. Use ``bench.run(coroutine)`` once."""

    def __init__(self, config, start: datetime, devices, stored=None):
        self.config = config
        self.loop = VirtualLoop(start.timestamp())
        self.devices = {d.entity: d for d in devices}
        self.values: dict[str, State] = {}
        self.stored = {} if stored is None else stored
        self.commands = []  # (time, entity, service, value)
        self.failures = []  # failed update cycles
        self.on_cycle = []  # callbacks(bench, snapshot)
        self.services = SimpleNamespace(async_call=self._call)
        self.states = SimpleNamespace(get=self._get)
        self.coordinator = None
        self.snapshot = None

    # -- what the integration sees -------------------------------------------

    @property
    def now(self) -> datetime:
        return datetime.fromtimestamp(self.loop.now, timezone.utc)

    def _get(self, entity):
        device = self.devices.get(entity)
        if device is None:
            return self.values.get(entity)
        if device.fault == 'offline':
            return State(entity, 'unavailable', {}, self.now)
        return State(entity, device.state, device.attributes(), self.now)

    async def _call(self, domain, service, data, blocking=False):
        from homeassistant.exceptions import HomeAssistantError
        entity = data['entity_id']
        device = self.devices[entity]
        value = data.get('hvac_mode', data.get('temperature', data.get('fan_mode')))
        self.commands.append((self.loop.now, entity, service, value))
        if device.fault == 'refuse' or device.fault == 'offline':
            raise HomeAssistantError('refused')
        if device.fault == 'hang':
            await asyncio.sleep(3600)
        hangs = service in device.hanging
        if device.fault != 'deaf' and (device.lands or not hangs):
            self.loop.call_later(device.delay, self._land, device, service, value)
        if hangs:
            await asyncio.sleep(3600)

    def _land(self, device, service, value):
        if device.fault == 'offline':
            return
        setattr(device, {'set_hvac_mode': 'state', 'set_temperature': 'temperature',
                         'set_fan_mode': 'fan'}[service], value)

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def async_create_task(self, coroutine, *args, **kwargs):
        return self.loop.create_task(coroutine)

    def set(self, entity, state, attributes=None, reported: datetime | None = None):
        stamp = reported or self.now
        self.values[entity] = State(entity, str(state), attributes or {}, stamp)

    def report(self, entity, state):
        """A tracker changes now, between two updates: Home Assistant also sends an event."""
        self.set(entity, state)
        listener = getattr(self.coordinator, 'note_tracker_answer', None)  # since 2.14.1
        if listener and entity in self.coordinator.tracker_entities():
            listener(SimpleNamespace(data={'entity_id': entity, 'new_state': self.values[entity]}))

    def run(self, coroutine):
        bench = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                moment = datetime.fromtimestamp(bench.loop.now, TZ)
                return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

        class Store:
            def __init__(self, hass, version, key):
                self.key = key

            async def async_load(self):
                return copy.deepcopy(bench.stored.get(self.key))

            async def async_save(self, data):
                bench.stored[self.key] = copy.deepcopy(data)

        shim = SimpleNamespace(time=lambda: bench.loop.now)
        with (patch.object(coordinator_module, 'time', shim), patch.object(controller_module, 'time', shim),
              patch.object(follow_source, 'time', shim), patch.object(coordinator_module, 'datetime', Clock),
              patch.object(device_economics, 'datetime', Clock), patch.object(coordinator_module, 'Store', Store),
              patch.object(dt_util, 'DEFAULT_TIME_ZONE', TZ),
              patch.object(DataUpdateCoordinator, '__init__', lambda self, *a, **k: None)):
            try:
                self.start()
                return self.loop.run_until_complete(coroutine)
            finally:
                for task in asyncio.all_tasks(self.loop):
                    task.cancel()
                self.loop.run_until_complete(asyncio.sleep(0))
                self.loop.close()

    def start(self):
        """(Re)start of Home Assistant: memory is lost, storage and devices stay."""
        entry = SimpleNamespace(options=self.config, data={}, entry_id='bench')
        self.coordinator = coordinator_module.HeatingControlCoordinator(self, entry)
        self._wake = asyncio.Event()

        async def refresh():
            self._wake.set()
        self.coordinator.async_request_refresh = refresh
        self.coordinator._controller._status_changed_callback = refresh

    async def restart(self):
        await self.coordinator.async_retire_controllers()
        self.start()

    async def cycle(self):
        try:
            self.snapshot = await self.coordinator._async_update_data()
        except UpdateFailed as err:
            self.failures.append((self.loop.now, str(err)))
        for callback in self.on_cycle:
            callback(self, self.snapshot)

    async def until(self, moment: datetime, before=None):
        """Update cycles every minute, plus the ones the integration asks for."""
        end = moment.timestamp()
        while self.loop.now < end:
            if before:
                before(self)
            began = self.loop.now
            await self.cycle()
            # Home Assistant limits requested refreshes to one per 10 seconds.
            await asyncio.sleep(10)
            left = began + 60 - self.loop.now
            if left > 0:
                try:
                    await asyncio.wait_for(self._wake.wait(), left)
                except asyncio.TimeoutError:
                    pass
            self._wake.clear()

    async def until_seconds(self, moment, before=None):
        await self.until(datetime.fromtimestamp(moment, timezone.utc), before)

    async def minutes(self, count, before=None):
        await self.until(self.now + timedelta(minutes=count), before)

    # -- reading --------------------------------------------------------------

    @property
    def house18(self):
        return self.coordinator._economic_diagnostics.get('source', {})

    @property
    def source(self):
        return self.house18.get('selected_source')

    @property
    def issues(self):
        return self.snapshot.diagnostics.control_issues if self.snapshot else ()

    def sent(self, entity=None, since: datetime | None = None):
        start = since.timestamp() if since else 0
        return [c for c in self.commands if c[0] >= start and entity in (None, c[1])]
