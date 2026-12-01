"""按设备连接地址选择传输，VSM 地址可直接保存和恢复。"""
from .ssh_transport import SSHTransport
from ..domain.connection import uses_vsm


def is_vsm(device):
    return uses_vsm(device)


def create_transport(device, **kwargs):
    if is_vsm(device):
        from .vsm import VSMTransport
        return VSMTransport(device, **kwargs)
    return SSHTransport(device, **kwargs)
