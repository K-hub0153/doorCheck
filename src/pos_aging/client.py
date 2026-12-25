"""Direct Wi-Fi connections pinned to the APK certificate seen during discovery."""
import hashlib
import http.client
import ipaddress
import json
import re
import ssl

PORT = 18766
BLOCK = 65536
TERMINAL = ('PASS', 'FAIL', 'STOPPED')


def wifi_ip(value):
    try:
        ip = ipaddress.IPv4Address(value.strip())
        if ip.is_private and not (ip.is_loopback or ip.is_unspecified or ip.is_reserved or ip.is_link_local):
            return str(ip)
    except ValueError:
        pass
    raise ValueError('无效的局域网 IPv4 地址')


def valid_sn(value):
    return (isinstance(value, str) and re.fullmatch('[a-zA-Z0-9_-]{3,100}', value) is not None
            and value.lower() not in ('unknown', 'null') and bool(value.strip('0')))


class Connection(http.client.HTTPSConnection):
    def __init__(self, host, timeout, source_address=None, expected_id=None):
        # APKs generate their own certificates. Verify the exact certificate before sending commands.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        super().__init__(wifi_ip(host), PORT, timeout=timeout, source_address=source_address, context=context)
        self.expected_id = expected_id

    def connect(self):
        super().connect()
        self.device_id = hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
        if self.expected_id is not None and self.device_id != self.expected_id:
            self.close()
            raise ValueError('设备身份变化，请重新扫描')


class Client:
    def __init__(self, host, account, device_id, sn):
        self.account, self.device_id = account, device_id
        self.host = wifi_ip(host)
        self.sn = sn if valid_sn(sn) else ''

    def command(self, op='status', **params):
        if not self.sn:
            raise ValueError('无法读取机身 SN')
        if op == 'probe':
            params['block'] = 'A' * BLOCK
        body = json.dumps(dict(params, op=op, account=self.account, sn=self.sn), separators=(',', ':')).encode()
        conn = Connection(self.host, timeout=4, expected_id=self.device_id)
        try:
            conn.request('POST', '/v4', body, {'Content-Type': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError('POS 服务返回异常')
            raw = response.read(32769)
            if len(raw) > 32768:
                raise ValueError('POS 响应过大')
            data = json.loads(raw)
        finally:
            conn.close()
        if not isinstance(data, dict) or data.get('sn') != self.sn:
            raise ValueError('机身 SN 变化，请重新扫描')
        if data.get('state') == 'BUSY':
            raise ValueError('该 POS 已有其他老化任务')
        if data.get('state') not in ('IDLE', 'RUNNING', *TERMINAL):
            raise ValueError('POS 返回的任务状态无效')
        if not isinstance(data.get('model'), str) or not isinstance(data.get('cores'), int):
            raise ValueError('POS 返回的设备信息不完整')
        data['id'] = self.device_id
        return data
