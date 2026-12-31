"""POS runtime files. Never search PATH for the packaged ADB client."""
import os
import platform
import sys
from pathlib import Path

from src.pos_aging import aging_apk_path


def resources():
    return Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[3])) / 'assets' / 'pos_check'


def adb_path(system=None):
    system = system or platform.system()
    if system == 'Windows':
        return resources() / 'windows' / 'adb.exe'
    if system == 'Darwin':
        return resources() / 'macos' / 'adb'
    raise RuntimeError('POS 离线工具支持 Windows 和 macOS')


def verify(system):
    files = [resources() / 'pos.apk', resources() / 'ethernet.dex', aging_apk_path()]
    if system in ('Windows', 'Darwin'):
        adb = adb_path(system)
        files.append(adb)
        if system == 'Windows':
            files.extend(adb.with_name(name) for name in
                         ('AdbWinApi.dll', 'AdbWinUsbApi.dll', 'libwinpthread-1.dll'))
        elif not os.access(adb, os.X_OK):
            raise RuntimeError('macOS ADB 缺少执行权限')
    for file in files:
        if not file.is_file() or not file.stat().st_size:
            raise RuntimeError(f'POS 离线资源缺失 {file}')
