"""Operator window for running several POS stations concurrently."""

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (QDialog, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
                             QLineEdit, QPushButton, QScrollArea,
                             QSizePolicy, QVBoxLayout, QWidget)

from ..core.flow import STATIONS, TESTS
from .worker import BatchPrintJob, BatchTestJob


class _Card:
    def __init__(self, serial, parent):
        self.serial = serial
        self.box = QGroupBox(serial, parent)
        layout = QGridLayout(self.box)
        self.state = QLabel('待测')
        self.state.setMinimumWidth(100)
        self.identity = QLabel('SN 未读取')
        self.progress = QLabel('')
        self.prompt = QLabel('')
        self.prompt.setWordWrap(True)
        self.input = QLineEdit()
        self.input.setPlaceholderText('扫描本机标签并回车')
        self.input.hide()
        self.yes = QPushButton('通过')
        self.no = QPushButton('不通过')
        self.clear = QPushButton('清空触摸方格')
        self.print = QPushButton('重试打印')
        self.yes.hide()
        self.no.hide()
        self.clear.hide()
        self.print.hide()
        self.stop = QPushButton('停止本机')
        layout.addWidget(QLabel('状态'), 0, 0)
        layout.addWidget(self.state, 0, 1)
        layout.addWidget(QLabel('设备'), 0, 2)
        layout.addWidget(self.identity, 0, 3)
        layout.addWidget(self.stop, 0, 4)
        layout.addWidget(self.progress, 1, 0, 1, 5)
        layout.addWidget(self.prompt, 2, 0, 1, 5)
        layout.addWidget(self.input, 3, 0, 1, 3)
        layout.addWidget(self.yes, 3, 3)
        layout.addWidget(self.no, 3, 4)
        layout.addWidget(self.clear, 4, 0, 1, 2)
        layout.addWidget(self.print, 4, 3, 1, 2)
        self.box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)

    def hide_answers(self):
        self.input.hide()
        self.yes.hide()
        self.no.hide()
        self.clear.hide()


class BatchWindow(QDialog):
    """One card per POS, with all manual input routed by serial."""

    def __init__(self, parent, serials, station, config, ssid, password, store):
        super().__init__(parent)
        self.station = station
        self.printer_config = config.get('printer', {})
        self.connections = dict(getattr(parent, 'connections', {}))
        self.session = getattr(parent, 'disconnected', None)
        self.store = store
        self.setWindowTitle(f'POS 批量测试 · {STATIONS.get(station, station)}')
        self.setWindowModality(Qt.WindowModal)
        self.resize(980, 720)
        self.cards = {serial: _Card(serial, self) for serial in serials}
        self.job = None
        self.print_job = None
        self.reports = {}
        self._build(serials)
        self._start(serials, station, config, ssid, password, store)

    def _build(self, serials):
        root = QVBoxLayout(self)
        root.addWidget(QLabel('每台设备独立运行。人工确认和扫码只会发送给对应 SN 的设备。'))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        for serial in serials:
            card = self.cards[serial]
            layout.addWidget(card.box)
            card.yes.clicked.connect(lambda _=False, s=serial: self._answer(s, True))
            card.no.clicked.connect(lambda _=False, s=serial: self._answer(s, False))
            card.input.returnPressed.connect(lambda s=serial: self._scan(s))
            card.clear.clicked.connect(lambda _=False, s=serial: self.job.clear_grid(s) if self.job else None)
            card.print.clicked.connect(lambda _=False, s=serial: self._retry_print(s))
            card.stop.clicked.connect(lambda _=False, s=serial: self._stop_one(s))
        layout.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)
        actions = QHBoxLayout()
        self.stop_all = QPushButton('停止全部')
        self.close_button = QPushButton('关闭')
        self.stop_all.clicked.connect(self._stop_all)
        self.close_button.clicked.connect(self.close)
        actions.addWidget(self.stop_all)
        actions.addStretch(1)
        actions.addWidget(self.close_button)
        root.addLayout(actions)

    def _start(self, serials, station, config, ssid, password, store):
        self.job = BatchTestJob(serials, station, config, ssid, password, store)
        self.job.changed.connect(self._progress)
        self.job.identified.connect(self._identified)
        self.job.question.connect(self._question)
        self.job.finished.connect(self._finished)
        self.job.start()

    def _progress(self, serial, key, result, detail):
        card = self.cards.get(serial)
        if not card:
            return
        card.progress.setText(f'{TESTS.get(self.station, {}).get(key, key)} · {result} · {detail}')
        if result == 'EXECUTING' or result == '执行中':
            card.state.setText('测试中')
        elif result == 'PASS':
            card.state.setText('进行中')
        elif result == 'FAIL':
            card.state.setText('有失败项')
        card.clear.setVisible(key == 'TOUCH' and result in ('执行中', 'EXECUTING'))

    def _identified(self, serial, sn, model):
        if serial in self.cards:
            self.cards[serial].identity.setText(f'{model}  SN  {sn}')

    def _question(self, serial, text):
        card = self.cards.get(serial)
        if not card:
            return
        card.prompt.setText(text or '请扫描本机机身标签并回车')
        if text:
            card.yes.show()
            card.no.show()
            card.input.hide()
        else:
            card.input.show()
            card.input.setFocus()
            card.yes.hide()
            card.no.hide()

    def _answer(self, serial, value):
        card = self.cards.get(serial)
        if card:
            card.hide_answers()
        if self.job:
            self.job.answer(serial, value)

    def _scan(self, serial):
        card = self.cards.get(serial)
        if not card or not card.input.text().strip():
            return
        value = card.input.text().strip()
        card.input.clear()
        card.hide_answers()
        if self.job:
            self.job.answer(serial, value)

    def _stop_one(self, serial):
        if self.job:
            self.job.cancel_one(serial)
            self.cards[serial].state.setText('正在停止')

    def _stop_all(self):
        if self.job:
            self.job.cancel_all()
            self.stop_all.setEnabled(False)
            for card in self.cards.values():
                card.state.setText('正在停止')

    def _finished(self):
        result = self.job.result
        if result:
            self.reports = result.reports
            for serial, card in self.cards.items():
                if serial in result.errors:
                    card.state.setText('异常')
                    card.prompt.setText(result.errors[serial])
                elif serial in result.reports:
                    report = result.reports[serial]
                    card.state.setText('PASS' if report.passed else 'FAIL')
            self.stop_all.setEnabled(False)
            if self.station == 'functional' and self.reports:
                self._start_print(self.reports)
        elif self.job.error:
            for card in self.cards.values():
                card.state.setText('异常')
                card.prompt.setText(self.job.error)
            self.stop_all.setEnabled(False)
        self.job.deleteLater()
        self.job = None

    def _start_print(self, reports):
        if self.print_job and self.print_job.isRunning():
            return
        for serial, report in reports.items():
            if report.can_print and serial in self.cards:
                self.cards[serial].state.setText('打印中')
                self.cards[serial].print.hide()
        self.print_job = BatchPrintJob(reports, self.store, self.printer_config,
                                       self.connections, self.session)
        self.print_job.printed.connect(self._printed)
        self.print_job.finished.connect(self._print_finished)
        self.print_job.start()

    def _printed(self, serial, status, detail):
        card = self.cards.get(serial)
        if not card:
            return
        card.prompt.setText(detail)
        if status == 'PASS':
            card.state.setText('PASS · 已打印')
            card.print.hide()
        elif status == 'FAIL':
            card.state.setText('打印失败')
            card.print.show()

    def _print_finished(self):
        self.print_job.deleteLater()
        self.print_job = None
        self.close_button.setEnabled(True)

    def _retry_print(self, serial):
        report = self.reports.get(serial)
        if report and report.can_print:
            self._start_print({serial: report})

    def closeEvent(self, event):
        if self.print_job and self.print_job.isRunning():
            self.close_button.setEnabled(False)
            event.ignore()
            return
        if self.job and self.job.isRunning():
            self._stop_all()
            self.job.finished.connect(lambda: self.close())
            event.ignore()
            return
        event.accept()
