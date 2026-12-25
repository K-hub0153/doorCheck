"""POS station configuration. Only plan values travel to the APK and reports."""
import hashlib
import hmac
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import yaml

from src.utils.paths import get_app_dir

ITEMS = {'cpu': 'CPU', 'ddr': 'DDR', 'wifi': 'Wi-Fi', 'screen': '屏幕'}
FIELDS = {
    'threads': ('CPU 线程数', 1, 64),
    'cpu_pct': ('每线程加压占空比（%）', 1, 100),
    'ddr_pct': ('DDR 占物理内存上限（%）', 1, 70),
    'reserve_mib': ('系统保留内存（MiB）', 128, 1048576),
    'temp_c': ('CPU 停止温度（℃）', 0, 120),
    'retries': ('异常采样重试次数', 1, 10),
}
MINUTES = (1, 43200)


def config_dir():
    return Path(get_app_dir()) / 'config' / 'pos_aging'


def read_yaml(name, optional=False):
    path = config_dir() / name
    try:
        with path.open(encoding='utf-8') as stream:
            values = yaml.safe_load(stream)
    except FileNotFoundError:
        if optional:
            return {}
        raise ValueError(f'缺少 POS 老化配置文件 {name}') from None
    except OSError as exc:
        raise ValueError(f'无法读取 POS 老化配置文件 {name}，{exc.strerror}') from None
    except (yaml.YAMLError, UnicodeError):
        raise ValueError(f'请检查 {name} 的 YAML 格式') from None
    if not isinstance(values, dict):
        raise ValueError(f'{name} 必须是 YAML 键值配置')
    return values


def validate_account(account):
    if not isinstance(account, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,64}', account):
        raise ValueError('POS 老化账号格式无效')
    return account


def authenticate(username, password):
    username = validate_account(username.strip())
    accounts = read_yaml('accounts.yaml').get('accounts')
    if not isinstance(accounts, list) or not all(isinstance(a, dict) for a in accounts):
        raise ValueError('POS accounts.yaml 账号列表格式无效')
    entries = [a for a in accounts if a.get('username') == username]
    if len(entries) > 1:
        raise ValueError('POS accounts.yaml 中存在重复账号')
    if entries and entries[0].get('enabled', True) is True and password:
        entry = entries[0]
        if 'password_hash' in entry and 'password' in entry:
            raise ValueError('请在 POS accounts.yaml 中只保留一种密码配置')
        if 'password_hash' in entry:
            try:
                salt, digest = (bytes.fromhex(part) for part in entry['password_hash'].split(':'))
                if len(salt) != 16 or len(digest) != 32:
                    raise ValueError
            except (ValueError, AttributeError):
                raise ValueError('POS accounts.yaml 密码摘要格式无效') from None
            value = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 600000)
            if hmac.compare_digest(value, digest):
                return username
        elif isinstance(entry.get('password'), str) and hmac.compare_digest(
                password.encode(), entry['password'].encode()):
            return username
    raise ValueError('POS 账号或密码错误，或账号已停用')


def selected_items(plan):
    # Older plans always ran all four items.
    items = plan.get('items', list(ITEMS))
    if not isinstance(items, list) or not items:
        raise ValueError('请至少选择一项老化项目')
    if any(not isinstance(key, str) or key not in ITEMS for key in items) or len(set(items)) != len(items):
        raise ValueError('POS 老化项无效或重复')
    return [key for key in ITEMS if key in items]


def validate_plan(plan):
    fields = dict(FIELDS, minutes=('老化时长', *MINUTES))
    if not isinstance(plan, dict) or set(plan) - {'items'} != set(fields):
        raise ValueError('请检查 POS 老化计划字段，配置见 config.yaml 和 plans.yaml')
    for key, (title, low, high) in fields.items():
        if type(plan[key]) is not int or not low <= plan[key] <= high:
            raise ValueError(f'{title} 必须是 {low} 到 {high} 之间的整数')
    return dict(plan, items=selected_items(plan))


def default_plan():
    return validate_plan(read_yaml('config.yaml'))


def load_plan(account):
    defaults = default_plan()
    changes = read_yaml('plans.yaml', optional=True).get(validate_account(account), {})
    if not isinstance(changes, dict):
        raise ValueError('请检查 POS plans.yaml 中当前账号的配置')
    return validate_plan({**defaults, **changes})


def save_plan(account, plan):
    validate_account(account)
    plan = validate_plan(plan)
    defaults = default_plan()
    plans = read_yaml('plans.yaml', optional=True)
    changes = {key: value for key, value in plan.items() if value != defaults[key]}
    if plans.get(account, {}) == changes:
        return
    if changes:
        plans[account] = changes
    else:
        plans.pop(account, None)
    path = config_dir() / 'plans.yaml'
    pending = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as stream:
            pending = Path(stream.name)
            yaml.safe_dump(plans, stream, allow_unicode=True, sort_keys=False)
        os.replace(pending, path)
    except OSError as exc:
        raise ValueError(f'无法保存 POS 老化计划，{exc.strerror}') from None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def database_settings():
    settings = read_yaml('database.yaml')
    for key in ('host', 'port', 'user', 'password', 'database'):
        value = os.getenv('POS_AGING_DB_' + key.upper())
        if value is not None:
            settings[key] = value
    settings['port'] = int(settings.get('port', 3306))
    return settings
