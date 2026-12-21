"""POS station label setup and sample printing."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtWidgets import (QDialog, QDoubleSpinBox, QGridLayout, QHBoxLayout, QLabel,
                             QMessageBox, QPushButton, QRadioButton, QSpinBox, QVBoxLayout)

from src.utils.label_template import load_product_template
from src.utils.paths import get_app_dir
from .controls import Dropdown
from ..utils.printer_config import detect_dpi, load_printer, printer_names, protocol_for, save_printer
from ..utils.label_printer import render_label, print_label

SAMPLE_SN = 'TEST123456'


def spin(value, low, high, step=1, suffix=' mm'):
    control = QSpinBox() if step == 1 else QDoubleSpinBox()
    control.setRange(low, high)
    control.setSingleStep(step)
    control.setSuffix(suffix)
    control.setValue(value)
    control.setMinimumHeight(32)
    return control


class PosPrinterDialog(QDialog):
    def __init__(self, parent, printer_config):
        super().__init__(parent)
        self.printer_config = printer_config
        self.setWindowTitle('POS 打印配置')
        self.setMinimumWidth(550)

        # 加载模板配置（label_pos.yaml）
        layout = load_product_template(printer_config, 'pos')

        # 加载打印机名称和协议（config.yaml 的 printer 节）
        try:
            printer_settings = load_printer()
        except ValueError as exc:
            QMessageBox.warning(self, 'POS 打印配置', str(exc))
            printer_settings = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(12)
        row = QHBoxLayout()
        row.addWidget(QLabel('标签打印机'))
        self.printer_combo = Dropdown()
        self.printer_combo.setEditable(True)
        self.printer_combo.setInsertPolicy(Dropdown.NoInsert)
        self.printer_combo.lineEdit().setPlaceholderText('选择打印机或输入系统队列名')
        self.printer_combo.lineEdit().setStyleSheet('border: none; padding: 0;')
        row.addWidget(self.printer_combo, 1)
        self.scan_button = QPushButton('刷新列表')
        self.scan_button.clicked.connect(self.scan_printers)
        row.addWidget(self.scan_button)
        root.addLayout(row)

        row = QHBoxLayout()
        row.addWidget(QLabel('指令协议'))
        self.auto_radio = QRadioButton('自动识别')
        self.zpl_radio = QRadioButton('ZPL')
        self.tspl_radio = QRadioButton('TSPL')
        for mode, radio in [('auto', self.auto_radio), ('zpl', self.zpl_radio), ('tspl', self.tspl_radio)]:
            row.addWidget(radio)
            radio.setChecked(mode == printer_settings.get('protocol', 'auto'))
        row.addStretch()
        self.protocol_label = QLabel()
        row.addWidget(self.protocol_label)
        root.addLayout(row)

        form = QGridLayout()
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(8)
        self.dpi_combo = Dropdown()
        self.dpi_combo.addItems(['203', '300', '600'])
        self.scale_spin = spin(layout.get('print_scale', 1), 0.1, 3, 0.05, ' ×')
        self.width_spin = spin(layout.get('paper_width', 50), 10, 200)
        self.height_spin = spin(layout.get('paper_height', 30), 10, 200)
        self.offset_x_spin = spin(layout.get('offset_x_mm', 0), -50, 50, 0.1)
        self.offset_y_spin = spin(layout.get('offset_y_mm', 0), -50, 50, 0.1)
        controls = [('分辨率 (DPI)', self.dpi_combo), ('整体缩放', self.scale_spin),
                    ('标签宽度', self.width_spin), ('标签高度', self.height_spin),
                    ('水平偏移 (+右)', self.offset_x_spin), ('垂直偏移 (+下)', self.offset_y_spin)]
        for i, (title, control) in enumerate(controls):
            form.addWidget(QLabel(title), i // 2, i % 2 * 2)
            form.addWidget(control, i // 2, i % 2 * 2 + 1)
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        root.addLayout(form)

        paper = '含统一底图' if printer_config.get('print_background') else '预印纸，仅打印内容'
        root.addWidget(QLabel(f'机身标签预览 · {paper}'))
        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setFixedHeight(190)
        self.preview.setStyleSheet('background: #e8eef5; border-radius: 6px;')
        root.addWidget(self.preview)
        row = QHBoxLayout()
        self.test_button = QPushButton('测试打印')
        self.test_button.clicked.connect(self.test_print)
        row.addWidget(self.test_button)
        row.addWidget(QLabel('试打不会上传产测数据'))
        row.addStretch()
        cancel = QPushButton('取消')
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        self.save_button = QPushButton('保存配置')
        self.save_button.setObjectName('primary')
        self.save_button.clicked.connect(self.save_config)
        row.addWidget(self.save_button)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        root.addLayout(row)

        self.preview_timer = QTimer(self)
        self.preview_timer.setSingleShot(True)
        self.preview_timer.timeout.connect(self.update_preview)
        self.dpi_combo.currentTextChanged.connect(lambda: self.preview_timer.start(100))
        for _, control in controls[1:]:
            control.valueChanged.connect(lambda: self.preview_timer.start(100))
        self.printer_combo.currentTextChanged.connect(self.update_protocol)
        self.auto_radio.toggled.connect(self.update_protocol)
        self.printer_combo.activated[str].connect(self.select_printer)
        self.printer_combo.lineEdit().textEdited.connect(self.detect_typed_dpi)
        self.printer_combo.setEditText(printer_settings.get('printer_name', ''))
        self.scan_printers()
        # 从模板读取 DPI
        self.set_dpi(layout.get('design_dpi', 203))
        self.update_preview()

    def scan_printers(self):
        name = self.printer_combo.currentText().strip()
        try:
            names = list(dict.fromkeys(printer_names()))
        except Exception as exc:
            QMessageBox.warning(self, '扫描打印机', str(exc))
            names = []
        self.printer_combo.clear()
        self.printer_combo.addItems(names)
        if name:
            self.printer_combo.setCurrentText(name)
        elif names:
            self.select_printer(names[0])
        self.update_protocol()

    def update_protocol(self):
        self.protocol_label.setVisible(self.auto_radio.isChecked())
        name = self.printer_combo.currentText().strip()
        try:
            detected = '识别为 ' + protocol_for({'printer_name': name}).upper()
        except ValueError:
            detected = '请手动选择协议' if name else '请选择打印机'
        self.protocol_label.setText(detected)

    def set_dpi(self, dpi):
        if dpi:
            if self.dpi_combo.findText(str(dpi)) < 0:
                self.dpi_combo.addItem(str(dpi))
            self.dpi_combo.setCurrentText(str(dpi))

    def select_printer(self, name):
        self.set_dpi(detect_dpi(name))

    def detect_typed_dpi(self, name):
        if name.lower().endswith('dpi'):
            self.select_printer(name)

    def values(self):
        """返回硬件相关设置（打印机名和协议）"""
        return dict(printer_name=self.printer_combo.currentText().strip(),
                    protocol='zpl' if self.zpl_radio.isChecked() else
                             'tspl' if self.tspl_radio.isChecked() else 'auto')

    def template_values(self):
        """返回模板参数（用于预览和测试打印）"""
        return dict(design_dpi=int(self.dpi_combo.currentText()),
                    paper_width=self.width_spin.value(), paper_height=self.height_spin.value(),
                    print_scale=self.scale_spin.value(), offset_x_mm=self.offset_x_spin.value(),
                    offset_y_mm=self.offset_y_spin.value())

    def update_preview(self):
        try:
            # 预览时临时应用当前界面的模板参数
            template_params = self.template_values()
            # 构造一个临时 printer_config，包含当前界面的模板参数
            temp_config = dict(self.printer_config)
            temp_config['_override_template'] = template_params
            image = render_label(SAMPLE_SN, temp_config, self.values()).convert('RGB')
            raw = image.tobytes()
            bitmap = QImage(raw, image.width, image.height, image.width * 3, QImage.Format_RGB888)
            self.preview.setPixmap(QPixmap.fromImage(bitmap).scaled(
                470, 170, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        except Exception as exc:
            self.preview.setText(str(exc))

    def test_print(self):
        try:
            # 测试打印也应用当前界面的模板参数
            template_params = self.template_values()
            temp_config = dict(self.printer_config)
            temp_config['_override_template'] = template_params
            print_label(SAMPLE_SN, temp_config, self.values())
        except Exception as exc:
            QMessageBox.warning(self, '测试打印失败', str(exc))
            return
        QMessageBox.information(self, '测试打印', '已发送测试标签，请检查出纸。试打不会上传产测数据。')

    def save_config(self):
        try:
            # 验证硬件配置
            hardware = self.values()
            protocol_for(hardware)

            # 验证模板参数
            template_params = self.template_values()
            temp_config = dict(self.printer_config)
            temp_config['_override_template'] = template_params
            render_label(SAMPLE_SN, temp_config, hardware)

            # 1. 保存打印机名称和协议到 config.yaml
            save_printer(hardware)

            # 2. 保存模板参数到 label_pos.yaml
            template_path = self.printer_config['label_templates']['pos']
            full_path = Path(get_app_dir()) / template_path
            try:
                template = yaml.safe_load(full_path.read_text(encoding='utf-8'))
            except Exception as exc:
                raise ValueError(f'无法读取标签模板: {exc}')

            # 更新模板参数
            template['design_dpi'] = template_params['design_dpi']
            template['paper_width'] = template_params['paper_width']
            template['paper_height'] = template_params['paper_height']
            template['print_scale'] = template_params['print_scale']
            template['offset_x_mm'] = template_params['offset_x_mm']
            template['offset_y_mm'] = template_params['offset_y_mm']

            # 原子写入
            with NamedTemporaryFile(dir=full_path.parent, mode='w', encoding='utf-8', delete=False) as tmp:
                yaml.safe_dump(template, tmp, allow_unicode=True, sort_keys=False)
            try:
                os.replace(tmp.name, full_path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

        except Exception as exc:
            QMessageBox.warning(self, '保存打印配置失败', str(exc))
            return
        self.accept()
