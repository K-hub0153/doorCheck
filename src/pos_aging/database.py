"""Transactional upload of one POS batch. Offline operation never connects."""
from contextlib import suppress
import time

import pymysql

from .config import database_settings


def transact(operation, *args):
    settings = database_settings()
    for attempt in range(3):
        try:
            with pymysql.connect(**settings, charset='utf8mb4', autocommit=False,
                                 cursorclass=pymysql.cursors.DictCursor) as connection:
                try:
                    with connection.cursor() as cursor:
                        operation(cursor, *args)
                    connection.commit()
                    return
                except Exception:
                    if connection.open:
                        with suppress(pymysql.MySQLError, OSError):
                            connection.rollback()
                    raise
        except pymysql.MySQLError as exc:
            code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
            # A lost commit acknowledgement is safe to retry by batch ID and archive hash.
            if code in (0, 1205, 1213, 2002, 2003, 2005, 2006, 2013, 2055) and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            if code == 1146:
                message = '请检查 POS 整机老化的四张数据表是否已创建'
            elif code in (1044, 1045, 1142):
                message = '请检查 POS 老化数据库账号和权限'
            elif code in (2002, 2003, 2005, 2006, 2013, 2055):
                message = '请检查网络及 POS 老化数据库连接配置'
            else:
                message = 'POS 报告同步失败'
            raise RuntimeError(f'{message}（MySQL 错误码 {code}）') from exc
