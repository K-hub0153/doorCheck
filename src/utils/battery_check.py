"""主控产测和老化共用的电池复测规则，不改变厂商状态位定义。"""
import time


# 仅匹配厂家确认的充电终止(0x4000)+放电终止(0x0800)双告警位。
# 低 4 位是电量计通信错误码，现场可能从 0x0 变化为 0x3，不能参与故障身份判断。
FAULT_MASK = 0x4800
RECHECKS = 3


def fault_reason(status):
    return f'电池状态异常 0x{status:04X}（充电终止和放电终止双告警），连续复测 {RECHECKS} 次仍未恢复'


def is_fault(status):
    return status is not None and status & FAULT_MASK == FAULT_MASK


def check_battery(read, needs_recheck, on_retry):
    """每次均取完整新样本。其他异常交回调用方执行原有的读取失败和保护逻辑。"""
    sample = read()
    for attempt in range(1, RECHECKS + 1):
        if not needs_recheck(sample):
            return sample, False
        on_retry(sample, f'电池状态异常，准备复测 {attempt}/{RECHECKS}')
        time.sleep(1)
        sample = read()
    return sample, needs_recheck(sample)
