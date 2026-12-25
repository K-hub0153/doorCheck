"""Plan editor and account-scoped local archives."""
from pathlib import Path

from PyQt5.QtCore import QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                             QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox, QTableWidget,
                             QTableWidgetItem, QTextBrowser, QVBoxLayout)

from .config import FIELDS, authenticate, default_plan
from .controller import Task
from .reports import render, upload


class LoginDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.account = None
        self.setWindowTitle('账号登录 / 切换账号')
        self.setMinimumWidth(360)
        if parent is not None:
            self.setStyleSheet("""
                QDialog { background: #f5f6f8; }
                QWidget { color: #263238; font-size: 13px; }
                QLineEdit { background: white; border: 1px solid #cfd8dc; border-radius: 4px; padding: 5px; }
                QPushButton { background: #2196f3; color: white; border: none; padding: 8px 14px; border-radius: 4px; }
                QPushButton:hover { background: #0b7dda; }
                QPushButton:pressed { background: #1565c0; }
            """)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.username, self.password = QLineEdit(), QLineEdit()
        self.username.setPlaceholderText('请输入质检账号')
        self.password.setEchoMode(QLineEdit.Password)
        form.addRow('账号', self.username)
        form.addRow('密码', self.password)
        layout.addLayout(form)
        self.error = QLabel()
        self.error.setStyleSheet('color:#bd3434')
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText('登录')
        buttons.button(QDialogButtonBox.Cancel).setText('取消')
        buttons.accepted.connect(self.login)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def login(self):
        try:
            self.account = authenticate(self.username.text(), self.password.text())
        except (ValueError, OSError) as exc:
            self.error.setText(str(exc))
            self.password.setFocus()
            return
        finally:
            self.password.clear()
        self.accept()


class PlanDialog(QDialog):
    def __init__(self, parent, plan):
        super().__init__(parent)
        self.setWindowTitle('配置 POS 整机老化计划')
        self.setMinimumWidth(490)
        layout = QFormLayout(self)
        self.fields = {}
        for name, (title, low, high) in FIELDS.items():
            field = QSpinBox()
            field.setRange(low, high)
            field.setValue(plan[name])
            self.fields[name] = field
            layout.addRow(title, field)
        for key in ('threads', 'cpu_pct'):
            self.fields[key].setEnabled('cpu' in plan['items'])
        for key in ('ddr_pct', 'reserve_mib'):
            self.fields[key].setEnabled('ddr' in plan['items'])
        self.fields['temp_c'].setSpecialValueText('仅系统热保护')
        defaults = QPushButton('恢复默认加压与保护参数')
        defaults.clicked.connect(self.restore_defaults)
        layout.addRow(defaults)
        note = QLabel('保存仅对当前账号的后续批次生效。DDR 按系统余量和应用堆上限分配，实际值见报告。每 30 秒采样，复测恢复后计数清零。'
                      '过温或数据校验错误立即停止。系统不提供 CPU 温度时可将阈值调至 0。')
        note.setWordWrap(True)
        layout.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText('保存')
        buttons.button(QDialogButtonBox.Cancel).setText('取消')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def restore_defaults(self):
        try:
            defaults = default_plan()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, '读取 POS 默认参数失败', str(exc))
            return
        for key, field in self.fields.items():
            field.setValue(defaults[key])


class ArchiveDialog(QDialog):
    synced = pyqtSignal(object, str)

    def __init__(self, parent):
        super().__init__(parent)
        self.controller = parent.controller
        self.store = self.controller.history
        self.setWindowTitle(f'历史记录 · 归档与上传 · {self.store.account}')
        self.resize(920, 500)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('每批结束自动生成 HTML 和 ZIP。手动同步仅上传报告、指标与关键事件，压缩包留在本机。'))
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(['开始时间（UTC）', '批次', '已结束', '通过', '状态', '本地归档'])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.itemSelectionChanged.connect(self.actions)
        self.table.cellDoubleClicked.connect(self.view)
        layout.addWidget(self.table)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        bar = QHBoxLayout()
        self.buttons = []
        for title, fn in [('查看报告', self.view), ('打开目录', self.folder),
                          ('重新生成', self.rebuild), ('同步报告至云端', self.send)]:
            button = QPushButton(title)
            button.clicked.connect(fn)
            self.buttons.append(button)
            bar.addWidget(button)
        self.buttons[-1].setObjectName('primary')
        layout.addLayout(bar)
        self.busy = False
        self.synced.connect(self.done_upload)
        self.controller.archived.connect(self.refresh)
        self.refresh()

    def selected(self):
        i = self.table.currentRow()
        return self.rows[i] if 0 <= i < len(self.rows) else None

    def refresh(self, batch='', error=''):
        self.rows = self.store.batches()
        self.table.setRowCount(len(self.rows))
        for i, row in enumerate(self.rows):
            state = ('已上传' if row['uploaded_at'] else '待上传' if row['path'] else
                     '运行中' if row['ended'] < row['total'] else '待归档')
            for col, v in enumerate([row['started_at'], row['batch_id'][:8], f"{row['ended']}/{row['total']}",
                                     row['passed'], state, Path(row['path']).name if row['path'] else '—']):
                item = QTableWidgetItem(str(v))
                item.setToolTip(row['path'] or row['batch_id'])
                self.table.setItem(i, col, item)
        if self.rows and not self.selected():
            self.table.selectRow(0)
        if error:
            self.status.setText(error)
        self.actions()

    def actions(self):
        row = self.selected()
        ready = bool(row and row['total'] == row['ended'] and not self.busy
                     and not row['uploaded_at'] and row['batch_id'] not in self.controller.packaging)
        self.buttons[0].setEnabled(bool(row))
        self.buttons[2].setEnabled(ready)
        self.buttons[3].setEnabled(ready and bool(row['path']))

    def view(self):
        row = self.selected()
        if not row:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('POS 整机老化报告')
        dialog.resize(990, 660)
        browser = QTextBrowser()
        browser.setHtml(render(self.store.detail(row['batch_id'])))
        QVBoxLayout(dialog).addWidget(browser)
        dialog.exec_()

    def folder(self):
        folder = self.store.root / 'packages'
        folder.mkdir(exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def rebuild(self):
        self.controller.build(self.selected()['batch_id'])
        self.actions()

    def send(self):
        batch = self.selected()['batch_id']
        self.busy = True
        self.status.setText('正在校验并同步报告…')
        self.actions()
        self.controller.pool.start(Task(lambda: upload(self.store, batch), self.synced.emit))

    def done_upload(self, _, error):
        self.busy = False
        self.status.setText(error or '报告同步完成')
        self.refresh()

    def reject(self):
        if not self.busy:
            super().reject()
