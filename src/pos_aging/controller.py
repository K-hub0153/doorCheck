"""Local station scheduler. UI access is confined to the Qt event thread."""
from dataclasses import dataclass, field
from ipaddress import IPv4Address
import json
import time

from PyQt5.QtCore import QObject, QRunnable, QThreadPool, QTimer, pyqtSignal

from .client import Client, TERMINAL
from .config import selected_items
from .reports import archive


@dataclass
class Station:
    client: Client
    data: dict = field(default_factory=dict)
    pending: str = ''
    error: str = ''
    offline: bool = False
    stop_requested: bool = False
    run: str = ''
    plan: dict = field(default_factory=dict)
    missed: int = 0
    due: float = 0

    @property
    def sn(self):
        return self.client.sn

    @property
    def ready(self):
        return bool(self.sn and not self.running and not self.pending
                    and not self.offline and 'cores' in self.data)

    @property
    def running(self):
        return bool(self.run)


class Task(QRunnable):
    def __init__(self, work, done):
        super().__init__()
        self.work, self.done = work, done

    def run(self):
        try:
            result = self.work()
        except Exception as exc:
            self.done(None, str(exc) or '执行失败')
        else:
            self.done(result, '')


class Controller(QObject):
    changed = pyqtSignal()
    notice = pyqtSignal(str)
    finished = pyqtSignal(str, object, str)
    archived = pyqtSignal(str, str)

    def __init__(self, history):
        super().__init__()
        self.history = history
        self.devices = {}
        self.packaging = set()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(16)
        self.finished.connect(self._result)
        self.archived.connect(self._archived)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(1000)
        self.restore_archives()

    def restore_archives(self):
        for batch in self.history.batches():
            if not batch['path'] and batch['total'] == batch['ended']:
                self.build(batch['batch_id'])

    def build(self, batch):
        if batch in self.packaging:
            return
        self.packaging.add(batch)
        store = self.history
        self.pool.start(Task(lambda: archive(store, batch),
                             lambda _, error: self.archived.emit(batch, error)))

    def _archived(self, batch, error):
        self.packaging.discard(batch)
        self.notice.emit(error or f'批次 {batch[:8]} 已生成报告，可在「归档与上传」查看')

    def discovered(self, info):
        client = Client(info['ip'], self.history.account, info['id'], info['sn'])
        host = client.host
        current = self.devices.get(host)
        if current and (current.pending or current.running):
            if current.client.device_id != client.device_id:
                self.notice.emit(f'{host} 地址已被其他设备占用，请等待原任务结束后重新扫描')
            return
        station = next((s for s in self.devices.values() if s.client.device_id == client.device_id), None)
        if station:
            if station.pending or (station.sn != client.sn and station.running):
                return
            if station.client.host != host:
                del self.devices[station.client.host]
            station.client = client
        else:
            station = Station(client, dict(model=info['model'], id=info['id']))
        self.devices[host] = station
        if info.get('version', 4) < 4:
            station.data = dict(model=info['model'], id=info['id'], state='待升级')
            station.error = '请安装 4.0 版 APK 后重新扫描，旧版仅支持全部项目'
            self.changed.emit()
            return
        if not station.sn:
            station.error = '无法读取机身 SN，请检查 POS 系统后重新扫描'
            self.changed.emit()
            return
        if not station.running:
            saved = self.history.active(info['id'])
            if saved and saved['sn'] == client.sn:
                station.run = saved['run_id']
                station.plan = json.loads(saved['plan'])
                station.data.update(json.loads(saved['summary']))
        self._send(host, 'status', run=station.run or station.data.get('run', ''))

    def scan_completed(self, network, devices):
        # A missed discovery must not interrupt an active run or affect another subnet.
        found = {info['id'] for info in devices}
        for host, station in self.devices.items():
            if (IPv4Address(host) in network and station.client.device_id not in found
                    and not station.running and not station.pending):
                station.offline = True
                station.error = '本次未发现设备，请检查 Wi-Fi 和 APK 后重新扫描'
        self.changed.emit()

    def _send(self, host, op, **arguments):
        station = self.devices[host]
        if station.pending:
            return
        station.pending = op
        self.pool.start(Task(lambda: station.client.command(op, **arguments),
                             lambda result, error: self.finished.emit(host, result, error)))
        if op != 'probe' and not (op == 'status' and station.running and station.due):
            self.changed.emit()

    def start(self, hosts, plan):
        plan = dict(plan, items=selected_items(plan))
        selected = {h: self.devices[h] for h in hosts if self.devices[h].ready}
        if not selected:
            return
        for host, station in selected.items():
            if 'cpu' in plan['items'] and plan['threads'] > station.data['cores']:
                raise ValueError(f'{host} CPU 核心数不足，请调低线程数')
            if plan['temp_c'] and station.data.get('temp_c', -1) < 0:
                raise ValueError(f'{host} 无法读取 CPU 温度，请检查系统支持或选用系统热保护')
        runs = self.history.create(plan, selected)
        for host, station in selected.items():
            station.run, station.plan = runs[host], plan.copy()
            station.missed = 0
            station.data = dict(id=station.client.device_id, sn=station.sn, model=station.data['model'],
                                cores=station.data['cores'], temp_c=station.data.get('temp_c', -1),
                                state='RUNNING', elapsed=0, seconds=plan['seconds'], items=plan['items'],
                                message='等待设备确认', run=station.run)
            self._send(host, 'start', run=station.run, **plan)

    def stop(self, hosts):
        for host in hosts:
            station = self.devices[host]
            if station.running:
                if station.pending:
                    station.stop_requested = True
                else:
                    self._send(host, 'stop', run=station.run)

    def poll(self):
        now = time.monotonic()
        for host, station in self.devices.items():
            if station.running and not station.pending and now >= station.due:
                # Anchor deadlines to the initial start so Qt jitter cannot shift
                # a long run by a full sampling interval.
                station.due = station.due + 30 if now - station.due < 5 else now + 30
                op = 'probe' if 'wifi' in selected_items(station.plan) else 'status'
                self._send(host, op, run=station.run)

    def _result(self, host, data, error):
        station = self.devices[host]
        op, station.pending = station.pending, ''
        if op == 'start' or (op == 'status' and not station.due):
            station.due = time.monotonic() + 30
        link = None
        if not data:
            station.offline = True
            station.error = error or '未取得 POS 回执'
            if station.running:
                if op in ('probe', 'status'):
                    station.missed += 1
                limit = station.plan['retries']
                link = dict(message=station.error, attempt=station.missed)
                if station.missed > limit:
                    station.data.update(state='FAIL', message='设备通信重试已用尽')
                    station.error = ''
                elif station.missed:
                    station.error = f'通信异常，等待复测 {station.missed}/{limit}'
        else:
            if station.missed:
                link = dict(message='通信恢复', attempt=station.missed)
            station.offline, station.missed = False, 0
            station.error = data.get('error', '')
            if station.running and station.run != data.get('run'):
                station.data.update(state='FAIL', message=station.error or 'POS 未返回当前任务，无法确认完成')
            elif station.running and data.get('items') != selected_items(station.plan):
                station.data.update(state='FAIL', message='设备回传的老化项目与计划不一致')
            elif not station.running and data.get('state') == 'RUNNING':
                station.error = '该 POS 正在执行其他老化任务'
                station.offline = True
            else:
                station.data = data
        if station.running:
            try:
                batch = self.history.record(station.data, link)
                if station.data.get('state') in TERMINAL:
                    station.run = ''
                if batch:
                    self.build(batch)
            except Exception as exc:
                self.notice.emit(f'老化记录保存失败，{exc}')
        if station.error:
            self.notice.emit(f'{host}  {station.error}')
        elif op == 'status' and data and not station.run and not data.get('run'):
            self.notice.emit(f'{host}  已连接，{data["model"]}')
        if station.stop_requested:
            station.stop_requested = False
            if station.running:
                self._send(host, 'stop', run=station.run)
        self.changed.emit()
