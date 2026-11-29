"""Слой 2: контракт драйвера - базовый класс ``VISAInstrument`` (замена VISAClass).

Принципы
--------
* Один прибор = один объект ``VISAInstrument`` = один собственный ``QThread``.
  Транспорт трогается ТОЛЬКО из этого потока, поэтому блокировки не нужны:
  очередь событий Qt сама сериализует все операции.
* Методы драйвера напрямую никто не вызывает. Слой выше (абстрактный прибор,
  :class:`~visalab.instruments.InstrumentProxy`) шлёт сигналы-запросы, драйвер отвечает
  сигналами-событиями. Сигналы у каждого экземпляра свои, никакой глобальной шины с
  фильтрацией по адресу. Вниз драйвер говорит только с транспортом (:mod:`visalab.transport`).
* Любой слот защищён: исключение не роняет приложение (PyQt6 по умолчанию
  вызывает qFatal на необработанном исключении в слоте), а превращается в сигнал.
* При подключении ничего не сбрасывается (*RST только отдельным действием):
  читаем текущее состояние прибора.
* Ошибки прибора проверяются через стандартную модель IEEE 488.2:
  STB (serial poll) -> бит ESB -> *ESR? -> очередь ошибок прибора.
* Связь пропала (или прибор был выключен при подключении) - прибор переподключается сам, с растущими
  паузами (``RECONNECT_DELAYS_S``), пока его не отключат (``close_connection``). Попытки не засоряют
  журнал: в нём первая ошибка и одна строка о переподключении.

Как написать драйвер нового прибора
-----------------------------------
1. Унаследоваться от ``VISAInstrument``, задать ``NAME`` и ``PROFILE`` (класс прибора,
   см. ``visalab/profiles.py``). Ключи и действия - только из профиля или ``x.*``.
2. Реализовать ``build_params()`` (список :class:`Param`) и при необходимости
   ``build_actions()``.
3. Если прибор возвращает несколько параметров одним запросом - ``read_group()``.
4. Если перед командой нужно выбрать канал - ``select_channel()``.
5. Если у прибора своя очередь ошибок - ``read_error_queue()``.
6. Написать симулятор в ``visalab/sim`` и тесты.
"""
from __future__ import annotations

import functools
import logging
import math
import time
import traceback
from typing import Any, Callable, Iterable

from PyQt6.QtCore import QCoreApplication, QObject, QThread, QTimer, pyqtSignal, pyqtSlot

from ..core.params import Action, ConnectionState, Param, PStatus
from ..core.profile import Profile
from ..core.units import parse_number
from ..transport import Transport, TransportError, TransportNotSupported, TransportTimeout, strip_response_header

log = logging.getLogger(__name__)

__all__ = ["VISAInstrument", "InstrumentError", "ESR_BITS"]

#: Биты Standard Event Status Register (IEEE 488.2)
ESR_BITS = {
    0: ("OPC", "операция завершена"),
    1: ("RQC", "запрос управления"),
    2: ("QYE", "ошибка запроса (данные потеряны)"),
    3: ("DDE", "аппаратная ошибка прибора"),
    4: ("EXE", "ошибка исполнения (параметр вне диапазона или недопустим)"),
    5: ("CME", "ошибка команды (синтаксис)"),
    6: ("URQ", "запрос пользователя"),
    7: ("PON", "включение питания"),
}
STB_EAV = 0x04   # в очереди ошибок что-то есть (SCPI-99)
STB_MAV = 0x10   # в выходном буфере есть данные
STB_ESB = 0x20   # сработал разрешённый бит ESR


class InstrumentError(Exception):
    """Прибор сообщил об ошибке в ответ на команду."""


def guarded(fn: Callable) -> Callable:
    """Слот, который никогда не пробрасывает исключение в цикл событий Qt."""

    @functools.wraps(fn)
    def wrapper(self: "VISAInstrument", *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except TransportError as exc:
            try:
                self._on_transport_error(exc)
            except Exception as err:  # noqa: BLE001 - ошибка при обработке обрыва не должна ронять поток
                log.exception("%s: ошибка при обработке обрыва в %s", self.NAME, fn.__name__)
                self.comm_error.emit(f"{fn.__name__}: {err}")
        except Exception as exc:  # noqa: BLE001 - последний рубеж
            log.exception("%s: ошибка в %s", self.NAME, fn.__name__)
            self.comm_error.emit(f"{fn.__name__}: {exc}\n{traceback.format_exc(limit=3)}")
    return wrapper


class VISAInstrument(QObject):
    # ------------------------------------------------------------ метаданные
    NAME: str = "Generic SCPI"
    #: профиль класса приборов (внешний контракт). Драйвер, не соответствующий
    #: профилю, не создаётся (ProfileError) - так «чёрный ящик» проверяется всегда.
    PROFILE: Profile | None = None
    #: прибор повторяет заголовок команды в ответе ("*ESR 1") - снимать его
    STRIP_RESPONSE_HEADER: bool = False
    #: маска *ESE: QYE|DDE|EXE|CME
    ESE_MASK: int = 0x3C
    POLL_INTERVAL_MS: int = 500
    TIMEOUT_MS: int = 2000
    #: короткий таймаут на начальное подключение (open + *IDN?), мс — не ждать молчащий прибор
    CONNECT_TIMEOUT_MS: int = 2000
    #: сколько подряд неудачных опросов считать обрывом связи
    MAX_POLL_FAILURES: int = 3
    #: проверять ошибки прибора сразу после каждой записи пользователя
    CHECK_AFTER_WRITE: bool = True
    #: минимальная пауза между обращениями к прибору, с (между любыми write/query и опросом статуса),
    #: от конца предыдущего обмена. Пауза выдерживается в потоке прибора, GUI при этом не блокируется.
    COMMAND_DELAY_S: float = 0.0
    #: сколько раз отправлять запись, если обратное чтение показало прежнее значение без ошибки
    #: (прибор команду потерял). 1 - не повторять.
    WRITE_ATTEMPTS: int = 1
    #: команда SCPI очереди ошибок (None - у прибора её нет)
    ERROR_QUERY: str | None = "SYST:ERR?"
    #: автоподключение после обрыва связи / неудачного подключения: паузы перед попытками, с
    #: (последняя - дальше всё время). Пусто - не переподключаться.
    RECONNECT_DELAYS_S: tuple[float, ...] = (2.0, 5.0, 10.0, 30.0)

    # ------------------------------------------- сигналы: прибор -> GUI
    state_changed = pyqtSignal(object)            # ConnectionState
    identified = pyqtSignal(str)                  # ответ *IDN?
    param_updated = pyqtSignal(str, object)       # key, значение
    param_status = pyqtSignal(str, object, str)   # key, PStatus, сообщение
    instrument_error = pyqtSignal(int, str)       # ошибка из прибора
    comm_error = pyqtSignal(str)                  # ошибка связи/программы
    scpi_log = pyqtSignal(str, str)               # направление (">>"/"<<"), текст
    action_done = pyqtSignal(str, object)         # имя действия, результат
    sync_done = pyqtSignal()
    raw_response = pyqtSignal(str, str)           # запрос, ответ (консоль)
    #: связи нет, прибор переподключится сам через столько секунд; 0 - не ждём (подключён или отключён)
    reconnect_pending = pyqtSignal(float)

    @property
    def address(self) -> str:
        """VISA-адрес прибора (строка транспорта)."""
        return self.transport.address

    @property
    def timeout_ms(self) -> int:
        """Сколько может длиться один запрос к прибору, мс (таймаут транспорта)."""
        return int(getattr(self.transport, "timeout_ms", 2000) or 2000)

    def __init__(self, transport: Transport, parent: QObject | None = None,
                 command_delay_s: float | None = None, read_pause_s: float | None = None):
        super().__init__(parent)
        self.transport = transport
        self.command_delay_s = self.COMMAND_DELAY_S if command_delay_s is None else float(command_delay_s)
        default_pause = max(0.05, self.POLL_INTERVAL_MS / 1000.0)
        self.read_pause_s = default_pause if read_pause_s is None else max(0.05, float(read_pause_s))
        self._last_io = 0.0
        self._params: dict[str, Param] = {p.key: p for p in self.build_params()}
        self._actions: dict[str, Action] = {a.name: a for a in self.build_actions()}
        if self.PROFILE is not None:
            self.PROFILE.check(self._params, self._actions, self.channels, who=self.NAME)
        self._values: dict[str, Any] = {}
        self._state = ConnectionState.DISCONNECTED
        self._pending: dict[str, Any] = {}
        self._flush_scheduled = False
        self._poll_failures = 0
        self._quiet = False            # не логировать трафик опроса
        self.log_polling = False
        self.idn = ""
        self.opc_latched = False       # см. read_esr()
        self._opc_pending = False      # arm_opc() послан, окончание ещё не поймано
        #: ключи, на запрос которых прибор ответил ошибкой команды и не ответил (нет у этой модели/опции)
        self._no_answer: set[str] = set()
        #: ключи, которые при последнем чтении не прочитались (нет ответа, ответ не распознан)
        self._read_failed: set[str] = set()
        self._resyncing = False
        self._stopping = False         # кооперативный флаг остановки потока (устанавливает InstrumentProxy)
        self._timer = QTimer(self)     # переедет в поток вместе с self
        self._timer.setSingleShot(True)
        self._timer.setInterval(self._effective_poll_ms())
        self._timer.timeout.connect(self._on_poll)
        # автоподключение
        self.auto_reconnect = True
        self._want_connected = False   # подключили (open) и не отключали (close)
        self._reconnects = 0           # попыток подряд: пауза растёт
        self._retry_pending = False    # связи нет, ждём следующую попытку
        self._auto_attempt = False     # идёт автоматическая попытка: её ошибки в журнал не повторять
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._retry)

    # ================================================ описание (переопределять)
    def build_params(self) -> Iterable[Param]:
        return []

    def build_actions(self) -> Iterable[Action]:
        return [Action("reset", "Сброс *RST", confirm="Сбросить прибор к заводским настройкам?")]

    @property
    def channels(self) -> int:
        """Число каналов (для раскрытия ``ch{n}.*`` профиля)."""
        return 1

    @property
    def capabilities(self) -> frozenset[str]:
        """Какие ключи профиля этот прибор поддерживает."""
        if self.PROFILE is None:
            return frozenset()
        return frozenset(self.PROFILE.expand(self.channels)) & frozenset(self._params)

    @property
    def params(self) -> dict[str, Param]:
        return self._params

    @property
    def actions(self) -> dict[str, Action]:
        return self._actions

    @property
    def state(self) -> ConnectionState:
        return self._state

    # ================================================== низкоуровневый обмен
    # Вызывать только из потока прибора (из слотов и хуков).
    def _pace(self) -> None:
        """Выдерживает command_delay_s с момента предыдущего обращения к прибору."""
        if self.command_delay_s > 0:
            wait = self._last_io + self.command_delay_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)

    def write(self, command: str) -> None:
        if not self._quiet:
            self.scpi_log.emit(">>", command)
        self._pace()
        try:
            self.transport.write(command)
        finally:
            self._last_io = time.monotonic()

    def query(self, command: str) -> str:
        if not self._quiet:
            self.scpi_log.emit(">>", command)
        self._pace()
        try:
            answer = self.transport.query(command).strip()
        finally:
            self._last_io = time.monotonic()
        if self.STRIP_RESPONSE_HEADER:
            answer = strip_response_header(answer)
        if not self._quiet:
            self.scpi_log.emit("<<", answer)
        return answer

    def query_binary_floats(self, command: str, datatype: str = "d", big_endian: bool = True) -> list[float]:
        """Запрос двоичного блока IEEE 488.2 float32 (``"f"``) или float64 (``"d"``); в журнал - только число значений."""
        if not self._quiet:
            self.scpi_log.emit(">>", command)
        self._pace()
        try:
            values = self.transport.query_binary_floats(command, datatype=datatype, big_endian=big_endian)
        finally:
            self._last_io = time.monotonic()
        if not self._quiet:
            self.scpi_log.emit("<<", f"<{len(values)} points>")
        return values

    def query_float_block(self, command: str) -> list[float]:
        """Запрос двоичного блока float32 (трасса); в журнал - только число точек."""
        return self.query_binary_floats(command, datatype="f", big_endian=True)

    def query_float(self, command: str) -> float:
        return parse_number(self.query(command))

    def query_int(self, command: str) -> int:
        return int(round(parse_number(self.query(command))))

    # ======================================================== хуки драйвера
    def on_connected(self) -> None:
        """Настройка после открытия (без *RST). По умолчанию - ничего."""

    def on_disconnecting(self) -> None:
        """Перед закрытием (например, вернуть прибор в LOCAL)."""

    def check_identity(self, idn: str) -> None:
        """Хук после *IDN?. По умолчанию ничего не проверяет: модель задаётся явно в конфиге."""

    def select_channel(self, channel: int) -> None:
        """Выбор канала перед канальной командой (по умолчанию не нужен)."""

    def read_group(self, group: str) -> dict[str, Any]:
        """Читает групповой запрос и возвращает {key: значение}."""
        raise NotImplementedError(f"{self.NAME}: группа {group!r} не реализована")

    def write_param(self, spec: Param, value: Any) -> None:
        """Отправка значения. Переопределить для нестандартных параметров."""
        if spec.channel is not None:
            self.select_channel(spec.channel)
        self.write(spec.write.format(value=spec.to_scpi(value)))

    def read_param_raw(self, spec: Param) -> Any:
        """Чтение одиночного параметра (не группы)."""
        if spec.query is None:
            raise NotImplementedError(f"{spec.key}: нет query")
        if spec.channel is not None:
            self.select_channel(spec.channel)
        return spec.from_scpi(self.query(spec.query))

    def is_triggered_mode(self) -> bool:
        """True, если прибор ждёт внешний/уровневый/ручной запуск или однократное измерение:
        в этом режиме пауза непрерывного чтения не замедляет ожидание сигнала окончания."""
        return False

    def _effective_poll_ms(self) -> int:
        user_ms = max(50, int(round(self.read_pause_s * 1000)))
        if self.is_triggered_mode():
            return max(50, min(int(self.POLL_INTERVAL_MS), user_ms))
        return user_ms

    def _sync_poll_timer(self) -> None:
        ms = self._effective_poll_ms()
        self._timer.setInterval(ms)
        if self._state is ConnectionState.CONNECTED and not self._stopping and self._timer.isActive():
            self._timer.start(ms)

    def _schedule_next_poll(self) -> None:
        if not self._stopping and self._state is ConnectionState.CONNECTED:
            self._timer.start(self._effective_poll_ms())

    def poll(self) -> None:
        """Периодическая задача. По умолчанию читает параметры с poll=True."""
        self._read_keys([k for k, p in self._params.items() if p.poll])

    def read_error_queue(self) -> list[tuple[int, str]]:
        """Вычитывает очередь ошибок SCPI (``SYST:ERR?``) до кода 0."""
        if not self.ERROR_QUERY:
            return []
        errors = []
        for _ in range(32):  # защита от бесконечного цикла
            raw = self.query(self.ERROR_QUERY)
            code_txt, _, msg = raw.partition(",")
            try:
                code = int(parse_number(code_txt))
            except ValueError:
                errors.append((-1, raw))
                break
            if code == 0:
                break
            errors.append((code, msg.strip().strip('"')))
        return errors

    def run_custom_action(self, name: str, args: tuple) -> Any:
        """Действия драйвера. Базовый класс знает только reset."""
        if name == "reset":
            self.write("*RST")
            self.query("*OPC?")
            self._sync_all()
            return None
        raise KeyError(f"{self.NAME}: неизвестное действие {name!r}")

    # ===================================================== слоты (из GUI)
    @pyqtSlot()
    @guarded
    def open_connection(self) -> None:
        self._want_connected = True
        self._retry_timer.stop()
        if self._state is ConnectionState.CONNECTED:
            return
        self._set_state(ConnectionState.CONNECTING)
        try:
            self._connect()
        except TransportError:
            raise                    # guarded -> _on_transport_error: ERROR и автоподключение
        except Exception:
            # Ошибка программы при подключении (ответ прибора не разобран...): не «вечное подключение» -
            # ERROR и ресурс закрыт. Переподключаться бессмысленно: ошибка повторится.
            self._cancel_retry()
            self._close(ConnectionState.ERROR, graceful=False)
            raise
        self._poll_failures = 0
        restored = self._reconnects > 0
        self._reconnects = 0
        self._auto_attempt = False   # подключился: ошибки чтения дальше - как обычно, в журнал окна
        self._set_state(ConnectionState.CONNECTED)
        if restored:
            log.warning("%s: связь восстановлена (%s)", self.transport.address, self.NAME)
        self._cancel_retry()
        self._schedule_next_poll()   # до чтения: если прибор не ответит на что-то при чтении, опрос всё равно идёт
        self._sync_all()

    def _connect(self) -> None:
        self._no_answer.clear()
        self._read_failed.clear()
        self._opc_pending = False
        self.opc_latched = False
        connect_timeout = min(self.TIMEOUT_MS, self.CONNECT_TIMEOUT_MS)
        self.transport.timeout_ms = connect_timeout
        self.transport.open()
        try:
            self.transport.clear()
        except TransportError:
            pass  # не все интерфейсы поддерживают device clear
        self.idn = self.query("*IDN?")
        self.transport.timeout_ms = self.TIMEOUT_MS
        self.check_identity(self.idn)
        self.identified.emit(self.idn)
        self.write("*CLS")
        self.write(f"*ESE {self.ESE_MASK}")
        self.on_connected()

    @pyqtSlot()
    @guarded
    def close_connection(self) -> None:
        self._want_connected = False
        self._cancel_retry()
        self._close(ConnectionState.DISCONNECTED, graceful=True)

    @pyqtSlot()
    @guarded
    def sync_all(self) -> None:
        self._require_connected()
        self._sync_all()

    @pyqtSlot(str, object)
    @guarded
    def set_param(self, key: str, value: Any) -> None:
        """Запрос записи. Повторные запросы до отправки схлопываются в последний."""
        self._pending[key] = value
        if not self._flush_scheduled:
            self._flush_scheduled = True
            QTimer.singleShot(0, self._flush_pending)

    @pyqtSlot(str)
    @guarded
    def read_param(self, key: str) -> None:
        self._require_connected()
        self._read_keys([key])

    @pyqtSlot(str, object)
    @guarded
    def run_action(self, name: str, args: Any = ()) -> None:
        self._require_connected()
        args = tuple(args) if isinstance(args, (list, tuple)) else (args,)
        result = self.run_custom_action(name, args)
        self._check_errors(context=name)
        self.action_done.emit(name, result)

    @pyqtSlot(str)
    @guarded
    def raw_write(self, command: str) -> None:
        self._require_connected()
        self.write(command)
        self._check_errors(context=command)

    @pyqtSlot(str)
    @guarded
    def raw_query(self, command: str) -> None:
        self._require_connected()
        self.raw_response.emit(command, self.query(command))

    @pyqtSlot(int)
    @guarded
    def set_poll_interval(self, ms: int) -> None:
        val = max(50, int(ms))
        self.read_pause_s = val / 1000.0
        self._sync_poll_timer()

    @pyqtSlot(float)
    @guarded
    def set_read_pause(self, seconds: float) -> None:
        """Пауза между считываниями в непрерывном режиме, с (минимум 50 мс)."""
        val = float(seconds)
        if not math.isfinite(val) or val < 0:
            raise ValueError(f"недопустимая пауза считывания: {seconds!r}")
        self.read_pause_s = max(0.05, val)
        self._sync_poll_timer()

    @pyqtSlot(float)
    @guarded
    def set_command_delay(self, seconds: float) -> None:
        val = float(seconds)
        if not math.isfinite(val):
            raise ValueError(f"недопустимая пауза: {seconds!r}")
        self.command_delay_s = max(0.0, val)

    @pyqtSlot(bool)
    def set_log_polling(self, on: bool) -> None:
        self.log_polling = bool(on)

    @pyqtSlot(bool)
    def set_auto_reconnect(self, on: bool) -> None:
        """Переподключаться ли самому после обрыва связи (проверка стенда - нет: ей нужна сама ошибка)."""
        self.auto_reconnect = bool(on)
        if not on:
            self._cancel_retry()

    @pyqtSlot()
    def shutdown(self) -> None:
        """Закрыть ресурс и завершить поток. Вызывается прокси при закрытии окна."""
        self._want_connected = False
        self._cancel_retry()
        try:
            self._close(ConnectionState.DISCONNECTED, graceful=True)
        except Exception:  # noqa: BLE001
            log.exception("%s: shutdown", self.NAME)
        thread = self.thread()
        if thread is not QThread.currentThread() or thread is None:
            return
        app = QCoreApplication.instance()
        if app is not None and app.thread() is not thread:
            self.moveToThread(app.thread())     # удалять воркер будет GUI-поток (см. InstrumentProxy)
        thread.quit()

    # ===================================================== внутренняя логика
    def _set_state(self, state: ConnectionState) -> None:
        if state is not self._state:
            self._state = state
            self.state_changed.emit(state)

    def _require_connected(self) -> None:
        if self._state is not ConnectionState.CONNECTED:
            raise TransportError(f"{self.NAME}: прибор не подключён")

    def on_closed(self) -> None:
        """Хук после любого закрытия (включая обрыв связи) — сбросить летучие флаги драйвера."""

    def _close(self, state: ConnectionState, graceful: bool) -> None:
        self._timer.stop()
        self._pending.clear()
        if graceful and self.transport.is_open and self._state is ConnectionState.CONNECTED:
            try:
                self.on_disconnecting()
            except Exception:  # noqa: BLE001 - отключение не должно падать при выключенном приборе
                pass
        try:
            self.transport.close()
        except Exception:  # noqa: BLE001
            log.debug("%s: ошибка при закрытии транспорта", self.NAME, exc_info=True)
        self._opc_pending = False
        self.opc_latched = False
        self._read_failed.clear()
        try:
            self.on_closed()
        except Exception:  # noqa: BLE001
            pass
        for key in list(self._values):
            self.param_status.emit(key, PStatus.UNKNOWN, "")
        self._values.clear()
        self._set_state(state)

    def _on_transport_error(self, exc: TransportError, recover: bool = True) -> None:
        """Ошибка связи. Таймаут у подключённого прибора - сначала восстановить обмен (прибор мог
        не ответить на одну команду: нет у модели, ошибка в консоли, долго считал); рвать связь,
        только если прибор не отвечает и после этого."""
        if self._auto_attempt:
            log.info("%s: переподключение не удалось: %s", self.transport.address, exc)
        else:
            self.comm_error.emit(str(exc))
        if recover and isinstance(exc, TransportTimeout) and self._state is ConnectionState.CONNECTED \
                and self._try_resync():
            return
        if self._state in (ConnectionState.CONNECTED, ConnectionState.CONNECTING):
            self._close(ConnectionState.ERROR, graceful=False)
            self._schedule_reconnect()

    # ---- автоподключение ----
    def _schedule_reconnect(self) -> None:
        if not (self._want_connected and self.auto_reconnect and self.RECONNECT_DELAYS_S):
            return
        delays = self.RECONNECT_DELAYS_S
        delay = float(delays[min(self._reconnects, len(delays) - 1)])
        if not self._retry_pending:
            self._retry_pending = True
            log.warning("%s: нет связи, переподключение автоматически", self.transport.address)
            self.comm_error.emit("переподключение автоматически, пока прибор не ответит (выключатель - отменить)")
        self._reconnects += 1
        self._retry_timer.start(max(1, int(delay * 1000)))
        self.reconnect_pending.emit(delay)

    def _cancel_retry(self) -> None:
        self._retry_timer.stop()
        self._reconnects = 0
        if self._retry_pending:
            self._retry_pending = False
            self.reconnect_pending.emit(0.0)

    @pyqtSlot()
    def _retry(self) -> None:
        if self._stopping or not self._want_connected or self._state is ConnectionState.CONNECTED:
            return
        try:
            reachable = self.transport.reachable()
        except Exception:  # noqa: BLE001 - проверка - только подсказка
            reachable = True
        if not reachable:          # LAN: узел не отвечает - не ждать долгого open библиотеки VISA
            log.info("%s: не отвечает, следующая попытка позже", self.transport.address)
            self._schedule_reconnect()
            return
        self._auto_attempt = True
        try:
            self.open_connection()
        except Exception:  # noqa: BLE001 - последняя защита слота таймера
            log.exception("%s: ошибка при автопереподключении", self.NAME)
            self._schedule_reconnect()
        finally:
            self._auto_attempt = False

    # ---- восстановление обмена после таймаута ----
    # Реальный прибор, не ответивший вовремя, может ответить позже: тогда каждый следующий запрос
    # читает ответ на предыдущий (сдвиг). А на запрос, которого у модели нет (ошибка -113), прибор
    # не отвечает вовсе. Симуляторы такого не делают, поэтому это проверяется отдельно (SimTransport.late).
    RESYNC_ATTEMPTS = 3

    def _try_resync(self) -> bool:
        """Выбросить опоздавшие ответы и убедиться по ``*IDN?``, что обмен снова верный.
        ``*IDN?`` (а не ``*OPC?``) - потому что ``*OPC?`` ждёт конца идущей развёртки."""
        if self._resyncing or self._stopping:
            return False
        self._resyncing = True
        quiet, self._quiet = self._quiet, True
        try:
            for attempt in range(self.RESYNC_ATTEMPTS):
                if self._stopping:
                    return False
                if attempt == 1:                       # не помогло - device clear (сбрасывает буферы прибора)
                    try:
                        self.transport.clear()
                    except TransportError:
                        pass
                self.transport.discard_input()
                try:
                    answer = self.query("*IDN?")
                except TransportTimeout:
                    continue
                if not self.idn or answer == self.idn:
                    log.warning("%s: обмен восстановлен после таймаута", self.transport.address)
                    self.after_resync(cleared=attempt >= 1)
                    return True
            return False
        except Exception as exc:  # noqa: BLE001 - любая ошибка VISA/ОС при выключении прибора -> обрыв, не краш
            log.warning("%s: восстановить обмен не удалось: %s", self.transport.address, exc)
            return False
        finally:
            self._quiet = quiet
            self._resyncing = False

    def after_poll_timeout(self) -> None:
        """Хук: опрос прервался таймаутом, обмен восстановлен (например, перезапустить развёртки)."""

    def after_resync(self, cleared: bool) -> None:
        """Хук после восстановления обмена. Device clear (``cleared``) отменяет ожидание ``*OPC``
        (IEEE 488.2) - взвести его снова, иначе конец идущей развёртки не будет пойман никогда."""
        if self._opc_pending and cleared:
            self.write("*OPC")

    def _publish(self, key: str, value: Any) -> None:
        self._values[key] = value
        self.param_updated.emit(key, value)

    def _read_keys(self, keys: Iterable[str]) -> None:
        """Читает набор ключей: каждая группа запрашивается один раз."""
        groups_done: set[str] = set()
        for key in keys:
            if self._stopping:
                return
            spec = self._params[key]
            if spec.group:
                if spec.group in groups_done:
                    continue
                groups_done.add(spec.group)
                try:
                    result = self.read_group(spec.group)
                except ValueError as exc:
                    for k, p in self._params.items():
                        if p.group == spec.group:
                            self._read_failed.add(k)
                            self.param_status.emit(k, PStatus.ERROR, f"ответ не распознан: {exc}")
                    continue
                except TransportTimeout as exc:
                    self._read_failed.add(key)
                    self._no_reply(key, exc)
                    continue
                for k, p in self._params.items():
                    if p.group != spec.group:
                        continue
                    # Нет в ответе = не применимо в текущем режиме (например DUTY у синуса).
                    v = result.get(k)
                    if v is not None or self._values.get(k) is not None or k not in self._values:
                        self._publish(k, v)
            else:
                if key in self._no_answer:
                    continue
                try:
                    self._publish(key, self.read_param_raw(spec))
                except ValueError as exc:   # прибор вернул непонятное
                    self._read_failed.add(key)
                    self.param_status.emit(key, PStatus.ERROR, f"ответ не распознан: {exc}")
                except TransportTimeout as exc:
                    self._read_failed.add(key)
                    self._no_reply(key, exc)

    def _no_reply(self, key: str, exc: TransportTimeout) -> None:
        """Прибор не ответил на чтение ключа: восстановить обмен (иначе - обрыв связи) и, если прибор
        сообщил об ошибке команды (-1xx: такой команды у модели / опции нет), больше ключ не читать."""
        if not self._try_resync():
            raise exc
        errors = self._check_errors(context=key)
        if any(-199 <= code <= -100 for code, _ in errors):
            self._no_answer.add(key)
            self.param_status.emit(key, PStatus.ERROR, "прибор не поддерживает (нет у модели или опции)")
        else:
            self.param_status.emit(key, PStatus.ERROR, f"нет ответа: {exc}")

    def _sync_all(self) -> None:
        self._read_keys(list(self._params))
        self._check_errors(context="sync")
        self.sync_done.emit()

    def _flush_pending(self) -> None:
        self._flush_scheduled = False
        try:
            self._require_connected()
        except TransportError as exc:
            for key in list(self._pending):
                self.param_status.emit(key, PStatus.ERROR, str(exc))
            self._pending.clear()
            return
        while self._pending and not self._stopping:
            key = next(iter(self._pending))          # в порядке запросов (форма до частоты и т.п.)
            value = self._pending.pop(key)
            try:
                self._apply(key, value)
            except TransportError as exc:
                # запись не подтверждена: статус ERROR (иначе ключ навсегда «пишется», а сценарий
                # координатора ждёт его до таймаута); остальные записи - дальше, если связь восстановлена
                self.param_status.emit(key, PStatus.ERROR, str(exc))
                rest = list(self._pending)
                try:
                    self._on_transport_error(exc)
                except Exception as err:  # noqa: BLE001
                    log.exception("%s: ошибка при обработке обрыва на записи %s", self.NAME, key)
                    self.comm_error.emit(f"запись {key}: {err}")
                if self._state is not ConnectionState.CONNECTED:
                    for k in rest:
                        self.param_status.emit(k, PStatus.ERROR, str(exc))
                    self._pending.clear()
                    return
            except Exception as exc:  # noqa: BLE001
                log.exception("%s: запись %s", self.NAME, key)
                self.param_status.emit(key, PStatus.ERROR, str(exc))

    def validate_param(self, spec: Param, value: Any) -> Any:
        """Проверка значения перед записью. Переопределить для динамических границ."""
        return spec.validate(value)

    def _apply(self, key: str, value: Any) -> None:
        spec = self._params.get(key)
        if spec is None:
            raise KeyError(f"{self.NAME}: нет параметра {key!r}")
        if spec.readonly:
            self.param_status.emit(key, PStatus.INVALID, "параметр только для чтения")
            return
        try:
            value = self.validate_param(spec, value)
        except (ValueError, TypeError) as exc:
            self.param_status.emit(key, PStatus.INVALID, str(exc))
            self._read_keys([key])  # вернуть GUI фактическое значение
            return
        self.param_status.emit(key, PStatus.WRITING, "")
        attempts = max(1, int(self.WRITE_ATTEMPTS))
        for attempt in range(1, attempts + 1):
            before = self._values.get(key)
            self.write_param(spec, value)
            errors = self._check_errors(context=key) if self.CHECK_AFTER_WRITE else []
            self._read_failed.discard(key)
            self._read_keys([key, *spec.also_read])      # обратное чтение
            actual = self._values.get(key)
            # прибор ответил прежним значением и ошибки не было - команда потерялась: отправить ещё раз
            lost = (attempt < attempts and not errors and key not in self._no_answer
                    and key not in self._read_failed and before is not None
                    and not spec.same(value, actual) and spec.same(before, actual))
            if not lost:
                break
            log.warning("%s: %s = %s не применилось (прибор показывает %s), повтор %d/%d",
                        self.transport.address, key, value, actual, attempt + 1, attempts)
        if errors:
            self.param_status.emit(key, PStatus.ERROR, "; ".join(m for _, m in errors))
        elif key in self._no_answer:                 # не читается у модели: подтвердить нечем
            self.param_status.emit(key, PStatus.ERROR, "не подтверждено: прибор не отвечает на чтение")
        elif key in self._read_failed:
            # обратное чтение не удалось (статус ERROR уже отправлен) - это не «прибор округлил»
            pass
        elif spec.same(value, actual):
            self.param_status.emit(key, PStatus.WRITTEN, "")
            self.after_write(spec, actual)
        else:
            self.param_status.emit(key, PStatus.COERCED, f"запрошено {value}, установлено {actual}")
            self.after_write(spec, actual)

    def after_write(self, spec: Param, value: Any) -> None:
        """Хук: значение записано и подтверждено обратным чтением (WRITTEN или COERCED), ``value`` -
        что теперь в приборе. Например, SDG выравнивает здесь фазы каналов (EQPHASE)."""

    def read_esr(self) -> int:
        """*ESR? (регистр при чтении сбрасывается). Бит OPC запоминается в ``opc_latched``,
        чтобы ожидание ``*OPC`` драйвером не терялось из-за проверки ошибок после записи."""
        esr = self.query_int("*ESR?")
        if esr & 0x01:
            self.opc_latched = True
        return esr

    # ---- однократное измерение с ожиданием окончания без блокировки потока ----
    # INIT (и многие измерительные команды) - перекрываемые: *OPC после них взводит бит OPC
    # в ESR, когда измерение закончилось. Драйвер взводит измерение arm_opc() и в опросе
    # спрашивает opc_done(). Так ожидание запуска/развёртки сколь угодно долгое и не
    # приводит к таймауту и обрыву связи.
    def arm_opc(self, *commands: str) -> None:
        esr = self.read_esr()               # сбросить старый OPC (не потеряв ошибки ESR)
        if esr & self.ESE_MASK:
            self._check_errors(context="arm_opc", esr=esr)
        self.opc_latched = False
        for c in commands:
            self.write(c)
        self.write("*OPC")
        self._opc_pending = True

    def opc_done(self, context: str = "измерение") -> bool:
        esr = self.read_esr()
        if esr & self.ESE_MASK:
            self._check_errors(context=context, esr=esr)
        if self.opc_latched:
            self.opc_latched = False
            self._opc_pending = False
            return True
        return False

    def _check_errors(self, context: str = "", esr: int | None = None,
                      force_queue: bool = False) -> list[tuple[int, str]]:
        """*ESR? -> очередь ошибок. Возвращает и публикует найденные ошибки."""
        if esr is None:
            esr = self.read_esr()
        if not (esr & self.ESE_MASK) and not force_queue:
            return []
        errors = self.read_error_queue()
        if not errors and (esr & self.ESE_MASK):   # у прибора нет очереди ошибок - расшифровываем ESR
            errors = [(-bit, desc) for bit, (_, desc) in ESR_BITS.items()
                      if esr & self.ESE_MASK & (1 << bit)]
        for code, msg in errors:
            text = f"{msg} [{context}]" if context else msg
            self.instrument_error.emit(code, text)
        return errors

    def _read_status_byte(self) -> int:
        if self.transport.supports_serial_poll:
            # serial poll - тоже обращение к прибору: та же пауза, что перед командой (медленный SDG
            # путается, если опрос статуса приходит сразу за записью)
            self._pace()
            try:
                return self.transport.read_stb()
            except TransportNotSupported:          # VI_ERROR_NSUP_OPER: дальше статус через *STB?
                log.warning("%s: serial poll не поддерживается, статус через *STB?", self.transport.address)
                self.transport.supports_serial_poll = False
            finally:
                self._last_io = time.monotonic()
        return self.query_int("*STB?")

    @pyqtSlot()
    def _on_poll(self) -> None:
        if self._stopping or self._state is not ConnectionState.CONNECTED:
            return
        if self._pending:
            self._schedule_next_poll()
            return
        self._quiet = not self.log_polling
        try:
            try:
                stb = self._read_status_byte()
                if stb & (STB_ESB | STB_EAV):
                    self._check_errors(context="опрос", force_queue=bool(stb & STB_EAV))
                self.poll()
                self._poll_failures = 0
            except TransportTimeout as exc:
                # Не ответил на опрос: восстановить обмен (опоздавший ответ сдвинул бы все следующие).
                # Связь рвётся, если прибор молчит и после этого или не отвечает MAX_POLL_FAILURES опросов подряд.
                self._poll_failures += 1
                if self._poll_failures >= self.MAX_POLL_FAILURES or not self._try_resync():
                    self._on_transport_error(exc, recover=False)
                else:
                    log.warning("%s: опрос: %s", self.transport.address, exc)
                    try:
                        self.after_poll_timeout()
                    except TransportError as err:
                        self._on_transport_error(err, recover=False)
            except TransportError as exc:
                self._on_transport_error(exc)
        except Exception as exc:  # noqa: BLE001 - ни одно исключение не должно уходить в Qt
            log.exception("%s: опрос", self.NAME)
            self.comm_error.emit(f"опрос: {exc}")
        finally:
            self._quiet = False
            self._schedule_next_poll()
