"""Keysight U2021XA: scalar average power, fresh software-triggered readings."""
from __future__ import annotations

from .visa import DeviceError, VisaDriver, number

MIN_HZ = 50e6
MAX_HZ = 18e9


class U2021XA(VisaDriver):
    model = "U2021XA"
    frequency_range = (MIN_HZ, MAX_HZ)

    def prepare(self) -> float:
        # Explicitly configure only this measurement mode, never reset calibration.
        for command in (
            "INIT:CONT OFF", "ABOR", "TRAC:STAT OFF",
            "TRIG:SOUR IMM", "DET:FUNC AVER",
            'CALC1:FEED1 "POW:AVER"', "UNIT1:POW DBM", "FORM ASC",
        ):
            self.write(command)
        self.complete()
        return self.get_frequency()

    def get_frequency(self) -> float:
        return number(self.query("SENS:FREQ?"))

    def set_frequency(self, hz: float, verify: bool = True) -> float | None:
        hz = number(hz)
        if not MIN_HZ <= hz <= MAX_HZ:
            raise ValueError("U2021XA frequency must be within 50 MHz to 18 GHz")
        self.abort()
        self.write(f"SENS:FREQ {hz:.15g}")
        if verify:
            self.complete()
            return self.get_frequency()
        return None

    def abort(self) -> None:
        self.write("ABOR")

    def measure(self) -> tuple[float, float]:
        # READ1? includes abort/initiate/fetch; do not reuse cached FETCh? results.
        hz = self.get_frequency()
        dbm = number(self.query("READ1?"))
        # SCPI uses large sentinel values for invalid/over-range results.
        if abs(dbm) >= 1e30:
            raise DeviceError("Invalid/over-range power reading")
        return hz, dbm
