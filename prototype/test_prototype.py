import asyncio
import threading
import unittest

from .coordinator import Coordinator
from .instruments import BusyError, SignalGenerator, PowerMeter
from .scripts import frequency_sweep, change_frequency
from .simulate import SimBench, SimGenerator, SimPowerMeter
from .sma100b import SMA100B
from .u2021xa import U2021XA
from .visa import DeviceError, boolean
from .worker import CommandCancelled


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.c = Coordinator()
        self.bench = SimBench(measurement_delay=0.02)
        self.gen = self.c.register("generator", SignalGenerator(SimGenerator(self.bench)))
        self.pm = self.c.register("meter", PowerMeter(SimPowerMeter(self.bench)))
        await asyncio.gather(self.gen.connect(), self.pm.connect())

    async def asyncTearDown(self):
        await self.c.close()

    async def test_sweep(self):
        await self.gen.set_rf(True)
        readings = await self.c.run(frequency_sweep, devices=("generator", "meter"),
                                    frequencies=(1e9, 2e9, 3e9), settle_s=0)
        self.assertEqual([r.frequency_hz for r in readings], [1e9, 2e9, 3e9])
        self.assertEqual([r.sequence for r in readings], [1, 2, 3])
        self.assertEqual([r.power_dbm for r in readings], [-30] * 3)
        self.assertFalse(self.gen.busy)

    async def test_busy_and_independent_module(self):
        running = asyncio.Event()
        finish = asyncio.Event()
        async def script(c):
            running.set()
            await finish.wait()
        task = self.c.start(script, devices=("generator",))
        await running.wait()
        with self.assertRaises(BusyError):
            await self.gen.set_power(-10)
        # An unrelated meter operation still runs.
        reading = await self.pm.measure()
        self.assertEqual(reading.frequency_hz, 1e9)
        finish.set()
        await task
        self.assertEqual(await self.gen.set_power(-10), -10)

    async def test_emergency_aborts_script(self):
        parked = asyncio.Event()
        async def script(c):
            await c.get("generator").set_rf(True)
            parked.set()
            await asyncio.sleep(10)
        task = self.c.start(script, devices=("generator",))
        await parked.wait()
        self.assertIs(await self.c.emergency_rf_off(), False)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse((await self.gen.snapshot()).rf_enabled)

    async def test_stream_pauses_during_sweep(self):
        readings = []
        first = asyncio.Event()
        async def collect():
            async for r in self.pm.stream(0.005):
                readings.append(r)
                first.set()
        poll = asyncio.create_task(collect())
        await first.wait()
        async def inspect(c):
            count = len(readings)
            await change_frequency(c, 2e9)
            fresh = await c.get("meter").measure()
            self.assertEqual(fresh.frequency_hz, 2e9)
            self.assertEqual(len(readings), count)
        try:
            await self.c.run(inspect, devices=("generator", "meter"))
            await asyncio.sleep(0.06)
            self.assertEqual(readings[-1].frequency_hz, 2e9)
        finally:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)

    async def test_range_before_generator_change(self):
        with self.assertRaises(ValueError):
            await self.c.run(change_frequency, devices=("generator", "meter"), hz=25e9)
        self.assertEqual(await self.gen.get_frequency(), 1e9)

    async def test_urgent_discards_queued_output_on(self):
        # Occupy the physical I/O thread and queue a normal RF-ON request.
        entered, release = threading.Event(), threading.Event()
        original = self.gen._driver.get_power
        def delayed():
            entered.set()
            release.wait(2)
            return original()
        self.gen._driver.get_power = delayed
        first = asyncio.create_task(self.gen.get_power())
        while not entered.is_set():
            await asyncio.sleep(0.001)
        pending = asyncio.create_task(self.gen.set_rf(True))
        await asyncio.sleep(0)
        urgent = asyncio.create_task(self.c.emergency_rf_off())
        await asyncio.sleep(0.01)
        release.set()
        try:
            await first
            with self.assertRaises(CommandCancelled):
                await pending
            await urgent
            self.assertFalse((await self.gen.snapshot()).rf_enabled)
        finally:
            release.set()

    async def test_no_blocking_event_loop(self):
        self.bench.measurement_delay = 0.1
        tick = asyncio.Event()
        async def other():
            await asyncio.sleep(0.01)
            tick.set()
        read = asyncio.create_task(self.pm.measure())
        await other()
        self.assertTrue(tick.is_set())
        self.assertFalse(read.done())
        await read


class RecordingResource:
    def __init__(self, replies):
        self.replies = replies
        self.commands = []

    def write(self, command):
        self.commands.append(command)

    def query(self, command):
        self.commands.append(command)
        return self.replies[command]


class DriverTests(unittest.TestCase):
    def test_scpi_signed_boolean(self):
        for reply in ("1", "+1", "ON", " +1\n"):
            self.assertIs(boolean(reply), True)
        for reply in ("0", "+0", "OFF"):
            self.assertIs(boolean(reply), False)
        with self.assertRaises(DeviceError):
            boolean("+2")

    def test_sma_frequency_and_pulse(self):
        d = SMA100B("test")
        d.resource = RecordingResource({
            "*OPC?": "1", "SYST:ERR?": '0,"No error"',
            "SOUR:FREQ:CW?": "2e9", "SOUR:PULM:STAT?": "1",
        })
        self.assertEqual(d.set_frequency(2e9), 2e9)
        self.assertTrue(d.set_pulse(True))
        self.assertIn("SOUR:FREQ:CW 2000000000", d.resource.commands)
        self.assertIn("SOUR:PULM:STAT ON", d.resource.commands)
        self.assertNotIn("*RST", d.resource.commands)

    def test_meter_fresh_read_and_setup(self):
        d = U2021XA("test")
        d.resource = RecordingResource({
            "*OPC?": "+1", "SYST:ERR?": '+0,"No error"',
            "SENS:FREQ?": "2e9", "READ1?": "-21.45",
        })
        self.assertEqual(d.prepare(), 2e9)
        self.assertEqual(d.measure(), (2e9, -21.45))
        self.assertEqual(d.measure(), (2e9, -21.45))
        self.assertEqual(d.resource.commands.count("READ1?"), 2)
        self.assertIn("INIT:CONT OFF", d.resource.commands)
        self.assertNotIn("*RST", d.resource.commands)


if __name__ == "__main__":
    unittest.main()
