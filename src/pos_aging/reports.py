"""Offline reports and explicit, transactionally idempotent report synchronization."""
from copy import deepcopy
import hashlib
from html import escape
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from .client import TERMINAL
from .config import ITEMS, selected_items
from .database import transact
from .history import dump


def checksum(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


def table(headers, rows):
    def cells(tag, values):
        return '<tr>' + ''.join(f'<{tag}>{escape(str(v))}</{tag}>' for v in values) + '</tr>'
    return '<table cellpadding="6">' + cells('th', headers) + ''.join(cells('td', row) for row in rows) + '</table>'


def render(report):
    plan = report['plan']
    keys = selected_items(plan)
    item_names = '、'.join(ITEMS[key] for key in keys)
    runs = report['runs']
    passed = sum(r['result'] == 'PASS' for r in runs)
    temp = f"{plan['temp_c']} ℃" if plan['temp_c'] else '系统热保护'
    settings = {'老化项目': item_names, '时长': f"{plan['seconds']//60} 分钟"}
    if 'cpu' in keys:
        settings['CPU 加压'] = f"{plan['threads']} 线程 × {plan['cpu_pct']}%"
    if 'ddr' in keys:
        settings['DDR 上限'] = f"{plan['ddr_pct']}%"
        settings['系统保留'] = f"{plan['reserve_mib']} MiB"
    settings.update({'温度保护': temp, '采样': '30 秒', '复测上限': plan['retries']})
    parts = ['''<!doctype html><html lang="zh"><meta charset="utf-8"><title>POS 整机老化报告</title>
        <style>body{font:15px sans-serif;color:#203655;margin:24px}h2,h3{color:#1767c4}
        table{width:100%;border-collapse:collapse}td,th{border:1px solid #c9d5e3;text-align:left}
        th{background:#e5eef8}tr:nth-child(even){background:#f4f7fb}</style><body>''',
        '<h2>POS 整机老化报告</h2>',
        f"<p>账号 {escape(report['account'])}　批次 {escape(report['batch_id'])}　"
        f"开始 {report['started_at']} UTC　通过 {passed} / {len(runs)}</p>",
        table(settings, [settings.values()]),
        table(['机身 SN', 'IP', '型号', '结果', '耗时', '说明'], [
            [r['sn'] or '无历史 SN', r['ip'], r['summary']['model'], r['result'],
             f"{r['summary']['elapsed']} 秒", r['summary']['message']] for r in runs])]
    names = dict(start='开始', end='结束', metric='采样', retry='异常待复测', recovered='复测恢复',
                 failed='复测未通过', link='通信')
    for r in runs:
        s = r['summary']
        parts.append(f"<h3>{escape(r['sn'] or r['ip'])} · {r['result']}</h3>")
        parts.append(f"<p>任务 {r['run_id']}　结束 {r['ended_at'] or '未结束'} UTC</p>")
        items = {i['item']: i['result'] for i in r['items']}
        peak = f"{s['peak_c']} ℃" if s.get('peak_c', -1) >= 0 else '不可读'
        measurements = {
            'cpu': f"峰值温度 {peak}",
            'ddr': f"实际分配 {s['mib']} MiB" if 'mib' in s else '未回传',
            'wifi': f"{s.get('packets', 0)} 个有效数据块，每块 64 KiB",
            'screen': f"{s.get('frames', 0)} 次绘制",
        }
        parts.append(table(['项目', '结论', '实测'], [
            [ITEMS[key], items.get(ITEMS[key], '—'), measurements[key]] for key in keys]))
        events = []
        for event in r['records']:
            value = event['data']
            kind = event['kind']
            if kind in ('retry', 'recovered', 'failed'):
                text = f"{value['item']} 第 {value['attempt']} 次"
                if value['item'] not in ('CPU', 'DDR'):
                    text += f"，计数 {value['previous']} → {value['value']}"
            elif kind == 'link':
                text = value['message']
            elif kind == 'metric':
                readings = {
                    'cpu': f"CPU 温度 {value['temp_c']} ℃" if value.get('temp_c', -1) >= 0 else 'CPU 温度不可读',
                    'ddr': f"DDR 分配 {value['mib']} MiB" if 'mib' in value else 'DDR 未回传',
                    'wifi': f"Wi-Fi {value.get('packets', 0)} 块",
                    'screen': f"屏幕 {value.get('frames', 0)} 次",
                }
                text = '，'.join(readings[key] for key in keys)
            else:
                text = value.get('message', '任务已登记')
            events.append([value.get('at') or f"+{value.get('elapsed', 0)} 秒", names.get(kind, kind), text])
        parts.append(table(['时间', '事件', '记录'], events))
    return ''.join(parts) + '</body></html>'


def export_report(detail):
    """Keep internal load counters out of the user-facing ZIP, including its JSON."""
    report = deepcopy(detail)
    for run in report['runs']:
        run['summary'].pop('cpu', None)
        run['summary'].pop('memory', None)
        for item in run['items']:
            item['data'].pop('cycles', None)
            item['data'].pop('passes', None)
        for event in run['records']:
            data = event['data']
            if event['kind'] in ('metric', 'end'):
                data.pop('cpu', None)
                data.pop('memory', None)
            elif data.get('item') in ('CPU', 'DDR'):
                data.pop('previous', None)
                data.pop('value', None)
    return report


def archive(store, batch):
    report = export_report(store.detail(batch))
    if not report['runs'] or any(r['result'] not in TERMINAL for r in report['runs']):
        raise ValueError('请等待整批设备结束')
    folder = store.root / 'packages'
    folder.mkdir(exist_ok=True)
    path = folder / f'pos-aging-{store.account}-{batch}.zip'
    with NamedTemporaryFile(dir=folder, delete=False) as tmp:
        pending = Path(tmp.name)
    try:
        html = render(report)
        # Stable ZIP metadata makes a retry safe after a lost commit acknowledgement.
        with ZipFile(pending, 'w') as package:
            for name, content in [('batch.json', dump(report)), ('report.html', html)]:
                package.writestr(ZipInfo(name), content, compress_type=ZIP_DEFLATED)
        with pending.open('rb') as stream:
            digest = checksum(stream)
        os.replace(pending, path)
        path.with_suffix('.html').write_text(html, encoding='utf-8')
        store.register(batch, path, digest)
        return path
    finally:
        pending.unlink(missing_ok=True)


def import_batch(db, report, digest):
    batch, owner = report['batch_id'], report['account']
    db.execute('SELECT owner_account,archive_hash FROM pos_aging_batch WHERE batch_id=%s FOR UPDATE', (batch,))
    previous = db.fetchone()
    if previous:
        if previous['owner_account'] != owner or previous['archive_hash'] != digest:
            raise ValueError('云端同批次的账号或归档摘要不一致')
        return
    db.execute('''INSERT INTO pos_aging_batch(batch_id,owner_account,started_at,plan_data,archive_hash)
               VALUES(%s,%s,%s,%s,%s)''', (batch, owner, report['started_at'], dump(report['plan']), digest))
    for run in report['runs']:
        uid = run['run_id']
        db.execute('''INSERT INTO pos_aging_run(run_id,batch_id,device_sn,device_id,device_ip,
                   run_result,ended_at,summary_data) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''',
                   (uid, batch, run['sn'], run['device_id'], run['ip'], run['result'],
                    run['ended_at'], dump(run['summary'])))
        db.executemany('''INSERT INTO pos_aging_record(run_id,record_seq,record_kind,record_data)
                       VALUES(%s,%s,%s,%s)''', [(uid, e['seq'], e['kind'], dump(e['data'])) for e in run['records']])
        db.executemany('''INSERT INTO pos_aging_item_run(run_id,item_code,item_result,item_data)
                       VALUES(%s,%s,%s,%s)''', [(uid, i['item'], i['result'], dump(i['data'])) for i in run['items']])


def upload(store, batch):
    row = next((r for r in store.batches() if r['batch_id'] == batch), None)
    if not row or not row['path'] or row['uploaded_at'] or row['ended'] != row['total']:
        raise ValueError('请选择当前账号已归档且未上传的批次')
    with Path(row['path']).open('rb') as stream:
        if checksum(stream) != row['checksum']:
            raise ValueError('压缩包校验失败，请重新生成')
        with ZipFile(stream) as package:
            report = json.loads(package.read('batch.json'))
    # Older archives contain the full internal record.
    detail = store.detail(batch)
    if report != detail and report != export_report(detail):
        raise ValueError('归档与当前账号或批次不一致')
    transact(import_batch, detail, row['checksum'])
    store.mark_uploaded(batch, row['checksum'])
