"""U2021XA: свободный счёт, запуск по уровню, строб, конфликты режимов."""
import math

import pytest

from visalab.core import PStatus
from visalab.drivers import KeysightU2021XA
from visalab.sim import KeysightU2021XASim

from conftest import flush


@pytest.fixture
def pm(make):
    return make(KeysightU2021XA, KeysightU2021XASim)


def setp(drv, rec, key, value):
    drv.set_param(key, value); flush(drv)
    return rec.last_status(key)[0]


def test_connect_sets_units_and_feeds_without_reset(pm):
    drv, sim, rec = pm
    assert "*RST" not in sim.history
    assert all(u == "DBM" for n, u in sim.units.items() if n <= 3)
    assert sim.feeds[2] == "POW:PEAK" and sim.feeds[3] == "POW:PTAV"     # свободный счёт: без строба
    assert not rec.errors
    assert rec.values["detector"] == "NORMAL" and rec.values["trig.source"] == "IMM"
    assert rec.values["meas.continuous"] is True and sim.cfg["cont"] is True   # свободный счёт


def test_free_run_average_power(pm):
    drv, sim, rec = pm
    sim.set_signal(on_dbm=0.0, width=100e-6, period=1e-3)          # скважность 10 -> -10 dBm
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(-10.0, abs=0.01)
    assert rec.values["meas.peak"] == pytest.approx(0.0, abs=0.01)


def test_level_trigger_gated_measurement(pm):
    """Главный сценарий: запуск по фронту импульса, строб внутри импульса."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=5.0, width=200e-6, period=1e-3, off_dbm=-60)
    for k, v in (("trig.level", -10.0), ("gate.start", 20e-6), ("gate.length", 100e-6), ("trig.source", "INT")):
        assert setp(drv, rec, k, v) is PStatus.WRITTEN, k
    assert sim.cfg["cont"] is False                    # драйвер взводит по одному
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(5.0, abs=0.01)      # строб целиком в импульсе
    assert rec.values["meas.ptav"] == pytest.approx(0.0, abs=0.01)
    assert rec.values["meas.armed"] is True            # взведено снова (continuous)
    n_init = sim.history.count("INIT")
    drv.poll()
    assert sim.history.count("INIT") == n_init + 1     # каждое измерение - новый взвод


def test_no_trigger_means_waiting_not_error(pm):
    """CW-сигнал не даёт фронта: измерение ждёт, опрос не блокируется и не рвёт связь."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=0.0, width=None)
    setp(drv, rec, "trig.level", -10.0)
    setp(drv, rec, "trig.source", "INT")
    for _ in range(5):
        drv._on_poll()
    assert rec.values["meas.armed"] is True and rec.values["meas.power"] is None
    assert not rec.comm and drv.state.value == "connected"
    sim.set_signal(width=200e-6, period=1e-3)         # появились импульсы - пришёл запуск
    drv._on_poll()
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.01)


def test_single_shot(pm):
    drv, sim, rec = pm
    setp(drv, rec, "meas.continuous", False)
    setp(drv, rec, "trig.source", "BUS")
    drv.run_action("single")
    drv.poll()
    assert rec.values["meas.armed"] is True and rec.values["meas.power"] is None
    drv.run_action("trigger")                         # *TRG
    drv.poll()
    assert rec.values["meas.armed"] is False and rec.values["meas.power"] is not None
    drv.poll()
    assert rec.values["meas.armed"] is False          # не взводится снова


def test_level_trigger_switches_detector_to_normal(pm):
    """INT при AVERage на приборе -221; драйвер прячет конфликт."""
    drv, sim, rec = pm
    setp(drv, rec, "detector", "AVERAGE")
    assert setp(drv, rec, "trig.source", "INT") is PStatus.WRITTEN
    assert rec.values["detector"] == "NORMAL" and not rec.errors
    assert setp(drv, rec, "detector", "AVERAGE") is PStatus.WRITTEN
    assert rec.values["trig.source"] == "IMM" and not rec.errors
    assert rec.values["meas.peak"] is None             # в AVERAGE пика нет


def test_offset_and_gate_partly_outside_pulse(pm):
    drv, sim, rec = pm
    sim.set_signal(on_dbm=0.0, width=100e-6, period=1e-3, off_dbm=-100)
    for k, v in (("offset", 20.0), ("offset.state", True), ("trig.level", -20.0),
                 ("gate.start", 50e-6), ("gate.length", 100e-6), ("trig.source", "INT")):
        setp(drv, rec, k, v)
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(20 + 10 * math.log10(0.5), abs=0.05)   # половина строба
    assert rec.values["meas.peak"] == pytest.approx(20.0, abs=0.01)


def test_param_change_rearms(pm):
    drv, sim, rec = pm
    sim.set_signal(on_dbm=0.0, width=None)            # нет запуска - ждёт в программном LEVEL, не вешая датчик
    setp(drv, rec, "trig.level", -10.0)
    setp(drv, rec, "trig.source", "INT")
    setp(drv, rec, "freq", 1e9)
    assert sim.cfg["src"] == "BUS" and rec.values["meas.armed"] is True


def test_zero_uses_long_timeout(pm):
    drv, sim, rec = pm
    drv.run_action("zero")
    assert sim.zeroed and drv.transport.timeout_ms == drv.TIMEOUT_MS


def test_free_run_normal_mode_no_conflict(pm):
    """Ошибка с прибора: свободный счёт + NORMal давал -221 на FEED "... ON SWEEP1"."""
    drv, sim, rec = pm
    setp(drv, rec, "detector", "AVERAGE")
    assert setp(drv, rec, "detector", "NORMAL") is PStatus.WRITTEN
    assert not rec.errors and sim.feeds[1] == "POW:AVER" and sim.feeds[2] == "POW:PEAK"
    sim.set_signal(on_dbm=0.0, width=100e-6, period=1e-3)
    drv.poll()
    assert rec.values["meas.peak"] == pytest.approx(0.0, abs=0.01)


def test_gate_feeds_follow_trigger_source(pm):
    drv, sim, rec = pm
    setp(drv, rec, "trig.level", -10.0)
    setp(drv, rec, "trig.source", "INT")
    # Программный LEVEL не включает аппаратный ON SWEEP1 и держит датчик в BUS + TRAC:STAT ON
    assert sim.cfg["src"] == "BUS" and sim.cfg["trac"] is True
    assert sim.feeds[1] == "POW:AVER" and sim.feeds[3] == "POW:PTAV"
    setp(drv, rec, "trig.source", "IMM")
    assert sim.feeds[1] == "POW:AVER" and sim.cfg["src"] == "IMM" and sim.cfg["trac"] is False and not rec.errors
    setp(drv, rec, "trig.source", "EXT")
    setp(drv, rec, "detector", "AVERAGE")              # EXT + AVER разрешено, строб у среднего остаётся
    assert sim.feeds[1] == "POW:AVER ON SWEEP1" and not rec.errors


def test_float_block_roundtrip():
    from visalab.transport import float_block, parse_float_block
    vals = [-10.0, 1.5, -120.25]
    assert parse_float_block(float_block(vals).encode("latin-1")) == vals


def test_time_domain_trace(pm):
    """Временная область: TRAC:STAT ON -> DET NORM, свободный счёт по одному измерению, трасса 1000 точек."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=0.0, width=100e-6, period=1e-3, off_dbm=-60)
    assert setp(drv, rec, "detector", "AVERAGE") is PStatus.WRITTEN
    assert setp(drv, rec, "trace.state", True) is PStatus.WRITTEN
    assert rec.values["detector"] == "NORMAL" and sim.cfg["det"] == "NORM"
    assert sim.cfg["cont"] is False                    # трасса только при INIT:CONT OFF
    assert setp(drv, rec, "trace.time", 1e-3) is PStatus.WRITTEN
    assert setp(drv, rec, "trace.offset", -100e-6) is PStatus.WRITTEN
    drv.poll()
    t = rec.values["trace"]
    assert len(t) == 1000 and t.x[0] == pytest.approx(-100e-6) and t.x[-1] == pytest.approx(900e-6)
    assert max(t.y) == pytest.approx(0.0, abs=0.01) and min(t.y) == pytest.approx(-60.0, abs=0.01)
    on = [x for x, y in zip(t.x, t.y) if y > -30]
    assert on[0] == pytest.approx(0.0, abs=2e-6) and on[-1] == pytest.approx(100e-6, abs=2e-6)
    assert setp(drv, rec, "detector", "AVERAGE") is PStatus.WRITTEN   # трасса выключается сама
    assert rec.values["trace.state"] is False and sim.cfg["trac"] is False
    assert not rec.errors


def test_level_mode_stops_free_run_and_disables_auto_level(pm):
    """Переход FREE RUN -> LEVEL переводит датчик в INIT:CONT OFF + BUS + TRAC:STAT ON без TRIG:SOUR INT / TRIG:LEV / TRIG:DEL."""
    drv, sim, rec = pm
    del sim.history[:]
    assert setp(drv, rec, "trig.source", "INT") is PStatus.WRITTEN
    assert "INIT:CONT OFF" in sim.history
    assert "TRIG:SOUR INT" not in sim.history
    assert not any(c.startswith("TRIG:DEL") for c in sim.history)
    assert sim.history.index("TRIG:SOUR BUS") < sim.history.index("TRAC:STAT ON")
    assert sim.cfg["src"] == "BUS" and sim.cfg["trac"] is True and not rec.errors
    del sim.history[:]
    assert setp(drv, rec, "trig.level", -12.0) is PStatus.WRITTEN
    assert not any(c.startswith("TRIG:LEV") for c in sim.history)
    assert rec.values["trig.level"] == pytest.approx(-12.0)
    assert rec.values["trig.level_auto"] is False and not rec.errors


def test_level_mode_rearms_after_readbacks_and_clears_stale_reading(pm):
    """Переход FREE -> LEVEL и смена порога сбрасывают старое показание и не оставляют устаревших данных."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=-10.0, width=None)           # CW: в FREE RUN даёт -10 dBm, в LEVEL фронта нет
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(-10.0, abs=0.05)

    assert setp(drv, rec, "trig.source", "INT") is PStatus.WRITTEN
    # Старое показание FREE RUN сброшено до прихода запуска
    assert rec.values["meas.power"] is None and rec.values["meas.armed"] is True
    assert not rec.errors

    # Появились импульсы -> сработал программный запуск по уровню
    sim.set_signal(on_dbm=0.0, width=200e-6, period=1e-3, off_dbm=-60.0)
    assert setp(drv, rec, "trig.level", -10.0) is PStatus.WRITTEN
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.05)

    # Подняли порог выше импульса -> старый результат сброшен, датчик ждёт (но трасса всё равно видна!)
    assert setp(drv, rec, "trig.level", 10.0) is PStatus.WRITTEN
    assert rec.values["meas.power"] is None and rec.values["meas.armed"] is True
    drv.poll()
    assert rec.values["meas.power"] is None and rec.values["trace"] is not None


def test_level_auto_triggers_and_updates_detected_level(pm):
    """В режиме LEVEL AUTO датчик сам подбирает порог и после измерения обновляет trig.level в GUI."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=-10.0, width=200e-6, period=1e-3, off_dbm=-60.0)
    assert setp(drv, rec, "trig.level_auto", True) is PStatus.WRITTEN
    assert setp(drv, rec, "gate.start", 20e-6) is PStatus.WRITTEN
    assert setp(drv, rec, "gate.length", 100e-6) is PStatus.WRITTEN
    assert setp(drv, rec, "trig.source", "INT") is PStatus.WRITTEN
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(-10.0, abs=0.05)
    assert rec.values["trig.level"] < -10.0 and rec.values["trig.level"] > -40.0
    assert not rec.errors


def test_level_negative_slope_triggers_on_falling_edge(pm):
    """Фронт NEG запускает строб от спада импульса (сразу после спада — уровень паузы)."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=0.0, width=200e-6, period=1e-3, off_dbm=-60.0)
    for k, v in (("trig.level", -10.0), ("gate.start", 20e-6), ("gate.length", 50e-6), ("trig.source", "INT")):
        assert setp(drv, rec, k, v) is PStatus.WRITTEN
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.05)
    assert setp(drv, rec, "trig.slope", "NEG") is PStatus.WRITTEN
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(-60.0, abs=0.5)


def test_batch_write_arms_once_and_resync_aborts_before_init(pm):
    """Пачка параметров в _pending для EXT взводит INIT один раз в конце; after_resync делает ABOR до INIT."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=0.0, width=None)
    del sim.history[:]
    drv.set_param("gate.start", 10e-6)
    drv.set_param("gate.length", 80e-6)
    drv.set_param("trig.source", "EXT")
    flush(drv)
    assert sim.history.count("INIT") == 1
    assert sim.history[-2:] == ["INIT", "*OPC"]

    del sim.history[:]
    drv.after_resync(cleared=True)
    assert sim.history.index("ABOR") < sim.history.index("INIT")
    assert not rec.errors


@pytest.mark.parametrize("hw_shifts", [False, True])
def test_trig_level_accounts_for_calibration_offset(make, hw_shifts):
    """Калибровка (CORR:GAIN2) сдвигает диапазон уровня запуска выше +20 дБм без обращения к аппаратному TRIG:LEV."""
    drv, sim, rec = make(KeysightU2021XA, KeysightU2021XASim,
                         sim=KeysightU2021XASim(trig_level_includes_offset=hw_shifts))
    # физически на датчике импульс +5 дБм; с калибровкой +40 дБ это +45 дБм (> +20 дБм!)
    sim.set_signal(on_dbm=5.0, width=200e-6, period=1e-3, off_dbm=-60.0)
    assert setp(drv, rec, "offset", 40.0) is PStatus.WRITTEN
    assert setp(drv, rec, "offset.state", True) is PStatus.WRITTEN
    assert setp(drv, rec, "trig.level", 35.0) is PStatus.WRITTEN
    assert rec.values["trig.level"] == pytest.approx(35.0)
    assert setp(drv, rec, "gate.start", 20e-6) is PStatus.WRITTEN
    assert setp(drv, rec, "gate.length", 100e-6) is PStatus.WRITTEN
    assert setp(drv, rec, "trig.source", "INT") is PStatus.WRITTEN
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(45.0, abs=0.05)
    assert rec.values["meas.peak"] == pytest.approx(45.0, abs=0.05)
    # выход за динамический диапазон [0..60] дБм (при поправке +40 дБ) отклоняется
    assert setp(drv, rec, "trig.level", 65.0) is PStatus.INVALID
    assert setp(drv, rec, "trig.level", -5.0) is PStatus.INVALID
    # отрицательная поправка (усиление 30 дБ -> offset -30 дБ): допустимы уровни ниже -40 дБм
    assert setp(drv, rec, "offset", -30.0) is PStatus.WRITTEN
    assert setp(drv, rec, "trig.level", -55.0) is PStatus.WRITTEN
    assert rec.values["trig.level"] == pytest.approx(-55.0)
    assert not rec.errors


def test_software_level_10us_pulse(pm):
    """Программный LEVEL стабильно измеряет короткий импульс 10 мкс и выравнивает фронт трассы в t = 0."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=3.0, width=10e-6, period=1e-3, off_dbm=-65.0)
    for k, v in (("trig.level", -10.0), ("gate.start", 1e-6), ("gate.length", 7e-6), ("trig.source", "INT")):
        assert setp(drv, rec, k, v) is PStatus.WRITTEN
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(3.0, abs=0.05)
    assert rec.values["meas.peak"] == pytest.approx(3.0, abs=0.05)
    tr = rec.values["trace"]
    assert tr is not None and len(tr) == 1000
    assert tr.x[0] < 0.0 < tr.x[-1]
    assert not rec.errors


def test_software_sliding_window_averaging(pm):
    """Программное скользящее усреднение: аппаратное = 1, веса 1/k при разгоне и 1/N в окне (в линейных мВт),
    опциональный автосброс и опциональное усреднение трассы."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=0.0, width=None)              # 1.0 mW CW

    assert setp(drv, rec, "sw_avg.count", 3) is PStatus.WRITTEN
    assert setp(drv, rec, "sw_avg.state", True) is PStatus.WRITTEN
    assert sim.cfg["coun"] == 1 and sim.cfg["coun_auto"] is False
    assert rec.values["avg.count"] == 1 and rec.values["avg.auto"] is False

    # k = 1: [1 mW] -> 1.0 mW (0 dBm)
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.01)

    # Переходим на 2.0 mW (+3.0103 dBm)
    p2_dbm = 10.0 * math.log10(2.0)
    sim.set_signal(on_dbm=p2_dbm, width=None)

    # k = 2: [1, 2] -> 1.5 mW
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(10.0 * math.log10(1.5), abs=0.01)

    # k = 3: [1, 2, 2] -> 5/3 mW
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(10.0 * math.log10(5.0 / 3.0), abs=0.01)

    # k = 4 (окно N = 3 сдвинулось): [2, 2, 2] -> 2.0 mW
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(p2_dbm, abs=0.01)

    # Опция сброса выключена (KEEP): смена частоты сохраняет окно для плавности
    assert setp(drv, rec, "sw_avg.reset_on_change", False) is PStatus.WRITTEN
    sim.set_signal(on_dbm=0.0, width=None)              # 1.0 mW
    assert setp(drv, rec, "freq", 2e9) is PStatus.WRITTEN
    drv.poll()                                          # [2, 2, 1] -> 5/3 mW (окно не сброшено!)
    assert rec.values["meas.power"] == pytest.approx(10.0 * math.log10(5.0 / 3.0), abs=0.01)

    # Опция автосброса включена (ARST): смена частоты сбрасывает окно
    assert setp(drv, rec, "sw_avg.reset_on_change", True) is PStatus.WRITTEN
    assert setp(drv, rec, "freq", 3e9) is PStatus.WRITTEN
    drv.poll()                                          # [1] -> 1.0 mW (0 dBm)
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.01)

    # Ручной сброс окна через action sw_avg_reset
    sim.set_signal(on_dbm=p2_dbm, width=None)
    drv.run_action("sw_avg_reset")
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(p2_dbm, abs=0.01)

    # Опциональное поточечное усреднение трассы (в линейных мВт)
    assert setp(drv, rec, "trace.state", True) is PStatus.WRITTEN
    assert setp(drv, rec, "sw_avg.trace", True) is PStatus.WRITTEN
    drv.run_action("sw_avg_reset")
    sim.set_signal(on_dbm=0.0, width=None)              # 1 mW
    drv.run_action("single")
    assert rec.values["trace"].y[0] == pytest.approx(0.0, abs=0.01)
    sim.set_signal(on_dbm=p2_dbm, width=None)           # 2 mW -> среднее по 2 трассам = 1.5 mW
    drv.run_action("single")
    assert rec.values["trace"].y[0] == pytest.approx(10.0 * math.log10(1.5), abs=0.01)

    # Отключаем усреднение трассы -> трасса сразу сырая (2 mW)
    assert setp(drv, rec, "sw_avg.trace", False) is PStatus.WRITTEN
    drv.run_action("single")
    assert rec.values["trace"].y[0] == pytest.approx(p2_dbm, abs=0.01)
    assert not rec.errors


def test_level_no_221_no_blocking_opc_and_single_offset(make):
    """LEVEL: без -221 (TRIG:SOUR BUS -> TRAC:STAT ON -> SENS:TRAC:TIME, без TRIG:DEL/TRIG:HOLD в IMM/LEVEL),
    без блокирующего *OPC? в poll(), аппаратное усреднение = 1, и поправка учитывается ровно 1 раз."""
    sim = KeysightU2021XASim()
    # Имитируем оставшиеся на датчике аппаратные поправки до подключения
    sim.cfg["gain2"] = 15.0
    sim.cfg["gain2_stat"] = True
    sim.calc_gain_stat[1] = True
    drv, sim, rec = make(KeysightU2021XA, KeysightU2021XASim, sim=sim)

    # При подключении аппаратные поправки сброшены, чтобы не удваиваться
    assert sim.cfg["gain2_stat"] is False
    assert sim.calc_gain_stat[1] is False

    # Импульс 10 мкс / период 1 мс, уровень на входе датчика -5 dBm; программная поправка +25 dB -> +20 dBm
    sim.set_signal(on_dbm=-5.0, width=10e-6, period=1e-3, off_dbm=-75.0)
    assert setp(drv, rec, "offset", 25.0) is PStatus.WRITTEN
    assert setp(drv, rec, "offset.state", True) is PStatus.WRITTEN
    assert sim.cfg["gain2_stat"] is False              # поправка чисто программная

    # В FREE RUN средняя мощность за период (скважность 1% = -20 dB): -5 - 20 + 25 = 0 dBm (ровно 1× поправка)
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.05)

    # Переход в LEVEL без ручной настройки GLEN: TRIG:SOUR BUS до TRAC:STAT ON до SENS:TRAC:TIME, без TRIG:DEL
    del sim.history[:]
    assert setp(drv, rec, "trig.source", "INT") is PStatus.WRITTEN
    assert sim.cfg["src"] == "BUS" and sim.cfg["coun"] == 1 and sim.cfg["coun_auto"] is False
    assert not any(c.startswith("TRIG:DEL") for c in sim.history)
    assert sim.history.index("TRIG:SOUR BUS") < sim.history.index("TRAC:STAT ON")
    assert sim.history.index("TRAC:STAT ON") < next(i for i, c in enumerate(sim.history) if c.startswith("SENS:TRAC:TIME"))
    assert not rec.errors

    # Запись параметров запуска/строба в LEVEL не шлёт конфликтующие команды (-221)
    assert setp(drv, rec, "trig.delay", -5e-6) is PStatus.WRITTEN
    assert setp(drv, rec, "trig.holdoff", 10e-6) is PStatus.WRITTEN
    assert setp(drv, rec, "trace.offset", -10e-6) is PStatus.WRITTEN
    assert not rec.errors

    # poll() в LEVEL неблокирующий (INIT + *TRG + *OPC, без *OPC?), читает FETC1? перед TRAC:DATA?,
    # измеряет полку 10 мкс импульса (+20 dBm = -5 + 25, ровно 1× поправка)
    del sim.history[:]
    drv.poll()
    assert "*OPC?" not in sim.history
    assert "INIT" in sim.history and "*TRG" in sim.history and "*OPC" in sim.history
    assert sim.history.index("INIT") < sim.history.index("*TRG") < sim.history.index("*OPC")
    assert any(c.startswith("FETC1?") for c in sim.history)
    assert rec.values["meas.power"] == pytest.approx(20.0, abs=0.1)
    assert rec.values["meas.peak"] == pytest.approx(20.0, abs=0.1)
    assert max(rec.values["trace"].y) == pytest.approx(20.0, abs=0.1)
    assert not rec.errors

    # Выход из LEVEL в FREE: TRAC:STAT OFF обязательно до TRIG:SOUR IMM, аппаратное AVER восстанавливается
    del sim.history[:]
    assert setp(drv, rec, "trig.source", "IMM") is PStatus.WRITTEN
    assert sim.history.index("TRAC:STAT OFF") < sim.history.index("TRIG:SOUR IMM")
    assert sim.cfg["src"] == "IMM" and sim.cfg["trac"] is False and sim.cfg["coun_auto"] is True
    assert not rec.errors


def test_pyvisa_discard_input_skips_read_when_mav_zero():
    """discard_input() на USBTMC/GPIB проверяет бит MAV (0x10) перед read_raw(), чтобы не вызывать -420 Query UNTERMINATED."""
    from visalab.transport import PyVisaTransport

    class _FakeRes:
        def __init__(self, stbs):
            self.stbs = list(stbs)
            self.reads = 0
            self.timeout = 2000

        def read_stb(self):
            return self.stbs.pop(0) if self.stbs else 0

        def read_raw(self):
            self.reads += 1
            return b"stale\n"

    tr = PyVisaTransport("USB0::0x0957::0x2B18::MY00000001::INSTR")
    tr.supports_serial_poll = True
    # MAV = 0 -> read_raw() вообще не вызывается
    tr._res = _FakeRes([0x00])
    tr.discard_input()
    assert tr._res.reads == 0

    # MAV = 1 один раз, потом 0 -> ровно 1 чтение
    tr._res = _FakeRes([0x10, 0x00])
    tr.discard_input()
    assert tr._res.reads == 1


def test_trig_delay_preserved_in_imm_written_in_bus_and_clamped_in_average(pm):
    """trig.delay не затирается обратным чтением в IMM, пишется в BUS/HOLD и не шлёт минус в AVER."""
    drv, sim, rec = pm
    del sim.history[:]
    assert setp(drv, rec, "trig.delay", 25e-6) is PStatus.WRITTEN
    assert rec.values["trig.delay"] == pytest.approx(25e-6)
    assert not any(c.startswith("TRIG:DEL") for c in sim.history)
    assert not rec.errors

    assert setp(drv, rec, "trig.source", "BUS") is PStatus.WRITTEN
    assert sim.cfg["del"] == pytest.approx(25e-6)
    assert setp(drv, rec, "trig.delay", -10e-6) is PStatus.WRITTEN
    assert sim.cfg["del"] == pytest.approx(-10e-6)

    # Переход в EXT + AVERAGE с отрицательной задержкой не даёт -221 (ограничивается 0 на датчике)
    assert setp(drv, rec, "trig.source", "EXT") is PStatus.WRITTEN
    assert setp(drv, rec, "detector", "AVERAGE") is PStatus.WRITTEN
    assert sim.cfg["del"] == pytest.approx(0.0)
    assert setp(drv, rec, "trig.delay", -5e-6) is PStatus.COERCED
    assert sim.cfg["del"] == pytest.approx(0.0)
    assert not rec.errors


def test_trace_params_and_video_bw_safe_in_average_mode(pm):
    """BAND:VID, trace.time и trace.offset в DET:FUNC AVER не дают -221 и восстанавливаются при переходе в NORM."""
    drv, sim, rec = pm
    assert setp(drv, rec, "video_bw", "HIGH") is PStatus.WRITTEN
    assert sim.cfg["vid"] == "HIGH"

    # Переход в AVERAGE сам гасит BAND:VID OFF до DET:FUNC AVER
    assert setp(drv, rec, "detector", "AVERAGE") is PStatus.WRITTEN
    assert sim.cfg["det"] == "AVER" and sim.cfg["vid"] == "OFF"
    assert not rec.errors

    # Запись trace.time, trace.offset и video_bw в AVERAGE хранится в тени без -221
    assert setp(drv, rec, "trace.time", 250e-6) is PStatus.WRITTEN
    assert setp(drv, rec, "trace.offset", -20e-6) is PStatus.WRITTEN
    assert setp(drv, rec, "video_bw", "MED") is PStatus.WRITTEN
    assert not rec.errors

    # Возврат в NORMAL применяет сохранённые video_bw и параметры трассы
    assert setp(drv, rec, "detector", "NORMAL") is PStatus.WRITTEN
    assert sim.cfg["vid"] == "MED"
    assert sim.cfg["trac_time"] == pytest.approx(250e-6)
    assert not rec.errors


def test_level_x_alignment_with_trace_offset_and_delay(pm):
    """В LEVEL задержанный запуск (t_trig + delay) всегда стоит в x = 0 и не сдвигается на trace.offset."""
    drv, sim, rec = pm
    sim.set_signal(on_dbm=0.0, width=100e-6, period=1e-3, off_dbm=-60.0)
    for k, v in (("trig.level", -10.0), ("trace.offset", -100e-6), ("trig.delay", 0.0),
                 ("gate.start", 10e-6), ("gate.length", 50e-6), ("trig.source", "INT")):
        assert setp(drv, rec, k, v) is PStatus.WRITTEN
    drv.poll()
    tr = rec.values["trace"]
    # Фронт импульса должен пересекать -10 dBm около x = 0.0 (а не -100 µs!)
    cross_x = next(tr.x[i] for i in range(1, len(tr)) if tr.y[i - 1] < -10.0 <= tr.y[i])
    assert cross_x == pytest.approx(0.0, abs=2e-6)
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.05)

    # При trig.delay = +20 µs задержанный запуск стоит в x = 0, поэтому сам фронт стоит в x = -20 µs
    assert setp(drv, rec, "trig.delay", 20e-6) is PStatus.WRITTEN
    drv.poll()
    tr2 = rec.values["trace"]
    cross_x2 = next(tr2.x[i] for i in range(1, len(tr2)) if tr2.y[i - 1] < -10.0 <= tr2.y[i])
    assert cross_x2 == pytest.approx(-20e-6, abs=2e-6)
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.05)


def test_level_sw_avg_trace_aligns_random_bus_phases(make):
    """Программное усреднение трассы в LEVEL выравнивает асинхронные кадры по оси времени t, а не по сырому индексу."""
    sim = KeysightU2021XASim(bus_phase_s=150e-6)
    drv, sim, rec = make(KeysightU2021XA, KeysightU2021XASim, sim=sim)
    sim.set_signal(on_dbm=0.0, width=100e-6, period=1e-3, off_dbm=-60.0)   # 1 mW
    for k, v in (("trig.level", -10.0), ("gate.start", 10e-6), ("gate.length", 60e-6),
                 ("sw_avg.count", 2), ("sw_avg.reset_on_change", False), ("sw_avg.trace", True),
                 ("sw_avg.state", True), ("trig.source", "INT")):
        assert setp(drv, rec, k, v) is PStatus.WRITTEN
    drv.poll()

    # Второй кадр снят со сдвигом фазы 450 µs и мощностью 3 mW -> среднее по полке = 2 mW (+3.01 dBm)
    sim.bus_phase_s = 600e-6
    sim.set_signal(on_dbm=10.0 * math.log10(3.0), width=100e-6, period=1e-3, off_dbm=-60.0)
    drv.poll()
    tr = rec.values["trace"]
    mid_idx = min(range(len(tr)), key=lambda i: abs(tr.x[i] - 50e-6))
    pre_idx = min(range(len(tr)), key=lambda i: abs(tr.x[i] - (-50e-6)))
    assert tr.y[mid_idx] == pytest.approx(10.0 * math.log10(2.0), abs=0.1)
    assert tr.y[pre_idx] == pytest.approx(-60.0, abs=0.5)
    assert not rec.errors


def test_level_no_false_i0_with_gate_incomplete_gate_holdoff_and_miss_hold(make):
    """LEVEL: без ложного i=0 при активном стробе, отсев обрезанного строба, holdoff и удержание при пропусках."""
    sim = KeysightU2021XASim(bus_phase_s=50e-6)
    drv, sim, rec = make(KeysightU2021XA, KeysightU2021XASim, sim=sim)
    # Захват начинается в середине импульса (50 µs из 100 µs), период 2 мс > 1.25 мс -> реального фронта в окне нет
    sim.set_signal(on_dbm=0.0, width=100e-6, period=2e-3, off_dbm=-60.0)
    for k, v in (("trig.level", -10.0), ("gate.start", 20e-6), ("gate.length", 50e-6), ("trig.source", "INT")):
        assert setp(drv, rec, k, v) is PStatus.WRITTEN
    drv.poll()
    assert rec.values["meas.power"] is None

    # Фронт на t = 1210 µs (из 1250 µs), строб [10, 110] µs выходит за правый край -> обрывок не публикуется
    sim.bus_phase_s = 790e-6
    assert setp(drv, rec, "gate.start", 10e-6) is PStatus.WRITTEN
    assert setp(drv, rec, "gate.length", 100e-6) is PStatus.WRITTEN
    drv.poll()
    assert rec.values["meas.power"] is None and rec.values["trace"] is not None

    # Хороший кадр -> измерение 0 dBm; затем пропадает импульс (CW): 2 пропуска удерживают показание, 3-й сбрасывает
    sim.bus_phase_s = 200e-6
    sim.set_signal(on_dbm=0.0, width=200e-6, period=1e-3, off_dbm=-60.0)
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.05)

    sim.set_signal(on_dbm=0.0, width=None)
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.05)   # пропуск 1 — удержание
    drv.poll()
    assert rec.values["meas.power"] == pytest.approx(0.0, abs=0.05)   # пропуск 2 — удержание
    drv.poll()
    assert rec.values["meas.power"] is None                           # пропуск 3 — сигнал действительно пропал

    # Проверка holdoff и гистерезиса напрямую: два близких импульса (шаг 20 µs) при holdoff 50 µs дают 1 фронт
    drv._sw_trig_holdoff = 50e-6
    drv._sw_trig_level = -10.0
    drv._sw_trig_level_auto = False
    drv._sw_trig_slope = "POS"
    drv._sw_trig_delay = 0.0
    drv._sw_gate_start = 2e-6
    drv._sw_gate_length = 4e-6
    drv._user_gate_set = True
    drv._hw_trace_time = 100e-6
    # 101 точка -> шаг 1 µs; импульс 1 на [10..18] µs с +5 dBm, импульс 2 на [30..38] µs с -5 dBm
    y = [-60.0] * 101
    for i in range(10, 19):
        y[i] = 5.0
    for i in range(30, 39):
        y[i] = -5.0
    out, _ = drv._process_sw_level(y)
    assert out["meas.power"] == pytest.approx(5.0, abs=0.1)


def test_bus_trace_non_instant_opc_fast_poll_and_no_armed_flicker(make):
    """На реальном не-мгновенном BUS-захвате опрос *OPC идёт с шагом 50 мс без мерцания meas.armed."""
    sim = KeysightU2021XASim(bus_opc_polls=2)
    drv, sim, rec = make(KeysightU2021XA, KeysightU2021XASim, sim=sim)
    drv.set_read_pause(1.5)
    assert setp(drv, rec, "trace.state", True) is PStatus.WRITTEN

    armed_events = []
    drv.param_updated.connect(lambda k, v: armed_events.append(v) if k == "meas.armed" else None)

    # Тик 1: отправили INIT + *TRG + *OPC, прибор ещё считает -> быстрый интервал 50 мс
    drv.poll()
    assert drv._opc_pending is True
    assert drv._effective_poll_ms() == 50
    assert rec.values["trace"] is None

    # Тик 2: *OPC готов -> данные прочитаны, интервал вернулся к 1500 мс, meas.armed не мигал
    drv.poll()
    assert drv._opc_pending is False
    assert drv._effective_poll_ms() == 1500
    assert rec.values["trace"] is not None
    assert armed_events == []
    assert not rec.errors


def test_disconnect_restores_hw_from_bus_trace_and_reconnect_works(make):
    """Штатное отключение в LEVEL возвращает датчик из BUS в IMM и восстанавливает AVER, переподключение не виснет."""
    drv, sim, rec = make(KeysightU2021XA, KeysightU2021XASim)
    assert setp(drv, rec, "trig.source", "INT") is PStatus.WRITTEN
    assert sim.cfg["src"] == "BUS" and sim.cfg["trac"] is True and sim.cfg["coun_auto"] is False

    drv.close_connection()
    assert sim.cfg["src"] == "IMM" and sim.cfg["trac"] is False and sim.cfg["coun_auto"] is True

    drv.open_connection()
    assert rec.values["trig.source"] == "IMM" and sim.cfg["cont"] is True
    assert not rec.errors


def test_sw_avg_restores_hw_avg_and_prevents_double_averaging_and_overflow(pm):
    """SAVG сохраняет и восстанавливает аппаратное усреднение, блокирует двойное усреднение и защищён от OverflowError."""
    drv, sim, rec = pm
    assert setp(drv, rec, "avg.count", 16) is PStatus.WRITTEN
    assert sim.cfg["coun"] == 16 and sim.cfg["coun_auto"] is False

    assert setp(drv, rec, "sw_avg.state", True) is PStatus.WRITTEN
    assert sim.cfg["coun"] == 1 and rec.values["avg.count"] == 1

    # Попытка увеличить аппаратный avg.count при активном SAVG не включает двойное усреднение (COERCED -> 1)
    assert setp(drv, rec, "avg.count", 64) is PStatus.COERCED
    assert sim.cfg["coun"] == 1

    # Выключение SAVG восстанавливает сохранённое аппаратное значение (64)
    assert setp(drv, rec, "sw_avg.state", False) is PStatus.WRITTEN
    assert sim.cfg["coun"] == 64 and rec.values["avg.count"] == 64

    # Включение/выключение SAVG внутри LEVEL сохраняет консистентность avg.count и восстанавливает AVER на выходе
    assert setp(drv, rec, "trig.source", "INT") is PStatus.WRITTEN
    assert setp(drv, rec, "sw_avg.state", True) is PStatus.WRITTEN
    assert drv.read_param_raw(drv.params["avg.count"]) == 1
    assert setp(drv, rec, "sw_avg.state", False) is PStatus.WRITTEN
    assert sim.cfg["coun"] == 1 and rec.values["avg.count"] == 64
    assert setp(drv, rec, "trig.source", "IMM") is PStatus.WRITTEN
    assert sim.cfg["coun"] == 64 and not rec.errors

    # Аномальное число не вызывает OverflowError
    assert drv._dbm_to_mw(5000.0) is None
    assert drv._dbm_to_mw(-5000.0) is None


def test_connect_hardening_and_initial_int_with_sweep_feed(make):
    """Подключение сбрасывает FORM REAL / LIST:STAT / CALC:REL и без -221 принимает датчик, уже стоящий в INT."""
    sim = KeysightU2021XASim()
    sim.cfg["form"] = "REAL"
    sim.cfg["list_stat"] = True
    sim.calc_rel_stat[1] = True
    sim.cfg["src"] = "INT"
    sim.cfg["trac_time"] = 500e-6
    sim.feeds[1] = "POW:AVER ON SWEEP1"

    drv, sim, rec = make(KeysightU2021XA, KeysightU2021XASim, sim=sim)
    assert sim.cfg["form"] == "ASC"
    assert sim.cfg["list_stat"] is False
    assert sim.calc_rel_stat[1] is False
    assert rec.values["trig.source"] == "INT"
    assert rec.values["trace.time"] == pytest.approx(500e-6)
    assert sim.cfg["src"] == "BUS" and sim.cfg["trac"] is True
    assert not rec.errors


def test_offset_clamps_trig_level_sync_keeps_single_armed_and_no_redundant_scpi(pm):
    """Смена offset поджимает trig.level; sync_all не сбрасывает single-shot; правка delay в LEVEL не шлёт лишний SCPI."""
    drv, sim, rec = pm
    assert setp(drv, rec, "offset", 40.0) is PStatus.WRITTEN
    assert setp(drv, rec, "offset.state", True) is PStatus.WRITTEN
    assert setp(drv, rec, "trig.level", 35.0) is PStatus.WRITTEN
    assert setp(drv, rec, "offset.state", False) is PStatus.WRITTEN
    assert rec.values["trig.level"] == pytest.approx(20.0)

    # В LEVEL правка trig.delay не перепосылает TRIG:SOUR BUS / TRAC:STAT ON
    assert setp(drv, rec, "trig.source", "INT") is PStatus.WRITTEN
    del sim.history[:]
    assert setp(drv, rec, "trig.delay", 10e-6) is PStatus.WRITTEN
    assert "TRIG:SOUR BUS" not in sim.history and "TRAC:STAT ON" not in sim.history

    # sync_all в одиночном ожидании EXT не сбрасывает meas.armed
    assert setp(drv, rec, "trig.source", "EXT") is PStatus.WRITTEN
    drv.run_action("single")
    assert rec.values["meas.armed"] is True
    drv.sync_all()
    assert rec.values["meas.armed"] is True

    # after_resync(cleared=True) + after_poll_timeout() не шлёт двойной INIT
    del sim.history[:]
    drv.after_resync(cleared=True)
    drv.after_poll_timeout()
    assert sim.history.count("INIT") == 1
    assert not rec.errors


def test_zero_timeout_does_not_mask_error_or_rearm(pm, monkeypatch):
    """Если CAL:ZERO падает с TransportTimeout, finally не затирает ошибку и не шлёт INIT:CONT ON."""
    from visalab.transport import TransportTimeout

    drv, sim, rec = pm
    orig_query = drv.query

    def fail_opc(cmd):
        if cmd == "*OPC?":
            raise TransportTimeout("sim cal timeout")
        return orig_query(cmd)

    monkeypatch.setattr(drv, "query", fail_opc)
    del sim.history[:]
    with pytest.raises(TransportTimeout):
        drv.run_custom_action("zero", ())
    assert "INIT:CONT ON" not in sim.history
    assert drv.transport.timeout_ms == drv.TIMEOUT_MS
