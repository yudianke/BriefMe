"""Network/AI boundary tests use fixtures only; no external calls or credentials."""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import run
from newsagg import ai, db, english, extract, fetch, journals, scrapers
from newsagg.content import GOOGLE_NEWS_DESCRIPTION


class MediumPipelineTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.patch(ai, 'load_env', side_effect=AssertionError('No credential reads'))
        self.patch(ai, 'available_providers', return_value=['groq', 'deepseek'])
        self.patch(ai, '_DAILY_BLOCKED', new={})
        self.patch(ai, 'pace')
        self.patch(ai, '_record_usage')
        self.tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.patch(db, 'DB_PATH', new=Path(self.tmp) / 'news.db')
        db.init()

    def patch(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    def rate_error(self):
        e = RuntimeError('Rate limit on tokens per day (TPD). try again in 2s')
        e.status_code = 429
        return e

    def test_database_context_closes_handle_and_rolls_back_failed_write(self):
        with db.connect() as conn:
            conn.execute("CREATE TABLE probe(value TEXT)")
            conn.execute("INSERT INTO probe VALUES('saved')")
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute('SELECT 1')
        with self.assertRaises(RuntimeError):
            with db.connect() as conn:
                conn.execute("INSERT INTO probe VALUES('must roll back')")
                raise RuntimeError('Abort')
        with db.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM probe').fetchone()[0], 1)

    def test_client_initialization_failure_uses_backup_and_closes_client(self):
        client = MagicMock()
        constructor = self.patch(ai, '_client', side_effect=[RuntimeError('Missing SDK'), client])
        self.patch(ai, '_call', return_value=('valid', None, 'stop'))
        answer = ai.complete('translate', 'system', 'user')
        self.assertEqual(answer.provider, 'deepseek')
        self.assertEqual(constructor.call_count, 2)
        client.close.assert_called_once()

    def test_failed_sdk_constructor_closes_its_http_transport(self):
        import httpx
        import openai
        import os
        transport = MagicMock()
        self.patch(httpx, 'Client', return_value=transport)
        self.patch(openai, 'OpenAI', side_effect=RuntimeError('Constructor failed'))
        with patch.dict(os.environ, {'GROQ_API_KEY':'test-only-placeholder'}):
            with self.assertRaises(RuntimeError):
                ai._client(ai.PROVIDERS['groq'])
        transport.close.assert_called_once()

    def test_daily_limited_provider_is_skipped_across_calls_then_reenabled(self):
        clock = self.patch(ai.time, 'monotonic', return_value=100)
        client = self.patch(ai, '_client', return_value=MagicMock())
        calls = []
        def reply(c, p, *args):
            calls.append(p.name)
            if p.name == 'groq' and calls.count('groq') == 1:
                raise self.rate_error()
            return 'valid', None, 'stop'
        self.patch(ai, '_call', side_effect=reply)
        self.assertEqual(ai.complete('translate', '', '').provider, 'deepseek')
        self.assertEqual(ai.complete('translate', '', '').provider, 'deepseek')
        self.assertEqual(calls, ['groq', 'deepseek', 'deepseek'])
        clock.return_value = 104
        self.assertEqual(ai.complete('translate', '', '').provider, 'groq')
        self.assertEqual(client.call_count, 4)

    def test_english_daily_limit_stops_remaining_batches_and_steps(self):
        rows = [dict(id=f'{i:012x}', title='标题') for i in range(60)]
        self.patch(db, 'untranslated_en', return_value=rows)
        complete = self.patch(english, 'complete', side_effect=self.rate_error())
        summaries = self.patch(english, 'summaries')
        events = self.patch(english, 'events')
        self.assertEqual(english.run_all(), 0)
        complete.assert_called_once()
        summaries.assert_not_called()
        events.assert_not_called()

    def test_english_minute_limit_failure_does_not_end_other_steps(self):
        e = self.rate_error()
        e.args = ('Rate limit on tokens per minute (TPM)',)
        self.patch(english, 'titles', side_effect=e)
        summary = self.patch(english, 'summaries', return_value=1)
        events = self.patch(english, 'events', return_value=1)
        self.assertEqual(english.run_all(), 2)
        summary.assert_called_once()
        events.assert_called_once()

    def test_bad_ai_items_do_not_discard_valid_translation(self):
        rows = [dict(id='aaaaaaaaaaaa', title='甲'), dict(id='bbbbbbbbbbbb', title='乙')]
        self.patch(db, 'untranslated_en', return_value=rows)
        self.patch(english, 'complete', return_value=SimpleNamespace(text=json.dumps({'items':[
            3, None, 'bad', {'id':'aaaaaaaaaaaa','en':7}, {'id':[], 'en':'bad'},
            {'id':'bbbbbbbbbbbb','en':'Valid'}]})))
        save = self.patch(db, 'set_title_en')
        self.assertEqual(english.titles(), 1)
        save.assert_called_once_with('bbbbbbbbbbbb', 'Valid')

    def test_parser_rejects_invalid_nested_types_and_handles_non_text(self):
        for value in [None, 3, [], {}]:
            with self.subTest(value=value):
                self.assertEqual(ai.parse_items(value), [])
        for item in [{'ids':[{}]}, {'categories':'科技'}, {'uncertain':'false'}, {'reason':[]}]:
            with self.subTest(item=item):
                self.assertEqual(ai.parse_items(json.dumps({'items':[item]})), [])

    def test_empty_successful_journal_fetch_is_throttled(self):
        j = dict(id='a', name='A', name_en='A')
        self.patch(journals, 'load_journals', return_value=([], [j]))
        def grab(j, days, stats):
            stats.update(complete=True, total=0, fetched=0)
            return []
        call = self.patch(journals, 'fetch_journal', side_effect=grab)
        self.patch(journals, 'refresh_metrics', return_value=0)
        self.assertEqual(journals.fetch(), 0)
        self.assertEqual(journals.fetch(), 0)
        call.assert_called_once()
        with db.connect() as conn:
            self.assertTrue(conn.execute('SELECT last_success_at FROM journal_fetch_state').fetchone()[0])

    def test_only_failed_or_partial_journals_retry_and_force_bypasses_throttle(self):
        js = [dict(id=j, name=j, name_en=j) for j in ('good','failed','partial')]
        self.patch(journals, 'load_journals', return_value=([], js))
        calls = []
        def grab(j, days, stats):
            calls.append(j['id'])
            if j['id'] == 'failed':
                raise RuntimeError('Network fixture error')
            stats.update(complete=j['id'] == 'good', fetched=0)
            return []
        self.patch(journals, 'fetch_journal', side_effect=grab)
        self.patch(journals, 'refresh_metrics', return_value=0)
        journals.fetch()
        calls.clear()
        journals.fetch()
        self.assertCountEqual(calls, ['failed', 'partial'])
        calls.clear()
        journals.fetch(force=True)
        self.assertCountEqual(calls, ['good', 'failed', 'partial'])

    def test_journal_pagination_reports_incomplete_on_later_failure_or_page_cap(self):
        j = dict(id='test', issn='1234', name='Test', discipline='test')
        page = {'message': {'items':[{}], 'next-cursor':'next', 'total-results':2}}
        request = self.patch(journals, '_get_json', side_effect=[page, None])
        stats = {}
        self.assertEqual(journals.fetch_journal(j, 90, stats), [])
        self.assertFalse(stats['complete'])
        request.side_effect = None
        request.return_value = page
        self.patch(journals, 'MAX_PAGES', new=1)
        journals.fetch_journal(j, 90, stats)
        self.assertFalse(stats['complete'])

    def test_nature_failure_preserves_papers_then_complete_retry_clears_error(self):
        j = dict(id='nature', issn='1476-4687', name='Nature', name_en='Nature',
                 discipline='science', sci=True)
        self.patch(journals, 'load_journals', return_value=([], [j]))
        self.patch(journals, 'refresh_metrics', return_value=0)
        self.patch(journals, 'backfill_abstracts', return_value=0)
        # Old paper must remain available even when the next first-page request fails.
        now = db.utc_now()
        db.upsert_papers([dict(id='existing', journal_id='nature', journal_name='Nature',
            discipline='science', sci=True, title='Existing research study', doi='10.test/existing',
            url='https://doi.org/10.test/existing', authors='', abstract='Existing abstract',
            published_at=now, fetched_at=now)])
        request = self.patch(journals, '_get_json', return_value=None)
        self.assertEqual(journals.fetch(), 0)
        with db.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM papers').fetchone()[0], 1)
            self.assertTrue(conn.execute('SELECT error FROM journal_fetch_state').fetchone()[0])
            self.assertEqual(conn.execute('SELECT last_success_at FROM journal_fetch_state').fetchone()[0], '')
        parts = [datetime.now(timezone.utc).year, datetime.now(timezone.utc).month,
                 datetime.now(timezone.utc).day]
        def item(i):
            return dict(title=[f'New scientific research result {i}'], DOI=f'10.test/{i}',
                        published={'date-parts':[parts]}, created={'date-parts':[parts]})
        request.side_effect = [
            {'message':{'items':[item(1)], 'total-results':2, 'next-cursor':'page-two'}},
            {'message':{'items':[item(2)], 'total-results':2, 'next-cursor':'page-three'}}]
        self.assertEqual(journals.fetch(), 2)
        self.assertIn('cursor=page-two', request.call_args.args[0])
        with db.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM papers').fetchone()[0], 3)
            state = conn.execute('SELECT * FROM journal_fetch_state').fetchone()
            self.assertEqual(state['error'], '')
            self.assertTrue(state['last_success_at'])
        request.reset_mock()
        self.assertEqual(journals.fetch(), 0)
        request.assert_not_called()

    def test_zaobao_local_midnight_and_longer_windows_include_correct_dates(self):
        fixed = datetime(2026, 9, 6, 16, 30, tzinfo=timezone.utc)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed
        self.patch(scrapers, 'datetime', new=Clock)
        self.patch(scrapers, 'ZAOBAO_LISTS', new=['https://example.test/list'])
        dates = {'20260907':'2026-09-07T00:15:00+08:00',
                 '20260903':'2026-09-03T12:00:00+08:00',
                 '20260901':'2026-09-01T12:00:00+08:00'}
        def get(url):
            if url.endswith('/list'):
                return SimpleNamespace(text=''.join(
                    f'<a aria-label="新闻标题测试六个字" href="/news/china/story{day}-123">'
                    for day in dates))
            day = url.split('story')[1][:8]
            return SimpleNamespace(text=json.dumps({'datePublished':dates[day]}))
        client = MagicMock()
        client.__enter__.return_value = client
        client.get.side_effect = get
        self.patch(scrapers, '_client', return_value=client)
        src = dict(id='zaobao', name='早报', region='china', lang='zh')
        self.assertEqual(len(scrapers.zaobao(src, 48)), 1)
        self.assertEqual(len(scrapers.zaobao(src, 96)), 2)

    def test_overseas_probe_result_controls_journal_branch_and_render_still_runs(self):
        fetch_call = self.patch(fetch, 'run', return_value=False)
        journal_call = self.patch(journals, 'fetch')
        rendered = self.patch(run.render, 'render')
        self.patch(run.webbrowser, 'open')
        self.patch(run.sys, 'argv', new=['run.py', '--no-ai'])
        run.main()
        journal_call.assert_not_called()
        rendered.assert_called_once()
        fetch_call.return_value = True
        run.sys.argv.append('--all')
        run.main()
        journal_call.assert_called_once()
        self.assertTrue(fetch_call.call_args.kwargs['skip_probe'])

    def test_google_generic_description_not_accepted_as_rss_excerpt(self):
        self.assertEqual(fetch.clean_excerpt(f'<p>{GOOGLE_NEWS_DESCRIPTION}</p>'), '')
        self.assertEqual(fetch.clean_excerpt('<p>Actual article</p>'), 'Actual article')

    def test_google_wrapper_rejected_but_publisher_redirect_excerpt_accepted(self):
        response = SimpleNamespace(status_code=200, headers={'content-type':'text/html'},
            url='https://news.google.com/articles/example',
            text='<meta name="description" content="' + 'Actual news detail. '*5 + '">')
        client = MagicMock()
        client.__enter__.return_value = client
        client.get.return_value = response
        self.patch(extract.httpx, 'Client', return_value=client)
        self.assertEqual(extract.fetch_opening(str(response.url)), '')
        response.url = 'https://publisher.test/story'
        self.assertIn('Actual news detail', extract.fetch_opening('https://news.google.com/articles/example'))
        response.text = f'<meta name="description" content="{GOOGLE_NEWS_DESCRIPTION}">'
        self.assertEqual(extract.fetch_opening(str(response.url)), '')


if __name__ == '__main__':
    unittest.main()
