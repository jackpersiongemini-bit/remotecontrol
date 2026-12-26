# Remote — RF prototype

Небольшой независимый эксперимент для новой архитектуры. Старый проект находится в ветке `legacy`; этот каталог не импортирует его код.

## Запуск

Python 3.10+; команды из каталога, **содержащего** папку prototype:

```sh
python -m venv .venv-rf
source .venv-rf/bin/activate
python -m pip install -r prototype/requirements.txt

# Симуляция без PyVISA-подключений:
python -m prototype.gui --sim

# Реальные приборы (адреса можно ввести в окне):
python -m prototype.gui
# либо
python -m prototype.gui --generator "TCPIP0::HOST::INSTR" --meter "USB0::...::INSTR"
```

По умолчанию используется установленная VISA-библиотека. Если нужно, можно установить `pyvisa-py` и передать `--backend @py`; для USB этому backend также требуются соответствующие системные библиотеки. Адреса выше — примеры, не реальные адреса стенда. Для списка ресурсов:

```sh
python -c 'import pyvisa; print(pyvisa.ResourceManager().list_resources())'
```

Сначала проверяй на симуляции. Подключение не включает RF, не выполняет `*RST` и не меняет настройки генератора. Обычное отключение/закрытие приложения не меняет RF — для выключения есть отдельная кнопка **RF OFF**. При подключении ваттметр настраивается на скалярное измерение средней мощности в dBm: не сохраняет прежний режим триггера/трассировки. Калибровка и существующая поправка датчика не сбрасываются. Учитывай допустимый входной уровень датчика и параметры тракта до включения RF.

## Что доступно

- SMA100B: частота (Hz), уровень (dBm), RF ON/OFF, Pulse ON/OFF. Источник, длительность и период импульсов остаются такими, как настроены на самом генераторе. Других модуляций нет. Опция pulse modulation должна присутствовать у прибора. Readback подтверждает настройку, а не физическую стабилизацию сигнала.
- U2021XA: частота коррекции (50 MHz – 18 GHz), средняя мощность (dBm), остановка текущего измерения, свежее измерение, непрерывный программный опрос.
- Qt-окно: два независимых подключения, числовые поля, кнопки, опциональное следование частоты ваттметра за генератором, график средней мощности через NumPy и PyQtGraph. **Follow generator frequency** действует при записи частоты генератора из этого окна, когда датчик подключён. Не является постоянным слежением за ручными изменениями на передней панели.
- Координатор: параллельные Python-корутины, резервирование конкретных приборов, отмена сценариев, приоритетный RF OFF. Для других модулей есть простой реестр объектов без аппаратных требований.

## Структура

| Файл | Ответственность |
|---|---|
| `visa.py` | Синхронный транспорт VISA |
| `sma100b.py`, `u2021xa.py` | SCPI конкретных моделей; нет знаний о GUI и скриптах |
| `worker.py` | Одна очередь и один поток I/O на инструмент |
| `instruments.py` | Абстрактные SignalGenerator и PowerMeter; публичный API в Hz, dBm |
| `coordinator.py` | Реестр, запуск/остановка корутин, арбитраж |
| `scripts.py` | Обычные пользовательские async-функции |
| `gui.py` | PyQt6 + qasync, GUI работает только с абстрактными инструментами и координатором |
| `simulate.py`, `example.py` | Симуляция, пример без GUI |
| `test_prototype.py` | Тесты очереди, арбитража и команд драйверов |

## Свой сценарий

Координатор принимает обычную асинхронную функцию. При запуске перечисляем используемые инструменты. Фоновый опрос ваттметра тогда приостанавливается, а другие приборы остаются доступны. Можно вызывать методы инструмента отдельно вне сценария.

```python
import asyncio

from prototype.coordinator import Coordinator
from prototype.instruments import SignalGenerator, PowerMeter
from prototype.simulate import SimBench, SimGenerator, SimPowerMeter

async def sweep(c):
    gen, meter = c.get("generator"), c.get("meter")
    results = []
    for requested in (1e9, 2e9, 3e9):
        meter.validate_frequency(requested)
        await meter.abort()
        actual = await gen.set_frequency(requested)
        await meter.set_frequency(actual)
        await asyncio.sleep(0.1)  # выбрать время установления своего тракта
        reading = await meter.measure()
        results.append((reading.frequency_hz, reading.power_dbm))
    return results

async def main():
    c = Coordinator()
    bench = SimBench()
    gen = c.register("generator", SignalGenerator(SimGenerator(bench)))
    meter = c.register("meter", PowerMeter(SimPowerMeter(bench)))
    try:
        await asyncio.gather(gen.connect(), meter.connect())
        await gen.set_power(-20)
        await gen.set_rf(True)  # только симуляция
        print(await c.run(sweep, devices=("generator", "meter")))
        await c.emergency_rf_off()
    finally:
        await c.close()

asyncio.run(main())
```

В реальном сценарии вместо SimGenerator и SimPowerMeter передавать SMA100B и U2021XA с VISA-адресами. Пример не предназначен для автоматического включения реального RF.

`c.start(script, devices=...)` создаёт asyncio.Task; `task.cancel()` запрашивает отмену. Все операции с прибором должны выполняться через его публичный интерфейс. Не создавай фоновые задачи внутри скрипта, которые живут дольше самого скрипта: резервирование ограничено временем его выполнения.

Сеттеры по умолчанию ждут подтверждения и возвращают фактическое значение. Если обратное чтение не нужно, можно передать `verify=False`: это только завершение отправки команды, не подтверждение её физического выполнения.

`meter.measure()` возвращает новый PowerReading (частота поправки, мощность, timestamp, номер показания); `meter.latest` — только кэш, для интерфейса. Непрерывность достигается последовательными вызовами READ1?, а не INIT:CONT ON / FETCh?. Такой режим выбран для простоты различения новых и старых данных. При измерении с импульсной модуляцией это **средняя**, а не пиковая мощность.

`c.emergency_rf_off()` отменяет сценарии, владеющие генератором, убирает ожидающие команды и проверяет RF OFF обратным чтением. Уже выполняющийся VISA-запрос не прерывается посередине: OFF ждёт освобождения его потока. Это программный приоритет, не гарантированное мгновенное аппаратное аварийное отключение. Если подтверждение не удалось, состояние RF неизвестно.

## Проверка

```sh
python -m unittest -v prototype.test_prototype
python -m prototype.example
```

Эти команды работают без PyQt6 и PyVISA. Симулятор условный, не отражает динамику реальных приборов. У первой версии нет автоматического переподключения, калибровки, хранения данных и редактора скриптов. Скрипты запускаются как Python-файлы. GUI и приборы нужно проверить на стенде.

## Руководства SCPI

- R&S SMA100B User Manual 1178.3834.02: https://scdn.rohde-schwarz.com/ur/pws/dl_downloads/pdm/cl_manuals/user_manual/1178_3834_01/SMA100B_UserManual_en_12.pdf
- Keysight U2020 X-Series Programming Guide: https://www.keysight.com.cn/cn/zh/assets/9018-06011/programming-guides/9018-06011.pdf
- Прежний драйвер U2021XA в `legacy:visalab/drivers/keysight_u2021xa.py` использован только как дополнительная проверка команд, не как зависимость.

READ1? выполняет новое скалярное измерение с INIT:CONT OFF; триггер настроен на IMM. На реальном приборе следует проверить набор команд подготовки, время чтения при выбранных усреднениях и поддержку pulse modulation в SMA100B.
