"""POS station configuration and compatibility with existing installations."""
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
        if mes['environment'] not in ('production', 'test', 'factory_test'):
            raise ValueError('MES environment 仅支持 test、factory_test 或 production')
        if mes['environment'] == 'factory_test':
            raise ValueError('MES 仅支持 test 或 production')
        profile = mes[mes['environment']]
        for key in ('base_url', 'username', 'password', 'prod_no', 'station_no'):
            if not isinstance(profile.get(key), str):
                raise ValueError(f'MES {key} 请用字符串配置')
        if not isinstance(profile.get('retest'), bool) or not profile['base_url']:
            raise ValueError('请检查 MES 地址和 retest 配置')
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
