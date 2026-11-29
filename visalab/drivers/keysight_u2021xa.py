"""Драйвер USB-датчика пиковой и средней мощности Keysight U2021XA (U2020 X-Series).

По "U2020 X-Series USB Peak and Average Power Sensors Programming Guide":
* частота поправки ``FREQ`` (1 кГц ... 1000 ГГц по синтаксису, датчик 50 МГц ... 18 ГГц);
* режим ``DET:FUNC NORM|AVER``: NORMal — пик/среднее/трасса/видеополоса, AVERage — только средняя
  мощность (отрицательный ``TRIG:DEL``, ненулевая ``BAND:VID`` и ``SENS:TRAC:*`` в AVER дают -221,
  поэтому драйвер держит их в программной тени и применяет при переходе в NORMal);
* запуск ``TRIG:SOUR BUS|EXT|HOLD|IMM|INT``:
  - ``IMM`` без трассы — свободный счёт (``INIT:CONT ON``);
  - ``IMM`` с трассой (``FREE+TRAC``) и ``INT`` (``LEVEL``, запуск по уровню) — физический датчик
    работает через ``TRIG:SOUR BUS`` + ``*TRG`` + ``TRAC:STAT ON`` без конфликтов -221; в ``LEVEL``
    фронт, задержка, блокировка, строб и выравнивание трассы рассчитываются программно по точкам
    ``TRAC:DATA? MRES`` (1000 точек float32 big-endian);
  - ``EXT`` — аппаратный внешний запуск с ``TRIG:SLOP``, ``TRIG:DEL``, ``TRIG:HOLD`` и аппаратным
    стробом 1 (``SWE1:OFFS:TIME``, ``SWE1:TIME``, ``CALC<n>:FEED1 "... ON SWEEP1"``);
  - ``BUS`` / ``HOLD`` — аппаратный программный запуск (``*TRG``) / удержание;
* ``INITiate`` — перекрываемая команда: ``INIT;*OPC`` (или ``INIT;*TRG;*OPC``) взводит бит OPC
  регистра ESR по окончании измерения, опрос не блокирует рабочий поток;
* поправка ``offset`` / ``offset.state`` применяется программно ровно один раз (аппаратные
  ``CORR:GAIN2``, ``CALC<n>:GAIN`` и ``CALC<n>:REL`` выключаются при подключении);
* программное скользящее усреднение ``sw_avg.*`` в линейных мВт (на время работы аппаратное
  усреднение фиксируется в 1, после выключения восстанавливается; трассы в ``LEVEL`` усредняются
  с выравниванием по оси времени ``t``);
* ``CAL:ZERO:AUTO ONCE`` / ``CAL:AUTO ONCE`` + ``*OPC?`` (таймаут 30 с).

Что драйвер меняет в приборе при подключении (без *RST): формат ``FORM ASC``, выключение
``LIST:STAT``, ``CORR:GAIN2``, ``CALC1..3:GAIN/REL``, единицы ``CALC1..3`` и ``TRAC`` в dBm,
назначение ``CALC1..3`` (среднее / пик / пик-среднее; в стробе 1 при ``EXT``).
"""
from __future__ import annotations

from collections import deque
import math
from typing import Any

from .base import VISAInstrument
from ..core.params import Action, ConnectionState, Kind, Param
from ..core.trace import Trace
from ..profiles import POWER_METER

__all__ = ["KeysightU2021XA"]

F, I, B, E = Kind.FLOAT, Kind.INT, Kind.BOOL, Kind.ENUM

#: CALC-блок -> стандартный ключ и назначение в режиме NORMal
FEEDS = {1: ("meas.power", "POW:AVER"),
         2: ("meas.peak", "POW:PEAK"),
         3: ("meas.ptav", "POW:PTAV")}
#: аппаратный строб ``... ON SWEEP<n>`` включается только для внешнего триггера EXT;
#: режим INT (LEVEL) реализован программно по точкам TRAC:DATA? поверх запуска BUS (+ *TRG)
GATED_SOURCES = ("EXT",)
RESULT_KEYS = tuple(k for k, _ in FEEDS.values()) + ("trace",)
#: параметры запуска / строба: их смена в триггерном режиме делает прежний результат неактуальным
TRIG_REARM_CLEAR_KEYS = frozenset(("trig.level", "trig.level_auto", "trig.slope", "trig.delay", "trig.holdoff",
                                   "gate.start", "gate.length"))
#: параметры, которые не требуют команд в физический датчик (не останавливают измерение)
SOFT_ONLY_KEYS = frozenset(("offset", "offset.state", "sw_avg.count", "sw_avg.reset_on_change", "sw_avg.trace"))
#: параметры, при изменении которых сбрасывается окно программного усреднения (если включён sw_avg.reset_on_change)
SW_AVG_RESET_KEYS = frozenset(("freq", "offset", "offset.state", "detector", "video_bw", "trig.source",
                               "trig.level", "trig.level_auto", "trig.slope", "trig.delay", "trig.holdoff",
                               "gate.start", "gate.length", "trace.time", "trace.offset"))
TRACE_RES = "MRES"                     # 1000 точек
SW_LEVEL_MIN_TRACE_S = 1.25e-3         # дефолтное окно захвата для программного LEVEL (≥ 1 периода при ≥ 1 кГц, шаг 1.25 мкс)
SW_LEVEL_HOLD_MISSES = 2               # сколько подряд кадров без фронта удерживать прошлое показание (против мерцания на низких PRF)
BUS_OPC_POLL_MS = 50                   # быстрый интервал проверки *OPC, пока идёт BUS-захват трассы
CAL_TIMEOUT_MS = 30000


class KeysightU2021XA(VISAInstrument):
    NAME = "Keysight U2021XA"
    PROFILE = POWER_METER
    POLL_INTERVAL_MS = 200

    def __init__(self, transport, model=None, parent=None, command_delay_s: float | None = None,
                 read_pause_s: float | None = None):
        self.model = model
        self._continuous = True
        self._reset_state()
        super().__init__(transport, parent, command_delay_s, read_pause_s)

    def _reset_state(self) -> None:
        """Сбросить все летучие поля драйвера (общая точка инициализации для __init__, connect и close)."""
        self._armed = False
        self._results: dict[str, Any] = dict.fromkeys(RESULT_KEYS)
        #: программная поправка мощности (дБ): аппаратные CORR:GAIN2 / CALC:GAIN / CALC:REL выключены при подключении
        self._offset: float = 0.0
        self._offset_state: bool = False
        #: программные тени параметров запуска / строба / трассы / видеополосы
        self._sw_trig_level: float = 0.0
        self._sw_trig_level_auto: bool = True
        self._sw_trig_slope: str = "POS"
        self._sw_trig_delay: float = 0.0
        self._sw_trig_holdoff: float = 1e-6
        self._sw_gate_start: float = 0.0
        self._sw_gate_length: float = 100e-6
        self._sw_trace_offset: float = 0.0
        self._sw_video_bw: str = "OFF"
        self._user_gate_set: bool = False
        self._user_tracing: bool = False
        self._user_trace_time: float = 100e-6
        self._user_trace_time_known: bool = False
        self._sw_level_trace_time_override: bool = False
        self._sw_level_misses: int = 0
        self._hw_trace_time: float = 100e-6
        #: сохранённые аппаратные настройки усреднения (общие для LEVEL и SAVG, где аппаратное = 1)
        self._saved_hw_avg: tuple[bool, bool, int] | None = None
        #: программное скользящее усреднение по последним N замерам в линейных мВт (аппаратное усреднение = 1)
        self._sw_avg_state: bool = False
        self._sw_avg_count: int = 8
        self._sw_avg_reset_on_change: bool = True
        self._sw_avg_trace: bool = False
        self._sw_avg_power: deque[float] = deque(maxlen=self._sw_avg_count)
        self._sw_avg_peak: deque[float] = deque(maxlen=self._sw_avg_count)
        self._sw_avg_traces: deque[tuple[list[float], list[float]]] = deque(maxlen=self._sw_avg_count)
        self._trig_level_min = -40.0
        self._trig_level_max = 20.0
        self._batch_active = False
        self._batch_mode_changed = False
        self._resync_rearmed = False

    # ------------------------------------------------------------ описание
    def build_params(self):
        meas, trig, sens = "Измерение/Результат", "Измерение/Запуск", "Датчик/Настройки"
        return [
            Param("meas.power", "Средняя мощность", F, "dBm", section=meas, group="MEAS"),
            Param("meas.peak", "Пиковая мощность", F, "dBm", section=meas, group="MEAS"),
            Param("meas.ptav", "Пик / среднее", F, "dB", section=meas, group="MEAS"),
            Param("trace", "Мощность во времени", Kind.TRACE, "dBm", section=meas, group="MEAS"),
            Param("meas.armed", "Ждём запуск", B, section=meas, query="<virtual>"),
            Param("meas.continuous", "Непрерывно", B, section=trig, query="<virtual>", write="<virtual>"),
            # Поправка (offset / offset.state) хранится и применяется в драйвере ровно 1 раз (аппаратные CORR:GAIN2 / CALC:GAIN выключены)
            Param("offset", "Поправка", F, "dB", section=sens, query="<virtual>",
                  write="<virtual>", minimum=-100.0, maximum=100.0, tolerance=1e-3),
            Param("offset.state", "Поправка вкл.", B, section=sens, query="<virtual>",
                  write="<virtual>"),
            Param("trig.source", "Запуск", E, section=trig, query="TRIG:SOUR?", write="TRIG:SOUR {value}",
                  choices=("IMM", "INT", "EXT", "BUS", "HOLD"),
                  labels=("Свободный", "По уровню", "Внешний", "Программный", "Удержание"),
                  enum_map=(("INT", "INT"), ("INT", "INT1"), ("INT", "INTERNAL"),
                            ("EXT", "EXT"), ("EXT", "EXTERNAL"), ("IMM", "IMM"), ("IMM", "IMMEDIATE")),
                  also_read=("detector", "trig.level", "trig.level_auto", "trig.slope")),
            Param("trig.level", "Уровень запуска", F, "dBm", section=trig, query="<virtual>",
                  write="<virtual>", minimum=-140.0, maximum=120.0, tolerance=1e-3,
                  also_read=("trig.level_auto",)),
            Param("trig.level_auto", "Уровень авто", B, section=trig, query="<virtual>",
                  write="<virtual>", also_read=("trig.level",)),
            Param("trig.slope", "Фронт", E, section=trig, query="TRIG:SLOP?", write="TRIG:SLOP {value}",
                  choices=("POS", "NEG"), labels=("Нарастающий", "Спадающий"),
                  enum_map=(("POS", "POS"), ("POS", "POSITIVE"), ("NEG", "NEG"), ("NEG", "NEGATIVE"))),
            Param("trig.delay", "Задержка", F, "s", section=trig, query="TRIG:DEL?",
                  write="TRIG:DEL {value}", minimum=-1.0, maximum=1.0, tolerance=1e-4),
            Param("trig.holdoff", "Блокировка", F, "s", section=trig, query="TRIG:HOLD?",
                  write="TRIG:HOLD {value}", minimum=1e-6, maximum=0.4, tolerance=1e-4),
            Param("gate.start", "Начало строба", F, "s", section=trig, query="SWE1:OFFS:TIME?",
                  write="SWE1:OFFS:TIME {value}", minimum=-1.0, maximum=1.0, tolerance=1e-4),
            Param("gate.length", "Длина строба", F, "s", section=trig, query="SWE1:TIME?",
                  write="SWE1:TIME {value}", minimum=0.0, maximum=1.0, tolerance=1e-4),
            Param("trace.state", "Трасса", B, section=trig, query="TRAC:STAT?", write="TRAC:STAT {value}"),
            Param("trace.time", "Длительность трассы", F, "s", section=trig, query="SENS:TRAC:TIME?",
                  write="SENS:TRAC:TIME {value}", minimum=25e-9, maximum=1.0, tolerance=1e-4),
            Param("trace.offset", "Начало трассы", F, "s", section=trig, query="SENS:TRAC:OFFS:TIME?",
                  write="SENS:TRAC:OFFS:TIME {value}", minimum=-1.0, maximum=1.0, tolerance=1e-4),
            Param("freq", "Частота сигнала", F, "Hz", section=sens, query="FREQ?", write="FREQ {value}",
                  minimum=1e3, maximum=1000e9, tolerance=1e-9),
            Param("detector", "Режим", E, section=sens, query="DET:FUNC?", write="DET:FUNC {value}",
                  choices=("AVERAGE", "NORMAL"), labels=("Только среднее", "Пик/строб/запуск"),
                  enum_map=(("AVERAGE", "AVER"), ("NORMAL", "NORM")),
                  also_read=("trig.source", "trig.delay", *RESULT_KEYS)),
            Param("video_bw", "Видеополоса", E, section=sens, query="BAND:VID?", write="BAND:VID {value}",
                  choices=("OFF", "LOW", "MED", "HIGH"), enum_map=(("MED", "MED"), ("MED", "MEDIUM"))),
            Param("avg.state", "Усреднение", B, section=sens, query="AVER?", write="AVER {value}"),
            Param("avg.count", "Число усреднений", I, section=sens, query="AVER:COUN?",
                  write="AVER:COUN {value}", minimum=1, maximum=1024, also_read=("avg.auto",)),
            Param("avg.auto", "Усреднения авто", B, section=sens, query="AVER:COUN:AUTO?",
                  write="AVER:COUN:AUTO {value}", also_read=("avg.count",)),
            Param("sw_avg.state", "Программное усреднение", B, section=sens, query="<virtual>", write="<virtual>"),
            Param("sw_avg.count", "Окно программного усреднения", I, section=sens, query="<virtual>",
                  write="<virtual>", minimum=1, maximum=1024),
            Param("sw_avg.reset_on_change", "Сброс окна при смене настроек", B, section=sens,
                  query="<virtual>", write="<virtual>"),
            Param("sw_avg.trace", "Усреднять трассу", B, section=sens, query="<virtual>", write="<virtual>"),
        ]

    def build_actions(self):
        return [
            Action("single", "Одно измерение"),
            Action("abort", "Отменить ожидание"),
            Action("restart", "Перезапустить измерение"),
            Action("trigger", "Программный запуск (BUS)"),
            Action("sw_avg_reset", "Сбросить окно программного усреднения"),
            Action("zero", "Обнуление", confirm="Снимите сигнал со входа датчика. Обнулить?"),
            Action("calibrate", "Калибровка"),
            Action("reset", "Сброс *RST", confirm="Сбросить датчик к заводским настройкам?"),
        ]

    # --------------------------------------------------------------- хуки
    def on_connected(self) -> None:
        self._reset_state()
        self.write("INIT:CONT OFF")
        self.write("ABOR")
        # Гарантируем ASCII-формат для FETC? и отключаем режимы, конфликтующие с трассой/абсолютными dBm
        self.write("FORM ASC")
        self.write("LIST:STAT OFF")
        # Выключаем аппаратные поправки датчика (CORR:GAIN2, CALC:GAIN и CALC:REL), чтобы поправка
        # применялась в драйвере ровно 1 раз и не вызывала двойного сдвига или конфликтов в TRAC:DATA?
        self.write("CORR:GAIN2 0")
        self.write("CORR:GAIN2:STAT OFF")
        for n in FEEDS:
            self.write(f"CALC{n}:GAIN:STAT OFF")
            self.write(f"CALC{n}:REL:STAT OFF")
            self.write(f"UNIT{n}:POW DBM")
        self.write("TRAC:UNIT DBM")
        det = "NORMAL" if self.query("DET:FUNC?").strip().upper().startswith("NORM") else "AVERAGE"
        hw_src = self._params["trig.source"].from_scpi(self.query("TRIG:SOUR?"))
        if hw_src == "INT":
            # Аппаратный INT не используем: сначала снимаем ON SWEEP1, затем переводим физический датчик в BUS,
            # оставляя режим LEVEL (INT) программным
            if det != "NORMAL":
                self.write("DET:FUNC NORM")
                det = "NORMAL"
            self._configure_feeds(det, "BUS")
            self.write("TRIG:SOUR BUS")
        else:
            self._configure_feeds(det, hw_src)
        self._values["detector"] = det
        self._values["trig.source"] = hw_src
        self.opc_latched = False

    def on_closed(self) -> None:
        self._reset_state()

    def on_disconnecting(self) -> None:
        if self._armed or self._opc_pending:
            self.write("ABOR")
            self._armed = False
            self._opc_pending = False
        # Если датчик был переведён в служебный BUS-режим (LEVEL или FREE+TRAC), вернуть безопасный IMM
        # и сохранённое аппаратное усреднение, чтобы при следующем подключении прибор не застрял в BUS.
        if self._uses_bus_trace:
            self.write("INIT:CONT OFF")
            self.write("ABOR")
            self.write("TRAC:STAT OFF")
            self.write("TRIG:SOUR IMM")
            self._restore_hw_avg(publish=False)
        elif self._saved_hw_avg is not None:
            self._restore_hw_avg(publish=False)

    def _configure_feeds(self, detector: str, source: str) -> None:
        """Назначение CALC1..3 под режим (правила мануала U2020X):
        PEAK/PTAV - только при DET NORM; ``ON SWEEP1`` (аппаратный строб) - только при TRIG:SOUR EXT.
        В свободном счёте и в программном LEVEL датчик стоит без ``ON SWEEP1``."""
        gate = " ON SWEEP1" if source in GATED_SOURCES else ""
        for n, (_, feed) in FEEDS.items():
            if detector != "NORMAL" and n > 1:
                break
            self.write(f'CALC{n}:FEED1 "{feed}{gate}"')

    @property
    def _normal(self) -> bool:
        return self._values.get("detector") == "NORMAL"

    @property
    def _sw_level(self) -> bool:
        return self._values.get("trig.source") == "INT"

    @property
    def _tracing(self) -> bool:
        return (self._values.get("trace.state") is True) or self._sw_level

    @property
    def _free_run(self) -> bool:
        return self._values.get("trig.source", "IMM") == "IMM"

    @property
    def _hw_delay_active(self) -> bool:
        """Аппаратная TRIG:DEL активна в EXT/BUS/HOLD (в IMM и программном LEVEL — хранится в драйвере)."""
        return self._values.get("trig.source") in ("EXT", "BUS", "HOLD")

    @property
    def _uses_bus_trace(self) -> bool:
        """Для захвата трассы в LEVEL и FREE+TRAC датчик держится в TRIG:SOUR BUS (+ *TRG),
        чтобы не ловить -221 на TRAC:STAT ON / TRAC:DATA? при TRIG:SOUR IMM."""
        return self._sw_level or (self._free_run and self._user_tracing)

    def is_triggered_mode(self) -> bool:
        return (not self._free_run) or (not self._continuous)

    def _effective_poll_ms(self) -> int:
        if self._uses_bus_trace and self._opc_pending:
            return BUS_OPC_POLL_MS
        return super()._effective_poll_ms()

    def _stop_acquisition(self) -> tuple[bool, bool]:
        """Остановить измерение перед записью настройки: (было взведено, был INIT:CONT ON)."""
        self._resync_rearmed = False
        was_armed = self._armed
        was_cont_free = self._free_run and self._continuous and not self._tracing
        if was_cont_free:
            self.write("INIT:CONT OFF")
        if was_armed or was_cont_free:
            self.write("ABOR")
            self._set_armed(False)
        self._opc_pending = False
        self.opc_latched = False
        return was_armed, was_cont_free

    def _active_offset(self) -> float:
        """Активная программная поправка, дБ (0, если выключена)."""
        if self._offset_state and math.isfinite(self._offset):
            return float(self._offset)
        return 0.0

    def _save_hw_avg_once(self) -> None:
        if self._saved_hw_avg is None:
            self._saved_hw_avg = (
                bool(self._values.get("avg.state", True)),
                bool(self._values.get("avg.auto", True)),
                max(1, int(self._values.get("avg.count") or 1)),
            )

    def _force_hw_avg_one(self) -> None:
        self._save_hw_avg_once()
        self.write("AVER:COUN:AUTO OFF")
        self.write("AVER:COUN 1")

    def _restore_hw_avg(self, publish: bool = False) -> None:
        if self._saved_hw_avg is None:
            return
        av_state, av_auto, av_count = self._saved_hw_avg
        self._saved_hw_avg = None
        self.write(f"AVER {'ON' if av_state else 'OFF'}")
        if av_auto:
            self.write("AVER:COUN:AUTO ON")
        else:
            self.write("AVER:COUN:AUTO OFF")
            self.write(f"AVER:COUN {av_count}")
        if publish:
            self._publish("avg.state", av_state)
            self._publish("avg.auto", av_auto)
            self._publish("avg.count", av_count)

    def _desired_sw_trace_time(self) -> float:
        """Длительность захвата SENS:TRAC:TIME на датчике в режиме программного LEVEL."""
        user_t = float(self._user_trace_time or 100e-6)
        delay = abs(self._sw_trig_delay)
        g_start = abs(self._sw_gate_start)
        g_len = max(0.0, self._sw_gate_length) if self._user_gate_set else 0.0
        need = (delay + g_start + g_len) * 2.2
        base = user_t if self._sw_level_trace_time_override else max(user_t, SW_LEVEL_MIN_TRACE_S)
        return min(1.0, max(25e-9, base, need))

    def _update_sw_level_trace_time(self) -> None:
        """Обновить только SENS:TRAC:TIME на датчике в режиме программного LEVEL (без повторной полной настройки)."""
        target_t = self._desired_sw_trace_time()
        if abs(self._hw_trace_time - target_t) > 1e-12:
            self.write(f"SENS:TRAC:TIME {self._params['trace.time'].to_scpi(target_t)}")
            self._hw_trace_time = target_t

    def _enter_sw_level_hw(self) -> None:
        """Перевести физический датчик в чистый быстрый захват трассы через TRIG:SOUR BUS без -221 и таймаутов:
        INIT:CONT OFF -> ABOR -> TRIG:SOUR BUS -> AVER:COUN 1 -> TRAC:STAT ON -> SENS:TRAC:OFFS:TIME 0 -> SENS:TRAC:TIME."""
        self.write("INIT:CONT OFF")
        self.write("ABOR")
        self.write("TRIG:SOUR BUS")
        self._force_hw_avg_one()
        self.write("TRAC:STAT ON")
        self.write("SENS:TRAC:OFFS:TIME 0")
        target_t = self._desired_sw_trace_time()
        self.write(f"SENS:TRAC:TIME {self._params['trace.time'].to_scpi(target_t)}")
        self._hw_trace_time = target_t

    def _leave_sw_level_hw(self, new_det: str, new_src: str, trace_already_off: bool = False) -> None:
        """Восстановить аппаратные настройки после выхода из программного LEVEL."""
        self._sw_level_trace_time_override = False
        if not self._sw_avg_state:
            self._restore_hw_avg(publish=False)
        if new_src in ("EXT", "BUS", "HOLD"):
            hw_del = max(0.0, self._sw_trig_delay) if new_det != "NORMAL" else self._sw_trig_delay
            self.write(f"TRIG:DEL {self._params['trig.delay'].to_scpi(hw_del)}")
        if new_src == "EXT":
            self.write(f"TRIG:SLOP {self._sw_trig_slope}")
            self.write(f"TRIG:HOLD {self._params['trig.holdoff'].to_scpi(self._sw_trig_holdoff)}")
            self.write(f"SWE1:OFFS:TIME {self._params['gate.start'].to_scpi(self._sw_gate_start)}")
            self.write(f"SWE1:TIME {self._params['gate.length'].to_scpi(self._sw_gate_length)}")
        if new_det == "NORMAL":
            user_t = float(self._user_trace_time or 100e-6)
            if self._user_tracing:
                self.write("TRAC:STAT ON")
                self.write(f"SENS:TRAC:TIME {self._params['trace.time'].to_scpi(user_t)}")
                self._hw_trace_time = user_t
                self.write(f"SENS:TRAC:OFFS:TIME {self._params['trace.offset'].to_scpi(self._sw_trace_offset)}")
            else:
                if abs(self._hw_trace_time - user_t) > 1e-12:
                    self.write(f"SENS:TRAC:TIME {self._params['trace.time'].to_scpi(user_t)}")
                    self._hw_trace_time = user_t
                if not trace_already_off:
                    self.write("TRAC:STAT OFF")

    def _sync_hw_trace_for_mode(self, hw_src_ready: bool = False, trace_already_off: bool = False) -> None:
        """Поддерживать аппаратные TRAC:STAT, SENS:TRAC:TIME и SENS:TRAC:OFFS:TIME для текущего режима."""
        user_t = float(self._user_trace_time or 100e-6)
        if not self._normal:
            self._hw_trace_time = user_t
            return
        if self._sw_level:
            self._enter_sw_level_hw()
            return
        if not hw_src_ready:
            self.write("INIT:CONT OFF")
        if self._user_tracing:
            if self._free_run and not hw_src_ready:
                self.write("TRIG:SOUR BUS")
            self.write("TRAC:STAT ON")
            if abs(self._hw_trace_time - user_t) > 1e-12:
                self.write(f"SENS:TRAC:TIME {self._params['trace.time'].to_scpi(user_t)}")
                self._hw_trace_time = user_t
            self.write(f"SENS:TRAC:OFFS:TIME {self._params['trace.offset'].to_scpi(self._sw_trace_offset)}")
        else:
            if not trace_already_off:
                self.write("TRAC:STAT OFF")
            if abs(self._hw_trace_time - user_t) > 1e-12:
                self.write(f"SENS:TRAC:TIME {self._params['trace.time'].to_scpi(user_t)}")
                self._hw_trace_time = user_t
            if self._free_run and not hw_src_ready:
                self.write("TRIG:SOUR IMM")

    def _clear_sw_avg(self) -> None:
        """Сбросить накопленные буферы скользящего окна программного усреднения."""
        self._sw_avg_power.clear()
        self._sw_avg_peak.clear()
        self._sw_avg_traces.clear()

    def _resize_sw_avg(self, count: int) -> None:
        """Изменить размер скользящего окна N, сохраняя до N последних замеров."""
        n = max(1, min(1024, int(count)))
        self._sw_avg_count = n
        self._sw_avg_power = deque(self._sw_avg_power, maxlen=n)
        self._sw_avg_peak = deque(self._sw_avg_peak, maxlen=n)
        self._sw_avg_traces = deque(self._sw_avg_traces, maxlen=n)

    @staticmethod
    def _dbm_to_mw(dbm: float) -> float | None:
        """Безопасный перевод дБм -> мВт без OverflowError на аномальных значениях."""
        if not isinstance(dbm, (int, float)) or isinstance(dbm, bool) or not math.isfinite(dbm) or abs(dbm) > 300.0:
            return None
        return 10.0 ** (float(dbm) / 10.0)

    @staticmethod
    def _resample_trace_row(xs: list[float], row: list[float], target_x: list[float]) -> list[float]:
        """Линейная интерполяция строки мощностей (мВт) с равномерной сетки xs на сетку target_x."""
        n = len(xs)
        if n == 0:
            return [math.nan] * len(target_x)
        if n == len(target_x) and abs(xs[0] - target_x[0]) <= 1e-12 and abs(xs[-1] - target_x[-1]) <= 1e-12:
            return row
        if n == 1:
            return [row[0] if abs(x - xs[0]) <= 1e-12 else math.nan for x in target_x]
        x0, x1 = xs[0], xs[-1]
        dt = (x1 - x0) / (n - 1)
        if dt <= 0.0:
            return [math.nan] * len(target_x)
        out: list[float] = []
        for x in target_x:
            if x < x0 - 1e-12 or x > x1 + 1e-12:
                out.append(math.nan)
                continue
            pos = (x - x0) / dt
            i0 = min(max(0, int(math.floor(pos))), n - 1)
            i1 = min(i0 + 1, n - 1)
            frac = min(1.0, max(0.0, pos - i0))
            v0, v1 = row[i0], row[i1]
            if math.isfinite(v0) and math.isfinite(v1):
                out.append(v0 + frac * (v1 - v0))
            elif math.isfinite(v0) and frac <= 0.5:
                out.append(v0)
            elif math.isfinite(v1) and frac >= 0.5:
                out.append(v1)
            else:
                out.append(math.nan)
        return out

    def _apply_sw_avg(self, out: dict[str, Any]) -> None:
        """Применить программное скользящее усреднение по последним N замерам в линейных мВт.
        Пока накоплено k < N точек, каждый замер входит с весом 1/k; после заполнения — ровно 1/N."""
        if not self._sw_avg_state:
            return
        p_mw = self._dbm_to_mw(out.get("meas.power"))
        if p_mw is not None:
            self._sw_avg_power.append(p_mw)
            avg_mw = sum(self._sw_avg_power) / len(self._sw_avg_power)
            out["meas.power"] = self._clean_reading(10.0 * math.log10(max(avg_mw, 1e-30)))
        pk_mw = self._dbm_to_mw(out.get("meas.peak"))
        if pk_mw is not None:
            if len(self._sw_avg_peak) + 1 != len(self._sw_avg_power) and self._sw_avg_power:
                self._sw_avg_peak.clear()
            self._sw_avg_peak.append(pk_mw)
            mean_pk_mw = sum(self._sw_avg_peak) / len(self._sw_avg_peak)
            out["meas.peak"] = self._clean_reading(10.0 * math.log10(max(mean_pk_mw, 1e-30)))
        elif out.get("meas.peak") is None and self._sw_avg_peak:
            self._sw_avg_peak.clear()
        if out.get("meas.power") is not None and out.get("meas.peak") is not None:
            out["meas.ptav"] = self._clean_reading(float(out["meas.peak"]) - float(out["meas.power"]))
        if self._sw_avg_trace:
            tr = out.get("trace")
            # В LEVEL усредняем только синхронизированные кадры (где найден фронт)
            if isinstance(tr, Trace) and len(tr.y) > 0 and (not self._sw_level or out.get("meas.power") is not None):
                target_x = list(tr.x)
                mw_row = [v if (v := self._dbm_to_mw(y)) is not None else math.nan for y in tr.y]
                self._sw_avg_traces.append((target_x, mw_row))
                aligned_rows = [self._resample_trace_row(xs, row, target_x) for xs, row in self._sw_avg_traces]
                n_pts = len(mw_row)
                avg_y: list[float] = []
                for i in range(n_pts):
                    s_mw = 0.0
                    cnt = 0
                    for row in aligned_rows:
                        v = row[i]
                        if math.isfinite(v):
                            s_mw += v
                            cnt += 1
                    avg_y.append(10.0 * math.log10(max(s_mw / cnt, 1e-30)) if cnt > 0 else math.nan)
                out["trace"] = Trace(target_x, avg_y, x_unit=tr.x_unit, y_unit=tr.y_unit, name=tr.name, meta=tr.meta)

    def _clear_results(self) -> None:
        """Сбросить устаревшие результаты измерения и уведомить GUI (до нового запуска - пусто)."""
        self._sw_level_misses = 0
        self._results = dict.fromkeys(RESULT_KEYS)
        for k in RESULT_KEYS:
            if self._values.get(k) is not None:
                self._publish(k, None)

    def _clamp_trig_level_to_bounds(self) -> None:
        """Удержать trig.level внутри допустимого диапазона датчика [-40..+20] + offset."""
        lo, hi = self._trig_level_bounds()
        clamped = min(max(self._sw_trig_level, lo), hi)
        if abs(clamped - self._sw_trig_level) > 1e-9:
            self._sw_trig_level = clamped
            if "trig.level" in self._values:
                self._publish("trig.level", clamped)

    def _flush_pending(self) -> None:
        if self._state is not ConnectionState.CONNECTED or not self._pending:
            super()._flush_pending()
            return
        if all(k in SOFT_ONLY_KEYS for k in self._pending):
            super()._flush_pending()
            return
        was_armed, was_cont_free = self._stop_acquisition()
        self._batch_active = True
        self._batch_mode_changed = False
        try:
            super()._flush_pending()
        finally:
            self._batch_active = False
            mode_changed = self._batch_mode_changed
            self._batch_mode_changed = False
            if self._state is ConnectionState.CONNECTED and not self._stopping:
                if mode_changed or was_cont_free:
                    self._apply_run_mode()
                elif was_armed:
                    self._arm()

    def _trig_level_bounds(self) -> tuple[float, float]:
        """Допустимый диапазон trig.level в шкале показаний (с учётом активной поправки)."""
        off = self._active_offset()
        return self._trig_level_min + off, self._trig_level_max + off

    def validate_param(self, spec: Param, value: Any) -> Any:
        value = super().validate_param(spec, value)
        if spec.key == "trig.level":
            lo, hi = self._trig_level_bounds()
            if value < lo - 1e-6 or value > hi + 1e-6:
                off = self._active_offset()
                raise ValueError(
                    f"{spec.label}: {value:g} дБм вне диапазона {lo:g}..{hi:g} дБм (поправка {off:+g} дБ)"
                )
        return value

    def write_param(self, spec: Param, value: Any) -> None:
        key = spec.key
        if key == "offset":
            self._offset = float(value)
            self._clamp_trig_level_to_bounds()
            if self._sw_avg_state and self._sw_avg_reset_on_change:
                self._clear_sw_avg()
            return
        if key == "offset.state":
            self._offset_state = bool(value)
            self._clamp_trig_level_to_bounds()
            if self._sw_avg_state and self._sw_avg_reset_on_change:
                self._clear_sw_avg()
            return
        if key == "sw_avg.count":
            self._resize_sw_avg(int(value))
            return
        if key == "sw_avg.reset_on_change":
            self._sw_avg_reset_on_change = bool(value)
            return
        if key == "sw_avg.trace":
            self._sw_avg_trace = bool(value)
            if not self._sw_avg_trace:
                self._sw_avg_traces.clear()
            return
        if key == "meas.continuous":
            self._continuous = bool(value)
            if self._batch_active:
                self._batch_mode_changed = True
            else:
                self._apply_run_mode()
            return
        was_armed, was_cont_free = (False, False) if self._batch_active else self._stop_acquisition()
        if key in ("trig.source", "detector"):
            self._change_mode(spec, value, rearm=not self._batch_active)
            if self._batch_active:
                self._batch_mode_changed = True
            return
        if key == "trace.state":
            self._set_tracing(bool(value), rearm=not self._batch_active)
            if self._batch_active:
                self._batch_mode_changed = True
            return
        try:
            if key == "sw_avg.state":
                on = bool(value)
                self._sw_avg_state = on
                self._clear_sw_avg()
                if on:
                    # Аппаратное усреднение на датчике ставим ровно в 1 (сохраняя прежние настройки)
                    self._force_hw_avg_one()
                    self._publish("avg.auto", False)
                    self._publish("avg.count", 1)
                else:
                    if not self._sw_level:
                        self._restore_hw_avg(publish=True)
                    elif self._saved_hw_avg is not None:
                        av_state, av_auto, av_count = self._saved_hw_avg
                        self._publish("avg.state", av_state)
                        self._publish("avg.auto", av_auto)
                        self._publish("avg.count", av_count)
            elif key == "trig.level":
                self._sw_trig_level = float(value)
                self._sw_trig_level_auto = False
            elif key == "trig.level_auto":
                self._sw_trig_level_auto = bool(value)
            elif key == "trig.slope":
                self._sw_trig_slope = str(value)
                if self._values.get("trig.source") == "EXT":
                    super().write_param(spec, value)
            elif key == "trig.delay":
                val = float(value)
                self._sw_trig_delay = val
                if self._hw_delay_active:
                    hw_val = max(0.0, val) if not self._normal else val
                    super().write_param(spec, hw_val)
                elif self._sw_level:
                    self._update_sw_level_trace_time()
            elif key == "trig.holdoff":
                self._sw_trig_holdoff = float(value)
                if self._values.get("trig.source") == "EXT":
                    super().write_param(spec, value)
            elif key == "gate.start":
                self._sw_gate_start = float(value)
                self._user_gate_set = self._sw_gate_length > 0.0
                if not self._sw_level:
                    super().write_param(spec, value)
                else:
                    self._update_sw_level_trace_time()
            elif key == "gate.length":
                self._sw_gate_length = float(value)
                self._user_gate_set = self._sw_gate_length > 0.0
                if not self._sw_level:
                    super().write_param(spec, value)
                else:
                    self._update_sw_level_trace_time()
            elif key == "trace.offset":
                self._sw_trace_offset = float(value)
                if self._normal and not self._sw_level:
                    super().write_param(spec, value)
            elif key == "trace.time":
                val = float(value)
                self._user_trace_time = val
                self._user_trace_time_known = True
                if self._sw_level:
                    self._sw_level_trace_time_override = True
                    self._update_sw_level_trace_time()
                elif self._normal:
                    super().write_param(spec, val)
                    self._hw_trace_time = val
            elif key == "video_bw":
                self._sw_video_bw = str(value)
                if self._normal:
                    super().write_param(spec, value)
            elif key in ("avg.state", "avg.auto", "avg.count") and (self._sw_level or self._sw_avg_state):
                # В LEVEL и при активном SAVG аппаратное усреднение фиксируется в 1; запоминаем для восстановления
                self._save_hw_avg_once()
                st, au, cnt = self._saved_hw_avg or (True, True, 4)
                if key == "avg.state":
                    st = bool(value)
                elif key == "avg.auto":
                    au = bool(value)
                elif key == "avg.count":
                    cnt = max(1, int(value))
                    au = False
                self._saved_hw_avg = (st, au, cnt)
            else:
                super().write_param(spec, value)
            if self._sw_avg_state and self._sw_avg_reset_on_change and key in SW_AVG_RESET_KEYS:
                self._clear_sw_avg()
            if not self._free_run and key in TRIG_REARM_CLEAR_KEYS:
                self._clear_results()
        finally:
            if not self._batch_active:
                if was_cont_free:
                    self._apply_run_mode()
                elif was_armed:
                    self._arm()

    def _set_tracing(self, on: bool, rearm: bool = True) -> None:
        """Трасса требует DET NORM, INIT:CONT OFF и триггерный источник (в FREE переводим датчик на BUS + *TRG)."""
        try:
            self._user_tracing = bool(on)
            if on and not self._normal:
                self._change_mode(self._params["detector"], "NORMAL", rearm=False)
                self._publish("detector", "NORMAL")
                self._values["trace.state"] = True
                return
            self.write("INIT:CONT OFF")
            self._abort()
            hw_on = bool(on) or self._sw_level
            if hw_on and self._free_run:
                self.write("TRIG:SOUR BUS")
            super().write_param(self._params["trace.state"], hw_on)
            self._values["trace.state"] = bool(on)
            if hw_on and not self._sw_level:
                user_t = float(self._user_trace_time or 100e-6)
                self.write(f"SENS:TRAC:TIME {self._params['trace.time'].to_scpi(user_t)}")
                self._hw_trace_time = user_t
                self.write(f"SENS:TRAC:OFFS:TIME {self._params['trace.offset'].to_scpi(self._sw_trace_offset)}")
            if not hw_on:
                if self._free_run:
                    self.write("TRIG:SOUR IMM")
                self._results["trace"] = None
                self._publish("trace", None)
        finally:
            if rearm:
                self._apply_run_mode()

    def _change_mode(self, spec: Param, value: Any, rearm: bool = True) -> None:
        """Смена запуска/режима без аппаратного TRIG:SOUR INT:
        для LEVEL (INT) физический датчик ставится в DET NORM + TRIG:SOUR BUS + AVER:COUN 1 + TRAC:STAT ON."""
        det = self._values.get("detector", "NORMAL")
        src = self._values.get("trig.source", "IMM")
        if spec.key == "detector":
            new_det = value
            new_src = "IMM" if value == "AVERAGE" and src == "INT" else src
        else:
            new_src = value
            new_det = "NORMAL" if value == "INT" else det
        hw_new_src = "BUS" if (new_src == "INT" or (new_src == "IMM" and self._user_tracing and new_det == "NORMAL")) else new_src
        leaving_sw_level = (src == "INT" and new_src != "INT")
        want_hw_trace = (new_det == "NORMAL") and (new_src == "INT" or self._user_tracing)
        trace_turned_off = False
        try:
            self.write("INIT:CONT OFF")
            self.write("ABOR")
            if src in GATED_SOURCES and new_src not in GATED_SOURCES:
                self._configure_feeds(det, new_src)  # снять строб, пока источник ещё EXT
            if not want_hw_trace and (self._user_tracing or src == "INT"):
                self.write("TRAC:STAT OFF")          # выключить трассу ДО смены DET/TRIG:SOUR IMM
                trace_turned_off = True
            if new_det == "AVERAGE":
                self._user_tracing = False
                self._values["trace.state"] = False
                self._publish("trace.state", False)
                if det == "NORMAL" and self._sw_video_bw != "OFF":
                    self.write("BAND:VID OFF")       # выключить видеополосу ДО перехода в AVER (-221)
            if new_det != det:
                self.write(f"DET:FUNC {'NORM' if new_det == 'NORMAL' else 'AVER'}")
                if new_det == "NORMAL" and self._sw_video_bw != "OFF":
                    self.write(f"BAND:VID {self._params['video_bw'].to_scpi(self._sw_video_bw)}")
            self.write(f"TRIG:SOUR {hw_new_src}")
            self._values["detector"], self._values["trig.source"] = new_det, new_src
            self._configure_feeds(new_det, new_src)
            if new_src == "INT":
                self._enter_sw_level_hw()
            elif leaving_sw_level:
                self._leave_sw_level_hw(new_det, new_src, trace_already_off=trace_turned_off)
            else:
                if new_src in ("EXT", "BUS", "HOLD"):
                    hw_del = max(0.0, self._sw_trig_delay) if new_det != "NORMAL" else self._sw_trig_delay
                    self.write(f"TRIG:DEL {self._params['trig.delay'].to_scpi(hw_del)}")
                if new_src == "EXT":
                    self.write(f"TRIG:SLOP {self._sw_trig_slope}")
                    self.write(f"TRIG:HOLD {self._params['trig.holdoff'].to_scpi(self._sw_trig_holdoff)}")
                    self.write(f"SWE1:OFFS:TIME {self._params['gate.start'].to_scpi(self._sw_gate_start)}")
                    self.write(f"SWE1:TIME {self._params['gate.length'].to_scpi(self._sw_gate_length)}")
                if new_det == "NORMAL":
                    self._sync_hw_trace_for_mode(hw_src_ready=True, trace_already_off=trace_turned_off)
            if self._sw_avg_state and self._sw_avg_reset_on_change:
                self._clear_sw_avg()
            self._clear_results()
        finally:
            if rearm:
                self._apply_run_mode()

    def read_param_raw(self, spec: Param) -> Any:
        if spec.key == "meas.continuous":
            return self._continuous
        if spec.key == "meas.armed":
            return self._armed
        if spec.key == "offset":
            return self._offset
        if spec.key == "offset.state":
            return self._offset_state
        if spec.key == "sw_avg.state":
            return self._sw_avg_state
        if spec.key == "sw_avg.count":
            return self._sw_avg_count
        if spec.key == "sw_avg.reset_on_change":
            return self._sw_avg_reset_on_change
        if spec.key == "sw_avg.trace":
            return self._sw_avg_trace
        if spec.key == "trig.source":
            hw = super().read_param_raw(spec)
            if self._sw_level and hw in ("IMM", "BUS"):
                return "INT"
            if self._free_run and self._user_tracing and hw == "BUS":
                return "IMM"
            return hw
        if spec.key == "trig.level":
            return self._sw_trig_level
        if spec.key == "trig.level_auto":
            return self._sw_trig_level_auto
        if spec.key == "trig.slope":
            if self._values.get("trig.source") == "EXT":
                self._sw_trig_slope = super().read_param_raw(spec)
            return self._sw_trig_slope
        if spec.key == "trig.delay":
            if self._hw_delay_active:
                self._sw_trig_delay = float(super().read_param_raw(spec))
            return self._sw_trig_delay
        if spec.key == "trig.holdoff":
            if self._values.get("trig.source") == "EXT":
                self._sw_trig_holdoff = float(super().read_param_raw(spec))
            return self._sw_trig_holdoff
        if spec.key == "gate.start":
            if not self._sw_level:
                self._sw_gate_start = float(super().read_param_raw(spec))
            return self._sw_gate_start
        if spec.key == "gate.length":
            if not self._sw_level:
                self._sw_gate_length = float(super().read_param_raw(spec))
            return self._sw_gate_length
        if spec.key == "trace.state":
            hw = super().read_param_raw(spec)
            if not self._sw_level:
                self._user_tracing = bool(hw)
            return self._user_tracing
        if spec.key == "trace.time":
            if not self._normal:
                return self._user_trace_time
            hw_t = float(super().read_param_raw(spec))
            self._hw_trace_time = hw_t
            if self._sw_level and not self._sw_level_trace_time_override:
                if not self._user_trace_time_known:
                    self._user_trace_time = hw_t
                    self._user_trace_time_known = True
                return self._user_trace_time
            self._user_trace_time = hw_t
            self._user_trace_time_known = True
            return hw_t
        if spec.key == "trace.offset":
            if not self._normal:
                return self._sw_trace_offset
            if not self._sw_level:
                self._sw_trace_offset = float(super().read_param_raw(spec))
            return self._sw_trace_offset
        if spec.key == "video_bw":
            if self._normal:
                self._sw_video_bw = super().read_param_raw(spec)
            return self._sw_video_bw
        if spec.key in ("avg.state", "avg.auto", "avg.count"):
            if self._sw_avg_state:
                if spec.key == "avg.auto":
                    return False
                if spec.key == "avg.count":
                    return 1
                if self._saved_hw_avg is not None:
                    return self._saved_hw_avg[0]
            elif self._sw_level and self._saved_hw_avg is not None:
                idx = {"avg.state": 0, "avg.auto": 1, "avg.count": 2}[spec.key]
                return self._saved_hw_avg[idx]
        return super().read_param_raw(spec)

    def read_group(self, group: str) -> dict[str, Any]:
        # Результаты не запрашиваются при синхронизации: FETC? без готового измерения
        # даёт -230 "Data corrupt or stale". Отдаём последнее полученное.
        return dict(self._results)

    def _sync_all(self) -> None:
        was_single_armed = (not self._continuous) and self._armed
        self._read_keys(list(self._params))
        if self._sw_level:
            self._enter_sw_level_hw()
        if was_single_armed:
            self._sync_poll_timer()
        else:
            self._apply_run_mode()
        self._check_errors(context="sync")
        self.sync_done.emit()

    # ------------------------------------------------------ цикл измерения
    def _apply_run_mode(self) -> None:
        """Свободный счёт - INIT:CONT ON и чтение при опросе; иначе - взвод по одному."""
        self._abort()
        if self._free_run and self._continuous and not self._tracing:
            self.write("INIT:CONT ON")
        else:
            self.write("INIT:CONT OFF")
            if self._continuous:
                self._arm()
        self._sync_poll_timer()

    def _arm(self) -> None:
        if self._uses_bus_trace:
            # В LEVEL и FREE+TRAC захват запускаем неблокирующим arm_opc("INIT", "*TRG") в poll(),
            # чтобы не копить устаревший кадр и никогда не блокировать поток через *OPC?.
            self._opc_pending = False
            self.opc_latched = False
            self._set_armed(True)
            return
        self.arm_opc("INIT")
        self._set_armed(True)

    def _abort(self) -> None:
        if self._armed or self._opc_pending:
            self.write("ABOR")
            self._set_armed(False)
        self._opc_pending = False
        self.opc_latched = False

    def _set_armed(self, armed: bool) -> None:
        if armed != self._armed or "meas.armed" not in self._values:
            self._armed = armed
            self._publish("meas.armed", armed)

    @staticmethod
    def _clean_reading(v: float) -> float | None:
        """SCPI-сентинелы (9.91E+37) и NaN/Inf не публикуются как валидная мощность."""
        return v if math.isfinite(v) and abs(v) < 9.9e36 else None

    @staticmethod
    def _integrate_window_mw(ts: list[float], mw: list[float], w0: float, w1: float) -> tuple[float, float] | None:
        """Средняя и пиковая линейная мощность (мВт) на отрезке ``[w0, w1]`` методом трапеций с интерполяцией краёв."""
        n = len(ts)
        if n == 0 or w1 < ts[0] or w0 > ts[-1]:
            return None
        a = max(w0, ts[0])
        b = min(w1, ts[-1])
        if b < a:
            return None
        dt = (ts[-1] - ts[0]) / (n - 1) if n > 1 else 0.0
        if dt <= 0.0 or abs(b - a) <= 1e-15:
            idx = min(max(0, int(round((a - ts[0]) / dt))) if dt > 0 else 0, n - 1)
            val = mw[idx]
            return (val, val) if math.isfinite(val) else None

        def interp_at(t: float) -> float:
            pos = (t - ts[0]) / dt
            i0 = min(max(0, int(math.floor(pos))), n - 1)
            i1 = min(i0 + 1, n - 1)
            frac = pos - i0
            v0, v1 = mw[i0], mw[i1]
            if not (math.isfinite(v0) and math.isfinite(v1)):
                return v0 if math.isfinite(v0) else v1
            return v0 + frac * (v1 - v0)

        pts_t = [a]
        pts_v = [interp_at(a)]
        i_first = max(0, int(math.ceil((a - ts[0]) / dt + 1e-12)))
        i_last = min(n - 1, int(math.floor((b - ts[0]) / dt - 1e-12)))
        for idx in range(i_first, i_last + 1):
            if math.isfinite(mw[idx]):
                pts_t.append(ts[idx])
                pts_v.append(mw[idx])
        pts_t.append(b)
        pts_v.append(interp_at(b))
        finite_v = [v for v in pts_v if math.isfinite(v)]
        if not finite_v:
            return None
        area = 0.0
        span = 0.0
        for i in range(len(pts_t) - 1):
            seg = pts_t[i + 1] - pts_t[i]
            if seg > 0 and math.isfinite(pts_v[i]) and math.isfinite(pts_v[i + 1]):
                area += 0.5 * (pts_v[i] + pts_v[i + 1]) * seg
                span += seg
        avg = area / span if span > 0 else sum(finite_v) / len(finite_v)
        return avg, max(finite_v)

    def _process_sw_level(self, y: list[float]) -> tuple[dict[str, Any], float | None]:
        """Программный запуск по видео-уровню (LEVEL) по массиву TRAC:DATA? (уже с однократной поправкой offset)."""
        out: dict[str, Any] = dict.fromkeys(RESULT_KEYS)
        n = len(y)
        start = float(self._sw_trace_offset)
        cap_len = float(self._hw_trace_time or self._user_trace_time or 100e-6)
        dt = cap_len / (n - 1) if n > 1 else 0.0
        ts_raw = [i * dt for i in range(n)]
        delay = float(self._sw_trig_delay)
        holdoff = max(0.0, float(self._sw_trig_holdoff))
        g_start = float(self._sw_gate_start)
        g_len = max(0.0, float(self._sw_gate_length))
        use_gate = self._user_gate_set and g_len > 0.0
        meta = {
            "trigger": "INT",
            "delay": delay,
            "gate": (g_start, g_len) if use_gate else None,
        }

        finite = [v for v in y if math.isfinite(v)]
        if not finite or n < 2:
            out["trace"] = Trace.linear(start, start + cap_len, y, x_unit="s", y_unit="dBm", name="trace", meta=meta)
            return out, None

        y_min, y_max = min(finite), max(finite)
        off = self._active_offset()
        detected_auto_lvl: float | None = None
        if self._sw_trig_level_auto:
            floor_dbm = -40.0 + off
            if y_max < floor_dbm or (y_max - y_min) < 1.0:
                out["trace"] = Trace.linear(start, start + cap_len, y, x_unit="s", y_unit="dBm", name="trace", meta=meta)
                return out, None
            lo_ref = max(y_min, floor_dbm)
            lvl = round(max(floor_dbm, min(20.0 + off, 0.5 * (y_max + lo_ref))), 1)
            detected_auto_lvl = lvl
        else:
            lvl = self._sw_trig_level

        # Адаптивный гистерезис подавляет дребезг на шуме, не мешая пересечению вблизи верха/низа сигнала
        hyst = min(0.5, 0.25 * max(0.0, y_max - lvl), 0.25 * max(0.0, lvl - y_min))
        slope = self._sw_trig_slope
        crossings: list[tuple[int, float]] = []
        edge_armed = math.isfinite(y[0]) and ((y[0] > lvl) if slope == "NEG" else (y[0] < lvl))
        for i in range(1, n):
            y0, y1 = y[i - 1], y[i]
            if not (math.isfinite(y0) and math.isfinite(y1)):
                continue
            if slope == "NEG":
                if not edge_armed and y0 >= lvl + hyst:
                    edge_armed = True
                if edge_armed and y0 > lvl >= y1:
                    frac = (y0 - lvl) / (y0 - y1) if y0 != y1 else 0.5
                    tc = ts_raw[i - 1] + frac * dt
                    if not crossings or (tc - crossings[-1][1]) >= holdoff:
                        crossings.append((i, tc))
                    edge_armed = False
            else:
                if not edge_armed and y0 <= lvl - hyst:
                    edge_armed = True
                if edge_armed and y0 < lvl <= y1:
                    frac = (lvl - y0) / (y1 - y0) if y1 != y0 else 0.5
                    tc = ts_raw[i - 1] + frac * dt
                    if not crossings or (tc - crossings[-1][1]) >= holdoff:
                        crossings.append((i, tc))
                    edge_armed = False

        # Фоллбэк i == 0 допускаем только БЕЗ строба (use_gate=False): при активном стробе фаза фронта должна быть известна точно
        if not crossings and not use_gate and slope != "NEG" and math.isfinite(y[0]) and y[0] >= lvl and any(v < lvl for v in finite):
            crossings.append((0, ts_raw[0]))

        if not crossings:
            out["trace"] = Trace.linear(start, start + cap_len, y, x_unit="s", y_unit="dBm", name="trace", meta=meta)
            return out, None

        chosen: tuple[int, float] | None = None
        if use_gate:
            win_rel_start = delay + g_start
            win_rel_end = win_rel_start + g_len
            for idx_c, tc in crossings:
                if tc + win_rel_start >= ts_raw[0] - 1e-12 and tc + win_rel_end <= ts_raw[-1] + 1e-12:
                    chosen = (idx_c, tc)
                    break
        else:
            chosen = crossings[0]

        if chosen is None:
            # Фронт есть, но строб не помещается целиком в окно захвата — показываем выровненную трассу без искажённого замера
            t_ref = crossings[0][1] + delay
            x_aligned = [t - t_ref for t in ts_raw]
            out["trace"] = Trace(x_aligned, y, x_unit="s", y_unit="dBm", name="trace", meta=meta)
            return out, detected_auto_lvl

        chosen_idx, t_trig = chosen
        mw = [v if (v := self._dbm_to_mw(val)) is not None else math.nan for val in y]
        if use_gate:
            w0 = t_trig + delay + g_start
            w1 = w0 + g_len
            res = self._integrate_window_mw(ts_raw, mw, w0, w1)
        else:
            # Без явного строба (или GLEN = 0) усредняем саму полку импульса от найденного фронта (с гистерезисом)
            j = chosen_idx
            if slope == "NEG":
                while j < n and math.isfinite(y[j]) and y[j] <= lvl + hyst:
                    j += 1
            else:
                while j < n and math.isfinite(y[j]) and y[j] >= lvl - hyst:
                    j += 1
            seg = [mw[k] for k in range(chosen_idx, max(chosen_idx + 1, j)) if math.isfinite(mw[k])]
            if len(seg) >= 4:
                seg = seg[1:-1]  # отступаем по 1 переходной точке от фронтов
            res = (sum(seg) / len(seg), max(seg)) if seg else None

        if res is not None:
            avg_mw, peak_mw = res
            p_avg = 10.0 * math.log10(max(avg_mw, 1e-30))
            p_peak = 10.0 * math.log10(max(peak_mw, 1e-30))
            out["meas.power"] = self._clean_reading(p_avg)
            out["meas.peak"] = self._clean_reading(p_peak)
            if out["meas.power"] is not None and out["meas.peak"] is not None:
                out["meas.ptav"] = self._clean_reading(p_peak - p_avg)

        # Выравниваем трассу так, чтобы задержанный запуск (t_trig + delay) стоял ровно в t = 0 (как у строба на TracePlot)
        t_ref = t_trig + delay
        x_aligned = [t - t_ref for t in ts_raw]
        out["trace"] = Trace(x_aligned, y, x_unit="s", y_unit="dBm", name="trace", meta=meta)
        return out, detected_auto_lvl

    def _fetch(self) -> None:
        off = self._active_offset()
        if self._sw_level:
            # FETC1? завершает/синхронизирует измерение перед чтением TRAC:DATA? на реальном U2021XA
            try:
                self.query_float("FETC1?")
            except ValueError:
                pass
            raw = self.query_float_block(f"TRAC:DATA? {TRACE_RES}")
            y = [(v + off) if (math.isfinite(v) and abs(v) < 9.9e36) else math.nan for v in raw] if raw else []
            out, auto_lvl = self._process_sw_level(y) if y else (dict.fromkeys(RESULT_KEYS), None)
            if out.get("meas.power") is not None:
                self._sw_level_misses = 0
                self._apply_sw_avg(out)
                self._results = out
                for k, v in out.items():
                    self._publish(k, v)
            else:
                self._sw_level_misses += 1
                if self._results.get("meas.power") is not None and self._sw_level_misses <= SW_LEVEL_HOLD_MISSES:
                    # Пропущен единичный импульс (низкая PRF): удерживаем прошлые скаляры, обновляем только трассу
                    self._results["trace"] = out["trace"]
                    self._publish("trace", out["trace"])
                else:
                    self._results = out
                    for k, v in out.items():
                        self._publish(k, v)
            if auto_lvl is not None:
                self._sw_trig_level = auto_lvl
                if not self._params["trig.level"].same(auto_lvl, self._values.get("trig.level")):
                    self._publish("trig.level", auto_lvl)
            return

        keys = RESULT_KEYS if self._normal else RESULT_KEYS[:1]
        out = dict.fromkeys(RESULT_KEYS)
        for n, (key, _) in FEEDS.items():
            if key in keys:
                val = self._clean_reading(self.query_float(f"FETC{n}?"))
                if val is not None and key in ("meas.power", "meas.peak"):
                    val += off
                out[key] = val
        if self._tracing and self._normal:
            out["trace"] = self._read_trace(offset_db=off)
        self._apply_sw_avg(out)
        self._results = out
        for k, v in out.items():
            self._publish(k, v)

    def _read_trace(self, offset_db: float = 0.0) -> Trace | None:
        y = self.query_float_block(f"TRAC:DATA? {TRACE_RES}")
        if not y:
            return None
        y = [(v + offset_db) if (math.isfinite(v) and abs(v) < 9.9e36) else math.nan for v in y]
        start = float(self._sw_trace_offset)
        length = float(self._user_trace_time or 100e-6)
        meta = {"trigger": self._values.get("trig.source"), "delay": self._sw_trig_delay,
                "gate": (self._sw_gate_start, self._sw_gate_length)}
        return Trace.linear(start, start + length, y, x_unit="s", y_unit="dBm", name="trace", meta=meta)

    def after_resync(self, cleared: bool) -> None:
        """После Device Clear перезапустить взведённое измерение через ABOR + INIT;*OPC."""
        if cleared and self._armed:
            self.write("ABOR")
            self._opc_pending = False
            self.opc_latched = False
            self._arm()
            self._resync_rearmed = True
            return
        super().after_resync(cleared)

    def after_poll_timeout(self) -> None:
        """Чтение результата прервал таймаут (обмен уже восстановлен): сбросить и взвести снова."""
        if self._resync_rearmed:
            self._resync_rearmed = False
            return
        if self._continuous and not (self._free_run and not self._tracing):
            self._abort()
            self._arm()

    def poll(self) -> None:
        self._resync_rearmed = False
        if self._free_run and self._continuous and not self._tracing:
            self._fetch()
            return
        if not self._armed:
            return
        if self._uses_bus_trace:
            if not self._opc_pending:
                self.arm_opc("INIT", "*TRG")
            if self.opc_done():
                if not self._continuous:
                    self._set_armed(False)
                self._fetch()
            return
        if self.opc_done():
            self._set_armed(False)
            try:
                self._fetch()
            except ValueError:
                if self._continuous and self._state is ConnectionState.CONNECTED:
                    self._arm()
                raise
            if self._continuous and self._state is ConnectionState.CONNECTED:
                self._arm()

    def _single_timeout_ms(self) -> int:
        """Запас таймаута для синхронного *OPC? в действии single с учётом длины трассы и усреднения."""
        hw_avg = 1 if (self._sw_level or self._sw_avg_state) else max(1, int(self._values.get("avg.count") or 1))
        cap_s = self._hw_trace_time if self._uses_bus_trace else 0.02
        est_ms = int((cap_s * hw_avg * 2.0 + 2.0) * 1000)
        return min(CAL_TIMEOUT_MS, max(self.transport.timeout_ms, est_ms))

    def run_custom_action(self, name: str, args: tuple) -> Any:
        if name == "single":
            self._continuous = False
            self._publish("meas.continuous", False)
            self._abort()
            self.write("INIT:CONT OFF")
            if self._uses_bus_trace or self._free_run:
                if self._sw_level:
                    self._clear_results()
                old = self.transport.timeout_ms
                need = self._single_timeout_ms()
                if need > old:
                    self.transport.timeout_ms = need
                try:
                    self.write("INIT")
                    if self._uses_bus_trace:        # LEVEL или FREE+TRAC: программный BUS-триггер
                        self.write("*TRG")
                    self.query("*OPC?")
                    self._fetch()
                finally:
                    if need > old:
                        try:
                            self.transport.timeout_ms = old
                        except Exception:  # noqa: BLE001 - не маскировать исходную ошибку связи
                            pass
            else:
                self._clear_results()
                self._arm()
            self._sync_poll_timer()
            return None
        if name == "abort":
            self._continuous = False
            self._publish("meas.continuous", False)
            self._abort()
            self.write("INIT:CONT OFF")
            self.write("ABOR")
            self._clear_sw_avg()
            self._clear_results()
            self._sync_poll_timer()
            return None
        if name == "restart":
            was_armed, was_cont_free = self._stop_acquisition()
            if not (was_armed or was_cont_free):
                self.write("ABOR")
            self._clear_sw_avg()
            if was_cont_free or self._continuous:
                self._apply_run_mode()
            elif was_armed:
                self._arm()
            return None
        if name == "sw_avg_reset":
            self._clear_sw_avg()
            if self._armed:
                self._abort()
                self._arm()
            return None
        if name == "trigger":
            self.write("*TRG")
            return None
        if name in ("zero", "calibrate"):
            self._stop_acquisition()
            self._clear_sw_avg()
            old = self.transport.timeout_ms
            self.transport.timeout_ms = CAL_TIMEOUT_MS
            ok = False
            try:
                self.write("CAL:ZERO:AUTO ONCE" if name == "zero" else "CAL:AUTO ONCE")
                self.query("*OPC?")
                ok = True
            finally:
                try:
                    self.transport.timeout_ms = old
                except Exception:  # noqa: BLE001 - не маскировать исходную ошибку связи
                    pass
                if ok and self._state is ConnectionState.CONNECTED and not self._stopping:
                    self._apply_run_mode()
            return None
        if name == "reset":
            self._abort()
            self.write("*RST")
            self.query("*OPC?")
            self.on_connected()
            self._sync_all()
            return None
        return super().run_custom_action(name, args)
