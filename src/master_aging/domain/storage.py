"""分开的存储项目默认参数，不猜测设备不存在的挂载目录。"""


def storage_defaults(key, max_log_mib=1024):
    return {
        'enabled': key == 'ssd',
        'duration_min': 4320,
        'targets': ['/data'] if key == 'ssd' else [],
        'write_budget_gib': 440.0 if key == 'ssd' else 8.0,
        'chunk_mib': 1024 if key == 'ssd' else 128,
        'rounds': 432 if key == 'ssd' else 24,
        'log_reserve_mib': max_log_mib,
        'metadata_reserve_mib': 128,
        'cumulative_write_budget_gib': None,
        'direct': True,
    }
