"""Count actual outbound attempts, including schema fallbacks and retries.

No text, headers, keys or returned content are recorded. The local counts do not
describe other applications sharing the Google project or its billing status.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from dateutil.tz import gettz

from . import db

PACIFIC = gettz('America/Los_Angeles')


class BudgetReached(RuntimeError):
    """Abort this provider locally, without retrying or contacting the API."""
    status_code = 429
    attempted = False  # A previous outbound attempt in the same complete() failed.


def quota_day(provider: str, stamp: float) -> str:
    if provider == 'gemini' and PACIFIC is None:
        raise RuntimeError('无法读取太平洋时区，已暂停 Gemini 请求。')
    zone = PACIFIC if provider == 'gemini' else timezone.utc
    return datetime.fromtimestamp(stamp, zone).date().isoformat()


def until_reset() -> float:
    now = datetime.fromtimestamp(time.time(), PACIFIC)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.timestamp() - now.timestamp()


def limit(name: str) -> int | None:
    value = os.getenv(name, '').strip()
    if not value:
        return None
    if not value.isdecimal():
        raise ValueError(f'{name} 应为非负整数，留空为不设本地上限。')
    return int(value)


_remaining = ContextVar("briefme_remaining", default=None)
_gemini_only = ContextVar("briefme_gemini_only", default=False)


def gemini_only() -> bool:
    return _gemini_only.get()


@contextmanager
def run_budget(maximum: int | None, *, gemini_only: bool = False):
    token = _remaining.set(maximum)
    policy = _gemini_only.set(gemini_only)
    try:
        yield
    finally:
        _gemini_only.reset(policy)
        _remaining.reset(token)


def _run_remaining() -> int | None:
    remaining = _remaining.get()
    if remaining is not None and remaining <= 0:
        raise BudgetReached('已达到本轮模型请求上限，未继续调用。')
    return remaining


def _check_daily_cap(conn, day: str, daily: int) -> None:
    used = conn.execute("SELECT count(*) FROM ai_requests WHERE provider='gemini' AND quota_day=?",
                        (day,)).fetchone()[0]
    if used >= daily:
        raise BudgetReached(f'Gemini 本地日上限 {used}/{daily}，太平洋时间零点重置。')


def check_retry_budget(provider: str) -> None:
    """Skip a pointless wait. The next reserve still checks caps atomically."""
    _run_remaining()
    if provider == 'gemini' and (daily := limit('BRIEFME_GEMINI_RPD')) is not None:
        with db.connect() as conn:
            _check_daily_cap(conn, quota_day(provider, time.time()), daily)


def reserve(provider: str, model: str, role: str) -> int:
    """Reserve before sending. A short transaction also covers overlapping runs."""
    remaining = _run_remaining()
    daily = limit('BRIEFME_GEMINI_RPD') if provider == 'gemini' else None
    rpm = limit('BRIEFME_GEMINI_RPM') if provider == 'gemini' else None
    while True:
        with db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            now = time.time()
            day = quota_day(provider, now)
            if provider == "gemini" and conn.execute(
                    """SELECT 1 FROM ai_requests WHERE provider=? AND quota_day=?
                       AND model=? AND status='daily_limit' LIMIT 1""", (provider, day, model)).fetchone():
                raise BudgetReached("Gemini 已返回本模型的日限额错误，太平洋时间零点后再试。")
            if daily is not None:
                _check_daily_cap(conn, day, daily)
            if rpm == 0:
                raise BudgetReached('BRIEFME_GEMINI_RPM=0，暂停调用。')
            if rpm:
                recent = conn.execute('''SELECT started FROM ai_requests WHERE provider=?
                    AND started>? ORDER BY started DESC LIMIT 1 OFFSET ?''',
                    (provider, now-60, rpm-1)).fetchone()
            if not rpm or not recent:
                if remaining is not None:
                    _remaining.set(remaining - 1)
                return conn.execute('''INSERT INTO ai_requests
                    (started,quota_day,provider,model,role) VALUES(?,?,?,?,?)''',
                    (now, day, provider, model, role)).lastrowid
            wait = recent[0] + 60.1 - now
        print(f'  [Gemini] 本地每分钟上限 {rpm}，等待 {wait:.1f}s')
        time.sleep(wait)


def finish(attempt: int, status: str, usage=None, total=None) -> None:
    """Never discard a valid provider response because of an accounting error."""
    try:
        prompt = getattr(usage, 'prompt_tokens', getattr(usage, 'input_tokens', None))
        output = getattr(usage, 'completion_tokens', getattr(usage, 'output_tokens', None))
        with db.connect() as conn:
            conn.execute('''UPDATE ai_requests SET status=?, duration=?-started,
                        input_tokens=?,output_tokens=?,tokens=? WHERE id=?''',
                         (status, time.time(), prompt, output, total, attempt))
    except sqlite3.Error as exc:
        print(f'  [用量统计] {type(exc).__name__}，已保留请求计数。')


def record_run(started: float, mode: str) -> None:
    with db.connect() as conn:
        conn.execute('INSERT OR REPLACE INTO brief_runs VALUES (?,?,?)',
                     (started, mode, round(time.time()-started, 1)))


def stats() -> dict:
    """Read the last seven days plus recent runs, with provider-specific quota days."""
    day = quota_day('gemini', time.time())
    since = (datetime.fromisoformat(day) - timedelta(days=6)).date().isoformat()
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute('''SELECT quota_day,provider,model,role,
            COUNT(*) AS requests, SUM(status='ok') AS successes, SUM(tokens) AS tokens,
            SUM(input_tokens) AS inputs, SUM(output_tokens) AS outputs, SUM(duration) AS seconds
            FROM ai_requests WHERE quota_day >= ? GROUP BY quota_day,provider,model,role
            ORDER BY quota_day DESC, requests DESC''', (since,))]
        runs = [dict(r) for r in conn.execute('''SELECT started, mode, elapsed FROM brief_runs
                                              ORDER BY started DESC LIMIT 10''')]
    used = sum(r['requests'] for r in rows if r['quota_day']==day and r['provider']=='gemini')
    for run in runs:
        run['started'] = datetime.fromtimestamp(run['started'], timezone.utc).isoformat()
    return dict(day=day, used=used, cap=limit('BRIEFME_GEMINI_RPD'), rpm=limit('BRIEFME_GEMINI_RPM'),
                rows=rows, runs=runs, costs=estimate_cost(rows))


def estimate_cost(rows: list[dict]) -> list[dict]:
    """Opt-in rates, USD per million text tokens. Never infer the account tier."""
    totals = {}
    for row in rows:
        provider = row["provider"]
        key = (provider, row["model"])
        if key not in totals:
            totals[key] = [0, 0, 0]
        if row["inputs"] is not None and row["outputs"] is not None:
            totals[key][0] += row["inputs"]
            totals[key][1] += max(row["outputs"], (row["tokens"] or 0) - row["inputs"])
            totals[key][2] += 1
    result = []
    import math
    for (provider, model), (inputs, outputs, reported) in totals.items():
        price = os.getenv(f"BRIEFME_{provider.upper()}_USD_PER_MILLION", "")
        try:
            a, b = (float(n) for n in price.split(","))
        except ValueError:
            continue
        if min(a, b) >= 0 and math.isfinite(a + b) and reported:
            result.append(dict(model=model, usd=(inputs*a+outputs*b)/1_000_000))
    return result
