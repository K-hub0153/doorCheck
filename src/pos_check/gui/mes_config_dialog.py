"""MES options shown from the POS station configuration dialog."""

from PyQt5.QtCore import QUrl
from PyQt5.QtWidgets import (QCheckBox, QDialog, QFormLayout, QHBoxLayout, QLineEdit,
                             QMessageBox, QPushButton)


class MesConfigDialog(QDialog):
    def __init__(self, parent, profile, upload_enabled):
        super().__init__(parent)
        self.setWindowTitle('凯木金 MES 配置')
        self.setMinimumWidth(430)

        self.upload = QCheckBox('上传凯木金 MES')
        self.upload.setChecked(upload_enabled)
        self.base_url = QLineEdit(profile.get('base_url', ''))
        self.base_url.setPlaceholderText('http:// 或 https:// 开头的服务地址')
        self.username = QLineEdit(profile.get('username', ''))
        self.password = QLineEdit(profile.get('password', ''))
        self.password.setEchoMode(QLineEdit.Password)
        self.prod_no = QLineEdit(profile.get('prod_no', ''))
        self.prod_no.setPlaceholderText('请输入 MES 工单号')
        self.station_no = QLineEdit(profile.get('station_no', ''))
        self.station_no.setPlaceholderText('请输入 MES 站点号')

        form = QFormLayout(self)
        form.setContentsMargins(22, 18, 22, 18)
        form.setSpacing(12)
        form.addRow(self.upload)
        form.addRow('服务地址 (base_url)', self.base_url)
        form.addRow('用户名 (username)', self.username)
        form.addRow('密码 (password)', self.password)
        form.addRow('工单号', self.prod_no)
        form.addRow('站点号', self.station_no)

        buttons = QHBoxLayout()
        cancel = QPushButton('取消')
        cancel.clicked.connect(self.reject)
        save = QPushButton('保存配置')
        save.setObjectName('primary')
        save.clicked.connect(self.accept)
        buttons.addStretch()
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        form.addRow(buttons)

    def accept(self):
        fields = self.values()
        url = QUrl(fields['base_url'], QUrl.StrictMode)
        if (not url.isValid() or url.scheme() not in ('http', 'https') or not url.host()
                or url.userInfo() or url.hasQuery() or url.hasFragment()):
            QMessageBox.warning(self, 'MES 配置', '请填写有效的 HTTP 或 HTTPS 服务地址，账号和密码请单独填写。')
            return
        if fields['upload'] and not all(fields.values()):
            QMessageBox.warning(self, 'MES 配置', '启用上传时请填写用户名、密码、工单号和站点号。')
            return
        super().accept()

    def values(self):
        return {
            'upload': self.upload.isChecked(),
            'base_url': self.base_url.text().strip(),
            'username': self.username.text().strip(),
            'password': self.password.text(),
            'prod_no': self.prod_no.text().strip(),
            'station_no': self.station_no.text().strip(),
        }
