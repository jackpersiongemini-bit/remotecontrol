"""Запуск окна прибора: адрес из аргументов / ini окна / lab.json, пересоздание по APPLY.

Прибор окна открывает и закрывает координатор (``COORD.open_instrument`` / ``close_instrument``) - окно
получает готовый прибор координатора и о драйверах и транспорте не знает.
Журнал программы - в ``logs/visalab.log`` рядом с ini (``--log``), см. :mod:`visalab.applog`."""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
from pathlib import Path

from PyQt6 import sip
from PyQt6.QtCore import QSettings, QTimer
from PyQt6.QtWidgets import QApplication

from ..applog import close_logging, default_ini_path, default_log_path, setup_logging
from ..coord import COORD
from .instrument_window import saved_connection, saved_delay, saved_poll_pause
from .models import all_models
from .theme import apply_theme

__all__ = ["run_window", "run_windows", "remember_windows", "connection_for", "lab_entry"]

ROOT = Path(__file__).resolve().parents[2]
#: при выходе - сколько ждать, пока идущий сценарий вернёт приборы
QUIT_SCENARIO_WAIT_MS = 5000


def lab_entry(path: str, key: str) -> dict:
    """Запись прибора в lab.json ({address, model, delay}) или {}."""
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logging.getLogger("visalab").warning("не удалось прочитать %s: %s", p, exc)
        return {}
    entry = data.get(key, {}) if isinstance(data, dict) else {}
    return entry if isinstance(entry, dict) else {}


def run_window(window_cls, lab_key: str, doc: str = "", argv=None) -> int:
    """``window_cls`` - наследник InstrumentWindow; ``lab_key`` - запись прибора в lab.json."""
    return run_windows([(window_cls, lab_key)], doc, argv)


def _log_exception(kind, value, tb) -> None:
    """Ошибка в слоте Qt: в журнал, а не аварийный выход всей программы (так делает PyQt6 по умолчанию)."""
    logging.getLogger("visalab").error("необработанная ошибка", exc_info=(kind, value, tb))


def run_windows(specs, doc: str = "", argv=None, parser=None, show: bool | None = True, setup=None) -> int:
    """Несколько окон в одном процессе (окна видят приборы друг друга через координатор).

    ``specs`` - [(window_cls, lab_key)]; ``--address`` относится к первому окну. ``parser`` -
    готовый ArgumentParser (если обёртке нужны свои флаги). ``show=False`` - окна приборов создаются
    скрытыми (их показывает главное окно); ``show=None`` - как были при выходе (ini WINDOWS/<прибор>/VISIBLE,
    сначала скрыты). ``setup(opened, args, settings)`` - вызывается после
    создания окон (главное окно, стенд симуляторов); что вернёт - живёт до выхода."""
    ap = parser or argparse.ArgumentParser(description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--address", metavar="ADDR")
    ap.add_argument("--sim", action="store_true")
    ap.add_argument("--lab", default=str(ROOT / "lab.json"))
    ap.add_argument("--ini", default=str(default_ini_path()))
    ap.add_argument("--backend", default="")
    ap.add_argument("--latency", type=float, default=0.005, help="задержка симулятора, с")
    ap.add_argument("--no-connect", action="store_true")
    ap.add_argument("--log", metavar="FILE", help="журнал программы (по умолчанию logs/visalab.log рядом с ini)")
    args, _rest = ap.parse_known_args(argv)
    Path(args.ini).parent.mkdir(parents=True, exist_ok=True)
    log_file = setup_logging(args.log or default_log_path(args.ini))

    sys.excepthook = _log_exception
    app = QApplication.instance() or QApplication(sys.argv[:1])
    settings = QSettings(args.ini, QSettings.Format.IniFormat)
    apply_theme(str(settings.value("MAIN/THEME", "light", type=str) or "light"))
    opened: list[dict] = []
    for n, (window_cls, lab_key) in enumerate(specs):
        visible = settings.value(f"WINDOWS/{lab_key}/VISIBLE", False, type=bool) if show is None else show
        opened.append(_open(window_cls, lab_key, args, settings, args.address if n == 0 else None, visible,
                            auto_open=False))
        opened[-1]["lab_key"] = lab_key
    keep = setup(opened, args, settings) if setup else None  # noqa: F841 - держим ссылку до выхода
    if not args.no_connect:
        QTimer.singleShot(0, lambda: [
            cur["proxy"].open()
            for cur in opened
            if cur.get("proxy") is not None and not sip.isdeleted(cur["proxy"])
        ])

    app.aboutToQuit.connect(lambda: _quit(opened))
    prev_sigint = signal.getsignal(signal.SIGINT)
    sigint_timer: QTimer | None = None
    try:
        signal.signal(signal.SIGINT, lambda *_a: QTimer.singleShot(0, app.closeAllWindows))
        sigint_timer = QTimer()
        sigint_timer.setInterval(200)
        sigint_timer.timeout.connect(lambda: None)
        sigint_timer.start()
    except (ValueError, OSError):
        pass
    try:
        return app.exec()
    finally:
        if sigint_timer is not None:
            sigint_timer.stop()
        try:
            signal.signal(signal.SIGINT, prev_sigint)
        except (ValueError, OSError):
            pass
        logging.getLogger("visalab").info("выход")
        close_logging(log_file)


def _quit(opened: list[dict]) -> None:
    """Выход: сначала сценарии координатора возвращают приборы (генератор - ВЧ как было...), потом
    приборы закрываются параллельно."""
    COORD.stop_all(wait_ms=QUIT_SCENARIO_WAIT_MS)
    COORD.close_all([cur["proxy"] for cur in opened])


def remember_windows(opened: list[dict], settings: QSettings) -> None:
    """Запомнить, какие окна приборов открыты, и их размеры (вызывать ДО выхода: quit закрывает окна
    без closeEvent - размеры иначе не сохранились бы)."""
    for cur in opened:
        win = cur.get("win")
        if win is None or sip.isdeleted(win):
            continue
        if getattr(win, "_hosted_in_sections", False):
            continue
        visible = bool(win.isVisible())
        key = f"WINDOWS/{cur['lab_key']}/VISIBLE"
        if settings.value(key, None, type=bool) != visible or settings.value(key) is None:
            settings.setValue(key, visible)
        win.save_size()
    settings.sync()


def connection_for(window_cls, lab_key: str, lab_path: str, settings: QSettings, sim: bool = False,
                   cli_address: str | None = None) -> dict:
    """Как подключать прибор окна: {kind, address, model, delay}. Адрес - из аргумента, иначе выбранный в окне
    (ini, APPLY), иначе lab.json; ``sim`` - симулятор."""
    lab = lab_entry(lab_path, lab_key)
    saved = saved_connection(settings, window_cls.CONNECTION_GROUP)     # выбранное в окне (адрес -> APPLY)
    kind, model = saved["driver"] or window_cls.DEFAULT_KIND, saved["model"] or None
    delay = saved_delay(settings, window_cls.CONNECTION_GROUP)          # DLY на странице адреса
    if delay is None:
        delay = lab.get("delay")
    poll_pause = saved_poll_pause(settings, window_cls.CONNECTION_GROUP)  # POLL на странице адреса
    if poll_pause is None:
        poll_pause = lab.get("poll_pause")
    if sim:
        address = "sim"
    elif cli_address:
        address = cli_address
    elif saved["address"]:
        address = saved["address"]
    else:
        address = lab.get("address", "sim")
        model = model or lab.get("model")
    return {"kind": kind, "address": address, "model": model, "delay": delay, "poll_pause": poll_pause}


def _open(window_cls, lab_key: str, args, settings: QSettings, cli_address: str | None,
          show: bool = True, *, auto_open: bool = True) -> dict:
    """Открыть прибор (через координатор) и окно; по APPLY в окне - пересоздать. Возвращает {proxy, win}
    (обновляется; ``proxy`` - прибор координатора)."""
    conn = connection_for(window_cls, lab_key, args.lab, settings, args.sim, cli_address)
    kind, address, model, delay, poll_pause = conn["kind"], conn["address"], conn["model"], conn["delay"], conn["poll_pause"]
    current: dict = {}

    def build(kind: str, address: str, model: str | None, pos=None, visible: bool = True,
              connect: bool = True) -> None:
        proxy = COORD.open_instrument(kind, address, model=all_models(settings, kind).get(model) if model else None,
                                      delay=delay, backend=args.backend, latency=args.latency, poll_pause=poll_pause)
        win = window_cls(proxy, settings)
        win.reconnect_requested.connect(reconnect)
        if pos is not None:
            win.move(pos)
        if visible:
            win.show()
        current.update(proxy=proxy, win=win)
        if connect and not args.no_connect:
            proxy.open()

    def reconnect(kind: str, address: str, model: str) -> None:
        nonlocal delay, poll_pause
        old_proxy, old_win = current["proxy"], current["win"]
        hosted = bool(getattr(old_win, "_hosted_in_sections", False)) or callable(current.get("on_reconnected"))
        pos = None if hosted else old_win.pos()
        visible = False if hosted else old_win.isVisible()
        if not hosted:
            old_win.save_size()
        old_win.presets.save()
        old_win.hide()
        if hasattr(old_win, "cleanup"):
            old_win.cleanup()
        COORD.close_instrument(old_proxy)
        old_win.deleteLater()
        delay = saved_delay(settings, window_cls.CONNECTION_GROUP)
        poll_pause = saved_poll_pause(settings, window_cls.CONNECTION_GROUP)
        try:
            build(kind, address, model or None, pos, visible, connect=True)
            on_reconnected = current.get("on_reconnected")
            if callable(on_reconnected):
                on_reconnected(current["win"])
        except Exception:  # noqa: BLE001 - не оставлять в current удалённое окно
            current["win"] = None
            logging.getLogger("visalab").exception("ошибка пересоздания окна %s", window_cls.__name__)
            raise

    build(kind, address, model, None, show, connect=auto_open)
    return current
