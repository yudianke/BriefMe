"""Optional metadata supplement for Explore. No model, full text or journal writes.

API references:
https://info.arxiv.org/help/api/user-manual.html
https://info.arxiv.org/help/api/tou.html
https://dblp.org/faq/How+to+use+the+dblp+search+API.html
https://api.dblp.org/
"""
from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import yaml

from . import db
from .journals import _retry_after

CONFIG = Path(__file__).resolve().parent.parent / 'config' / 'research.yaml'
ARXIV = 'https://export.arxiv.org/api/query'
DBLP = 'https://api.dblp.org/v1/search/publ/api'
SERIES = {'ICRA': 'icra', 'IROS': 'iros', 'CVPR': 'cvpr', 'NeurIPS': 'nips'}
ATOM = '{http://www.w3.org/2005/Atom}'
DDL = """
CREATE TABLE IF NOT EXISTS research_papers (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, journal_id TEXT NOT NULL,
    journal_name TEXT NOT NULL, discipline TEXT NOT NULL, title TEXT NOT NULL,
    title_zh TEXT NOT NULL DEFAULT '', doi TEXT NOT NULL, url TEXT NOT NULL,
    authors TEXT NOT NULL, abstract TEXT NOT NULL, published_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL, publication_year INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS research_fetch_state (
    source TEXT PRIMARY KEY, next_attempt_at TEXT NOT NULL,
    last_success_at TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT ''
);
"""


def _clean(text) -> str:
    return ' '.join(text.split()) if isinstance(text, str) else ''


def _authors(names) -> str:
    names = [name for name in map(_clean, names) if name]
    return ', '.join(names[:4]) + (' et al.' if len(names) > 4 else '')


def _arxiv(content: bytes, now: datetime, cutoff: datetime, match):
    feed = ET.fromstring(content)
    if feed.tag != ATOM + 'feed':
        raise ValueError('Invalid arXiv feed')
    for entry in feed.findall(ATOM + 'entry'):
        title = _clean(entry.findtext(ATOM + 'title'))
        if title.casefold() == 'error':
            raise ValueError('arXiv query rejected')
        if not match(title):
            continue
        path = urlsplit(_clean(entry.findtext(ATOM + 'id'))).path
        key = re.fullmatch(r'/abs/(\d{4}\.\d{4,5})(?:v\d+)?', path)
        if not key:
            continue
        try:
            stamp = datetime.fromisoformat(entry.findtext(ATOM + 'published', '').replace('Z', '+00:00'))
            if stamp.tzinfo is None or not cutoff <= stamp <= now:
                continue
        except ValueError:
            continue
        yield dict(id='arxiv:' + key[1], source='arxiv', journal_id='arxiv',
                   journal_name='arXiv', discipline='robotics', title=title,
                   doi=_clean(entry.findtext('{http://arxiv.org/schemas/atom}doi')),
                   url='https://arxiv.org/abs/' + key[1],
                   authors=_authors(a.text for a in entry.findall(ATOM + 'author/' + ATOM + 'name')),
                   abstract=_clean(entry.findtext(ATOM + 'summary'))[:1500],
                   published_at=stamp.astimezone(timezone.utc).isoformat(), publication_year=stamp.year)


def _dblp(data: dict, venue: str, now: datetime, match):
    hits = data['result']['hits']
    rows = hits.get('hit', [])
    if not isinstance(rows, list) or (not rows and int(hits.get('@total', -1)) != 0):
        raise ValueError('Invalid DBLP search response')
    for row in rows:
        item = row.get('info') if isinstance(row, dict) else None
        if not isinstance(item, dict):
            continue
        title, key = _clean(item.get('title')), _clean(item.get('key'))
        # Search also matches acronyms in titles. Require the actual DBLP venue key.
        if not re.fullmatch(r'conf/' + SERIES[venue] + r'/[\w.-]+', key) or not match(title):
            continue
        if str(item.get('year')) not in (str(now.year), str(now.year - 1)):
            continue
        year = int(item['year'])
        authors = item.get('authors') or {}
        names = authors.get('author', []) if isinstance(authors, dict) else []
        if not isinstance(names, list):
            names = [names]
        yield dict(id='dblp:' + key, source='dblp', journal_id='dblp_' + venue.lower(),
                   journal_name=f'{venue} {year} · DBLP', title=title,
                   discipline='robotics' if venue in ('ICRA', 'IROS') else 'ai',
                   doi=_clean(item.get('doi')), url='https://dblp.org/rec/' + key,
                   authors=_authors(a.get('text') if isinstance(a, dict) else a for a in names),
                   abstract='', published_at='', publication_year=year)


def _save(rows: list[dict], fetched: str) -> int:
    # Preserve first discovery time. A newer preprint version updates the same row.
    with db.connect() as conn:
        before = conn.execute('SELECT COUNT(*) FROM research_papers').fetchone()[0]
        conn.executemany("""INSERT INTO research_papers
            (id,source,journal_id,journal_name,discipline,title,doi,url,authors,abstract,
             published_at,fetched_at,publication_year)
            VALUES (:id,:source,:journal_id,:journal_name,:discipline,:title,:doi,:url,:authors,
                    :abstract,:published_at,:fetched_at,:publication_year)
            ON CONFLICT(id) DO UPDATE SET title=excluded.title, authors=excluded.authors,
                doi=COALESCE(NULLIF(excluded.doi,''), research_papers.doi),
                abstract=COALESCE(NULLIF(excluded.abstract,''), research_papers.abstract),
                journal_name=excluded.journal_name, published_at=excluded.published_at,
                publication_year=excluded.publication_year""",
            [{**row, 'fetched_at': fetched} for row in rows])
        return conn.execute('SELECT COUNT(*) FROM research_papers').fetchone()[0] - before


def _claim(source: str, now: datetime) -> bool:
    # Reserve before HTTP so repeated invocations cannot bypass the cooldown.
    with db.connect() as conn:
        changed = conn.execute("""INSERT INTO research_fetch_state(source,next_attempt_at)
              VALUES(?,?) ON CONFLICT(source) DO UPDATE SET next_attempt_at=excluded.next_attempt_at
              WHERE research_fetch_state.next_attempt_at<=?""",
              (source, (now + timedelta(hours=1)).isoformat(), now.isoformat()))
        return changed.rowcount == 1


def fetch() -> int:
    """One arXiv request and one per configured DBLP venue, only on explicit invocation."""
    cfg = yaml.safe_load(CONFIG.read_text(encoding='utf-8'))
    terms = [_clean(term) for term in cfg['keywords'] if _clean(term)]
    if not terms:
        return 0
    match = re.compile(r'\b(?:' + '|'.join(re.escape(term) for term in terms) + r')\b', re.I).search
    now = datetime.now(timezone.utc)
    arxiv, dblp = cfg['arxiv'], cfg['dblp']
    cutoff = now - timedelta(days=max(1, int(arxiv['days'])))
    tasks = []
    if arxiv.get('enabled'):
        categories = ' OR '.join('cat:' + cat for cat in arxiv['categories'])
        titles = ' OR '.join(f'ti:"{term}"' for term in terms)
        date_range = f'submittedDate:[{cutoff:%Y%m%d%H%M} TO {now:%Y%m%d%H%M}]'
        tasks.append(('arxiv', ARXIV, dict(search_query=f'({categories}) AND ({titles}) AND {date_range}',
                                           sortBy='submittedDate', sortOrder='descending',
                                           max_results=max(1, min(300, int(arxiv['max_results']))))))
    tokens = '|'.join(sorted({term.split()[-1] for term in terms}))
    for venue in dblp['venues']:
        if venue in SERIES:
            tasks.append((venue, DBLP, dict(q=f'{venue}$ {now.year}|{now.year - 1} {tokens}',
                                            format='json', app='BriefMe_1.0', c=0,
                                            h=max(1, min(500, int(dblp['max_results_per_venue']))))))
    with db.connect() as conn:
        conn.executescript(DDL)

    inserted = 0
    previous_dblp = None
    with httpx.Client(timeout=12.0, follow_redirects=True,
                      headers={'User-Agent': 'BriefMe/1.0 (https://github.com/yudianke/BriefMe)'}) as client:
        for source, endpoint, params in tasks:
            if not _claim(source, now):
                continue
            error, wait, pause = '', 86400, False
            try:
                if endpoint == DBLP and previous_dblp is not None:
                    time.sleep(max(0, previous_dblp + 1.1 - time.monotonic()))
                if endpoint == DBLP:
                    previous_dblp = time.monotonic()
                reply = client.get(endpoint, params=params)
                reply.raise_for_status()
                rows = list(_arxiv(reply.content, now, cutoff, match) if endpoint == ARXIV
                            else _dblp(reply.json(), source, now, match))
                inserted += _save(rows, now.isoformat())
                print(f'  [研究文献] {source}: 本次匹配 {len(rows)} 篇')
            except (httpx.HTTPError, ET.ParseError, ValueError, TypeError, KeyError, AttributeError) as exc:
                error, wait = type(exc).__name__, 3600
                if isinstance(exc, httpx.HTTPStatusError):
                    error = f'HTTP {exc.response.status_code}'
                    wait = max(wait, _retry_after(exc.response.headers.get('retry-after', '')))
                    pause = endpoint == DBLP and exc.response.status_code in (429, 503)
                print(f'  [研究文献] {source}: {error}，保留缓存')
            retry = datetime.now(timezone.utc) + timedelta(seconds=min(wait, 31536000))
            with db.connect() as conn:
                conn.execute("""UPDATE research_fetch_state SET next_attempt_at=?,last_error=?,
                    last_success_at=CASE WHEN ?='' THEN ? ELSE last_success_at END WHERE source=?""",
                    (retry.isoformat(), error, error, now.isoformat(), source))
                if pause:
                    for name in SERIES:
                        conn.execute("""INSERT INTO research_fetch_state(source,next_attempt_at)
                            VALUES(?,?) ON CONFLICT(source) DO UPDATE SET
                            next_attempt_at=MAX(next_attempt_at,excluded.next_attempt_at)""",
                            (name, retry.isoformat()))
                    break
    return inserted
