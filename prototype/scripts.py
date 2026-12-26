"""Example user scripts. Import these, modify them, or write your own."""
from __future__ import annotations

import asyncio
import math


async def change_frequency(coordinator, hz: float):
    """Coordinated frequency change while the background meter stream is paused."""
    gen = coordinator.get("generator")
    pm = coordinator.get("meter")
    pm.validate_frequency(hz)
    await pm.abort()
    actual = await gen.set_frequency(hz)
    correction_hz = await pm.set_frequency(actual)
    if not math.isclose(actual, correction_hz, rel_tol=1e-8, abs_tol=1):
        raise RuntimeError(f"Frequency mismatch: generator {actual}, meter {correction_hz}")
    return actual


async def frequency_sweep(coordinator, frequencies, settle_s=0.1):
    """Fresh readings at each frequency. Does not enable or restore RF output."""
    pm = coordinator.get("meter")
    results = []
    for frequency in frequencies:
        await change_frequency(coordinator, frequency)
        await asyncio.sleep(settle_s)  # user chooses suitable settling time for their setup
        results.append(await pm.measure())
    return results
