"""Launch CameraTester outside the PyQt5 process."""
import ctypes
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from .paths import get_app_dir


def camera_executable():
    if getattr(sys, 'frozen', False):
        base = Path(sys.executable).parent
        if sys.platform == 'darwin':
            base = base.parent / 'Helpers'
        else:
            base /= 'camera'
    else:
        base = Path(__file__).resolve().parents[2] / 'dist'
        if sys.platform == 'darwin':
            base /= platform.machine()
        base /= 'camera'
    if sys.platform == 'darwin':
        return base / 'CameraTester.app/Contents/MacOS/CameraTester'
    return base / ('CameraTester.exe' if sys.platform == 'win32' else 'CameraTester')


def camera_workdir(executable):
    if sys.platform != 'darwin':
        return executable.parent
    resources = executable.parent.parent / 'Resources'
    target = Path(get_app_dir()) / 'camera'
    if not getattr(sys, 'frozen', False):
        target = executable.parents[3] / 'runtime'
    target.mkdir(parents=True, exist_ok=True)
    for name in ('config.json', 'label_config.json'):
        if not (target / name).exists():
            shutil.copy2(resources / name, target)
    shutil.copytree(resources / 'data', target / 'data', dirs_exist_ok=True)
    return target


def launch_camera():
    executable = camera_executable()
    if not executable.is_file():
        hint = ('请重新安装包含摄像头工具的完整产测包。' if getattr(sys, 'frozen', False)
                else '请先运行 python build.py --camera-only --camera-branch dev_20261211')
        raise FileNotFoundError(f'未找到摄像头产测工具。{hint}\n{executable}')
    workdir = camera_workdir(executable)
    env = os.environ.copy()
    for key in ('QT_PLUGIN_PATH', 'QT_QPA_PLATFORM_PLUGIN_PATH', 'QML2_IMPORT_PATH',
                'QML_IMPORT_PATH', 'DYLD_LIBRARY_PATH', 'DYLD_FRAMEWORK_PATH'):
        env.pop(key, None)
    frozen = getattr(sys, 'frozen', False)
    if frozen and sys.platform.startswith('linux'):
        if 'LD_LIBRARY_PATH_ORIG' in env:
            env['LD_LIBRARY_PATH'] = env['LD_LIBRARY_PATH_ORIG']
        else:
            env.pop('LD_LIBRARY_PATH', None)
    # A PyInstaller onefile process sets a DLL search path inherited by children.
    if frozen and sys.platform == 'win32':
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    try:
        process = subprocess.Popen([str(executable)], cwd=workdir, env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
    finally:
        if frozen and sys.platform == 'win32':
            ctypes.windll.kernel32.SetDllDirectoryW(sys._MEIPASS)
    try:
        status = process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        return process.pid
    if status:
        raise OSError(f'摄像头程序启动失败（退出码 {status}），请检查运行库和 {workdir / "logs"}。')
    return process.pid
