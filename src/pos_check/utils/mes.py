"""Manual MES station submission."""
import requests


class Mes:
    def __init__(self, config, station):
        self.env = config['environment']
        self.url = config['urls'][self.env].rstrip('/')
        route = config['production' if self.env == 'production' else 'test']
        self.prod = route['prodNo']
        self.station = station
        self.number = route[station]
        self.retest = config['retest']
        self.samples = route.get('samples', []) if self.env != 'production' else []

    def post(self, action, body, token=None):
        headers = {'token': token} if token else {}
        try:
            response = requests.post(f'{self.url}/api/{action}', headers=headers,
                                     json=body, timeout=12, allow_redirects=False)
            if response.status_code != 200:
                raise RuntimeError(f'MES {action} HTTP {response.status_code}')
            data = response.json()
        except (requests.RequestException, ValueError):
            raise RuntimeError(f'MES {action} 网络异常或响应无效，请先核对过站状态') from None
        if not isinstance(data, dict) or str(data.get('msgId')) != '0':
            reason = data.get('msgStr', '') if isinstance(data, dict) else ''
            raise RuntimeError(f'MES {action} 失败 {str(reason)[:160]}')
        return data

    def submit(self, report, user, password, sample='', *, before_create=None):
        if not report.passed or report.station != self.station:
            raise ValueError('只允许提交当前工站完整 PASS 的结果')
        if not all((user, password, self.prod, self.number)):
            raise ValueError('请检查 MES 账号、密码、工单和工站配置')
        if sample and sample not in self.samples:
            raise ValueError('当前环境不允许该测试条码')
        token = self.post('clientLogin', dict(userNo=user, password=password)).get('token')
        if not token:
            raise RuntimeError('登录成功但未返回 token')
        route = dict(pcbSeq=sample or report.sn, prodNo=self.prod, stationNo=self.number)
        self.post('checkRoute', dict(route, retest=self.retest), token)
        items = [f'{key}:PASS' for key in report.items]
        if report.mac:
            items.append('wifimac:' + report.mac)
        body = dict(route, result='PASS', userNo=user, remark='{}{}{}', testItem=','.join(items),
                    weight=0, packNo='', rmk1='', rmk2='', rmk3='', rmk4='')
        if before_create:
            before_create()
        self.post('createRoute', body, token)
