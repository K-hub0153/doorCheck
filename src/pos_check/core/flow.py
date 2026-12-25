"""Ordered station tests. All device operations run on the worker thread."""
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from src.qrcode_print.validators import extract_sn
from src.utils.logger import logger

STATIONS = {'functional': '功能测试', 'screen': '保压后屏幕测试'}
# Index order matches the offline fixture's colors array.
SCREEN_COLORS = ('红色', '橙色', '黄色', '绿色', '蓝色', '靛色', '紫色', '白色', '黑色')
COMMON = {'SN': '设备识别', 'MODE': '霸屏与生产模式'}
TESTS = {
    'functional': {**COMMON, 'VERSION': '软件版本校验', 'WIFI': '无线网络与 MAC',
                   'ETH': '有线网口', 'USB': 'USB 接口',
                   'SPEAKER': '喇叭与音量', 'MIC': '录音与 3.5 mm 耳机回放',
                   'LIGHT': '屏幕亮度', 'TOUCH': '触摸方格'},
    'screen': {**COMMON, 'SCREEN': '烤鸡与屏幕检查', 'SCAN': '机身标签核对'},
}
for steps in TESTS.values():
    steps['EXIT'] = '退出与恢复霸屏'


@dataclass
class Report:
    station: str
    serial: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    sn: str = ''
    model: str = ''
    mac: str = ''
    items: dict = field(default_factory=dict)
    # Which checks ran during this attempt. Printing releases the entire latest snapshot.
    measured: list = field(default_factory=list)
    restore_pin: bool = False
    expected_version: str = ''

    @property
    def missing(self):
        return [key for key in TESTS[self.station] if self.items.get(key, {}).get('results') != 'PASS']

    @property
    def can_print(self):
        return self.station == 'functional' and self.passed

    @property
    def passed(self):
        return bool(self.sn) and not self.missing and not self.restore_pin


class Stopped(RuntimeError):
    """Explicit operator interruption, distinct from a failed measurement."""


class DeviceChanged(RuntimeError):
    pass


class Flow:
    def __init__(self, device, config, report, ui):
        self.device, self.config, self.report = device, config, report
        self.ui = ui
        self.stopped = False

    def step(self, key, test):
        start = datetime.now().isoformat(' ', 'seconds')
        logger.info('POS 测试开始 serial=%s station=%s item=%s', self.report.serial, self.report.station, key)
        self.ui.progress(key, '执行中', '')
        result = 'FAIL'
        try:
            if key != 'EXIT':
                self.ui.pause(0)
            detail = test()
            # EXIT has already restored the device and removed the fixture.
            # Do not let a previously requested stop turn a successful cleanup
            # into a misleading "operator stopped" result.
            if key != 'EXIT':
                self.ui.pause(0)
            result = 'PASS'
        except (Stopped, DeviceChanged) as exc:
            self.stopped = True
            detail = str(exc)
            logger.warning('POS 测试中断 serial=%s item=%s detail=%s', self.report.serial, key, detail)
        except (RuntimeError, ValueError, OSError) as exc:
            # Device/environment checks report a normal item-level failure.
            # Keep the detail in the report without producing a misleading
            # traceback for an operator-actionable condition.
            detail = str(exc) or '执行失败'
            logger.warning('POS 测试项未通过 serial=%s item=%s detail=%s',
                           self.report.serial, key, detail)
        except Exception as exc:
            detail = str(exc) or '执行失败'
            logger.error('POS 测试失败 serial=%s item=%s detail=%s', self.report.serial, key, detail,
                         exc_info=True)
        self.report.items[key] = dict(results=result, detail=detail, create_time=start,
                                      update_time=datetime.now().isoformat(' ', 'seconds'))
        self.report.measured.append(key)
        self.ui.progress(key, result, detail)
        logger.info('POS 测试结束 serial=%s item=%s result=%s', self.report.serial, key, result)
        return result == 'PASS'

    def run(self, ssid='', password='', *, target=None, previous=None):
        d, r, cfg = self.device, self.report, self.config
        logger.info('POS 测试轮次开始 serial=%s station=%s target=%s', r.serial, r.station, target or 'ALL')
        if target and target not in TESTS[r.station]:
            raise ValueError('当前工序不存在该检测项')
        if r.station == 'functional':
            r.expected_version = cfg.get('expected_version', '').strip()
            if target in (None, 'VERSION') and not r.expected_version:
                raise ValueError('请先填写微店24收银台预期版本')

        def identify():
            sn = d.sn()
            if target and previous and previous.sn:
                if (r.serial, r.station, sn) != (previous.serial, previous.station, previous.sn):
                    raise DeviceChanged('设备或工序已变化，已清空上次结果，请重新测试')
                r.items = previous.items.copy()
                if previous.expected_version != r.expected_version:
                    r.items.pop('VERSION', None)
                r.mac = previous.mac
                r.restore_pin = previous.restore_pin
            r.sn = sn
            r.model = d.shell('getprop', 'ro.product.model')
            self.ui.identity(r.sn, r.model)
            return f'{r.model}  {r.sn}'

        def prepare():
            d.restore_pin = r.restore_pin
            d.prepare()
            return '生产模式已启动'

        def version():
            actual = d.retail_version()
            detail = f'微店24收银台 · 预期 {r.expected_version}，实测 {actual}'
            if actual != r.expected_version:
                raise RuntimeError(detail + '，版本不一致')
            return detail

        def wifi():
            r.mac = ''
            if not ssid:
                raise RuntimeError('未选择 POS 连接的 Wi-Fi')
            self.ui.progress('WIFI', '执行中', '正在检测 Wi-Fi，完成后将恢复有线网络，请保持 USB 连接。')
            info, r.mac = d.wifi(ssid, password, self.ui.pause)
            return f'{info}  {r.mac}'

        def cleanup():
            r.restore_pin = bool(d.restore_pin)
            d.close()
            r.restore_pin = False
            self.verify_sn()
            return '已卸载产测程序，霸屏状态已复核'

        actions = dict(VERSION=version, WIFI=wifi, ETH=lambda: d.ethernet(cfg['ethernet_min_mbps']),
                       USB=self.usb, SPEAKER=self.speaker, MIC=self.microphone,
                       LIGHT=self.brightness, TOUCH=self.touch, SCREEN=self.screen, SCAN=self.scan)
        # Every attempt verifies identity. Some checks need no APK.
        if not self.step('SN', identify):
            return r
        independent = {'VERSION', 'ETH', 'USB', 'SCAN'}
        if target == 'SN':
            return r
        if target in independent:
            self.step(target, actions[target])
            return r

        try:
            ready = self.step('MODE', prepare)
            for key in TESTS[r.station]:
                if self.stopped:
                    break
                if key not in actions or (target and target != key):
                    continue
                if not ready and key not in independent:
                    r.items.pop(key, None)
                    self.ui.progress(key, '待测', '请先恢复生产模式')
                    continue
                self.step(key, actions[key])
        finally:
            self.step('EXIT', cleanup)
        logger.info('POS 测试轮次结束 serial=%s station=%s passed=%s sn=%s',
                    r.serial, r.station, r.passed, r.sn)
        return r

    def verify_sn(self):
        if self.device.sn() != self.report.sn:
            raise DeviceChanged('设备 SN 已变化，请重新开始')

    def usb(self):
        ports = {}
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            ports.update(self.device.usb_ports())
            detail = '、'.join(f'{port} ({size})' for port, size in sorted(ports.items()))
            if len(ports) >= 2:
                self.verify_sn()
                return '已识别两个 USB 口 · ' + detail
            hint = (f'已识别 {detail}，请换到另一个 USB 口或插入第二只 U 盘。' if ports
                    else '保持电脑连接，请在另外两个 USB 口直插 U 盘，可用一只盘依次换口。')
            self.ui.progress('USB', '执行中', f'{len(ports)}/2 · {hint}')
            self.ui.pause(1)
        raise RuntimeError(f'USB 超时，已识别 {len(ports)}/2 个接口，请检查 U 盘和插口')

    def speaker(self):
        for op, expected in [('quieter', 10), ('louder', 15)]:
            self.ui.progress('SPEAKER', '执行中', f'请听喇叭声音 · 音量 {expected}，请勿佩戴耳机')
            actual = self.device.command(op)['value']
            if actual != expected:
                raise RuntimeError(f'音量设置未生效，目标 {expected}，实际 {actual}')
            self.ui.pause(1.5)
        self.ui.confirm('喇叭是否先小声后大声（10 → 15），两次声音均清晰无杂音？')
        return '音量 10 → 15，听检通过'

    def microphone(self):
        self.ui.progress('MIC', '执行中', '请戴好 3.5 mm 耳机并对 POS 说话，录制 4 秒后自动回放。')
        self.device.command('record')
        self.ui.pause(4)
        amplitude = self.device.command('stop')['value']
        if amplitude <= 0:
            raise RuntimeError('未检测到录音信号')
        self.ui.progress('MIC', '执行中', '正在通过 3.5 mm 耳机回放录音，请听耳机中的声音。')
        length = self.device.command('play')['value']
        if not 1000 <= length <= 15000:
            raise RuntimeError('录音时长异常')
        self.ui.pause(length / 1000)
        self.ui.confirm('能否从 3.5 mm 耳机中清晰听到刚才说的话？仅喇叭有声请选择不通过。')
        return f'录音 {length} ms，峰值 {amplitude}，3.5 mm 耳机回放通过'

    def brightness(self):
        levels = self.config['brightness_percent']
        try:
            for percent in levels:
                if self.device.command('brightness', percent)['value'] != percent:
                    raise RuntimeError('亮度设置未生效')
                self.ui.pause(1.3)
        finally:
            if self.device.command('brightness', -1)['value'] != -100:
                raise RuntimeError('亮度未恢复')
        self.ui.confirm('屏幕是否依次调亮、调暗并恢复？')
        return ' → '.join(f'{level}%' for level in levels) + ' → 默认'

    def touch(self):
        end = time.monotonic() + self.config['touch_timeout_seconds']
        status = self.device.command('grid')
        try:
            while time.monotonic() < end:
                count, total = status['count'], status['total']
                self.ui.progress('TOUCH', '执行中', f'请划过全部方格  {count} / {total}')
                if count == total and total > 0:
                    return f'{count} / {total}'
                self.ui.pause(.35)
                if self.ui.clear_grid():
                    status = self.device.command('clear')
                else:
                    status = self.device.status()
            raise RuntimeError(f'触摸超时，已完成 {count} / {total}')
        finally:
            self.device.command('leave')

    def scan(self):
        code, error = extract_sn(self.ui.scan())
        self.verify_sn()
        if error or code != self.report.sn:
            raise RuntimeError(error or '机身标签与设备 SN 不一致')
        return f'机身标签与设备一致  {code}'

    def screen(self):
        if self.config.get('screen_mode', 'auto') == 'manual':
            return self.manual_screen()
        self.device.command('stress')
        try:
            for seconds in range(self.config['stress_seconds'], 0, -1):
                self.ui.progress('SCREEN', '执行中', f'观察屏幕色块、亮暗点及漏光，剩余 {seconds} 秒')
                self.ui.pause(1)
        finally:
            self.device.command('end')
        self.ui.confirm('屏幕各色显示是否正常，无亮暗点、漏光或闪烁？')
        return f"烤鸡 {self.config['stress_seconds']} 秒，屏幕目检通过"

    def manual_screen(self):
        status = self.device.command('stress', 'manual')
        try:
            for index, color in enumerate(SCREEN_COLORS):
                self.ui.pause(0)
                if index:
                    status = self.device.command('color', index)
                if status['value'] != index:
                    raise RuntimeError(f'{color}显示回执异常')
                step = f'手动检查 {index + 1}/{len(SCREEN_COLORS)} · {color}'
                self.ui.progress('SCREEN', '执行中', step)
                prompt = f'{step}，请确认颜色正确，无亮暗点、漏光或闪烁。'
                if not self.ui.answer(prompt, keep_alive=lambda i=index: self.device.command('hold', i)):
                    raise RuntimeError(f'{step} 未通过')
        finally:
            self.device.command('end')
        return f'手动逐色确认通过 · {len(SCREEN_COLORS)} 色'
