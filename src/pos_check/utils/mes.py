"""Kaimujin MES client used after a printed POS label is accepted."""
import json
import time

import requests

from src.utils.logger import logger


class Mes:
    """Persistent session and token handling modeled on cameraTester."""
    token_lifetime = 30 * 60

    def __init__(self, config):
        self.environment = config.get('environment', 'test')
        profile = config.get('production' if self.environment == 'production' else 'test', {})
        self.base_url = str(profile.get('base_url', '')).rstrip('/')
        self.username = str(profile.get('username', ''))
        self.password = str(profile.get('password', ''))
        self.prod_no = str(profile.get('prod_no', ''))
        self.station_no = str(profile.get('station_no', ''))
        self.retest = bool(profile.get('retest', False))
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'POSChecker/1.0'})
        self.token = ''
        self.logged_at = 0.0

    @property
    def api_url(self):
        if not self.base_url:
            raise RuntimeError('凯木金 MES 未配置服务器地址')
        return self.base_url + '/swiftmom/api'

    def login(self):
        logger.info('凯木金 MES 登录开始 environment=%s', self.environment)
        if not all((self.username, self.password, self.prod_no, self.station_no)):
            raise RuntimeError('凯木金 MES 配置不完整，请联系管理员')
        body = {'userNo': self.username, 'password': '<redacted>'}
        url = self.api_url + '/clientLogin'
        logger.info('凯木金 MES 请求 method=POST url=%s body=%s', url, self._json(body))
        try:
            response = self.session.post(url,
                                         json={'userNo': self.username, 'password': self.password},
                                         timeout=30, allow_redirects=False)
            raw = getattr(response, 'text', '')
            logger.info('凯木金 MES 响应 url=%s status=%s body=%s', url,
                        response.status_code, raw)
            data = response.json()
        except requests.RequestException as exc:
            logger.error('凯木金 MES 请求异常 url=%s error=%s', url, exc, exc_info=True)
            raise RuntimeError('凯木金 MES 登录网络异常') from None
        except ValueError:
            raise RuntimeError('凯木金 MES 登录响应不是有效 JSON') from None
        if response.status_code != 200 or not isinstance(data, dict) or str(data.get('msgId')) != '0':
            reason = data.get('msgStr', '') if isinstance(data, dict) else ''
            raise RuntimeError(f'凯木金 MES 登录失败 {str(reason)[:160]}')
        self.token = str(data.get('token', ''))
        if not self.token:
            raise RuntimeError('凯木金 MES 登录成功但未返回 token')
        self.logged_at = time.monotonic()
        logger.info('凯木金 MES 登录成功 environment=%s', self.environment)

    def _ensure_login(self):
        if not self.token or time.monotonic() - self.logged_at >= self.token_lifetime:
            self.login()

    def _post(self, action, body, retry_login=True, attempt=0):
        self._ensure_login()
        url = self.api_url + '/' + action
        logger.info('凯木金 MES 请求 method=POST url=%s headers=%s body=%s',
                    url, {'token': '<redacted>'}, self._json(body))
        try:
            response = self.session.post(url, json=body,
                                         headers={'token': self.token}, timeout=30,
                                         allow_redirects=False)
            raw = getattr(response, 'text', '')
            logger.info('凯木金 MES 响应 url=%s status=%s body=%s', url,
                        response.status_code, raw)
        except requests.RequestException as exc:
            logger.error('凯木金 MES 请求异常 url=%s error=%s', url, exc, exc_info=True)
            if attempt == 0:
                logger.warning('凯木金 MES 请求失败，1 秒后重试 action=%s', action)
                time.sleep(1)
                return self._post(action, body, retry_login=retry_login, attempt=1)
            raise RuntimeError(f'凯木金 MES {action} 网络异常') from None
        try:
            data = response.json()
        except ValueError:
            if attempt == 0:
                logger.warning('凯木金 MES 响应解析失败，1 秒后重试 action=%s', action)
                time.sleep(1)
                return self._post(action, body, retry_login=retry_login, attempt=1)
            raise RuntimeError(f'凯木金 MES {action} 响应不是有效 JSON') from None
        invalid = response.status_code in (401, 403) or (
            isinstance(data, dict) and str(data.get('msgId')) in ('401', '403'))
        if invalid and retry_login:
            self.token = ''
            self.login()
            return self._post(action, body, retry_login=False, attempt=attempt)
        if response.status_code != 200 or not isinstance(data, dict) or str(data.get('msgId')) != '0':
            reason = data.get('msgStr', '') if isinstance(data, dict) else ''
            if attempt == 0:
                logger.warning('凯木金 MES 业务请求失败，1 秒后重试 action=%s reason=%s', action, reason)
                time.sleep(1)
                return self._post(action, body, retry_login=retry_login, attempt=1)
            raise RuntimeError(f'凯木金 MES {action} 失败 {str(reason)[:160]}')
        return data

    @staticmethod
    def _json(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    def submit(self, report):
        if not report.passed or report.station != 'functional':
            raise ValueError('只允许提交功能测试完整 PASS 的结果')
        route = {'pcbSeq': report.sn, 'prodNo': self.prod_no, 'stationNo': self.station_no}
        self._post('checkRoute', dict(route, retest=self.retest))
        items = [f'{key}:PASS' for key in report.items]
        if report.mac:
            items.append('wifimac:' + report.mac)
        self._post('createRoute', dict(
            route, result='PASS', userNo=self.username, remark='{}{}{}',
            testItem=','.join(items), weight=0, packNo='', rmk1='', rmk2='', rmk3='', rmk4=''))
