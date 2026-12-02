"""与主控产测相同的按需网卡选择和扫描结果多选流程。"""
import re

from PyQt5.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox,
                             QHBoxLayout, QHeaderView, QLabel, QListWidget, QTableWidget,
                             QPlainTextEdit, QPushButton, QTableWidgetItem, QVBoxLayout)


class InterfaceDialog(QDialog):
    def __init__(self, interfaces, parent=None):
        super().__init__(parent)
        self.setWindowTitle('选择网卡')
        self.resize(540, 280)
        self.interfaces = interfaces
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('检测到多个网卡，请选择设备所在局域网：'))
        self.list = QListWidget()
        for interface in interfaces:
            self.list.addItem('%s - %s (%s)' % (interface['name'], interface['ip'], interface['subnet']))
        self.list.setCurrentRow(0)
        layout.addWidget(self.list)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def subnet(self):
        return self.interfaces[self.list.currentRow()]['subnet']


class DeviceSelectionDialog(QDialog):
    def __init__(self, devices, parent=None):
        super().__init__(parent)
        self.setWindowTitle('选择设备')
        self.resize(980, 580)
        self.devices, self.checks = devices, []
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addWidget(QLabel('扫描到 %s 台设备，请勾选要添加的设备（支持多选）' % len(devices)))
        self.select_all = QCheckBox('全选当前结果')
        header.addWidget(self.select_all)
        layout.addLayout(header)
        layout.addWidget(QLabel('SN 筛选：粘贴后按完整 SN 自动勾选，支持换行、空格、逗号或分号分隔（不区分大小写）。'))
        filter_row = QHBoxLayout()
        self.sn_filter = QPlainTextEdit()
        self.sn_filter.setPlaceholderText('粘贴需要老化的 SN，例如：\nwdse-xxxx\nhisi-xxxx')
        self.sn_filter.setFixedHeight(88)
        filter_row.addWidget(self.sn_filter, 1)
        clear_button = QPushButton('清空筛选')
        clear_button.setToolTip('显示全部设备并取消勾选')
        clear_button.clicked.connect(self.sn_filter.clear)
        filter_row.addWidget(clear_button)
        layout.addLayout(filter_row)
        self.selection_label = QLabel()
        layout.addWidget(self.selection_label)
        self.unmatched_label = QLabel()
        self.unmatched_label.setWordWrap(True)
        self.unmatched_label.hide()
        layout.addWidget(self.unmatched_label)
        self.table = table = QTableWidget(len(devices), 6)
        table.setHorizontalHeaderLabels(['选择', 'SN / 主机名', 'IP', '机型', '开放端口', '识别状态'])
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.verticalHeader().hide()
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(True)
        for row, device in enumerate(devices):
            check = QCheckBox()
            self.checks.append(check)
            table.setCellWidget(row, 0, check)
            for col, key in enumerate(('sn', 'ip', 'model'), 1):
                table.setItem(row, col, QTableWidgetItem(str(device.get(key, ''))))
            table.setItem(row, 4, QTableWidgetItem(', '.join(str(port) for port in device.get('open_ports', []))))
            table.setItem(row, 5, QTableWidgetItem(device.get('discovery_note', '')))
        self.select_all.toggled.connect(self.select_visible)
        layout.addWidget(table)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.add_button = buttons.button(QDialogButtonBox.Ok)
        self.add_button.setText('添加选中设备')
        for check in self.checks:
            check.toggled.connect(self.update_selection)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.sn_filter.textChanged.connect(self.filter_devices)
        self.update_selection()

    def filter_devices(self):
        # 保留首个输入的写法用于提示；批量粘贴时忽略重复项和空白。
        requested = {}
        for sn in re.split(r'[\s,，;；]+', self.sn_filter.toPlainText()):
            if sn:
                requested.setdefault(sn.casefold(), sn)
        found = set()
        for row, (device, check) in enumerate(zip(self.devices, self.checks)):
            sn = str(device.get('sn', '')).strip().casefold()
            matches = sn in requested
            if matches:
                found.add(sn)
            self.table.setRowHidden(row, bool(requested) and not matches)
            # 每次输入都替换选择，避免上次筛选或手动勾选的设备混入新批次。
            check.blockSignals(True)
            check.setChecked(matches)
            check.blockSignals(False)
        missing = [value for sn, value in requested.items() if sn not in found]
        preview = '、'.join(missing[:5]) + (' …' if len(missing) > 5 else '')
        self.unmatched_label.setText('未找到 %s 个 SN：%s' % (len(missing), preview) if missing else '')
        self.unmatched_label.setToolTip('\n'.join(missing))
        self.unmatched_label.setVisible(bool(missing))
        self.update_selection()

    def select_visible(self, checked):
        for row, check in enumerate(self.checks):
            check.blockSignals(True)
            check.setChecked(checked and not self.table.isRowHidden(row))
            check.blockSignals(False)
        self.update_selection()

    def update_selection(self):
        visible = [check for row, check in enumerate(self.checks) if not self.table.isRowHidden(row)]
        selected = sum(check.isChecked() for check in self.checks)
        self.selection_label.setText('显示 %s / %s 台设备 · 已选 %s 台' %
                                     (len(visible), len(self.devices), selected))
        self.add_button.setEnabled(selected > 0)
        self.select_all.blockSignals(True)
        self.select_all.setChecked(bool(visible) and all(check.isChecked() for check in visible))
        self.select_all.blockSignals(False)
        self.select_all.setEnabled(bool(visible))

    def selected_devices(self):
        return [device for device, check in zip(self.devices, self.checks) if check.isChecked()]
