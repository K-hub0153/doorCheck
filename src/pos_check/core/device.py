"""ADB transport, SuperRetail controls and the temporary device fixture."""
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass

from src.pos_aging import aging_apk_path
from ..utils.runtime import adb_path, resources
from src.utils.logger import logger

PACKAGE = 'com.weidian.posfixture'
STATUS = f'/sdcard/Android/data/{PACKAGE}/files/status.json'
RETAIL_PACKAGE = 'com.weidian.retail'
DEBUG = RETAIL_PACKAGE + '/.business.debug.DebugActivity'
WINDOWS = sys.platform == 'win32'

# Only whole SCSI disks with a USB ancestor qualify. Read kernel metadata,
# independent of the partition format, mount state and negotiated USB speed.
USB_DISKS = """
for disk in /sys/block/sd*; do
    [ -e "$disk" ] || continue
    path=$(readlink -f "$disk") || continue
    size=$(cat "$disk/size") || continue
    echo "$path $size"
done
"""


def usb_storage_ports(output):
    ports = {}
    for line in output.splitlines():
        match = re.search(r'/usb\d+/.*?/(\d+-\d+(?:\.\d+)*):\d+\.\d+/.*/block/sd[a-z]+ (\d+)$', line)
        if not match or not int(match[2]):
            continue
        # The POS has a built-in hub (e.g. 1-1). Count its ports once even
        # when an external hub or multi-LUN reader exposes several disks.
        port = '.'.join(match[1].split('.')[:2])
        # sysfs reports the disk size in 512-byte sectors.
        ports[port] = f'{int(match[2]) * 512 / 1024 ** 3:.1f} GiB'
    return ports


def adb(*args, stdin=None, timeout=15):
    operation = str(args[2] if len(args) > 2 and args[0] == '-s' else args[0]) if args else 'adb'
    try:
        result = subprocess.run(
            [str(adb_path()), *args], input=stdin, capture_output=True, timeout=timeout,
            encoding='utf-8', errors='replace', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        logger.error('ADB 超时 operation=%s timeout=%ss', operation, timeout)
        raise RuntimeError('ADB 超时，请检查 USB 连接和调试授权') from None
    if result.returncode:
        logger.error('ADB 失败 operation=%s code=%s error=%s', operation, result.returncode,
                     (result.stderr or result.stdout or '').strip()[:250])
        # Do not include credentials or command arguments in exceptions.
        if stdin is not None:
            raise RuntimeError('Wi-Fi 指令执行失败')
        raise RuntimeError((result.stderr or result.stdout or 'ADB 执行失败').strip()[:250])
    return result.stdout.strip()


@dataclass(frozen=True)
class Connection:
    state: str
    transport: str = ''


def devices():
    result = {}
    for line in adb('devices', '-l', timeout=4).splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ('device', 'offline', 'unauthorized'):
            # A rapid unplug/replug can reuse the serial but changes transport_id.
            transport = next((p.split(':', 1)[1] for p in parts if p.startswith('transport_id:')), '')
            result[parts[0]] = Connection(parts[1], transport)
    logger.debug('ADB 设备扫描结果=%s', {serial: item.state for serial, item in result.items()})
    return result


def windows_usb_hint():
    """只读查询已接入的 USB 调试接口。兼容 ID 在尚未装驱动时也可用。"""
    script = r"""
$ErrorActionPreference = 'Stop'
Get-CimInstance -ClassName Win32_PnPEntity -Filter "PNPDeviceID LIKE 'USB%'" |
    Where-Object { $_.Present -ne $false -and
        ($_.CompatibleID -like 'USB\Class_FF&SubClass_42&Prot_01*' -or $_.Name -match '\bADB\b') } |
    ForEach-Object { $_.ConfigManagerErrorCode }
"""
    executable = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                              r'System32\WindowsPowerShell\v1.0\powershell.exe')
    try:
        result = subprocess.run(
            [executable, '-NoProfile', '-NonInteractive', '-Command', script],
            capture_output=True, timeout=4, check=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        return '无法读取 Windows 驱动状态，请在设备管理器检查 Android ADB Interface。'
    codes = [int(code) for code in result.stdout.split() if code.isdigit()]
    if 28 in codes:
        return 'Windows 检测到 ADB 接口缺少驱动（代码 28），请在设备管理器安装 POS 厂商的 ADB 驱动。'
    if any(codes):
        return f'Windows 检测到 ADB 接口异常（代码 {max(codes)}），请在设备管理器检查驱动。'
    if codes:
        return 'Windows 已识别 ADB 接口，请检查 POS 调试授权、驱动绑定及其他手机助手的占用情况。'
    return 'Windows 未检测到 ADB 接口，请确认 POS 的 OTG 模式和 USB 调试已开启，用数据线直连电脑。'


def discover_devices():
    """Windows 首次启动服务可能比日常轮询慢。仅启动和手动刷新时检查驱动。"""
    if WINDOWS:
        adb('start-server', timeout=12)
    found = devices()
    hint = ''
    if WINDOWS and not found:
        hint = windows_usb_hint()
        # 查询驱动期间，Windows 可能已完成 USB 枚举。
        found = devices()
    logger.info('POS ADB 发现完成 count=%d states=%s hint=%s', len(found),
                {serial: item.state for serial, item in found.items()}, hint or 'none')
    return found, hint


def serial_from_cpuinfo(output):
    match = re.search(r'^Serial\s*:\s*(\S+)', output, re.M)
    sn = match[1] if match else ''
    if not re.fullmatch('[a-zA-Z0-9_-]{3,100}', sn) or sn.lower() in ('unknown', 'null') or not sn.strip('0'):
        raise RuntimeError('无法从 /proc/cpuinfo 获取有效 SN，禁止用 ADB 编号替代')
    return sn


def retail_version_name(output):
    # Updated system apps also have a factory copy in "Hidden system packages".
    active = False
    retail = False
    for line in output.splitlines():
        if line and not line[0].isspace():
            active = line.strip() == 'Packages:'
            retail = False
        elif active:
            entry = line.strip()
            if entry.startswith('Package ['):
                retail = entry.startswith(f'Package [{RETAIL_PACKAGE}]')
            elif retail and entry.startswith('versionName='):
                version = entry.partition('=')[2].strip()
                if version and version.lower() not in ('null', 'unknown'):
                    return version
                break
    raise RuntimeError('无法读取微店24收银台当前版本，请检查应用是否已安装')


def wifi_info(output, ssid):
    info = re.search(r'SSID: "(.+?)", BSSID: .*?IP: /([\d.]+), .*?Supplicant state: COMPLETED.*?RSSI: (-?\d+)', output)
    if info and info[1] == ssid and info[2] != '0.0.0.0':
        return f'{ssid}  {info[2]}  {info[3]} dBm'
    return ''


@dataclass(frozen=True)
class Network:
    ssid: str
    security: str
    connected: bool = False


def scan_results(output, status):
    """Parse Android's list-scan-results table, keeping the strongest AP per SSID."""
    match = re.search(r'^Wifi is connected to "(.*)"\s*$', status, re.M)
    if not match:
        match = re.search(r'WifiInfo: SSID: "(.*?)", BSSID:', status)
    current = match[1] if match else ''
    strongest = {}
    for line in output.splitlines():
        row = re.match(r'^\s*[\da-fA-F:]{17}\s+\d+\s+(-?\d+)\s+\S+\s+(.+?)\s+(\[.*\])\s*$', line)
        if not row:
            continue
        signal, name, flags = int(row[1]), row[2].strip(), row[3]
        if not name or name == '<unknown ssid>' or (name in strongest and strongest[name][0] >= signal):
            continue
        if 'PSK' in flags:
            security = 'psk'
        elif re.search('EAP|WEP|SAE|OWE|WAPI|DPP', flags):
            security = 'unsupported'
        else:
            security = 'open'
        strongest[name] = signal, Network(name, security, name == current)
    if current and current not in strongest:
        strongest[current] = 0, Network(current, 'unknown', True)
    return [item for _, item in sorted(strongest.values(), key=lambda entry: (
        not entry[1].connected, -entry[0], entry[1].ssid))]


def pin_button(xml, enabled):
    points = []
    for node in ET.fromstring(xml).iter('node'):
        bounds = re.findall(r'\d+', node.get('bounds', ''))
        if len(bounds) == 4 and node.get('package') == RETAIL_PACKAGE:
            x, y, right, bottom = map(int, bounds)
            points.append((node.get('text'), (x + right) // 2, (y + bottom) // 2, bottom - y))
    for label, left, row, height in points:
        if label == '霸屏开关':
            for text, x, y, _ in points:
                if text == ('开启' if enabled else '关闭') and x > left and abs(y - row) < height:
                    return x, y
    return None


class Device:
    def __init__(self, serial):
        self.serial = serial
        self.installed = self.started = self.restore_pin = False
        self.request = None

    def run(self, *args, **kw):
        return adb('-s', self.serial, *args, **kw)

    def shell(self, *parts):
        return self.run('shell', shlex.join(map(str, parts)))

    def sn(self):
        return serial_from_cpuinfo(self.shell('cat', '/proc/cpuinfo'))

    def retail_version(self):
        return retail_version_name(self.shell('dumpsys', 'package', RETAIL_PACKAGE))

    def usb_ports(self):
        return usb_storage_ports(self.run('shell', USB_DISKS))

    def activity(self):
        return self.run('shell', 'dumpsys activity activities | grep -E "ResumedActivity|mLockTaskModeState"')

    def locked(self):
        match = re.search(r'mLockTaskModeState=(\w+)', self.activity())
        if not match or match[1] not in ('NONE', 'LOCKED', 'PINNED'):
            raise RuntimeError('无法判断霸屏状态')
        return match[1] != 'NONE'

    def set_pin(self, enabled):
        if self.locked() == enabled:
            return
        # Switch only the toggle on the same row in the POS debug screen.
        output = self.shell('wm', 'size')
        width, height = map(int, re.findall(r'(\d+)x(\d+)', output)[-1])
        for attempt in range(6):
            if DEBUG not in self.activity():
                raise RuntimeError('请将 POS 停留在“微店24”调试页，以操作霸屏开关')
            path = f'/data/local/tmp/doorcheck-{uuid.uuid4().hex}.xml'
            xml = self.run('shell', f'uiautomator dump {path} >/dev/null && cat {path} && rm {path}',
                           timeout=25)
            point = pin_button(xml, enabled)
            if point:
                self.shell('input', 'tap', *point)
                time.sleep(.6)
                if self.locked() == enabled:
                    return
                break
            start, end = (3, 1) if attempt < 3 else (1, 3)
            self.shell('input', 'swipe', width // 2, height * start // 4,
                       width // 2, height * end // 4, 500)
        raise RuntimeError('霸屏切换失败，请在 POS 调试页检查“霸屏开关”')

    def install_aging_apk(self):
        apk = aging_apk_path()
        if not apk.is_file() or not apk.stat().st_size:
            raise RuntimeError('缺少 POS 老化安装包 pos-aging.apk，请检查工具安装目录。')
        result = self.run('install', '-r', str(apk), timeout=60)
        if 'Success' not in result.splitlines():
            raise RuntimeError(result[:200] or 'ADB 未返回安装成功信息')

    def prepare(self):
        if self.locked():
            self.restore_pin = True
            self.set_pin(False)
        result = self.run('install', '-r', '-g', str(resources() / 'pos.apk'), timeout=60)
        if 'Success' not in result:
            raise RuntimeError('设备端安装失败 ' + result[:120])
        self.installed = True
        self.command('start')
        self.started = True

    def close(self):
        try:
            if self.installed:
                try:
                    if self.started:
                        self.command('finish')
                        time.sleep(.5)
                finally:
                    if 'Success' not in self.run('uninstall', PACKAGE, timeout=30):
                        raise RuntimeError('产测 APK 卸载失败')
        finally:
            if self.restore_pin:
                self.set_pin(True)

    def status(self):
        status = json.loads(self.shell('cat', STATUS))
        if status.get('id') != self.request:
            raise RuntimeError('设备端未返回当前指令的结果')
        if status['error']:
            raise RuntimeError(status['error'])
        return status

    def command(self, op, arg=''):
        logger.debug('POS 设备指令开始 serial=%s op=%s', self.serial, op)
        self.request = uuid.uuid4().hex
        args = ['am', 'start', '-W', '-n', PACKAGE + '/.Fixture', '--es', 'op', op,
                '--es', 'id', self.request, '--es', 'arg', str(arg)]
        if op == 'wifi':
            output = self.run('shell', 'sh', stdin=shlex.join(args))
        else:
            output = self.shell(*args)
        if 'Error:' in output or 'Exception' in output:
            raise RuntimeError(f'设备端无法执行 {op}，请检查霸屏和安装权限')
        for _ in range(15):
            try:
                status = json.loads(self.shell('cat', STATUS))
            except (RuntimeError, ValueError):
                status = {}
            if status.get('id') == self.request:
                if status['error']:
                    raise RuntimeError(status['error'])
                logger.debug('POS 设备指令完成 serial=%s op=%s', self.serial, op)
                return status
            time.sleep(.2)
        raise RuntimeError(f'设备端指令 {op} 未返回结果')

    def scan_wifi(self):
        status = self.shell('cmd', 'wifi', 'status')
        if 'Wifi is disabled' in status:
            self.shell('svc', 'wifi', 'enable')
            time.sleep(1)
        self.shell('cmd', 'wifi', 'start-scan')
        time.sleep(2)
        output = self.shell('cmd', 'wifi', 'list-scan-results')
        return scan_results(output, self.shell('cmd', 'wifi', 'status'))

    def ethernet_enabled(self):
        output = self.shell('dumpsys', 'ethernet')
        state = re.search(r'Ethernet State:\s*(enabled|disabled)\b', output)
        if not state:
            raise RuntimeError('无法确认以太网开关状态，请检查 POS 系统版本')
        return state[1] == 'enabled'

    def wired_address(self):
        return 'inet ' in self.shell('ip', '-4', 'addr', 'show', 'eth0')

    @contextmanager
    def wireless_only(self, wait):
        if not self.ethernet_enabled() or self.shell('cat', '/sys/class/net/eth0/carrier') != '1':
            yield
            return
        had_address = self.wired_address()
        token = uuid.uuid4().hex
        base = f'/data/local/tmp/pos-net-{token}'
        self.run('push', str(resources() / 'ethernet.dex'), base + '.dex')
        try:
            self.run('shell', f'touch {base}.hold || exit 1; export CLASSPATH={base}.dex; '
                     f'nohup app_process /system/bin com.weidian.posfixture.Ethernet {token} '
                     '</dev/null >/dev/null 2>&1 & sleep 0.3')
            for _ in range(20):
                wait(.25)
                if not self.ethernet_enabled() and not self.wired_address():
                    break
            else:
                raise RuntimeError('无法临时停用有线网络，请检查 POS 以太网控制权限')
            yield
            if self.ethernet_enabled():
                raise RuntimeError('无线检测期间有线已提前恢复，请重试')
        finally:
            # Restoration must not be interrupted by the operator's stop event.
            try:
                self.shell('rm', '-f', base + '.hold')
                for _ in range(30):
                    if self.ethernet_enabled() and (not had_address or self.wired_address()):
                        break
                    time.sleep(.4)
                else:
                    raise RuntimeError('有线网络未恢复原状态，请检查网线、DHCP 和以太网开关')
            except (OSError, RuntimeError) as exc:
                raise RuntimeError(f'未能确认有线网络恢复，{exc}') from exc

    def wifi(self, ssid, password, wait):
        if not ssid:
            raise RuntimeError('请先配置 Wi-Fi')
        with self.wireless_only(wait):
            return self.connect_wifi(ssid, password, wait)

    def connect_wifi(self, ssid, password, wait):
        self.shell('svc', 'wifi', 'enable')
        for attempt in range(25):
            output = self.shell('cmd', 'wifi', 'status')
            info = wifi_info(output, ssid)
            if info:
                mac = self.shell('cat', '/sys/class/net/wlan0/address')
                if not re.fullmatch(r'(?:[\da-fA-F]{2}:){5}[\da-fA-F]{2}', mac) or mac.lower() in (
                        '00:00:00:00:00:00', '02:00:00:00:00:00', 'ff:ff:ff:ff:ff:ff'):
                    raise RuntimeError('Wi-Fi MAC 无效')
                return info, mac
            if attempt == 2:
                # Android may need several seconds to rejoin a saved network after Ethernet stops.
                # Never replace a saved, secured profile with an open one when the password is blank.
                if not password:
                    profiles = self.shell('cmd', 'wifi', 'list-networks')
                    if re.search(r'^\s*\d+\s+' + re.escape(ssid) + r'\s+\S+\s*$', profiles, re.M):
                        wait(1)
                        continue
                self.command('wifi', json.dumps(dict(ssid=ssid, password=password), ensure_ascii=False))
            wait(1)
        raise RuntimeError('指定 Wi-Fi 未连接或未取得 IP，请检查 SSID、密码和 DHCP')

    def ethernet(self, minimum):
        if self.shell('cat', '/sys/class/net/eth0/carrier') != '1':
            raise RuntimeError('网口无载波，请插入网线')
        speed = int(self.shell('cat', '/sys/class/net/eth0/speed'))
        if speed < minimum:
            raise RuntimeError(f'网口协商速率 {speed} Mbps，要求 ≥ {minimum} Mbps')
        return f'网口协商速率 {speed} Mbps'
