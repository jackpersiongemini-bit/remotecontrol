"""Example of using the coordinator without any Qt or GUI.

Run: python -m prototype.example
Uses only the simulated stand; real hardware never turns on automatically.
"""
import asyncio
from .coordinator import Coordinator
from .instruments import SignalGenerator, PowerMeter
from .scripts import frequency_sweep
from .simulate import SimBench, SimGenerator, SimPowerMeter


async def main():
    c = Coordinator()
    bench = SimBench()
    gen = c.register("generator", SignalGenerator(SimGenerator(bench)))
    meter = c.register("meter", PowerMeter(SimPowerMeter(bench)))
    try:
        await asyncio.gather(gen.connect(), meter.connect())
        await gen.set_power(-20)
        await gen.set_rf(True)  # simulated output only
        points = await c.run(
            frequency_sweep, devices=("generator", "meter"),
            frequencies=(1e9, 1.5e9, 2e9),
        )
        for p in points:
            print(f"{p.frequency_hz/1e9:.3f} GHz : {p.power_dbm:.3f} dBm")
        await c.emergency_rf_off()
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main())
