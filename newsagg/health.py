"""Persistent fetch diagnostics; successful retries never erase earlier attempts."""
from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from . import db


@contextmanager
def measure(stats: dict):
    """Measure the source worker itself, excluding queue time and post-processing."""
    stats['started_at'] = db.utc_now()
    start = time.monotonic()
    try:
        yield
    finally:
        stats['finished_at'] = db.utc_now()
        stats['elapsed_seconds'] = round(time.monotonic() - start, 3)


def failure(error: Exception, target: str = '', stage: str = '') -> dict:
    response = getattr(error, 'response', None)
    status = getattr(error, 'code', None) or getattr(response, 'status_code', None)
    # Do not persist query strings, proxy credentials or response bodies.
    message = re.sub(r'https?://\S+', '[URL]', str(error))[:400]
    message = re.sub(r'(?i)(api[_-]?key|token|password|authorization)([=: ]+)\S+', r'\1\2[redacted]', message)
    parts = urlsplit(target)
    return dict(stage=stage, target=(parts.hostname or '') + parts.path,
                error_type=type(error).__name__, http_status=status, message=message)


def issue(stats: dict, error: Exception, target: str = '', stage: str = '') -> None:
    stats.setdefault('errors', []).append(failure(error, target, stage))
    stats['complete'] = False


def record(kind: str, source: dict, started_at: str, stats: dict | None = None,
           fetched: int = 0, inserted: int = 0, error: Exception | None = None,
           skipped: str = '') -> None:
    stats = dict(stats or {})
    # Keep the shared round identifier for comparisons with older fetch history.
    stats['run_started_at'] = started_at
    started_at = stats.pop('started_at', started_at)
    finished_at = stats.pop('finished_at', None) or db.utc_now()
    if error:
        issue(stats, error, stage='fetch')
    complete = stats.get('complete', not error)
    if skipped:
        status = 'skipped'
    elif complete:
        status = 'success' if fetched else 'empty'
    else:
        status = 'partial' if fetched or stats.get('raw_count', stats.get('fetched', 0)) else 'error'
    with db.connect() as conn:
        if kind == 'news':
            where, params = db._window_sql()
            count = conn.execute(f'SELECT COUNT(*) FROM articles WHERE source=? AND {where}',
                                 (source['id'], *params)).fetchone()[0]
        else:
            count = conn.execute('SELECT COUNT(*) FROM papers WHERE journal_id=? AND published_at>=?',
                                 (source['id'], db.paper_cutoff())).fetchone()[0]
        conn.execute('''INSERT INTO fetch_runs
            (kind,source_id,source_name,started_at,finished_at,status,fetched_count,inserted_count,
             window_count,raw_count,expected_count,details) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
            (kind,source['id'],source.get('name',source['id']),started_at,finished_at,status,
             None if skipped else fetched, None if skipped else inserted, count,
             stats.get('raw_count', stats.get('fetched')), stats.get('total'),
             json.dumps({**stats, 'skip_reason':skipped}, ensure_ascii=False)))


def latest() -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute('''SELECT r.*,
            (SELECT MAX(s.finished_at) FROM fetch_runs s WHERE s.kind=r.kind AND s.source_id=r.source_id
             AND s.status IN ('success','empty')) AS last_success_at
            FROM fetch_runs r WHERE r.id=(SELECT MAX(n.id) FROM fetch_runs n
                WHERE n.kind=r.kind AND n.source_id=r.source_id) ORDER BY kind,source_id''').fetchall()
    return [{**dict(r), 'details':json.loads(r['details'])} for r in rows]


def history(kind: str, source_id: str, limit: int = 20) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute('''SELECT * FROM fetch_runs WHERE kind=? AND source_id=?
                            ORDER BY id DESC LIMIT ?''', (kind,source_id,limit)).fetchall()
    return [{**dict(r),'details':json.loads(r['details'])} for r in rows]


def overview() -> list[dict]:
    from .fetch import load_sources
    from .journals import load_journals
    rows = {(r['kind'],r['source_id']):r for r in latest()}
    with db.connect() as conn:
        legacy = {r['journal_id']:r['last_success_at'] for r in conn.execute('SELECT * FROM journal_fetch_state')}
    configured = [('news',s) for s in load_sources()]
    try:
        configured += [('journal',s) for s in load_journals()[1]]
    except Exception as error:
        # Match the existing renderer's optional-journal failure isolation.
        print(f'  [来源状态] 无法读取期刊配置，保留已有期刊记录：{error}')
        configured += [('journal', {'id':sid, 'name':row['source_name']})
                       for (kind,sid),row in rows.items() if kind=='journal']
    out = []
    for kind, source in configured:
        row = rows.get((kind,source['id']), dict(kind=kind,source_id=source['id'],source_name=source['name'],
            status='not_run',last_success_at='',finished_at='',fetched_count=None,inserted_count=None,
            window_count=None,raw_count=None,expected_count=None,details={}))
        row['last_success_at'] = row['last_success_at'] or (legacy.get(source['id'],'') if kind=='journal' else '')
        row['history'] = history(kind,source['id'],5)
        out.append(row)
    return out
