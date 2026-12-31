from PyQt5.QtWidgets import QDialog, QVBoxLayout, QGridLayout, QPushButton, QLabel, QSizePolicy
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFont, QIcon
import os
import sys


class StartupDialog(QDialog):
    """启动选择对话框"""

    def __init__(self):
        super().__init__()
        self.selected_mode = None
        self.init_ui()

    def _get_icon_path(self):
        """获取图标路径"""
        if getattr(sys, 'frozen', False):
            return os.path.join(sys._MEIPASS, 'vdian.ico')
        else:
            return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'src', 'ui', 'icon',
                                'vdian.ico')

    def ui_font(self, size, bold=False):
        font = QFont(self.font())
        font.setPointSize(size)
        font.setBold(bold)
        return font

    def init_ui(self):
        self.setWindowTitle('智能设备产测工具 - 选择模式')
        self.setMinimumSize(700, 560)
        self.resize(700, 580)

        # 设置窗口图标
        icon_path = self._get_icon_path()
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))

        # 设置对话框样式
        self.setStyleSheet("""
            QDialog {
                background-color: #F5F7FA;
            }
            QPushButton {
                background-color: #1976D2;
                color: white;
                border: none;
                border-radius: 8px;
                padding: 12px 16px;
                font-size: 14px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1565C0;
            }
            QPushButton:pressed {
                background-color: #0D47A1;
            }
        """)

        layout = QVBoxLayout()
        layout.setSpacing(12)
        layout.setContentsMargins(42, 28, 42, 28)

        # 标题
        title = QLabel('智能设备产测工具')
        title.setFont(self.ui_font(14, bold=True))
        title.setAlignment(Qt.AlignCenter)
        title.setStyleSheet('color: #1976D2;')
        layout.addWidget(title)

        # 副标题
        subtitle = QLabel('请选择产测工具类型')
        subtitle.setFont(self.ui_font(9))
        subtitle.setAlignment(Qt.AlignCenter)
        subtitle.setStyleSheet('color: #757575; margin-bottom: 8px;')
        layout.addWidget(subtitle)

        tools_grid = QGridLayout()
        tools_grid.setHorizontalSpacing(16)
        tools_grid.setVerticalSpacing(12)
        tools = [
            ('🖥️  主控设备产测工具', 'master_control'),
            ('🚪  智能门控产测工具', 'door'),
            ('🏠  智能室内音箱产测工具', 'speaker_indoor'),
            ('🌳  智能室外音箱产测工具', 'speaker_outdoor'),
            ('📱  POS 整机产测工具', 'pos_check'),
            ('⏱️  POS 整机老化工具', 'pos_aging'),
            ('🔎  音箱设备序列号比对工具', 'speaker_sn_compare'),
            ('⏱️  主控设备老化工具', 'master_aging'),
            ('📦  扫码打印工具', 'qrcode_print'),
        ]
        from src.utils.camera_launcher import camera_executable
        if not getattr(sys, 'frozen', False) or camera_executable().is_file():
            tools.append(('📷  摄像头产测工具', 'camera'))
        for index, (text, mode) in enumerate(tools):
            button = QPushButton(text)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            button.setMinimumHeight(66)
            button.setMaximumHeight(78)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda checked=False, selected_mode=mode: self.select_mode(selected_mode))
            tools_grid.addWidget(button, index // 2, index % 2)
        layout.addLayout(tools_grid, 1)

        self.setLayout(layout)

    def select_mode(self, mode):
        """选择模式并关闭对话框"""
        self.selected_mode = mode
        self.accept()
