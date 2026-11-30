"""本地质检账号与云端运行归属。生产模式（None）可查看全部任务。"""
import hmac
import json
import re

import yaml

from .config import app_dir


class DeviceOccupied(ValueError):
    """仅暴露占用情况，不向其他账号提供运行编号、报告或日志。"""


def authenticate(username, password):
    username = username.strip()
    if not username or not password:
        raise ValueError('请输入账号和密码')
    with (app_dir() / 'config/master_aging/accounts.yaml').open(encoding='utf-8') as stream:
        accounts = (yaml.safe_load(stream) or {}).get('accounts', [])
    if not isinstance(accounts, list) or any(not isinstance(account, dict) for account in accounts):
        raise ValueError('质检账号配置格式无效')
    for account in accounts:
        if (account.get('enabled', True) and account.get('username') == username
                and hmac.compare_digest(str(account.get('password', '')).encode(), password.encode())):
            return username
    raise ValueError('账号或密码错误，或账号已停用')


def validate_account(account):
    if account is not None and not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', account):
        raise ValueError('账号格式无效')
    return account


def run_account(row):
    snapshot = json.loads(row['snapshot']) if isinstance(row['snapshot'], str) else row['snapshot']
    return snapshot.get('_access', {}).get('account')


def require_access(row, account):
    if not row or (account is not None and run_account(row) != account):
        raise ValueError('运行不存在或不属于当前账号')
    return row


class AccountRepository:
    """界面与报告使用的只读视图；每个视图的账号固定，后台控制使用全局仓储。"""
    def __init__(self, repository, account=None):
        self._repository = repository
        self.account = validate_account(account)

    @property
    def description(self):
        return self._repository.description

    def get(self, run_id):
        return require_access(self._repository.get(run_id), self.account)

    def runs(self, unfinished=False, batch_id=None):
        return [row for row in self._repository.runs(unfinished=unfinished, batch_id=batch_id)
                if self.account is None or run_account(row) == self.account]

    def records(self, run_id, *args, **kwargs):
        self.get(run_id)
        return self._repository.records(run_id, *args, **kwargs)

    def controller_logs(self, run_id, *args, **kwargs):
        self.get(run_id)
        return self._repository.controller_logs(run_id, *args, **kwargs)

    def last_seq(self, run_id):
        self.get(run_id)
        return self._repository.last_seq(run_id)

    def artifacts(self, run_id):
        self.get(run_id)
        return self._repository.artifacts(run_id)

    def artifact(self, run_id, name):
        self.get(run_id)
        return self._repository.artifact(run_id, name)
