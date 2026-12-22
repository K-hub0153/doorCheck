"""Confirm the active device before printing or submitting its results."""
from .device import Device, devices
from .flow import DeviceChanged
from ..utils.label_printer import print_label
from src.utils.logger import logger


def verify_connection(report, connection, disconnected):
    try:
        sn = Device(report.serial).sn()
        current = devices().get(report.serial)
        # Windows 打印标签等总线抖动会重新枚举设备、改变 transport_id；
        # 只要设备仍在线（device 状态）且 SN 一致，即视为同一台 POS。
        if connection and (not current or current.state != 'device'):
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
    logger.info('POS 标签打印开始 serial=%s sn=%s', serial, report.sn)
    print_report(report, serial, printer_config, connection, session)
    recorded = store.mark_printed(report)
    logger.info('POS 标签打印已接受 serial=%s sn=%s recorded=%s', serial, report.sn, recorded)
    return recorded


def submit_mes(store, client, report):
    # Printing has already verified the device and accepted the label.  MES is
    # an independent network operation, so a transient ADB change must not
    # prevent the just-printed record from being reported.
    store.mark_mes(report, '提交中')
    logger.info('POS 凯木金 MES 开始上报 sn=%s', report.sn)
    try:
        client.submit(report)
    except Exception:
        store.mark_mes(report, '')
        logger.error('POS 凯木金 MES 上报失败 sn=%s', report.sn, exc_info=True)
        raise
    store.mark_mes(report, f'已过站 {client.environment} {report.sn}')
    logger.info('POS 凯木金 MES 上报成功 sn=%s', report.sn)
