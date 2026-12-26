"""Abstract instruments. Script and GUI code only use these standard methods."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from time import time

from .visa import DeviceError, number
from .worker import InstrumentWorker

script_owner: ContextVar[object | None] = ContextVar("script_owner", default=None)


class BusyError(RuntimeError):
    pass


@dataclass(frozen=True)
class PowerReading:
    frequency_hz: float
    power_dbm: float
    timestamp: float
    sequence: int


class Instrument:
    def __init__(self, driver):
        self._driver = driver
        self._worker = InstrumentWorker()
        self._owner = None
        self._revoked_owner = None
        self._urgent = False
        self._urgent_task = None
        self._transition = False
        self.connected = False
        self.identity = ""

    @property
    def busy(self) -> bool:
        return self._owner is not None or self._urgent or self._transition

    def _check_access(self):
        if self._urgent or self._transition:
            raise BusyError("Priority or connection operation in progress")
        if self._owner is not None:
            if script_owner.get() is not self._owner:
                raise BusyError("Instrument is reserved by a script")
            if self._revoked_owner is self._owner:
                raise BusyError("Script access revoked by priority RF OFF")

    async def _call(self, method, *args):
        self._check_access()
        if not self.connected:
            raise DeviceError("Instrument is not connected")
        return await self._worker.call(method, *args)

    async def connect(self, address: str | None = None):
        self._check_access()
        if self.connected:
            return self.identity
        self._transition = True
        try:
            self.identity = await self._worker.call(self._driver.connect, address)
            await self._initialize()
            self.connected = True
            return self.identity
        except BaseException:
            self.connected = False
            await self._worker.call(self._driver.close)
            raise
        finally:
            self._transition = False

    async def _initialize(self):
        pass

    async def disconnect(self):
        self._check_access()
        self._transition = True
        self.connected = False
        try:
            self._worker.cancel_pending()
            await self._worker.call(self._driver.close, priority=0)
        finally:
            self._transition = False

    async def close(self):
        if self._urgent_task is not None:
            await asyncio.gather(self._urgent_task, return_exceptions=True)
        self.connected = False
        await self._worker.close(self._driver.close)


class SignalGenerator(Instrument):
    """Frequency in Hz; output level in dBm. No SCPI in this public interface."""
    async def _initialize(self):
        await self._worker.call(self._driver.snapshot)

    async def snapshot(self):
        return await self._call(self._driver.snapshot)

    async def get_frequency(self):
        return await self._call(self._driver.get_frequency)

    async def get_power(self):
        return await self._call(self._driver.get_power)

    async def set_frequency(self, hz: float, *, verify: bool = True):
        return await self._call(self._driver.set_frequency, number(hz), verify)

    async def set_power(self, dbm: float, *, verify: bool = True):
        return await self._call(self._driver.set_power, number(dbm), verify)

    async def set_rf(self, enabled: bool, *, verify: bool = True):
        if type(enabled) is not bool:
            raise TypeError("enabled must be bool")
        return await self._call(self._driver.set_rf, enabled, verify)

    async def set_pulse(self, enabled: bool, *, verify: bool = True):
        if type(enabled) is not bool:
            raise TypeError("enabled must be bool")
        return await self._call(self._driver.set_pulse, enabled, verify)

    async def emergency_off(self) -> bool:
        if self._urgent:
            raise BusyError("RF OFF is already in progress")
        if not self.connected:
            raise DeviceError("RF state unknown: generator not connected")
        if self._transition:
            raise BusyError("Connection operation in progress; RF state unknown")
        self._urgent = True
        self._worker.cancel_pending()

        async def execute_off():
            try:
                # The call stays alive even if its caller is cancelled.
                actual = await self._worker.call(self._driver.set_rf, False, True, priority=0)
                if actual is not False:
                    raise DeviceError("RF OFF was not confirmed")
                return actual
            finally:
                self._urgent = False

        self._urgent_task = asyncio.create_task(execute_off())
        return await asyncio.shield(self._urgent_task)


class PowerMeter(Instrument):
    """Scalar average power. Each measure() starts a new reading."""
    def __init__(self, driver):
        super().__init__(driver)
        self.frequency_hz = None
        self.latest: PowerReading | None = None
        self._sequence = 0

    async def _initialize(self):
        self.frequency_hz = await self._worker.call(self._driver.prepare)
        self.latest = None

    @property
    def frequency_range(self):
        return getattr(self._driver, "frequency_range", None)

    def validate_frequency(self, hz: float):
        hz = number(hz)
        bounds = self.frequency_range
        if hz <= 0 or (bounds and not bounds[0] <= hz <= bounds[1]):
            raise ValueError(f"Meter frequency out of range: {hz} Hz")
        return hz

    async def get_frequency(self):
        self.frequency_hz = await self._call(self._driver.get_frequency)
        return self.frequency_hz

    async def set_frequency(self, hz: float, *, verify: bool = True):
        self._check_access()
        hz = self.validate_frequency(hz)
        self.latest = None
        self.frequency_hz = await self._call(self._driver.set_frequency, hz, verify)
        return self.frequency_hz

    async def abort(self):
        self._check_access()
        self.latest = None
        await self._call(self._driver.abort)

    async def measure(self) -> PowerReading:
        hz, dbm = await self._call(self._driver.measure)
        self._sequence += 1
        self.frequency_hz = hz
        self.latest = PowerReading(hz, dbm, time(), self._sequence)
        return self.latest

    async def stream(self, interval: float = 0.2):
        """Continuous software polling, paused while a script owns the instrument."""
        if interval < 0:
            raise ValueError("Negative polling interval")
        while self.connected:
            if not self.busy:
                try:
                    reading = await self.measure()
                    if not self.busy:
                        yield reading
                except BusyError:
                    pass
            await asyncio.sleep(interval)
