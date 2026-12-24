"""Concurrent POS test scheduling.

ADB is a multiplexed client/server protocol.  A command is scoped to a
serial by ``adb -s`` and therefore several independent :class:`Device`
instances can be driven at the same time.  This module keeps the state that
must stay independent for each POS in one place so callers do not accidentally
share a report, command id, cancellation event, or manual answer queue.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from queue import Empty, Queue
from threading import Event

from .device import Device
from .flow import Flow, Report, Stopped
from src.utils.logger import logger


@dataclass
class BatchResult:
    """Results for one batch.

    ``reports`` contains completed flows, including reports with failed test
    items.  ``errors`` contains infrastructure errors that prevented a flow
    from producing a report.  A failure in one serial never removes another
    serial from either collection.
    """

    reports: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)


class BatchDeviceUI:
    """Flow UI adapter whose input and events are scoped to one serial."""

    def __init__(self, owner, serial):
        self.owner = owner
        self.serial = serial
        self.cancel = Event()
        self.clear = Event()
        self.answers = Queue()

    def progress(self, *args):
        if self.owner:
            self.owner.changed.emit(self.serial, *args)

    def identity(self, *args):
        if self.owner:
            self.owner.identified.emit(self.serial, *args)

    def pause(self, seconds):
        owner_cancel = getattr(self.owner, 'cancel', None)
        if self.cancel.wait(seconds) or (owner_cancel and owner_cancel.is_set()):
            raise Stopped('操作员已停止测试')

    def clear_grid(self):
        if self.clear.is_set():
            self.clear.clear()
            return True
        return False

    def answer(self, text, *, keep_alive=None):
        if self.owner:
            self.owner.question.emit(self.serial, text)
        ticks = 0
        while True:
            self.pause(0)
            try:
                return self.answers.get(timeout=.2)
            except Empty:
                ticks += 1
                if keep_alive and ticks % 300 == 0:
                    keep_alive()
                elif not keep_alive and ticks >= 600:
                    raise RuntimeError('等待工位确认超时')

    def confirm(self, text):
        if not self.answer(text):
            raise RuntimeError('人工检查未通过')

    def scan(self):
        return self.answer('')


class BatchTestRunner:
    """Run independent flows concurrently without requiring Qt.

    This class is also useful for a command-line or service front end.  The
    ``ui_factory`` and ``device_factory`` hooks make it straightforward to
    exercise the scheduler without real ADB devices.
    """

    def __init__(self, serials, station, config, ssid, password, store,
                 *, target=None, previous=None, max_workers=None,
                 device_factory=Device, flow_factory=Flow, ui_factory=BatchDeviceUI,
                 owner=None):
        serials = list(dict.fromkeys(str(serial) for serial in serials if str(serial)))
        if not serials:
            raise ValueError('批量测试至少需要一台 POS')
        self.serials = serials
        self.station, self.config = station, config
        self.ssid, self.password, self.store = ssid, password, store
        self.target, self.previous = target, previous
        self.max_workers = max_workers or len(serials)
        if self.max_workers < 1:
            raise ValueError('max_workers 必须大于 0')
        self.device_factory = device_factory
        self.flow_factory = flow_factory
        self.owner = owner
        self.uis = {serial: ui_factory(owner, serial) for serial in serials}
        self.cancel = Event()

    def cancel_one(self, serial):
        ui = self.uis.get(serial)
        if ui:
            ui.cancel.set()

    def answer(self, serial, value):
        ui = self.uis.get(serial)
        if not ui:
            raise KeyError(serial)
        ui.answers.put(value)

    def clear_grid(self, serial):
        ui = self.uis.get(serial)
        if not ui:
            raise KeyError(serial)
        ui.clear.set()

    def stop(self):
        self.cancel.set()
        for ui in self.uis.values():
            ui.cancel.set()

    def _run_one(self, serial):
        ui = self.uis[serial]
        report = Report(self.station, serial)
        flow = self.flow_factory(self.device_factory(serial), self.config, report, ui)
        result = flow.run(self.ssid, self.password, target=self.target,
                          previous=(self.previous or {}).get(serial))
        self.store.save(result)
        logger.info('POS 批量测试结果已保存 serial=%s sn=%s passed=%s',
                    serial, result.sn, result.passed)
        return result

    def run(self):
        result = BatchResult()
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(self.serials)),
                                thread_name_prefix='pos-batch') as pool:
            futures = {pool.submit(self._run_one, serial): serial for serial in self.serials}
            for future in as_completed(futures):
                serial = futures[future]
                try:
                    result.reports[serial] = future.result()
                except Exception as exc:
                    result.errors[serial] = str(exc) or '执行失败'
                    logger.error('POS 批量测试失败 serial=%s detail=%s', serial,
                                 result.errors[serial], exc_info=True)
        return result
