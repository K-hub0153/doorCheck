"""Render the POS product template once for both printer languages."""
import subprocess
import sys

from PIL import Image

from src.utils.config import get_resource_path
from src.utils.label_template import (apply_print_transform, load_product_template,
                                      render_template, tspl_bitmap)
from .printer_config import load_printer, protocol_for


def render_label(sn, printer_config, settings):
    template = load_product_template(printer_config, 'pos')
    # 支持临时覆盖模板参数（用于打印配置界面的预览和测试打印）
    override = printer_config.get('_override_template', {})
    # 打印参数从 label_pos.yaml 读取，settings 只包含 printer_name 和 protocol
    dpi = override.get('design_dpi', template.get('design_dpi', 203))
    width = override.get('paper_width', template.get('paper_width', 50))
    height = override.get('paper_height', template.get('paper_height', 30))
    scale = override.get('print_scale', template.get('print_scale', 1))
    design_width = template.get('paper_width', width)
    design_height = template.get('paper_height', height)
    if not (100 <= dpi <= 2400 and 0.1 <= scale <= 3 and
            10 <= width <= 200 and 10 <= height <= 200 and
            0 < design_width <= 200 and 0 < design_height <= 200 and
            max(width * height * max(1, scale ** 2), design_width * design_height)
            * (dpi / 25.4) ** 2 <= 25_000_000):
        raise ValueError('标签尺寸或分辨率超出可打印范围')
    image = render_template(template, dpi, width, height, sn)
    mark = template.get('product_mark')
    if mark:
        # Match the shared renderer's centering when the paper differs from the design.
        ratio = dpi / template['design_dpi']
        x = (image.width - round(design_width * dpi / 25.4)) // 2 + round(mark['x'] * ratio)
        y = (image.height - round(design_height * dpi / 25.4)) // 2 + round(mark['y'] * ratio)
        with Image.open(get_resource_path(mark['image'])) as source:
            w = round(mark['width'] * ratio)
            h = round(w * source.height / source.width)
            symbol = source.convert('L').resize((w, h), Image.Resampling.LANCZOS)
            image.paste(symbol.point(lambda v: 255 if v >= template.get('threshold', 160) else 0,
                                     mode='1'), (x, y))
    # 合并 template 和 override，用于 apply_print_transform
    transform_config = dict(template)
    transform_config.update(override)
    image = apply_print_transform(image, dpi, transform_config)
    # PIL may store white canvas pixels as either 1 or 255 after scaling.
    return image.point(lambda v: 255 if v else 0)


def label_commands(sn, printer_config, settings):
    protocol = protocol_for(settings)
    image = render_label(sn, printer_config, settings)
    if protocol == 'tspl':
        # 从模板读取纸张尺寸（支持 override）
        template = load_product_template(printer_config, 'pos')
        override = printer_config.get('_override_template', {})
        width = override.get('paper_width', template.get('paper_width', 50))
        height = override.get('paper_height', template.get('paper_height', 30))
        return tspl_bitmap(image, width, height)
    # A ZPL set bit prints black. PIL stores black as zero in mode 1.
    pixels = image.point(lambda v: 255 - v).tobytes()
    stride = (image.width + 7) // 8
    return (f'^XA\n^PW{image.width}\n^LL{image.height}\n^LH0,0\n'
            f'^FO0,0^GFA,{len(pixels)},{len(pixels)},{stride},{pixels.hex().upper()}^FS\n'
            '^XZ\n').encode('ascii')


def send_windows(name, raw):
    import win32print
    handle = win32print.OpenPrinter(name)
    try:
        win32print.StartDocPrinter(handle, 1, ('POS SN', None, 'RAW'))
        try:
            win32print.StartPagePrinter(handle)
            if win32print.WritePrinter(handle, raw) != len(raw):
                raise RuntimeError('打印任务数据不完整')
            win32print.EndPagePrinter(handle)
            win32print.EndDocPrinter(handle)
        except Exception:
            win32print.AbortPrinter(handle)
            raise
    finally:
        win32print.ClosePrinter(handle)


def print_label(sn, printer_config, settings=None):
    settings = load_printer() if settings is None else settings
    raw = label_commands(sn, printer_config, settings)
    name = settings['printer_name']
    if sys.platform == 'darwin':
        job = subprocess.run(['/usr/bin/lp', '-d', name, '-o', 'raw'], input=raw,
                             capture_output=True, timeout=12)
        if job.returncode:
            raise RuntimeError(f'请检查 macOS 标签打印队列 {name}')
    elif sys.platform == 'win32':
        send_windows(name, raw)
    else:
        raise RuntimeError('POS 标签打印支持 Windows 和 macOS')
    return True
