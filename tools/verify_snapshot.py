"""Read-only source DB audit: migrate a temporary copy and validate every generated page.

Run from the project root: python tools/verify_snapshot.py
No network requests, credential reads or writes to data/news.db or output/.
"""
import argparse
import contextlib
import hashlib
import json
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bs4 import BeautifulSoup
from newsagg import ai, db, render
from newsagg.content import GOOGLE_NEWS_DESCRIPTION


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(browser=False):
    source = db.DB_PATH
    before = digest(source)
    old_output = {p.relative_to(render.OUT).as_posix(): digest(p)
                  for p in render.OUT.rglob('*') if p.is_file()}
    tables = ('articles', 'papers', 'article_categories', 'summaries', 'events', 'paper_picks')
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / 'news.db'
        with contextlib.closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src:
            counts = {t: src.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in tables}
            instants = [src.execute(f'SELECT MAX({column}) FROM {table}').fetchone()[0]
                        for table, column in [('articles','fetched_at'), ('papers','fetched_at'),
                                              ('summaries','generated_at'), ('events','generated_at')]]
            snapshot = max(datetime.fromisoformat(t) for t in instants if t) + timedelta(seconds=1)
            with contextlib.closing(sqlite3.connect(copy)) as dest:
                src.backup(dest)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return snapshot.astimezone(tz) if tz else snapshot.replace(tzinfo=None)
        with patch.object(db, 'DB_PATH', copy), patch.object(render, 'OUT', Path(tmp) / 'output'), \
             patch.object(db, 'datetime', Clock), patch.object(render, 'datetime', Clock), \
             patch.object(ai, 'load_env', side_effect=AssertionError('No credential reads')):
            with contextlib.closing(sqlite3.connect(copy)) as conn:
                dirty_before = conn.execute('SELECT COUNT(*) FROM articles WHERE excerpt=?',
                                            (GOOGLE_NEWS_DESCRIPTION,)).fetchone()[0]
            db.init()
            db.init()  # migration must be repeatable
            with db.connect() as conn:
                assert conn.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
                assert counts == {t: conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in tables}
                assert conn.execute('SELECT COUNT(*) FROM articles WHERE excerpt=?',
                                    (GOOGLE_NEWS_DESCRIPTION,)).fetchone()[0] == 0
            render.render()
            pages = list(render.OUT.glob('*.html'))
            links = 0
            for page in pages:
                text = page.read_text('utf-8')
                assert GOOGLE_NEWS_DESCRIPTION not in text, page.name
                soup = BeautifulSoup(text, 'html.parser')
                assert soup.title and soup.html and soup.body, page.name
                for node in soup.select('[href], [src]'):
                    ref = urlsplit(node.get('href') or node.get('src') or '')
                    if not ref.scheme and not ref.netloc and ref.path:
                        target = (page.parent / unquote(ref.path)).resolve()
                        assert target.is_file(), (page.name, ref.path)
                        links += 1
                for card in soup.select('.cat-card[data-counts]'):
                    counts_by_source = json.loads(card['data-counts'])
                    preview_sources = {li['data-source'] for li in card.select('li[data-source]')}
                    assert all(source in preview_sources for source, n in counts_by_source.items() if n), page.name
            browser_result = None
            if browser:
                from newsagg.coverage import audit, expected_rows
                news, papers = expected_rows(render.OUT)
                browser_result = audit(render.OUT, news, papers)
                assert news and papers, 'Real-data browser validation needs nonempty news and paper samples'
                assert not browser_result['errors'], browser_result['errors']
                browser_result.update(news=len(news), papers=len(papers))
            # A second render at the current date must also safely age out obsolete pages.
            with patch.object(db, 'datetime', datetime), patch.object(render, 'datetime', datetime):
                render.render()
            result = dict(source_counts=counts, snapshot_at=snapshot.isoformat(),
                          snapshot_pages=len(pages), local_links_checked=links,
                          generic_excerpts_cleaned=dirty_before, quick_check='ok')
            if browser_result is not None:
                result['browser'] = browser_result
    assert digest(source) == before, 'Source database changed during validation'
    assert old_output == {p.relative_to(render.OUT).as_posix(): digest(p)
                          for p in render.OUT.rglob('*') if p.is_file()}, 'Real output changed'
    result['original_db_and_output_unchanged'] = True
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser', action='store_true', help='Also check reachability, visibility and filters in a real browser')
    verify(browser=parser.parse_args().browser)
