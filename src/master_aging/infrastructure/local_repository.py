"""本机账号独立 SQLite 库。运行、采样和日志游标沿用线上仓储的事务语义。"""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import sqlite3
import threading

from .accounts import run_account, validate_account
from .local_logs import LocalLogs, log_root
from .repository import Repository, StorageUnavailable
from ..domain.connection import uses_vsm


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS master_aging_batch (
    batch_id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
    revision INTEGER DEFAULT 0, path TEXT, checksum TEXT, uploaded_at TEXT
);
CREATE TABLE IF NOT EXISTS master_aging_device (sn TEXT PRIMARY KEY, run_id TEXT);
CREATE TABLE IF NOT EXISTS master_aging_run (
    run_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, sn TEXT NOT NULL, ip TEXT NOT NULL,
    created_at TEXT NOT NULL, state TEXT NOT NULL, result TEXT, snapshot TEXT NOT NULL,
    run_status TEXT NOT NULL, manifest TEXT, record_offset INTEGER DEFAULT 0,
    sync_complete INTEGER DEFAULT 0, controller_id TEXT, lease_until TEXT
);
CREATE INDEX IF NOT EXISTS by_batch ON master_aging_run(batch_id);
CREATE INDEX IF NOT EXISTS by_device ON master_aging_run(sn, sync_complete);
CREATE TABLE IF NOT EXISTS master_aging_record (
    run_id TEXT, seq INTEGER, kind TEXT, payload TEXT, PRIMARY KEY(run_id,seq)
);
CREATE TABLE IF NOT EXISTS master_aging_item_run (
    run_id TEXT, item TEXT, result TEXT, payload TEXT, PRIMARY KEY(run_id,item)
);
CREATE TABLE IF NOT EXISTS master_aging_ledger (
    run_id TEXT, target TEXT, payload TEXT, PRIMARY KEY(run_id,target)
);
CREATE TABLE IF NOT EXISTS master_aging_ctrl_log (
    id INTEGER PRIMARY KEY, run_id TEXT, created_at TEXT, message TEXT
);
CREATE INDEX IF NOT EXISTS by_run ON master_aging_ctrl_log(run_id,id);
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT);
CREATE TRIGGER IF NOT EXISTS invalidate_package
AFTER UPDATE OF run_status,record_offset,sync_complete,manifest,snapshot ON master_aging_run
BEGIN
    UPDATE master_aging_batch SET revision=revision+1, path=NULL, checksum=NULL, uploaded_at=NULL
    WHERE batch_id=NEW.batch_id;
END;
"""


class _Cursor(sqlite3.Cursor):
    # BEGIN IMMEDIATE 在读取旧游标前已获取写锁。只转换固定 SQL，不拼接业务参数。
    def execute(self, sql, parameters=()):
        return super().execute(sql.replace('%s', '?').removesuffix(' FOR UPDATE'), parameters)

    def executemany(self, sql, parameters):
        return super().executemany(sql.replace('%s', '?'), parameters)


class LocalRepository(Repository):
    insert_device = 'INSERT OR IGNORE INTO master_aging_device (sn) VALUES (%s)'
    upsert_item = 'INSERT OR REPLACE INTO master_aging_item_run VALUES (%s,%s,%s,%s)'
    upsert_ledger = 'INSERT OR REPLACE INTO master_aging_ledger VALUES (%s,%s,%s)'
    lease = "datetime('now','+5 minutes')"

    def __init__(self, account, root=None):
        if not validate_account(account):
            raise ValueError('本地老化需要登录')
        self.local_account = account
        # 同一台电脑上大小写不敏感的文件系统也要区分不同账号。
        self.root = (Path(root) if root else log_root() / 'local') / sha256(account.encode()).hexdigest()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.local_logs = LocalLogs(self.root / 'runs')
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.root / 'aging.sqlite3', timeout=30, check_same_thread=False)
        self._db.row_factory = lambda cursor, row: dict(zip((col[0] for col in cursor.description), row))
        self._db.create_function('GREATEST', 2, max)
        self._db.create_function('UTC_TIMESTAMP', 0, self._utc_timestamp)
        self._db.executescript(SCHEMA)

    @staticmethod
    def _utc_timestamp():
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    @property
    def description(self):
        return str(self.root)

    @contextmanager
    def connection(self):
        with self._lock:
            try:
                with self._db:
                    cursor = self._db.cursor(factory=_Cursor)
                    cursor.execute('BEGIN IMMEDIATE')
                    yield cursor
            except sqlite3.Error as exc:
                raise StorageUnavailable('本地数据库读写失败：' + str(exc)) from exc

    def close(self):
        with self._lock:
            self._db.close()

    def create_batch(self, batch_id, entries):
        for _, device, plan in entries:
            if run_account({'snapshot': plan}) != self.local_account or uses_vsm(device):
                raise ValueError('本地老化仅支持当前账号的局域网设备')
        super().create_batch(batch_id, entries)

    def _connection_rows(self, db, rows):
        restored = super()._connection_rows(db, rows)
        if any(run_account(row) != self.local_account or uses_vsm(row) for row in restored):
            raise ValueError('本地运行归属或连接方式不正确')
        return restored

    def artifacts(self, run_id):
        directory = self.local_logs.directory(run_id, create=False) / 'device'
        return [{'name': p.name, 'size': p.stat().st_size} for p in sorted(directory.glob('*'))
                if p.is_file() and not p.is_symlink() and not p.name.endswith('.tmp')]

    def artifact(self, run_id, name):
        if name not in {item['name'] for item in self.artifacts(run_id)}:
            raise ValueError('附件不存在')
        return (self.local_logs.directory(run_id, create=False) / 'device' / name).read_bytes()

    @property
    def package_dir(self):
        with self.connection() as db:
            row = db.execute("SELECT value FROM settings WHERE name='package_dir'").fetchone()
        return Path(row['value']) if row else self.root / 'packages'

    def set_package_dir(self, path):
        path = Path(path).resolve()
        if path.is_relative_to(self.local_logs.root.resolve()):
            raise ValueError('压缩包目录不能放在运行日志内')
        path.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES ('package_dir',?)", (str(path),))

    def batches(self):
        with self.connection() as db:
            return db.execute("""SELECT b.*, COUNT(*) AS total, SUM(r.sync_complete) AS synced,
                SUM(r.state IN ('FINISHED','BLOCKED')) AS ended
                FROM master_aging_batch b JOIN master_aging_run r ON r.batch_id=b.batch_id
                GROUP BY b.batch_id ORDER BY b.created_at DESC""").fetchall()
