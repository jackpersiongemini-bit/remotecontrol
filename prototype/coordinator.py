"""Run ordinary async Python scripts and reserve instruments while they run."""
from __future__ import annotations

import asyncio
from .instruments import Instrument, BusyError, SignalGenerator, script_owner


class Coordinator:
    def __init__(self):
        self.modules = {}
        self._runs = {}
        self._closed = False

    def register(self, name, module):
        if self._closed:
            raise RuntimeError("Coordinator is closed")
        if name in self.modules:
            raise KeyError(f"Already registered: {name}")
        self.modules[name] = module
        return module

    def get(self, name):
        return self.modules[name]

    async def run(self, script, *, devices=(), **kwargs):
        """Await a script; only explicitly reserved instruments are locked."""
        if self._closed:
            raise RuntimeError("Coordinator is closed")
        token = object()
        instruments = list(dict.fromkeys(self.get(name) for name in devices))
        for inst in instruments:
            if not isinstance(inst, Instrument):
                raise TypeError("Only instruments need exclusive reservations")
            if not inst.connected:
                raise RuntimeError(f"Not connected: {inst.identity or inst}")
            if inst.busy:
                raise BusyError(f"Instrument busy: {inst.identity}")
        # No await between checking and obtaining all reservations.
        for inst in instruments:
            inst._owner = token
        self._runs[token] = (asyncio.current_task(), instruments)
        context = script_owner.set(token)
        try:
            return await script(self, **kwargs)
        finally:
            script_owner.reset(context)
            self._runs.pop(token, None)
            for inst in instruments:
                if inst._owner is token:
                    inst._owner = None
                if inst._revoked_owner is token:
                    inst._revoked_owner = None

    def start(self, script, *, devices=(), **kwargs) -> asyncio.Task:
        return asyncio.create_task(self.run(script, devices=devices, **kwargs))

    async def emergency_rf_off(self, name="generator"):
        gen = self.get(name)
        if not isinstance(gen, SignalGenerator):
            raise TypeError("Expected an abstract signal generator")
        current = asyncio.current_task()
        for token, (task, instruments) in list(self._runs.items()):
            if gen in instruments and task is not current:
                gen._revoked_owner = token
                task.cancel()
        return await gen.emergency_off()

    async def close(self):
        self._closed = True
        current = asyncio.current_task()
        tasks = [t for t, _ in self._runs.values() if t is not current]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        instruments = [m for m in self.modules.values() if isinstance(m, Instrument)]
        results = await asyncio.gather(*(m.close() for m in instruments), return_exceptions=True)
        errors = [e for e in results if isinstance(e, BaseException)]
        if errors:
            raise RuntimeError(f"Error closing instruments: {errors}")
