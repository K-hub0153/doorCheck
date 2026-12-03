import hashlib
import json
import re
from datetime import datetime, timezone
from uuid import uuid4

ITEMS = {'cpu': 'CPU', 'ddr': 'DDR', 'emmc': 'eMMC', 'ssd': 'SSD', 'lte': '4G',
         'battery': '电池'}
ITEM_LABELS = dict(ITEMS, storage='SSD/eMMC（旧任务）')
STORAGE_KEYS = ('storage', 'emmc', 'ssd')
FINAL = {'PASS', 'FAIL', 'ABORTED', 'INCOMPLETE', 'NOT_APPLICABLE', 'BLOCKED'}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def new_id():
    return uuid4().hex


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    allow_nan=False).encode('utf-8')).hexdigest()


# 数据库附加的连接/展示信息不属于不可变执行计划；摘要字段本身也不参与摘要。
CONFIG_METADATA = ('_connection', '_replaces_preflight_run')


def config_digest(plan):
    return digest({k: v for k, v in plan.items() if k not in CONFIG_METADATA + ('config_hash',)})


def config_matches(plan, status):
    actual = status.get('config_hash')
    if not actual:
        return False
    if status.get('config_hash_version') == 2:
        return actual == config_digest(plan)
    if status.get('config_hash_version') not in (None, 1):
        return False
    # 旧执行器对完整启动快照取摘要（包括嵌入的 config_hash）。
    # 只移除数据库另加的字段，绝不直接信任数据库里旧的 config_hash。
    original = {k: v for k, v in plan.items() if k not in CONFIG_METADATA}
    return actual in (digest(plan), digest(original))


def storage_configs(plan):
    return {key: cfg for key, cfg in plan.get('items', {}).items()
            if key in STORAGE_KEYS and cfg.get('enabled')}


def safe_sn(sn):
    return re.sub(r'[^a-zA-Z0-9_.-]', '_', sn)[:80].strip('.') or 'unknown'


def conclusion(items):
    values = [i.get('result') for i in items.values() if i.get('result') != 'NOT_APPLICABLE']
    for result in ('FAIL', 'ABORTED', 'BLOCKED'):
        if result in values:
            return result
    return 'PASS' if values and all(v == 'PASS' for v in values) else 'INCOMPLETE'
