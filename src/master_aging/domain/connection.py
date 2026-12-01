"""连接方式独立于设备的局域网地址保存。"""
import hashlib
import json


def vsm_address(sn):
    return 'vsm:' + (sn if len(sn) <= 41 else hashlib.sha256(sn.encode()).hexdigest()[:32])


def connection_metadata(device):
    snapshot = device.get('snapshot') or {}
    if isinstance(snapshot, str):
        snapshot = json.loads(snapshot)
    return snapshot.get('_connection') or {}


def uses_vsm(device):
    return (device.get('transport') == 'vsm' or device.get('ip', '').startswith('vsm:')
            or connection_metadata(device).get('transport') == 'vsm')


def saved_connection(device):
    if uses_vsm(device):
        return {'transport': 'vsm', 'ip': vsm_address(device['sn'])}
    return {'transport': 'ssh', 'ip': device['ip'], 'port': device.get('port', 22)}


def restore_connection(row, legacy_vsm=False):
    """旧数据仅有明确 VSM 部署证据时才补判，不把未知局域网设备当 VSM。"""
    metadata = connection_metadata(row)
    if uses_vsm(row) or (not metadata and legacy_vsm):
        row.update(transport='vsm', ip=vsm_address(row['sn']))
    elif metadata:
        row['transport'] = metadata.get('transport', 'ssh')
        if metadata.get('port') is not None:
            row['port'] = metadata['port']
    return row
