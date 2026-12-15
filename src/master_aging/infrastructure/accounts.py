"""本地账号与云端运行归属。None 表示生产模式，admin 表示全量管理视图。"""
import hmac
import json
import os
import re
import tempfile

import yaml

from .config import app_dir

ADMIN_ACCOUNT = 'admin'


class DeviceOccupied(ValueError):
    """仅暴露占用情况，不向其他账号提供运行编号、报告或日志。"""


def load_accounts():
    path = app_dir() / 'config/master_aging/accounts.yaml'
    with path.open(encoding='utf-8') as stream:
        config = yaml.safe_load(stream) or {}
    if not isinstance(config, dict):
        raise ValueError('账号配置格式无效')
    accounts = config.get('accounts', [])
    if not isinstance(accounts, list) or any(not isinstance(account, dict) for account in accounts):
        raise ValueError('账号配置格式无效')
    if not any(account.get('username') == ADMIN_ACCOUNT for account in accounts):
        # 安装版保留已有账号文件；升级时补入新增账号，不覆盖用户密码或停用状态。
        accounts.append({'username': ADMIN_ACCOUNT, 'password': 'wd24qc', 'enabled': True})
        config['accounts'] = accounts
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                             prefix='accounts-', suffix='.tmp', delete=False) as stream:
                temporary = stream.name
                yaml.safe_dump(config, stream, allow_unicode=True, sort_keys=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)
    return accounts


def authenticate(username, password):
    username = username.strip()
    if not username or not password:
        raise ValueError('请输入账号和密码')
    accounts = load_accounts()
    for account in accounts:
        if (account.get('enabled', True) and account.get('username') == username
                and hmac.compare_digest(str(account.get('password', '')).encode(), password.encode())):
            return username
    raise ValueError('账号或密码错误，或账号已停用')


def validate_account(account):
    if account is not None and not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', account):
        raise ValueError('账号格式无效')
    return account


def can_access_owner(owner, account):
    """判断账号是否能查看或控制归属为 owner 的运行。"""
    return (account == ADMIN_ACCOUNT or
            (account is None and owner is None) or
            (account is not None and account != ADMIN_ACCOUNT and owner == account))


def run_account(row):
    snapshot = row.get('snapshot') or {}
    snapshot = json.loads(snapshot) if isinstance(snapshot, str) else snapshot
    return (snapshot.get('_access') or {}).get('account')


def require_access(row, account):
    if not row or not can_access_owner(run_account(row), account):
        raise ValueError('运行不存在或不属于当前账号')
    return row


class AccountRepository:
    """界面与报告使用的只读视图；每个视图的账号固定，后台控制使用全局仓储。"""
    def __init__(self, repository, account=None):
        self._repository = repository
        self.account = validate_account(account)
        self.local = getattr(repository, 'local_account', None) is not None
        if self.local and self.account != repository.local_account:
            raise ValueError('本地仓储与登录账号不匹配')

    def _visible(self, row):
        owner = run_account(row)
        return owner == self.account if self.local else can_access_owner(owner, self.account)

    @property
    def production_only(self):
        return self.account is None

    @property
    def description(self):
        return self._repository.description

    def get(self, run_id):
        row = self._repository.get(run_id)
        if not row or not self._visible(row):
            raise ValueError('运行不存在或不属于当前账号')
        return row

    def runs(self, unfinished=False, batch_id=None):
        return [row for row in self._repository.runs(unfinished=unfinished, batch_id=batch_id)
                if self._visible(row)]

    def records(self, run_id, *args, **kwargs):
        self.get(run_id)
        return self._repository.records(run_id, *args, **kwargs)

    def records_for_runs(self, run_ids, kind='metric'):
        run_ids = list(dict.fromkeys(run_ids))
        if not run_ids:
            return {}
        visible = {row['run_id'] for row in self.runs()}
        if any(run_id not in visible for run_id in run_ids):
            raise ValueError('运行不存在或无权访问')
        return self._repository.records_for_runs(run_ids, kind=kind)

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
