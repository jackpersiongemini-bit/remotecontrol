"""Rohde & Schwarz SMA100B driver. Values are Hz and dBm."""
from __future__ import annotations

from dataclasses import dataclass
from .visa import VisaDriver, boolean, number


@dataclass(frozen=True)
class GeneratorState:
    frequency_hz: float
    power_dbm: float
    rf_enabled: bool
    pulse_enabled: bool


class SMA100B(VisaDriver):
    model = "SMA100B"
    FREQ = "SOUR:FREQ:CW"
    POWER = "SOUR:POW:LEV:IMM:AMPL"
    RF = "OUTP:STAT"
    PULSE = "SOUR:PULM:STAT"

    def snapshot(self) -> GeneratorState:
        return GeneratorState(
            self.get_frequency(), self.get_power(),
            self.get_rf(), self.get_pulse(),
        )

    def get_frequency(self) -> float:
        return number(self.query(self.FREQ + "?"))

    def get_power(self) -> float:
        return number(self.query(self.POWER + "?"))

    def get_rf(self) -> bool:
        return boolean(self.query(self.RF + "?"))

    def get_pulse(self) -> bool:
        return boolean(self.query(self.PULSE + "?"))

    def _set(self, command: str, value: str, getter, verify: bool):
        self.write(f"{command} {value}")
        if verify:
            self.complete()
            return getter()
        return None

    def set_frequency(self, hz: float, verify: bool = True) -> float | None:
        hz = number(hz)
        if hz <= 0:
            raise ValueError("Frequency must be positive")
        return self._set(self.FREQ, f"{hz:.15g}", self.get_frequency, verify)

    def set_power(self, dbm: float, verify: bool = True) -> float | None:
        return self._set(self.POWER, f"{number(dbm):.12g}", self.get_power, verify)

    def set_rf(self, enabled: bool, verify: bool = True) -> bool | None:
        return self._set(self.RF, "ON" if enabled else "OFF", self.get_rf, verify)

    def set_pulse(self, enabled: bool, verify: bool = True) -> bool | None:
        # Keep the instrument's existing pulse source, width, period and trigger mode.
        return self._set(self.PULSE, "ON" if enabled else "OFF", self.get_pulse, verify)
