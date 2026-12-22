from queue import Queue, Empty
from threading import Event

from PyQt5.QtCore import QThread, pyqtSignal

from ..core.device import Device
from ..core.flow import DeviceChanged, Flow, Report, Stopped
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
