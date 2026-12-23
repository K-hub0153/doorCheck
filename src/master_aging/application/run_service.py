from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from functools import partial
import json
import ipaddress
import queue
import threading
import time

from paramiko import AuthenticationException

from ..adapters.transport import create_transport, is_vsm
from ..adapters.vsm import VSMUnavailable
from ..adapters.environment import DeploymentCancelled
from ..domain.models import config_digest, config_matches, new_id, utc_now
from ..domain.interruption import cloud_ended, finish_interrupted
from ..domain.policies import validate_plan
from ..infrastructure.repository import StorageUnavailable, RunOwned
from ..infrastructure.local_logs import LocalLogs
from ..infrastructure.log_summary import CLOUD_INTERVAL_S, cloud_status, state_signature
from ..infrastructure.accounts import (DeviceOccupied, can_access_owner,
                                       require_access, run_account, validate_account)


MAX_STATUS_FAILURES = 3
STOP_RESPONSE_TIMEOUT_S = 5
BATCH_STOP_TIMEOUT_S = 60
TERMINAL = ('FINISHED', 'BLOCKED')


class RunService:
    """每个设备一条串行控制通道；跨设备并行，事件通过线程安全队列交给 GUI。"""
    def __init__(self, repository, transport_factory=None, local_logs=None):
        self.repository = repository
        self.local_account = getattr(repository, 'local_account', None)
        self.local_logs = local_logs or (repository.local_logs if self.local_account else LocalLogs())
        self._cloud_status = {}
        self.controller_id = new_id()
        if transport_factory is None:
            transport_factory = partial(create_transport, local=True) if self.local_account else create_transport
        self.transport_factory = transport_factory
        self.events = queue.Queue(maxsize=2048)
        self._lock = threading.Lock()
        self._recovery_lock = threading.Lock()
        self.active = {}
        self.run_accounts = {}
        self.power_confirmed_batches = set()
        self.detaching = threading.Event()

    def notify(self, run_id, status):
        try:
            self.events.put_nowait((run_id, deepcopy(status)))
        except queue.Full:
            # UI 可以从 DB 重读，持久化绝不依赖界面消费速度。
            pass

    def _check_session(self, account, devices=()):
        if self.local_account:
            if account != self.local_account:
                raise ValueError('本地运行仅限当前登录账号')
            if any(is_vsm(device) for device in devices):
                raise ValueError('本地老化仅支持子网扫描的设备')

    def _can_access(self, owner, account):
        if self.local_account:
            return owner == account == self.local_account
        return can_access_owner(owner, account)

    def start(self, devices, plan, account=None, cancel=None):
        self._check_session(account, devices)
        if self.local_account and any(d.get('identity_source') != 'serial_id' for d in devices):
            raise ValueError('请先子网扫描并读取设备信息确认 SN')
        with self._recovery_lock:
            return self._start(devices, plan, validate_account(account), cancel)

    def _stop_previous_batch(self, devices, account, cancel):
        """仅结束选中的 SN，旧批次按原流程收尾、归档。调用方持有 _recovery_lock。"""
        selected = {device['sn']: device for device in devices}
        addresses = {device['ip'] for device in devices}
        pending = [row for row in self.repository.runs(unfinished=True)
                   if row['sn'] in selected and row['state'] not in TERMINAL]
        with self._lock:
            if any(c['device']['ip'] in addresses and c['device']['sn'] not in selected
                   for c in self.active.values()):
                raise ValueError('所选地址仍被其他设备使用，请核对 SN 和地址')
            for run_id, control in self.active.items():
                if control['device']['sn'] in selected:
                    self._request_stop(run_id, control)
        for row in pending:
            with self._lock:
                active = row['run_id'] in self.active
            if not active:
                # 同一份本地库在工具重启后可能还没有监控线程，只发送停止并补采旧记录。
                self._resume(row['run_id'], None, selected[row['sn']], True, account)
        deadline = time.monotonic() + BATCH_STOP_TIMEOUT_S
        while True:
            if self.detaching.is_set() or (cancel and cancel.is_set()):
                raise ValueError('新批次已取消')
            with self._lock:
                waiting = [c for c in self.active.values() if c['device']['sn'] in selected]
            if not waiting:
                return
            if time.monotonic() >= deadline:
                raise ValueError('旧批次尚未完成停止或收尾，新批次未启动：' +
                                 '、'.join(c['device']['sn'] for c in waiting))
            waiting[0]['future_done'].wait(0.2)

    def _start(self, devices, plan, account, cancel=None):
        plan = deepcopy(validate_plan(plan))
        plan.pop('_access', None)
        plan.pop('max_parallel_devices', None)
        unverified = [device['ip'] for device in devices
                      if device.get('identity_source') in ('hostname', 'unverified')]
        if unverified:
            raise ValueError('以下设备尚未确认 SN，请先读取设备信息，确认 SSH 可连接及 /etc/serial-id 有效：'
                             + ', '.join(unverified))
        if not devices or len({d['sn'] for d in devices}) != len(devices):
            raise ValueError('请选择设备，且同批 SN 不得重复')
        if len({d['ip'] for d in devices}) != len(devices):
            raise ValueError('不同 SN 不能指向同一个 IP')
        if self.detaching.is_set():
            raise ValueError('工具正在退出，不能开始新运行')
        if self.local_account:
            if cancel and cancel.is_set():
                raise ValueError('新批次已取消')
            # 卡片可能仍指向上一批，不能把旧运行编号带入新批次的设备快照。
            devices = [{k: v for k, v in d.items() if k not in ('run_id', 'batch_id')} for d in devices]
            self._stop_previous_batch(devices, account, cancel)
        with self._lock:
            busy = {s['device']['sn'] for s in self.active.values()}
            busy_addresses = {s['device']['ip'] for s in self.active.values()}
        unfinished = {row['sn'] for row in self.repository.runs(unfinished=True)
                      if row['state'] not in ('FINISHED', 'BLOCKED')}
        if any(device['sn'] in busy | unfinished for device in devices):
            raise ValueError('所选设备仍在运行、等待重连或收尾补采，请结束原运行后再测试')
        if any(device['ip'] in busy_addresses for device in devices):
            raise ValueError('所选连接地址已被活动运行占用，请核对设备 SN 和地址')
        # 本批勾选多少台就同时执行多少台，不再通过计划字段限制或排队。
        batch_id = new_id()
        gate = threading.Semaphore(len(devices))
        entries = []
        for device in devices:
            snapshot = deepcopy(plan)
            if account is not None:
                snapshot['_access'] = {'account': account, 'mode': 'local' if self.local_account else 'quality'}
            snapshot['software_version'] = '1.0.0'
            snapshot['config_hash'] = config_digest(snapshot)
            entries.append((new_id(), device, snapshot))
        # 数据库中整批提交成功后才允许部署设备。
        if self.detaching.is_set() or (cancel and cancel.is_set()):
            raise ValueError('新批次已取消')
        self.repository.create_batch(batch_id, entries)
        batch_pool = ThreadPoolExecutor(max_workers=len(devices), thread_name_prefix='aging-' + batch_id[:8])
        try:
            for run_id, device, snapshot in entries:
                state = self._register(run_id, device, batch_id,
                                       {'state': 'PREFLIGHT', 'items': {}, 'result': None}, account)
                batch_pool.submit(self._run, run_id, device, snapshot, state, gate, False)
        finally:
            batch_pool.shutdown(wait=False)
        return [entry[0] for entry in entries]

    def _register(self, run_id, device, batch_id, initial_status=None, account=None):
        with self._lock:
            if run_id in self.active:
                raise ValueError('该运行正在连接或执行')
            if any(s['device']['sn'] == device['sn'] for s in self.active.values()):
                raise ValueError('同一 SN 已有本地运行，先停止或恢复原运行')
            self.local_logs.metadata(run_id, 'context.json', {'device': device, 'batch_id': batch_id})
            state = {'device': device, 'batch_id': batch_id, 'status': {}, 'confirmation_queued': False,
                     'initial_status': deepcopy(initial_status or {}),
                     'stop': threading.Event(), 'commands': queue.Queue(), 'stop_timer': None,
                     'cloud_closed': threading.Event(), 'stop_sent': threading.Event(),
                     'wake': threading.Event(), 'reconnect': threading.Event(), 'future_done': threading.Event()}
            self.active[run_id] = state
            self._cloud_status.pop(run_id, None)
            self.run_accounts[run_id] = account
            if (initial_status or {}).get('stop_pending'):
                self._request_stop(run_id, state)
            return state

    def visible(self, run_id, account=None):
        with self._lock:
            return run_id in self.run_accounts and self._can_access(self.run_accounts[run_id], account)

    def batch_for_run(self, run_id):
        with self._lock:
            return self.active.get(run_id, {}).get('batch_id')

    def session_controls(self, account=None):
        with self._lock:
            return [(run_id, deepcopy(value['device']), deepcopy(value['status']))
                    for run_id, value in self.active.items()
                    if self._can_access(self.run_accounts.get(run_id), account)]

    def account_switch_blockers(self):
        """检查本机所有后台任务，包含其他账号仍在执行的任务。"""
        with self._lock:
            blocked = []
            for control in self.active.values():
                status = control['status'] or control.get('initial_status') or {}
                if (status.get('state') not in ('RUNNING', 'RECONNECTING') or status.get('stop_pending')
                        or control['stop'].is_set()):
                    blocked.append((control['device']['sn'], status.get('state', 'PREFLIGHT')))
            return blocked

    def recover_device(self, device, account=None, stop=False):
        """扫描或手动添加后，仅接回该 SN 的原任务，不创建新批次。"""
        self._check_session(account, [device])
        if device.get('identity_source') in ('hostname', 'unverified'):
            return None
        # 用户点击的是卡片上的那次运行，不能误停同一 SN 随后启动的新任务。
        if stop and device.get('run_id'):
            row = require_access(self.repository.get(device['run_id']), account)
            if row['sn'] != device['sn']:
                raise ValueError('停止设备的 SN 与原运行不一致')
        else:
            row = self.repository.unfinished_for_sn(device['sn'])
        if row:
            if not self._can_access(run_account(row), account):
                if row['state'] in ('FINISHED', 'BLOCKED'):
                    return None
                raise DeviceOccupied('设备已被其他账号的任务占用，不能恢复或停止；请待原任务结束')
            require_access(row, account)
            # 离线结束后仍可手动补采，但不能自动接回旧任务占用 SN。
            if row['state'] in TERMINAL and (stop or cloud_ended(json.loads(row['status']))):
                return row
            return self.resume(row['run_id'], device=device, stop=stop, account=account)
        return row

    def resume(self, run_id, ip=None, device=None, stop=False, account=None):
        # 同一次发现、历史恢复、停止按钮可能同时触发；每个运行只注册一个工作线程。
        with self._recovery_lock:
            return self._resume(run_id, ip, device, stop, account)

    def _resume(self, run_id, ip, device, stop, account):
        self._check_session(account, [device or {'ip': ip or ''}])
        if self.detaching.is_set():
            raise ValueError('工具正在退出，不能恢复运行')
        row = self.repository.get(run_id)
        require_access(row, account)
        if stop and row['state'] in TERMINAL:
            return row
        if row['sync_complete']:
            raise ValueError('运行已结束或不存在')
        if is_vsm(row):
            from ..adapters.vsm import manual_device
            if device is not None and device['sn'] != row['sn']:
                raise ValueError('恢复设备的 SN 与原运行不一致')
            device = manual_device(row['sn'])
        if device is not None:
            device = deepcopy(device)
            if device['sn'] != row['sn']:
                raise ValueError('恢复设备的 SN 与原运行不一致')
        else:
            address = ip or row['ip']
            if is_vsm({'ip': address}):
                from ..adapters.vsm import check_platform, manual_device
                check_platform()
                device = manual_device(row['sn'])
            else:
                device = {'sn': row['sn'], 'ip': str(ipaddress.IPv4Address(address))}
        with self._lock:
            control = self.active.get(run_id)
            if control:
                if any(control['device'].get(key) != device.get(key) for key in ('ip', 'port', 'transport')):
                    control['device'] = device
                    control['reconnect'].set()
                if stop:
                    self._request_stop(run_id, control)
                control['wake'].set()
                return row
        plan = json.loads(row['snapshot'])
        state = self._register(run_id, device, row['batch_id'], json.loads(row['status']), run_account(row))
        if stop:
            self.stop(run_id, account)
        # 监控线程贯穿整个老化周期，不能让前 32 台在线设备永久占满恢复队列。
        threading.Thread(target=self._run, name='aging-recover-' + run_id[:8],
                         args=(run_id, device, plan, state, threading.Semaphore(1), True)).start()
        return row

    def stop(self, run_id, account=None):
        with self._lock:
            if run_id in self.active and not self._can_access(self.run_accounts.get(run_id), account):
                raise ValueError('不能操作其他账号的运行')
            control = self.active.get(run_id)
            if not control:
                return False
            self._request_stop(run_id, control)
            return True

    def _request_stop(self, run_id, control):
        """调用方持有 _lock。设备 I/O 卡住时，独立的定时器仍可提交云端终态。"""
        status = control['status'] or control['initial_status']
        if status.get('state') in TERMINAL:
            return
        control['stop'].set()
        control['wake'].set()
        if (status.get('run_id') or status.get('launch_requested')) and not control['stop_timer']:
            timer = threading.Timer(STOP_RESPONSE_TIMEOUT_S, self._stop_timeout, (run_id, control))
            timer.daemon = True
            control['stop_timer'] = timer
            timer.start()

    def _stop_timeout(self, run_id, control):
        with self._lock:
            status = deepcopy(control['status'] or control['initial_status'])
            if (self.active.get(run_id) is not control or status.get('state') in TERMINAL
                    or control['stop_sent'].is_set()):
                return
        try:
            row = self.repository.get(run_id)
            if control['stop_sent'].is_set() or control['future_done'].is_set():
                return
            self._finish_offline(run_id, control, status, json.loads(row['snapshot']), '等待设备响应超时')
        except Exception as exc:
            self.notify(run_id, dict(status, storage_error='停止未完成：' + str(exc)))

    def _finish_offline(self, run_id, control, status, plan, error):
        manual = control['stop'].is_set()
        reason = ('已按操作员要求结束云端任务' if manual else
                  '连续 %s 次未能获取设备状态，已结束云端任务' % MAX_STATUS_FAILURES)
        if self.local_account:
            reason = reason.replace('云端任务', '本地任务')
        evidence = {'kind': 'OFFLINE_STOP' if manual else 'COMMUNICATION_LOST',
                    'reason': reason + '，设备端停止未确认', 'detected_at': utc_now(),
                    'last_observed_at': (status.get('latest') or {}).get('sample_utc') or status.get('updated_at'),
                    'connection_error': str(error), 'failure_time_known': False}
        if not manual:
            evidence['record_offset'] = control.get('disconnect_offset')
        final = finish_interrupted(status, evidence, plan.get('items'))
        # 云端提交成功后才释放占用，保留未同步标志供历史记录手动补采。
        stored = self.repository.save_status(run_id, cloud_status(final))
        if stored['state'] not in TERMINAL:
            return stored
        try:
            self.local_logs.status(run_id, stored)
        except OSError as exc:
            stored['local_log_error'] = str(exc)
        with self._lock:
            if self.active.get(run_id) is control:
                control['cloud_closed'].set()
                control['wake'].set()
                self.active.pop(run_id)
                self.notify(run_id, stored)
        return stored

    def confirm_batch(self, run_id, account=None, batch_id=None):
        """接回云端原批次并登记人工确认；包含同批尚未准备完成的设备。

        涉及云端读取和恢复，调用方必须在后台执行。返回排队的运行及逐台恢复失败原因，
        排队成功不代表设备已收到确认，最终以设备状态为准。
        """
        self._check_session(account)
        account = validate_account(account)
        with self._recovery_lock:
            row = require_access(self.repository.get(run_id), account)
            if batch_id is not None and row['batch_id'] != batch_id:
                raise ValueError('所选批次已变化，请刷新后重新确认')
            batch_id = row['batch_id']
            if not batch_id:
                raise ValueError('原运行缺少批次编号，无法确认整批电源')
            rows = self.repository.runs(unfinished=True, batch_id=batch_id)
            # 在恢复任何设备之前校验整批归属，不能通过批次操作绕过账号权限。
            for member in rows:
                require_access(member, account)
                if member['batch_id'] != batch_id:
                    raise ValueError('批次数据不一致，请刷新后重新确认')
            errors = {}
            eligible = {member['run_id'] for member in rows if member['state'] not in ('FINISHED', 'BLOCKED')}
            for member in rows:
                if member['state'] in ('FINISHED', 'BLOCKED'):
                    continue
                member_id = member['run_id']
                with self._lock:
                    active = member_id in self.active
                if not active:
                    try:
                        # 使用原 run_id、原计划和原归属；不会创建新的老化任务。
                        self._resume(member_id, None, None, False, account)
                    except Exception as exc:
                        errors[member_id] = '%s：%s' % (member['sn'], exc)
            with self._lock:
                ids = [member_id for member_id, control in self.active.items()
                       if member_id in eligible and control['batch_id'] == batch_id
                       and self._can_access(self.run_accounts.get(member_id), account)
                       and not control['stop'].is_set()
                       and control['status'].get('state') not in ('FINISHED', 'BLOCKED')]
                if not ids:
                    raise ValueError('未能提交电源确认：' + ('；'.join(errors.values()) or
                                     '本批没有可确认的活动任务，请刷新设备状态'))
                self.power_confirmed_batches.add(batch_id)
                for member_id in ids:
                    self._queue_power_confirmation(self.active[member_id])
                    self.active[member_id]['wake'].set()
            return {'batch_id': batch_id, 'submitted': ids, 'errors': errors}

    def _queue_power_confirmation(self, control):
        # 调用方持有 _lock；各设备仍使用自己的阶段/序号，保留设备端核验与重试。
        status = control['status']
        battery = status.get('battery', {})
        item = status.get('items', {}).get('battery')
        if (control['batch_id'] not in self.power_confirmed_batches or control['confirmation_queued']
                or control['stop'].is_set() or self.detaching.is_set()
                or status.get('state') not in ('RUNNING', 'WAIT_OPERATOR')
                or item is None or item.get('result') is not None or battery.get('confirmed')
                or battery.get('state') != 'WAIT_OPERATOR' or battery.get('phase') not in ('charge', 'discharge')
                or not isinstance(battery.get('index'), int)):
            return
        control['commands'].put({'phase': battery['phase'], 'token': battery['index'], 'operator': ''})
        control['confirmation_queued'] = True
        control['wake'].set()

    def _store(self, run_id, status):
        with self._lock:
            control = self.active.get(run_id)
            if control:
                control['status'] = deepcopy(status)
                self._queue_power_confirmation(control)
        try:
            local_changed = self.local_logs.status(run_id, status)
        except OSError as exc:
            raise LocalLogUnavailable('本地详细日志写入失败：' + str(exc)) from exc
        if local_changed:
            self.notify(run_id, status)
        signature = state_signature(status)
        payload = cloud_status(status)
        previous = self._cloud_status.get(run_id)
        stored = previous.get('stored', status) if previous else status
        now = time.monotonic()
        changed = previous is None or signature != previous['signature']
        if changed or (payload != previous['payload'] and now - previous['at'] >= CLOUD_INTERVAL_S):
            stored = self.repository.save_status(run_id, payload, log_transition=changed)
            if stored.get('stop_pending') and control and not control['stop'].is_set():
                with self._lock:
                    self._request_stop(run_id, control)
            self._cloud_status[run_id] = {'signature': signature, 'payload': payload, 'stored': stored, 'at': now}
        if not status.get('launch_requested') and not status.get('run_id') and status['state'] in ('BLOCKED', 'FINISHED'):
            self.repository.mark_synced(run_id)
        return stored

    def _ingest(self, transport, run_id, cloud=True):
        # 数据库失败后从较早的游标重读；本地 append 幂等，不丢失待上传摘要。
        try:
            offset = self.local_logs.cursor(run_id)['offset']
            if cloud:
                offset = min(offset, self.repository.get(run_id)['record_offset'])
        except OSError as exc:
            raise LocalLogUnavailable('本地日志游标读取失败：' + str(exc)) from exc
        while True:
            records, offset, more = transport.records(run_id, offset)
            if records:
                try:
                    self.local_logs.append(run_id, records, offset)
                except OSError as exc:
                    raise LocalLogUnavailable('本地详细日志写入失败：' + str(exc)) from exc
                if cloud:
                    self.repository.ingest(run_id, records, offset)
            if not more:
                break

    def _interrupted(self, run_id, previous, remote, plan, current_boot):
        # 以云端/设备中较新的原任务进度收尾，不增加采样序号或有效秒数。
        saved = json.loads(self.repository.get(run_id)['status'])
        if saved.get('state') in ('FINISHED', 'BLOCKED'):
            return saved
        candidates = (previous, saved, remote) if remote['state'] not in ('MISSING', 'CORRUPT') else (previous, saved)
        latest = deepcopy(max(reversed(candidates), key=lambda value: value.get('seq') or 0))
        # 已上传的失败证据不能因设备较新的状态文件缺项而消失。
        for source in candidates:
            for key, item in source.get('items', {}).items():
                if item.get('result') == 'FAIL':
                    target = latest.setdefault('items', {}).setdefault(key, deepcopy(item))
                    target.update(result='FAIL', stop_reason=item.get('stop_reason'))
        old_boot = (previous.get('boot_id') or previous.get('hardware', {}).get('boot_id')
                    or remote.get('boot_id'))
        rebooted = bool(old_boot and current_boot and old_boot != current_boot)
        reason = ('已确认主控重启，原老化运行中断，不能恢复连续时长' if rebooted else
                  '已确认老化执行进程退出，原老化运行中断')
        evidence = {'kind': 'DEVICE_REBOOT' if rebooted else 'AGENT_EXITED',
                    'reason': reason, 'detected_at': utc_now(),
                    'previous_boot_id': old_boot, 'current_boot_id': current_boot,
                    'last_observed_at': latest.get('updated_at'),
                    'device_state': remote['state'], 'device_seq': remote.get('seq'),
                    'agent_alive': remote.get('agent_alive'), 'status_error': remote.get('status_error'),
                    'failure_time_known': False}
        return finish_interrupted(latest, evidence, plan.get('items'))

    def _finish_evidence(self, transport, run_id, status):
        # 先纠正云端的运行状态。文件损坏、丢失或补采失败不能使任务仍显示“老化中”。
        stored = self._store(run_id, status)
        if isinstance(stored, dict):
            status.clear()
            status.update(deepcopy(stored))
        try:
            self._ingest(transport, run_id)
            status.pop('evidence_error', None)
        except (StorageUnavailable, LocalLogUnavailable):
            raise
        except Exception as exc:
            status['evidence_error'] = '日志补采未完成：' + str(exc)
        try:
            transport.collect(run_id, self.local_logs)
            status.pop('attachment_error', None)
        except (StorageUnavailable, LocalLogUnavailable):
            raise
        except Exception as exc:
            status['attachment_error'] = str(exc)
        complete = self.local_logs.cursor(run_id)['seq'] == (status.get('seq') or 0)
        if not complete:
            status['evidence_error'] = '最终日志缺段，不能确认数据完整'
        if status.get('evidence_error') and status.get('result') != 'FAIL':
            status['result'] = 'INCOMPLETE'
        # 缺失的原状态可能有尚未上传的记录，即使已知 seq 为 0 也不能宣称完整。
        interruption = status.get('interruption', {})
        lost_status = (interruption.get('device_state') in ('MISSING', 'CORRUPT')
                       or bool(interruption.get('status_error')))
        if lost_status:
            status['evidence_error'] = '设备原状态丢失或损坏，仅保留已获取证据，无法确认日志完整'
        self._store(run_id, status)
        if complete and not lost_status and not status.get('evidence_error') and not status.get('attachment_error'):
            self.repository.mark_synced(run_id)

    def _shutdown_passed(self, transport, run_id, status):
        """关机仅针对证据收尾后仍为 PASS 的设备，且每次运行只请求一次。"""
        if status.get('state') != 'FINISHED' or status.get('result') != 'PASS':
            return
        if status.get('auto_shutdown'):
            return
        requested_at = utc_now()
        status['auto_shutdown'] = {'state': 'REQUESTED', 'requested_at': requested_at}
        try:
            stored = self._store(run_id, status)
            if isinstance(stored, dict):
                saved = deepcopy(stored)
                status.clear()
                status.update(saved)
        except Exception as exc:
            # A failed status write must not turn a passing aging result into
            # a reconnect/interruption result or prevent the power-off request.
            status['auto_shutdown']['status_save_error'] = str(exc)
            self.notify(run_id, status)
        try:
            transport.command(['sh', '-c',
                'nohup shutdown -h now >/dev/null 2>&1 </dev/null &'], timeout=10)
        except Exception as exc:
            status['auto_shutdown'] = {'state': 'FAILED', 'requested_at': requested_at,
                                       'error': str(exc)}
            try:
                self._store(run_id, status)
            except Exception:
                self.notify(run_id, status)

    def _run(self, run_id, device, plan, control, gate, recovering):
        transport = None
        status_failures = 0
        offline_error = None
        last_status = dict(control.get('initial_status') or {'state': 'PREFLIGHT', 'items': {}, 'result': None})
        launched = recovering and bool(last_status.get('launch_requested') or last_status.get('run_id'))
        acquired = False
        failures = 0
        current_boot = None
        confirmation_poll_until = 0
        claimed = False
        last_claim = 0
        ingested_seq = None
        try:
            while not gate.acquire(timeout=0.2):
                if self.detaching.is_set() or control['stop'].is_set():
                    break
            else:
                acquired = True
            if recovering and self.detaching.is_set():
                return
            if not acquired or (control['stop'].is_set() and not launched and not recovering):
                last_status.update(state='FINISHED', result='ABORTED', error='运行前取消')
                self._store(run_id, last_status)
                return
            if self.detaching.is_set() and not launched:
                last_status.update(state='FINISHED', result='ABORTED', error='退出前尚未启动设备任务')
                self._store(run_id, last_status)
                return
            while not self.detaching.is_set() and not control['cloud_closed'].is_set():
                # 先清除唤醒，再处理命令；处理期间到达的新命令不会丢失唤醒。
                control['wake'].clear()
                reading_status = False
                try:
                    if offline_error is not None:
                        last_status = self._finish_offline(run_id, control, last_status, plan, offline_error)
                        if last_status['state'] in TERMINAL:
                            return
                        # 其他控制端仍有更新，沿用云端较新状态重新计算连续失败次数。
                        offline_error = None
                        status_failures = failures = 0
                        if transport:
                            transport.close()
                            transport = None
                        control['wake'].wait(5)
                        continue
                    if control['reconnect'].is_set():
                        with self._lock:
                            device = deepcopy(control['device'])
                            control['reconnect'].clear()
                        if transport:
                            transport.close()
                            transport = None
                        control['stop_sent'].clear()
                    if recovering:
                        # 先看原运行是否已启动：已启动的恢复/停止完全不获取控制端租约。
                        current = self.repository.get(run_id)
                        if current['sync_complete']:
                            last_status = json.loads(current['status'])
                            return
                        last_status = json.loads(current['status'])
                        launched = bool(last_status.get('launch_requested') or last_status.get('run_id'))
                        if last_status.get('stop_pending'):
                            with self._lock:
                                self._request_stop(run_id, control)
                    if not launched:
                        if recovering and control['stop'].is_set():
                            self.repository.request_stop(run_id)
                        if not claimed or time.monotonic() - last_claim >= 60:
                            self.repository.claim(run_id, self.controller_id)
                            claimed = True
                            last_claim = time.monotonic()
                        if recovering:
                            # 获得准备阶段租约后再次读取，防止原工具刚好已提交启动。
                            current = self.repository.get(run_id)
                            last_status = json.loads(current['status'])
                            launched = bool(last_status.get('launch_requested') or last_status.get('run_id'))
                            if current['sync_complete']:
                                return
                            if last_status.get('stop_pending'):
                                control['stop'].set()
                    if recovering:
                        if not launched:
                            # 持有租约且确认未提交启动，恢复操作仅结束原准备阶段。
                            last_status.update(state='FINISHED', result='ABORTED', cleanup_confirmed=True,
                                error='原运行未提交启动，已结束准备阶段；可重新选择设备开始新任务')
                            self._store(run_id, last_status)
                            return
                        recovering = False
                    if control['stop'].is_set() and last_status['state'] not in TERMINAL:
                        if status_failures:
                            offline_error = last_status.get('connection_error', '设备无法连接')
                            continue
                        if not last_status.get('stop_pending'):
                            last_status['stop_pending'] = True
                            self._store(run_id, last_status)
                    reading_status = launched
                    if transport is None:
                        transport = self.transport_factory(device)
                        if launched and is_vsm(device):
                            # 运行期间由本层统一计算三次尝试，避免两层重试相乘。
                            transport.connect_attempts = 1
                        def progress(message):
                            nonlocal last_claim
                            # 仅尚未启动的新任务持有准备租约；运行中任务的连接不排他。
                            if not launched and time.monotonic() - last_claim >= 60:
                                self.repository.claim(run_id, self.controller_id)
                                last_claim = time.monotonic()
                            if not launched:
                                last_status.update(state='DEPLOYING', environment_message=message)
                                self._store(run_id, last_status)
                        transport.progress = progress
                        transport.cancelled = lambda: (self.detaching.is_set() or control['cloud_closed'].is_set()
                                                       or (not launched and control['stop'].is_set()))
                        progress('正在连接设备并检查运行环境')
                        info = transport.probe(bootstrap=not launched)
                        if control['cloud_closed'].is_set():
                            return
                        if info['sn'] != device['sn']:
                            raise ValueError('重连设备 SN 不一致')
                        if last_status.get('hardware', {}).get('fingerprint') and info['fingerprint'] != last_status['hardware']['fingerprint']:
                            raise ValueError('重连设备指纹不一致')
                        current_boot = info.get('boot_id')
                        self.repository.update_ip(run_id, device['ip'])
                        if not launched:
                            if info['chip'] == 'unknown' or info['chip'] != info['sn_chip']:
                                raise ValueError('真实硬件与 SN 机型无法核验一致，未部署老化依赖')
                            fingerprint = info['fingerprint']
                            last_status['hardware'] = info
                            info = transport.prepare(plan)
                            if info['sn'] != device['sn'] or info['fingerprint'] != fingerprint:
                                raise ValueError('环境部署后设备身份发生变化，未启动老化')
                            pending = self.repository.get(run_id)
                            if json.loads(pending['status']).get('stop_pending'):
                                control['stop'].set()
                            if control['stop'].is_set() or self.detaching.is_set():
                                raise DeploymentCancelled('环境准备期间已取消，未启动老化负载')
                            request = {'run_id': run_id, 'device': dict(device, fingerprint=info['fingerprint']), 'plan': plan}
                            if self.local_account:
                                request['local_batch_id'] = control['batch_id']
                            else:
                                request['cloud_batch_id'] = control['batch_id']
                            manifest = {'run_id': run_id, 'device': info,
                                'created_at': utc_now(), 'config_hash': config_digest(plan), 'config_hash_version': 2, 'agent_sha256': transport.agent.rsplit('-', 1)[-1][:-4]}
                            self.local_logs.metadata(run_id, 'manifest.json', manifest)
                            self.local_logs.metadata(run_id, 'config_snapshot.json', plan)
                            self.repository.save_manifest(run_id, manifest)
                            # 在提交启动之前持久化意图。命令响应丢失后只查询原 run_id。
                            last_status.update(state='READY', hardware=info, launch_requested=True,
                                               environment_message='环境准备完成，正在启动老化预检')
                            self._store(run_id, last_status)
                            if control['stop'].is_set() or self.detaching.is_set():
                                last_status['launch_requested'] = False
                                raise DeploymentCancelled('启动提交前已取消，未启动老化负载')
                            launched = True
                            reading_status = True
                            transport.launch(request)
                    if control['cloud_closed'].is_set():
                        return
                    status = transport.action('status', run_id)
                    if control['cloud_closed'].is_set():
                        return
                    if status.get('run_id') != run_id:
                        raise ValueError('设备状态运行身份不匹配')
                    # 初始化窗口及状态丢失时可能暂时没有摘要，沿用后续存活/中断核验。
                    if status.get('config_hash') and not config_matches(plan, status):
                        raise ConfigurationMismatch('设备配置快照摘要与数据库不一致，自动恢复已暂停；请核对原运行配置')
                    current_boot = status.get('current_boot_id') or current_boot
                    original_boot = last_status.get('boot_id') or last_status.get('hardware', {}).get('boot_id') or status.get('boot_id')
                    rebooted = bool(original_boot and current_boot and original_boot != current_boot)
                    terminal = status['state'] in ('FINISHED', 'BLOCKED')
                    if last_status.get('interruption') and last_status['state'] in ('FINISHED', 'BLOCKED'):
                        self._finish_evidence(transport, run_id, last_status)
                        self._shutdown_passed(transport, run_id, last_status)
                        return
                    if not terminal and (rebooted or status.get('agent_alive') is False):
                        last_status = self._interrupted(run_id, last_status, status, plan, current_boot)
                        self._finish_evidence(transport, run_id, last_status)
                        self._shutdown_passed(transport, run_id, last_status)
                        return
                    if status['state'] in ('MISSING', 'CORRUPT'):
                        raise RuntimeError('设备上未找到原运行或状态损坏，尚不能确认进程退出，不重复发起负载')
                    if (not terminal and original_boot and status.get('boot_id')
                            and status['boot_id'] != original_boot):
                        raise ValueError('状态 boot_id 不一致')
                    reading_status = False
                    status_failures = 0
                    if last_status.get('hardware') and not status.get('hardware'):
                        status['hardware'] = last_status['hardware']
                    elif last_status.get('hardware', {}).get('environment_deployment'):
                        status['hardware']['environment_deployment'] = last_status['hardware']['environment_deployment']
                    if not terminal and control['stop'].is_set() and not control['stop_sent'].is_set():
                        if (status.get('seq') or 0) >= (last_status.get('seq') or 0):
                            last_status = status
                        transport.action('stop', run_id)
                        control['stop_sent'].set()
                        if control['cloud_closed'].is_set():
                            return
                    while not control['stop'].is_set() and not control['commands'].empty():
                        confirmation = control['commands'].get_nowait()
                        try:
                            transport.action('confirm', run_id, **confirmation)
                            confirmation_poll_until = time.monotonic() + 5
                        except Exception:
                            # 人工每次运行只确认一次，发送失败必须保留命令待重连补发。
                            control['commands'].put(confirmation)
                            raise
                    if (status.get('battery', {}).get('confirmed')
                            or status.get('items', {}).get('battery', {}).get('result') is not None
                            or status['state'] in ('FINISHED', 'BLOCKED')):
                        confirmation_poll_until = 0
                    last_status = status
                    if last_status['state'] in ('FINISHED', 'BLOCKED'):
                        self._finish_evidence(transport, run_id, last_status)
                        self._shutdown_passed(transport, run_id, last_status)
                        return
                    else:
                        # 运行状态先交给界面，日志补采较慢时不阻塞确认结果显示。
                        if control['stop'].is_set():
                            last_status['stop_pending'] = True
                        stored = self._store(run_id, last_status)
                        if stored['state'] in TERMINAL:
                            last_status = stored
                            return
                        if not control['stop'].is_set() and ingested_seq != status.get('seq'):
                            self._ingest(transport, run_id)
                            ingested_seq = status.get('seq')
                    failures = 0
                except RunOwned as exc:
                    # 仅原任务尚在准备阶段时存在排他启动者；已启动任务不会进入此分支。
                    recovering = True
                    claimed = False
                    if transport:
                        transport.close()
                        transport = None
                    self.notify(run_id, dict(last_status, state='RECONNECTING',
                        storage_error=str(exc), stop_pending=control['stop'].is_set()))
                    control['wake'].wait(5)
                    continue
                except StorageUnavailable as exc:
                    # 本地完整日志可领先云端；云端游标仍须事务提交后才能推进。
                    failures += 1
                    self.notify(run_id, dict(last_status, storage_error=str(exc)))
                    if offline_error is not None:
                        control['wake'].wait(5)
                        continue
                    if launched and transport:
                        try:
                            self._ingest(transport, run_id, cloud=False)
                        except Exception as local_exc:
                            self.notify(run_id, dict(last_status, storage_error=str(exc),
                                                     local_log_error=str(local_exc)))
                    if not launched and transport:
                        transport.close()
                        transport = None
                except LocalLogUnavailable as exc:
                    failures += 1
                    self.notify(run_id, dict(last_status, local_log_error=str(exc)))
                except DeploymentCancelled as exc:
                    if launched:
                        return  # 退出或云端已结束，不能据此声称设备端清理成功。
                    last_status.update(state='FINISHED', result='ABORTED', error=str(exc), cleanup_confirmed=True)
                    self._store(run_id, last_status)
                    return
                except Exception as exc:
                    if control['cloud_closed'].is_set() or (launched and self.detaching.is_set()):
                        return
                    if offline_error is not None:
                        raise  # 终态写入异常不能再当作设备断线。
                    if not launched:
                        last_status.update(state='BLOCKED', result='BLOCKED', error='连接/部署失败：' + str(exc))
                        self._store(run_id, last_status)
                        return
                    if last_status['state'] in TERMINAL:
                        # 补采失败不能复活或改判已经结束的任务。
                        last_status['evidence_error'] = '日志补采未完成：' + str(exc)
                        self._store(run_id, last_status)
                        return
                    paused = (isinstance(exc, AuthenticationException)
                              or isinstance(exc, VSMUnavailable) and not exc.retryable
                              or isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError))
                    if reading_status and not paused:
                        status_failures += 1
                    if control['stop'].is_set() or status_failures >= MAX_STATUS_FAILURES:
                        # 在循环内提交终态，数据库暂时不可用时只重试写入，不再等待设备。
                        offline_error = str(exc)
                        continue
                    if paused:
                        mismatch = isinstance(exc, ConfigurationMismatch)
                        last_status.update(state='CONFIG_MISMATCH' if mismatch else 'RECONNECTING',
                                           error=str(exc) + ' 自动重连已暂停，请检查后手动恢复补采。',
                                           reconnect_paused=True, cleanup_confirmed=False)
                        self._store(run_id, last_status)
                        return
                    failures += 1
                    message = ('获取状态失败（%s/%s）：%s' % (status_failures, MAX_STATUS_FAILURES, exc)
                               if reading_status else str(exc))
                    last_status.update(state='RECONNECTING', connection_error=message)
                    if transport:
                        transport.close()
                        transport = None
                    try:
                        if status_failures == 1:
                            control['disconnect_offset'] = self.repository.get(run_id).get('record_offset')
                        stored = self._store(run_id, last_status)
                        if stored['state'] in TERMINAL:
                            last_status = stored
                            return
                    except StorageUnavailable as storage_error:
                        self.notify(run_id, dict(last_status, storage_error=str(storage_error)))
                    except LocalLogUnavailable as local_error:
                        self.notify(run_id, dict(last_status, local_log_error=str(local_error)))
                # 确认落盘和执行器消费异步发生；短时加快查询，读取异常时避免持续高频轮询。
                delay = (min(300, 5 * (2 ** min(failures - 1, 6)))
                         if failures and is_vsm(device) else
                         0.2 if time.monotonic() < confirmation_poll_until and not failures
                         else min(10, 2 + failures))
                control['wake'].wait(delay)
        except RunOwned as exc:
            last_status['storage_error'] = str(exc)
            self.notify(run_id, last_status)
        except Exception as exc:
            last_status.update(state='RECONNECTING' if launched else 'BLOCKED', result=None if launched else 'BLOCKED', error=str(exc))
            try:
                self._store(run_id, last_status)
            except StorageUnavailable as storage_error:
                last_status['storage_error'] = str(storage_error)
                self.notify(run_id, last_status)
            except LocalLogUnavailable as local_error:
                last_status['local_log_error'] = str(local_error)
                self.notify(run_id, last_status)
        finally:
            if transport:
                transport.close()
            if acquired:
                gate.release()
            if claimed:
                try:
                    self.repository.release(run_id, self.controller_id)
                except StorageUnavailable:
                    pass  # 连接中断时租约自然过期。
            with self._lock:
                if control['stop_timer']:
                    control['stop_timer'].cancel()
                if self.active.get(run_id) is control:
                    self.active.pop(run_id)
                    self.notify(run_id, last_status)
            control['future_done'].set()

    def shutdown(self, detach=False, account=None):
        if detach:
            self.detaching.set()
        with self._lock:
            for run_id, control in self.active.items():
                if not detach and not self._can_access(self.run_accounts.get(run_id), account):
                    continue
                if not detach:
                    self._request_stop(run_id, control)
                control['wake'].set()

    def busy(self, account=...):
        with self._lock:
            if account is ...:
                return bool(self.active)
            return any(self._can_access(self.run_accounts.get(run_id), account) for run_id in self.active)

    def active_batches(self):
        with self._lock:
            return {control['batch_id'] for control in self.active.values()}

    def device_busy(self, sn):
        with self._lock:
            return any(control['device']['sn'] == sn for control in self.active.values())


class LocalLogUnavailable(RuntimeError):
    """本地磁盘不可写时保留设备日志，重试成功前不宣称日志补采完成。"""


class ConfigurationMismatch(ValueError):
    """配置证据不一致，暂停本机恢复，保留设备原结论。"""
