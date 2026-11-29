"""Симулятор датчика мощности Keysight U2021XA с моделью входного сигнала.

Сигнал: импульсный (``on_dbm`` в течение ``width`` каждые ``period``, иначе ``off_dbm``)
или непрерывный (``width = None``). Меняется из тестов: ``sim.set_signal(...)``.

Модель запуска (как в мануале U2020 X-Series):
* IMM - измерение сразу; INIT:CONT ON - свободный счёт;
* INT - по уровню: нужен перепад через ``TRIG:LEV`` (импульс с on >= уровня > off).
  Непрерывный сигнал перепада не даёт - запуска нет, измерение ждёт;
* EXT - ``sim.fire_external()``; BUS - ``*TRG``; HOLD - только ``TRIG:IMM``.
* ``INIT`` перекрываемая: ``*OPC`` взводит бит OPC только по окончании измерения.
Конфликты -221: INT при DET:FUNC AVER, TRIG:SLOP не при INT/EXT, FEED с ``ON SWEEP`` не при INT/EXT,
FEED PEAK/PTAV при AVER. FETC? без данных -> -230.
"""
from __future__ import annotations

import math

from ..transport import float_block
from .base import ESR_EXE, ESR_OPC, SimError, SimInstrument

__all__ = ["KeysightU2021XASim"]


def _lin(dbm: float) -> float:
    return 10 ** (dbm / 10)


def _db(mw: float) -> float:
    return 10 * math.log10(max(mw, 1e-30))


class KeysightU2021XASim(SimInstrument):
    IDN = "Keysight Technologies,U2021XA,MY00000001,A1.03.05"

    def __init__(self, trig_level_includes_offset: bool = False, bus_phase_s: float = 0.0,
                 bus_opc_polls: int = 0):
        """``trig_level_includes_offset=True`` — прошивка сама сдвигает TRIG:LEV и его MIN/MAX на CORR:GAIN2;
        ``bus_phase_s`` — фазовый сдвиг захвата в режиме BUS (моделирует случайную фазу импульсов);
        ``bus_opc_polls`` — сколько чтений *ESR? длится измерение после *TRG (0 — мгновенно)."""
        self.trig_level_includes_offset = bool(trig_level_includes_offset)
        self.bus_phase_s = float(bus_phase_s)
        self.bus_opc_polls = max(0, int(bus_opc_polls))
        super().__init__()

    def reset(self) -> None:
        self.cfg = {"freq": 50e6, "det": "NORM", "vid": "OFF", "aver": True, "coun": 4, "coun_auto": True,
                    "gain2": 0.0, "gain2_stat": False, "src": "IMM", "lev": 0.0, "lev_auto": True,
                    "slop": "POS", "del": 0.0, "hold": 1e-6, "offs": 0.0, "swe": 100e-6, "cont": False,
                    "trac": False, "trac_time": 100e-6, "trac_offs": 0.0, "trac_unit": "DBM",
                    "form": "ASC", "list_stat": False}
        self.units = {n: "DBM" for n in range(1, 5)}
        self.feeds = {n: "POW:AVER" for n in range(1, 5)}
        self.calc_gain_stat = {n: False for n in range(1, 5)}
        self.calc_rel_stat = {n: False for n in range(1, 5)}
        self.measuring = False
        self.opc_pending = False
        self._bus_polls_left = 0
        self.results: dict[int, float] | None = None
        self.trace: list[float] | None = None
        self.zeroed = self.calibrated = False
        if not hasattr(self, "signal"):
            self.signal = {"on_dbm": -10.0, "off_dbm": -120.0, "period": 1e-3, "width": 100e-6}

    # --------------------------------------------------------------- тесты
    def set_signal(self, on_dbm: float | None = None, width: float | None | str = "keep",
                   period: float | None = None, off_dbm: float | None = None) -> None:
        if on_dbm is not None:
            self.signal["on_dbm"] = on_dbm
        if width != "keep":
            self.signal["width"] = width
        if period is not None:
            self.signal["period"] = period
        if off_dbm is not None:
            self.signal["off_dbm"] = off_dbm
        self._try_trigger("INT")

    def fire_external(self) -> None:
        self._try_trigger("EXT")

    # ------------------------------------------------------------- физика
    def _power_at(self, t: float) -> float:
        s = self.signal
        if s["width"] is None:
            return _lin(s["on_dbm"])
        return _lin(s["on_dbm"] if (t % s["period"]) < s["width"] else s["off_dbm"])

    def _trig_origin(self, triggered: bool) -> float:
        s, c = self.signal, self.cfg
        if triggered and c["src"] == "BUS":
            return self.bus_phase_s
        if triggered and c["src"] == "INT" and c["slop"] == "NEG" and s["width"] is not None:
            return float(s["width"])
        return 0.0

    def _compute(self, triggered: bool) -> dict[str, float]:
        s, c = self.signal, self.cfg
        if c["det"] == "AVER" or not triggered:
            if s["width"] is None:
                avg = peak = _lin(s["on_dbm"])
            else:
                duty = min(1.0, s["width"] / s["period"])
                avg = _lin(s["on_dbm"]) * duty + _lin(s["off_dbm"]) * (1 - duty)
                peak = _lin(s["on_dbm"])
        else:
            t0 = self._trig_origin(triggered) + c["del"] + c["offs"]
            n = 2000
            pts = [self._power_at(t0 + c["swe"] * i / n) for i in range(n + 1)] if c["swe"] > 0 \
                else [self._power_at(t0)]
            avg, peak = sum(pts) / len(pts), max(pts)
        off = c["gain2"] if c["gain2_stat"] else 0.0
        return {"AVER": _db(avg) + off, "PEAK": _db(peak) + off, "PTAV": _db(peak) - _db(avg),
                "MIN": _db(min(avg, peak)) + off}

    def _trace(self, n: int, triggered: bool = False) -> list[float]:
        c = self.cfg
        off = c["gain2"] if c["gain2_stat"] else 0.0
        t0, dt = self._trig_origin(triggered) + c["del"] + c["trac_offs"], c["trac_time"] / (n - 1)
        return [_db(self._power_at(t0 + i * dt)) + off for i in range(n)]

    def _complete(self, triggered: bool) -> None:
        self.trace = self._trace(1000, triggered=triggered) if self.cfg["trac"] else None
        r = self._compute(triggered)
        self.results = {n: r[self.feeds[n].split(":")[1].split()[0][:4]] for n in self.feeds}
        self.measuring = False
        if self.opc_pending:
            self.opc_pending = False
            self.esr |= ESR_OPC

    def _edge_available(self) -> bool:
        s = self.signal
        if s["width"] is None or s["on_dbm"] <= s["off_dbm"]:
            return False
        if self.cfg["lev_auto"]:
            if s["on_dbm"] < -40.0 or (s["on_dbm"] - s["off_dbm"]) < 1.0:
                return False
            lo_floor = max(s["off_dbm"], -40.0)
            auto_lev = max(-40.0, min(20.0, (s["on_dbm"] + lo_floor) / 2.0))
            self.cfg["lev"] = round(auto_lev, 1)
            return True
        lev = self.cfg["lev"]
        return s["on_dbm"] >= lev > s["off_dbm"]

    def _try_trigger(self, event: str) -> None:
        if not self.measuring:
            return
        src = self.cfg["src"]
        if src == "IMM" or (src == event == "INT" and self._edge_available()) or (src == event != "INT"):
            self._complete(triggered=src != "IMM")

    # ------------------------------------------------------------ команды
    def _register_common(self) -> None:
        super()._register_common()
        self._handlers = [h for h in self._handlers if h[0] not in ("*OPC", "*TRG", "*ESR")]

        def esr_q(a, g):
            if self.measuring and self._bus_polls_left > 0:
                self._bus_polls_left -= 1
                if self._bus_polls_left == 0:
                    self._complete(triggered=True)
            v, self.esr = self.esr, 0
            return str(v)

        def opc(a, g):
            if self.measuring:
                self.opc_pending = True
            else:
                self.esr |= ESR_OPC

        def opc_q(a, g):
            if self.measuring and self._bus_polls_left > 0:
                self._bus_polls_left = 0
                self._complete(triggered=True)
            return "1"

        self.on("*ESR", get=esr_q)
        self.on("*OPC", opc, opc_q)
        self.on("*TRG", lambda a, g: self._bus_trigger())

    def _bus_trigger(self) -> None:
        if self.measuring and self.cfg["src"] == "BUS":
            if self.bus_opc_polls > 0:
                self._bus_polls_left = self.bus_opc_polls
            else:
                self._complete(triggered=True)

    def _abort_cmd(self, a, g) -> None:
        self.measuring = False
        self.opc_pending = False
        self._bus_polls_left = 0

    def register(self) -> None:
        self.on("SYSTem:ERRor", get=self._err)
        num = self._num
        self.on("FORMat[:DATA]", self._form_set, lambda a, g: self.cfg["form"])
        self.on("[SENSe[1]:]LIST:STATe", self._bool("list_stat"), self._get("list_stat"))
        self.on("[SENSe[1]:]FREQuency[:CW]", num("freq", 1e3, 1000e9), self._get("freq"))
        self.on("[SENSe[1]:]DETector:FUNCtion", self._det_set, lambda a, g: self.cfg["det"])
        self.on("[SENSe[1]:]BANDwidth:VIDeo", self._vid_set, lambda a, g: self.cfg["vid"])
        self.on("[SENSe[1]:]AVERage:COUNt:AUTO", self._bool("coun_auto"), self._get("coun_auto"))
        self.on("[SENSe[1]:]AVERage:COUNt", self._count_set, lambda a, g: str(self.cfg["coun"]))
        self.on("[SENSe[1]:]AVERage[:STATe]", self._bool("aver"), self._get("aver"))
        self.on("[SENSe[1]:]CORRection:GAIN2:STATe", self._bool("gain2_stat"), self._get("gain2_stat"))
        self.on("[SENSe[1]:]CORRection:GAIN2[:INPut][:MAGNitude]", num("gain2", -100, 100), self._get("gain2"))
        self.on("[SENSe[1]:]SWEep[1]:OFFSet:TIME", num("offs", -1, 1), self._get("offs"))
        self.on("[SENSe[1]:]SWEep[1]:TIME", num("swe", 0, 1), self._get("swe"))
        self.on("TRIGger[:SEQuence[1]]:SOURce", self._src_set, lambda a, g: self.cfg["src"])
        self.on("TRIGger[:SEQuence]:LEVel:AUTO", self._bool("lev_auto"), self._get("lev_auto"))
        self.on("TRIGger[:SEQuence]:LEVel", self._lev_set, self._lev_get)
        self.on("TRIGger[:SEQuence]:SLOPe", self._slop_set, lambda a, g: self.cfg["slop"])
        self.on("TRIGger[:SEQuence]:DELay", self._del_set, self._get("del"))
        self.on("TRIGger[:SEQuence]:HOLDoff", self._hold_set, self._get("hold"))
        self.on("TRIGger[:SEQuence[1]]:IMMediate", lambda a, g: self.measuring and self._complete(True))
        self.on("INITiate[1]:CONTinuous", self._cont_set, self._get("cont"))
        self.on("INITiate[1][:IMMediate]", self._init)
        self.on("ABORt[1]", self._abort_cmd)
        self.on("UNIT#:POWer", self._unit_set, lambda a, g: self.units[int(g[0])])
        self.on("CALCulate#:GAIN:STATe", self._calc_gain_stat_set,
                lambda a, g: "1" if self.calc_gain_stat[int(g[0])] else "0")
        self.on("CALCulate#:RELative:STATe", self._calc_rel_stat_set,
                lambda a, g: "1" if self.calc_rel_stat[int(g[0])] else "0")
        self.on("CALCulate#:FEED[1]", self._feed_set, lambda a, g: f'"{self.feeds[int(g[0])]}"')
        self.on("FETCh#[:SCALar][:POWer:AC]", get=self._fetch)
        self.on("TRACe[1]:STATe", self._trac_set, self._get("trac"))
        self.on("[SENSe[1]:]TRACe:UNIT", self._enum("trac_unit", {"DBM": "DBM", "W": "W"}),
                lambda a, g: self.cfg["trac_unit"])
        self.on("TRACe[1]:UNIT", self._enum("trac_unit", {"DBM": "DBM", "W": "W"}),
                lambda a, g: self.cfg["trac_unit"])
        self.on("SENSe[1]:TRACe:TIME", self._norm_only(self._num("trac_time", 25e-9, 1)),
                self._norm_only(self._get("trac_time")))
        self.on("SENSe[1]:TRACe:OFFSet:TIME", self._norm_only(self._num("trac_offs", -1, 1)),
                self._norm_only(self._get("trac_offs")))
        self.on("TRACe[1][:DATA]", get=self._trac_data)
        self.on("CALibration[1]:ZERO:AUTO", lambda a, g: setattr(self, "zeroed", True))
        self.on("CALibration[1]:AUTO", lambda a, g: setattr(self, "calibrated", True))

    def _err(self, a, g):
        code, msg = self.errors.popleft() if self.errors else (0, "No error")
        return f'{code:+d},"{msg}"'

    # помощники
    def _get(self, k):
        def fn(a, g):
            v = self.cfg[k]
            if isinstance(v, bool):
                return "1" if v else "0"
            return f"{v:+.6E}" if isinstance(v, float) else str(v)
        return fn

    def _num(self, k, lo, hi):
        def fn(a, g):
            self.cfg[k] = self.num(a, lo, hi)
        return fn

    def _bool(self, k):
        def fn(a, g):
            self.cfg[k] = self.boolean(a)
        return fn

    def _enum(self, k, table):
        def fn(a, g):
            t = a.strip().upper()
            if t not in table:
                raise SimError(-224, "Illegal parameter value", ESR_EXE)
            self.cfg[k] = table[t]
        return fn

    def _form_set(self, a, g):
        head = a.strip().upper().split(",", 1)[0].strip()
        if head in ("ASC", "ASCII"):
            self.cfg["form"] = "ASC"
        elif head == "REAL":
            self.cfg["form"] = "REAL"
        else:
            raise SimError(-224, "Illegal parameter value", ESR_EXE)

    def _vid_set(self, a, g):
        t = a.strip().upper()
        table = {"OFF": "OFF", "LOW": "LOW", "MED": "MED", "MEDIUM": "MED", "HIGH": "HIGH"}
        if t not in table:
            raise SimError(-224, "Illegal parameter value", ESR_EXE)
        val = table[t]
        if self.cfg["det"] == "AVER" and val != "OFF":
            raise SimError(-221, "Settings conflict", ESR_EXE)
        self.cfg["vid"] = val

    def _det_set(self, a, g):
        t = a.strip().upper()
        mode = {"NORM": "NORM", "NORMAL": "NORM", "AVER": "AVER", "AVERAGE": "AVER"}.get(t)
        if mode is None:
            raise SimError(-224, "Illegal parameter value", ESR_EXE)
        if mode == "AVER" and (self.cfg["src"] == "INT" or self.cfg["vid"] != "OFF"):
            raise SimError(-221, "Settings conflict", ESR_EXE)
        if mode == "AVER" and self.cfg["del"] < 0:
            self.cfg["del"] = 0.0
        self.cfg["det"] = mode

    def _src_set(self, a, g):
        t = a.strip().upper()
        src = {"IMM": "IMM", "IMMEDIATE": "IMM", "INT": "INT", "INT1": "INT", "INTERNAL": "INT",
               "EXT": "EXT", "EXTERNAL": "EXT", "BUS": "BUS", "HOLD": "HOLD"}.get(t)
        if src is None:
            raise SimError(-224, "Illegal parameter value", ESR_EXE)
        if src == "INT" and self.cfg["det"] == "AVER":
            raise SimError(-221, "Settings conflict", ESR_EXE)
        if src == "IMM" and self.cfg["trac"]:
            raise SimError(-221, "Settings conflict", ESR_EXE)
        self.cfg["src"] = src

    def _slop_set(self, a, g):
        if self.cfg["src"] not in ("INT", "EXT"):
            raise SimError(-221, "Settings conflict", ESR_EXE)
        t = a.strip().upper()
        self.cfg["slop"] = {"POS": "POS", "POSITIVE": "POS", "NEG": "NEG", "NEGATIVE": "NEG"}[t]

    def _del_set(self, a, g):
        val = self.num(a, -1, 1)
        if self.cfg["src"] == "IMM" or (self.cfg["det"] == "AVER" and val < 0):
            raise SimError(-221, "Settings conflict", ESR_EXE)
        self.cfg["del"] = val

    def _hold_set(self, a, g):
        if self.cfg["src"] == "IMM":
            raise SimError(-221, "Settings conflict", ESR_EXE)
        self.cfg["hold"] = self.num(a, 1e-6, 0.4)

    def _calc_gain_stat_set(self, a, g):
        self.calc_gain_stat[int(g[0])] = self.boolean(a)

    def _calc_rel_stat_set(self, a, g):
        self.calc_rel_stat[int(g[0])] = self.boolean(a)

    def _lev_offset(self) -> float:
        if self.trig_level_includes_offset and self.cfg["gain2_stat"]:
            return float(self.cfg["gain2"])
        return 0.0

    def _lev_get(self, a, g):
        off = self._lev_offset()
        arg = a.strip().upper()
        if arg in ("MIN", "MINIMUM"):
            val = -40.0 + off
        elif arg in ("MAX", "MAXIMUM"):
            val = 20.0 + off
        else:
            val = self.cfg["lev"] + off
        return f"{val:+.6E}"

    def _lev_set(self, a, g):
        off = self._lev_offset()
        self.cfg["lev"] = self.num(a, -40.0 + off, 20.0 + off) - off
        self.cfg["lev_auto"] = False

    def _count_set(self, a, g):
        self.cfg["coun"] = int(self.num(a, 1, 1024))
        self.cfg["coun_auto"] = False

    def _cont_set(self, a, g):
        self.cfg["cont"] = self.boolean(a)
        if self.cfg["cont"]:
            self.measuring = False

    def _init(self, a, g):
        if self.cfg["cont"]:
            raise SimError(-213, "Init ignored", ESR_EXE)
        self.measuring = True
        self._try_trigger("INT")

    def _unit_set(self, a, g):
        self.units[int(g[0])] = {"DBM": "DBM", "W": "W"}[a.strip().upper()]

    def _feed_set(self, a, g):
        feed = a.strip().strip('"').upper()
        if "ON SWEEP" in feed and self.cfg["src"] not in ("INT", "EXT"):
            raise SimError(-221, "Settings conflict", ESR_EXE)        # как на приборе (проверено)
        if self.cfg["det"] == "AVER" and ("PEAK" in feed or "PTAV" in feed):
            raise SimError(-221, "Settings conflict", ESR_EXE)
        self.feeds[int(g[0])] = feed

    def _norm_only(self, fn):
        def wrapped(a, g):
            if self.cfg["det"] == "AVER":
                raise SimError(-221, "Settings conflict", ESR_EXE)
            return fn(a, g)
        return wrapped

    def _trac_set(self, a, g):
        on = self.boolean(a)
        if on and (self.cfg["det"] == "AVER" or self.cfg["cont"] or self.cfg["src"] == "IMM" or self.cfg["list_stat"]):
            raise SimError(-221, "Settings conflict", ESR_EXE)
        self.cfg["trac"] = on
        self.trace = None

    def _trac_data(self, a, g):
        res = a.strip().upper()[:4]
        n = {"HRES": 2000, "MRES": 1000, "LRES": 240}.get(res)
        if n is None:
            raise SimError(-224, "Illegal parameter value", ESR_EXE)
        if not self.cfg["trac"] or self.cfg["cont"]:
            raise SimError(-221, "Settings conflict", ESR_EXE)
        if self.trace is None or self.measuring:
            raise SimError(-230, "Data corrupt or stale", ESR_EXE)
        data = self.trace if n == len(self.trace) else self._trace(n, triggered=self.cfg["src"] != "IMM")
        if self.cfg["trac_unit"] == "W":
            data = [10 ** ((v - 30) / 10) for v in data]
        return float_block(data)

    def _fetch(self, a, g):
        n = int(g[0])
        if self.cfg["cont"] and self.cfg["src"] == "IMM":
            r = self._compute(triggered=False)
            val = r[self.feeds[n].split(":")[1].split()[0][:4]]
        else:
            if self.results is None or self.measuring:
                raise SimError(-230, "Data corrupt or stale", ESR_EXE)
            val = self.results[n]
        if self.cfg["form"] != "ASC":
            return float_block([val])
        return f"{val:+.6E}"
