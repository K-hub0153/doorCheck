from threading import Event

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton

from ..core.device import Device, Network
from .controls import Dropdown
from .worker import Job


class WifiDialog(QDialog):
    """Scan and optionally verify a station network without recording a production test."""
    def __init__(self, parent, serial, defaults):
        super().__init__(parent)
        self.setWindowTitle('配置 Wi-Fi')
        self.setMinimumWidth(480)
        self.device = Device(serial)
        self.defaults = defaults
        self.job = None
        self.cancel = Event()
        self.network = Dropdown()
        self.network.setMinimumWidth(240)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.refresh = QPushButton('刷新 Wi-Fi')
        self.refresh.clicked.connect(self.scan)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.PlainText)
        self.connect_btn = QPushButton('连接并保存')
        self.connect_btn.clicked.connect(self.connect_wifi)
        self.save = QPushButton('仅保存')
        self.save.clicked.connect(self.accept)
        self.close_btn = QPushButton('取消')
        self.close_btn.clicked.connect(self.reject)
        self.form = QFormLayout(self)
        self.form.addRow('POS 设备', QLabel(serial))
        selection = QHBoxLayout()
        selection.addWidget(self.network, 1)
        selection.addWidget(self.refresh)
        self.form.addRow('无线网络', selection)
        self.form.addRow('密码', self.password)
        self.form.addRow(self.message)
        buttons = QHBoxLayout()
        for button in (self.close_btn, self.save, self.connect_btn):
            buttons.addWidget(button)
        self.connect_btn.setDefault(True)
        self.form.addRow(buttons)
        self.network.currentIndexChanged.connect(self.selected)
        self.scan()

    def run_job(self, work, done):
        self.job = Job(work)
        self.controls()

        def finished():
            job, self.job = self.job, None
            job.deleteLater()
            if self.cancel.is_set():
                super(WifiDialog, self).reject()
                return
            self.controls()
            if job.error:
                self.message.setText(job.error)
            else:
                done(job.result)

        self.job.finished.connect(finished)
        self.job.start()

    def controls(self):
        item = self.network.currentData()
        self.network.setEnabled(not self.job)
        self.refresh.setEnabled(not self.job)
        self.password.setEnabled(not self.job and bool(item and item.security != 'open'))
        self.save.setEnabled(not self.job and bool(item))
        self.connect_btn.setEnabled(not self.job and bool(item))

    def scan(self):
        preferred = self.network.currentData()
        preferred = preferred.ssid if preferred else self.defaults['ssid']
        self.message.setText('正在用 POS 扫描附近的 Wi-Fi…')

        def populate(networks):
            if self.defaults['ssid'] and not any(n.ssid == self.defaults['ssid'] for n in networks):
                networks.append(Network(self.defaults['ssid'], 'unknown'))
            self.network.clear()
            self.network.addItem('请选择 Wi-Fi')
            index = 0
            for item in networks:
                note = '已连接' if item.connected else {
                    'open': '开放', 'unsupported': '暂不支持', 'unknown': '配置网络'
                }.get(item.security, '')
                self.network.addItem(item.ssid + (f' · {note}' if note else ''), item)
                row = self.network.count() - 1
                if item.security == 'unsupported' and not item.connected:
                    self.network.model().item(row).setEnabled(False)
                elif item.ssid == preferred or (item.connected and not index):
                    index = row
            self.network.setCurrentIndex(index)
            self.selected()
            if not networks:
                self.message.setText('未发现 Wi-Fi，请检查 POS 无线网络后刷新。')

        self.run_job(self.device.scan_wifi, populate)

    def selected(self):
        item = self.network.currentData()
        self.password.clear()
        if item and item.ssid == self.defaults['ssid'] and item.security != 'open':
            self.password.setText(self.defaults['password'])
        self.password.setPlaceholderText('开放网络无需密码' if item and item.security == 'open'
                                         else '已连接时可留空' if item and item.connected else '请输入 Wi-Fi 密码')
        self.message.setText('连接验证和无线测试会临时停用有线网络，完成后恢复。配置在本次运行期间有效。')
        self.controls()

    def validate(self):
        item = self.network.currentData()
        if not item or self.job:
            return False
        if item.security == 'psk' and not item.connected and not self.password.text():
            self.message.setText('请输入 Wi-Fi 密码。')
            self.password.setFocus()
            return False
        return True

    def accept(self):
        if self.validate():
            super().accept()

    def connect_wifi(self):
        if not self.validate():
            return
        ssid, password = self.network.currentData().ssid, self.password.text()
        self.message.setText('正在验证连接，等待有线恢复后自动保存…')

        def wait(seconds):
            if self.cancel.wait(seconds):
                raise RuntimeError('已取消连接')

        def verify():
            try:
                self.device.prepare()
                wait(0)
                return self.device.wifi(ssid, password, wait)
            finally:
                self.device.close()

        self.run_job(verify, lambda result: self.accept())

    def reject(self):
        if self.job:
            self.cancel.set()
            self.message.setText('正在结束操作并恢复设备…')
        else:
            super().reject()
