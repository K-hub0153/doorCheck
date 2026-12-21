"""POS printer discovery and station-specific calibration."""
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from src.utils.paths import get_app_dir


def config_path():
    return Path(get_app_dir()) / 'config' / 'pos_check' / 'config.yaml'


def load_printer():
    """从 config.yaml 的 printer 节加载打印机设置（仅硬件相关：名称、协议）。

    打印模板参数（dpi、paper_width、paper_height、print_scale、offset_*）从
    label_pos.yaml 读取，由前端打印配置界面修改。
    """
    path = config_path()
    if not path.exists():
        return {}

    try:
        cfg = yaml.safe_load(path.read_text(encoding='utf-8'))
    except (yaml.YAMLError, UnicodeError) as exc:
        raise ValueError('POS 配置文件格式错误，请重新配置') from exc

    settings = cfg.get('printer', {})

    # 只保留硬件相关字段；打印模板参数从 label_pos.yaml 读取
    return {
        'printer_name': settings.get('printer_name', ''),
        'protocol': settings.get('protocol', 'auto'),
    }


def save_printer(settings):
    """将打印机名称和协议保存回 config.yaml 的 printer 节。"""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    try:
        cfg = yaml.safe_load(path.read_text(encoding='utf-8'))
    except (yaml.YAMLError, UnicodeError):
        cfg = {}

    # 确保 printer 节存在
    if 'printer' not in cfg:
        cfg['printer'] = {}

    # 只保存硬件相关字段
    if 'printer_name' in settings:
        cfg['printer']['printer_name'] = settings['printer_name']
    if 'protocol' in settings:
        cfg['printer']['protocol'] = settings['protocol']

    # 原子写入
    with NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', delete=False) as tmp:
        yaml.safe_dump(cfg, tmp, allow_unicode=True, sort_keys=False)
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def detect_dpi(name):
    match = re.search(r'(?<!\d)(\d{3,4})\s*dpi\b', name, re.I)
    if match and 100 <= int(match[1]) <= 2400:
        return int(match[1])
    if sys.platform == 'win32' and name:
        try:
            import win32print
            handle = win32print.OpenPrinter(name)
            try:
                mode = win32print.GetPrinter(handle, 2).get('pDevMode')
                values = [getattr(mode, attr, None) for attr in ('PrintQuality', 'YResolution')]
                return max((v for v in values if isinstance(v, int) and 100 <= v <= 2400), default=None)
            finally:
                win32print.ClosePrinter(handle)
        except Exception:
            # Drivers may not expose a resolution. The operator can select it manually.
            return None


def protocol_for(settings):
    name = settings.get('printer_name', '').strip()
    if not name:
        raise ValueError('请在“打印配置”中选择打印机并保存')
    protocol = settings.get('protocol', 'auto')
    if protocol == 'auto':
        if re.search(r'zdesigner|zebra|zpl', name, re.I):
            return 'zpl'
        if re.search(r'xprinter|xp-[tnd]|tsc|tspl', name, re.I):
            return 'tspl'
    if protocol not in ('tspl', 'zpl'):
        raise ValueError('无法识别打印机协议，请在打印配置中选择 ZPL 或 TSPL')
    return protocol


def printer_names():
    if sys.platform == 'darwin':
        result = subprocess.run(['/usr/bin/lpstat', '-p'], capture_output=True, text=True,
                                env=dict(os.environ, LC_ALL='C'), timeout=5)
        return [line.split()[1] for line in result.stdout.splitlines() if line.startswith('printer ')]
    if sys.platform == 'win32':
        import win32print
        flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
        return [entry[2] for entry in win32print.EnumPrinters(flags)]
    return []
