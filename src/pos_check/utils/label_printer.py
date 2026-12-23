"""Render the POS product template once for both printer languages."""
import subprocess
import sys

from PIL import Image, ImageOps

from src.utils.config import get_resource_path
from src.utils.label_template import (apply_print_transform, load_product_template,
                                      render_template, tspl_bitmap)
from .printer_config import load_printer, protocol_for


def normalize_pos_template(template):
    """补齐 POS 打印参数，保留模板自身的坐标和尺寸。"""
    template.setdefault('design_dpi', 203)
    # 旧版配置页将打印机 DPI 写入 design_dpi，但没有换算原来的 203 DPI 坐标。
    if 'dpi' not in template:
        template['dpi'] = template['design_dpi']
        template['design_dpi'] = 203
    template.setdefault('paper_width_mm', template.get('paper_width', 50))
    template.setdefault('paper_height_mm', template.get('paper_height', 30))
    return template


def _render_label(sn, printer_config):
    template = normalize_pos_template(load_product_template(printer_config, 'pos'))
    # 试打和正式打印使用相同的输出参数，保留模板原始坐标和画布尺寸。
    output = {**template, **printer_config.get('_override_template', {})}
    dpi = output['dpi']
    width, height = output['paper_width_mm'], output['paper_height_mm']
    scale = output.get('print_scale', 1)
    design_width = template.get('paper_width', width)
    design_height = template.get('paper_height', height)
    if not (100 <= dpi <= 2400 and 100 <= template['design_dpi'] <= 2400 and 0.1 <= scale <= 3 and
            10 <= width <= 200 and 10 <= height <= 200 and
            0 < design_width <= 200 and 0 < design_height <= 200 and
            max(width * height * max(1, scale ** 2), design_width * design_height)
            * (dpi / 25.4) ** 2 <= 25_000_000):
        raise ValueError('标签尺寸或分辨率超出可打印范围')
    if dpi <= 300:
        # 只调文字蒙版，保留显式指定的字段阈值。整点描边容易糊住小字内部空隙。
        threshold = template.get('low_dpi_text_threshold', 192)
        for field in template['fields']:
            if field.get('type') != 'qrcode':
                field.setdefault('text_threshold', threshold)
    image = render_template(template, dpi, width, height, sn)
    mark = template.get('product_mark')
    if mark:
        # Match the shared renderer's centering when the paper differs from the design.
        ratio = dpi / template['design_dpi']
        x = (image.width - round(design_width * dpi / 25.4)) // 2 + round(mark['x'] * ratio)
        y = (image.height - round(design_height * dpi / 25.4)) // 2 + round(mark['y'] * ratio)
        with Image.open(get_resource_path(mark['image'])) as source:
            symbol = source.convert('L')
            if mark.get('trim_white'):
                symbol = symbol.crop(ImageOps.invert(symbol).getbbox())
            w = round(mark['width'] * ratio)
            h = round(mark['height'] * ratio) if 'height' in mark else round(w * symbol.height / symbol.width)
            symbol = symbol.resize((w, h), Image.Resampling.LANCZOS)
            image.paste(symbol.point(lambda v: 255 if v >= template.get('threshold', 160) else 0,
                                     mode='1'), (x, y))
    image = apply_print_transform(image, dpi, output)
    # PIL may store white canvas pixels as either 1 or 255 after scaling.
    return image.point(lambda v: 255 if v else 0), width, height


def render_label(sn, printer_config, settings):
    image, _, _ = _render_label(sn, printer_config)
    return image


def label_commands(sn, printer_config, settings):
    protocol = protocol_for(settings)
    image, width, height = _render_label(sn, printer_config)
    if protocol == 'tspl':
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
