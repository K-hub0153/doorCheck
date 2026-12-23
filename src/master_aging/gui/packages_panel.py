"""批次归档、上传和进度展示。文件与数据库操作由窗口的工作池执行。"""
from pathlib import Path
import time

from PyQt5.QtCore import Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView,
                             QLabel, QLineEdit, QMessageBox, QTableWidget, QTableWidgetItem,
                             QVBoxLayout, QWidget)

from ..application.packages import Packages
from ..domain.time_display import china_time


class PackagesPanel(QWidget):
    progress = pyqtSignal(str)

    def __init__(self, window):
        super().__init__()
        self.owner = window
        self.busy = False
        self.next_check = 0
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        note = QLabel('每批结束后自动生成本地 ZIP。同步时只上传报告数据，原始日志、设备附件和 ZIP 留在本机。')
        note.setObjectName('planSummary')
        note.setWordWrap(True)
        layout.addWidget(note)
        path_row = QHBoxLayout()
        path_row.addWidget(QLabel('压缩包目录'))
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        path_row.addWidget(self.path, 1)
        self.choose = window.button('更改目录', self.choose_path, path_row, 'secondary')
        layout.addLayout(path_row)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(['创建时间', '批次', '已结束', '采样齐全', '状态', '本地压缩包'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self.table.setStyleSheet('QTableWidget::item { padding: 0 5px; }')
        self.table.itemSelectionChanged.connect(self.actions)
        layout.addWidget(self.table, 1)
        buttons = QHBoxLayout()
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.progress.connect(self.status.setText)
        buttons.addWidget(self.status, 1)
        window.button('打开目录', self.open_folder, buttons, 'secondary')
        self.rebuild = window.button('重新生成', self.build, buttons, 'secondary')
        self.upload = window.button('同步报告至云端', self.send, buttons)
        layout.addLayout(buttons)

    def bind(self, repository):
        self.packages = Packages(repository)
        self.path.setText(str(repository.package_dir))
        self.path.setToolTip(self.path.text())
        self.rows = []
        self.table.setRowCount(0)
        self.failed = set()
        self.next_check = 0
        self.status.setText('暂无批次，开始老化后将在这里显示进度。')
        self.check(force=True)

    def choose_path(self):
        directory = QFileDialog.getExistingDirectory(self, '选择本机压缩包目录', self.path.text())
        if directory:
            try:
                self.packages.store.set_package_dir(directory)
                self.path.setText(directory)
                self.path.setToolTip(directory)
                self.status.setText('新压缩包将使用此目录，已有文件保持原位置。')
                self.failed.clear()
            except Exception as exc:
                self.owner.error(exc)

    def selected(self):
        index = self.table.currentRow()
        return self.rows[index] if 0 <= index < len(self.rows) else None

    def open_folder(self):
        path = (self.selected() or {}).get('path')
        folder = Path(path).parent if path else self.packages.store.package_dir
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                raise OSError('无法打开目录')
        except OSError as exc:
            self.owner.error(exc)

    def actions(self):
        row = self.selected()
        ready = (not self.busy and row is not None and row['ended'] == row['total']
                 and row['batch_id'] not in self.owner.service.active_batches())
        self.choose.setEnabled(not self.busy)
        self.rebuild.setEnabled(bool(ready))
        self.upload.setEnabled(bool(ready and row['path'] and not row['uploaded_at']))

    def check(self, force=False):
        if self.busy or (not force and time.monotonic() < self.next_check):
            return
        self.next_check = time.monotonic() + 3
        try:
            rows = self.packages.store.batches()
        except Exception as exc:
            self.status.setText(str(exc))
            return
        if force or rows != self.rows:
            selected = (self.selected() or {}).get('batch_id')
            self.rows = rows
            self.table.setRowCount(len(rows))
            if rows:
                self.status.setText('共 %s 批 · 待上传 %s 批' % (
                    len(rows), sum(bool(b['path'] and not b['uploaded_at']) for b in rows)))
            current = 0
            for i, b in enumerate(rows):
                if b['batch_id'] == selected:
                    current = i
                state = ('已上传' if b['uploaded_at'] else '待上传' if b['path'] else
                         '运行中' if b['ended'] != b['total'] else
                         '生成失败' if b['batch_id'] in self.failed else '等待打包')
                values = [china_time(b['created_at']), b['batch_id'][:8], '%s/%s' % (b['ended'], b['total']),
                          '%s/%s' % (b['synced'], b['total']), state, Path(b['path']).name if b['path'] else '—']
                for col, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if col < 5:
                        item.setTextAlignment(Qt.AlignCenter)
                    item.setToolTip([value, b['batch_id'], value, '结构化采样未收齐可在历史记录恢复补采',
                                     china_time(b['uploaded_at']) or state, b['path'] or ''][col])
                    self.table.setItem(i, col, item)
            if rows:
                self.table.selectRow(current)
        self.actions()
        active = self.owner.service.active_batches()
        for b in rows:
            if (b['ended'] == b['total'] and not b['path']
                    and b['batch_id'] not in active | self.failed):
                self.run(b, upload=False)
                break

    def build(self):
        self.run(self.selected(), upload=False)

    def send(self):
        row = self.selected()
        if not row:
            return
        warning = '' if row['synced'] == row['total'] else '部分设备结构化采样未收齐，建议先恢复补采。\n'
        if QMessageBox.question(self, '同步本批报告',
                warning + '确认将 %s 的批次 %s（%s 台）的运行结论、分项和采样指标摘要同步到云端？\n\n'
                '本机完整日志、设备日志、日志附件和压缩包不会上传。' %
                (self.packages.view.account, row['batch_id'][:8], row['total']),
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
            self.run(row, upload=True)

    def run(self, row, upload):
        if self.busy or not row:
            return
        batch_id = row['batch_id']
        if batch_id in self.owner.service.active_batches():
            return
        self.busy = True
        self.actions()
        for index, batch in enumerate(self.rows):
            if batch['batch_id'] == batch_id:
                self.table.item(index, 4).setText('上传中' if upload else '打包中')
        self.status.setText('正在同步报告数据…' if upload else '正在生成本地报告和压缩包…')
        operation = self.packages.upload if upload else self.packages.build

        def finish(message):
            self.busy = False
            self.next_check = 0
            self.check(force=True)
            self.owner.log(message)
            if not self.busy:
                self.status.setText(message)
            self.owner.show_toast(message[:65])
            self.actions()

        def failed(exc):
            if not upload:
                self.failed.add(batch_id)
            action = '上传失败，可重试' if upload else '生成失败，可重新生成'
            finish('批次 %s %s · %s' % (batch_id[:8], action, exc))

        def done(result):
            self.failed.discard(batch_id)
            finish('批次 %s %s' % (batch_id[:8], '已上传至云端' if upload else '压缩包已生成'))

        logger = self.owner.logger

        def report(message):
            if upload and '正在重试' in message:
                logger.warning('批次 %s %s', batch_id[:8], message)
            self.progress.emit(message)

        if upload:
            self.owner.log('批次 %s 开始手动上传，版本 %s' % (batch_id[:8], row['revision']))
        self.owner.job(lambda: operation(batch_id, report), done, failed)
