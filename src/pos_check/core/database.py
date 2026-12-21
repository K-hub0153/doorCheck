"""Persist station results before either upload. MES is never drained by the outbox."""
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime

from .flow import Report


class Store:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS tests (
                id TEXT PRIMARY KEY, created TEXT, sn TEXT, station TEXT,
                passed INTEGER, report TEXT, uploaded INTEGER, mes TEXT DEFAULT '', printed_at TEXT)""")
            if 'printed_at' not in {row[1] for row in db.execute('PRAGMA table_info(tests)')}:
                db.execute('ALTER TABLE tests ADD COLUMN printed_at TEXT')
                # Pre-upgrade pending records have no evidence that a label was printed.
                db.execute('UPDATE tests SET uploaded=NULL WHERE uploaded=0')

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def save(self, report):
        with closing(self.connect()) as db, db:
            db.execute('INSERT INTO tests(id,created,sn,station,passed,report,uploaded) VALUES(?,?,?,?,?,?,?)',
                       (report.id, datetime.now().isoformat(' ', 'seconds'), report.sn,
                        report.station, report.passed, json.dumps(asdict(report), ensure_ascii=False),
                        None))

    def mark_printed(self, report):
        """Release only this saved snapshot, once, after a successful production print."""
        if not report.can_print:
            raise ValueError('仅允许为完整通过的功能检测记录登记打印')
        with closing(self.connect()) as db, db:
            updated = db.execute("""UPDATE tests SET printed_at=?, uploaded=0
                WHERE id=? AND sn=? AND station='functional' AND passed=1
                AND printed_at IS NULL AND uploaded IS NULL""",
                (datetime.now().isoformat(' ', 'seconds'), report.id, report.sn))
            if updated.rowcount:
                return True
            if not db.execute('SELECT 1 FROM tests WHERE id=? AND sn=? AND printed_at IS NOT NULL',
                              (report.id, report.sn)).fetchone():
                raise ValueError('未找到本次测试记录')
            return False

    def recent(self):
        with closing(self.connect()) as db:
            return db.execute('SELECT created,sn,station,passed,uploaded,mes,report FROM tests '
                              'ORDER BY rowid DESC LIMIT 100').fetchall()

    def mark_mes(self, report, state):
        with closing(self.connect()) as db, db:
            if state == '提交中':
                updated = db.execute("UPDATE tests SET mes=? WHERE id=? AND passed=1 AND mes=''",
                                     (state, report.id))
                if not updated.rowcount:
                    raise ValueError('此记录已提交或未通过')
            else:
                db.execute('UPDATE tests SET mes=? WHERE id=? AND mes=?', (state, report.id, '提交中'))

    def flush(self, uploader, report_id=None):
        with closing(self.connect()) as db:
            query = """SELECT report FROM tests WHERE uploaded=0 AND printed_at IS NOT NULL
                       AND station='functional' AND passed=1"""
            if report_id:
                rows = db.execute(query + ' AND id=?', (report_id,)).fetchall()
            else:
                rows = db.execute(query + ' ORDER BY rowid LIMIT 100').fetchall()
            if not rows:
                return '没有待上传的产测记录'
            records, ids = [], []
            for (raw,) in rows:
                report = Report(**json.loads(raw))
                ids.append((report.id,))
                for key, item in report.items.items():
                    records.append(dict(item, sn=report.sn, sub_type='POS_' + report.station.upper() + '_' + key))
            ok, message = uploader.upload_test_data(records)
            if ok:
                with db:
                    db.executemany('UPDATE tests SET uploaded=1 WHERE id=?', ids)
                return f'{len(ids)} 份记录已上传'
            return '待补传 · ' + message
