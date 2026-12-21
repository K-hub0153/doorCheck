from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit


class AccountDialog(QDialog):
    def __init__(self, parent, environment, username, password):
        super().__init__(parent)
        self.setWindowTitle('MES 账号配置')
        self.setMinimumWidth(380)
        form = QFormLayout(self)
        form.addRow('当前环境', QLabel(environment))
        self.user = QLineEdit(username)
        self.password = QLineEdit(password)
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText('可在上传确认时填写')
        form.addRow('MES 工号', self.user)
        form.addRow('MES 密码', self.password)
        form.addRow(QLabel('按环境记住工号，密码仅在本次打开工具期间有效。'))
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText('保存')
        buttons.button(QDialogButtonBox.Cancel).setText('取消')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.user.textEdited.connect(self.password.clear)
        form.addRow(buttons)
