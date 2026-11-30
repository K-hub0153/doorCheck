"""持续读取内核日志；系统指标采样间隔不再决定内核证据的读取间隔。"""
from collections import deque
import errno
import os
import re
import threading
import time


ERROR = re.compile(
    r'out of memory|oom-kill|killed process|BUG:|kernel panic|I/O error|hardware error|EDAC.*(?:error|uncorrect)',
    re.I)


class KernelLog:
    def __init__(self, command):
        self.command = command
        self.lock = threading.Lock()
        self.reader_lock = threading.Lock()
        self.stopped = threading.Event()
        self.lines = deque(maxlen=200)
        self.errors = deque(maxlen=200)
        self.count = self.error_count = 0
        self.gap = None
        self.failure = None
        self.sequence = None
        self.fd = None
        self.source = '/dev/kmsg'
        try:
            self.fd = os.open('/dev/kmsg', os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            # 只监测本次运行开始后的记录，不将历史 OOM 等错误归到本次测试。
            os.lseek(self.fd, 0, os.SEEK_END)
        except OSError as exc:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            self.source = 'dmesg'
            self.fallback_reason = str(exc)
            self.tail = self.command(['dmesg']).splitlines()[-1:]
        self.thread = threading.Thread(target=self._follow, name='aging-kernel-log', daemon=True)
        self.thread.start()

    def _record(self, lines):
        with self.lock:
            self.count += len(lines)
            self.lines.extend(lines)
            errors = [line for line in lines if ERROR.search(line)]
            self.error_count += len(errors)
            self.errors.extend(errors)

    def _mark_gap(self, detail):
        with self.lock:
            if self.gap is None:
                self.gap = detail

    def _read_kmsg(self):
        # 限制单轮读取量，日志刷屏时仍能响应退出；后续立即继续读取。
        for _ in range(4096):
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                return False
            except OSError as exc:
                if exc.errno != errno.EPIPE:
                    raise
                # kmsg 会将游标移到最早保留的记录；继续读取可保存现存错误证据。
                self._mark_gap({'reason': '内核缓冲区覆盖了尚未读取的记录',
                                'last_sequence': self.sequence})
                continue
            if not data:
                raise RuntimeError('/dev/kmsg 意外结束')
            header, message = data.decode('utf-8', errors='replace').split(';', 1)
            _, sequence, timestamp, _ = header.split(',', 3)
            sequence, timestamp = int(sequence), int(timestamp)
            if self.sequence is not None and sequence != self.sequence + 1:
                self._mark_gap({'reason': '内核日志序号不连续', 'expected_sequence': self.sequence + 1,
                                'actual_sequence': sequence})
            self.sequence = sequence
            self._record(['[%12.6f] %s' % (timestamp / 1000000, message.rstrip())])
        return True

    def _read_dmesg(self):
        lines = self.command(['dmesg']).splitlines()
        if self.tail:
            # 重复文本取最后一个匹配，避免反复采集同一批旧记录。
            index = next((i for i in range(len(lines) - 1, -1, -1) if lines[i] == self.tail[0]), None)
            if index is None:
                self._mark_gap({'reason': '上次末行已不在 dmesg 中，日志可能被覆盖或清空',
                                'previous_tail': self.tail[0]})
            else:
                lines = lines[index + 1:]
        current_tail = lines[-1:] or self.tail
        self._record(lines)
        self.tail = current_tail

    def _collect(self):
        with self.reader_lock:
            try:
                return self._read_kmsg() if self.fd is not None else self._read_dmesg()
            except Exception as exc:
                with self.lock:
                    self.failure = str(exc)
                return False

    def _follow(self):
        while not self.stopped.is_set():
            more = self._collect()
            if self.failure:
                return
            if not more:
                self.stopped.wait(0.2 if self.fd is not None else 1)

    def sample(self):
        # 判定本轮结果前追到当前游标，不能遗漏后台下一轮才会读到的 OOM 等错误。
        deadline = time.monotonic() + 3
        while self._collect():
            if time.monotonic() >= deadline:
                with self.lock:
                    self.failure = '内核日志持续刷屏，3 秒内未能完成增量读取'
                break
        with self.lock:
            if self.failure:
                raise RuntimeError('内核日志持续采集失败（%s）: %s' % (self.source, self.failure))
            result = {'kernel_new': list(self.lines), 'kernel_errors': list(self.errors),
                      'kernel_log_gap': self.gap is not None,
                      'kernel_log': {'source': self.source, 'last_sequence': self.sequence,
                                     'new_records': self.count, 'error_records': self.error_count,
                                     'omitted_display_records': max(0, self.count - len(self.lines)),
                                     'gap': self.gap}}
            if self.source == 'dmesg':
                result['kernel_log']['fallback_reason'] = self.fallback_reason
            self.lines.clear()
            self.errors.clear()
            self.count = self.error_count = 0
            return result

    def close(self):
        self.stopped.set()
        self.thread.join()
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
