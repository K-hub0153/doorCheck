from PyQt5.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QVBoxLayout)

from ..infrastructure.accounts import authenticate


class LoginDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.account = None
        self.setWindowTitle('账号登录 / 切换账号')
        self.setMinimumWidth(360)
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
            self.password.clear()
            self.password.setFocus()
            return
        self.password.clear()
        self.accept()


def choose_storage():
    """在第一次连接 MySQL 之前提供离线入口。"""
    from PyQt5.QtWidgets import QMessageBox
    from ..infrastructure.local_repository import LocalRepository
    from ..infrastructure.repository import Repository

    box = QMessageBox()
    box.setWindowTitle('主控设备老化工具')
    box.setText('选择老化数据的保存方式')
    box.setInformativeText('云端老化沿用生产和质检模式。\n本地老化需登录账号，只使用局域网，完成后可手动上传。')
    cloud = box.addButton('云端老化', QMessageBox.AcceptRole)
    local = box.addButton('本地老化', QMessageBox.ActionRole)
    box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(cloud)
    while True:
        box.exec_()
        try:
            if box.clickedButton() == cloud:
                return Repository()
            if box.clickedButton() != local:
                return None
            dialog = LoginDialog()
            if dialog.exec_() == QDialog.Accepted:
                return LocalRepository(dialog.account)
        except Exception as exc:
            QMessageBox.warning(None, '无法打开老化数据', str(exc))
