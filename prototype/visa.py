"""Synchronous physical communication; used only inside a dedicated instrument worker."""
from __future__ import annotations

import math


class DeviceError(RuntimeError):
    pass


def number(value: float) -> float:
    v = float(value)
    if not math.isfinite(v):
        raise ValueError("A finite number is required")
    return v


def boolean(reply: str) -> bool:
    value = reply.strip().upper()
    if value in ("1", "+1", "ON"):
        return True
    if value in ("0", "+0", "OFF"):
        return False
    raise DeviceError(f"Unexpected boolean response: {reply!r}")


class VisaDriver:
    model = ""

    def __init__(self, address: str, *, backend: str = "", timeout_ms: int = 3000):
        self.address = address
        self.backend = backend
        self.timeout_ms = timeout_ms
        self.rm = self.resource = None

    def connect(self, address: str | None = None) -> str:
        if self.resource is not None:
            return self.query("*IDN?")
        if address is not None:
            self.address = address
        if not self.address:
            raise ValueError("VISA address is required")
        import pyvisa
        self.rm = pyvisa.ResourceManager(self.backend)
        try:
            self.resource = self.rm.open_resource(self.address)
            self.resource.timeout = self.timeout_ms
            self.resource.read_termination = "\n"
            self.resource.write_termination = "\n"
            idn = self.query("*IDN?")
            if self.model.upper() not in idn.upper():
                raise DeviceError(f"Expected {self.model}, got {idn}")
            return idn
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        resource, rm = self.resource, self.rm
        self.resource = self.rm = None
        try:
            if resource is not None:
                resource.close()
        finally:
            if rm is not None:
                rm.close()

    def write(self, command: str) -> None:
        if self.resource is None:
            raise DeviceError("Not connected")
        self.resource.write(command)

    def query(self, command: str) -> str:
        if self.resource is None:
            raise DeviceError("Not connected")
        return self.resource.query(command).strip()

    def check_error(self) -> None:
        answer = self.query("SYST:ERR?")
        try:
            code = int(answer.split(",", 1)[0].strip())
        except ValueError as exc:
            raise DeviceError(f"Invalid error response: {answer!r}") from exc
        if code:
            raise DeviceError(f"{self.model}: {answer}")

    def complete(self) -> None:
        if not boolean(self.query("*OPC?")):
            raise DeviceError("Operation was not confirmed")
        self.check_error()
