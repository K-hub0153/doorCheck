import json
from pathlib import Path
from threading import Event

from PyQt5.QtCore import QSettings, QTimer, Qt
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QFormLayout,
                             QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow,
                             QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
                             QVBoxLayout, QWidget)

from src.utils.logger import logger
from src.utils.paths import get_app_dir
from ..core.database import Store
from ..core.device import WINDOWS, devices, discover_devices
from ..core.flow import STATIONS, TESTS
from ..core.operations import print_and_record, submit_mes
from ..utils.config import load_config
from ..utils.data_uploader import PosUploader
from ..utils.mes import Mes
from ..utils.printer_config import load_printer, protocol_for
from .account_dialog import AccountDialog
from .controls import Dropdown
from .printer_config_dialog import PosPrinterDialog
from .wifi_dialog import WifiDialog
from .worker import Job, TestJob

GUIDE = ('在 POS 上连续点击“微店24”字样，进入调试页。\n'
         '下拉至“USB 状态”，点击“切换模式”并选择 otg。\n'
         '请停留在该页面，连接 USB 数据线并允许调试。\n\n'
         '测试期间将临时安装产测程序，结束后自动卸载并恢复霸屏。')


def button(text, callback):
    result = QPushButton(text)
    result.clicked.connect(callback)
    return result


def row(layout, *widgets):
    line = QHBoxLayout()
    for widget in widgets:
        line.addWidget(widget)
    layout.addLayout(line)


def table(headers):
    grid = QTableWidget(0, len(headers))
    grid.setHorizontalHeaderLabels(headers)
    grid.verticalHeader().hide()
    grid.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    grid.horizontalHeader().setStretchLastSection(True)
    grid.setEditTriggers(QAbstractItemView.NoEditTriggers)
    grid.setSelectionBehavior(QAbstractItemView.SelectRows)
    grid.setAlternatingRowColors(True)
    grid.setWordWrap(True)
    return grid


class PosWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        root = Path(get_app_dir())
        path = root / 'config' / 'pos_check' / 'config.yaml'
        self.cfg = load_config(path)
        self.store = Store(root / 'logs' / 'pos_check.db')
        self.settings = QSettings('Weidian', 'PosCheck')
        self.job = self.upload = self.report = None
        self.connections = {}
        self.disconnected = Event()
        self.probe = self.mes_dialog = None
        self.refresh_pending = False
        self.missed_probes = 0
        self.scan_error = ''
        self.monitor = QTimer(self)
        self.monitor.timeout.connect(self.check_device)
        self.monitor.setInterval(1000)
        self.pending_uploads = []
        self.setWindowTitle('POS 整机产测工具')
        self.resize(970, 720)
        self.setCentralWidget(QWidget())
        layout = QVBoxLayout(self.centralWidget())
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        self.setStyleSheet("""
            QMainWindow {background: #f4f7fb;}
            QLabel {color: #203655;}
            QLineEdit, QComboBox, QPushButton {padding: 7px 10px; border-radius: 5px;
                border: 1px solid #c9d5e3; background: white;}
            QPushButton:hover {background: #e1efff;}
            QPushButton#primary:enabled {background: #1767c4; color: white; font-weight: bold;}
            QTableWidget {background: white; alternate-background-color: #f5f9fd;
                border: 1px solid #d9e3ed; gridline-color: #e4ebf4;}
            QHeaderView::section {background: #e5eef8; padding: 8px; border: none;}
        """)
        self.station = Dropdown()
        self.station.setMinimumWidth(180)
        for key, title in STATIONS.items():
            self.station.addItem(title, key)
        self.device = Dropdown()
        self.device.setMinimumWidth(270)
        self.refresh = button('刷新设备', self.discover)
        row(layout, QLabel('工序'), self.station, QLabel('POS 设备'), self.device, self.refresh,
            button('OTG 指引', self.guide), button('历史记录', self.history))

        self.wifi_dialog = None
        self.wifi_config = self.cfg['wifi'].copy()
        self.wifi_button = button('配置 Wi-Fi', self.configure_wifi)
        self.identity = QLabel('等待读取设备 SN')
        self.identity.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.state = QLabel()
        self.state.setStyleSheet('font-size:18px; font-weight:bold;')
        self.printer_button = button('打印配置', self.configure_printer)
        self.screen_label = QLabel('屏幕切色')
        self.screen_mode = Dropdown()
        self.screen_mode.setMinimumWidth(180)
        self.screen_mode.addItem('自动切色', 'auto')
        self.screen_mode.addItem('手动逐色确认', 'manual')
        selected = self.settings.value('screen_mode', self.cfg['screen_mode'], type=str)
        self.screen_mode.setCurrentIndex(max(0, self.screen_mode.findData(selected)))
        self.screen_mode.currentIndexChanged.connect(
            lambda: self.settings.setValue('screen_mode', self.screen_mode.currentData()))
        row(layout, self.identity, self.state, self.wifi_button, self.printer_button,
            self.screen_label, self.screen_mode)
        self.grid = table(['检测项目', '结果', '工位提示与实测值', '单项操作'])
        self.grid.horizontalHeader().setStretchLastSection(False)
        self.grid.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.grid.horizontalHeader().setSectionResizeMode(3, QHeaderView.Fixed)
        self.grid.setColumnWidth(3, 106)
        self.grid.setStyleSheet('QPushButton {padding: 4px 10px; margin: 2px 6px;}'
                                'QPushButton:enabled {color: #125cac;}')
        layout.addWidget(self.grid, 1)
        self.prompt = QLabel()
        self.prompt.setWordWrap(True)
        self.prompt.setStyleSheet('font-size:16px; color:#114f94; font-weight:bold;')
        layout.addWidget(self.prompt)
        self.scan = QLineEdit()
        self.scan.setPlaceholderText('扫描机身标签并回车')
        self.scan.returnPressed.connect(self.scanned)
        self.yes = button('检查通过', lambda: self.answer(True))
        self.no = button('检查不通过', lambda: self.answer(False))
        self.clear = button('清空触摸方格', lambda: self.job.clear.set())
        row(layout, self.scan, self.yes, self.no, self.clear)
        self.start = button('一键测试', lambda: self.begin())
        self.start.setObjectName('primary')
        self.stop = button('停止并恢复', self.cancel)
        self.print_btn = button('打印标签', self.print_label)
        self.mes = button('手动上传 MES', self.submit)
        self.route = QLabel()
        self.route.setWordWrap(True)
        self.route.setMinimumWidth(235)
        self.environment = self.cfg['mes']['environment']
        self.account_key = f'mes/{self.environment}/user'
        self.account = self.settings.value(self.account_key, '', type=str)
        self.secret = ''
        self.configure = button('MES 账号配置', self.configure_account)
        self.update_account()
        row(layout, self.start, self.stop, self.print_btn, self.route, self.configure, self.mes)
        self.statusBar().showMessage('产测数据 · 等待测试')
        self.station.currentIndexChanged.connect(self.selection_changed)
        self.device.currentIndexChanged.connect(self.selection_changed)
        self.reset()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.send_data)
        self.timer.start(60000)
        QTimer.singleShot(0, self.first_show)

    @property
    def mode(self):
        return self.station.currentData()

    def first_show(self):
        if not self.settings.value('otg_shown', False, type=bool):
            self.guide()
            self.settings.setValue('otg_shown', True)
        self.discover()
        self.send_data()

    def guide(self):
        QMessageBox.information(self, '连接 POS · OTG', GUIDE)

    def selection_changed(self):
        self.disconnected.set()
        self.disconnected = Event()
        self.missed_probes = 0
        if self.device.currentData() in self.connections:
            self.monitor.start(1000)
        elif WINDOWS:
            self.monitor.start(2000)
        else:
            self.monitor.stop()
        self.reset()

    def check_device(self):
        serial = self.device.currentData()
        if self.probe or (not serial and (not WINDOWS or self.job)):
            return
        session = self.disconnected
        probe = self.probe = Job(devices)

        def finished():
            self.probe = None
            probe.deleteLater()
            if self.refresh_pending:
                self.refresh_pending = False
                self.discover()
                return
            if session.is_set():
                return
            if not serial:
                # 列表没有变化时保留驱动提示和多设备下拉框的当前选择。
                if probe.error != self.scan_error or (not probe.error and probe.result != self.connections):
                    self.show_devices(probe.result, probe.error)
                return
            current = None if probe.error else probe.result.get(serial)
            if current and current.state == 'device':
                if self.missed_probes:
                    logger.info('POS ADB 连接恢复，之前连续 %d 次未就绪', self.missed_probes)
                self.missed_probes = 0
                self.connections[serial] = current
                return
            # 只累计当前会话的连续失败，避免多条延迟重试链互相干扰。
            self.missed_probes += 1
            reason = probe.error or (current.state if current else '列表中无所选设备')
            logger.warning('POS ADB 第 %d 次未就绪，%s', self.missed_probes, reason)
            if self.missed_probes >= 3 or (current and current.state == 'unauthorized'):
                self.device_lost()

        probe.finished.connect(finished)
        probe.start()

    def device_lost(self):
        self.disconnected.set()
        self.monitor.stop()
        if self.wifi_dialog:
            self.wifi_dialog.reject()
        if self.mes_dialog:
            self.mes_dialog.reject()
        if isinstance(self.job, TestJob):
            self.job.cancel.set()
        self.device.clear()
        self.connections.clear()
        self.state.setText('POS 已断开')
        instruction = '正在自动查找设备，连接后请重新测试。' if WINDOWS else '请重新连接并刷新设备后再测试。'
        self.prompt.setText('连接已失效，打印和 MES 上传已禁用。' + instruction)
        self.stop.setEnabled(False)

    def configure_wifi(self):
        serial = self.device.currentData()
        if not serial or self.job:
            return False
        session = self.disconnected
        dialog = self.wifi_dialog = WifiDialog(self, serial, self.wifi_config)
        accepted = dialog.exec_() == QDialog.Accepted and not session.is_set()
        if accepted:
            self.wifi_config = dict(ssid=dialog.network.currentData().ssid, password=dialog.password.text())
            self.prompt.setText('Wi-Fi 配置已保存，测试时将自动连接。')
        dialog.password.clear()
        dialog.deleteLater()
        self.wifi_dialog = None
        return accepted

    def update_start(self):
        idle = not self.job and not self.refresh_pending and bool(self.device.currentData())
        self.start.setEnabled(idle)
        self.wifi_button.setEnabled(idle)
        for action in self.actions.values():
            action.setEnabled(idle)

    def reset(self):
        self.report = None
        self.mes_sent = False
        self.print_btn.setVisible(self.mode == 'functional')
        self.printer_button.setVisible(self.mode == 'functional')
        self.state.setText('待测试')
        self.identity.setText('等待读取设备 SN')
        self.wifi_button.setVisible(self.mode == 'functional')
        self.screen_label.setVisible(self.mode == 'screen')
        self.screen_mode.setVisible(self.mode == 'screen')
        self.keys = list(TESTS[self.mode])
        self.actions = {}
        self.grid.setRowCount(len(self.keys))
        for index, key in enumerate(self.keys):
            self.grid.setItem(index, 0, QTableWidgetItem(TESTS[self.mode][key]))
            action = button('单项测试', lambda checked=False, name=key: self.begin(name))
            self.actions[key] = action
            self.grid.setCellWidget(index, 3, action)
            self.progress(key, '待测', '')
        self.grid.scrollToTop()
        self.hide_inputs()
        self.busy(bool(self.job))
        client = Mes(self.cfg['mes'], self.mode)
        self.route.setText(f'MES  {client.env}  ·  {client.prod}  /  {client.number}')
        self.prompt.setText('请给 POS 插入网线，准备按提示进行检测。' if self.mode == 'functional'
                            else '请先选择屏幕切色方式。一键测试先检查屏幕，再扫描机身标签。')

    def busy(self, running):
        for widget in (self.device, self.station, self.refresh, self.configure,
                       self.printer_button, self.screen_mode):
            widget.setEnabled(not running)
        self.update_start()
        self.stop.setEnabled(running and isinstance(self.job, TestJob))
        current = bool(not running and self.report and self.report.serial == self.device.currentData()
                       and self.report.station == self.mode and self.report.passed)
        self.mes.setEnabled(current and not self.mes_sent)
        self.print_btn.setEnabled(current and self.report.can_print)
        missing = self.report.missing if self.report else self.keys
        self.print_btn.setToolTip('未通过或未测试 · ' + '、'.join(TESTS[self.mode][key] for key in missing)
                                  if missing else '打印当前 POS 的机身标签')

    def launch(self, job, done):
        session = self.disconnected
        self.job = job
        self.busy(True)

        def finished():
            self.job = None
            self.busy(False)
            if not session.is_set():
                if job.device_changed:
                    self.device_lost()
                else:
                    done(job)
            job.deleteLater()

        job.finished.connect(finished)
        job.start()

    def discover(self):
        if self.probe:
            # 等正在执行的 ADB 查询结束后再做完整扫描。
            self.refresh_pending = True
            self.busy(True)
            return
        if self.device.count():
            self.device.clear()
        else:
            self.selection_changed()
        self.connections.clear()
        self.monitor.stop()
        self.state.setText('正在查找 POS 设备…')
        self.launch(Job(discover_devices), self.found)

    def found(self, job):
        found, hint = job.result if not job.error else ({}, '')
        self.show_devices(found, job.error, hint)

    def show_devices(self, found, error='', hint=''):
        self.scan_error = error
        self.device.clear()
        self.connections = found.copy() if found else {}
        if len(self.connections) > 1:
            self.device.addItem('请选择 POS 设备')
        for serial, connection in self.connections.items():
            state = connection.state
            label = {'device': '已连接', 'offline': '离线', 'unauthorized': '未授权'}[state]
            self.device.addItem(f'{serial} · {label}', serial if state == 'device' else None)
        if self.device.currentData():
            logger.info('POS ADB 设备已就绪')
            return
        if WINDOWS:
            self.monitor.start(2000)
        suffix = ' 正在自动重扫。' if WINDOWS else ' 请刷新设备。'
        states = {item.state for item in self.connections.values()}
        if error:
            self.state.setText('ADB 扫描失败')
            message = error
        elif not self.connections:
            self.state.setText('未发现 POS 设备')
            message = hint or '请检查 OTG、数据线和 USB 调试授权。'
        elif 'device' in states:
            self.prompt.setText('请按 ADB 编号选择已连接的 POS 设备。')
            return
        elif 'unauthorized' in states:
            self.state.setText('等待 USB 调试授权')
            message = '请解锁 POS，在设备上允许这台电脑进行 USB 调试。'
        else:
            self.state.setText('POS 离线')
            message = 'ADB 已找到设备，正在等待连接就绪。请检查 OTG 和数据线。'
        logger.warning('POS ADB %s，%s', self.state.text(), message)
        self.prompt.setText(message + suffix)

    def begin(self, target=None):
        action = self.actions[target] if target else self.start
        if self.job or not action.isEnabled():
            return
        needs_wifi = self.mode == 'functional' and target in (None, 'WIFI')
        if needs_wifi and not self.wifi_config['ssid'].strip():
            if not self.configure_wifi():
                if self.device.currentData():
                    self.prompt.setText('尚未配置 Wi-Fi，请先点击“配置 Wi-Fi”。')
                return
        ssid = self.wifi_config['ssid'] if needs_wifi else ''
        password = self.wifi_config['password'] if needs_wifi else ''
        if target is None:
            self.reset()
        self.state.setText('测试中' if target is None else '单项测试中')
        self.prompt.setText('请保持 USB 连接，等待工位提示。')
        config = dict(self.cfg, screen_mode=self.screen_mode.currentData())
        job = TestJob(self.device.currentData(), self.mode, config,
                      ssid, password, self.store,
                      target=target, previous=self.report)
        session = self.disconnected
        job.changed.connect(lambda *args: self.progress(*args) if not session.is_set() else None)
        job.identified.connect(lambda sn, model: self.identity.setText(f'{model}    SN  {sn}')
                               if not session.is_set() else None)
        job.question.connect(self.ask)
        self.launch(job, self.completed)

    def progress(self, key, result, detail):
        index = self.keys.index(key)
        cell = QTableWidgetItem(result)
        cell.setForeground(QColor({'PASS': '#087753', 'FAIL': '#c5332c'}.get(result, '#26588a')))
        self.actions[key].setText('重试' if result in ('PASS', 'FAIL') else '单项测试')
        self.grid.setItem(index, 1, cell)
        self.grid.setItem(index, 2, QTableWidgetItem(detail))
        self.grid.resizeRowToContents(index)
        self.grid.scrollToItem(cell)
        self.clear.setVisible(key == 'TOUCH' and result == '执行中')
        if result == '执行中':
            self.yes.hide()
            self.no.hide()
            self.scan.hide()
            self.prompt.setText(detail or f'正在执行 · {TESTS[self.mode][key]}')

    def hide_inputs(self):
        for widget in (self.yes, self.no, self.scan, self.clear):
            widget.hide()
        self.scan.clear()

    def ask(self, text):
        if not isinstance(self.job, TestJob) or self.job.cancel.is_set():
            return
        self.prompt.setText(text or '请扫描本机机身标签并回车')
        if text:
            self.yes.show()
            self.no.show()
        else:
            self.scan.show()
            self.scan.setFocus()

    def scanned(self):
        if self.scan.text().strip():
            self.answer(self.scan.text())

    def answer(self, value):
        if self.yes.isHidden() and self.scan.isHidden():
            return
        self.hide_inputs()
        self.prompt.setText('正在继续测试…')
        if isinstance(self.job, TestJob):
            self.job.answers.put(value)

    def cancel(self):
        self.hide_inputs()
        self.job.cancel.set()
        self.stop.setEnabled(False)
        self.prompt.setText('正在结束当前指令并恢复设备，请勿拔线。')

    def completed(self, job):
        self.hide_inputs()
        self.report = job.result
        self.busy(False)
        if job.error:
            self.state.setText('记录异常')
            self.prompt.setText(job.error)
            return
        if not self.report.sn:
            self.mes_sent = False
            self.identity.setText('等待读取设备 SN')
        for key in self.keys:
            if key not in self.report.items:
                self.progress(key, '待测', '')
        failures = [key for key, item in self.report.items.items() if item['results'] == 'FAIL']
        if self.report.passed:
            self.state.setText('PASS · 已过站' if self.mes_sent else 'PASS')
            message = '功能检测全部通过，可打印标签。' if self.report.can_print else '屏幕工序全部通过。'
            if not self.mes_sent:
                message += '请核对工单和工站，再手动上传 MES。'
            self.prompt.setText(message)
        elif failures:
            self.state.setText('FAIL')
            self.prompt.setText('未通过 · ' + '、'.join(TESTS[self.mode][key] for key in failures)
                                + '。请查看实测值并点击对应行的“重试”。')
            self.grid.scrollToItem(self.grid.item(self.keys.index(failures[0]), 1))
        else:
            self.state.setText('未完成')
            self.prompt.setText(f'已通过 {len(self.report.items)} / {len(self.keys)} 项，请继续检测剩余项目。')

    def configure_printer(self):
        try:
            dialog = PosPrinterDialog(self, self.cfg['printer'])
        except Exception as exc:
            QMessageBox.warning(self, '打印配置', str(exc))
            return
        if dialog.exec_() == QDialog.Accepted:
            self.prompt.setText('POS 打印配置已保存并生效。')
        dialog.deleteLater()

    def print_label(self):
        report, serial = self.report, self.device.currentData()
        if self.job or not report or not report.can_print or report.serial != serial:
            self.prompt.setText('当前 POS 所有功能检测项通过后才能打印标签。')
            return
        try:
            protocol_for(load_printer())
        except Exception as exc:
            # 只提示，不自动弹配置窗口；用户应通过“打印配置”按钮手动配置
            self.prompt.setText(str(exc) + '。请点击“打印配置”设置打印机。')
            return
        self.prompt.setText('正在复核设备 SN 并打印标签…')
        connection, session = self.connections.get(serial), self.disconnected

        job = Job(lambda: print_and_record(self.store, report, serial, self.cfg['printer'],
                                           connection, session))

        # A disconnect after the spooler accepted a label must not drop its upload.
        def queue_upload():
            if job.result:
                self.send_data(report.id)

        job.finished.connect(queue_upload)
        self.launch(job, self.printed)

    def printed(self, job):
        if job.error:
            self.prompt.setText('打印或登记失败 · ' + job.error)
        else:
            self.prompt.setText(f'已发送一份标签，请核对机身 SN {self.report.sn} 后粘贴。')

    def send_data(self, report_id=None):
        if self.upload:
            if report_id:
                self.pending_uploads.append(report_id)
            return
        if report_id:
            self.statusBar().showMessage('产测数据 · 正在上传本次打印对应的检测结果…')
        url = self.cfg['data_url']
        self.upload = Job(lambda: self.store.flush(PosUploader(url, timeout=6), report_id))
        self.upload.finished.connect(self.upload_finished)
        self.upload.start()

    def upload_finished(self):
        message = self.upload.error or self.upload.result
        if message != '没有待上传的产测记录':
            self.statusBar().showMessage('产测数据 · ' + message)
        self.upload.deleteLater()
        self.upload = None
        if self.pending_uploads:
            self.send_data(self.pending_uploads.pop(0))

    def update_account(self):
        self.configure.setToolTip('当前工号 · ' + self.account if self.account else '设置 MES 工号和密码')
        self.configure.setText('MES 账号配置' + (f' · {self.account[:12]}' if self.account else ''))

    def configure_account(self):
        dialog = AccountDialog(self, self.environment, self.account, self.secret)
        if dialog.exec_() == QDialog.Accepted:
            self.account = dialog.user.text().strip()
            self.secret = dialog.password.text() if self.account else ''
            self.settings.setValue(self.account_key, self.account)
            self.update_account()
        dialog.password.clear()
        dialog.deleteLater()

    def submit(self):
        report = self.report
        if not self.mes.isEnabled() or not report or report.serial != self.device.currentData():
            return
        connection, session = self.connections.get(report.serial), self.disconnected
        client = Mes(self.cfg['mes'], report.station)
        dialog = self.mes_dialog = QDialog(self)
        dialog.setWindowTitle('确认 MES 过站')
        form = QFormLayout(dialog)
        form.addRow('环境', QLabel(f'{client.env}  {client.url}'))
        form.addRow('工单 / 工站', QLabel(f'{client.prod} / {client.number}'))
        form.addRow('设备 SN', QLabel(report.sn))
        sample = Dropdown(dialog)
        sample.addItem('使用设备 SN', '')
        if client.samples:
            for code in client.samples:
                sample.addItem(code, code)
            form.addRow('测试环境条码', sample)
        else:
            sample.hide()
        user, password = QLineEdit(self.account), QLineEdit(self.secret)
        user.textEdited.connect(password.clear)
        password.setEchoMode(QLineEdit.Password)
        form.addRow('工号', user)
        form.addRow('密码', password)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText('确认上传')
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        result = dialog.exec_()
        self.mes_dialog = None
        if result != QDialog.Accepted or session.is_set():
            dialog.deleteLater()
            return
        account, secret = user.text().strip(), password.text()
        code = sample.currentData()
        password.clear()
        dialog.deleteLater()

        job = Job(lambda: submit_mes(self.store, client, report, connection, session, account, secret, code))
        self.prompt.setText('正在提交 MES，请勿重复操作。')
        self.launch(job, self.submitted)

    def submitted(self, job):
        if job.error:
            self.prompt.setText(job.error)
        else:
            self.mes_sent = True
            self.mes.setEnabled(False)
            self.state.setText('PASS · 已过站')
            self.prompt.setText('MES 已确认过站，可以开始下一台。')

    def history(self):
        dialog = QDialog(self)
        dialog.resize(950, 490)
        dialog.setWindowTitle('最近 100 次记录 · 双击查看详情')
        layout = QVBoxLayout(dialog)
        grid = table(['时间', 'SN', '工序', '结果', '产测上传', 'MES'])
        layout.addWidget(grid)
        rows = self.store.recent()
        grid.setRowCount(len(rows))
        for index, (created, sn, mode, passed, sent, mes, raw) in enumerate(rows):
            items = json.loads(raw).get('items', {})
            result = 'PASS' if passed else ('FAIL' if any(v['results'] == 'FAIL' for v in items.values()) else '未完成')
            local = '未打印' if passed and mode == 'functional' else '仅本地'
            values = [created, sn, STATIONS[mode], result,
                      {None: local, 0: '已打印 · 待补传', 1: '已上传'}[sent], mes or '未上传']
            for column, value in enumerate(values):
                grid.setItem(index, column, QTableWidgetItem(value))

        def details(index, column):
            report = json.loads(rows[index][-1])
            steps = TESTS[report['station']]
            text = [f"{report['model']}  SN  {report['sn']}"]
            for key, item in report['items'].items():
                text.append(f"{steps.get(key, key)}  {item['results']}  {item['detail']}")
            QMessageBox.information(dialog, '记录详情', '\n'.join(text))

        grid.cellDoubleClicked.connect(details)
        dialog.exec_()
        dialog.deleteLater()

    def closeEvent(self, event):
        if self.job or self.upload or self.wifi_dialog or self.refresh_pending:
            self.statusBar().showMessage('请先停止测试，或等待扫描和上传结束后关闭窗口。')
            event.ignore()
        else:
            self.timer.stop()
            self.monitor.stop()
            if self.probe:
                self.probe.finished.connect(self.close)
                event.ignore()
                return
            event.accept()
