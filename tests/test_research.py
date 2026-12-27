"""Offline metadata fixtures. No credentials, network, or persistent user data."""
import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from newsagg import db, research


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        root = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(db, 'DB_PATH', Path(root) / 'research.db'))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(patch.object(research.time, 'sleep'))
        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        self.stack.enter_context(patch.object(httpx, 'Client', return_value=self.client))
        self.now = datetime.now(timezone.utc) - timedelta(hours=1)

    def arxiv(self, version=1):
        body = f"""<feed xmlns="http://www.w3.org/2005/Atom">
        <entry><id>http://arxiv.org/abs/2601.12345v{version}</id>
        <title>Visual place recognition {version}</title><published>{self.now.isoformat()}</published>
        <summary>Real abstract</summary><author><name>A. Author</name></author></entry>
        <entry><id>http://arxiv.org/abs/2601.23456</id>
        <title>Unrelated paper</title><published>{self.now.isoformat()}</published></entry>
        <entry><id>http://arxiv.org/abs/2601.34567</id>
        <title>SLAM</title><published>{(self.now + timedelta(days=1)).isoformat()}</published></entry>
        </feed>"""
        return httpx.Response(200, text=body, request=httpx.Request('GET', research.ARXIV))

    def dblp(self, venue):
        info = dict(key=f'conf/{research.SERIES[venue]}/UsefulPaper', year=str(self.now.year),
                    title='A navigation robot', authors={'author': {'text': 'Author'}})
        hits = [{'info': info}, {'info': {**info, 'key': 'journals/unrelated/Title'}}]
        return httpx.Response(200, json={'result': {'hits': {'hit': hits}}},
                              request=httpx.Request('GET', research.DBLP))

    def test_supplement_deferred_cache_and_distinct_year_only_publications(self):
        self.client.get.side_effect = [self.arxiv(), *(self.dblp(name) for name in research.SERIES)]
        self.assertEqual(research.fetch(), 5)
        self.assertEqual(research.fetch(), 0)
        self.assertEqual(self.client.get.call_count, 5)
        with db.connect() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            rows = conn.execute('SELECT * FROM research_papers ORDER BY source').fetchall()
        self.assertEqual(tables, {'research_papers', 'research_fetch_state'})
        self.assertEqual(rows[0]['url'], 'https://arxiv.org/abs/2601.12345')
        self.assertEqual(rows[0]['authors'], 'A. Author')
        self.assertEqual(rows[0]['published_at'], self.now.isoformat())
        self.assertTrue(all(not r['published_at'] for r in rows[1:]))
        self.assertEqual({r['publication_year'] for r in rows[1:]}, {self.now.year})

    def test_updated_version_keeps_first_discovery_and_limit_pauses_other_venues(self):
        limited = httpx.Response(429, headers={'Retry-After': '7200'},
                                 request=httpx.Request('GET', research.DBLP))
        self.client.get.side_effect = [self.arxiv(), limited, self.arxiv(2)]
        self.assertEqual(research.fetch(), 1)
        with db.connect() as conn:
            first = conn.execute('SELECT fetched_at FROM research_papers').fetchone()[0]
            conn.execute("UPDATE research_fetch_state SET next_attempt_at='' WHERE source='arxiv'")
        self.assertEqual(research.fetch(), 0)
        self.assertEqual(self.client.get.call_count, 3)
        with db.connect() as conn:
            row = conn.execute('SELECT fetched_at, title FROM research_papers').fetchone()
        self.assertEqual(tuple(row), (first, 'Visual place recognition 2'))

    def test_outage_preserves_metadata_and_does_not_retry_immediately(self):
        self.client.get.side_effect = [self.arxiv(), *(self.dblp(name) for name in research.SERIES)]
        research.fetch()
        with db.connect() as conn:
            conn.execute("UPDATE research_fetch_state SET next_attempt_at=''")
        self.client.get.side_effect = httpx.ConnectTimeout('Unavailable')
        self.assertEqual(research.fetch(), 0)
        self.assertEqual(research.fetch(), 0)
        self.assertEqual(self.client.get.call_count, 10)
        with db.connect() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM research_papers').fetchone()[0], 5)
            self.assertEqual(conn.execute("""SELECT count(*) FROM research_fetch_state
                                           WHERE last_error='ConnectTimeout' AND last_success_at<>''"""
                                          ).fetchone()[0], 5)


if __name__ == '__main__':
    unittest.main()
