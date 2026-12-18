"""云端指标在本地绘制；缓存完整摘要，仅对绘制点做降采样。"""
import math
from typing import NamedTuple

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import QColor, QPainter, QPen, QPolygonF
from PyQt5.QtWidgets import QWidget

from ..infrastructure.report import reduce_points


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class Sample(NamedTuple):
    stamp: float
    values: tuple
    boot_id: str
    gap_limit: float


class MetricsPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(260)
        self.setToolTip('记录时长：第一条到最后一条有效采样之间经过的时间，可能包含采样中断，'
                        '不等于有效老化时长。\n最近读数：最后一次有效采样的数值；设备离线时保留上次读数。')
        self.runs = {}
        self.selected_run = None
        self.gap_limits = {}
        self.messages = {}
        self._ordered = {}

    def clear(self):
        self.runs.clear()
        self.gap_limits.clear()
        self.messages.clear()
        self._ordered.clear()
        self.select(None)

    def select(self, run_id):
        self.selected_run = run_id
        self.update()

    def set_message(self, run_id, message):
        self.messages[run_id] = message
        self.update()

    def update_status(self, run_id, status):
        latest = status.get('latest') or {}
        # wall_s 是运行时长，不能与设备启动后的单调时间混用。
        self._merge(run_id, latest, status.get('boot_id') or latest.get('boot_id'), gap_limit=0)
        if not self.selected_run:
            self.selected_run = run_id
        self.update()

    def load_history(self, run_id, records, gap_limit=120):
        """异步历史与实时采样合并，既不覆盖新点，也不截掉早期历史。"""
        self.gap_limits[run_id] = gap_limit
        for record in records:
            if record.get('kind') != 'metric':
                continue
            data = dict(record.get('data') or {})
            if 'lte' in data and 'cpu' not in data:
                continue
            data.setdefault('sample_monotonic', record.get('monotonic'))
            # 旧版本云端曾每 5 分钟降采样；其间的正常间隔仍可连接。
            interval = record.get('cloud_metric_interval_s', 300)
            self._merge(run_id, data, record.get('boot_id'), gap_limit=interval * 2)
        self.update()

    def _merge(self, run_id, data, boot_id, gap_limit):
        monotonic = data.get('sample_monotonic')
        if not number(monotonic):
            return
        temps = [value for value in (data.get('temperature_c') or {}).values() if number(value)]
        battery = data.get('battery') or {}
        values = [(data.get('cpu') or {}).get('busy_pct'), max(temps) if temps else None,
                  battery.get('current_ma'), battery.get('soc_pct')]
        values = tuple(value if number(value) else None for value in values)
        points = self.runs.setdefault(run_id, {})
        key = (boot_id, monotonic)
        previous = points.get(key)
        # 已有实时值优先；云端补充旧数据点的采样间隔信息。
        if previous:
            point = previous._replace(gap_limit=max(previous.gap_limit, gap_limit))
        else:
            point = Sample(float(monotonic), values, boot_id, gap_limit)
        if point != previous:
            points[key] = point
            self._ordered.pop(run_id, None)

    def points(self, run_id):
        if run_id not in self._ordered:
            self._ordered[run_id] = sorted(self.runs.get(run_id, {}).values(), key=lambda point: point.stamp)
        return self._ordered[run_id]

    def segments(self, run_id, index):
        """先按真实缺口、缺失值和启动标识分段，再缩减绘制点，保留峰值。"""
        segments, segment, previous = [], [], None
        for point in self.points(run_id):
            stamp, values, boot, gap = point
            if values[index] is None:
                if segment:
                    segments.append(segment)
                segment, previous = [], None
                continue
            limit = max(self.gap_limits.get(run_id, 120), gap, previous.gap_limit if previous else 0)
            if previous and (stamp <= previous.stamp or stamp - previous.stamp > limit
                             or boot != previous.boot_id):
                if segment:
                    segments.append(segment)
                segment = []
            segment.append((stamp, values[index]))
            previous = point
        if segment:
            segments.append(segment)
        return [reduce_points(part) for part in segments]

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor('#f5f7fb'))
        labels = ['CPU 忙碌率 %', '最高 CPU 温度 ℃', '电池净电流 mA', '电池 SOC %']
        for index, label in enumerate(labels):
            column, row = index % 2, index // 2
            rect = QRectF(column * self.width() / 2 + 8, row * self.height() / 2 + 8,
                          self.width() / 2 - 16, self.height() / 2 - 16)
            painter.setPen(QPen(QColor('#dde4ed'), 1))
            painter.setBrush(QColor('white'))
            painter.drawRoundedRect(rect, 6, 6)
            painter.setPen(QColor('#23416a'))
            painter.drawText(rect.adjusted(12, 7, -12, -7), Qt.AlignTop | Qt.AlignLeft, label)
            segments = self.segments(self.selected_run, index)
            valid = [point for segment in segments for point in segment]
            if not valid:
                painter.setPen(QColor('#718096'))
                painter.drawText(rect.adjusted(12, 32, -12, -12), Qt.AlignCenter | Qt.TextWordWrap,
                                 self.messages.get(self.selected_run) or '暂无有效采样')
                continue
            xmin, xmax = valid[0][0], valid[-1][0]
            ymin, ymax = min(v for _, v in valid), max(v for _, v in valid)
            area = rect.adjusted(42, 32, -18, -28)
            painter.setPen(QColor('#8c9aad'))
            painter.drawLine(area.bottomLeft(), area.bottomRight())
            painter.drawText(rect.adjusted(8, 32, -8, -25), Qt.AlignTop | Qt.AlignLeft, '%.0f' % ymax)
            painter.drawText(rect.adjusted(8, 32, -8, -25), Qt.AlignBottom | Qt.AlignLeft, '%.0f' % ymin)
            painter.drawText(rect.adjusted(12, 0, -12, -5), Qt.AlignBottom | Qt.AlignRight,
                             '记录时长 %.1f 分钟 · 最近读数 %.1f' % ((xmax - xmin) / 60, valid[-1][1]))
            if self.messages.get(self.selected_run):
                painter.drawText(rect.adjusted(12, 7, -12, -7), Qt.AlignTop | Qt.AlignRight,
                                 self.messages[self.selected_run])
            painter.setPen(QPen(QColor('#286aca'), 2))
            for segment in segments:
                polygon = QPolygonF([QPointF(
                    area.left() + (stamp - xmin) / max(1, xmax - xmin) * area.width(),
                    area.bottom() - (value - ymin) / max(1, ymax - ymin) * area.height())
                    for stamp, value in segment])
                if len(polygon) == 1:
                    painter.drawEllipse(polygon[0], 2, 2)
                else:
                    painter.drawPolyline(polygon)
