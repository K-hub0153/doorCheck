"""预检失败重试的报告视图；原始运行和采集证据仍按运行编号保存。"""
import json

from .accounts import run_account


def replacement_map(rows):
    indexed = {row['run_id']: row for row in rows}
    replacements = {}
    for row in rows:
        snapshot = row.get('snapshot') or {}
        if isinstance(snapshot, str):
            snapshot = json.loads(snapshot)
        previous_id = snapshot.get('_replaces_preflight_run')
        previous = indexed.get(previous_id)
        if (previous and previous_id != row['run_id']
                and previous['state'] == 'BLOCKED' and previous['result'] == 'BLOCKED'
                and previous['sn'] == row['sn'] and run_account(previous) == run_account(row)):
            replacements[previous_id] = row
    return replacements


def resolve(row, replacements):
    visited = set()
    while row['run_id'] in replacements and row['run_id'] not in visited:
        visited.add(row['run_id'])
        row = replacements[row['run_id']]
    return row


def report_run(repository, run_id):
    row = repository.get(run_id)  # 先校验原运行的访问权限。
    if not row:
        raise ValueError('运行不存在')
    if row['state'] != 'BLOCKED' or row['result'] != 'BLOCKED':
        return row
    return resolve(row, replacement_map(repository.runs()))


def report_rows(repository, batch_id=None):
    rows = repository.runs(batch_id=batch_id) if batch_id else repository.runs()
    # 仅预检失败的运行可能由其他批次的重试替代。
    if batch_id and any(row['state'] == row['result'] == 'BLOCKED' for row in rows):
        rows = repository.runs()
    replacements = replacement_map(rows)
    visible, seen = [], set()
    for row in rows:
        if batch_id is not None and row['batch_id'] != batch_id:
            continue
        current = resolve(row, replacements)
        if current['run_id'] not in seen:
            visible.append(current)
            seen.add(current['run_id'])
    return visible
