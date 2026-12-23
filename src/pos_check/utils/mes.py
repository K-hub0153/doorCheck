"""Kaimujin MES client for functional and post-pressure screen stations."""
import json
import time

import requests

from src.utils.logger import logger


class MesError(RuntimeError):
    """可预期的 MES 配置、通信或业务失败，由后台任务统一记录摘要。"""


def _redact(value):
    if isinstance(value, dict):
        return {key: '<redacted>' if key.lower() in ('password', 'token', 'authorization',
                                                      'access_token', 'refresh_token')
                else _redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _log_json(value):
    return json.dumps(_redact(value), ensure_ascii=False, separators=(',', ':'))


class Mes:
    """Persistent session and token handling modeled on cameraTester."""
    token_lifetime = 30 * 60

    def __init__(self, config):
        self.environment = config.get('environment', 'test')
        if self.environment not in ('test', 'production'):
            raise ValueError('MES 仅支持 test 或 production')
        profile = config.get(self.environment, {})
        self.base_url = profile.get('base_url', '').rstrip('/')
        self.username = profile.get('username', '')
        self.password = profile.get('password', '')
        self.prod_no = profile.get('prod_no', '')
        self.station_no = profile.get('station_no', '')
        self.pcb_seq = profile.get('pcb_seq')
        # 测试环境沿用原有配置。生产环境始终按首测上报，不读取 retest 配置。
        self.retest = profile.get('retest', False) if self.environment == 'test' else False
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'POSChecker/1.0'})
        self.token = ''
        self.logged_at = 0.0

    @property
    def api_url(self):
        if not self.base_url:
            raise MesError('未配置服务器地址')
        base = self.base_url.rstrip('/')
        # 兼容配置填写主机、环境前缀或完整 swiftmom 路径三种形式。
        if base.endswith('/swiftmom/api'):
            return base
        if base.endswith('/swiftmom'):
            return base + '/api'
        if self.environment == 'test' and not base.endswith('/test'):
            base += '/test'
        return base + '/swiftmom/api'

    def login(self):
        if not all((self.username, self.password, self.prod_no, self.station_no)):
            raise MesError('登录或工站配置不完整')
        data = self._post('clientLogin', {'userNo': self.username, 'password': self.password})
        self.token = data['token']
        self.logged_at = time.monotonic()

    def _request(self, action, body, attempt):
        url = self.api_url + '/' + action
        headers = {'Content-Type': 'application/json'}
        if action != 'clientLogin':
            headers['token'] = self.token
        logger.info('凯木金 MES 请求 attempt=%d method=POST url=%s headers=%s body=%s',
                    attempt, url, _log_json(headers), _log_json(body))
        try:
            response = self.session.post(url, json=body, headers=headers, timeout=30,
                                         allow_redirects=False)
        except requests.RequestException as exc:
            raise MesError(f'{action} 网络异常 {type(exc).__name__}') from None

        try:
            data = response.json()
        except ValueError:
            # 非 JSON 登录响应可能包含未解析的凭据，避免直接写入日志。
            data = None
            raw = response.text
            content = ('<非 JSON 响应，已隐藏>' if action == 'clientLogin' or
                       any(key in raw.lower() for key in ('token', 'password', 'authorization'))
                       else _log_json(raw))
        else:
            content = _log_json(data)
        logger.info('凯木金 MES 响应 attempt=%d url=%s status=%s body=%s',
                    attempt, url, response.status_code, content)

        msg_id = str(data.get('msgId')) if isinstance(data, dict) else ''
        if response.status_code in (401, 403) or msg_id in ('401', '403'):
            self.token = ''
        if response.status_code != 200 or msg_id != '0':
            # 业务详情已随响应记录，不在错误摘要或工位界面重复显示。
            raise MesError(f'{action} HTTP {response.status_code} msgId={msg_id or "无效响应"}')
        if action == 'clientLogin' and (not isinstance(data.get('token'), str) or not data['token'].strip()):
            raise MesError('clientLogin 未返回有效 token')
        return data

    def _post(self, action, body):
        # 认证失效后的重发也占用唯一一次重试。重新登录失败时停止当前业务请求。
        for attempt in (1, 2):
            if action != 'clientLogin' and (not self.token or
                                            time.monotonic() - self.logged_at >= self.token_lifetime):
                self.login()
            try:
                return self._request(action, body, attempt)
            except MesError as exc:
                if attempt == 2:
                    raise
                logger.warning('凯木金 MES %s，1 秒后重试一次', exc)
                time.sleep(1)

    def submit(self, report):
        if report.station not in ('functional', 'screen') or not report.passed:
            raise ValueError('只允许提交功能或保压后屏幕工序完整 PASS 的结果')
        # 旧工位缺少测试条码时仅阻止 MES 上报，不能回退到真实 SN。
        if self.environment == 'test':
            if not isinstance(self.pcb_seq, str) or not self.pcb_seq.strip():
                raise MesError('请配置 mes.test.pcb_seq 测试条码')
            pcb_seq = self.pcb_seq.strip()
        else:
            pcb_seq = report.sn
        route = {'pcbSeq': pcb_seq, 'prodNo': self.prod_no, 'stationNo': self.station_no}
        logger.info('凯木金 MES 上报标识 sn=%s pcbSeq=%s environment=%s',
                    report.sn, pcb_seq, self.environment)
        self._post('checkRoute', dict(route, retest=self.retest))
        items = [f'{key}:PASS' for key in report.items]
        if report.mac:
            items.append('wifimac:' + report.mac)
        self._post('createRoute', dict(
            route, result='PASS', userNo=self.username, remark='{}{}{}',
            testItem=','.join(items), weight=0, packNo='', rmk1='', rmk2='', rmk3='', rmk4=''))
