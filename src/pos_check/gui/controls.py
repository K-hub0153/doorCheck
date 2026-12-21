"""Dropdown shared by POS dialogs."""
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QColor, QPainter, QPen
from PyQt5.QtWidgets import QComboBox, QListView, QStyleFactory


class Dropdown(QComboBox):
    """Use a list below the control even when the OS normally uses a native popup menu."""
    def __init__(self, parent=None):
        super().__init__(parent)
        style = QStyleFactory.create('Fusion')
        style.setParent(self)
        self.setStyle(style)
        view = QListView(self)
        view.setStyle(style)
        view.setUniformItemSizes(True)
        view.setTextElideMode(Qt.ElideRight)
        self.setView(view)
        self.setMaxVisibleItems(8)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setStyleSheet("""
            QComboBox {combobox-popup: 0; padding: 7px 8px 7px 10px;}
            QComboBox::drop-down {subcontrol-origin: padding; subcontrol-position: center right;
                                   width: 24px; border: none;}
            QComboBox:focus {border-color: #1767c4;}
            QListView {background: white; color: #203655; outline: none; border: 1px solid #c9d5e3;}
            QListView::item {min-height: 30px; padding: 2px 8px;}
            QListView::item:selected {background: #1767c4; color: white;}
            QListView::item:disabled {color: #8794a6;}
        """)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor('#395678' if self.isEnabled() else '#a6b2c0'), 2,
                            Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        x, y = self.width() - 15, self.height() // 2
        painter.drawPolyline(QPoint(x - 4, y - 2), QPoint(x, y + 2), QPoint(x + 4, y - 2))
