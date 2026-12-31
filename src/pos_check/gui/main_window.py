import json
from pathlib import Path
from threading import Event

from PyQt5.QtCore import QSettings, QTimer, Qt
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout,
                             QHeaderView, QLabel, QLineEdit, QMainWindow,
                             QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
                             QVBoxLayout, QWidget)

from src.utils.logger import logger
from src.utils.paths import get_app_dir
from ..core.database import Store
from ..core.device import WINDOWS, Device, devices, discover_devices
from ..core.flow import STATIONS, TESTS
from ..core.operations import print_and_record, submit_mes
from ..utils.config import load_config, save_mes_station
from ..utils.data_uploader import PosUploader
from ..utils.mes import Mes
from ..utils.printer_config import load_printer, protocol_for
from .controls import Dropdown
from .mes_config_dialog import MesConfigDialog
from .printer_config_dialog import PosPrinterDialog
from .wifi_dialog import WifiDialog
from .worker import Job, TestJob
from .batch_window import BatchWindow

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
        self.config_path = root / 'config' / 'pos_check' / 'config.yaml'
        self.cfg = load_config(self.config_path)
        self.mes_client = Mes(self.cfg['mes'])
        self.store = Store(root / 'logs' / 'pos_check.db')
        self.settings = QSettings('Weidian', 'PosCheck')
        self.job = self.upload = self.report = None
        self.batch_window = None
        self.connections = {}
        self.disconnected = Event()
        self.probe = None
        self.refresh_pending = False
        self.discovery_in_progress = False
        self.batch_pending = False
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
        layout.setSpacing(10)
        self.setStyleSheet("""
            QMainWindow {background: #f4f7fb;}
            QLabel {color: #203655;}
            QLineEdit, QComboBox, QPushButton {padding: 7px 10px; border-radius: 5px;
                border: 1px solid #c9d5e3; background: white;}
            QPushButton:hover {background: #e1efff;}
            QPushButton#primary:enabled {background: #1767c4; color: white; font-weight: bold;}
            QPushButton#aging:enabled {color: #125cac; border-color: #8db7e5;}
            QTableWidget {background: white; alternate-background-color: #f5f9fd;
                border: 1px solid #d9e3ed; gridline-color: #e4ebf4;}
            QHeaderView::section {background: #e5eef8; padding: 8px; border: none;}
        """)
        self.station = Dropdown()
        self.station.setMinimumWidth(170)
        for key, title in STATIONS.items():
            self.station.addItem(title, key)
        self.device = Dropdown()
        self.device.setMinimumWidth(270)
        self.refresh = button('刷新设备', self.discover)
        self.aging_button = button('安装老化 APK', self.install_aging_apk)
        self.aging_button.setObjectName('aging')
        self.aging_button.setToolTip('仅安装到当前选中的 POS。已安装时直接覆盖，保留应用数据。')
        row(layout, QLabel('工序'), self.station, QLabel('POS 设备'), self.device, self.refresh,
            self.aging_button, button('OTG 指引', self.guide))

        self.wifi_dialog = None
        self.wifi_config = self.cfg['wifi'].copy()
        self.wifi_button = button('配置 Wi-Fi', self.configure_wifi)
        self.identity = QLabel('等待读取设备 SN')
        self.identity.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.state = QLabel()
        self.state.setStyleSheet('font-size:18px; font-weight:bold;')
        self.printer_button = button('打印配置', self.configure_printer)
        self.mes_button = button('凯木金 MES 配置', self.configure_mes)
        self.update_mes_button()
        self.screen_label = QLabel('屏幕切色')
        self.screen_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.screen_mode = Dropdown()
        self.screen_mode.setMinimumWidth(180)
        self.screen_mode.addItem('自动切色', 'auto')
        self.screen_mode.addItem('手动逐色确认', 'manual')
        selected = self.settings.value('screen_mode', self.cfg['screen_mode'], type=str)
        self.screen_mode.setCurrentIndex(max(0, self.screen_mode.findData(selected)))
        self.screen_mode.currentIndexChanged.connect(
            lambda: self.settings.setValue('screen_mode', self.screen_mode.currentData()))
        row(layout, self.identity, self.state, self.wifi_button, self.mes_button, self.printer_button,
            self.screen_label, self.screen_mode)
        self.version_label = QLabel('微店24收银台预期版本')
        self.expected_version = QLineEdit()
        self.expected_version.setPlaceholderText('必填，请按「App 信息」中的版本填写，例如 3.9.25')
        self.expected_version.setText(self.settings.value('expected_version', '', type=str))
        self.expected_version.textChanged.connect(self.version_changed)
        self.version_label.setBuddy(self.expected_version)
        row(layout, self.version_label, self.expected_version)
        self.grid = table(['检测项目', '结果', '工位提示与实测值', '单项操作'])
        self.grid.horizontalHeader().setStretchLastSection(False)
        self.grid.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.grid.horizontalHeader().setSectionResizeMode(3, QHeaderView.Fixed)
        self.grid.setColumnWidth(3, 106)
        self.grid.setStyleSheet('QPushButton {padding: 2px 10px; margin: 2px 6px;}'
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
        self.batch_button = button('批量测试', self.batch_begin)
        self.stop = button('停止并恢复', self.cancel)
        self.print_btn = button('打印标签', self.print_label)
        row(layout, self.start, self.batch_button, self.stop, self.print_btn,
            button('历史记录', self.history))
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
        if isinstance(self.job, TestJob):
            self.job.cancel.set()
        self.device.clear()
        self.connections.clear()
        self.state.setText('POS 已断开')
        instruction = '正在自动查找设备，连接后请重新测试。' if WINDOWS else '请重新连接并刷新设备后再测试。'
        self.prompt.setText('连接已失效，打印和 MES 上传已禁用。' + instruction)
        self.stop.setEnabled(False)

    def configure_wifi(self, serial=None):
        serial = serial or self.device.currentData()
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
        self.aging_button.setEnabled(idle)
        for action in self.actions.values():
            action.setEnabled(idle)

    def reset(self):
        self.report = None
        self.print_btn.setVisible(self.mode == 'functional')
        self.printer_button.setVisible(self.mode == 'functional')
        self.state.setText('待测试')
        self.identity.setText('等待读取设备 SN')
        self.wifi_button.setVisible(self.mode == 'functional')
        self.version_label.setVisible(self.mode == 'functional')
        self.expected_version.setVisible(self.mode == 'functional')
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
        self.prompt.setText('请接好网线、U 盘和 3.5 mm 耳机。喇叭测试最高 15 档，请勿佩戴耳机。' if self.mode == 'functional'
                            else '请先选择屏幕切色方式。一键测试先检查屏幕，再扫描机身标签。')

    def busy(self, running):
        for widget in (self.device, self.station, self.refresh, self.printer_button,
                       self.mes_button, self.screen_mode, self.expected_version):
            widget.setEnabled(not running)
        self.update_start()
        self.batch_button.setEnabled(not running or self.discovery_in_progress or self.refresh_pending)
        self.stop.setEnabled(running and isinstance(self.job, TestJob))
        current = bool(not running and self.report and self.report.serial == self.device.currentData()
                       and self.report.station == self.mode and self.report.passed)
        self.print_btn.setEnabled(current and self.report.can_print)
        missing = self.report.missing if self.report else self.keys
        self.print_btn.setToolTip('未通过或未测试 · ' + '、'.join(TESTS[self.mode][key] for key in missing)
                                  if missing else '打印当前 POS 的机身标签')

    def launch(self, job, done, *, require_session=True):
        session = self.disconnected
        self.job = job
        self.busy(True)

        def finished():
            self.job = None
            self.busy(False)
            if not require_session or not session.is_set():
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
        self.discovery_in_progress = True
        self.state.setText('正在查找 POS 设备…')
        self.launch(Job(discover_devices), self.found)

    def found(self, job):
        self.discovery_in_progress = False
        found, hint = job.result if not job.error else ({}, '')
        self.show_devices(found, job.error, hint)
        if self.batch_pending:
            self.batch_pending = False
            QTimer.singleShot(0, self.batch_begin)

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

    def install_aging_apk(self):
        serial = self.device.currentData()
        if not serial or not self.aging_button.isEnabled():
            return
        self.prompt.setText(f'正在为 {serial} 安装 POS 老化 APK，请保持 USB 连接…')

        def finished(job):
            if not job.error:
                self.prompt.setText(f'POS 老化 APK 安装成功 · {serial}')
                return
            detail = job.error
            if 'INSTALL_FAILED_UPDATE_INCOMPATIBLE' in detail:
                detail = '应用签名不一致，请使用与已安装版本签名相同的老化 APK。'
            elif 'INSTALL_FAILED_VERSION_DOWNGRADE' in detail:
                detail = '设备上的版本更高，请更新工位的老化 APK。'
            self.prompt.setText('POS 老化 APK 安装失败 · ' + detail)

        self.launch(Job(Device(serial).install_aging_apk), finished)

    def version_changed(self, text):
        if (self.mode == 'functional' and self.report and 'VERSION' in self.report.items
                and text.strip() != self.report.expected_version):
            self.report.items.pop('VERSION')
            self.progress('VERSION', '待测', '预期版本已修改，请重新校验。')
            self.state.setText('待复测')
            self.prompt.setText('预期版本已修改，请重新执行“软件版本校验”。')
            self.busy(bool(self.job))

    def test_config(self, target=None):
        config = dict(self.cfg, screen_mode=self.screen_mode.currentData())
        if self.mode == 'functional':
            version = self.expected_version.text().strip()
            if target in (None, 'VERSION'):
                if not version:
                    self.prompt.setText('请先填写微店24收银台预期版本，需与 POS 上「App 信息」中的版本一致。')
                    self.expected_version.setFocus()
                    return None
                self.settings.setValue('expected_version', version)
            config['expected_version'] = version
        return config

    def begin(self, target=None):
        action = self.actions[target] if target else self.start
        if self.job or not action.isEnabled():
            return
        config = self.test_config(target)
        if config is None:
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
        job = TestJob(self.device.currentData(), self.mode, config,
                      ssid, password, self.store,
                      target=target, previous=self.report)
        session = self.disconnected
        job.changed.connect(lambda *args: self.progress(*args) if not session.is_set() else None)
        job.identified.connect(lambda sn, model: self.identity.setText(f'{model}    SN  {sn}')
                               if not session.is_set() else None)
        job.question.connect(self.ask)
        self.launch(job, self.completed)

    def batch_begin(self):
        """Open a card for every currently online ADB device.

        The existing single-device flow stays unchanged.  Batch mode uses all
        online devices returned by the latest discovery and asks for an
        explicit acknowledgement before starting concurrent tests.
        """
        if self.job or self.refresh_pending:
            if self.discovery_in_progress or self.refresh_pending:
                self.batch_pending = True
                self.prompt.setText('正在查找 POS 设备，设备列表完成后将打开批量测试。')
            return
        if not self.connections:
            self.prompt.setText('未发现已授权并在线的 POS，请先刷新设备。')
            return
        serials = [serial for serial, connection in self.connections.items()
                   if connection.state == 'device']
        if len(serials) < 2:
            self.prompt.setText('批量测试至少需要两台已授权并在线的 POS。')
            return
        config = self.test_config()
        if config is None:
            return
        if self.mode == 'functional' and not self.wifi_config['ssid'].strip():
            if not self.configure_wifi(serials[0]):
                return
        message = '将同时测试以下 POS：\n' + '\n'.join(serials)
        if self.mode == 'functional':
            message += f"\n\n微店24收银台预期版本  {config['expected_version']}"
        if QMessageBox.question(self, '开始批量测试', message,
                                QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.Yes) != QMessageBox.Yes:
            return
        ssid = self.wifi_config['ssid'] if self.mode == 'functional' else ''
        password = self.wifi_config['password'] if self.mode == 'functional' else ''
        self.batch_window = BatchWindow(self, serials, self.mode, config, ssid, password, self.store)
        self.batch_window.setAttribute(Qt.WA_DeleteOnClose)
        self.batch_window.destroyed.connect(lambda: setattr(self, 'batch_window', None))
        self.batch_window.show()

    def progress(self, key, result, detail):
        index = self.keys.index(key)
        cell = QTableWidgetItem(result)
        cell.setForeground(QColor({'PASS': '#087753', 'FAIL': '#c5332c'}.get(result, '#26588a')))
        self.actions[key].setText('重试' if result in ('PASS', 'FAIL') else '单项测试')
        self.grid.setItem(index, 1, cell)
        self.grid.setItem(index, 2, QTableWidgetItem(detail))
        self.grid.setRowHeight(index, max(36, self.grid.sizeHintForRow(index)))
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
            self.identity.setText('等待读取设备 SN')
        for key in self.keys:
            if key not in self.report.items:
                self.progress(key, '待测', '')
        failures = [key for key, item in self.report.items.items() if item['results'] == 'FAIL']
        if self.report.passed:
            self.state.setText('PASS')
            if self.report.can_print:
                self.prompt.setText('功能检测全部通过，可打印标签。')
            elif (self.cfg['mes']['upload'] and not job.cancel.is_set()
                  and not (job.target and job.previous and job.previous.passed)):
                # A retry can complete a failed station. Rechecking a passed row
                # alone must not submit the same station a second time.
                self.start_mes(self.report)
            else:
                self.prompt.setText('屏幕工序全部通过。')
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
        mes_report = report if self.cfg['mes']['upload'] else None

        job = Job(lambda: print_and_record(self.store, report, serial, self.cfg['printer'],
                                           connection, session))

        # A disconnect after the spooler accepted a label must not drop its upload.
        def queue_upload():
            if job.result:
                self.send_data(report.id)
                if mes_report:
                    # Run after the print job's normal finished handler has
                    # released self.job.  This must survive an ADB change
                    # after the spooler accepted the label.
                    QTimer.singleShot(0, lambda: self.start_mes(mes_report))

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

    def start_mes(self, report):
        message = '标签已发送' if report.can_print else '保压后屏幕测试通过'
        self.prompt.setText(message + '，正在上传凯木金 MES…')
        job = Job(lambda: submit_mes(self.store, self.mes_client, report))
        self.launch(job, lambda finished: self.mes_finished(finished, message), require_session=False)

    def update_mes_button(self):
        state = '上传已开' if self.cfg['mes']['upload'] else '上传已关'
        self.mes_button.setText('凯木金 MES 配置 · ' + state)

    def configure_mes(self):
        environment = self.cfg['mes']['environment']
        profile = self.cfg['mes'][environment]
        dialog = MesConfigDialog(self, profile, self.cfg['mes']['upload'])
        if dialog.exec_() != QDialog.Accepted:
            dialog.deleteLater()
            return False
        values = dialog.values()
        try:
            self.cfg['mes'] = save_mes_station(self.config_path, environment, **values)
        except Exception as exc:
            QMessageBox.warning(self, 'MES 配置', str(exc))
            dialog.deleteLater()
            return False
        self.update_mes_button()
        self.mes_client = Mes(self.cfg['mes'])
        self.prompt.setText('凯木金 MES 配置已保存。')
        dialog.deleteLater()
        return True

    def mes_finished(self, job, message):
        if job.error:
            self.prompt.setText('凯木金 MES 上传失败 · ' + job.error)
        else:
            self.prompt.setText(message + '，凯木金 MES 上传成功。')

    def history(self):
        dialog = QDialog(self)
        dialog.resize(950, 490)
        dialog.setWindowTitle('最近 100 次记录 · 双击查看详情')
        layout = QVBoxLayout(dialog)
        grid = table(['时间', 'SN', '工序', '结果', '产测上传', '凯木金 MES'])
        layout.addWidget(grid)
        rows = self.store.recent()
        grid.setRowCount(len(rows))
        for index, (created, sn, mode, passed, sent, mes, raw) in enumerate(rows):
            items = json.loads(raw).get('items', {})
            result = 'PASS' if passed else ('FAIL' if any(v['results'] == 'FAIL' for v in items.values()) else '未完成')
            local = '不适用' if mode == 'screen' else ('未打印' if passed else '仅本地')
            values = [created, sn, STATIONS[mode], result,
                      {None: local, 0: '已打印 · 待补传', 1: '已上传'}[sent], mes or '未过站']
            for column, value in enumerate(values):
                grid.setItem(index, column, QTableWidgetItem(value))

        def details(index, column):
            report = json.loads(rows[index][-1])
            steps = TESTS[report['station']]
            if 'HEADPHONE' in report['items']:
                steps = dict(steps, MIC='录音与回放', HEADPHONE='3.5 mm 耳机接口')
            text = [f"{report['model']}  SN  {report['sn']}"]
            for key, item in report['items'].items():
                text.append(f"{steps.get(key, key)}  {item['results']}  {item['detail']}")
            QMessageBox.information(dialog, '记录详情', '\n'.join(text))

        grid.cellDoubleClicked.connect(details)
        dialog.exec_()
        dialog.deleteLater()

    def closeEvent(self, event):
        if self.job or self.upload or self.wifi_dialog or self.refresh_pending:
            self.statusBar().showMessage('请先停止测试，或等待当前任务结束后关闭窗口。')
            event.ignore()
        else:
            self.timer.stop()
            self.monitor.stop()
            if self.probe:
                self.probe.finished.connect(self.close)
                event.ignore()
                return
            event.accept()
