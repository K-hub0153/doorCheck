"""MES options shown from the POS station configuration dialog."""

from PyQt5.QtWidgets import QCheckBox, QDialog, QFormLayout, QHBoxLayout, QLineEdit, QPushButton


class MesConfigDialog(QDialog):
    def __init__(self, parent, profile, upload_enabled):
        super().__init__(parent)
        self.setWindowTitle('凯木金 MES 配置')
        self.setMinimumWidth(430)

        self.upload = QCheckBox('上传凯木金 MES')
        self.upload.setChecked(upload_enabled)
        self.prod_no = QLineEdit(profile.get('prod_no', ''))
        self.prod_no.setPlaceholderText('请输入 MES 工单号')
        self.station_no = QLineEdit(profile.get('station_no', ''))
        self.station_no.setPlaceholderText('请输入 MES 站点号')

        form = QFormLayout(self)
        form.setContentsMargins(22, 18, 22, 18)
        form.setSpacing(12)
        form.addRow(self.upload)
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

    def values(self):
        return {
            'upload': self.upload.isChecked(),
            'prod_no': self.prod_no.text().strip(),
            'station_no': self.station_no.text().strip(),
        }
