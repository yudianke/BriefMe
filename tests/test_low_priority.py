"""B14, B21 and B23: parsing, future-news boundaries and console encoding."""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from newsagg import ai, classify, db, events, manual, render
from newsagg import coverage
from newsagg.models import Article
from tools import check_coverage


class TrailingCommaTests(unittest.TestCase):
    def test_nested_trailing_commas_with_wrappers(self):
        text = '{"items":[{"id":"abc","zh":"译文",},],}'
        for wrapped in [text, f'```json\n{text}\n```', f'结果如下：\n{text}\n结束']:
            with self.subTest(wrapped=wrapped):
                self.assertEqual(ai.parse_items(wrapped), [{'id':'abc', 'zh':'译文'}])
        self.assertEqual(ai.parse_json('[1,2,]'), [1,2])

    def test_string_commas_quotes_and_backslashes_are_preserved(self):
        value = 'Keep ,} and , ] and quote " and escaped slash \\ intact'
        text = json.dumps({'id':'abc', 'zh':value})
        text = text[:-1] + ',}'
        self.assertEqual(ai.parse_json(text), {'id':'abc', 'zh':value})
        self.assertNotIn('\x01', ai._strip_trailing_commas(text))

    def test_valid_json_is_unchanged_and_missing_separators_not_invented(self):
        text = '{"id":"a","zh":",}","paths":["x\\\\","y"]}'
        self.assertEqual(ai._strip_trailing_commas(text), text)
        self.assertIsNone(ai.parse_json('{"a":1 "b":2}'))

    def test_repaired_trailing_comma_does_not_bypass_top_five_completeness(self):
        text = '{"events":[{"title":"Event","summary":"Details","ids":["abc"],}],}'
        items, _ = ai.parse_items_detail(text, key='events')
        self.assertEqual(len(items), 1)
        self.assertFalse(events._complete_payload(text, items))


class FutureNewsTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.stack.callback(self.conn.close)
        self.now = datetime(2026, 9, 7, 12, tzinfo=timezone.utc)
        self.patch(db, 'connect', return_value=self.conn)
        self.patch(db, 'utc_now', side_effect=lambda: self.now.isoformat())
        self.patch(db, 'today_key', side_effect=lambda: self.now.date().isoformat())
        self.patch(db, 'window_cutoff', side_effect=lambda hours=48:
                   (self.now-timedelta(hours=hours)).isoformat())
        self.patch(db, 'SOURCE_WINDOW_HOURS', new={'weekly':96})
        tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.patch(manual, 'MANUAL', new=Path(tmp)/'manual')
        self.patch(render, 'OUT', new=Path(tmp)/'output')
        self.patch(render, 'LOGOS', new=Path(tmp)/'no-logos')
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        db.init()

    def patch(self, obj, name, **kw):
        return self.stack.enter_context(patch.object(obj, name, **kw))

    def add(self, name, seconds, source='test', region='world', lang='en'):
        a = Article(source, source, region, name, f'https://example.test/{name}', lang,
                    (self.now+timedelta(seconds=seconds)).isoformat(), fetched_at=db.utc_now())
        db.upsert_articles([a])
        return a

    def ids(self, rows):
        return {r['id'] for r in rows}

    def test_inclusive_boundaries_and_future_rows_naturally_become_visible(self):
        cutoff = self.add('cutoff', -48*3600)
        self.add('too-old', -48*3600-1)
        current = self.add('current', 0)
        future = self.add('future', 1)
        self.assertEqual(self.ids(db.recent_articles()), {cutoff.id, current.id})
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM articles').fetchone()[0], 4)
        self.now += timedelta(seconds=1)
        self.assertEqual(self.ids(db.recent_articles()), {current.id, future.id})

    def test_extended_source_window_does_not_bypass_future_or_region_filters(self):
        old = self.add('weekly-old', -72*3600, 'weekly')
        self.add('weekly-future', 24*3600, 'weekly')
        self.add('other-region', -3600, 'weekly', 'china')
        self.add('ordinary-old', -72*3600)
        self.assertEqual(self.ids(db.recent_articles(region='world')), {old.id})

    def test_ai_title_classification_and_trivia_queries_exclude_future(self):
        now = self.add('now-en', -1)
        now_zh = self.add('now-zh', -1, region='china', lang='zh')
        self.add('future-en', 3600)
        self.add('future-zh', 3600, region='china', lang='zh')
        self.assertEqual(self.ids(db.untranslated()), {now.id})
        self.assertEqual(self.ids(db.untranslated_en()), {now_zh.id})
        self.assertEqual(self.ids(classify._unclassified(48)), {now.id, now_zh.id})
        self.assertEqual(self.ids(db.unjudged_trivial()), {now.id, now_zh.id})

    def test_classified_future_news_not_in_category_summary_or_event_inputs(self):
        now = self.add('now', -3600)
        future = self.add('future', 3600, 'weekly')
        classify._save(now.id, ['科技'])
        classify._save(future.id, ['科技', '社会'])
        self.assertEqual(self.ids(db.recent_by_category('world','科技')), {now.id})
        self.assertEqual(db.category_counts('world'), {'科技':1})
        self.assertEqual(db.summaries_todo(), [('world','科技')])
        db.save_events('world', [{'id':'future-event','title':'Future', 'summary':'Future details',
                                 'article_ids':[future.id]}])
        self.assertEqual(db.top_events('world'), [])
        self.assertEqual(db.events_without_en(), [])

    def test_future_news_not_exported_or_rendered(self):
        self.add('current-item', -1)
        future = self.add('future-marker', 24*3600)
        classify._save(future.id, ['科技'])
        manual.export(en=True)
        for path in manual.MANUAL.glob('*'):
            self.assertNotIn('future-marker', path.read_text('utf-8'), path.name)
            self.assertNotIn(future.id[:12], path.read_text('utf-8'), path.name)
        render.render()
        for path in render.OUT.glob('*.html'):
            self.assertNotIn('future-marker', path.read_text('utf-8'), path.name)
        self.assertFalse((render.OUT/render.cat_filename('world','科技')).exists())


class CoverageEncodingTests(unittest.TestCase):
    def run_checker(self, root, rows, encoding):
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding=encoding, errors='strict')
        try:
            with patch.object(check_coverage,'ROOT',root), \
                 patch.object(coverage,'expected_rows',return_value=(rows,[])), \
                 contextlib.redirect_stdout(stream):
                code = check_coverage.main()
            stream.flush()
            return code, buffer.getvalue().decode(encoding)
        finally:
            stream.close()

    def test_gbk_success_retains_zero_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'output').mkdir()
            (root/'output/index.html').write_text('<a href="https://example.test/a">A</a>', encoding='utf-8')
            code, text = self.run_checker(root, [{'url':'https://example.test/a'}], 'gbk')
            self.assertEqual(code,0)
            self.assertIn('[OK] 通过', text)

    def test_gbk_failure_with_unencodable_headline_still_reports_and_returns_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'output').mkdir()
            (root/'output/index.html').write_text('No article',encoding='utf-8')
            rows=[{'url':'https://example.test/a','source_name':'来源🚀','title':'新闻😀'}]
            code,text=self.run_checker(root,rows,'gbk')
            self.assertEqual(code,1)
            self.assertIn('[FAIL]',text)
            self.assertIn(r'\U0001f600',text)
            code,text=self.run_checker(root,rows,'utf-8')
            self.assertEqual(code,1)
            self.assertIn('新闻😀',text)

    def test_missing_output_retains_exit_status_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            code,text=self.run_checker(Path(tmp),[], 'gbk')
            self.assertEqual(code,2)
            self.assertIn('没有页面',text)


if __name__ == '__main__':
    unittest.main()
