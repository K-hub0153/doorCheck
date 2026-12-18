from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
import yaml
from ..domain.policies import DEFAULT_LTE_INTERVAL_S, DEFAULT_REVERSE_RETRIES, DEFAULT_SAMPLE_RETRIES, validate_plan
from ..domain.storage import storage_defaults


def app_dir():
    if getattr(sys, 'frozen', False):
        from src.utils.paths import get_app_dir
        return Path(get_app_dir()).resolve()
    return Path(__file__).resolve().parents[3]


def config_path():
    return app_dir() / 'config/master_aging/config.yaml'


def normalize_config(plan):
    """迁移旧配置；历史运行快照保持原样，用于核验和补采。"""
    result = deepcopy(plan)
    result.pop('max_parallel_devices', None)
    result.setdefault('sample_retries', DEFAULT_SAMPLE_RETRIES)
    items = result.get('items', {})
    if 'lte' in items:
        items['lte'].setdefault('sample_interval_s', DEFAULT_LTE_INTERVAL_S)
    if 'battery' in items:
        items['battery'].setdefault('reverse_tolerance_ma', None)
        items['battery'].setdefault('reverse_retries', DEFAULT_REVERSE_RETRIES)
    if result.get('schema_version') == 1 and 'storage' in result.get('items', {}):
        # 只迁移本机下一次启动的计划；历史数据库快照绝不迁移。
        legacy = result['items'].pop('storage')
        result['items']['emmc'] = storage_defaults('emmc', result['max_log_mib'])
        result['items']['ssd'] = storage_defaults('ssd', result['max_log_mib'])
        # 旧目录无法仅凭名字判断介质，保留参数但要求保存前核对 SSD 目录。
        result['items']['ssd'].update(legacy)
        result['schema_version'] = 2
    for key in ('usb', 'hdmi'):
        result.get('items', {}).pop(key, None)
    environment = result.get('environment') or {}
    result['environment'] = {'cabinet_id': environment.get('cabinet_id', environment.get('chamber_id'))}
    return result


def load_config(path=None):
    with (path or config_path()).open(encoding='utf-8') as stream:
        result = yaml.safe_load(stream)
    return normalize_config(result)


def save_config(plan, path=None):
    plan = validate_plan(normalize_config(plan))
    path = path or config_path()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=path.name + '.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            yaml.safe_dump(plan, stream, allow_unicode=True, sort_keys=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def database_settings():
    """数据库凭据不得混入老化计划，允许部署环境覆盖连接配置。"""
    with (app_dir() / 'config/master_aging/database.yaml').open(encoding='utf-8') as stream:
        settings = yaml.safe_load(stream) or {}
    for key in ('host', 'port', 'user', 'password', 'database'):
        value = os.environ.get('MASTER_AGING_DB_' + key.upper())
        if value is not None:
            settings[key] = value
    settings['port'] = int(settings.get('port', 3306))
    return settings


def ssh_settings():
    # 只读取既有凭据，不导入/修改主控单例，不把凭据写入运行快照。
    with (app_dir() / 'config/master_control/config.yaml').open(encoding='utf-8') as stream:
        settings = yaml.safe_load(stream).get('ssh', {})
    return {key: settings[key] for key in ('username', 'password', 'timeout') if key in settings}


def vsm_settings():
    """VSM 配置只包含本地命令；凭据不写入计划、设备记录或日志。"""
    path = app_dir() / 'config/master_aging/vsm.yaml'
    settings = {}
    if path.exists():
        with path.open(encoding='utf-8') as stream:
            settings = yaml.safe_load(stream) or {}
    return {'command': os.environ.get('MASTER_AGING_VSM_COMMAND') or settings.get('command', ''),
            'timeout': max(5, min(120, int(settings.get('timeout', 45))))}
