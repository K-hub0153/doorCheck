"""POS aging station. Discovered devices and selection belong to this window only."""
import shutil
import sys
from pathlib import Path
from threading import Event

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout,
                             QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox,
                             QProgressBar, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from src.utils.paths import get_app_dir
from .config import ITEMS, MINUTES, load_plan, save_plan, selected_items
from .controller import Controller, Task
from .dialogs import ArchiveDialog, LoginDialog, PlanDialog
from .discovery import interfaces, scan
from .history import History


def grid(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(58)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.horizontalHeader().setStretchLastSection(True)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(QAbstractItemView.NoSelection)
    table.setAlternatingRowColors(True)
    return table


def line(layout, *items):
    row = QHBoxLayout()
    for item in items:
        if item is None:
            row.addStretch()
        else:
            row.addWidget(QLabel(item) if isinstance(item, str) else item)
    layout.addLayout(row)


def duration(seconds):
    return f'{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}'


class RunProgress(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(2)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setFormat('老化进度 %p%')
        self.timing = QLabel()
        self.timing.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.bar)
        layout.addWidget(self.timing)

    def display(self, data, items):
        elapsed, total = data.get('elapsed', 0), data['seconds']
        percent = 100 if data['state'] == 'PASS' else min(99, max(0, elapsed * 100 // total))
        self.bar.setValue(percent)
        self.timing.setText(f'{duration(elapsed)} / {duration(total)}')
        self.setToolTip('、'.join(ITEMS[key] for key in items) +
                        '\n按设备回传的已运行时间更新，断线时保留最近值，全部通过后显示 100%。')


def metrics(data, items):
    if not data.get('run'):
        return ['—'] * len(ITEMS)
    values = {}
    if 'threads' in data:
        values['cpu'] = f"{data['threads']} 线程"
    if 'mib' in data:
        values['ddr'] = f"{data['mib']} MiB"
    if 'packets' in data:
        values['wifi'] = f"{data['packets'] / 16:.2f} MiB"
    if 'frames' in data:
        values['screen'] = f"{data['frames']} 次"
    return [values.get(key, '等待回传') if key in items else '未选' for key in ITEMS]


def fill(table, row, values, offset=0):
    for col, value in enumerate(values, offset):
        text = str(value)
        cell = QTableWidgetItem(text)
        cell.setToolTip(text)
        cell.setForeground(QColor({'PASS': '#087753', 'FAIL': '#c5332c', '离线': '#c5332c',
                                   '运行中': '#1767c4'}.get(text, '#203655')))
        table.setItem(row, col, cell)


class AgingWindow(QMainWindow):
    found = pyqtSignal(dict)
    progress = pyqtSignal(int, int, int)
    scanned = pyqtSignal(object, str)

    def __init__(self, account):
        super().__init__()
        self.setWindowTitle('POS 整机老化工具')
        self.resize(1240, 710)
        self.setStyleSheet("""
            QMainWindow, QDialog {background:#f4f7fb;}
            QLabel, QCheckBox {color:#203655;}
            QLineEdit, QComboBox, QProgressBar, QPushButton, QSpinBox {padding:7px 10px; border-radius:5px;
                border:1px solid #c9d5e3; background:white; color:#203655;}
            QComboBox QLineEdit {padding:0; border:none;}
            QPushButton:hover {background:#e1efff;}
            QPushButton:disabled {color:#8999aa; background:#edf2f8;}
            QPushButton#primary:enabled {color:white; background:#1767c4; font-weight:bold;}
            QPushButton#stop:enabled {color:#b6342b; border-color:#e7b7b2;}
            QProgressBar {border:none; background:#e3f2fd; border-radius:3px;
                text-align:center; min-height:18px; color:#15538d;}
            QProgressBar::chunk {background:#90caf9; border-radius:3px;}
            QTableWidget {background:white; alternate-background-color:#f5f9fd;
                border:1px solid #d9e3ed; gridline-color:#e4ebf4;}
            QHeaderView::section {background:#e5eef8; padding:8px; border:none; color:#203655;}
        """)
        plan = load_plan(account)
        self.history = local_history(account)
        self.controller = Controller(self.history)
        self.controller.changed.connect(self.refresh)
        self.controller.notice.connect(self.statusBar().showMessage)
        self.setCentralWidget(QWidget())
        layout = QVBoxLayout(self.centralWidget())
        layout.setContentsMargins(22, 18, 22, 16)
        layout.setSpacing(14)
        title = QLabel('POS 整机老化工具')
        title.setStyleSheet('font-size:21px;font-weight:bold;')
        export = QPushButton('导出安装包')
        export.clicked.connect(self.export_apk)
        history = QPushButton('归档与上传')
        history.clicked.connect(self.show_history)
        self.account = QPushButton()
        self.account.clicked.connect(self.switch)
        line(layout, title, None, self.account, export, history)
        self.subnet = QComboBox()
        self.subnet.setMinimumWidth(310)
        self.reload_interfaces()
        self.reload_button = QPushButton('刷新网卡')
        self.reload_button.clicked.connect(self.reload_interfaces)
        self.scan_button = QPushButton('子网扫描')
        self.scan_button.clicked.connect(self.scan)
        self.cancel_scan = None
        self.found.connect(self.controller.discovered)
        self.scan_progress = QProgressBar()
        self.scan_progress.hide()
        self.progress.connect(self.scan_update)
        self.scanned.connect(self.scan_finished)
        self.summary = QLabel()
        self.summary.setStyleSheet('color:#1767c4;font-weight:bold;')
        line(layout, '本机网卡', self.subnet, self.reload_button, self.scan_button, None, self.summary)
        layout.addWidget(self.scan_progress)
        self.item_boxes = {}
        for key, title in ITEMS.items():
            box = QCheckBox(title)
            box.toggled.connect(self.items_changed)
            self.item_boxes[key] = box
        self.item_hint = QLabel()
        line(layout, '老化项目', *self.item_boxes.values(), self.item_hint, None)
        self.minutes = QSpinBox()
        self.minutes.setRange(*MINUTES)
        self.minutes.setSuffix(' 分钟')
        self.configure_button = QPushButton('加压与保护设置')
        self.configure_button.clicked.connect(self.configure)
        self.plan_label = QLabel()
        self.apply_plan(plan)
        line(layout, '老化时长', self.minutes, self.configure_button, self.plan_label, None)
        self.search = QLineEdit()
        self.search.setPlaceholderText('输入设备 SN 或 IP 筛选')
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(300)
        self.search.textChanged.connect(self.apply_filter)
        self.all = QPushButton('全选')
        self.all.clicked.connect(self.select_all)
        self.clear = QPushButton('清空选择')
        self.clear.clicked.connect(self.clear_selection)
        self.remove = QPushButton('移除所选')
        self.remove.clicked.connect(self.remove_selected)
        line(layout, '设备筛选', self.search, None, self.all, self.clear, self.remove)
        self.table = grid(['选择', '机身 SN / Wi-Fi IP', '状态', '老化进度 · 已运行 / 计划', 'CPU', 'DDR',
                           'Wi-Fi 接收', '屏幕切色', '温度', '检测详情'])
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(3, 190)
        self.table.itemChanged.connect(self.update_buttons)
        layout.addWidget(self.table, 1)
        self.empty = QLabel(self.table.viewport())
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setStyleSheet('color:#536e8c;font-size:15px;')
        empty_layout = QVBoxLayout(self.table.viewport())
        empty_layout.addWidget(self.empty)
        hint = QLabel('老化时请保持接电、Wi-Fi 畅通和 APK 在前台。长按 POS 屏幕可停止，结束后请手动卸载 APK。')
        hint.setWordWrap(True)
        hint.setStyleSheet('color:#114f94;font-weight:bold;')
        layout.addWidget(hint)
        self.start = QPushButton('开始老化')
        self.start.setObjectName('primary')
        self.start.clicked.connect(self.start_selected)
        self.stop = QPushButton('停止老化')
        self.stop.setObjectName('stop')
        self.stop.clicked.connect(lambda: self.controller.stop(self.selected()))
        line(layout, self.start, self.stop)
        self.refresh()
        self.statusBar().showMessage('本地模式 · 仅当前账号可见 · 批次结束自动归档，手动上传')

    def reload_interfaces(self):
        self.subnet.clear()
        for name, interface in interfaces():
            self.subnet.addItem(f'{name}  ·  {interface.network}', interface)

    def scan(self):
        if self.cancel_scan is not None:
            self.cancel_scan.set()
            self.scan_button.setEnabled(False)
            self.statusBar().showMessage('正在停止扫描…')
            return
        interface = self.subnet.currentData()
        if not interface:
            self.statusBar().showMessage('未找到本机局域网网卡，请连接 Wi-Fi 后刷新。')
            return
        self.cancel_scan = Event()
        self.scan_progress.setRange(0, 0)
        self.scan_progress.show()
        self.subnet.setEnabled(False)
        self.reload_button.setEnabled(False)
        self.scan_button.setText('停止扫描')
        self.statusBar().showMessage(f'正在扫描 {interface.network}，发现的设备会直接显示在列表中…')
        self.controller.pool.start(Task(
            lambda: scan(interface, self.progress.emit, self.cancel_scan, self.found.emit),
            self.scanned.emit))

    def scan_update(self, checked, total, found):
        self.scan_progress.setRange(0, total)
        self.scan_progress.setValue(checked)
        self.scan_progress.setFormat(f'已扫描 %v / %m · 发现 {found} 台')

    def scan_finished(self, devices, error):
        self.scan_progress.hide()
        cancelled = self.cancel_scan.is_set()
        self.cancel_scan = None
        self.subnet.setEnabled(True)
        self.reload_button.setEnabled(True)
        self.scan_button.setEnabled(True)
        self.scan_button.setText('子网扫描')
        if not cancelled and not error:
            self.controller.scan_completed(self.subnet.currentData().network, devices)
        if cancelled:
            message = '已停止扫描，保留已发现的设备。'
        elif devices:
            message = f'本次发现 {len(devices)} 台 POS，请勾选需要老化的设备。'
        else:
            message = '未发现设备，请确认 POS 已安装并打开 4.0 版 APK，网卡正确且 Wi-Fi 允许设备互访。'
        self.statusBar().showMessage(error or message)

    def apply_plan(self, plan):
        self.account.setText(f'本地账号 {self.history.account} · 切换')
        self.saved_plan = plan.copy()
        self.minutes.setValue(plan['minutes'])
        self.plan = {key: value for key, value in plan.items() if key != 'minutes'}
        for key, box in self.item_boxes.items():
            box.blockSignals(True)
            box.setChecked(key in plan['items'])
            box.blockSignals(False)
        self.show_plan()

    def items_changed(self):
        self.plan['items'] = [key for key, box in self.item_boxes.items() if box.isChecked()]
        self.show_plan()
        self.update_buttons()

    def show_plan(self):
        p = self.plan
        threshold = f"{p['temp_c']} ℃" if p['temp_c'] else '系统热保护'
        items = p['items']
        self.configure_button.setEnabled(bool(items))
        hint = '请至少选择一项' if not items else ('单项运行' if len(items) == 1 else f'{len(items)} 项并行运行')
        self.item_hint.setText(hint)
        self.item_hint.setStyleSheet('color:#1767c4;' if items else 'color:#b6342b;')
        labels = []
        if 'cpu' in items:
            labels.append(f"CPU {p['threads']} 线程 × {p['cpu_pct']}%")
        if 'ddr' in items:
            labels.append(f"DDR ≤ {p['ddr_pct']}%   保留 {p['reserve_mib']} MiB")
        labels.extend([threshold, f"30 秒采样 · 重试 {p['retries']} 次"])
        self.plan_label.setText('   '.join(labels))

    def configure(self):
        try:
            self.reload_plan()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, '读取 POS 老化配置失败', str(exc))
            return
        dialog = PlanDialog(self, self.plan)
        if dialog.exec_() == QDialog.Accepted:
            plan = {key: field.value() for key, field in dialog.fields.items()}
            plan['minutes'] = self.minutes.value()
            plan['items'] = self.plan['items']
            try:
                save_plan(self.history.account, plan)
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, '保存 POS 老化配置失败', str(exc))
                return
            self.apply_plan(plan)

    def reload_plan(self):
        plan = load_plan(self.history.account)
        if plan == self.saved_plan:
            return False
        self.apply_plan(plan)
        return True

    def switch(self):
        if (self.cancel_scan is not None or self.controller.packaging or self.controller.pool.activeThreadCount()
                or any(s.pending or s.running for s in self.controller.devices.values())):
            self.statusBar().showMessage('请先结束扫描和当前任务，等待归档完成后再切换账号。')
            return
        dialog = LoginDialog(self)
        dialog.setWindowTitle('本地老化 · 切换账号')
        dialog.username.setText(self.history.account)
        dialog.username.selectAll()
        if dialog.exec_() != QDialog.Accepted or self.history.account == dialog.account:
            return
        try:
            plan = load_plan(dialog.account)
            self.history = local_history(dialog.account)
        except Exception as exc:
            QMessageBox.warning(self, '无法打开本地记录', str(exc))
            return
        self.search.clear()
        self.controller.devices.clear()
        self.controller.history = self.history
        self.controller.restore_archives()
        self.apply_plan(plan)
        self.refresh()
        self.statusBar().showMessage('已切换账号，请重新扫描设备。')

    def selected(self):
        # Hidden checks survive filtering but never participate in actions.
        return [self.table.item(row, 0).data(Qt.UserRole) for row in range(self.table.rowCount())
                if not self.table.isRowHidden(row) and self.table.item(row, 0).checkState() == Qt.Checked]

    def refresh(self):
        checked = {self.table.item(row, 0).data(Qt.UserRole + 1) for row in range(self.table.rowCount())
                   if self.table.item(row, 0).checkState() == Qt.Checked}
        devices = self.controller.devices
        self.table.blockSignals(True)
        self.table.setRowCount(len(devices))
        for row, (host, station) in enumerate(devices.items()):
            choice = QTableWidgetItem()
            choice.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            choice.setData(Qt.UserRole, host)
            identity = (station.client.device_id, station.sn)
            choice.setData(Qt.UserRole + 1, identity)
            choice.setCheckState(Qt.Checked if identity in checked else Qt.Unchecked)
            self.table.setItem(row, 0, choice)
            data = station.data
            state = {'RUNNING': '运行中', 'STOPPED': '已停止', 'IDLE': '就绪'}.get(data.get('state'), data.get('state'))
            if not station.sn:
                state = 'SN 异常'
            elif station.offline and not (data.get('state') == 'FAIL' and not station.running):
                state = '离线'
            state = {'start': '启动中', 'stop': '停止中', 'status': '连接中'}.get(station.pending, state)
            device = f"{station.sn or 'SN 读取失败'}\n{host}"
            temp = f"{data['temp_c']} ℃" if data.get('temp_c', -1) >= 0 else '—'
            fill(self.table, row, [device, state or '待连接'], 1)
            items = selected_items(station.plan)
            progress = self.table.cellWidget(row, 3)
            if data.get('run') and data.get('seconds', 0) > 0:
                if progress is None:
                    progress = RunProgress()
                    self.table.setCellWidget(row, 3, progress)
                progress.display(data, items)
            elif progress is not None:
                self.table.removeCellWidget(row, 3)
            fill(self.table, row, [*metrics(data, items), temp, station.error or data.get('message', '')], 4)
            self.table.item(row, 1).setToolTip(f"{data.get('model', 'POS')}\n{device}")
        self.table.blockSignals(False)
        self.apply_filter()

    def apply_filter(self):
        keyword = self.search.text().strip().casefold()
        self.matched = 0
        for row, (host, station) in enumerate(self.controller.devices.items()):
            visible = keyword in station.sn.casefold() or keyword in host
            self.table.setRowHidden(row, not visible)
            self.matched += int(visible)
        if self.controller.devices:
            self.empty.setText('没有匹配的设备，请调整 SN 或 IP 筛选条件。')
        else:
            self.empty.setText('尚未发现 POS\n\n请安装并打开新版老化 APK，将 POS 与电脑接入同一局域网。'
                               '\n点击“子网扫描”，勾选需要老化的设备。')
        self.empty.setVisible(not self.matched)
        self.update_buttons()

    def update_buttons(self):
        devices = self.controller.devices
        selected = [devices[ip] for ip in self.selected()]
        matched = f'    匹配 {self.matched} 台' if self.search.text().strip() else ''
        self.summary.setText(f'共 {len(devices)} 台{matched}    已选 {len(selected)} 台'
                             f'    运行中 {sum(s.running for s in devices.values())} 台')
        self.start.setEnabled(bool(self.plan['items']) and any(s.ready for s in selected))
        self.stop.setEnabled(any(s.running and s.pending != 'stop' for s in selected))
        self.remove.setEnabled(bool(selected) and all(not s.pending and not s.running for s in selected))
        self.all.setEnabled(self.matched > len(selected))
        self.clear.setEnabled(any(self.table.item(i, 0).checkState() == Qt.Checked
                                  for i in range(self.table.rowCount())))

    def select_all(self):
        self.set_checked(True)

    def clear_selection(self):
        self.set_checked(False)

    def set_checked(self, checked):
        self.table.blockSignals(True)
        for row in range(self.table.rowCount()):
            if not checked or not self.table.isRowHidden(row):
                self.table.item(row, 0).setCheckState(Qt.Checked if checked else Qt.Unchecked)
        self.table.blockSignals(False)
        self.update_buttons()

    def remove_selected(self):
        for host in self.selected():
            del self.controller.devices[host]
        self.refresh()

    def start_selected(self):
        try:
            if self.reload_plan():
                self.statusBar().showMessage('POS 配置已更新，请核对新参数后再次点击开始老化。')
                return
            minutes = self.minutes.value()
            plan = dict(self.plan, minutes=minutes)
            if plan != self.saved_plan:
                save_plan(self.history.account, plan)
                self.saved_plan = plan
            self.controller.start(self.selected(), dict(self.plan, seconds=minutes * 60))
        except Exception as exc:
            QMessageBox.warning(self, '无法启动老化', str(exc))

    def show_history(self):
        dialog = ArchiveDialog(self)
        dialog.exec_()
        dialog.deleteLater()

    def export_apk(self):
        root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[2]))
        apk = root / 'assets' / 'pos_aging' / 'pos-aging.apk'
        path, _ = QFileDialog.getSaveFileName(self, '导出 POS 整机老化 APK', apk.name, 'Android (*.apk)')
        if path:
            try:
                shutil.copyfile(apk, path)
                self.statusBar().showMessage('安装包已导出，请手动安装到 POS。')
            except OSError as exc:
                QMessageBox.warning(self, '安装包导出失败', str(exc))

    def closeEvent(self, event):
        if self.cancel_scan is not None:
            self.cancel_scan.set()
            self.statusBar().showMessage('正在停止扫描，请稍后关闭。')
            event.ignore()
            return
        if any(s.running or s.pending for s in self.controller.devices.values()):
            self.statusBar().showMessage('有设备正在老化，请先停止任务再关闭窗口。')
            event.ignore()
            return
        self.controller.timer.stop()
        self.controller.pool.waitForDone()
        event.accept()


def local_history(account):
    return History(Path(get_app_dir()) / 'logs' / 'pos_aging' / 'local', account)


def open_station():
    dialog = LoginDialog()
    if dialog.exec_() == QDialog.Accepted:
        try:
            return AgingWindow(dialog.account)
        except Exception as exc:
            QMessageBox.warning(None, '无法打开 POS 整机老化工具', str(exc))
    return None
