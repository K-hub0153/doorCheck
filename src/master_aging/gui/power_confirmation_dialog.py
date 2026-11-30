"""仅在电池阶段等待人工操作时展示的非阻塞确认窗口。"""
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton,
                             QScrollArea, QVBoxLayout, QWidget)


class PowerConfirmationDialog(QDialog):
    confirmed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('电池老化 · 电源确认')
        self.resize(580, 360)
        self.setModal(False)
        self.entries = {}
        self.submitting = set()
        self.feedback = {}
        layout = QVBoxLayout(self)
        hint = QLabel('请确认本批全部设备的电源已按提示就绪，整批只需确认一次。同批稍晚准备完成的设备自动沿用本次确认；后续阶段按提示切换电源，无需再次确认。')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.batch = QComboBox()
        self.batch.currentIndexChanged.connect(self.render_entries)
        layout.addWidget(self.batch)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.content = QWidget()
        self.rows = QVBoxLayout(self.content)
        self.rows.addStretch()
        scroll.setWidget(self.content)
        layout.addWidget(scroll, 1)
        self.message = QLabel()
        self.message.setTextFormat(Qt.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.confirm_button = QPushButton('本批全部设备电源已就绪')
        self.confirm_button.setProperty('role', 'confirm')
        self.confirm_button.setAutoDefault(False)
        self.confirm_button.clicked.connect(self.confirmed)
        layout.addWidget(self.confirm_button)
        later = QPushButton('稍后处理')
        later.setProperty('role', 'secondary')
        later.clicked.connect(self.reject)
        layout.addWidget(later)

    def set_entries(self, entries):
        if entries == self.entries:
            return
        self.entries = dict(entries)
        selected = self.selected_batch()
        self.batch.blockSignals(True)
        self.batch.clear()
        batches = list(dict.fromkeys(value.get('batch_id') for value in entries.values()))
        for batch in batches:
            count = sum(value.get('batch_id') == batch for value in entries.values())
            self.batch.addItem('批次 %s · 电源确认 %s 台' % ((batch or '')[:8], count), batch)
        index = self.batch.findData(selected)
        if index >= 0:
            self.batch.setCurrentIndex(index)
        self.batch.blockSignals(False)
        self.render_entries()

    def selected_batch(self):
        return self.batch.currentData()

    def set_submitting(self, batch_id, submitting, message=''):
        if submitting:
            self.submitting.add(batch_id)
        else:
            self.submitting.discard(batch_id)
        self.feedback[batch_id] = message
        self.render_entries()

    def reset_submission(self):
        self.submitting.clear()
        self.feedback.clear()
        self.set_entries({})
        self.render_entries()

    def render_entries(self):
        selected = self.selected_batch()
        entries = {key: value for key, value in self.entries.items() if value.get('batch_id') == selected}
        submitting = selected in self.submitting
        pending = bool(entries) and all(value.get('pending') for value in entries.values())
        self.confirm_button.setEnabled(bool(entries) and not submitting and not pending)
        self.confirm_button.setText('正在恢复本批连接并提交确认…' if submitting else
                                    '已提交，等待设备响应' if pending else '本批全部设备电源已就绪')
        self.message.setText(self.feedback.get(selected, ''))
        while self.rows.count() > 1:
            widget = self.rows.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        for key, device in entries.items():
            row = QWidget()
            layout = QHBoxLayout(row)
            phase = key[1]
            operation = '充电：接入适配器' if phase == 'charge' else '放电：拔除适配器并接好放电负载'
            label = QLabel('%s (%s)\n%s' % (device.get('sn', '待读取'), device['ip'], operation))
            if device.get('pending'):
                label.setText(label.text() + '\n电源确认已排队，等待连接和设备响应')
            if device.get('connection_error'):
                label.setText(label.text() + '\n' + device['connection_error'])
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label, 1)
            self.rows.insertWidget(self.rows.count() - 1, row)
