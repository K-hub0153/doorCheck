"""Discover only POS Aging instances on an attached local IPv4 subnet."""
import http.client
import ipaddress
import json
import socket
from concurrent.futures import ThreadPoolExecutor, as_completed

import psutil

from .client import Connection, wifi_ip


def interfaces():
    stats = psutil.net_if_stats()
    for name, addresses in psutil.net_if_addrs().items():
        if not stats.get(name) or not stats[name].isup or name.lower().startswith(
                ('lo', 'utun', 'veth', 'docker', 'vmnet', 'vbox', 'bluetooth')):
            continue
        for addr in addresses:
            if addr.family != socket.AF_INET or not addr.netmask:
                continue
            try:
                ip = wifi_ip(addr.address)
                yield name, ipaddress.IPv4Interface(f'{ip}/{addr.netmask}')
            except ValueError:
                continue


def identity(address, source, timeout):
    conn = Connection(str(address), timeout=timeout, source_address=(str(source), 0))
    try:
        conn.request('GET', '/v3/identity')
        reply = conn.getresponse()
        if reply.status != 200:
            return None
        data = json.loads(reply.read(1024))
        if (isinstance(data, dict) and data.get('service') == 'com.weidian.posaging'
                and data.get('version') in (3, 4) and isinstance(data.get('model'), str)):
            return dict(ip=str(address), model=data['model'][:64], id=conn.device_id,
                        sn=data.get('sn', ''), version=data['version'])
    except (OSError, http.client.HTTPException, ValueError, KeyError):
        return None
    finally:
        conn.close()


def scan(interface, progress, cancel, on_found=None):
    network = interface.network
    if interface not in [iface for _, iface in interfaces()] or network.prefixlen < 16:
        raise ValueError('请选择本机局域网网卡，子网范围不能超过 /16')
    addresses = [ip for ip in network.hosts() if ip != interface.ip]
    found = {}
    with ThreadPoolExecutor(max_workers=48) as pool:
        for offset in range(0, len(addresses), 96):
            if cancel.is_set():
                break
            work = [pool.submit(identity, ip, interface.ip, 1.5) for ip in addresses[offset:offset + 96]]
            for checked, future in enumerate(as_completed(work), offset + 1):
                if cancel.is_set():
                    for task in work:
                        task.cancel()
                    return list(found.values())
                info = future.result()
                if info and info['id'] not in found:
                    found[info['id']] = info
                    if on_found:
                        on_found(info)
                if checked % 16 == 0 or checked == len(addresses):
                    progress(checked, len(addresses), len(found))
    return sorted(found.values(), key=lambda d: ipaddress.IPv4Address(d['ip']))
