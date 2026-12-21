"""Confirm the active device before printing or submitting its results."""
from .device import Device, devices
from .flow import DeviceChanged
from ..utils.label_printer import print_label


def verify_connection(report, connection, disconnected):
    try:
        sn = Device(report.serial).sn()
        if connection and devices().get(report.serial) != connection:
            raise DeviceChanged('POS 连接已变化，请重新测试')
    except (OSError, RuntimeError) as exc:
        raise DeviceChanged('无法确认原 POS 连接，请刷新设备并重新测试') from exc
    if sn != report.sn or (disconnected and disconnected.is_set()):
        raise DeviceChanged('POS 已断开或 SN 已变化，请重新测试')


def print_report(report, serial, printer_config, connection=None, disconnected=None):
    if not report or not report.can_print or report.serial != serial:
        raise ValueError('仅允许打印当前 POS 全部功能项通过的标签')
    verify_connection(report, connection, disconnected)
    if not print_label(report.sn, printer_config):
        raise RuntimeError('打印任务未被接受')


def print_and_record(store, report, serial, printer_config, connection, session):
    print_report(report, serial, printer_config, connection, session)
    return store.mark_printed(report)


def submit_mes(store, client, report, connection, session, account, secret, code):
    def check():
        verify_connection(report, connection, session)

    check()
    store.mark_mes(report, '提交中')
    try:
        client.submit(report, account, secret, code, before_create=check)
    except Exception:
        store.mark_mes(report, '')
        raise
    store.mark_mes(report, f'已过站 {client.env} {code or report.sn}')
