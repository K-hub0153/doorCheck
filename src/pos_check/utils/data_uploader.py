"""Automatic uploads of printed POS reports."""
import json
import time
from datetime import datetime

import requests


class PosUploader:
    """Send printed POS results to checkData/addBatch, independently of MES."""
    def __init__(self, api_url, timeout=6):
        self.api_url = api_url
        self.timeout = timeout

    @staticmethod
    def _measurement(record):
        def millis(key):
            return int(datetime.fromisoformat(record[key]).timestamp() * 1000)

        return {
            'sn': record['sn'], 'deviceName': record['sub_type'],
            'result': 'true' if record['results'] == 'PASS' else 'false',
            'cur_createTime': millis('create_time'), 'cur_updateTime': millis('update_time')
        }

    def upload_test_data(self, records):
        if not records:
            return False, '没有测试数据可上传'
        try:
            payload = [self._measurement(item) for item in records]
        except (KeyError, ValueError, TypeError) as exc:
            return False, f'产测记录格式错误 {exc}'
        for attempt in range(3):
            if attempt:
                time.sleep(2)
            try:
                response = requests.post(self.api_url, json=payload, timeout=self.timeout,
                                         headers={'User-Agent': 'posChecker/1.0'}, allow_redirects=False)
            except requests.RequestException:
                error = '无法连接产测服务器'
                continue
            if response.status_code == 200:
                if self._is_success_body(response.text):
                    return True, '产测数据上传成功'
                error = '产测服务器未确认上传成功'
            else:
                error = f'产测上传 HTTP {response.status_code}'
                if response.status_code < 500 and response.status_code != 429:
                    break
        return False, error

    @staticmethod
    def _is_success_body(body):
        text = (body or '').strip()
        if text.startswith('{'):
            try:
                return json.loads(text).get('code') == 200
            except ValueError:
                return False
        return text.upper() == 'OK'
