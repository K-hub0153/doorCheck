"""本地老化批次归档与显式上传。只使用本机仓储登记的压缩包。"""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import zipfile

from ..domain.models import utc_now
from ..infrastructure.accounts import AccountRepository, run_account
from ..infrastructure.report import render_batch, render_metrics, render_report, render_execution_log
from ..infrastructure.repository import Repository, StorageUnavailable


def upload_step(stage, progress, operation, *args):
    """只在手动上传过程中重试可重复提交的单个事务。"""
    for attempt in range(3):
        if progress:
            progress(stage)
        try:
            return operation(*args)
        except StorageUnavailable as exc:
            if exc.mysql_code not in (0, 1205, 1213, 2002, 2003, 2005, 2006, 2013, 2055) or attempt == 2:
                raise StorageUnavailable('%s失败 · %s' % (stage, exc), mysql_code=exc.mysql_code) from exc
            if progress:
                progress('%s · 错误码 %s，正在重试 %s/2' % (stage, exc.mysql_code, attempt + 1))
            time.sleep(2 ** attempt)


def checksum(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


def dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


class Packages:
    def __init__(self, repository):
        self.store = repository
        self.view = AccountRepository(repository, repository.local_account)

    def _batch(self, batch_id):
        batch = next((b for b in self.store.batches() if b['batch_id'] == batch_id), None)
        if not batch or batch['ended'] != batch['total']:
            raise ValueError('批次不存在或尚未全部结束')
        return batch

    def build(self, batch_id, progress=None):
        batch = self._batch(batch_id)
        rows = self.view.runs(batch_id=batch_id)
        if len(rows) != batch['total']:
            raise ValueError('批次归属不一致')
        directory = self.store.package_dir
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / ('aging-%s-%s-r%s.zip' % (self.view.account, batch_id, batch['revision']))
        with tempfile.NamedTemporaryFile(dir=directory, suffix='.part', delete=False) as temp:
            pending = Path(temp.name)
        try:
            with zipfile.ZipFile(pending, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
                archive.writestr('batch.json', dump({
                    'version': 1, 'account': self.view.account, 'batch_id': batch_id,
                    'revision': batch['revision'], 'runs': [r['run_id'] for r in rows]}))
                for index, row in enumerate(rows, 1):
                    self._write_run(archive, row)
                    if progress:
                        progress('生成报告 %s / %s' % (index, len(rows)))
                archive.writestr('batch/%s/report.html' % batch_id,
                                 render_batch(self.view, batch_id, archived_rows=rows))
            with pending.open('rb') as stream:
                digest = checksum(stream)
            with self.store.connection() as db:
                db.execute('''UPDATE master_aging_batch SET path=?,checksum=?,uploaded_at=NULL
                              WHERE batch_id=? AND revision=?''',
                           (str(target), digest, batch_id, batch['revision']))
                if db.rowcount != 1:
                    raise ValueError('打包期间批次已更新，请重新生成')
                os.replace(pending, target)
            return target
        finally:
            pending.unlink(missing_ok=True)

    def _write_run(self, archive, row):
        run_id = row['run_id']
        folder = self.store.local_logs.directory(run_id, create=False)
        prefix = 'run/' + run_id + '/'
        records = self.view.records(run_id)
        logs = self.view.controller_logs(run_id)
        archive.writestr(prefix + 'run.json', dump(row))
        archive.writestr(prefix + 'controller.json', dump(logs))
        archive.writestr(prefix + 'summary.json', row['status'])
        archive.writestr(prefix + 'records.json', dump(records))
        archive.writestr(prefix + 'metrics.csv', render_metrics(records))
        archive.writestr(prefix + 'report.html', render_report(
            self.view, run_id, archived_row=row, records=records))
        for name, fallback in (('execution.log', lambda: render_execution_log(row, records, local=True)),
                               ('controller.log', lambda: ''.join('%s %s\n' % (r['created_at'], r['message']) for r in logs))):
            if not (folder / name).is_file():
                archive.writestr(prefix + name, fallback())
        # 只收录该运行生成的证据，避免将同目录的任意文件或符号链接带到云端。
        names = ['context.json', 'config_snapshot.json', 'manifest.json', 'status.json',
                 'records.jsonl', 'execution.log', 'controller.log', 'cursor.json']
        names.extend('device/' + f['name'] for f in self.store.artifacts(run_id))
        for name in names:
            path = folder / name
            if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(folder.resolve()):
                archive.write(path, prefix + name)

    def upload(self, batch_id, progress=None, cloud_factory=Repository):
        batch = self._batch(batch_id)
        if not batch['path'] or batch['uploaded_at']:
            raise ValueError('请先生成尚未上传的压缩包')
        rows = self.view.runs(batch_id=batch_id)
        with Path(batch['path']).open('rb') as source:
            if checksum(source) != batch['checksum']:
                raise ValueError('压缩包校验失败，请重新生成')
            with zipfile.ZipFile(source) as archive:
                manifest = json.loads(archive.read('batch.json'))
                if manifest != {'version': 1, 'account': self.view.account, 'batch_id': batch_id,
                                'revision': batch['revision'], 'runs': [r['run_id'] for r in rows]}:
                    raise ValueError('压缩包与当前账号或批次不匹配')
                cloud = upload_step('连接云端数据库', progress, cloud_factory)
                for index, row in enumerate(rows, 1):
                    prefix = 'run/' + row['run_id'] + '/'
                    saved = json.loads(archive.read(prefix + 'run.json'))
                    if saved != row or run_account(saved) != self.view.account:
                        raise ValueError('压缩包中的运行已变更，请重新生成')
                    upload_step('导入云端历史 %s / %s' % (index, len(rows)), progress, cloud.import_history,
                                saved, json.loads(archive.read(prefix + 'records.json')),
                                json.loads(archive.read(prefix + 'controller.json')), batch['revision'])
            source.seek(0)
            self._upload_zip(cloud, rows[0]['run_id'], batch, source, progress)
        with self.store.connection() as db:
            db.execute('UPDATE master_aging_batch SET uploaded_at=? WHERE batch_id=? AND checksum=?',
                       (utc_now(), batch_id, batch['checksum']))
            if db.rowcount != 1:
                raise ValueError('上传期间本机数据已更新，请上传新版压缩包')

    @staticmethod
    def _upload_zip(cloud, run_id, batch, source, progress):
        # 复用已有附件表。每片独立提交，失败重试时跳过已提交且校验相同的片。
        size = os.fstat(source.fileno()).st_size
        part_size = 16 * 2**20
        existing = {a['name']: a['sha256'] for a in
                    upload_step('查询已上传分片', progress, cloud.artifacts, run_id)}
        expected = {}
        name = 'batch-r%s.zip' % batch['revision']
        count = (size + part_size - 1) // part_size

        def save_part(filename, data):
            # 每次重试从分片起点读取，避免沿用失败连接消费过的流。
            cloud.save_artifact(run_id, filename, io.BytesIO(data))

        for index, data in enumerate(iter(lambda: source.read(part_size), b''), 1):
            filename = name if size <= part_size else name + '.%05d' % index
            expected[filename] = hashlib.sha256(data).hexdigest()
            if existing.get(filename) != expected[filename]:
                upload_step('上传压缩包分片 %s / %s' % (index, count), progress, save_part, filename, data)
            if progress:
                progress('上传压缩包 %d%%' % (100 * source.tell() / size))
        stored = {a['name']: a['sha256'] for a in
                  upload_step('校验云端压缩包', progress, cloud.artifacts, run_id)}
        if any(stored.get(key) != value for key, value in expected.items()):
            raise ValueError('云端压缩包分片缺失或校验不一致，请重试上传')
