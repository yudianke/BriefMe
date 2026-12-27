"""Offline fixtures for rate limits, bounded downloads and independent source timing."""
import contextlib
import io
import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import httpx

from newsagg import db, fetch, health, journals, scrapers
from newsagg.models import Article


class CrossrefTests(unittest.TestCase):
    url = 'https://api.crossref.org/journals/0000-0000/works'

    def setUp(self):
        self.gate = journals._CrossrefGate()
        self.clock = 10.0
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(journals, '_CROSSREF_GATE', self.gate))
        self.stack.enter_context(patch.object(journals.time, 'monotonic', lambda: self.clock))
        self.stack.enter_context(patch.object(self.gate.condition, 'wait', self.advance))
        self.open = self.stack.enter_context(patch.object(journals.urllib.request, 'urlopen'))

    def advance(self, seconds):
        self.clock += seconds

    @staticmethod
    def response(headers=None):
        return contextlib.nullcontext(SimpleNamespace(headers=headers or {}, read=lambda: b'{"ok":1}'))

    def test_headers_control_next_journal_and_bound_concurrency(self):
        self.open.side_effect = [self.response({'X-Rate-Limit-Limit': '2',
                                               'X-Rate-Limit-Interval': '6s',
                                               'X-Concurrency-Limit': '1'}), self.response()]
        self.assertEqual(journals._get_json(self.url), {'ok': 1})
        self.assertEqual(journals._get_json(self.url + '?cursor=2'), {'ok': 1})
        self.assertEqual(self.clock, 13.0)
        self.gate.acquire(40.0)
        with self.assertRaises(TimeoutError):
            self.gate.acquire(30.0)
        self.assertEqual(self.gate.active, 1)
        self.gate.release({}, 200, 0)

    def test_retry_after_recovers_and_keeps_http_history(self):
        limited = HTTPError(self.url, 429, 'Limited', {'Retry-After': '7'}, None)
        self.open.side_effect = [limited, self.response()]
        diagnostics = []
        self.assertEqual(journals._get_json(self.url, diagnostics=diagnostics), {'ok': 1})
        self.assertEqual(self.clock, 17)
        self.assertEqual([row['http_status'] for row in diagnostics], [429])
        self.assertEqual(self.gate.active, 0)
        with patch.object(journals.time, 'time', return_value=1000):
            self.assertEqual(journals._retry_after(formatdate(1012, usegmt=True)), 12)
            self.assertEqual(journals._retry_after('bad date'), 0)

    def test_long_cooldown_blocks_other_journals_but_not_openalex(self):
        limited = HTTPError(self.url, 429, 'Limited', {'Retry-After': '600'}, None)
        self.open.side_effect = [limited, self.response()]
        self.assertIsNone(journals._get_json(self.url))
        self.assertIsNone(journals._get_json(self.url + '?cursor=2'))
        self.assertEqual(self.open.call_count, 1)
        self.assertEqual(journals._get_json('https://api.openalex.org/works'), {'ok': 1})
        self.assertEqual(self.clock, 10)

    def test_permanent_error_releases_request_slot_without_retrying(self):
        self.open.side_effect = HTTPError(self.url, 404, 'Not found', {}, None)
        self.assertIsNone(journals._get_json(self.url))
        self.assertEqual(self.open.call_count, 1)
        self.assertEqual(self.gate.active, 0)

    def test_optional_abstract_failure_does_not_discard_crossref_metadata(self):
        journal = dict(id='fixture', issn='0000-0000', name='Fixture', name_en='Fixture', discipline='ai')
        today = datetime.now(timezone.utc).date()
        article = {'title': ['Useful research'], 'DOI': '10.test/paper',
                   'published': {'date-parts': [[today.year, today.month, today.day]]}}
        self.open.return_value = contextlib.nullcontext(SimpleNamespace(
            headers={}, read=lambda: json.dumps({'message': {'total-results': 1, 'items': [article]}}).encode()))
        with tempfile.TemporaryDirectory() as tmp, patch.object(db, 'DB_PATH', Path(tmp) / 'news.db'), \
                patch.object(journals, 'load_journals', return_value=([], [journal])), \
                patch.object(journals, 'backfill_abstracts', side_effect=ValueError('Malformed fixture')), \
                patch.object(journals, 'refresh_metrics', return_value=0), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(journals.fetch(), 1)
            row = health.latest()[0]
            self.assertEqual(row['status'], 'success')
            self.assertEqual(row['details']['warnings'][0]['stage'], 'openalex_backfill')
            self.assertIn('elapsed_seconds', row['details'])


class NewsTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        root = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(db, 'DB_PATH', Path(root) / 'news.db'))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        db.init()
        self.source = dict(id='example', name='Example', region='world', lang='en',
                           method='rss', feeds=['https://feed.test/one'])

    def test_real_feedparser_preserves_relative_urls_and_neighbor_on_timeout(self):
        source = dict(self.source, feeds=['https://feed.test/one', 'https://feed.test/two'])
        body = ('<rss version="2.0"><channel><item><title>A useful news headline</title>'
                f'<pubDate>{formatdate(usegmt=True)}</pubDate><link>/story</link></item></channel></rss>')
        reply = httpx.Response(200, request=httpx.Request('GET', 'https://redirect.test/feed'),
                               headers={'Content-Type': 'application/rss+xml'}, content=body.encode())
        stats = {}
        with patch.object(httpx, 'stream', side_effect=[
                contextlib.nullcontext(reply), httpx.ReadTimeout('fixture timeout')]) as stream:
            rows = fetch.fetch_source(source, stats=stats)
        self.assertEqual([row.url for row in rows], ['https://redirect.test/story'])
        self.assertFalse(stats['complete'])
        self.assertEqual(stats['errors'][0]['error_type'], 'ReadTimeout')
        self.assertLessEqual(stream.call_args.kwargs['timeout'], fetch.RSS_TIMEOUT)

    def test_deadline_stops_later_requests(self):
        with patch.object(httpx, 'stream') as send, patch.object(fetch, 'RSS_SOURCE_SECONDS', 0):
            stats = {}
            self.assertEqual(fetch.fetch_source(self.source, stats=stats), [])
        send.assert_not_called()
        self.assertEqual(stats['errors'][0]['error_type'], 'TimeoutError')

    def test_encoding_override_with_valid_entries_is_a_warning(self):
        from feedparser import FeedParserDict
        entry = dict(title='A useful news headline', published=db.utc_now(), link='https://news.test/story')
        reply = FeedParserDict(version='rss20', entries=[entry], bozo=True,
                               bozo_exception=fetch.CharacterEncodingOverride('decoded as UTF-8'))
        stats = {}
        with patch.object(fetch.feedparser, 'parse', return_value=reply):
            self.assertEqual(len(fetch.fetch_source(self.source, stats=stats)), 1)
        self.assertTrue(stats['complete'])
        self.assertEqual(stats['warnings'][0]['error_type'], 'CharacterEncodingOverride')

    def test_completed_source_saved_before_timeout_and_late_result_ignored(self):
        release, finished = threading.Event(), threading.Event()
        slow = dict(self.source, id='slow')
        now = db.utc_now()

        def grab(src, hours, stats):
            if src['id'] == 'slow':
                release.wait(3)
                finished.set()
            return [Article(src['id'], 'Test', 'world', 'Useful headline',
                            'https://news.test/' + src['id'], 'en', now, fetched_at=now)]

        try:
            with patch.object(fetch, 'load_sources', return_value=[slow, self.source]), \
                    patch.object(fetch, 'fetch_source', side_effect=grab), \
                    patch.object(fetch, 'NEWS_ROUND_SECONDS', 0.25):
                fetch.run(skip_probe=True)
                self.assertFalse(finished.is_set())
                self.assertEqual([a['source'] for a in db.recent_articles()], ['example'])
        finally:
            release.set()
            finished.wait(3)
        rows = {r['source_id']: r for r in health.latest()}
        self.assertEqual(rows['slow']['status'], 'error')
        self.assertEqual(rows['example']['status'], 'success')
        self.assertLess(rows['example']['finished_at'], rows['slow']['finished_at'])
        self.assertIn('elapsed_seconds', rows['example']['details'])
        self.assertEqual(len(db.recent_articles()), 1)

    def test_finance_links_accept_reordered_attributes_and_ignore_external_domains(self):
        day = datetime.now(timezone.utc).astimezone(scrapers.CN_TZ).strftime('%Y%m%d')
        html = (f'<a href="/finance/china/story{day}-123?x=y" aria-label="新闻标题测试六个字"></a>'
                f'<a href="https://other.test/news/china/story{day}-456">新闻标题测试六个字</a>')
        client = MagicMock()
        client.__enter__.return_value = client
        client.get.side_effect = [SimpleNamespace(text=html),
                                  SimpleNamespace(text='{"datePublished":"' + db.utc_now() + '"}')]
        with patch.object(scrapers, 'ZAOBAO_LISTS', ['https://www.zaobao.com.sg/realtime/finance']), \
                patch.object(scrapers, '_client', return_value=client):
            rows = scrapers.zaobao(self.source, 48)
        self.assertEqual([r.url for r in rows], [f'https://www.zaobao.com.sg/finance/china/story{day}-123'])

    def test_article_time_fallback_requires_explicit_publication_metadata(self):
        listing = '<a href="/contents/123"><h2>新闻标题测试六个字</h2></a>'
        article = f'<span data-time="{db.utc_now()}" class="extra nfzm-content__publish"></span>'
        with patch.object(scrapers, 'NFZM_LISTS', ['https://www.infzm.com/']), \
                patch.object(scrapers, '_client'), \
                patch.object(scrapers, '_get', side_effect=[SimpleNamespace(text=listing),
                                                            SimpleNamespace(text=article)]):
            self.assertEqual(len(scrapers.nanfangzhoumo(self.source, 48)), 1)


if __name__ == '__main__':
    unittest.main()
