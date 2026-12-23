from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import ipaddress
import json
import queue
import threading
import time

from PyQt5.QtCore import Qt, QTimer, QUrl, QSize
from PyQt5.QtGui import QColor, QDesktopServices
from PyQt5.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView,
                             QInputDialog, QLabel, QLineEdit, QMainWindow, QMessageBox,
                             QPlainTextEdit, QProgressBar, QPushButton, QSplitter, QTabWidget,
                             QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget)
from ..adapters.discovery import Discovery
from ..adapters.transport import create_transport, is_vsm
from ..adapters.vsm import check_environment, check_platform, manual_device
from ..application.run_service import RunService
from ..domain.models import ITEM_LABELS as ITEMS, STORAGE_KEYS
from ..domain.policies import planned_seconds, validate_plan
from ..domain.time_display import china_time
from ..infrastructure.config import load_config
from ..infrastructure.repository import Repository
from ..infrastructure.accounts import ADMIN_ACCOUNT, AccountRepository, DeviceOccupied, run_account
from .login_dialog import LoginDialog
from .packages_panel import PackagesPanel
from ..infrastructure.local_repository import LocalRepository
from ..infrastructure.report_server import ReportServer
from ..infrastructure.report_view import report_rows
from .plan_dialog import PlanDialog
from .power_confirmation_dialog import PowerConfirmationDialog
from .execution_log_dialog import ExecutionLogDialog
from ..infrastructure.local_logs import application_logger
from .metrics_panel import MetricsPanel
from .device_list_panel import DeviceListPanel, action_icon
from .discovery_dialogs import DeviceSelectionDialog, InterfaceDialog
from .manual_device_dialog import ManualDeviceDialog
from .log_view import LogView
from .styles import STYLE, STATES, status_color
from ..domain.progress import storage_wait_text


class MainWindow(QMainWindow):
    def __init__(self, storage=None):
        super().__init__()
        self.setWindowTitle('主控设备老化工具')
        self.resize(1380, 900)
        self.setMinimumSize(1080, 720)
        self.setStyleSheet(STYLE)
        self.session_version = 0
        self.global_repository = storage or Repository()
        self.account = self.global_repository.local_account
        self.repository = AccountRepository(self.global_repository, self.account)
        self.service = RunService(self.global_repository)
        self.report_server = ReportServer(self.repository)
        self.plan = self.read_plan()
        self.quality_mode = self.account is not None
        self.plan_valid = False
        plan_error = None
        try:
            validate_plan(self.plan)
            self.plan_valid = True
        except (ValueError, KeyError, TypeError) as exc:
            plan_error = str(exc)
        self.devices, self.run_devices, self.statuses = {}, {}, {}
        self.restore_devices_pending = True
        self.history_retry = 0
        self.metric_queries = {}
        self.log_dialogs = {}
        self.jobs, self.work_pool = [], ThreadPoolExecutor(max_workers=4, thread_name_prefix='aging-discovery')
        self.probing, self.job_messages = set(), queue.Queue()
        self.recovering, self.recovery_checked, self.pending_stops = set(), set(), set()
        self.recovery_retry = {}
        self.scan_progress = queue.Queue(maxsize=1)
        self.batch_cancel = None
        self.scanning = False
        self.closing = False
        self.detached = False
        self.power_submitted, self.power_deferred, self.power_stopping = set(), set(), set()
        self.power_dialog = PowerConfirmationDialog(self)
        self.power_dialog.confirmed.connect(self.confirm_battery)
        self.power_dialog.rejected.connect(self.defer_power_confirmation)
        self._build_ui()
        self.update_plan_summary()
        self.discovery = Discovery(local=self.repository.local)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(400)
        self.update_storage_ui()
        self.load_history()
        if plan_error:
            self.log('已读取的计划需要重新配置：' + plan_error)

    def button(self, text, action, layout, role=None):
        button = QPushButton(text)
        if role:
            button.setProperty('role', role)
        button.clicked.connect(action)
        layout.addWidget(button)
        return button

    def header(self, text):
        label = QLabel(text)
        label.setObjectName('sectionHeader')
        return label

    def _build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)
        layout.setContentsMargins(12, 12, 12, 12)
        splitter = QSplitter(Qt.Horizontal)
        layout.addWidget(splitter)

        left = QFrame()
        left.setObjectName('devicePanel')
        left.setMinimumWidth(320)
        left.setMaximumWidth(440)
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 8)
        left_layout.setSpacing(8)
        left_layout.addWidget(self.header('设备列表'))
        scan_row = QHBoxLayout()
        scan_row.setContentsMargins(10, 2, 10, 0)
        self.scan_button = self.button('子网扫描', self.scan, scan_row)
        self.manual_button = self.button('手动添加', self.manual_add, scan_row)
        left_layout.addLayout(scan_row)
        self.scan_label = QLabel('自动识别本机局域网')
        self.scan_label.setObjectName('muted')
        self.scan_label.setContentsMargins(12, 0, 12, 0)
        self.scan_label.setWordWrap(True)
        left_layout.addWidget(self.scan_label)
        self.progress = QProgressBar()
        self.progress.hide()
        left_layout.addWidget(self.progress)
        search_row = QHBoxLayout()
        search_row.setContentsMargins(10, 0, 10, 0)
        self.device_search = QLineEdit()
        self.device_search.setPlaceholderText('搜索 SN / IP')
        self.device_search.setClearButtonEnabled(True)
        self.failed_first = QCheckBox('未通过置顶')
        self.failed_first.setChecked(True)
        self.failed_first.setToolTip('优先显示测试失败、预检未通过、配置校验失败或结果不完整的设备')
        search_row.addWidget(self.device_search, 1)
        search_row.addWidget(self.failed_first)
        left_layout.addLayout(search_row)
        selection_row = QHBoxLayout()
        selection_row.setContentsMargins(10, 0, 10, 0)
        selection_row.setSpacing(5)
        self.button('全选', self.select_all, selection_row, 'secondary')
        self.copy_all_button = self.button('全选复制 SN', self.copy_all_sn, selection_row, 'secondary')
        self.copy_all_button.setToolTip('全选当前搜索结果并按列表顺序复制 SN，每行一个')
        self.button('清空选择', self.clear_selection, selection_row, 'secondary')
        self.button('删除选中', self.remove_selected, selection_row, 'danger')
        for index in range(selection_row.count()):
            selection_row.itemAt(index).widget().setStyleSheet('padding: 7px 4px;')
        left_layout.addLayout(selection_row)
        self.selection_label = QLabel('共 0 台 · 已选 0 台')
        self.selection_label.setObjectName('muted')
        self.selection_label.setContentsMargins(12, 0, 12, 0)
        left_layout.addWidget(self.selection_label)
        self.device_list = DeviceListPanel()
        self.device_search.textChanged.connect(self.device_list.search)
        self.failed_first.toggled.connect(self.device_list.set_failed_first)
        self.device_list.activated.connect(self.show_details)
        self.device_list.activated.connect(self.show_power_confirmation)
        self.device_list.selection_changed.connect(self.update_selection_count)
        self.device_list.remove_requested.connect(lambda ip: self.remove_devices([ip]))
        self.device_list.copied.connect(lambda sn: self.show_toast('已复制 SN：' + sn))
        left_layout.addWidget(self.device_list, 1)
        splitter.addWidget(left)

        workspace = QFrame()
        workspace.setObjectName('workspace')
        right = QVBoxLayout(workspace)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(12)
        mode_row = QHBoxLayout()
        mode_row.addWidget(self.header('老化监控'), 1)
        self.mode_label = QLabel('当前模式：生产模式')
        mode_row.addWidget(self.mode_label)
        self.mode_button = self.button('切换质检模式', self.switch_mode, mode_row, 'secondary')
        self.account_button = QToolButton()
        self.account_button.setObjectName('deviceAction')
        self.account_button.setIcon(action_icon('switch_account'))
        self.account_button.setIconSize(QSize(20, 20))
        self.account_button.setFixedSize(32, 32)
        self.account_button.setToolTip('登录 / 切换账号')
        self.account_button.setAccessibleName('切换账号')
        self.account_button.setCursor(Qt.PointingHandCursor)
        self.account_button.clicked.connect(self.switch_account)
        mode_row.addWidget(self.account_button)
        right.addLayout(mode_row)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(16, 0, 16, 16)
        content_layout.setSpacing(12)
        right.addWidget(content, 1)
        self.device_info = QLabel('请选择设备查看详情')
        self.device_info.setTextFormat(Qt.PlainText)
        self.device_info.setObjectName('deviceInfo')
        self.device_info.setWordWrap(True)
        content_layout.addWidget(self.device_info)
        self.plan_label = QLabel('尚未配置计划 · 请选择老化项目和时长')
        self.plan_label.setObjectName('planSummary')
        self.plan_label.setWordWrap(True)
        content_layout.addWidget(self.plan_label)
        actions = self.actions_layout = QGridLayout()
        actions.setSpacing(8)
        for col in range(6):
            actions.setColumnStretch(col, 1)
        self.action_rows = []
        for specs in [
            [('配置计划', self.configure, None), ('读取设备信息', self.probe_selected, 'secondary'),
             ('开始选中设备', self.start, 'start')],
            [('停止选中设备', self.stop_selected, 'danger'), ('停止全部', self.stop_all, 'danger'),
             ('执行日志', self.open_current_log, 'secondary')]]:
            buttons = []
            for text, action, role in specs:
                # 隐藏按钮也需归属内容区，避免首次显示时短暂成为独立窗口。
                button = QPushButton(text, content)
                if role:
                    button.setProperty('role', role)
                button.clicked.connect(action)
                buttons.append(button)
                if text == '配置计划':
                    self.configure_button = button
                if action == self.start:
                    self.start_button = button
                if text == '读取设备信息':
                    self.probe_button = button
                    button.setToolTip('读取设备 SN、机型、内存、存储和工具状态；开始老化时会自动读取。勾选可批量读取，未勾选时读取当前查看的设备。')
            self.action_rows.append(buttons)
        self.update_action_layout()
        content_layout.addLayout(actions)
        self.tabs = QTabWidget()
        content_layout.addWidget(self.tabs, 1)
        self.metrics = MetricsPanel()
        self.tabs.addTab(self.metrics, '实时曲线')
        history = QWidget()
        history_layout = QVBoxLayout(history)
        history_actions = QHBoxLayout()
        self.button('刷新', self.load_history, history_actions, 'secondary')
        self.button('查看报告', self.open_report, history_actions)
        self.button('执行日志', self.open_history_log, history_actions, 'secondary')
        self.button('批次报告', self.open_batch, history_actions, 'secondary')
        self.button('恢复补采', self.resume, history_actions, 'secondary')
        history_layout.addLayout(history_actions)
        self.statistics = QLabel()
        self.statistics.setObjectName('muted')
        self.statistics.setWordWrap(True)
        history_layout.addWidget(self.statistics)
        self.history = QTableWidget(0, 7)
        self.history.setHorizontalHeaderLabels(['创建时间（北京时间）', 'SN', '连接地址', '状态', '结论', '运行 ID', '质检账号'])
        self.history.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.history.setSelectionMode(QAbstractItemView.SingleSelection)
        self.history.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.history.cellDoubleClicked.connect(lambda *_: self.open_report())
        self.history.setAlternatingRowColors(True)
        self.history.verticalHeader().hide()
        self.history.verticalHeader().setDefaultSectionSize(38)
        self.history.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.history.horizontalHeader().setStretchLastSection(True)
        history_layout.addWidget(self.history)
        self.tabs.addTab(history, '历史记录 / 报告')
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.tabs.addTab(self.detail, '运行详情')
        self.messages = LogView()
        self.tabs.addTab(self.messages, '操作日志')
        if self.repository.local:
            self.packages = PackagesPanel(self)
            self.tabs.addTab(self.packages, '归档与上传')
        footer = QHBoxLayout()
        hint = self.storage_hint = QLabel()
        hint.setObjectName('muted')
        footer.addWidget(hint, 1)
        content_layout.addLayout(footer)
        splitter.addWidget(workspace)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([350, 990])
        self.statusBar().showMessage('就绪')
        self.toast_label = QLabel(root)
        self.toast_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.toast_label.setStyleSheet(
            'background: #323232; color: white; padding: 10px 20px; border-radius: 6px;')
        self.toast_label.hide()
        self.toast_timer = QTimer(self)
        self.toast_timer.setSingleShot(True)
        self.toast_timer.timeout.connect(self.toast_label.hide)

    def show_toast(self, message):
        self.toast_label.setText(message)
        self.toast_label.adjustSize()
        self.toast_label.move(
            max(0, (self.centralWidget().width() - self.toast_label.width()) // 2), 24)
        self.toast_label.raise_()
        self.toast_label.show()
        self.toast_timer.start(3000)

    def log(self, message):
        self.logger.info(message)
        self.messages.appendPlainText(message)
        self.statusBar().showMessage(message, 10000)

    def job(self, function, callback, on_error=None):
        version = self.session_version
        def guarded_callback(result):
            if version == self.session_version:
                callback(result)
        def guarded_error(exc):
            if version == self.session_version:
                (on_error or self.error)(exc)
        self.jobs.append((self.work_pool.submit(function), guarded_callback, guarded_error))

    def found(self, device, recover=True):
        previous_vsm = next((d for d in self.devices.values()
                             if d['sn'] == device['sn'] and is_vsm(d)), None)
        if previous_vsm:
            device = dict(device, ip=previous_vsm['ip'], transport='vsm')
        ip = device['ip']
        previous = self.devices.get(ip)
        if (previous and previous['sn'] != device['sn']
                and (self.service.device_busy(previous['sn']) or previous['sn'] in self.recovering
                     or previous['sn'] in self.pending_stops)):
            self.log('%s 的地址已被其他设备占用，保留原运行；请恢复到正确的设备地址' % ip)
            return
        # DHCP 地址变化时按真实 SN 合并，保留原运行与复选框，避免出现两张卡片。
        for old_ip, previous in list(self.devices.items()):
            if old_ip != ip and previous['sn'] == device['sn']:
                checked = self.device_list.cards[old_ip].check.isChecked()
                was_current = self.device_list.current_ip == old_ip
                device = dict(previous, **device)
                self.devices.pop(old_ip)
                self.device_list.remove(old_ip)
                self.devices[ip] = device
                for run_id, address in list(self.run_devices.items()):
                    if address == old_ip:
                        self.run_devices[run_id] = ip
                self.device_list.upsert(device)
                self.device_list.cards[ip].check.setChecked(checked)
                if was_current:
                    self.device_list.activate(ip)
                self.recovery_checked.discard(device['sn'])
                break
        previous = self.devices.get(ip)
        if previous and previous['sn'] != device['sn']:
            for run_id, address in list(self.run_devices.items()):
                if address == ip:
                    self.run_devices.pop(run_id)
            self.devices[ip] = {}
        new = ip not in self.devices
        self.devices.setdefault(ip, {}).update(device)
        self.device_list.upsert(self.devices[ip])
        self.update_selection_count()
        if new:
            self.log('发现：%s (%s)' % (device.get('sn', ''), ip))
        if recover:
            self.recover_device(self.devices[ip])

    def recover_device(self, device, force=False):
        sn = device['sn']
        if (self.closing or sn in self.recovering
                or device.get('identity_source') in ('hostname', 'unverified')
                or (not force and sn in self.recovery_checked)):
            return
        self.recovering.add(sn)
        self.recovery_checked.add(sn)
        self.recovery_retry.pop(sn, None)
        requested = deepcopy(device)
        account = self.account
        stop_requested = sn in self.pending_stops

        def completed(row):
            self.recovering.discard(sn)
            current = next((d for d in self.devices.values() if d['sn'] == sn), None)
            stop = sn in self.pending_stops
            self.pending_stops.discard(sn)
            if not row or current is None:
                if stop:
                    self.log('%s：没有需要停止的运行' % sn)
                return
            if is_vsm(row) and not is_vsm(current):
                self.found(dict(current, ip=row['ip'], transport='vsm'), recover=False)
                current = self.devices[row['ip']]
            run_id = row['run_id']
            current['run_id'] = run_id
            current['batch_id'] = row['batch_id']
            self.run_devices[run_id] = current['ip']
            # 工作线程可能先于查询回调返回终态，不能再用旧的“老化中”覆盖。
            if run_id not in self.statuses or row['state'] in ('FINISHED', 'BLOCKED'):
                self.statuses[run_id] = json.loads(row['status'])
            ended = self.statuses[run_id]['state'] in ('FINISHED', 'BLOCKED')
            if stop and not ended:
                self.power_stopping.add(run_id)
                if not stop_requested and not self.service.stop(run_id, account=account):
                    self.pending_stops.add(sn)
                    self.recover_device(current, force=True)
            self.device_list.upsert(current)
            self.update_device_card(run_id)
            if self.device_list.current_ip == current['ip']:
                self.show_details(current['ip'])
            action = '原运行已结束' if ended else '正在停止' if stop else '正在恢复连接和补采'
            self.log('%s：已关联原运行 %s，%s' % (sn, run_id, action))
            if not ended and current['ip'] != requested['ip']:
                self.recover_device(current, force=True)
            self.load_history()

        def failed(exc):
            self.recovering.discard(sn)
            if isinstance(exc, DeviceOccupied):
                self.pending_stops.discard(sn)
                # 不在当前账号的活动设备不留在列表中，也不暴露其运行和结果。
                for ip, current in list(self.devices.items()):
                    if current['sn'] == sn:
                        self.devices.pop(ip)
                        for identity, address in list(self.run_devices.items()):
                            if address == ip:
                                self.run_devices.pop(identity)
                                self.statuses.pop(identity, None)
                        self.device_list.remove(ip)
                if not self.devices:
                    self.device_info.setText('请选择设备查看详情')
                    self.metrics.select(None)
                    self.detail.clear()
                self.log('%s：%s' % (sn, exc))
                return
            self.recovery_retry[sn] = time.monotonic() + 10
            self.log('%s：查询/恢复运行失败，将自动重试：%s' % (sn, exc))

        self.job(lambda: self.service.recover_device(requested, account=account, stop=stop_requested), completed, failed)

    def selected(self):
        # 搜索时批量操作仅作用于当前结果，保留隐藏卡片的勾选状态。
        return [self.devices[card.ip] for card in self.device_list.visible_cards()
                if card.ip in self.devices and card.check.isChecked()]

    def update_selection_count(self):
        matched = (' · 匹配 %s 台' % sum(1 for _ in self.device_list.visible_cards())
                   if self.device_list.keyword else '')
        self.selection_label.setText('共 %s 台%s · 已选 %s 台' % (len(self.devices), matched, len(self.selected())))

    def select_all(self):
        if self.batch_cancel is not None:
            return
        self.device_list.set_all_checked(True)

    def copy_all_sn(self):
        if self.batch_cancel is not None:
            return
        serials = [card.serial_number for card in self.device_list.visible_cards() if card.serial_number]
        if not serials:
            self.show_toast('当前列表没有可复制的 SN')
            return
        self.select_all()
        QApplication.clipboard().setText('\n'.join(serials))
        self.show_toast('已复制 %s 个 SN' % len(serials))

    def clear_selection(self):
        if self.batch_cancel is not None:
            return
        self.device_list.set_all_checked(False)

    def remove_selected(self):
        self.remove_devices([device['ip'] for device in self.selected()])

    def remove_devices(self, addresses):
        if self.batch_cancel is not None:
            self.show_toast('请等待新批次提交完成')
            return
        if not addresses:
            self.show_toast('请勾选要删除的设备')
            return
        removed, busy = [], []
        for ip in addresses:
            device = self.devices.get(ip)
            if device is None:
                continue
            run_id = device.get('run_id')
            status = self.statuses.get(run_id, {})
            # 运行和补采中的设备必须先停止；列表删除不操作云端历史数据。
            if (ip in self.probing or device['sn'] in self.recovering or device['sn'] in self.pending_stops
                    or self.service.device_busy(device['sn'])
                    or (run_id and status.get('state') not in ('FINISHED', 'BLOCKED'))):
                busy.append(device.get('sn') or ip)
                continue
            removed.append(device.get('sn') or ip)
            self.devices.pop(ip)
            self.recovery_checked.discard(device['sn'])
            self.recovery_retry.pop(device['sn'], None)
            for identity, address in list(self.run_devices.items()):
                if address == ip:
                    self.run_devices.pop(identity)
            self.device_list.remove(ip)
        if not self.devices:
            self.device_info.setText('请选择设备查看详情')
            self.metrics.select(None)
            self.detail.clear()
        if removed:
            self.log('已从设备列表删除 %s 台：%s；历史记录保留' % (len(removed), '、'.join(removed)))
        if busy:
            self.log('以下设备正在读取信息、运行或补采，请结束后删除：' + '、'.join(busy))
        self.show_toast('已删除 %s 台%s' % (len(removed), '，%s 台正在运行或读取，已保留' % len(busy) if busy else ''))
        self.update_selection_count()

    def manual_add(self):
        if self.repository.local:
            return
        try:
            check_platform()
        except Exception as exc:
            self.error(exc)
            return
        self.manual_button.setEnabled(False)
        self.manual_button.setText('检查 VSM…')
        def failed(exc):
            self.finish_manual_add()
            self.error(exc)
        def ready(_):
            if self.closing:
                self.finish_manual_add()
                return
            dialog = ManualDeviceDialog(self)
            if dialog.exec_() != QDialog.Accepted:
                self.finish_manual_add()
                return
            existing = {device['sn'] for device in self.devices.values()}
            for device in self.devices.values():
                if device['sn'] in dialog.sns:
                    self.recover_device(device, force=True)
            sns = [sn for sn in dialog.sns if sn not in existing]
            if not sns:
                self.finish_manual_add()
                QMessageBox.information(self, '手动添加', '输入的主控均已在设备列表中，已重新检查云端原运行。')
                return
            self.manual_button.setText('验证连接…')
            self.log('正在通过本地 VSM 验证 %s 台主控的连接、SN 和 root 权限' % len(sns))
            version = self.session_version
            def validate():
                devices, errors = [], []
                for sn in sns:
                    if self.closing:
                        break
                    device = manual_device(sn)
                    transport = create_transport(device)
                    try:
                        transport.connect()
                        devices.append(device)
                        self.job_messages.put((version, '%s：VSM 连接成功，已确认 root 权限' % sn))
                    except Exception as exc:
                        errors.append('%s：%s' % (sn, exc))
                    finally:
                        transport.close()
                return devices, errors
            def complete(result):
                self.finish_manual_add()
                devices, errors = result
                # 验证期间可能完成了局域网扫描，按 SN 再次去重。
                known = {device['sn'] for device in self.devices.values()}
                count = 0
                for device in devices:
                    if device['sn'] in known:
                        continue
                    self.found(device)
                    self.device_list.cards[device['ip']].check.setChecked(True)
                    count += 1
                self.log('手动添加完成：成功 %s 台，失败 %s 台' % (count, len(errors)))
                if errors:
                    box = QMessageBox(QMessageBox.Warning, '部分主控无法添加',
                                      '成功添加 %s 台，失败 %s 台。\n%s' %
                                      (count, len(errors), '\n'.join(errors[:5])), parent=self)
                    box.setDetailedText('\n'.join(errors))
                    box.exec_()
            self.job(validate, complete, failed)
        self.job(check_environment, ready, failed)

    def finish_manual_add(self):
        self.manual_button.setText('手动添加')
        self.manual_button.setEnabled(True)

    def scan(self):
        if self.scanning:
            return
        try:
            interfaces = self.discovery.interfaces()
            subnet = interfaces[0]['subnet'] if len(interfaces) == 1 else None
            if len(interfaces) > 1:
                dialog = InterfaceDialog(interfaces, self)
                if dialog.exec_() != QDialog.Accepted:
                    return
                subnet = dialog.subnet()
            self.scanning = True
            self.scan_button.setEnabled(False)
            self.scan_label.setText('正在扫描（自动补查未响应地址）：' + (subnet or '自动识别局域网'))
            self.progress.setRange(0, 0)
            self.progress.show()
            self.log('开始子网扫描：' + (subnet or '自动识别局域网'))
            version = self.session_version
            diagnostics = []
            def progress(scanned, total):
                if version != self.session_version:
                    return
                try:
                    self.scan_progress.put_nowait((scanned, total))
                except queue.Full:
                    try:
                        self.scan_progress.get_nowait()
                    except queue.Empty:
                        pass
                    self.scan_progress.put_nowait((scanned, total))
            def complete(devices):
                self.finish_scan()
                self.scan_label.setText('扫描完成 · 发现 %s 台设备' % len(devices))
                summary = '，'.join(diagnostics)
                self.log('子网扫描完成，发现 %s 台设备。%s' % (len(devices), summary))
                if not devices:
                    QMessageBox.information(self, '扫描结果', '未发现匹配的主控。\n' + summary)
                    return
                dialog = DeviceSelectionDialog(devices, self)
                if dialog.exec_() == QDialog.Accepted:
                    selected = dialog.selected_devices()
                    for device in selected:
                        if any(d['sn'] == device['sn'] and is_vsm(d) for d in self.devices.values()):
                            continue
                        self.found(device)
                        if self.devices.get(device['ip'], {}).get('sn') == device['sn']:
                            self.device_list.cards[device['ip']].check.setChecked(True)
                            self.recover_device(self.devices[device['ip']], force=True)
            def failed(exc):
                self.finish_scan()
                self.scan_label.setText('扫描失败，请重试')
                self.error(exc)
            self.job(lambda: self.discovery.scan(subnet, progress, report=diagnostics.append), complete, failed)
        except Exception as exc:
            self.finish_scan()
            self.error(exc)

    def finish_scan(self):
        self.scanning = False
        self.scan_button.setEnabled(True)
        self.progress.hide()
        while not self.scan_progress.empty():
            try:
                self.scan_progress.get_nowait()
            except queue.Empty:
                break

    def probe(self, device):
        ip = device['ip']
        if ip in self.probing:
            return
        self.probing.add(ip)
        self.update_probe_button()
        self.log('正在读取设备信息：%s (%s)' % (device.get('sn', ''), ip))
        version = self.session_version
        def read():
            transport = self.service.transport_factory(device)
            transport.progress = lambda message: self.job_messages.put((version, '%s：%s' % (ip, message)))
            try:
                return dict(transport.probe(), ip=device['ip'])
            finally:
                transport.close()
        def completed(info):
            self.finish_probe(ip)
            if not info['sn']:
                self.error('设备 /etc/serial-id 为空，不能作为老化设备')
                return
            self.apply_device_info(info)
            size = info.get('memory', {}).get('MemTotal', 0) / 2**30
            self.log('设备信息读取完成：%s (%s)，机型 %s，内存 %.1f GiB' % (info['sn'], ip, info['chip'], size))
            if self.device_list.current_ip == info['ip']:
                self.show_details(info['ip'])
        def failed(exc):
            self.finish_probe(ip)
            self.error('读取 %s 设备信息失败：%s' % (ip, exc))
        self.job(read, completed, failed)

    def apply_device_info(self, info, recover=True):
        previous = next((d for d in self.devices.values() if d['sn'] == info['sn'] and is_vsm(d)), None)
        if previous:
            info = dict(info, ip=previous['ip'], transport='vsm')
        self.found(dict(info, identity_source='serial_id', discovery_note='身份已读取'), recover=recover)
        entry = self.devices[info['ip']]
        entry['hardware_text'] = info['chip'] + ' / ' + info['kernel']
        size = info.get('memory', {}).get('MemTotal', 0) / 2**30
        disks = ', '.join('%s %.1f GiB' % (d['name'], d['size_bytes'] / 2**30) for d in info['disks'])
        entry['storage_text'] = '%.1f GiB / %s' % (size, disks)
        self.device_list.upsert(entry)

    def finish_probe(self, ip):
        self.probing.discard(ip)
        self.update_probe_button()

    def update_probe_button(self):
        self.probe_button.setText('正在读取（%s）' % len(self.probing) if self.probing else '读取设备信息')
        self.probe_button.setEnabled(not self.probing)

    def probe_selected(self):
        devices = self.selected()
        if (not devices and self.device_list.current_ip in self.devices
                and not self.device_list.cards[self.device_list.current_ip].isHidden()):
            devices = [self.devices[self.device_list.current_ip]]
        if not devices:
            QMessageBox.information(self, '读取设备信息', '请先添加设备，再点击设备卡片或勾选需要读取的设备。')
            return
        for device in devices:
            self.probe(device)

    def update_action_layout(self):
        while self.actions_layout.count():
            self.actions_layout.takeAt(0)
        self.configure_button.setVisible(self.quality_mode)
        for row, buttons in enumerate(self.action_rows):
            visible = [button for button in buttons if button is not self.configure_button or self.quality_mode]
            span = 6 // len(visible)
            for col, button in enumerate(visible):
                self.actions_layout.addWidget(button, row, col * span, 1, span)

    @property
    def cloud_admin(self):
        return not self.repository.local and self.account == ADMIN_ACCOUNT

    @property
    def plan_path(self):
        if self.repository.local:
            return self.global_repository.root / 'plan.yaml'
        return None

    def read_plan(self):
        path = self.plan_path
        return load_config(path if path and path.exists() else None)

    def update_storage_ui(self):
        local = self.repository.local
        self.logger = application_logger(self.global_repository.root if local else None)
        self.manual_button.setVisible(not local)
        self.device_list.set_local_mode(local)
        self.mode_button.setVisible(not local)
        self.scan_label.setText('仅支持子网扫描 · 无需外网' if local else '自动识别本机局域网')
        if local:
            self.mode_label.setText('本地老化 · ' + self.account)
            self.start_button.setText('开始新批次')
            self.start_button.setToolTip('停止勾选设备上同账号的旧本地测试，按新计划重新计时，保留历史记录。\n'
                                         '旧版本未区分来源，同账号的旧版云端质检任务也可能被停止。')
            self.storage_hint.setText('仅本机当前账号可见 · 批次结束自动打包 · 前往「归档与上传」手动同步')
            self.packages.bind(self.global_repository)
        else:
            self.storage_hint.setText('云端老化 · 历史和采样摘要保存至 MySQL · 详细日志保存在本机')
        self.log('数据存储：' + self.repository.description)
        self.log('详细日志目录：' + str(self.service.local_logs.root))

    def can_switch_local_account(self):
        if not self.repository.local:
            return False
        if not self.service.busy() and not self.jobs:
            self.packages.check(force=True)
        if self.service.busy() or self.jobs or self.packages.busy or self.closing:
            self.show_toast('请等待当前任务、数据读写和设备操作结束后再切换账号')
            return False
        return True

    def switch_local_account(self):
        if not self.can_switch_local_account():
            return
        dialog = LoginDialog(self)
        dialog.setWindowTitle('本地老化 · 切换账号')
        dialog.username.setText(self.account)
        dialog.username.selectAll()
        if dialog.exec_() != QDialog.Accepted or dialog.account == self.account:
            return
        if not self.can_switch_local_account():
            return
        previous = self.global_repository
        try:
            storage = LocalRepository(dialog.account)
            service = RunService(storage)
        except Exception as exc:
            self.error(exc)
            return
        self.global_repository = storage
        self.service = service
        self.set_account(dialog.account)
        previous.close()

    def switch_mode(self):
        if self.repository.local:
            return
        if self.account is None:
            self.switch_account()
        else:
            if not self.confirm_account_switch():
                return
            self.set_account(None)

    def switch_account(self):
        if self.repository.local:
            self.switch_local_account()
            return
        if not self.confirm_account_switch():
            return
        dialog = LoginDialog(self)
        if self.account is not None:
            dialog.username.setText(self.account)
            dialog.username.selectAll()
        if dialog.exec_() == QDialog.Accepted:
            self.set_account(dialog.account)

    def set_account(self, account):
        view = AccountRepository(self.global_repository, account)
        self.session_version += 1
        self.account = account
        self.quality_mode = account is not None
        self.repository = view
        self.report_server.set_session(self.repository)
        for dialog in list(self.log_dialogs.values()):
            dialog.close()
        self.log_dialogs.clear()
        self.power_dialog.hide()
        self.power_dialog.reset_submission()
        self.power_submitted.clear()
        self.power_deferred.clear()
        self.power_stopping.clear()
        self.recovering.clear()
        self.recovery_checked.clear()
        self.recovery_retry.clear()
        self.pending_stops.clear()
        self.probing.clear()
        self.scanning = False
        self.progress.hide()
        self.scan_button.setEnabled(True)
        self.manual_button.setEnabled(True)
        self.manual_button.setText('手动添加')
        self.update_probe_button()
        self.devices.clear()
        self.run_devices.clear()
        self.statuses.clear()
        # clear 仅在整个列表清空后通知选择变化，避免逐张删除时读取残留设备。
        self.device_list.clear()
        self.device_search.clear()
        self.metrics.clear()
        self.metric_queries.clear()
        self.statistics.clear()
        self.toast_label.hide()
        self.history.setRowCount(0)
        self.history_loading = False
        self.restore_devices_pending = True
        self.history_retry = 0
        self.detail.clear()
        self.messages.setPlainText('')
        self.messages.search.clear()
        self.device_info.setText('请选择设备查看详情')
        # 后台运行继续使用原计划与原账号；切换回来可恢复本机正在控制的卡片。
        controls = self.service.session_controls(account)
        for run_id, device, status in controls:
            # 收尾补采线程可能仍在运行，但已结束的测试不属于自动恢复的设备列表。
            if status.get('state') in ('FINISHED', 'BLOCKED'):
                continue
            self.found(dict(device, run_id=run_id, batch_id=self.service.batch_for_run(run_id)), recover=False)
            self.run_devices[run_id] = device['ip']
            self.statuses[run_id] = status
            self.update_device_card(run_id)
        self.update_action_layout()
        mode = ('管理员 · admin' if account == ADMIN_ACCOUNT else
                '质检模式 · ' + account if account else '生产模式')
        self.mode_label.setText('当前模式：' + mode)
        self.mode_button.setText('切换生产模式' if self.quality_mode else '切换质检模式')
        self.update_storage_ui()
        if not self.quality_mode or self.repository.local:
            try:
                self.reload_plan()
            except Exception as exc:
                self.error(exc)
        self.log('已切换为' + self.mode_label.text())
        self.load_history()

    def confirm_account_switch(self):
        blockers = self.service.account_switch_blockers()
        if (self.scanning or self.probing
                or not self.manual_button.isEnabled()):
            blockers.append(('设备连接/发现', '处理中'))
        if not blockers:
            return True
        details = '\n'.join('%s：%s' % (sn, STATES.get(state, state)) for sn, state in blockers[:8])
        dialog = QMessageBox(QMessageBox.Warning, '操作仍在进行',
            '以下任务或设备操作仍在进行：\n\n' + details +
            '\n\n继续切换账号后，这些后台任务会继续运行。是否继续？',
            QMessageBox.Yes | QMessageBox.Cancel, self)
        dialog.button(QMessageBox.Yes).setText('确认继续')
        dialog.button(QMessageBox.Cancel).setText('取消')
        answer = dialog.exec_()
        return answer == QMessageBox.Yes

    def reload_plan(self):
        self.plan_valid = False
        self.plan_label.setText('配置文件无效，请由质检人员检查计划')
        self.plan = self.read_plan()
        validate_plan(self.plan)
        self.plan_valid = True
        self.update_plan_summary()

    def configure(self):
        if not self.quality_mode:
            return
        dialog = PlanDialog(self.plan, self, self.plan_path)
        if dialog.exec_():
            self.plan = dialog.plan
            self.plan_valid = True
            self.update_plan_summary()
            self.log('计划已保存，下次启动自动恢复')

    def update_plan_summary(self):
        if self.plan_valid:
            selected = ', '.join(ITEMS[k] for k, v in self.plan['items'].items() if v['enabled'])
            self.plan_label.setText('老化柜：%s · 项目：%s · 并行计划约 %.0f 分钟（另计人工等待）' %
                                    (self.plan.get('environment', {}).get('cabinet_id') or '未填写',
                                     selected, planned_seconds(self.plan) / 60))

    def start(self):
        try:
            devices = self.selected()
            if not devices:
                raise ValueError('请勾选要运行的设备')
            if any(device['ip'] in self.probing for device in devices):
                raise ValueError('所选设备正在读取信息，请等待完成后开始老化')
            if any(device['sn'] in self.recovering or device['sn'] in self.recovery_retry for device in devices):
                raise ValueError('正在核对所选设备的原运行，请等待恢复完成后操作')
            if not self.quality_mode:
                self.reload_plan()
            if not self.plan_valid:
                self.configure()
                if not self.plan_valid:
                    return
            devices = deepcopy(devices)
            if not self.repository.local:
                self.batch_started(devices, self.service.start(devices, self.plan, account=self.account))
                return
            if self.batch_cancel is not None or self.closing:
                return
            if self.scanning:
                raise ValueError('请等待子网扫描完成后再启动新批次')
            plan, account = deepcopy(self.plan), self.account
            cancel = self.batch_cancel = threading.Event()
            self.start_button.setEnabled(False)
            self.start_button.setText('正在准备新批次…')
            self.scan_button.setEnabled(False)
            self.device_list.setEnabled(False)
            self.device_search.setEnabled(False)
            self.copy_all_button.setEnabled(False)
            self.log('准备新批次，正在检查并停止所选 %s 台设备上的旧测试' % len(devices))

            def reset():
                self.batch_cancel = None
                self.start_button.setEnabled(True)
                self.start_button.setText('开始新批次')
                self.scan_button.setEnabled(True)
                self.device_list.setEnabled(True)
                self.device_search.setEnabled(True)
                self.copy_all_button.setEnabled(True)

            def started(ids):
                reset()
                if cancel.is_set():
                    for run_id in ids:
                        self.service.stop(run_id, account=account)
                self.batch_started(devices, ids, cancelled=cancel.is_set())

            def failed(exc):
                reset()
                if cancel.is_set():
                    self.log('已取消启动新批次')
                else:
                    self.error(exc)

            self.job(lambda: self.service.start(devices, plan, account=account, cancel=cancel), started, failed)
        except Exception as exc:
            self.error(exc)

    def batch_started(self, devices, ids, cancelled=False):
        for run_id, device in zip(ids, devices):
            for old_id, address in list(self.run_devices.items()):
                if address == device['ip']:
                    self.run_devices.pop(old_id)
            self.run_devices[run_id] = device['ip']
            self.devices[device['ip']]['run_id'] = run_id
            self.devices[device['ip']]['batch_id'] = self.service.batch_for_run(run_id)
            self.statuses.setdefault(run_id, {'state': 'PREFLIGHT', 'items': {}, 'result': None})
            self.update_device_card(run_id)
            if self.device_list.current_ip == device['ip']:
                self.show_details(device['ip'])
            self.device_list.cards[device['ip']].check.setChecked(False)
        self.update_selection_count()
        self.load_history()
        if cancelled:
            self.log('新批次已提交，已请求停止该批次的 %s 台设备' % len(ids))
        else:
            self.log('已提交 %s 台设备，正在检查环境并自动部署缺失依赖，完成后开始老化' % len(ids))

    def stop_selected(self):
        if self.batch_cancel is not None:
            self.batch_cancel.set()
            self.log('正在取消启动新批次')
            return
        devices = self.selected()
        if not devices:
            self.show_toast('请勾选需要停止的设备')
            return
        self.stop_devices(devices)
        self.refresh_power_confirmation()
        self.log('已请求停止选中设备，无法通信时仅在工具中结束任务')

    def stop_devices(self, devices):
        for device in devices:
            run_id = device.get('run_id')
            if self.statuses.get(run_id, {}).get('state') in ('FINISHED', 'BLOCKED'):
                continue
            if run_id and self.service.stop(run_id, account=self.account):
                self.power_stopping.add(run_id)
                self.update_device_card(run_id)
            elif device.get('identity_source') in ('hostname', 'unverified'):
                self.log('%s：需先读取设备信息确认真实 SN，再恢复并停止原运行' % device['sn'])
            else:
                if run_id:
                    self.power_stopping.add(run_id)
                    self.update_device_card(run_id)
                self.pending_stops.add(device['sn'])
                self.recover_device(device, force=True)

    def stop_all(self):
        if self.batch_cancel is not None:
            self.batch_cancel.set()
        self.service.shutdown(account=self.account)
        self.stop_devices(list(self.devices.values()))
        self.power_stopping.update(self.run_devices)
        self.refresh_power_confirmation()
        self.log('已请求停止当前模式可操作的全部活动运行，无法通信时仅在工具中结束任务')

    def waiting_power_confirmations(self):
        waiting = {}
        for run_id, ip in self.run_devices.items():
            device = self.devices.get(ip, {})
            status = self.statuses.get(run_id, {})
            item = status.get('items', {}).get('battery')
            b = status.get('battery', {})
            if (self.closing or run_id in self.power_stopping or device.get('run_id') != run_id
                    or status.get('state') not in ('RUNNING', 'WAIT_OPERATOR', 'RECONNECTING')
                    or item is None or item.get('result') is not None or b.get('state') != 'WAIT_OPERATOR'
                    or b.get('confirmed')
                    or b.get('phase') not in ('charge', 'discharge') or not isinstance(b.get('index'), int)):
                continue
            local_batch = self.service.batch_for_run(run_id)
            waiting[(run_id, b['phase'], b['index'])] = {'sn': device.get('sn'), 'ip': ip,
                'batch_id': local_batch or device.get('batch_id') or run_id,
                'pending': run_id in self.power_submitted and local_batch is not None
                           and not status.get('reconnect_paused'),
                'connection_error': status.get('connection_error', '')}
        return waiting

    def refresh_power_confirmation(self):
        waiting = self.waiting_power_confirmations()
        self.power_deferred.intersection_update(waiting)
        entries = waiting
        self.power_dialog.set_entries(entries)
        if not entries:
            self.power_dialog.hide()
        elif any(key not in self.power_deferred for key in entries) and not self.power_dialog.isVisible():
            self.power_dialog.show()
            self.power_dialog.raise_()

    def defer_power_confirmation(self):
        self.power_deferred.update(self.power_dialog.entries)

    def show_power_confirmation(self, ip):
        for key, device in self.waiting_power_confirmations().items():
            if device['ip'] == ip:
                self.power_deferred.discard(key)
        self.refresh_power_confirmation()

    def confirm_battery(self):
        waiting = self.waiting_power_confirmations()
        batch_id = self.power_dialog.selected_batch()
        waiting = {key: value for key, value in waiting.items()
                   if value['batch_id'] == batch_id and not value['pending']}
        if not waiting or batch_id in self.power_dialog.submitting:
            self.refresh_power_confirmation()
            return
        run_id = next(iter(waiting))[0]
        account = self.account
        self.power_dialog.set_submitting(batch_id, True, '正在接回所选批次的原任务，请稍候。')

        def completed(result):
            submitted = result['submitted']
            self.power_submitted.update(submitted)
            for submitted_id in submitted:
                self.update_device_card(submitted_id)
            message = '批次 %s：已登记 %s 台电源确认，等待连接和设备响应；同批稍晚准备完成的设备自动沿用确认' % (batch_id[:8], len(submitted))
            if result['errors']:
                message += '。部分设备未能恢复，请检查后重试：' + '；'.join(result['errors'].values())
            self.power_dialog.set_submitting(batch_id, False, message)
            self.log(message)
            self.refresh_power_confirmation()

        def failed(exc):
            message = '电源确认未完成：' + str(exc)
            self.power_dialog.set_submitting(batch_id, False, message)
            self.log(message)
            self.refresh_power_confirmation()

        self.job(lambda: self.service.confirm_batch(run_id, account=account, batch_id=batch_id), completed, failed)

    @staticmethod
    def battery_hint(status, confirmation_pending=False):
        b = status.get('battery', {})
        item = status.get('items', {}).get('battery')
        if item is None or item.get('result') is not None or status.get('state') in ('FINISHED', 'BLOCKED', 'STOPPING'):
            return ''
        if b.get('state') == 'WAIT_OPERATOR':
            if confirmation_pending:
                return '电池：电源确认已提交，等待设备响应'
            operation = '接入适配器' if b.get('phase') == 'charge' else '拔除适配器并接好放电负载'
            return '电池：请%s，在电源确认弹窗中确认；点击设备卡片可重新打开弹窗' % operation
        if b.get('state') == 'RUNNING':
            phase = '充电' if b.get('phase') == 'charge' else '放电'
            operation = '接入适配器' if b.get('phase') == 'charge' else '拔除适配器并接好放电负载'
            current = status.get('latest', {}).get('battery', {}).get('current_ma')
            value = '当前 %s mA，' % current if current is not None else ''
            return '电池：%s阶段计时中；请%s；%s本次测试无需再次确认' % (phase, operation, value)
        return ''

    def update_device_card(self, run_id):
        ip = self.run_devices.get(run_id)
        if ip not in self.device_list.cards:
            return
        status = self.statuses.get(run_id, {})
        if not status:
            return
        if (run_id in self.power_stopping or status.get('stop_pending')) and status['state'] not in ('FINISHED', 'BLOCKED'):
            status = dict(status, state='STOPPING')
        reason = status.get('storage_error') or status.get('error') or status.get('connection_error') or status.get('safety_stop') or status.get('environment_message') or ''
        latest = status.get('latest', {})
        temps = list(latest.get('temperature_c', {}).values())
        remaining = ', '.join('%s %.0fm' % (ITEMS.get(key, key), max(0, item.get('planned_s', 0) - item.get('effective_s', 0)) / 60)
                              for key, item in status.get('items', {}).items() if item.get('result') is None)
        if status['state'] == 'BLOCKED':
            live = status.get('error') or reason or '预检未通过，请查看执行日志'
        elif status['state'] in ('DEPLOYING', 'READY', 'RECONNECTING', 'CONFIG_MISMATCH', 'PREFLIGHT'):
            live = reason or '正在检查老化环境'
        elif not latest:
            live = reason or ('等待首次采样' if status['state'] in ('RUNNING', 'WAIT_OPERATOR') else '')
        else:
            temperature = ('%.1f℃' % max(temps)) if temps else '温度未采到'
            busy = latest.get('cpu', {}).get('busy_pct')
            busy_text = ('%.1f%%' % busy) if busy is not None else '未采到'
            live = 'CPU %s · %s\n%s' % (busy_text, temperature, remaining)
        if not latest:
            probe = (status.get('hardware') or {}).get('temperatures')
            if probe:
                live += '\n启动前探测温度 %.1f℃' % max(probe.values())
        if status.get('interruption'):
            live += '\n' + status['interruption']['reason']
        for key, item in status.get('items', {}).items():
            if item.get('result') in ('FAIL', 'INCOMPLETE', 'BLOCKED'):
                live += '\n%s %s：%s' % (ITEMS.get(key, key), item['result'], item.get('stop_reason') or '未提供具体原因')
        if status.get('storage_error') and status['storage_error'] != live.split('\n')[0]:
            live += '\n' + status['storage_error']
        battery = status.get('battery', {})
        pending = (run_id in self.power_submitted and self.service.batch_for_run(run_id) is not None
                   and not status.get('reconnect_paused') and battery.get('state') == 'WAIT_OPERATOR'
                   and not battery.get('confirmed') and status.get('items', {}).get('battery', {}).get('result') is None)
        hint = self.battery_hint(status, pending)
        if hint:
            live += '\n' + hint
        for key in STORAGE_KEYS:
            storage = status.get('items', {}).get(key, {})
            progress = storage.get('storage_progress', {})
            for value in progress.values():
                suffix = ''
                if value['pending']:
                    suffix = '，当前轮已中断' if storage.get('result') is not None else '，当前轮读写校验中'
                elif storage.get('result') is None:
                    suffix = '，' + storage_wait_text(storage, value)
                if storage.get('result'):
                    suffix += '，' + storage['result']
                    if value.get('cleanup'):
                        suffix += '，进程' + ('已回收' if value['cleanup'].get('confirmed') else '回收未确认')
                    if value.get('file_cleanup'):
                        suffix += '，临时文件' + ('已清理' if value['file_cleanup'].get('removed') else '未清理')
                live += '\n%s %s：已完成 %s/%s 轮%s' % (ITEMS[key], value['directory'], value['completed_rounds'],
                          value['planned_rounds'], suffix)
        self.device_list.cards[ip].update_status(status, live, confirmation_pending=pending)

    def show_details(self, ip=None):
        ip = ip or self.device_list.current_ip
        device = self.devices.get(ip)
        if device:
            run_id = device.get('run_id')
            self.metrics.select(run_id)
            self.load_metrics(run_id)
            status = self.statuses.get(device.get('run_id'), device)
            state = status.get('result') or STATES.get(status.get('state'), status.get('state', '待配置'))
            self.device_info.setText('SN: %s    连接: %s    状态: %s' % (device.get('sn', '待读取'), ip, state))
            hint = self.battery_hint(status)
            if hint:
                self.device_info.setText(self.device_info.text() + '\n' + hint)
            self.detail.setPlainText(json.dumps(status, ensure_ascii=False, indent=2))

    def load_metrics(self, run_id):
        """按需从当前账号的仓储补齐曲线。"""
        if not run_id or self.closing:
            return
        query = self.metric_queries.setdefault(run_id, {'after_seq': 0, 'next_at': 0})
        if query.get('loading') or query.get('complete') or time.monotonic() < query['next_at']:
            return
        query['loading'] = True
        self.metrics.set_message(run_id, '读取采样…')
        # 固定仓储视图，避免工作线程执行期间切换账号后读到新会话的数据。
        repository, after_seq = self.repository, query['after_seq']
        def fetch():
            row = repository.get(run_id)
            snapshot = json.loads(row['snapshot'])
            records, cursor = [], after_seq
            while True:
                page = repository.records(run_id, kind='metric', after_seq=cursor, limit=1000)
                records.extend(page)
                if page:
                    cursor = page[-1]['seq']
                if len(page) < 1000:
                    break
            return row, records, cursor, snapshot.get('max_sample_gap_s', 120)
        def complete(result):
            row, records, cursor, gap_limit = result
            self.metrics.load_history(run_id, records, gap_limit)
            query.update(loading=False, after_seq=cursor, next_at=time.monotonic() + 10,
                         complete=row['state'] in ('FINISHED', 'BLOCKED') and bool(row['sync_complete']))
            query.pop('error', None)
            self.metrics.set_message(run_id, '')
        def failed(exc):
            query.update(loading=False, next_at=time.monotonic() + 10)
            if query.get('error') != str(exc):
                self.log('曲线读取失败：' + str(exc))
            query['error'] = str(exc)
            self.metrics.set_message(run_id, '采样读取失败，重试中')
        self.job(fetch, complete, failed)

    def load_history(self):
        if getattr(self, 'history_loading', False):
            self.history_reload = True
            return
        self.history_loading = True
        self.history_reload = False
        self.history_retry = 0
        def complete(rows):
            self.history_loading = False
            self._show_history(rows)
            if self.restore_devices_pending:
                self.restore_history_devices(rows)
                self.restore_devices_pending = False
            elif self.cloud_admin:
                # 管理员刷新只读取云端数据，不为查看状态创建监控线程。
                for row in rows:
                    run_id = row['run_id']
                    if run_id in self.run_devices and not self.service.device_busy(row['sn']):
                        self.statuses[run_id] = json.loads(row['status'])
                        self.update_device_card(run_id)
                        if self.device_list.current_ip == self.run_devices[run_id]:
                            self.show_details(self.device_list.current_ip)
            if self.history_reload:
                self.load_history()
        def failed(exc):
            self.history_loading = False
            self.statistics.setText('读取历史失败：' + str(exc))
            if self.restore_devices_pending:
                self.history_retry = time.monotonic() + 10
        self.job(lambda: report_rows(self.repository), complete, failed)

    def restore_history_devices(self, rows):
        """自动接回 VSM 和本机控制过的局域网运行。管理员仅展示云端卡片。"""
        known = {device['sn'] for device in self.devices.values()}
        restored = []
        for row in rows:  # Repository 按创建时间倒序；同一 SN 只检查最新记录。
            if row['sn'] in known:
                continue
            known.add(row['sn'])
            if row['state'] in ('FINISHED', 'BLOCKED'):
                continue
            if not is_vsm(row) and (self.cloud_admin or row['ip'] in self.devices
                                    or not self.service.local_logs.has_context(row['run_id'])):
                continue
            status = json.loads(row['status'])
            status.setdefault('state', row['state'])
            status.setdefault('result', row['result'])
            if status['state'] in ('FINISHED', 'BLOCKED'):
                continue
            device = {'sn': row['sn'], 'ip': row['ip'], 'run_id': row['run_id'], 'batch_id': row['batch_id'],
                      'identity_source': 'serial_id', 'discovery_note': '正在核对原运行'}
            if is_vsm(row):
                device['transport'] = 'vsm'
            else:
                device.update(transport='ssh', port=row.get('port', 22))
            if not self.cloud_admin and (status.get('run_id') or status.get('launch_requested')):
                status.update(state='RECONNECTING', connection_error='正在重新获取设备状态')
            self.found(device, recover=False)
            self.run_devices[row['run_id']] = device['ip']
            self.statuses[row['run_id']] = status
            self.metrics.update_status(row['run_id'], status)
            self.update_device_card(row['run_id'])
            # 管理员可以查看活动卡片，但仍需在历史记录中手动接回连接。
            if not self.cloud_admin:
                restored.append(device)
        if self.device_list.current_ip is not None:
            self.show_details(self.device_list.current_ip)
        self.update_selection_count()
        for device in restored:
            self.recover_device(device)

    def _show_history(self, rows):
        selected = self.history.item(self.history.currentRow(), 5)
        selected_id = selected.text() if selected else None
        counts = {}
        for row in rows:
            key = row['result'] or '未结束'
            counts[key] = counts.get(key, 0) + 1
        self.statistics.setText('总计 %s · %s' % (len(rows), ' · '.join('%s %s' % item for item in counts.items())))
        self.history.setRowCount(len(rows))
        current = 0
        for index, row in enumerate(rows):
            values = [china_time(row['created_at']), row['sn'], row['ip'], row['state'], row['result'] or '', row['run_id'], run_account(row) or 'None']
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(STATES.get(value, value) or '') if col == 3 else str(value or ''))
                if col == 5:
                    batch_id = row.get('batch_id')
                    if batch_id:
                        item.setData(Qt.UserRole, batch_id)
                        item.setToolTip('批次 ' + batch_id)
                if col in (3, 4):
                    item.setForeground(QColor(status_color(value)))
                self.history.setItem(index, col, item)
            if row['run_id'] == selected_id:
                current = index
        if rows:
            self.history.setCurrentCell(current, 0)

    def _history_item(self):
        item = self.history.item(self.history.currentRow(), 5)
        if item is None:
            raise ValueError('请先选择一条历史记录')
        return item

    def history_id(self):
        return self._history_item().text()

    def open_report(self):
        try:
            self._open_report_url('run', self.history_id())
        except Exception as exc:
            self.error(exc)

    def _open_report_url(self, kind, identity):
        url = QUrl(self.report_server.url(kind, identity))
        if not QDesktopServices.openUrl(url):
            raise RuntimeError('无法打开报告，请检查系统默认浏览器设置。')
        self.statusBar().showMessage('正在浏览器中打开报告，请保持老化工具运行。', 6000)

    def open_current_log(self):
        try:
            device = self.devices.get(self.device_list.current_ip, {})
            if not device.get('run_id'):
                raise ValueError('请先点击一台已开始老化的设备，或在历史记录中选择运行')
            self.open_log(device['run_id'])
        except Exception as exc:
            self.error(exc)

    def open_history_log(self):
        try:
            self.open_log(self.history_id())
        except Exception as exc:
            self.error(exc)

    def open_log(self, run_id):
        self.repository.get(run_id)
        if run_id not in self.log_dialogs:
            dialog = ExecutionLogDialog(self.repository, run_id, self.report_server, self, self.service.local_logs)
            self.log_dialogs[run_id] = dialog
            dialog.finished.connect(lambda: self.log_dialogs.pop(run_id, None))
        dialog = self.log_dialogs[run_id]
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def open_batch(self):
        try:
            batch_id = self._history_item().data(Qt.UserRole)
            if not batch_id:
                raise ValueError('该记录缺少批次编号，请刷新历史记录')
            self._open_report_url('batch', batch_id)
        except Exception as exc:
            self.error(exc)

    def resume(self):
        try:
            run_id = self.history_id()
            row = self.repository.get(run_id)
            if row['sync_complete']:
                raise ValueError('这条运行已结束且数据已同步，无需恢复补采')
            if self.repository.local:
                device = next((d for d in self.devices.values() if d['sn'] == row['sn']
                               and d.get('identity_source') == 'serial_id'), None)
                if not device:
                    raise ValueError('请先子网扫描并确认该设备的 SN，再恢复补采')
                address = device['ip']
            elif is_vsm(row):
                check_platform()
                device = manual_device(row['sn'])
                address = device['ip']
            else:
                address, accepted = QInputDialog.getText(self, '恢复设备连接', '当前设备 IPv4（IP 变化时可修改，重连后核验真实身份）', text=row['ip'])
                if not accepted:
                    return
                address = str(ipaddress.IPv4Address(address.strip()))
                device = {'ip': address, 'sn': row['sn']}
            self.service.resume(run_id, device=device, account=self.account)
            self.recovery_checked.add(device['sn'])
            self.found(dict(device, run_id=run_id, batch_id=row['batch_id']))
            self.run_devices[run_id] = address
            self.statuses[run_id] = json.loads(row['status'])
            self.update_device_card(run_id)
            self.log('正在恢复补采：' + run_id)
        except Exception as exc:
            self.error(exc)

    def error(self, error):
        self.log(str(error))
        QMessageBox.warning(self, '操作未完成', str(error))

    def tick(self):
        if self.repository.local:
            self.packages.check(force=self.closing and not self.service.busy() and not self.jobs)
        if (not self.closing and self.restore_devices_pending and self.history_retry
                and time.monotonic() >= self.history_retry):
            self.load_history()
        for sn, due in list(self.recovery_retry.items()):
            if not self.closing and time.monotonic() >= due:
                device = next((d for d in self.devices.values() if d['sn'] == sn), None)
                if device:
                    self.recover_device(device, force=True)
                else:
                    self.recovery_retry.pop(sn, None)
        while True:
            try:
                version, message = self.job_messages.get_nowait()
                if version == self.session_version:
                    self.log(message)
            except queue.Empty:
                break
        if self.scanning:
            try:
                scanned, total = self.scan_progress.get_nowait()
                self.progress.setRange(0, total)
                self.progress.setValue(scanned)
                self.progress.setFormat('已扫描 %v / %m')
            except queue.Empty:
                pass
        for future, callback, on_error in list(self.jobs):
            if future.done():
                self.jobs.remove((future, callback, on_error))
                try:
                    callback(future.result())
                except Exception as exc:
                    (on_error or self.error)(exc)
        changed = False
        while True:
            try:
                run_id, status = self.service.events.get_nowait()
            except queue.Empty:
                break
            if not self.service.visible(run_id, self.account):
                continue
            previous = self.statuses.get(run_id, {})
            self.statuses[run_id] = status
            self.metrics.update_status(run_id, status)
            ip = self.run_devices.get(run_id)
            if ip in self.devices:
                reason = status.get('local_log_error') or status.get('storage_error') or status.get('error') or status.get('connection_error') or status.get('safety_stop') or status.get('environment_message') or ''
                previous_reason = previous.get('local_log_error') or previous.get('storage_error') or previous.get('error') or previous.get('connection_error') or previous.get('safety_stop') or previous.get('environment_message') or ''
                if (status['state'], reason) != (previous.get('state'), previous_reason):
                    self.log('%s：%s %s' % (self.devices[ip]['sn'], STATES.get(status['state'], status['state']), reason))
                    if is_vsm(self.devices[ip]) and status['state'] == 'BLOCKED' and status.get('error'):
                        self.error('%s：%s' % (self.devices[ip]['sn'], status['error']))
                if status.get('battery', {}).get('confirmed') and not previous.get('battery', {}).get('confirmed'):
                    self.log('%s：设备已收到电源确认，电池老化开始计时' % self.devices[ip]['sn'])
                if (status.get('reconnect_paused') and status.get('battery', {}).get('state') == 'WAIT_OPERATOR'
                        and not status.get('battery', {}).get('confirmed')
                        and status.get('items', {}).get('battery', {}).get('result') is None):
                    self.power_submitted.discard(run_id)
                    batch_id = self.service.batch_for_run(run_id) or self.devices[ip].get('batch_id') or run_id
                    self.power_dialog.set_submitting(batch_id, False,
                        '电源确认尚未送达设备：%s；检查连接权限后可重新点击确认。' % reason)
                if status.get('hardware') and status['hardware'] != previous.get('hardware'):
                    self.apply_device_info(dict(status['hardware'], ip=ip), recover=False)
                self.update_device_card(run_id)
                if self.device_list.current_ip == ip:
                    self.show_details(ip)
            changed = True
        if changed:
            self.load_history()
        self.load_metrics(self.metrics.selected_run)
        self.refresh_power_confirmation()
        if self.closing and not self.detached and not self.service.busy(account=self.account):
            self.detached = True
            self.service.shutdown(detach=True)
        if self.closing and not self.service.busy() and not self.jobs:
            self.close()

    def closeEvent(self, event):
        if self.service.busy(account=self.account) and not self.closing:
            box = QMessageBox(self)
            box.setWindowTitle('设备仍在运行')
            message = '关闭前选择如何处理当前模式可操作的设备运行。离线时仅在工具中结束任务，设备端停止无法确认。'
            if not self.cloud_admin and not self.repository.local:
                message += '其他账号的设备继续运行。'
            box.setText(message)
            stop = box.addButton('停止并等待', QMessageBox.AcceptRole)
            detach = box.addButton('设备继续，退出后可恢复补采', QMessageBox.DestructiveRole)
            cancel = box.addButton('取消', QMessageBox.RejectRole)
            box.exec_()
            if box.clickedButton() == cancel:
                event.ignore()
                return
            self.closing = True
            self.refresh_power_confirmation()
            self.detached = box.clickedButton() == detach
            self.service.shutdown(detach=self.detached, account=self.account)
        if self.batch_cancel is not None:
            self.batch_cancel.set()
        if not self.service.busy(account=self.account):
            self.detached = True
            self.service.shutdown(detach=True)
        if self.repository.local and not self.service.busy() and not self.jobs:
            self.packages.check(force=True)
        if self.service.busy() or self.jobs:
            self.closing = True
            self.log('正在结束控制线程，请稍候。')
            event.ignore()
            return
        self.timer.stop()
        for dialog in list(self.log_dialogs.values()):
            dialog.close()
        self.report_server.close()
        if self.repository.local:
            self.global_repository.close()
        self.service.shutdown(detach=True)
        self.work_pool.shutdown(wait=False)
        event.accept()
