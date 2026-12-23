import glob
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from .kernel_log import KernelLog


def read(path, default=''):
    try:
        return Path(path).read_text(errors='replace').strip().replace('\x00', '')
    except OSError:
        return default


def command(args, timeout=3):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=timeout, encoding='utf-8', errors='replace')
    if result.returncode:
        raise RuntimeError('%s: %s' % (args[0], result.stderr.strip()[:400]))
    return result.stdout.strip()


def temperatures():
    result = {}
    for path in glob.glob('/sys/class/thermal/thermal_zone*/temp'):
        try:
            result[path] = int(read(path)) / 1000.0
        except ValueError:
            continue
    return result


def memory():
    result = {}
    for line in read('/proc/meminfo').splitlines():
        parts = line.split()
        if len(parts) > 1:
            result[parts[0].rstrip(':')] = int(parts[1]) * 1024
    return result


def probe():
    sn = read('/etc/serial-id')
    stable_board = ' '.join([read('/proc/device-tree/compatible'), read('/proc/device-tree/model'),
                             read('/sys/firmware/devicetree/base/compatible')])
    board = stable_board + ' ' + read('/proc/cpuinfo')
    lower = board.lower()
    chip = 'wdse' if 'rk3576' in lower else ('hisi' if '310p' in lower else 'unknown')
    expected = 'wdse' if sn.lower().startswith('wdse') else ('hisi' if sn.lower().startswith('hisi') else 'unknown')
    disks = []
    for path in Path('/sys/block').glob('*'):
        name = path.name
        if name.startswith(('loop', 'ram', 'dm-', 'zram', 'md')):
            continue
        if read(path / 'removable') != '0' or 'usb' in str(path.resolve()).lower():
            continue
        serial = read(path / 'device/serial') or read(path / 'device/cid')
        if not serial and shutil.which('lsblk'):
            try:
                serial = command(['lsblk', '-dn', '-o', 'SERIAL', '/dev/' + name])
            except Exception:
                pass
        disks.append({'name': name, 'model': read(path / 'device/model'),
                      'serial': serial,
                      'size_bytes': int(read(path / 'size', '0')) * 512,
                      'sysfs': str(path.resolve()),
                      'media_type': ('emmc' if name.startswith('mmcblk') and read(path / 'device/type') == 'MMC'
                                     else 'ssd' if name.startswith(('nvme', 'sd')) and read(path / 'queue/rotational') == '0'
                                     else 'unknown'),
                      'emmc_lifetime': read(path / 'device/life_time'),
                      'emmc_pre_eol': read(path / 'device/pre_eol_info')})
    return {'sn': sn, 'chip': chip, 'sn_chip': expected, 'arch': platform.machine(),
            'firmware': read('/etc/os-release'), 'kernel': platform.release(),
            'boot_id': read('/proc/sys/kernel/random/boot_id'),
            'fingerprint': hashlib.sha256((sn + stable_board + read('/etc/machine-id') + platform.machine()).encode()).hexdigest(),
            'memory': memory(), 'disks': disks, 'temperatures': temperatures(),
            'tools': {k: shutil.which(k) for k in ('stress-ng', 'fio', 'findmnt', 'i2cget')},
            'python': platform.python_version(), 'libc': platform.libc_ver(),
            'utc': datetime.now(timezone.utc).isoformat(),
            'cpu_count': os.cpu_count() or 1}


class SystemCollector:
    def __init__(self):
        self.previous_cpu = None
        self.kernel_log = KernelLog(command)

    def close(self):
        self.kernel_log.close()

    def sample(self):
        cpu = {'busy_pct': None, 'user_pct': None, 'system_pct': None, 'iowait_pct': None}
        fields = read('/proc/stat').partition('\n')[0].split()
        values = None
        if fields[:1] == ['cpu'] and len(fields) >= 9 and all(v.isdecimal() for v in fields[1:9]):
            values = [int(v) for v in fields[1:9]]
        else:
            cpu['error'] = '未获取完整的 /proc/stat CPU 计数'
        if self.previous_cpu and values:
            delta = [a - b for a, b in zip(values, self.previous_cpu)]
            total = sum(delta)
            if total > 0:
                cpu = {'busy_pct': (total - delta[3] - delta[4]) * 100.0 / total,
                       'user_pct': (delta[0] + delta[1]) * 100.0 / total,
                       'system_pct': delta[2] * 100.0 / total, 'iowait_pct': delta[4] * 100.0 / total}
        if values:
            self.previous_cpu = values
        freq = {p: read(p) for p in glob.glob('/sys/devices/system/cpu/cpufreq/policy*/scaling_cur_freq')}
        return {'sample_monotonic': time.monotonic(), 'sample_utc': datetime.now(timezone.utc).isoformat(),
                'cpu': cpu, 'temperature_c': temperatures(), 'memory': memory(),
                'frequency_khz': freq, 'load': read('/proc/loadavg'),
                'diskstats': read('/proc/diskstats'), 'vmstat': read('/proc/vmstat'),
                **self.kernel_log.sample()}


def battery_sample(bus):
    registers = {'mode': 0x03, 'temperature': 0x08, 'voltage': 0x09, 'current': 0x0A,
                 'soc': 0x0D, 'absolute_soc': 0x0E, 'remaining': 0x0F,
                 'fcc': 0x10, 'status': 0x16, 'cycles': 0x17, 'design': 0x18}
    raw, errors = {}, {}
    for key, address in registers.items():
        try:
            value = command(['i2cget', '-y', str(bus), '0x0b', hex(address), 'w'], timeout=1)
            if not re.fullmatch(r'0x[0-9a-fA-F]{4}', value):
                raise ValueError('invalid word')
            raw[key] = int(value, 16)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            errors[key] = str(exc)
    # 状态读取失败不能视为 0x48C0 已恢复，沿用必读项的重试上限。
    required = ('temperature', 'voltage', 'current', 'soc', 'status')
    current = raw.get('current')
    if current is not None and current >= 32768:
        current -= 65536
    return {'valid': all(k in raw for k in required), 'raw': raw, 'errors': errors,
            'temperature_c': raw['temperature'] / 10.0 - 273.15 if 'temperature' in raw else None,
            'voltage_mv': raw.get('voltage'), 'current_ma': current, 'soc_pct': raw.get('soc'),
            'capacity_unit': ('10mWh' if raw['mode'] & 0x8000 else 'mAh') if 'mode' in raw else 'unknown'}


def battery_identity(bus):
    result = {}
    if not shutil.which('i2ctransfer'):
        return {'manufacturer': None, 'model': None, 'note': '缺少可选的 i2ctransfer'}
    for key, register in (('manufacturer', '0x20'), ('model', '0x21')):
        try:
            output = command(['i2ctransfer', '-y', str(bus), 'w1@0x0b', register, 'r33'], 2)
            data = [int(v, 16) for v in output.split()]
            if not data or not 1 <= data[0] <= 32 or len(data) < data[0] + 1:
                raise ValueError('SBS block 长度无效')
            result[key] = bytes(data[1:1 + data[0]]).decode('ascii', errors='replace').rstrip('\x00')
            result[key + '_raw'] = output
        except Exception as exc:
            result[key] = None
            result[key + '_error'] = str(exc)
    return result


def storage_target(directory, disks, allow_overlay=False):
    path = Path(directory).resolve(strict=True)
    if not path.is_dir():
        raise ValueError('存储目标目录不存在')
    mount = json.loads(command(['findmnt', '-J', '-T', str(path), '-o', 'SOURCE,FSTYPE,TARGET,OPTIONS']))['filesystems'][0]
    if 'ro' in mount.get('options', '').split(','):
        raise ValueError('目录 %s 位于只读文件系统' % path)
    if mount['fstype'] == 'overlay':
        if not allow_overlay:
            raise ValueError('存储测试目录 %s 位于 overlay 联合文件系统，'
                             '请改用直接挂载内置盘的可写目录（如 /data）；不会自动改写测试路径' % path)
        # 日志无需 direct I/O，但仍须确认实际写入层对应唯一内置物理盘。
        options = mount.get('options', '').split(',')
        upper_dirs = [option.partition('=')[2] for option in options if option.startswith('upperdir=')]
        if 'rw' not in options or len(upper_dirs) != 1 or not Path(upper_dirs[0]).is_absolute():
            raise ValueError('日志目录 %s 的 overlay 缺少可核验的可写 upperdir' % path)
        # 不继续接受嵌套 overlay、tmpfs 或无法核验的设备映射。
        backing = storage_target(upper_dirs[0], disks)
        return dict(backing, directory=str(path), mount=mount,
                    backing_directory=backing['directory'], backing_mount=backing['mount'],
                    free_bytes=min(backing['free_bytes'], shutil.disk_usage(path).free))
    # 压测只接受内置物理盘的直接挂载，避免错误落盘或降低 direct I/O 要求。
    source = mount['source'].split('[')[0]
    if not source.startswith('/dev/') or mount['fstype'] in ('tmpfs', 'overlay', 'squashfs'):
        raise ValueError('目标不是已验证的物理盘文件系统: ' + str(mount))
    name = Path(os.path.realpath(source)).name
    candidates = [d for d in disks if name == d['name'] or
                  re.fullmatch(re.escape(d['name']) + (r'p\d+' if d['name'][-1].isdigit() else r'\d+'), name)]
    if len(candidates) != 1:
        raise ValueError('目标未映射到唯一内置盘: ' + source)
    disk = candidates[0]
    if not disk['serial']:
        raise ValueError('无法读取目标盘序列号/CID，不能可靠追踪写入预算')
    identity = {key: disk[key] for key in ('serial', 'model', 'size_bytes')}
    return dict(disk, directory=str(path), mount=mount, free_bytes=shutil.disk_usage(path).free,
                identity=hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest())
