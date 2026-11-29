"""Регрессионные тесты:
1. Отсутствие бесконечных циклов в _auto_bounds и _FloatingCardWindow.adjust_height.
2. Скрытие интерфейсных кнопок графиков (чипы PlotWidget, controls_bar GraphCard, кнопки _FloatingGraphWindow)
   до наведения мыши на окно графика.
3. Быстрый отказ подключения к неотвечающему прибору без зависания и без ожидания всех приборов.
4. Прямое отображение всех трасс из состояния VNA (мультиканал + state_recall) без скрытых трасс.
"""
from __future__ import annotations

import copy

import pytest
from PyQt6.QtCore import QEvent, QPoint, QPointF, QSettings
from PyQt6.QtGui import QEnterEvent

from conftest import attach
from visalab.coord import COORD, ActivityMonitor
from visalab.core import Trace
from visalab.drivers import KeysightPNA
from visalab.drivers.base import VISAInstrument
from visalab.front.graphs_window import GraphCard, GraphsWindow, _FloatingGraphWindow
from visalab.front.instruments_window import InstrumentsWindow
from visalab.front.plot_widget import PlotSeries, PlotWidget, _auto_bounds
from visalab.front.vna import VNAWindow
from visalab.instruments import InstrumentProxy
from visalab.sim import KeysightPNASim
from visalab.transport import PyVisaTransport, SimTransport, TransportError


# ============================================================ 1. Защита от бесконечных циклов
def test_auto_bounds_never_loops_on_tricky_ranges():
    """Кейс lo=-1.6, hi=7.3, divs=6 раньше вызывал бесконечный цикл while nice_hi < hi."""
    cases = [
        (-1.6, 7.3, 6),
        (-1.6, 7.3, 5),
        (-0.016, 0.073, 6),
        (-160.0, 730.0, 6),
        (-99.9, 0.1, 6),
        (-0.5, 0.5, 4),
        (0.0, 0.0, 6),
        (1e9, 1e9 + 1e-3, 5),
        (-1e-12, 1e-12, 6),
    ]
    for lo, hi, divs in cases:
        n_lo, n_hi = _auto_bounds(lo, hi, divs)
        assert n_hi > n_lo
        assert n_lo <= lo + 1e-9 * max(1.0, abs(lo), n_hi - n_lo)
        assert n_hi >= hi - 1e-9 * max(1.0, abs(hi), n_hi - n_lo)


def test_floating_card_window_layout_request_does_not_loop(qtbot, tmp_path):
    settings = QSettings(str(tmp_path / "iw.ini"), QSettings.Format.IniFormat)
    iw = InstrumentsWindow(settings, instruments=("VNA",))
    qtbot.addWidget(iw)
    iw.show()
    card = iw.cards["VNA"]
    iw.detach_card("VNA", QPoint(120, 120))
    fw = iw._floating_windows["VNA"]
    assert fw is not None
    # Многократные LayoutRequest не должны вызывать рекурсию или зависание
    for _ in range(10):
        fw.event(QEvent(QEvent.Type.LayoutRequest))
    qtbot.wait(50)
    assert fw.height() >= fw.minimumHeight()
    assert card is iw.cards["VNA"]
    fw.close()
    iw.close()


# ============================================================ 2. Кнопки графиков только при наведении
def _enter_event() -> QEnterEvent:
    return QEnterEvent(QPointF(10.0, 10.0), QPointF(10.0, 10.0), QPointF(10.0, 10.0))


def test_plot_widget_bottom_chips_hidden_until_hover(qtbot):
    pw = PlotWidget(empty_text="VNA")
    qtbot.addWidget(pw)
    pw.resize(520, 320)
    pw.show()
    pw.set_series([PlotSeries("1·S11", (1e9, 2e9, 3e9), (-10.0, -5.0, -15.0))])
    pw.set_y_range(-30.0, 0.0)        # ручной масштаб -> чип SCALE ×
    pw.store_memory()                 # память -> чип MEM ×
    pw.add_marker(2e9)                # маркер -> чип MK ×

    # Без наведения мыши чипы не рисуются и не имеют хит-боксов
    pw.set_hover_ui(False)
    pw.leaveEvent(QEvent(QEvent.Type.Leave))
    pw.grab()
    assert pw._chip_hits == []

    # При наведении на график чипы появляются
    pw.enterEvent(_enter_event())
    pw.grab()
    cids = {cid for _rect, cid, _lbl, _cb, _full, _acc in pw._chip_hits}
    assert any(c.startswith("scale") or c == "reset_scale" for c in cids) or len(cids) >= 3

    # После ухода мыши снова исчезают
    pw.leaveEvent(QEvent(QEvent.Type.Leave))
    pw.grab()
    assert pw._chip_hits == []
    pw.close()


def test_graph_card_and_floating_window_controls_hidden_until_hover(qtbot, tmp_path):
    settings = QSettings(str(tmp_path / "gw.ini"), QSettings.Format.IniFormat)
    for monolithic in (True, False):
        card = GraphCard("VNA", monolithic=monolithic, modes=("MAG", "SMITH"))
        qtbot.addWidget(card)
        card.resize(480, 300)
        card.show()
        qtbot.wait(20)

        assert card.controls_bar.isHidden()
        assert not card.plot._ui_buttons_visible()

        card.enterEvent(_enter_event())
        assert not card.controls_bar.isHidden()
        assert card.plot._ui_buttons_visible()

        card.leaveEvent(QEvent(QEvent.Type.Leave))
        assert card.controls_bar.isHidden()
        assert not card.plot._ui_buttons_visible()
        card.close()

    # Откреплённое окно графика
    card = GraphCard("VNA", monolithic=False, modes=("MAG", "SMITH"))
    fw = _FloatingGraphWindow(card, settings, 480, 300)
    qtbot.addWidget(fw)
    fw.show()
    qtbot.wait(20)

    assert all(w.isHidden() for w in fw._hover_controls)
    assert not card.plot._ui_buttons_visible()

    fw.enterEvent(_enter_event())
    assert all(not w.isHidden() for w in fw._hover_controls)
    assert card.plot._ui_buttons_visible()

    fw.leaveEvent(QEvent(QEvent.Type.Leave))
    assert all(w.isHidden() for w in fw._hover_controls)
    assert not card.plot._ui_buttons_visible()
    fw.close()


# ============================================================ 3. Быстрый отказ подключения при отсутствии ответа
def test_pyvisa_transport_fails_fast_when_host_unreachable(monkeypatch):
    """Если TCP-проверка reachable() говорит, что прибор не отвечает, PyVisaTransport.open()
    падает сразу, даже не создавая pyvisa.ResourceManager."""
    rm_called = False

    def fail_rm(*_args, **_kwargs):
        nonlocal rm_called
        rm_called = True
        raise AssertionError("ResourceManager не должен вызываться для недоступного хоста")

    import pyvisa
    monkeypatch.setattr(pyvisa, "ResourceManager", fail_rm)

    tr = PyVisaTransport("TCPIP0::192.0.2.254::inst0::INSTR")
    monkeypatch.setattr(tr, "reachable", lambda timeout_s=None: False)
    with pytest.raises(TransportError):
        tr.open()
    assert not rm_called


def test_visa_instrument_uses_short_connect_timeout_and_restores_working_timeout():
    """На время open()/*IDN? используется короткий CONNECT_TIMEOUT_MS, после чего возвращается TIMEOUT_MS."""
    seen_timeouts: list[int] = []

    class DummyTransport(SimTransport):
        def open(self):
            seen_timeouts.append(self.timeout_ms)
            super().open()

        def query(self, command: str) -> str:
            if command.strip() == "*IDN?":
                seen_timeouts.append(self.timeout_ms)
            return super().query(command)

    sim = KeysightPNASim(ports=4)
    tr = DummyTransport(sim)
    drv = KeysightPNA(tr)
    assert drv.TIMEOUT_MS > VISAInstrument.CONNECT_TIMEOUT_MS
    drv.open_connection()
    try:
        assert seen_timeouts and all(t == VISAInstrument.CONNECT_TIMEOUT_MS for t in seen_timeouts)
        assert tr.timeout_ms == drv.TIMEOUT_MS
    finally:
        drv.close_connection()


# ============================================================ 4. VNA: все трассы из состояния и state_recall
def test_vna_window_and_graphs_show_all_state_traces_and_recall(qtbot, tmp_path):
    sim = KeysightPNASim(ports=4)
    sim.meas = {
        "T1": {"s": "S11", "fmt": "MLOG", "ch": 1},
        "T2": {"s": "S21", "fmt": "MLOG", "ch": 1},
        "T3": {"s": "S12", "fmt": "MLOG", "ch": 2},
        "T4": {"s": "S41", "fmt": "MLOG", "ch": 2},
    }
    sim.stim(2)
    sim.windows[1] = {1: "T1", 2: "T2"}
    sim.windows[2] = {1: "T3", 2: "T4"}
    # Сохраняем двухканальное состояние, затем делаем reset() и кладём файл .csa обратно
    saved_state = copy.deepcopy((sim.c, sim.meas, sim.other, sim.windows))
    sim.reset()
    sim.files["multi.csa"] = saved_state
    assert list(sim.meas) == ["CH1_S11_1"]

    proxy = attach(InstrumentProxy(KeysightPNA, SimTransport(sim)))
    settings = QSettings(str(tmp_path / "vna_multi.ini"), QSettings.Format.IniFormat)
    win = VNAWindow(proxy, settings)
    COORD.links.add(proxy)
    mon = ActivityMonitor()
    gw = GraphsWindow(settings, mon)
    qtbot.addWidget(win)
    qtbot.addWidget(gw)
    try:
        with qtbot.waitSignal(proxy.sync_done, timeout=5000):
            proxy.open()
        te = win.trace_editor
        qtbot.waitUntil(lambda: [b.text() for b in te.chips.buttons()] == ["MLOG\n1·S11"], timeout=5000)

        # Вызываем сохранённое двухканальное состояние -> все 4 трассы сразу появляются без скрытых VL_*
        proxy.action("state_recall", "multi")
        qtbot.waitUntil(
            lambda: [b.text() for b in te.chips.buttons()]
            == ["MLOG\n1·S11", "MLOG\n1·S21", "MLOG\n2·S12", "MLOG\n2·S41"]
            and len(mon.vna_traces(proxy)) == 4,
            timeout=5000,
        )
        assert not any(n.startswith("VL_") for n in sim.meas)
        assert set(sim.meas) == {"T1", "T2", "T3", "T4"}
        assert [lbl for lbl, _tr in mon.vna_traces(proxy)] == [
            "1·S11 MLOG", "1·S21 MLOG", "2·S12 MLOG", "2·S41 MLOG",
        ]
    finally:
        mon.stop()
        COORD.links.remove(proxy)
        gw.close()
        win.cleanup()
        proxy.shutdown()
