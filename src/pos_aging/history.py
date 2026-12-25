"""One SQLite file per logged-in local account. Store deltas, never HTTP payloads."""
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .client import TERMINAL
from .config import ITEMS, selected_items, validate_account


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS pos_aging_batch (
    batch_id TEXT PRIMARY KEY, account TEXT NOT NULL, started_at TEXT, plan TEXT,
    path TEXT, checksum TEXT, uploaded_at TEXT);
CREATE TABLE IF NOT EXISTS pos_aging_run (
    run_id TEXT PRIMARY KEY, batch_id TEXT, device_id TEXT, sn TEXT, ip TEXT,
    result TEXT, ended_at TEXT, summary TEXT, event_seq INTEGER DEFAULT 0, sample_min INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS by_batch ON pos_aging_run(batch_id);
CREATE TABLE IF NOT EXISTS pos_aging_record (
    run_id TEXT, seq INTEGER, kind TEXT, payload TEXT, PRIMARY KEY(run_id,seq));
CREATE TABLE IF NOT EXISTS pos_aging_item_run (
    run_id TEXT, item TEXT, result TEXT, payload TEXT, PRIMARY KEY(run_id,item));
"""


def item_results(plan, summary):
    details = {
        'CPU': dict(threads=plan['threads'], duty_pct=plan['cpu_pct'], cycles=summary.get('cpu'),
                    peak_c=summary.get('peak_c')),
        'DDR': dict(target_pct=plan['ddr_pct'], mib=summary.get('mib'), passes=summary.get('memory')),
        'Wi-Fi': dict(interval_s=30, packets=summary.get('packets')),
        '屏幕': dict(frames=summary.get('frames')),
    }
    for key in selected_items(plan):
        name = ITEMS[key]
        values = details[name]
        result = summary['state']
        if result == 'FAIL' and name not in summary['message']:
            result = 'INCOMPLETE'
        yield name, result, values


class History:
    def __init__(self, root, account):
        self.account = validate_account(account)
        self.root = Path(root) / hashlib.sha256(account.encode()).hexdigest()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.root / 'aging.sqlite3'
        with self.connection() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, plan, stations):
        batch = uuid4().hex
        runs = {}
        with self.connection() as db:
            db.execute('INSERT INTO pos_aging_batch(batch_id,account,started_at,plan) VALUES(?,?,?,?)',
                       (batch, self.account, now(), dump(plan)))
            for host, station in stations.items():
                run = runs[host] = uuid4().hex
                data = dict(model=station.data['model'], sn=station.sn, run=run, state='RUNNING',
                            items=selected_items(plan),
                            message='等待设备确认', elapsed=0, seconds=plan['seconds'])
                db.execute('''INSERT INTO pos_aging_run(run_id,batch_id,device_id,sn,ip,result,summary)
                              VALUES(?,?,?,?,?,?,?)''',
                           (run, batch, station.data['id'], station.sn, host, 'RUNNING', dump(data)))
                self._append(db, run, 'start', {'at': now()})
        return runs

    @staticmethod
    def _append(db, run, kind, payload):
        db.execute('''INSERT INTO pos_aging_record SELECT ?,COALESCE(MAX(seq),0)+1,?,?
                      FROM pos_aging_record WHERE run_id=?''', (run, kind, dump(payload), run))

    def active(self, device_id):
        with self.connection() as db:
            row = db.execute('''SELECT r.*,b.plan FROM pos_aging_run r JOIN pos_aging_batch b USING(batch_id)
                                WHERE b.account=? AND r.device_id=? AND r.result='RUNNING'
                                ORDER BY b.started_at DESC LIMIT 1''', (self.account, device_id)).fetchone()
            return dict(row) if row else None

    def record(self, data, link_event=None):
        run = data['run']
        with self.connection() as db:
            row = db.execute('''SELECT r.*,b.plan FROM pos_aging_run r JOIN pos_aging_batch b USING(batch_id)
                                WHERE b.account=? AND r.run_id=?''', (self.account, run)).fetchone()
            if not row or row['result'] in TERMINAL:
                return None
            if (data.get('id') != row['device_id'] or data.get('sn') != row['sn']
                    or data.get('account', self.account) != self.account):
                raise ValueError('运行与设备或账号不匹配')
            if link_event:
                self._append(db, run, 'link', dict(link_event, at=now()))
            seq = row['event_seq']
            for event in data.get('events', []):
                if event['seq'] > seq:
                    self._append(db, run, event['kind'], event)
                    seq = event['seq']
            summary = {k: v for k, v in data.items() if k not in ('nonce', 'events', 'account', 'error')}
            minute = data.get('elapsed', 0) // 60
            ended = data['state'] in TERMINAL
            if ended or minute >= row['sample_min'] + 5:
                self._append(db, run, 'end' if ended else 'metric', summary)
            else:
                minute = row['sample_min']
            db.execute('''UPDATE pos_aging_run SET result=?,summary=?,event_seq=?,sample_min=?,ended_at=?
                          WHERE run_id=?''', (data['state'], dump(summary), seq, minute, now() if ended else None, run))
            if ended:
                for item, result, values in item_results(json.loads(row['plan']), summary):
                    db.execute('INSERT INTO pos_aging_item_run VALUES(?,?,?,?)', (run, item, result, dump(values)))
                if not db.execute("SELECT 1 FROM pos_aging_run WHERE batch_id=? AND result='RUNNING'",
                                  (row['batch_id'],)).fetchone():
                    return row['batch_id']

    def batches(self):
        with self.connection() as db:
            return [dict(r) for r in db.execute('''SELECT b.*, COUNT(*) total, SUM(r.result!='RUNNING') ended,
                  SUM(r.result='PASS') passed FROM pos_aging_batch b JOIN pos_aging_run r USING(batch_id)
                  WHERE b.account=? GROUP BY b.batch_id ORDER BY b.started_at DESC,b.rowid DESC''', (self.account,))]

    def detail(self, batch):
        with self.connection() as db:
            row = db.execute('SELECT * FROM pos_aging_batch WHERE batch_id=? AND account=?',
                             (batch, self.account)).fetchone()
            if not row:
                raise ValueError('批次不存在或不属于当前账号')
            runs = []
            for r in db.execute('SELECT * FROM pos_aging_run WHERE batch_id=? ORDER BY run_id', (batch,)):
                run = dict(r)
                run['summary'] = json.loads(run['summary'])
                run['records'] = [dict(seq=e['seq'], kind=e['kind'], data=json.loads(e['payload']))
                                  for e in db.execute('SELECT * FROM pos_aging_record WHERE run_id=? ORDER BY seq',
                                                      (run['run_id'],))]
                run['items'] = [dict(item=i['item'], result=i['result'], data=json.loads(i['payload']))
                                for i in db.execute('SELECT * FROM pos_aging_item_run WHERE run_id=? ORDER BY item',
                                                    (run['run_id'],))]
                runs.append(run)
            return dict(batch_id=batch, account=self.account, started_at=row['started_at'],
                        plan=json.loads(row['plan']), runs=runs)

    def register(self, batch, path, digest):
        with self.connection() as db:
            if db.execute('''UPDATE pos_aging_batch SET path=?,checksum=?
                            WHERE batch_id=? AND account=? AND uploaded_at IS NULL''',
                          (str(path), digest, batch, self.account)).rowcount != 1:
                raise ValueError('批次已上传或不可访问')

    def mark_uploaded(self, batch, digest):
        with self.connection() as db:
            if db.execute('''UPDATE pos_aging_batch SET uploaded_at=?
                          WHERE batch_id=? AND account=? AND checksum=?''',
                          (now(), batch, self.account, digest)).rowcount != 1:
                raise ValueError('归档已变更，请核对批次')
