"""只使用设备已记录的有效时长和校验轮数，不在断线期间推算进度。"""
import math

from .models import ITEM_LABELS as ITEMS, STORAGE_KEYS


def aging_progress(status):
    running, ended, details = [], [], []
    for key, item in status.get('items', {}).items():
        if item.get('result') == 'NOT_APPLICABLE':
            continue
        planned = item.get('planned_s', 0)
        effective = item.get('effective_s', 0)
        if (not isinstance(planned, (int, float)) or not math.isfinite(planned) or planned <= 0
                or not isinstance(effective, (int, float)) or not math.isfinite(effective)):
            continue
        ratio = max(0, min(1, effective / planned))
        if item.get('result') == 'PASS':
            ratio = 1
        elif key in STORAGE_KEYS:
            for target in item.get('storage_progress', {}).values():
                rounds = target.get('planned_rounds', 0)
                if rounds > 0:
                    ratio = min(ratio, max(0, min(1, target.get('completed_rounds', 0) / rounds)))
        (ended if item.get('result') else running).append(ratio)
        details.append('%s：有效 %.1f / %.1f 小时%s' % (
            ITEMS.get(key, key), max(0, effective) / 3600, planned / 3600,
            ' · ' + item['result'] if item.get('result') else ''))
    if not running and not ended:
        return None, ''
    ratio = min(running) if running else max(ended)
    percent = 100 if status.get('result') == 'PASS' else min(99, int(ratio * 100))
    return percent, '按未结束项目的最低进度显示，全部结束后显示最高进度。存储同时核对时长和校验轮数。\n' + '\n'.join(details)


def storage_wait_text(item, target):
    """旧运行也可由既有计划秒数/轮数说明当前调度阶段。"""
    completed, rounds = target['completed_rounds'], target['planned_rounds']
    if target['pending']:
        return '当前轮读写校验中'
    if completed >= rounds:
        return '校验轮次完成，持续监测至计划结束'
    wait = max(0, completed * item.get('planned_s', 0) / max(1, rounds) - item.get('effective_s', 0))
    if wait > 0:
        return '等待第 %s 轮，按最近进度约 %.1f 分钟后开始' % (completed + 1, wait / 60)
    return '等待调度第 %s 轮' % (completed + 1)
