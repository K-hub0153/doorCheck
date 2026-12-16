"""独立设备卡片：勾选用于批量操作，点击卡片用于查看详情。"""
from datetime import datetime, timezone

from PyQt5.QtCore import QSignalBlocker, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QProgressBar, QScrollArea, QToolButton,
                             QVBoxLayout, QWidget)
from ..domain.progress import aging_progress
from ..domain.time_display import china_time
from .styles import STATES, status_color


def action_icon(kind):
    """使用 Qt 绘制线性图标，保持不同平台和高分屏上的显示一致。"""
    icon = QIcon()
    for mode, color in ((QIcon.Normal, '#78909c'),
                        (QIcon.Active, '#e53935' if kind == 'delete' else '#1976d2'),
                        (QIcon.Disabled, '#bdc9ce')):
        pixmap = QPixmap(32, 32)
        pixmap.setDevicePixelRatio(2)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(color), 1.3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        if kind == 'copy':
            painter.drawRoundedRect(6, 6, 8, 8, 1, 1)
            painter.drawLine(3, 10, 3, 3)
            painter.drawLine(3, 3, 10, 3)
        elif kind == 'switch_account':
            painter.drawEllipse(4, 1, 5, 5)
            painter.drawArc(1, 7, 10, 9, 0, 180 * 16)
            painter.drawLine(9, 10, 14, 10)
            painter.drawLine(12, 8, 14, 10)
            painter.drawLine(14, 10, 12, 12)
        else:
            painter.drawLine(2, 4, 14, 4)
            painter.drawLine(6, 2, 10, 2)
            painter.drawLine(4, 6, 4, 14)
            painter.drawLine(4, 14, 12, 14)
            painter.drawLine(12, 14, 12, 6)
            painter.drawLine(7, 7, 7, 11)
            painter.drawLine(9, 7, 9, 11)
        painter.end()
        icon.addPixmap(pixmap, mode)
    return icon


class DeviceCard(QFrame):
    activated = pyqtSignal(str)
    priority_changed = pyqtSignal()
    selection_changed = pyqtSignal()
    remove_requested = pyqtSignal(str)
    copied = pyqtSignal(str)

    def __init__(self, device, parent=None):
        super().__init__(parent)
        self.ip = device['ip']
        self.setObjectName('deviceCard')
        self.setProperty('active', False)
        self.setCursor(Qt.PointingHandCursor)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(7)
        row = QHBoxLayout()
        self.check = QCheckBox()
        self.check.setToolTip('勾选后可批量开始、停止或删除设备')
        self.check.toggled.connect(self.selection_changed)
        row.addWidget(self.check)
        self.sn = QLabel()
        self.sn.setTextFormat(Qt.PlainText)
        self.sn.setWordWrap(True)
        self.sn.setObjectName('cardSn')
        row.addWidget(self.sn, 1)
        row.setSpacing(4)
        self.copy_button = self.action_button('copy', '复制 SN')
        self.copy_button.clicked.connect(self.copy_sn)
        row.addWidget(self.copy_button)
        self.delete_button = self.action_button('delete', '从列表删除设备')
        self.delete_button.clicked.connect(lambda: self.remove_requested.emit(self.ip))
        row.addWidget(self.delete_button)
        layout.addLayout(row)
        self.address = QLabel(('VSM  ' + device['sn']) if self.ip.startswith('vsm:') else 'IP  ' + self.ip)
        self.hardware = QLabel()
        self.storage = QLabel()
        self.status = QLabel('待配置')
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setFormat('老化进度 %p%')
        self.progress_bar.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.progress_bar.hide()
        self.freshness = QLabel()
        self.freshness.setObjectName('muted')
        self.freshness.setTextFormat(Qt.PlainText)
        self.freshness.setWordWrap(True)
        self.freshness.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.freshness.hide()
        self.run_status = {}
        self.failed = False
        self.live = QLabel('')
        for label in (self.address, self.hardware, self.storage, self.status, self.live):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            label.setAttribute(Qt.WA_TransparentForMouseEvents)
            layout.addWidget(label)
            if label is self.status:
                layout.addWidget(self.progress_bar)
                layout.addWidget(self.freshness)
        self.sn.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.address.setObjectName('muted')
        self.storage.setObjectName('muted')
        self.live.setObjectName('muted')
        self.update_device(device)

    def action_button(self, kind, label):
        button = QToolButton(self)
        button.setObjectName('deviceAction')
        button.setProperty('action', kind)
        button.setAutoRaise(True)
        button.setFixedSize(26, 26)
        button.setIconSize(QSize(16, 16))
        button.setIcon(action_icon(kind))
        button.setToolTip(label)
        button.setAccessibleName(label)
        button.setCursor(Qt.PointingHandCursor)
        return button

    def update_device(self, device):
        self.serial_number = device.get('sn') or ''
        self.copy_button.setEnabled(bool(self.serial_number))
        self.sn.setText(device.get('sn') or '身份待读取')
        self.sn.setToolTip(device.get('discovery_note', ''))
        self.hardware.setText(device.get('hardware_text') or device.get('chip') or device.get('model') or '机型待读取')
        self.storage.setText(device.get('storage_text') or device.get('disk_model') or '内存 / 存储待读取')
        if not device.get('run_id'):
            self.status.setText(device.get('discovery_note') or '待配置')
            self.progress_bar.hide()
            self.freshness.hide()
            self.set_run_status({})

    def set_run_status(self, status):
        self.run_status = status
        failed = ('FAIL', 'BLOCKED', 'INCOMPLETE')
        priority = (status.get('result') in failed or status.get('state') in ('BLOCKED', 'CONFIG_MISMATCH')
                    or any(item.get('result') in failed for item in status.get('items', {}).values()))
        if priority != self.failed:
            self.failed = priority
            self.priority_changed.emit()

    def copy_sn(self):
        QApplication.clipboard().setText(self.serial_number)
        self.copied.emit(self.serial_number)

    def update_status(self, status, live='', confirmation_pending=False):
        self.set_run_status(status)
        state, result = status['state'], status.get('result')
        label = STATES.get(state, state)
        if confirmation_pending and state in ('RUNNING', 'WAIT_OPERATOR') and not result:
            label = '电源确认已提交，等待设备响应'
        self.status.setText(label + (' · ' + result if result else ''))
        self.status.setStyleSheet('color:%s;font-weight:bold' % status_color(result or state))
        self.status.setToolTip(status.get('local_log_error') or status.get('error') or status.get('connection_error') or status.get('safety_stop') or status.get('environment_message') or '')
        self.live.setText(live)
        percent, detail = aging_progress(status)
        self.progress_bar.setVisible(percent is not None)
        if percent is not None:
            self.progress_bar.setValue(percent)
            self.progress_bar.setToolTip(detail + '\n进度以设备回传为准，等待确认或断线时保留最近值；100% 表示全部通过。')
        self.update_freshness()

    def update_freshness(self):
        status = self.run_status
        stamp = (status.get('latest') or {}).get('sample_utc') or status.get('updated_at')
        self.freshness.setVisible(bool(stamp) and status.get('state') not in ('FINISHED', 'BLOCKED'))
        if not stamp:
            return
        try:
            moment = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            stale = (datetime.now(timezone.utc) - moment).total_seconds() > 600
        except (AttributeError, TypeError, ValueError):
            stale = False
        prefix = '数据未更新 · 最近采样：' if stale else '最近采样：'
        self.freshness.setText(prefix + str(china_time(stamp)))
        self.freshness.setStyleSheet('color:#b26a00' if stale else '')
        self.freshness.setToolTip('超过 10 分钟未收到新采样会提示数据未更新；请检查连接或恢复补采。')

    def set_active(self, active):
        self.setProperty('active', active)
        self.style().unpolish(self)
        self.style().polish(self)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.activated.emit(self.ip)
        super().mousePressEvent(event)


class DeviceListPanel(QScrollArea):
    activated = pyqtSignal(str)
    selection_changed = pyqtSignal()
    remove_requested = pyqtSignal(str)
    copied = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.cards, self.current_ip = {}, None
        self.keyword = ''
        self.failed_first = True
        content = QWidget()
        self.cards_layout = QVBoxLayout(content)
        self.cards_layout.setContentsMargins(8, 8, 8, 8)
        self.cards_layout.setSpacing(10)
        self.empty = QLabel()
        self.set_local_mode(False)
        self.empty.setObjectName('muted')
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        self.cards_layout.addWidget(self.empty)
        self.cards_layout.addStretch()
        self.setWidget(content)
        self.freshness_timer = QTimer(self)
        self.freshness_timer.timeout.connect(self.update_freshness)
        self.freshness_timer.start(10000)

    def set_local_mode(self, local):
        message = '暂无设备\n\n点击「子网扫描」发现局域网设备'
        if not local:
            message += '\n或在 macOS 点击「手动添加」通过 VSM 接入'
        self.empty_message = message
        self.update_empty()

    def update_empty(self):
        self.empty.setText('没有匹配的设备' if self.cards else self.empty_message)
        self.empty.setVisible(not any(not card.isHidden() for card in self.cards.values()))

    def matches(self, card):
        return self.keyword in card.serial_number.casefold() or self.keyword in card.ip.casefold()

    def search(self, text):
        self.keyword = text.strip().casefold()
        for card in self.cards.values():
            card.setVisible(self.matches(card))
        self.update_empty()
        self.verticalScrollBar().setValue(0)
        self.selection_changed.emit()

    def visible_cards(self):
        # 按界面顺序返回搜索结果，包括滚动区域外的设备。
        for index in range(1, self.cards_layout.count() - 1):
            card = self.cards_layout.itemAt(index).widget()
            if not card.isHidden():
                yield card

    def set_all_checked(self, checked):
        # 批量勾选只刷新一次计数，清空时同时清除被搜索隐藏的选择。
        with QSignalBlocker(self):
            for card in self.visible_cards() if checked else self.cards.values():
                card.check.setChecked(checked)
        self.selection_changed.emit()

    def set_failed_first(self, enabled):
        self.failed_first = enabled
        self.reorder()
        self.verticalScrollBar().setValue(0)

    def reorder(self):
        # 保留原始添加顺序，只在分组变化时移动已有卡片，保留勾选和当前详情。
        cards = list(self.cards.values())
        if self.failed_first:
            cards.sort(key=lambda card: not card.failed)
        for index, card in enumerate(cards, 1):
            if self.cards_layout.itemAt(index).widget() is not card:
                self.cards_layout.removeWidget(card)
                self.cards_layout.insertWidget(index, card)

    def update_freshness(self):
        for card in self.cards.values():
            card.update_freshness()

    def upsert(self, device):
        ip = device['ip']
        if ip in self.cards:
            card = self.cards[ip]
            card.update_device(device)
            card.setVisible(self.matches(card))
            self.update_empty()
            return
        card = DeviceCard(device)
        card.priority_changed.connect(self.reorder)
        card.activated.connect(self.activate)
        card.selection_changed.connect(self.selection_changed)
        card.remove_requested.connect(self.remove_requested)
        card.copied.connect(self.copied)
        self.cards[ip] = card
        self.cards_layout.insertWidget(self.cards_layout.count() - 1, card)
        card.setVisible(self.matches(card))
        self.update_empty()
        if self.current_ip is None:
            self.activate(ip)

    def activate(self, ip):
        self.current_ip = ip
        for address, card in self.cards.items():
            card.set_active(address == ip)
        self.activated.emit(ip)

    def clear(self):
        for card in self.cards.values():
            self.cards_layout.removeWidget(card)
            card.deleteLater()
        self.cards.clear()
        self.current_ip = None
        self.update_empty()
        self.selection_changed.emit()

    def remove(self, ip):
        card = self.cards.pop(ip)
        self.cards_layout.removeWidget(card)
        card.deleteLater()
        if self.current_ip == ip:
            self.current_ip = None
            if self.cards:
                self.activate(next(iter(self.cards)))
        self.update_empty()
        self.selection_changed.emit()
