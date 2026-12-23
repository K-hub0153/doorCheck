"""POS station configuration and compatibility with existing installations."""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml


def load_config(path):
    cfg = yaml.safe_load(path.read_text(encoding='utf-8'))
    try:
        if cfg.setdefault('screen_mode', 'auto') not in ('auto', 'manual'):
            raise ValueError('screen_mode 仅支持 auto 或 manual')
        for field, low, high in [('stress_seconds', 1, 110), ('touch_timeout_seconds', 1, 210),
                                 ('ethernet_min_mbps', 1, 100000)]:
            if type(cfg[field]) is not int or not low <= cfg[field] <= high:
                raise ValueError(f'{field} 应为 {low} 至 {high} 的整数')
        levels = cfg['brightness_percent']
        if (not isinstance(levels, list) or len(levels) < 3
                or any(type(v) is not int or not 0 <= v <= 100 for v in levels)
                or max(levels) <= max(levels[0], levels[-1])):
            raise ValueError('brightness_percent 需要依次调亮、调暗，范围 0 至 100')
        mes = cfg['mes']
        if not isinstance(mes.setdefault('upload', False), bool):
            raise ValueError('mes.upload 仅支持 true 或 false')
        if mes['environment'] not in ('production', 'test'):
            raise ValueError('MES 仅支持 test 或 production')
        profile = mes[mes['environment']]
        for key in ('base_url', 'username', 'password', 'prod_no', 'station_no'):
            if not isinstance(profile.get(key), str):
                raise ValueError(f'MES {key} 请用字符串配置')
        if not profile['base_url']:
            raise ValueError('请检查 MES 地址配置')
        if mes['environment'] == 'test' and not isinstance(profile.get('retest'), bool):
            raise ValueError('请检查测试环境 retest 配置')
        # macOS preserves the previous external configuration across upgrades.
        if 'printer' not in cfg and cfg.get('label_template') == 'default':
            cfg['printer'] = {'label_templates': {'pos': 'config/label_pos.yaml'},
                              'print_background': False, 'background_image': 'config/标签打印底图.png'}
        templates = cfg['printer']['label_templates']
        if templates['pos'] == 'config/printer/label_pos.yaml':
            templates['pos'] = 'config/label_pos.yaml'
        if not cfg['data_url'] or not templates['pos']:
            raise ValueError('请配置产测上传地址和标签模板')
        for key in ('ssid', 'password'):
            if not isinstance(cfg['wifi'][key], str):
                raise ValueError(f'Wi-Fi {key} 请用引号包裹字符串')
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError(f'请检查 {path} 中的配置，{exc}') from None
    return cfg


def save_mes_station(path, environment, *, upload, base_url, username, password, prod_no, station_no):
    """保存上传开关与当前环境的工位配置，保留测试条码和其他配置。"""
    path = Path(path)
    try:
        cfg = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    except (OSError, yaml.YAMLError, UnicodeError) as exc:
        raise ValueError('MES 配置文件无法读取') from exc
    if not isinstance(cfg, dict) or not isinstance(cfg.get('mes'), dict):
        raise ValueError('MES 配置格式无效')
    profile = cfg['mes'].setdefault(environment, {})
    if not isinstance(profile, dict):
        raise ValueError('MES 环境配置格式无效')
    cfg['mes']['upload'] = upload
    profile.update(base_url=base_url, username=username, password=password,
                   prod_no=prod_no, station_no=station_no)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', delete=False) as tmp:
        yaml.safe_dump(cfg, tmp, allow_unicode=True, sort_keys=False)
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return cfg['mes']
