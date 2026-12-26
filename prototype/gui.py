"""Minimal PyQt6 interface. Script logic remains in coordinator and instruments."""
from __future__ import annotations

import argparse
import asyncio
from collections import deque
import sys
import time

from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMainWindow, QPushButton, QVBoxLayout, QWidget,
)
import numpy as np
import pyqtgraph as pg
from qasync import QEventLoop

from .coordinator import Coordinator
from .instruments import PowerMeter, SignalGenerator, BusyError
from .scripts import change_frequency
from .simulate import SimBench, SimGenerator, SimPowerMeter
from .sma100b import SMA100B
from .u2021xa import U2021XA


class Window(QMainWindow):
    def __init__(self, coordinator, args):
        super().__init__()
        self.c = coordinator
        self.gen = coordinator.get("generator")
        self.pm = coordinator.get("meter")
        self.args = args
        self.tasks = set()
        self.streaming = None
        self.closing = False
        self.shutdown_done = False
        self._data = deque(maxlen=400)
        self._t0 = time.time()
        self.setWindowTitle("Remote · RF pilot" + (" [SIM]" if args.sim else ""))
        self.resize(800, 570)

        central = QWidget()
        root = QVBoxLayout(central)
        cards = QHBoxLayout()
        left = QGroupBox("RF generator · SMA100B")
        left_form = QFormLayout(left)
        self.gen_addr = QLineEdit(args.generator or "")
        self.gen_addr.setPlaceholderText("TCPIP0::…::INSTR")
        self.gen_connect = QPushButton("Connect")
        self.gen_connect.clicked.connect(lambda: self.spawn(self.toggle_generator()))
        self.freq = QLineEdit()
        self.power = QLineEdit()
        self.rf = QLabel("RF: unknown")
        self.pulse = QLabel("Pulse: unknown")
        self.frequency_apply = QPushButton("Set frequency")
        self.power_apply = QPushButton("Set power")
        self.refresh = QPushButton("Read generator state")
        self.rf_on = QPushButton("RF ON")
        self.rf_off = QPushButton("RF OFF")
        self.pulse_on = QPushButton("Pulse ON")
        self.pulse_off = QPushButton("Pulse OFF")
        left_form.addRow("VISA address", self.gen_addr)
        left_form.addRow(self.gen_connect)
        left_form.addRow("Frequency (MHz)", self.freq)
        left_form.addRow(self.frequency_apply)
        left_form.addRow("Power (dBm)", self.power)
        left_form.addRow(self.power_apply)
        left_form.addRow(self.rf)
        rf_row = QHBoxLayout()
        rf_row.addWidget(self.rf_on)
        rf_row.addWidget(self.rf_off)
        left_form.addRow(rf_row)
        left_form.addRow(self.pulse)
        pulse_row = QHBoxLayout()
        pulse_row.addWidget(self.pulse_on)
        pulse_row.addWidget(self.pulse_off)
        left_form.addRow(pulse_row)
        left_form.addRow(self.refresh)
        self.rf_off.setStyleSheet("font-weight: bold; color: #b91c1c;")
        self.refresh.clicked.connect(lambda: self.spawn(self.refresh_generator()))
        self.frequency_apply.clicked.connect(lambda: self.spawn(self.apply_frequency()))
        self.power_apply.clicked.connect(lambda: self.spawn(self.apply_power()))
        self.rf_on.clicked.connect(lambda: self.spawn(self.set_rf(True)))
        self.rf_off.clicked.connect(lambda: self.spawn(self.set_rf(False)))
        self.pulse_on.clicked.connect(lambda: self.spawn(self.set_pulse(True)))
        self.pulse_off.clicked.connect(lambda: self.spawn(self.set_pulse(False)))
        self.freq.returnPressed.connect(lambda: self.spawn(self.apply_frequency()))
        self.power.returnPressed.connect(lambda: self.spawn(self.apply_power()))
        self.gen_actions = [self.freq, self.power, self.frequency_apply, self.power_apply,
                            self.rf_on, self.pulse_on, self.pulse_off, self.refresh]
        right = QGroupBox("Power meter · U2021XA")
        right_form = QFormLayout(right)
        self.pm_addr = QLineEdit(args.meter or "")
        self.pm_addr.setPlaceholderText("USB0::…::INSTR")
        self.pm_connect = QPushButton("Connect")
        self.pm_connect.clicked.connect(lambda: self.spawn(self.toggle_meter()))
        self.pm_freq = QLineEdit()
        self.pm_apply = QPushButton("Set correction frequency")
        self.pm_apply.clicked.connect(lambda: self.spawn(self.apply_meter_frequency()))
        self.pm_freq.returnPressed.connect(lambda: self.spawn(self.apply_meter_frequency()))
        self.live = QCheckBox("Continuous readings")
        self.live.setChecked(True)
        self.live.toggled.connect(self.toggle_stream)
        self.follow = QCheckBox("Follow generator frequency")
        self.follow.setChecked(True)
        self.pm_value = QLabel("— dBm")
        self.pm_value.setStyleSheet("font-size: 30px; font-weight: bold;")
        self.pm_note = QLabel("Not connected")
        self.pm_note.setWordWrap(True)
        right_form.addRow("VISA address", self.pm_addr)
        right_form.addRow(self.pm_connect)
        right_form.addRow("Correction (MHz)", self.pm_freq)
        right_form.addRow(self.pm_apply)
        right_form.addRow(self.live)
        right_form.addRow(self.follow)
        right_form.addRow(self.pm_value)
        right_form.addRow(self.pm_note)
        cards.addWidget(left)
        cards.addWidget(right)

        root.addLayout(cards)
        self.plot = pg.PlotWidget()
        self.plot.setBackground("#18202a")
        self.plot.setLabel("left", "Average power", units="dBm")
        self.plot.setLabel("bottom", "Time", units="s")
        self.plot.showGrid(x=True, y=True, alpha=0.25)
        self.curve = self.plot.plot(pen=pg.mkPen("#4bd5b0", width=2))
        root.addWidget(self.plot, stretch=1)
        self.status = QLabel("Simulation: connect both instruments to start." if args.sim
                             else "Connect instruments. RF output will not be enabled automatically.")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.setCentralWidget(central)
        self.update_controls()

    def spawn(self, coro):
        if self.closing:
            coro.close()
            return
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.task_done)

    def task_done(self, task):
        self.tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc:
                self.status.setText(f"Error: {exc}")
        self.update_controls()

    def update_controls(self):
        gen_ready = self.gen.connected and not self.gen.busy and not self.closing
        meter_ready = self.pm.connected and not self.pm.busy and not self.closing
        for widget in self.gen_actions:
            widget.setEnabled(gen_ready)
        self.rf_off.setEnabled(self.gen.connected and not self.closing)
        self.pm_freq.setEnabled(meter_ready)
        self.pm_apply.setEnabled(meter_ready)
        self.gen_connect.setText("Disconnect" if self.gen.connected else "Connect")
        self.pm_connect.setText("Disconnect" if self.pm.connected else "Connect")
        self.gen_connect.setEnabled(not self.gen.busy and not self.closing)
        self.pm_connect.setEnabled(not self.pm.busy and not self.closing)
        self.gen_addr.setEnabled(not self.gen.connected and not self.args.sim and not self.closing)
        self.pm_addr.setEnabled(not self.pm.connected and not self.args.sim and not self.closing)

    def show_generator(self, state):
        self.freq.setText(f"{state.frequency_hz/1e6:.9g}")
        self.power.setText(f"{state.power_dbm:.8g}")
        self.rf.setText("RF: ON" if state.rf_enabled else "RF: OFF")
        self.pulse.setText("Pulse: ON" if state.pulse_enabled else "Pulse: OFF")

    def clear_readings(self, message):
        self._data.clear()
        self.curve.setData([], [])
        self.pm_value.setText("— dBm")
        self.pm_note.setText(message)

    async def toggle_generator(self):
        self.gen_connect.setEnabled(False)
        try:
            if self.gen.connected:
                await self.gen.disconnect()
                self.rf.setText("RF: unknown")
                self.pulse.setText("Pulse: unknown")
                self.status.setText("Generator disconnected; RF state not changed.")
            else:
                await self.gen.connect(None if self.args.sim else self.gen_addr.text().strip())
                self.show_generator(await self.gen.snapshot())
                self.status.setText(self.gen.identity)
        finally:
            self.update_controls()

    async def toggle_meter(self):
        self.pm_connect.setEnabled(False)
        try:
            if self.pm.connected:
                await self.stop_stream()
                await self.pm.disconnect()
                self.clear_readings("Not connected")
            else:
                await self.pm.connect(None if self.args.sim else self.pm_addr.text().strip())
                self.pm_freq.setText(f"{self.pm.frequency_hz/1e6:.9g}")
                self.status.setText(self.pm.identity)
                self.toggle_stream(self.live.isChecked())
        finally:
            self.update_controls()

    async def refresh_generator(self):
        self.show_generator(await self.gen.snapshot())

    async def apply_frequency(self):
        hz = float(self.freq.text()) * 1e6
        if self.follow.isChecked() and self.pm.connected:
            self.clear_readings("Changing frequency…")
            task = self.c.start(change_frequency, devices=("generator", "meter"), hz=hz)
            await asyncio.sleep(0)
            self.update_controls()
            actual = await task
            self.pm_freq.setText(f"{self.pm.frequency_hz/1e6:.9g}")
        else:
            actual = await self.gen.set_frequency(hz)
        self.freq.setText(f"{actual/1e6:.9g}")
        self.status.setText(f"Frequency readback: {actual/1e6:.9g} MHz")

    async def apply_power(self):
        actual = await self.gen.set_power(float(self.power.text()))
        self.power.setText(f"{actual:.8g}")
        self.status.setText(f"Generator power readback: {actual:g} dBm")

    async def set_rf(self, enabled):
        # OFF goes through the priority path even if a script owns the generator.
        try:
            actual = await (self.gen.set_rf(True) if enabled else self.c.emergency_rf_off())
        except BaseException:
            self.rf.setText("RF: unknown")
            raise
        self.rf.setText("RF: ON" if actual else "RF: OFF")
        self.status.setText("RF state confirmed by readback")

    async def set_pulse(self, enabled):
        try:
            actual = await self.gen.set_pulse(enabled)
        except BaseException:
            self.pulse.setText("Pulse: unknown")
            raise
        self.pulse.setText("Pulse: ON" if actual else "Pulse: OFF")

    async def apply_meter_frequency(self):
        self.clear_readings("Changing correction frequency…")
        async def set_correction(c):
            return await c.get("meter").set_frequency(float(self.pm_freq.text()) * 1e6)
        actual = await self.c.run(set_correction, devices=("meter",))
        self.clear_readings("Waiting for new reading")
        self.pm_freq.setText(f"{actual/1e6:.9g}")

    def toggle_stream(self, on):
        if not self.pm.connected or self.closing:
            return
        if on and (self.streaming is None or self.streaming.done()):
            self.streaming = asyncio.create_task(self.poll())
        elif not on:
            self.spawn(self.stop_stream())

    async def stop_stream(self):
        if self.streaming is not None:
            self.streaming.cancel()
            await asyncio.gather(self.streaming, return_exceptions=True)
            self.streaming = None

    async def poll(self):
        while self.pm.connected and self.live.isChecked():
            try:
                if self.pm.busy:
                    self.pm_note.setText("Paused: instrument reserved")
                else:
                    reading = await self.pm.measure()
                    if not self.pm.busy:
                        self.pm_value.setText(f"{reading.power_dbm:.3f} dBm")
                        self.pm_note.setText(f"Correction: {reading.frequency_hz/1e6:.9g} MHz")
                        self._data.append((reading.timestamp - self._t0, reading.power_dbm))
                        x, y = np.asarray(self._data, dtype=float).T
                        self.curve.setData(x, y)
            except BusyError:
                pass
            except Exception as exc:
                self.pm_value.setText("— dBm")
                self.pm_note.setText(f"Measurement error: {exc}")
                await asyncio.sleep(1)
            await asyncio.sleep(0.2)

    def closeEvent(self, event):
        if self.shutdown_done:
            event.accept()
        else:
            event.ignore()
            if not self.closing:
                self.closing = True
                self.update_controls()
                asyncio.create_task(self.shutdown())

    async def shutdown(self):
        await self.stop_stream()
        # Let already submitted controls, especially RF OFF, finish. No RF-ON at exit.
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        try:
            await self.c.close()
        finally:
            self.shutdown_done = True
            self.close()
            QApplication.instance().quit()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Minimal RF generator / power meter prototype")
    parser.add_argument("--sim", action="store_true", help="No hardware; use a software bench")
    parser.add_argument("--generator", default="", help="SMA100B VISA resource")
    parser.add_argument("--meter", default="", help="U2021XA VISA resource")
    parser.add_argument("--backend", default="", help="PyVISA backend, e.g. @py")
    args = parser.parse_args(argv)
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)
    c = Coordinator()
    if args.sim:
        bench = SimBench()
        c.register("generator", SignalGenerator(SimGenerator(bench)))
        c.register("meter", PowerMeter(SimPowerMeter(bench)))
    else:
        c.register("generator", SignalGenerator(SMA100B(args.generator, backend=args.backend)))
        c.register("meter", PowerMeter(U2021XA(args.meter, backend=args.backend)))
    win = Window(c, args)
    win.show()
    with loop:
        loop.run_forever()


if __name__ == "__main__":
    main()
