from queue import Queue, Empty
from threading import Event

from PyQt5.QtCore import QThread, pyqtSignal

from ..core.device import Device
from ..core.flow import DeviceChanged, Flow, Report, Stopped
from ..core.batch import BatchTestRunner
from ..core.operations import print_and_record, submit_mes
from ..utils.mes import MesError
from src.utils.logger import logger


class Job(QThread):
    """Keep both USB and HTTP calls off the GUI thread."""
    def __init__(self, work):
        super().__init__()
        self.work = work
        self.result = None
        self.error = ''
        self.device_changed = False

    def run(self):
        try:
            logger.debug('POS 后台任务开始 type=%s', type(self).__name__)
            self.result = self.work()
        except MesError as exc:
            logger.error('POS 凯木金 MES 上报失败 · %s', exc)
            self.error = '请查看工位日志'
        except Exception as exc:
            self.device_changed = isinstance(exc, DeviceChanged)
            self.error = str(exc) or '执行失败'
            logger.error('POS 后台任务失败 type=%s detail=%s', type(self).__name__, self.error,
                         exc_info=True)
        finally:
            logger.debug('POS 后台任务结束 type=%s', type(self).__name__)
            self.work = None


class TestJob(Job):
    changed = pyqtSignal(str, str, str)
    identified = pyqtSignal(str, str)
    question = pyqtSignal(str)

    def __init__(self, serial, station, config, ssid, password, store, *, target=None, previous=None):
        super().__init__(self.execute)
        self.report = Report(station, serial)
        self.config, self.ssid, self.password = config, ssid, password
        self.store = store
        self.target, self.previous = target, previous
        self.cancel = Event()
        self.clear = Event()
        self.answers = Queue()

    def execute(self):
        flow = Flow(Device(self.report.serial), self.config, self.report, self)
        report = flow.run(self.ssid, self.password, target=self.target, previous=self.previous)
        self.store.save(report)
        logger.info('POS 测试结果已保存 serial=%s sn=%s passed=%s', report.serial, report.sn, report.passed)
        return report

    def progress(self, *args):
        self.changed.emit(*args)

    def identity(self, *args):
        self.identified.emit(*args)

    def pause(self, seconds):
        if self.cancel.wait(seconds):
            raise Stopped('操作员已停止测试')

    def clear_grid(self):
        if self.clear.is_set():
            self.clear.clear()
            return True
        return False

    def answer(self, text, *, keep_alive=None):
        self.question.emit(text)
        ticks = 0
        while True:
            self.pause(0)
            try:
                return self.answers.get(timeout=.2)
            except Empty:
                ticks += 1
                if keep_alive and ticks % 300 == 0:
                    # Refresh only the fixture watchdog, never advance the color or restart CPU load.
                    keep_alive()
                elif not keep_alive and ticks >= 600:
                    raise RuntimeError('等待工位确认超时')

    def confirm(self, text):
        if not self.answer(text):
            raise RuntimeError('人工检查未通过')

    def scan(self):
        return self.answer('')


class BatchTestJob(Job):
    """Run one isolated :class:`Flow` per selected POS concurrently.

    Signals include the ADB serial as their first argument so a batch window
    can update the correct device card and route a manual answer back to the
    correct worker.  ``Job`` remains unchanged, which keeps the existing
    single-device window and its error handling compatible.
    """

    changed = pyqtSignal(str, str, str, str)
    identified = pyqtSignal(str, str, str)
    question = pyqtSignal(str, str)

    def __init__(self, serials, station, config, ssid, password, store, *,
                 target=None, previous=None, max_workers=None):
        self.serials = list(dict.fromkeys(serials))
        self.cancel = Event()
        self.runner = None
        self._runner_args = (station, config, ssid, password, store)
        self._runner_kw = dict(target=target, previous=previous, max_workers=max_workers)
        super().__init__(self.execute)

    def execute(self):
        station, config, ssid, password, store = self._runner_args
        self.runner = BatchTestRunner(self.serials, station, config, ssid, password, store,
                                      owner=self, **self._runner_kw)
        return self.runner.run()

    def answer(self, serial, value):
        if self.runner:
            self.runner.answer(serial, value)

    def clear_grid(self, serial):
        if self.runner:
            self.runner.clear_grid(serial)

    def cancel_one(self, serial):
        if self.runner:
            self.runner.cancel_one(serial)

    def cancel_all(self):
        self.cancel.set()
        if self.runner:
            self.runner.stop()


class BatchPrintJob(Job):
    """Send successful batch labels one by one and isolate printer errors."""

    printed = pyqtSignal(str, str, str)

    def __init__(self, reports, store, printer_config, connections, session,
                 mes_client=None, mes_enabled=False):
        self.reports = dict(reports)
        self.store = store
        self.printer_config = printer_config
        self.connections = connections
        self.session = session
        self.mes_client = mes_client
        self.mes_enabled = mes_enabled
        super().__init__(self.execute)

    def execute(self):
        results = {}
        for serial, report in self.reports.items():
            if not report.can_print:
                detail = '测试未通过，未打印标签'
                results[serial] = ('SKIP', detail)
                self.printed.emit(serial, 'SKIP', detail)
                continue
            try:
                print_and_record(self.store, report, serial, self.printer_config,
                                 self.connections.get(serial), self.session)
            except Exception as exc:
                detail = str(exc) or '打印失败'
                results[serial] = ('FAIL', detail)
                logger.error('POS 批量标签打印失败 serial=%s detail=%s', serial, detail,
                             exc_info=True)
                self.printed.emit(serial, 'FAIL', detail)
            else:
                detail = f'标签已发送 · SN {report.sn}'
                status = 'PASS'
                if self.mes_enabled and self.mes_client:
                    try:
                        submit_mes(self.store, self.mes_client, report)
                        detail += ' · MES 上报成功'
                    except Exception as exc:
                        status = 'MES_FAIL'
                        detail += f' · MES 上报失败：{str(exc) or "执行失败"}'
                        logger.error('POS 批量凯木金 MES 上报失败 serial=%s detail=%s',
                                     serial, exc, exc_info=True)
                results[serial] = (status, detail)
                self.printed.emit(serial, status, detail)
        return results


class BatchMesJob(Job):
    """Submit completed screen-station reports independently to MES."""

    submitted = pyqtSignal(str, str, str)

    def __init__(self, reports, store, mes_client):
        self.reports = dict(reports)
        self.store = store
        self.mes_client = mes_client
        super().__init__(self.execute)

    def execute(self):
        results = {}
        for serial, report in self.reports.items():
            if not report.passed:
                continue
            try:
                submit_mes(self.store, self.mes_client, report)
            except Exception as exc:
                detail = str(exc) or '执行失败'
                results[serial] = ('FAIL', detail)
                logger.error('POS 批量凯木金 MES 上报失败 serial=%s detail=%s', serial, detail,
                             exc_info=True)
                self.submitted.emit(serial, 'FAIL', detail)
            else:
                detail = f'MES 上报成功 · SN {report.sn}'
                results[serial] = ('PASS', detail)
                self.submitted.emit(serial, 'PASS', detail)
        return results
