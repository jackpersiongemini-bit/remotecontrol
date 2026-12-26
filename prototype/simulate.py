"""Small software stand. No PyVISA/hardware used in simulation mode."""
from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock
from time import sleep
import math

from .sma100b import GeneratorState
from .u2021xa import MIN_HZ, MAX_HZ


@dataclass
class SimBench:
    frequency: float = 1e9
    power: float = -20.0
    rf: bool = False
    pulse: bool = False
    meter_frequency: float = 1e9
    lock: Lock = field(default_factory=Lock)
    measurement_delay: float = 0.06


class SimGenerator:
    def __init__(self, bench):
        self.bench = bench

    def connect(self, address=None):
        return "SIM,R&S SMA100B,0,1"

    def close(self):
        pass

    def snapshot(self):
        with self.bench.lock:
            b = self.bench
            return GeneratorState(b.frequency, b.power, b.rf, b.pulse)

    def get_frequency(self):
        return self.snapshot().frequency_hz

    def get_power(self):
        return self.snapshot().power_dbm

    def set_frequency(self, hz, verify=True):
        if not math.isfinite(hz) or hz <= 0:
            raise ValueError("Invalid frequency")
        with self.bench.lock:
            self.bench.frequency = hz
        return hz if verify else None

    def set_power(self, dbm, verify=True):
        if not math.isfinite(dbm):
            raise ValueError("Invalid power")
        with self.bench.lock:
            self.bench.power = dbm
        return dbm if verify else None

    def set_rf(self, enabled, verify=True):
        with self.bench.lock:
            self.bench.rf = bool(enabled)
        return bool(enabled) if verify else None

    def set_pulse(self, enabled, verify=True):
        with self.bench.lock:
            self.bench.pulse = bool(enabled)
        return bool(enabled) if verify else None


class SimPowerMeter:
    frequency_range = (MIN_HZ, MAX_HZ)

    def __init__(self, bench):
        self.bench = bench

    def connect(self, address=None):
        return "SIM,Keysight U2021XA,0,1"

    def close(self):
        pass

    def prepare(self):
        return self.get_frequency()

    def get_frequency(self):
        with self.bench.lock:
            return self.bench.meter_frequency

    def set_frequency(self, hz, verify=True):
        if not MIN_HZ <= hz <= MAX_HZ:
            raise ValueError("Meter frequency out of range")
        with self.bench.lock:
            self.bench.meter_frequency = hz
        return hz if verify else None

    def abort(self):
        pass

    def measure(self):
        sleep(self.bench.measurement_delay)
        with self.bench.lock:
            b = self.bench
            # Illustrative 10 dB attenuation, 50% duty cycle when pulse is on.
            power = b.power - 10.0 - (3.0103 if b.pulse else 0.0) if b.rf else -70.0
            return b.meter_frequency, power
