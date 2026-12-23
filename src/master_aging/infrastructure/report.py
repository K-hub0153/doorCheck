"""报告模板按需从当前仓储取数渲染。"""
import base64
import csv
import io
from html import escape
import json
import math
import sys
import threading
from functools import lru_cache, wraps
from pathlib import Path
from urllib.parse import quote
from ..domain.models import ITEM_LABELS as ITEMS
from ..domain.interruption import cloud_ended
from ..domain.execution_log import format_record
from ..domain.diagnostics import GENERIC_MONITOR_REASON, LTE_SCOPE, item_reason, item_scope
from ..domain.time_display import china_time
from .accounts import run_account
from .report_view import report_rows, report_run

STYLE = '''body{font:15px system-ui,sans-serif;color:#263449;background:#f3f6fa;margin:0}
main{max-width:1200px;margin:auto;padding:32px}h1{font-size:26px}h2{font-size:20px;margin-top:32px}
.card{background:white;border:1px solid #dde4ed;border-radius:12px;padding:20px;margin:16px 0}
table{border-collapse:collapse;width:100%;background:white}td,th{padding:10px;border:1px solid #dbe2ea;text-align:left;word-break:break-word}
th{background:#eef3f9}.PASS{color:#147d51}.FAIL,.BLOCKED{color:#be2438}.INCOMPLETE,.ABORTED{color:#a46800}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px}svg{width:100%;height:180px}small{color:#607087}
a{color:#1a62bf}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(350px,1fr));gap:16px}
.table-scroll{overflow-x:auto}.timeline td{vertical-align:top}.timeline .time{white-space:nowrap;font-variant-numeric:tabular-nums}
.timeline .event{min-width:130px;font-weight:600}.timeline .description{min-width:260px}
.timeline details{margin-top:8px}.timeline summary{cursor:pointer;color:#607087;font-size:12px}
.badge{display:inline-block;border-radius:4px;padding:2px 7px;background:#eef3f9;font-size:12px;margin-left:6px}
.legend{display:flex;flex-wrap:wrap;gap:8px 18px;margin-top:8px}.legend span{font-size:12px}
@media print{body{background:white}main{max-width:none;padding:0}.card{break-inside:avoid}.grid{display:block}svg{height:220px}}'''

RESULT_LABELS = {'PASS': '通过', 'FAIL': '失败', 'INCOMPLETE': '未完成', 'ABORTED': '已停止',
                 'BLOCKED': '预检未通过', 'NOT_APPLICABLE': '不适用'}
STATE_LABELS = {'RUNNING': '开始老化', 'PREFLIGHT': '开始预检', 'WAIT_OPERATOR': '等待电源确认',
                'WAIT_CURRENT': '等待充放电电流', 'FINISHED': '老化结束', 'STOPPING': '正在停止',
                'SAFETY_STOP': '保护停止', 'RECONNECTING': '等待设备重连',
                'CONFIG_MISMATCH': '配置校验失败', 'BLOCKED': '预检未通过'}

_REPORT_LOCK = threading.RLock()


def serialized(function):
    @wraps(function)
    def execute(*args, **kwargs):
        with _REPORT_LOCK:
            return function(*args, **kwargs)
    return execute


def text(value):
    return escape(str(value if value is not None else '缺失'))


def evidence_text(value):
    """规范旧记录中的说明字段；提供的原始 JSON 保留原文。"""
    def present(data):
        if isinstance(data, dict):
            return {key: (LTE_SCOPE if key == 'scope' and isinstance(child, str)
                          and child.startswith('沿用产测') else present(child))
                    for key, child in data.items()}
        if isinstance(data, list):
            return [present(child) for child in data]
        return data
    return json.dumps(present(value), ensure_ascii=False, indent=2)


def local_time(value):
    return china_time(value)


def event_summary(record):
    data, kind = record['data'], record['kind']
    phase = {'charge': '充电', 'discharge': '放电'}.get(data.get('phase'), '')
    item = ITEMS.get(data.get('item'), data.get('item') or '')
    if kind == 'operator':
        return '电池', phase + '电源已确认', data.get('reason') or '开始检测实际电流，连续达标后计时'
    if kind == 'write_reservation':
        return item or 'SSD/eMMC', '预留写入预算', '%s · 第 %s 轮 · %s 字节' % (data.get('target', ''), data.get('round', ''), data.get('bytes', ''))
    if kind == 'storage':
        return item or 'SSD/eMMC', '写入与读取校验完成', '%s · 第 %s 轮 · 写入 %s 字节，校验 %s 字节' % (
            data.get('target', ''), data.get('round', ''), data.get('written_bytes', ''), data.get('verified_bytes', ''))
    if data.get('error'):
        return item or '整机', '执行异常', data['error']
    if data.get('stage') in ('sample_retry', 'sample_recovered'):
        title = '采样恢复' if data['stage'] == 'sample_recovered' else '采样异常，等待复测'
        return item, title, data['reason']
    if data.get('stage') == 'preflight':
        return item, '预检通过' if data.get('result') == 'PASS' else '预检未通过', data.get('reason', '')
    result = data.get('result')
    if result:
        title = '老化结束' if data.get('state') == 'FINISHED' else '项目结束'
        description = data.get('reason') or ('进程清理异常：' + '；'.join(data['cleanup_errors']) if data.get('cleanup_errors') else '本次运行已结束')
        return item or '整机', title, description
    state = data.get('state')
    if phase:
        if state == 'RUNNING':
            return item or '电池', phase + '开始计时', data.get('reason') or '实际电流已连续达标'
        if state == 'WAIT_CURRENT':
            return item or '电池', '等待' + phase + '电流', data.get('reason') or '无需再次人工确认，实际电流连续达标后自动计时'
        if state == 'WAIT_OPERATOR' or (not state and data.get('token') is not None):
            operation = '请接入适配器' if data['phase'] == 'charge' else '请拔除适配器并接好放电负载'
            return item or '电池', '等待' + phase + '电源确认', data.get('reason') or operation
    return item or '整机', STATE_LABELS.get(state, state or '运行事件'), data.get('reason') or ('所选项目已启动' if state == 'RUNNING' else '')


def event_timeline(records, item_reasons=None):
    # 沿用设备序号保证因果顺序，设备时钟校准不应打乱先后关系。
    ordered = sorted(records, key=lambda r: r['seq'])
    origins = {}
    for record in ordered:
        origins.setdefault(record.get('boot_id'), record.get('monotonic'))
    events = [record for record in ordered if record['kind'] != 'metric']
    body = '<h2>事件时间线</h2><p><small>时间统一显示为北京时间（UTC+8）；累计用时从同次设备启动的首条记录起算，不等于项目有效时长。事件按设备序号排列。</small></p>'
    if not events:
        return body + '<div class="card">暂无事件记录</div>'
    body += '<div class="table-scroll"><table class="timeline"><thead><tr><th>时间 / 累计用时</th><th>项目</th><th>事件 / 结果</th><th>说明</th></tr></thead><tbody>'
    for record in events:
        item, title, description = event_summary(record)
        if description == GENERIC_MONITOR_REASON and item_reasons:
            description = item_reasons.get(record['data'].get('item'), description)
        start, current = origins[record.get('boot_id')], record.get('monotonic')
        elapsed = '用时缺失'
        if isinstance(start, (int, float)) and isinstance(current, (int, float)):
            seconds = max(0, int(current - start))
            elapsed = '+%02d:%02d:%02d' % (seconds // 3600, seconds // 60 % 60, seconds % 60)
        result = record['data'].get('result')
        badge = '<span class="badge ' + text(result) + '">' + text(RESULT_LABELS.get(result, result)) + '</span>' if result else ''
        body += ('<tr><td class="time">' + text(local_time(record.get('utc'))) + '<br><small>' + elapsed
                 + ' · #' + text(record['seq']) + '</small></td><td>' + text(item) + '</td><td class="event">' + text(title) + badge
                 + '</td><td class="description">' + text(description) + '<details><summary>原始事件</summary><pre>'
                 + text(evidence_text(record['data'])) + '</pre></details></td></tr>')
    return body + '</tbody></table></div>'


@lru_cache(maxsize=1)
def favicon_url():
    if getattr(sys, 'frozen', False):
        path = Path(sys._MEIPASS) / 'vdian.ico'
    else:
        path = Path(__file__).resolve().parents[2] / 'ui' / 'icon' / 'vdian.ico'
    return ('data:image/x-icon;base64,' + base64.b64encode(path.read_bytes()).decode('ascii')) if path.is_file() else ''


def document(title, body):
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width">'
            '<link rel="icon" type="image/x-icon" href="' + favicon_url() + '">'
            '<title>' + text(title) + '</title><style>' + STYLE
            + '</style></head><body><main>' + body + '</main></body></html>')


CURVE_LABELS = ('CPU 忙碌率 %', '最高 CPU 温度 ℃', '电池 SOC %', '电池净电流 mA', '电池电压 mV', '电池温度 ℃')
CURVE_COLORS = ('#286aca', '#d34b31', '#168458', '#9149b8', '#ae7700', '#02838e', '#c4387b', '#566337')


def metric_curves(records):
    curves = {label: [] for label in CURVE_LABELS}
    for record in records:
        if record['kind'] != 'metric':
            continue
        data = record['data']
        if 'lte' in data and 'cpu' not in data:
            continue
        battery = data.get('battery', {})
        temps = [v for v in data.get('temperature_c', {}).values() if finite_number(v)]
        values = (data.get('cpu', {}).get('busy_pct'), max(temps) if temps else None,
                  battery.get('soc_pct'), battery.get('current_ma'), battery.get('voltage_mv'), battery.get('temperature_c'))
        for label, value in zip(CURVE_LABELS, values):
            curves[label].append((record['monotonic'], value))
    return curves


def finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def cloud_gap_limit(records, snapshot):
    # 兼容同一原任务内旧版的 5 分钟摘要及升级后逐条保存的采样。
    interval = max((record.get('cloud_metric_interval_s', 300)
                    for record in records if record['kind'] == 'metric'), default=0)
    return max(snapshot.get('max_sample_gap_s', 120), interval * 2)


def reduce_points(valid):
    # 每桶保留极大/极小，保证温度或电流尖峰不会被平均隐藏。
    if len(valid) > 600:
        width = max(1, len(valid) // 300)
        reduced = [valid[0]]
        for start in range(0, len(valid), width):
            bucket = valid[start:start + width]
            reduced.extend(sorted({min(bucket, key=lambda p: p[1]), max(bucket, key=lambda p: p[1])}))
        reduced.append(valid[-1])
        valid = sorted(set(reduced))
    return valid


def chart_segments(points, gap_limit):
    segments, segment = [], []
    for x, y in points:
        valid = finite_number(x) and finite_number(y)
        if segment and (not valid or x <= segment[-1][0] or x - segment[-1][0] > gap_limit):
            segments.append(reduce_points(segment))
            segment = []
        if valid:
            segment.append((x, y))
    if segment:
        segments.append(reduce_points(segment))
    return segments


def comparison_chart(label, series):
    # 先按原始采样缺口分段，再保留桶内极值，避免降采样跨越缺失区间。
    prepared, legend = [], []
    for index, (name, points, gap_limit) in enumerate(series):
        color = CURVE_COLORS[index] if index < len(CURVE_COLORS) else 'hsl(%.1f,65%%,40%%)' % (index * 137.508 % 360)
        segments = points if gap_limit is None else chart_segments(points, gap_limit)
        valid = [point for part in segments for point in part]
        if valid:
            prepared.append((color, segments))
            suffix = ' · 最小 %.3f / 最大 %.3f / 最新 %.3f' % (min(y for _, y in valid), max(y for _, y in valid), valid[-1][1])
        else:
            suffix = ' · 无有效采样'
        legend.append('<span style="color:' + color + '">● ' + text(name + suffix) + '</span>')
    body = '<div class="card"><b>' + text(label) + '</b>'
    if prepared:
        values = [point for _, segments in prepared for part in segments for point in part]
        xmin, xmax = min(x for x, _ in values), max(x for x, _ in values)
        ymin, ymax = min(y for _, y in values), max(y for _, y in values)
        body += '<svg viewBox="0 0 980 210" role="img" aria-label="' + text(label) + '">'
        body += '<path d="M85 20 V170 H960" fill="none" stroke="#b0bdcd"/>'
        for color, segments in prepared:
            for part in segments:
                coordinates = [(85 + (x - xmin) / max(1, xmax - xmin) * 875,
                                170 - (y - ymin) / max(1, ymax - ymin) * 150) for x, y in part]
                if len(coordinates) == 1:
                    body += '<circle cx="%.2f" cy="%.2f" r="3" fill="%s"/>' % (*coordinates[0], color)
                else:
                    body += '<polyline fill="none" stroke="' + color + '" stroke-width="2" points="' + ' '.join('%.2f,%.2f' % p for p in coordinates) + '"/>'
        body += ('<g fill="#607087" font-size="13"><text x="3" y="25">%.2f</text><text x="3" y="174">%.2f</text>'
                 '<text x="85" y="195">%.1f 分钟</text><text x="960" y="195" text-anchor="end">%.1f 分钟</text></g></svg>' %
                 (ymax, ymin, xmin / 60, xmax / 60))
    else:
        body += '<p>有效数据不足</p>'
    return body + '<div class="legend">' + ''.join(legend) + '</div></div>'


def chart(label, points, gap_limit=40):
    origin = points[0][0] if points else 0
    return comparison_chart(label, [(label, [(x - origin, y) for x, y in points], gap_limit)])


def render_execution_log(row, records, local=False):
    status = json.loads(row['status'])
    config = json.loads(row.get('snapshot') or '{}').get('items', {})
    stream = io.StringIO()
    stream.write('主控老化执行日志\nSN：%s  IP：%s\n运行：%s\n状态：%s  结果：%s\n' %
                 (row['sn'], row['ip'], row['run_id'], row['state'], row['result'] or '未结束'))
    for key in ('error', 'connection_error', 'safety_stop', 'attachment_error'):
        if status.get(key):
            stream.write('%s：%s\n' % (key, status[key]))
    for key, item in status.get('items', {}).items():
        stream.write('%s：%s；%s\n' % (ITEMS.get(key, key), item.get('result') or '进行中',
                                      item_reason(key, item, records, config.get(key))))
        if item.get('argv'):
            stream.write('执行参数：' + json.dumps(item['argv'], ensure_ascii=False) + '\n')
    if local:
        stream.write('以下为本机事件与指标摘要，时间为 UTC。完整记录见本地详细日志。\n\n')
    else:
        stream.write('以下为云端事件及精简指标摘要，时间为 UTC，序号可能不连续。详细采样和工具输出保存在执行任务电脑的 logs/master_aging 目录。\n\n')
    for record in sorted(records, key=lambda r: r['seq']):
        data = record['data']
        if data.get('reason') == GENERIC_MONITOR_REASON and data.get('item') in status.get('items', {}):
            key = data['item']
            data = dict(data, reason=item_reason(key, status['items'][key], records, config.get(key)))
            record = dict(record, data=data)
        stream.write(format_record(record))
    return stream.getvalue()


@serialized
def execution_log(repository, run_id):
    row = repository.get(run_id)
    if not row:
        raise ValueError('运行不存在')
    return render_execution_log(row, repository.records(run_id), getattr(repository, 'local', False))


def render_metrics(records):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(['seq', 'utc', 'received_at', 'boot_id', 'monotonic_s', 'metric', 'value'])
    def flatten(value, prefix=''):
        if isinstance(value, dict):
            for key, child in value.items():
                yield from flatten(child, prefix + '.' + key if prefix else key)
        else:
            yield prefix, json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value
    for record in records:
        if record['kind'] == 'metric':
            for key, value in flatten(record['data']):
                # 防止设备字符串在电子表格内被当作公式执行。
                if isinstance(value, str) and value.startswith(('=', '+', '-', '@')):
                    value = "'" + value
                writer.writerow([record['seq'], record['utc'], record.get('received_at'), record['boot_id'], record['monotonic'], key, value])
    return '\ufeff' + stream.getvalue()


@serialized
def render_report(repository, run_id, *, archived_row=None, records=None):
    local = getattr(repository, 'local', False)
    row = archived_row or report_run(repository, run_id)
    run_id = row['run_id']
    status, snapshot = json.loads(row['status']), json.loads(row['snapshot'])
    if records is None:
        records = repository.records(run_id)
    items = status.get('items', {})
    reasons = {key: item_reason(key, item, records, snapshot.get('items', {}).get(key))
               for key, item in items.items()}
    result = row['result'] or 'INCOMPLETE'
    body = '<h1>主控设备老化报告</h1><p>SN：' + text(row['sn']) + ' · <b class="' + text(result) + '">' + text(result) + '</b></p>'
    body += '<div class="card">批次：' + text(row['batch_id']) + '<br>运行：' + text(run_id)
    body += '<br>质检账号：' + text(run_account(row) or 'None')
    body += '<br>创建（北京时间）：' + text(local_time(row['created_at'])) + '<br>结束（北京时间）：' + text(local_time(status.get('finished_at'))) + '<br>状态：' + text(row['state']) + '<br>墙钟运行秒数：' + text(status.get('wall_s')) + '<br>数据存储：' + ('本机 SQLite' if local else 'MySQL 集中存储') + '</div>'
    if status.get('local_import', {}).get('evidence_complete') is False or (local and
            row['state'] in ('FINISHED', 'BLOCKED') and not row['sync_complete']):
        body += '<p><b>本次归档时设备日志尚未收齐，报告仅包含已采集的数据。</b></p>'
    if status.get('interruption'):
        evidence = status['interruption']
        explanation = ('任务已结束，设备端停止和清理均未确认。' if cloud_ended(status)
                       else '实际中断时刻未知，结束时间为重连后的确认时间。')
        body += '<p>记录结束（北京时间）：' + text(local_time(evidence.get('detected_at'))) + '，最后记录（北京时间）：' + text(local_time(evidence.get('last_observed_at'))) + '。' + explanation + '离线期间不计入有效时长。</p>'
    for key in ('error', 'connection_error', 'safety_stop', 'attachment_error', 'evidence_error', 'report_error'):
        if status.get(key):
            body += '<p><b>' + text(key) + '：</b>' + text(status[key]) + '</p>'
    body += '<h2>项目判定</h2><table><tr><th>项目</th><th>计划秒数</th><th>有效秒数</th><th>结果</th><th>停止原因 / 范围</th></tr>'
    for key, item in items.items():
        item_result = item.get('result') or 'INCOMPLETE'
        body += '<tr><td>' + text(ITEMS.get(key, key)) + '</td><td>' + text(item.get('planned_s')) + '</td><td>' + text(round(item.get('effective_s', 0), 2)) + '</td><td class="' + text(item_result) + '">' + text(item_result) + '</td><td>' + text(reasons[key]) + '<br>' + text(item_scope(key, item)) + '</td></tr>'
    body += '</table><p><small>CPU/DDR/存储等为合成负载。日志或时长不足不能判通过。</small></p>'
    curves = metric_curves(records)
    gap_limit = cloud_gap_limit(records, snapshot)
    note = '采样与详细日志保存在本机。' if local else '云端保留关键事件和精简指标，详细日志保存在执行任务电脑。'
    body += '<h2>采样曲线</h2><p>' + note + '</p><div class="grid">' + ''.join(chart(key, points, gap_limit) for key, points in curves.items()) + '</div>'
    body += event_timeline(records, reasons)
    for title, value in (('硬件与固件', status.get('hardware')), ('环境记录', snapshot.get('environment')),
                         ('电池阶段与积分', status.get('battery')), ('存储写入账本', status.get('write_ledger')),
                         ('运行配置快照', snapshot), ('中断证据', status.get('interruption')),
                         ('清理结果', {'confirmed': status.get('cleanup_confirmed'), 'errors': status.get('cleanup_errors')})):
        body += '<details class="card"><summary>' + text(title) + '</summary><pre>' + text(evidence_text(value)) + '</pre></details>'
    body += '<p><a href="metrics.csv">指标摘要 CSV</a> · <a href="records.json">事件与指标摘要 JSON</a> · <a href="summary.json">结论 JSON</a></p>'
    body += '<h2>执行日志</h2><p><a href="execution.log">查看执行日志</a>'
    body += ' · <a href="controller.log">连接与部署日志</a></p><ul>'
    for artifact in repository.artifacts(run_id):
        name = artifact['name']
        body += '<li><a href="device/' + quote(name, safe='') + '">' + text(name) + '</a> · ' + text(artifact['size']) + ' 字节</li>'
    body += '</ul>'
    return document('老化报告 ' + row['sn'], body)


# 长时间老化每台可有近万条采样。限制对比组大小，避免曲线查询占用单机报告的锁。
CURVE_PAGE_SIZE = 4
_BATCH_CURVE_LOCK = threading.Lock()


def _batch_curves(repository, rows):
    series = {label: [] for label in CURVE_LABELS}
    for row in rows:
        records = repository.records(row['run_id'], kind='metric')
        origin = records[0]['monotonic'] if records else 0
        gap_limit = cloud_gap_limit(records, json.loads(row['snapshot']))
        for label, points in metric_curves(records).items():
            relative_points = [(x - origin, y) for x, y in points]
            series[label].append((row['sn'], chart_segments(relative_points, gap_limit), None))
    return ('<p>横轴为各设备自首次采样起经过的分钟数，颜色区分设备。缺失采样不连线。</p>'
            + ''.join(comparison_chart(label, lines) for label, lines in series.items()))


def render_batch(repository, batch_id, *, archived_rows=None, curve_page=None):
    rows = archived_rows if archived_rows is not None else report_rows(repository, batch_id=batch_id)
    if not rows:
        raise ValueError('批次不存在')
    # 本地 ZIP 需要内嵌全部曲线，在线大批次只在点击组号后读取对应采样。
    paged = archived_rows is None and len(rows) > CURVE_PAGE_SIZE
    pages = (len(rows) + CURVE_PAGE_SIZE - 1) // CURVE_PAGE_SIZE
    if curve_page is not None and not 1 <= curve_page <= pages:
        raise ValueError('曲线分组不存在')
    if curve_page is not None:
        start = (curve_page - 1) * CURVE_PAGE_SIZE
        group = rows[start:start + CURVE_PAGE_SIZE]
        body = '<h1>批次采样曲线</h1><p>批次：' + text(batch_id) + '</p>'
        body += '<p><a href="report.html">返回全部设备</a> · 第 %s / %s 组' % (curve_page, pages)
        if curve_page > 1:
            body += ' · <a href="curves-%d.html">上一组</a>' % (curve_page - 1)
        if curve_page < pages:
            body += ' · <a href="curves-%d.html">下一组</a>' % (curve_page + 1)
        with _BATCH_CURVE_LOCK:
            body += '</p>' + _batch_curves(repository, group)
        return document('批次采样曲线', body)

    totals = {}
    for row in rows:
        result = row['result'] or 'INCOMPLETE'
        totals[result] = totals.get(result, 0) + 1
    body = '<h1>主控老化批次报告</h1><p>批次：' + text(batch_id) + '</p>'
    body += '<p>共 %s 台 · ' % len(rows) + ' · '.join(
        '%s %s' % (text(result), count) for result, count in totals.items()) + '</p>'
    if paged:
        body += '<p>点击“逐设备报告”查看单机详情，点击组号对比同组设备的采样曲线。</p>'
    body += '<table><tr><th>SN</th><th>IP</th><th>质检账号</th><th>老化柜编号</th><th>状态</th><th>结论</th><th>报告</th></tr>'
    for index, row in enumerate(rows):
        environment = json.loads(row['snapshot']).get('environment') or {}
        result = row['result'] or 'INCOMPLETE'
        relative = '../../run/' + row['run_id'] + '/report.html'
        cabinet = environment.get('cabinet_id', environment.get('chamber_id'))
        body += ('<tr><td>' + text(row['sn']) + '</td><td>' + text(row['ip'])
                 + '</td><td>' + text(run_account(row) or 'None') + '</td><td>' + text(cabinet)
                 + '</td><td>' + text(row['state']) + '</td><td class="' + text(result) + '">'
                 + text(result) + '</td><td><a href="' + text(relative) + '">逐设备报告</a>')
        if paged:
            page = index // CURVE_PAGE_SIZE + 1
            body += ' · <a href="curves-%d.html">曲线第 %d 组</a>' % (page, page)
        body += '</td></tr>'
    body += '</table>'
    if not paged:
        body += '<h2>本批采样曲线汇总</h2>' + _batch_curves(repository, rows)
    return document('批次报告', body)
