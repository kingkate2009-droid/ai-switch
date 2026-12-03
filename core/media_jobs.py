"""Runtime-only, seven-day media creation receipts shared by local workers."""
from contextlib import contextmanager, closing
import json
import sqlite3
import time
import uuid

from core import data

MAX_RESULT = 4 * 1024 * 1024


class ReceiptsFull(Exception):
    pass


@contextmanager
def connection():
    data._ensure_sqlite()
    with closing(data._sqlite_connection()) as db, db:
        db.row_factory = sqlite3.Row
        yield db


def claim(owner, token, fingerprint):
    now = int(time.time())
    with connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM media_jobs WHERE expires <= ?', (now,))
        old = db.execute('SELECT * FROM media_jobs WHERE claim=?', (token,)).fetchone()
        if old:
            return dict(old), False
        # Reserve one result-sized slot for each in-flight call; never evict an
        # unexpired receipt to make space, since that could replay a paid call.
        n, used = db.execute('SELECT count(*), coalesce(sum(case when state=\'pending\' then ? else length(result) end),0) FROM media_jobs', (MAX_RESULT,)).fetchone()
        if n >= 10000 or used + MAX_RESULT > 256 * 1024 * 1024:
            raise ReceiptsFull()
        job = uuid.uuid4().hex
        db.execute('INSERT INTO media_jobs(id,owner,claim,fingerprint,expires,state) VALUES(?,?,?,?,?,?)',
                   (job,owner,token,fingerprint,now + 7*86400,'pending'))
        return {'id':job}, True


def finish(job, state, status, mime, result, binding):
    with connection() as db:
        db.execute('UPDATE media_jobs SET state=?,status=?,mime=?,result=?,binding=? WHERE id=? AND state=?',
                   (state,status,mime,result,json.dumps(binding),job,'pending'))


def lookup(job, owner):
    with connection() as db:
        row = db.execute('SELECT binding FROM media_jobs WHERE id=? AND owner=? AND expires>? AND state=?',
                         (job,owner,time.time(),'done')).fetchone()
        return json.loads(row[0]) if row else None
