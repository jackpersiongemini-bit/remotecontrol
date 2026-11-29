"""Стандартные профили классов приборов.

Это и есть внешний интерфейс фонового слоя. GUI и сценарии пишутся только
против этих ключей, поэтому любой прибор класса взаимозаменяем.

Соглашения
----------
* Единицы - СИ без префиксов: Hz, V, A, W, s, dBm, dB, %, deg, rad. Префиксы (k, M, G)
  только в отображении.
* Логические значения - bool (True/False), а не "ON"/"1".
* ENUM - стандартные токены, перечисленные здесь. Перевод в токены прибора делает
  драйвер (``Param.enum_map``).
* Канальные ключи ``ch{n}.*`` нумеруются с 1.
* Что не входит в профиль - расширение производителя ``x.*``.

* Трассы - ``visalab.core.trace.Trace`` (ось X, ось Y, единицы, метаданные), ключ вида Kind.TRACE.
"""
from __future__ import annotations

from .core.params import Kind
from .core.profile import ActionSlot, Profile, Slot

__all__ = ["POWER_SUPPLY", "FUNCTION_GENERATOR", "SIGNAL_GENERATOR", "POWER_METER", "SPECTRUM_ANALYZER", "NETWORK_ANALYZER", "PROFILES"]

F, I, B, E, S, T = Kind.FLOAT, Kind.INT, Kind.BOOL, Kind.ENUM, Kind.STR, Kind.TRACE
SOURCES = ("INT", "EXT")
TRIG_SOURCES = ("INT", "EXT", "MAN")

# ---------------------------------------------------------------- источник питания
POWER_SUPPLY = Profile(
    "power_supply", "Источник питания",
    slots=(
        Slot("ch{n}.output", B, required=True, doc="выход канала"),
        Slot("ch{n}.voltage", F, "V", required=True, doc="уставка напряжения"),
        Slot("ch{n}.current", F, "A", required=True, doc="уставка (ограничение) тока"),
        Slot("ch{n}.meas_v", F, "V", required=True, readonly=True, doc="измеренное напряжение"),
        Slot("ch{n}.meas_i", F, "A", required=True, readonly=True, doc="измеренный ток"),
        Slot("ch{n}.meas_p", F, "W", readonly=True, doc="измеренная мощность"),
        Slot("ch{n}.mode", E, readonly=True, choices=("CV", "CC", "OFF"), doc="режим стабилизации"),
        Slot("ch{n}.ovp_state", B, doc="защита от перенапряжения включена"),
        Slot("ch{n}.ovp_level", F, "V", doc="порог OVP"),
        Slot("ch{n}.ovp_tripped", B, readonly=True, doc="OVP сработала"),
        Slot("ch{n}.vlimit", F, "V", doc="программный предел уставки напряжения"),
        Slot("output_all", B, doc="все выходы разом"),
        Slot("combine", E, choices=("NONE", "SER", "PAR", "TRAC"),
             doc="объединение CH1+CH2: раздельно / последовательно / параллельно / слежение"),
    ),
    actions=(
        ActionSlot("all_off", required=True, doc="выключить все выходы"),
        ActionSlot("reset", doc="*RST"),
        ActionSlot("clear_ovp", doc="снять срабатывание OVP (аргументы: номера каналов)"),
    ),
)

# ------------------------------------------------------- функциональный генератор
FUNCTION_GENERATOR = Profile(
    "function_generator", "Генератор сигналов (НЧ, функциональный)",
    slots=(
        Slot("ch{n}.output", B, required=True),
        Slot("ch{n}.wave", E, required=True,
             choices=("SINE", "SQUARE", "RAMP", "PULSE", "NOISE", "ARB", "DC")),
        Slot("ch{n}.frequency", F, "Hz", required=True),
        Slot("ch{n}.period", F, "s", doc="период = 1/частота"),
        Slot("ch{n}.amplitude", F, "Vpp", required=True),
        Slot("ch{n}.offset", F, "V", required=True),
        Slot("ch{n}.high", F, "V"),
        Slot("ch{n}.low", F, "V"),
        Slot("ch{n}.phase", F, "deg"),
        Slot("ch{n}.duty", F, "%"),
        Slot("ch{n}.symmetry", F, "%"),
        Slot("ch{n}.width", F, "s"),
        Slot("ch{n}.delay", F, "s", doc="задержка импульса"),
        Slot("ch{n}.load", E, choices=("50", "HIZ"), doc="нагрузка, на которую пересчитывается амплитуда"),
        Slot("ch{n}.polarity", E, choices=("NORM", "INV")),
        Slot("ch{n}.sync", B, doc="синхровыход"),
        Slot("ch{n}.mod_state", B),
        Slot("ch{n}.mod_type", E, choices=("AM", "FM", "PM", "FSK", "ASK", "PSK", "DSBAM", "PWM")),
        Slot("ch{n}.mod_source", E, choices=SOURCES),
        Slot("ch{n}.mod_shape", E, choices=("SINE", "SQUARE", "TRIANGLE", "UPRAMP", "DNRAMP", "NOISE", "ARB")),
        Slot("ch{n}.mod_freq", F, "Hz"),
        Slot("ch{n}.mod_depth", F, "%"),
        Slot("ch{n}.mod_dev", F, "", doc="девиация: Hz для FM, deg для PM"),
        Slot("ch{n}.sweep_state", B),
        Slot("ch{n}.sweep_time", F, "s"),
        Slot("ch{n}.sweep_start", F, "Hz"),
        Slot("ch{n}.sweep_stop", F, "Hz"),
        Slot("ch{n}.sweep_mode", E, choices=("LINE", "LOG")),
        Slot("ch{n}.sweep_dir", E, choices=("UP", "DOWN")),
        Slot("ch{n}.sweep_trig", E, choices=TRIG_SOURCES),
        Slot("ch{n}.burst_state", B),
        Slot("ch{n}.burst_mode", E, choices=("NCYC", "GATE")),
        Slot("ch{n}.burst_period", F, "s"),
        Slot("ch{n}.burst_cycles", S, doc="число циклов или INF"),
        Slot("ch{n}.burst_trig", E, choices=TRIG_SOURCES),
        Slot("ch{n}.burst_delay", F, "s"),
    ),
    actions=(
        ActionSlot("all_off", required=True),
        ActionSlot("reset"),
        ActionSlot("trigger_{n}", doc="ручной триггер свипа/пакета канала"),
        ActionSlot("align_phase", doc="выровнять фазы каналов"),
    ),
)

# ------------------------------------------------------------- СВЧ-генератор
SIGNAL_GENERATOR = Profile(
    "signal_generator", "Генератор СВЧ (CW + аналоговая модуляция)",
    slots=(
        Slot("rf.output", B, required=True, doc="выход ВЧ"),
        Slot("rf.frequency", F, "Hz", required=True, doc="частота CW"),
        Slot("rf.power", F, "dBm", required=True, doc="уровень"),
        Slot("power.offset", F, "dB", doc="поправка мощности тракта источника (CAL(f) − GAIN)"),
        Slot("power.offset_state", B, doc="калибровка мощности источника включена"),
        Slot("rf.alc", B, doc="АРУ мощности (ALC)"),
        Slot("mod.output", B, doc="общий выключатель модуляции"),
        Slot("am.state", B), Slot("am.depth", F, "%"), Slot("am.source", E, choices=SOURCES),
        Slot("am.freq", F, "Hz", doc="частота внутреннего модулирующего сигнала"),
        Slot("fm.state", B), Slot("fm.deviation", F, "Hz"), Slot("fm.source", E, choices=SOURCES),
        Slot("fm.freq", F, "Hz"),
        Slot("pm.state", B), Slot("pm.deviation", F, "rad"), Slot("pm.source", E, choices=SOURCES),
        Slot("pm.freq", F, "Hz"),
        Slot("pulse.state", B), Slot("pulse.source", E, choices=SOURCES),
        Slot("pulse.period", F, "s"), Slot("pulse.width", F, "s"),
        Slot("ref.source", E, readonly=None, choices=SOURCES, doc="опорный генератор 10 МГц"),
    ),
    actions=(
        ActionSlot("all_off", required=True, doc="выключить ВЧ-выход"),
        ActionSlot("reset"),
    ),
)

# ------------------------------------------------------------------ ваттметр
POWER_METER = Profile(
    "power_meter", "Измеритель мощности (ваттметр / датчик)",
    doc="""Результаты всегда в dBm (отношение пик/среднее - в dB), независимо от настроек прибора.

    Цикл измерения:
    * trig.source = IMM и meas.continuous = True - свободный счёт, результат обновляется при опросе;
    * любой другой источник запуска (INT - по уровню сигнала, EXT, BUS) - драйвер взводит
      однократное измерение, ждёт его завершения без блокирующих запросов (meas.armed = True),
      публикует результат и, если meas.continuous, взводит снова;
    * действие single - одно измерение по текущему запуску, abort - отменить ожидание.
    """,
    slots=(
        Slot("meas.power", F, "dBm", required=True, readonly=True,
             doc="основной результат: средняя мощность (в стробе, если detector = NORMAL)"),
        Slot("meas.peak", F, "dBm", readonly=True, doc="пиковая мощность в стробе"),
        Slot("meas.ptav", F, "dB", readonly=True, doc="пик/среднее в стробе"),
        Slot("meas.continuous", B, required=True, doc="повторять измерения автоматически"),
        Slot("meas.armed", B, readonly=True, doc="измерение взведено, ждём запуск"),
        Slot("freq", F, "Hz", required=True, doc="частота сигнала для поправки датчика"),
        Slot("avg.state", B, doc="усреднение включено"),
        Slot("avg.count", I, doc="число усреднений"),
        Slot("avg.auto", B, doc="число усреднений выбирается прибором"),
        Slot("sw_avg.state", B, doc="программное скользящее усреднение (аппаратное = 1)"),
        Slot("sw_avg.count", I, doc="размер скользящего окна программного усреднения N"),
        Slot("sw_avg.reset_on_change", B, doc="сбрасывать окно программного усреднения при смене частоты/режима"),
        Slot("sw_avg.trace", B, doc="усреднять временную трассу поточечно в скользящем окне"),
        Slot("offset", F, "dB", doc="поправка (аттенюатор/ответвитель) в dB"),
        Slot("offset.state", B),
        Slot("detector", E, choices=("AVERAGE", "NORMAL"),
             doc="AVERAGE - только средняя мощность; NORMAL - пик/среднее, строб, запуск"),
        Slot("video_bw", E, choices=("OFF", "LOW", "MED", "HIGH")),
        Slot("trig.source", E, choices=("IMM", "INT", "EXT", "BUS", "HOLD"),
             doc="IMM - свободный счёт, INT - по уровню входного сигнала"),
        Slot("trig.level", F, "dBm"),
        Slot("trig.level_auto", B),
        Slot("trig.slope", E, choices=("POS", "NEG")),
        Slot("trig.delay", F, "s"),
        Slot("trig.holdoff", F, "s"),
        Slot("gate.start", F, "s", doc="начало строба от момента запуска"),
        Slot("gate.length", F, "s", doc="длительность строба"),
        Slot("trace", T, "dBm", readonly=True,
             doc="мощность во времени (x - с от задержанного запуска), после каждого измерения при trace.state"),
        Slot("trace.state", B, doc="режим временной области: снимать трассу (нужен detector = NORMAL)"),
        Slot("trace.time", F, "s", doc="длительность трассы"),
        Slot("trace.offset", F, "s", doc="начало трассы от задержанного запуска"),
    ),
    actions=(
        ActionSlot("zero", required=True, doc="обнуление датчика (вход без сигнала!)"),
        ActionSlot("calibrate", doc="внутренняя калибровка"),
        ActionSlot("single", doc="одно измерение по текущему источнику запуска"),
        ActionSlot("abort", doc="отменить ожидание запуска"),
        ActionSlot("restart", doc="прервать текущее измерение (ABOR) и перезапустить при CONT"),
        ActionSlot("trigger", doc="программный запуск (trig.source = BUS)"),
        ActionSlot("sw_avg_reset", doc="сбросить накопленное окно программного усреднения"),
        ActionSlot("reset"),
    ),
)

# ---------------------------------------------------------- анализатор спектра
SPECTRUM_ANALYZER = Profile(
    "spectrum_analyzer", "Анализатор спектра",
    doc="""Трасса ``trace`` - Trace(x в Hz, y в dBm), публикуется после КАЖДОЙ завершённой развёртки
    (драйвер не читает недорисованную трассу). meas.continuous - развёртки подряд,
    действие single - одна развёртка. Маркер перечитывается вместе с трассой.
    Нулевая полоса (freq.span == 0): x трассы - время в s от 0 до sweep.time, y - как обычно.""",
    slots=(
        Slot("trace", T, "dBm", required=True, readonly=True, doc="последняя завершённая развёртка"),
        Slot("meas.continuous", B, required=True),
        Slot("meas.armed", B, readonly=True, doc="развёртка идёт, ждём окончания"),
        Slot("freq.center", F, "Hz", required=True),
        Slot("freq.span", F, "Hz", required=True),
        Slot("freq.start", F, "Hz"),
        Slot("freq.stop", F, "Hz"),
        Slot("bw.res", F, "Hz", required=True, doc="RBW"),
        Slot("bw.res_auto", B),
        Slot("bw.video", F, "Hz", doc="VBW"),
        Slot("bw.video_auto", B),
        Slot("ref_level", F, "dBm", required=True),
        Slot("scale_div", F, "dB", doc="дБ на деление"),
        Slot("atten", F, "dB", doc="входной аттенюатор"),
        Slot("atten_auto", B),
        Slot("sweep.time", F, "s"),
        Slot("sweep.time_auto", B),
        Slot("sweep.points", I),
        Slot("detector", E, choices=("NORMAL", "PEAK", "NEG_PEAK", "SAMPLE", "AVERAGE", "RMS", "QPEAK")),
        Slot("avg.state", B),
        Slot("avg.count", I),
        Slot("ref.source", E, readonly=None, choices=("INT", "EXT")),
        Slot("ref_offset", F, "dB", doc="смещение опорного уровня (внешний усилитель / аттенюатор)"),
        Slot("preamp", B, doc="внутренний предусилитель"),
        Slot("input.coupling", E, choices=("AC", "DC")),
        Slot("sweep.type", E, choices=("AUTO", "SWEPT", "FFT")),
        Slot("trace.mode", E, choices=("WRITE", "MAXHOLD", "MINHOLD", "VIEW", "BLANK"),
             doc="режим трассы 1; MAXHOLD / MINHOLD копят экстремум за развёртки"),
        Slot("trig.source", E, choices=("FREE", "VIDEO", "EXT", "LINE"), doc="запуск развёртки"),
        Slot("trig.level", F, "dBm", doc="уровень видеозапуска"),
        Slot("trig.slope", E, choices=("POS", "NEG")),
        Slot("trig.delay", F, "s", doc="задержка запуска (отрицательная - предзапуск)"),
        Slot("trig.delay_state", B),
        Slot("marker.state", B),
        Slot("marker.freq", F, "Hz"),
        Slot("marker.level", F, "dBm", readonly=True),
    ),
    actions=(
        ActionSlot("single", doc="одна развёртка"),
        ActionSlot("abort", doc="прервать развёртку"),
        ActionSlot("restart", doc="прервать текущую развёртку (ABOR) и перезапустить при CONT"),
        ActionSlot("marker_peak", doc="маркер на максимум"),
        ActionSlot("reset"),
        ActionSlot("state_list", doc="имена состояний в памяти прибора -> action_done('state_list', [имя, ...])"),
        ActionSlot("state_save", doc="сохранить текущее состояние в памяти прибора: аргумент - имя"),
        ActionSlot("state_recall", doc="вызвать состояние из памяти прибора: аргумент - имя"),
        ActionSlot("state_delete", doc="удалить состояние из памяти прибора: аргумент - имя"),
    ),
)

# ------------------------------------------------------------------------ ВАЦ
_VNA_MAX_PORTS = 4
_VNA_SPARAMS = tuple(f"S{r}{c}" for r in range(1, _VNA_MAX_PORTS + 1) for c in range(1, _VNA_MAX_PORTS + 1))

NETWORK_ANALYZER = Profile(
    "network_analyzer", "Векторный анализатор цепей",
    doc="""Только сырые комплексные данные S-параметров (``SDATA``: Re в ``Trace.y``, Im в ``Trace.im``)
    и точная ось X стимула (``SENS:X?``: Hz / dBm / s), без чтения и настройки дисплея анализатора
    (шкал, маркеров, форматов и экранной математики). Поддерживаются 2- и 4-портовые ВАЦ (``S11..S44``).

    Управление составом читаемых параметров:
    * ``ports`` — число физических портов подключённого ВАЦ (2 или 4);
    * ``s{r}{c}.enabled`` (``s11.enabled``..``s44.enabled``) — включить измерение и чтение параметра;
    * ``s.active`` — список включённых S-параметров через запятую (например ``"S11,S41"``);
    * ``s{r}{c}.trace`` — комплексная трасса параметра после завершённой развёртки (``None``, если выключен);
    * ``trace`` — первая активная комплексная трасса (для совместимости с общими потребителями);
    * ``meas.count`` — число прочитанных в последней развёртке S-параметров (публикуется последним).
    """,
    slots=(
        Slot("ports", I, readonly=True, required=True, doc="число физических портов ВАЦ (2 или 4)"),
        Slot("channels.list", S, readonly=True, doc="существующие каналы прибора через запятую (напр. '1,2')"),
        Slot("traces.catalog", S, readonly=True,
             doc="реальные измерения/трассы в состоянии прибора (JSON: [{ch, name, sparam}, ...])"),
        Slot("s.active", S, required=True, doc="активные S-параметры канала stim.channel через запятую (напр. 'S11,S41')"),
        Slot("s.all_active", S, doc="активные пары канал:S-параметр по всем каналам (напр. '1:S11,1:S41,2:S21')"),
        *(Slot(f"{sp.lower()}.enabled", B, doc=f"измерять и читать {sp}") for sp in _VNA_SPARAMS),
        *(Slot(f"{sp.lower()}.trace", T, "", readonly=True, doc=f"комплексная трасса {sp} (Re в y, Im в im)")
          for sp in _VNA_SPARAMS),
        Slot("trace", T, "", readonly=True, required=True, doc="первая активная комплексная трасса"),
        Slot("meas.count", I, readonly=True, doc="сколько S-параметров прочитано в последней развёртке"),
        Slot("meas.continuous", B, required=True, doc="непрерывные развёртки"),
        Slot("meas.armed", B, readonly=True, doc="развёртка идёт или ждёт триггер"),
        Slot("stim.channel", I, doc="активный канал стимула, мощности, калибровки и читаемых S-параметров"),
        Slot("freq.start", F, "Hz", required=True),
        Slot("freq.stop", F, "Hz", required=True),
        Slot("freq.center", F, "Hz"),
        Slot("freq.span", F, "Hz"),
        Slot("sweep.points", I, required=True),
        Slot("sweep.time", F, "s"),
        Slot("sweep.time_auto", B),
        Slot("sweep.type", E, choices=("LIN", "LOG", "POWER", "CW", "SEGMENT"),
             doc="LIN/LOG/SEGMENT - ось X в Hz; POWER - в dBm; CW - время развёртки в s"),
        Slot("freq.cw", F, "Hz", doc="частота в режиме CW"),
        Slot("bw.if", F, "Hz", required=True, doc="полоса ПЧ"),
        Slot("source.power", F, "dBm", required=True, doc="мощность источника (порт 1 или активный gen.port в CW)"),
        Slot("source.power_coupled", B, doc="связать мощность всех портов канала (SOUR:POW:COUP)"),
        *(Slot(f"source.power_p{p}", F, "dBm", doc=f"мощность источника порта {p} (без поправки power.offset)")
          for p in range(1, _VNA_MAX_PORTS + 1)),
        Slot("power.start", F, "dBm", doc="начальная мощность в режиме развёртки по мощности (POWER sweep)"),
        Slot("power.stop", F, "dBm", doc="конечная мощность в режиме развёртки по мощности (POWER sweep)"),
        Slot("power.offset", F, "dB", doc="поправка мощности тракта источника (CAL(f) − GAIN)"),
        Slot("power.offset_state", B, doc="калибровка мощности источника включена"),
        Slot("rf.output", B, doc="мощность источника включена (OUTP)"),
        Slot("gen.state", B, doc="режим CW-генератора: канал stim.channel в CW, остальные в HOLD"),
        Slot("gen.port", I, doc="выходной порт в режиме CW-генератора (1..ports)"),
        Slot("gen.channel", I, readonly=True, doc="канал режима генератора (None - выключен)"),
        Slot("avg.state", B, doc="усреднение включено"),
        Slot("avg.count", I, doc="число усреднений"),
        Slot("trig.source", E, choices=("IMM", "EXT", "MAN"),
             doc="запуск: внутренний / внешний вход / ручной (trigger)"),
        Slot("trig.scope", E, choices=("ALL", "CURRENT"),
             doc="триггер запускает все каналы по очереди или текущий"),
        Slot("trig.mode", E, choices=("CHANNEL", "SWEEP", "POINT", "TRACE"),
             doc="что делает один триггер в канале stim.channel: весь канал / развёртку / точку / трассу"),
        Slot("trig.slope", E, choices=("POS", "NEG"), doc="фронт внешнего запуска"),
        Slot("trig.type", E, choices=("EDGE", "LEVEL"), doc="внешний запуск по фронту или по уровню"),
        Slot("trig.delay", F, "s", doc="задержка после внешнего запуска"),
        Slot("cal.state", B, readonly=None, doc="коррекция (калибровка) канала включена (SENS:CORR:STAT)"),
        Slot("cal.set", S, doc="cal set канала stim.channel (пусто - нет); запись применяет cal set к каналу"),
        Slot("cal.stim", B, doc="применять cal set вместе с его стимулом (частоты, точки, полоса, мощность)"),
        Slot("cal.interp", B, doc="интерполяция калибровки при стимуле, отличном от cal set"),
        Slot("cal.busy", B, readonly=True, doc="калибровка: идёт измерение стандарта (cal_measure)"),
        Slot("state.dir", S, doc="папка состояний на диске анализатора (MMEM:CDIR); state_list читает её"),
    ),
    actions=(
        ActionSlot("single", doc="одна развёртка (с учётом avg.count при включённом усреднении)"),
        ActionSlot("abort", doc="остановить развёртку (HOLD)"),
        ActionSlot("trigger", doc="ручной запуск (trig.source = MAN)"),
        ActionSlot("chan_list", doc="список существующих каналов прибора -> action_done('chan_list', [1, 2, ...])"),
        ActionSlot("chan_create", doc="создать новый канал на приборе (аргумент - номер или авто) -> [1, 2, ...]"),
        ActionSlot("chan_delete", doc="удалить канал с прибора (аргумент - номер; последний не удаляется) -> [1, ...]"),
        ActionSlot("trace_create", doc="создать трассу на приборе (channel, sparam) -> каталог трасс"),
        ActionSlot("trace_modify", doc="изменить S-параметр трассы на приборе (channel, name, sparam) -> каталог трасс"),
        ActionSlot("trace_move", doc="перенести трассу в другой канал прибора (old_channel, name, new_channel) -> каталог трасс"),
        ActionSlot("trace_delete", doc="удалить трассу с прибора (channel, name) -> каталог трасс"),
        ActionSlot("sparam_set", doc="задать активные S-параметры (аргументы: 'S11', 'S41', ...) -> [имена]"),
        ActionSlot("sparam_all", doc="включить все S-параметры по числу портов прибора -> [имена]"),
        ActionSlot("sparam_none", doc="выключить чтение всех S-параметров -> []"),
        ActionSlot("snp_read", doc="аргумент - порты (по умолчанию все, напр. '1,2,3,4'): "
                                   "S-параметры канала stim.channel -> {'S11': Trace(комплексная), ...}"),
        ActionSlot("state_list", doc="имена состояний в памяти прибора -> action_done('state_list', [имя, ...])"),
        ActionSlot("state_dirs", doc="-> action_done('state_dirs', (текущая папка, [подпапки]))"),
        ActionSlot("state_save", doc="сохранить состояние в памяти прибора: аргумент - имя"),
        ActionSlot("state_recall", doc="вызвать состояние из памяти прибора: аргумент - имя"),
        ActionSlot("state_delete", doc="удалить состояние из памяти прибора: аргумент - имя"),
        ActionSlot("cal_list", doc="имена cal set'ов в памяти прибора -> action_done('cal_list', [имя, ...])"),
        ActionSlot("cal_delete", doc="удалить cal set из памяти прибора: аргумент - имя -> новый список"),
        ActionSlot("cal_conns", doc="разъёмы для калибровки -> action_done('cal_conns', [имя, ...])"),
        ActionSlot("cal_kits", doc="аргумент - разъём -> action_done('cal_kits', [набор, ...]), идеальные первыми"),
        ActionSlot("cal_start", doc="аргументы (разъём 1, набор 1, ..., разъём N, набор N; пусто - порт не нужен): "
                                    "guided-калибровка канала stim.channel -> (шаги, измеренные)"),
        ActionSlot("cal_start_thru", doc="аргумент - S-параметр передачи (напр. 'S41', 'S21'; по умолчанию первый "
                                         "активный): калибровка по перемычке (response THRU) -> (шаги, измеренные)"),
        ActionSlot("cal_measure", doc="аргумент - номер шага: измерить стандарт (cal.busy до конца)"),
        ActionSlot("cal_status", doc="-> action_done('cal_status', ([описание шага, ...], [измеренные шаги]))"),
        ActionSlot("cal_save", doc="аргумент - имя: сохранить калибровку в cal set и применить -> список cal set"),
        ActionSlot("cal_abort", doc="прервать калибровку (развёртки продолжаются)"),
        ActionSlot("reset", doc="сброс *RST"),
    ),
)

PROFILES = {p.name: p for p in (POWER_SUPPLY, FUNCTION_GENERATOR, SIGNAL_GENERATOR, POWER_METER,
                                SPECTRUM_ANALYZER, NETWORK_ANALYZER)}
