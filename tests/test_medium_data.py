"""Medium-priority data, manual workflow and rendered-output regressions."""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bs4 import BeautifulSoup
from newsagg import ai, classify, db, english, manual, render
from newsagg.content import GOOGLE_NEWS_DESCRIPTION
from newsagg.models import Article


class MediumDataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.now = datetime(2026, 9, 7, 0, 30, tzinfo=timezone.utc)
        self.patch(db, 'connect', return_value=self.conn)
        self.patch(db, 'utc_now', side_effect=lambda: self.now.isoformat())
        self.patch(db, 'today_key', side_effect=lambda: self.now.date().isoformat())
        self.patch(db, 'window_cutoff', side_effect=lambda hours=48: self.at(-hours))
        self.patch(db, 'paper_cutoff', side_effect=lambda days=90: self.at(-days*24))
        self.patch(ai, 'load_env', side_effect=AssertionError('No .env reads in tests'))
        self.patch(manual, 'MANUAL', new=self.root / 'manual')
        self.patch(render, 'OUT', new=self.root / 'output')
        self.patch(render, 'LOGOS', new=self.root / 'no-logos')
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.addCleanup(self.stack.close)
        db.init()

    def patch(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def at(self, hours):
        return (self.now + timedelta(hours=hours)).isoformat()

    def article(self, i=1, region='world'):
        a = Article('test', 'Test', region, f'Headline {i}', f'https://example.test/{i}',
                    'zh' if region == 'china' else 'en', self.at(-2), 'Real report', self.at(-2))
        db.upsert_articles([a])
        return a

    def brief(self, age=1):
        self.conn.execute('INSERT OR REPLACE INTO summaries '
                          '(region,category,date,ai_text,generated_at) VALUES(?,?,?,?,?)',
                          ('world', '科技', self.at(-age)[:10], 'Original brief', self.at(-age)))

    def event(self, a, name='event-one'):
        db.save_events(a.region, [{'id': name, 'title': 'Event', 'summary': 'Details',
                                  'article_ids': [a.id]}])

    def row(self, table):
        return self.conn.execute(f'SELECT * FROM {table}').fetchone()

    def result(self, data):
        path = manual.MANUAL / 'results.json'
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        manual.load(str(path))

    def paper(self, i=1, journal='nature', age=1):
        p = dict(id=str(i), journal_id=journal, journal_name=journal, discipline='test', sci=True,
                 title=f'Paper {i}', doi=f'10.1/{i}', url=f'https://doi.org/10.1/{i}',
                 authors='Author', abstract='', published_at=self.at(-age), fetched_at=self.at(-2))
        db.upsert_papers([p])
        return p

    def test_paper_later_metadata_updates_preserve_first_fetch_and_translation(self):
        p = self.paper()
        db.set_paper_title_zh(p['id'], '原译题')
        p.update(abstract='New abstract', authors='Corrected authors', fetched_at=self.at(0))
        self.assertEqual(db.upsert_papers([p]), 0)
        r = self.row('papers')
        self.assertEqual((r['abstract'], r['authors'], r['title_zh'], r['fetched_at']),
                         ('New abstract', 'Corrected authors', '原译题', self.at(-2)))
        p.update(abstract='', title='Corrected title')
        db.upsert_papers([p])
        self.assertEqual((self.row('papers')['abstract'], self.row('papers')['title_zh']),
                         ('New abstract', ''))

    def test_news_correction_invalidates_ai_preserves_first_seen(self):
        a = self.article()
        classify._save(a.id, ['科技'])
        db.set_title_zh(a.id, '原译题')
        db.mark_judged([a.id])
        self.event(a)
        self.now += timedelta(minutes=1)
        self.assertEqual(db.upsert_articles([replace(a, title='Corrected', fetched_at=self.at(0))]), 0)
        r = self.row('articles')
        self.assertEqual(r['fetched_at'], a.fetched_at)
        self.assertEqual(r['last_seen_at'], self.at(0))
        self.assertEqual(r['title_zh'], '')
        self.assertIsNone(self.row('article_categories'))
        self.assertEqual([r['id'] for r in db.unjudged_trivial()], [a.id])
        self.assertEqual(db.top_events('world'), [])
        self.assertEqual(db.events_without_en(), [])

    def test_excerpt_update_refreshes_brief_but_empty_fetch_preserves_excerpt(self):
        a = self.article()
        classify._save(a.id, ['科技'])
        self.now += timedelta(minutes=1)
        self.brief(age=0)
        self.now += timedelta(minutes=1)
        db.upsert_articles([replace(a, excerpt='Corrected details')])
        self.assertIsNone(self.row('article_categories'))
        classify._save(a.id, ['科技'])
        self.assertIn(('world', '科技'), db.summaries_todo())
        self.assertTrue(db.summary_status('world', '科技')['stale'])
        db.upsert_articles([replace(a, excerpt='')])
        self.assertEqual(self.row('articles')['excerpt'], 'Corrected details')

    def test_unchanged_repeated_fetch_does_not_invalidate_ai(self):
        a = self.article()
        db.set_title_zh(a.id, '译题')
        db.upsert_articles([a])
        self.assertEqual(self.row('articles')['title_zh'], '译题')
        self.assertEqual(self.row('articles')['updated_at'], '')

    def test_correction_invalidates_previous_category_after_reclassification(self):
        changed, remaining = self.article(1), self.article(2)
        classify._save(changed.id, ['科技'])
        classify._save(remaining.id, ['科技'])
        self.now += timedelta(minutes=1)
        self.brief(age=0)
        self.now += timedelta(minutes=1)
        db.upsert_articles([replace(changed, title='Corrected topic')])
        classify._save(changed.id, ['社会'])
        self.assertIn(('world', '科技'), db.summaries_todo())
        self.assertTrue(db.summary_status('world', '科技')['stale'])

    def test_generic_description_migration_is_exact_and_idempotent(self):
        self.article()
        self.conn.execute('UPDATE articles SET excerpt=?', (GOOGLE_NEWS_DESCRIPTION,))
        db.init()
        self.assertEqual(self.row('articles')['excerpt'], '')
        changed = self.row('articles')['updated_at']
        self.now += timedelta(minutes=1)
        db.init()
        self.assertEqual(self.row('articles')['updated_at'], changed)
        db.set_excerpt(self.row('articles')['id'], 'Real article about Google News')
        db.init()
        self.assertEqual(self.row('articles')['excerpt'], 'Real article about Google News')

    def test_old_brief_expires_and_returns_to_todo(self):
        a = self.article()
        classify._save(a.id, ['科技'])
        self.brief(age=49)
        s = db.summary_status('world', '科技')
        self.assertTrue(s['expired'])
        self.assertEqual(s['text'], '')
        self.assertIn(('world', '科技'), db.summaries_todo())

    def test_english_translates_previous_day_latest_brief_only(self):
        a = self.article()
        classify._save(a.id, ['科技'])
        self.brief(age=1)
        self.patch(english, 'complete', return_value=SimpleNamespace(
            text=json.dumps({'items': [{'id': 'world|科技', 'en': 'Translated'}]})))
        self.assertEqual(english.summaries(), 1)
        self.assertEqual(self.row('summaries')['ai_text_en'], 'Translated')
        self.assertEqual(self.row('summaries')['date'], '2026-09-06')

    def test_summary_translation_version_guard_preserves_new_brief(self):
        self.brief(age=0)
        db.set_summary_en('world', '科技', 'Stale translation', db.today_key(), self.at(-1))
        self.assertEqual(self.row('summaries')['ai_text_en'], '')

    def test_manual_english_exports_existing_brief_and_loads_translation(self):
        a = self.article()
        classify._save(a.id, ['科技'])
        self.brief(age=1)
        counts = manual.export(en=True)
        self.assertEqual(counts['summary_translations'], 1)
        self.assertIn('Original brief', (manual.MANUAL / '08-summary-translations.md').read_text('utf-8'))
        self.result({'summary_translations': [{'region':'world', 'category':'科技',
                      'date':self.at(-1)[:10], 'generated_at':self.at(-1), 'text_en':'English'}]})
        self.assertEqual(self.row('summaries')['ai_text_en'], 'English')

    def test_manual_trivial_snapshot_excludes_new_arrivals(self):
        first = self.article()
        manual.export()
        manifest = json.loads((manual.MANUAL / 'batch.json').read_text('utf-8'))
        later = self.article(2)
        self.result({'batch_id':manifest['batch_id'], 'trivial':[]})
        self.assertEqual([r['id'] for r in db.unjudged_trivial()], [later.id])
        self.assertNotEqual(first.id, later.id)

    def test_manual_wrong_batch_or_cross_region_rejects_before_translation_write(self):
        a = self.article()
        manual.export()
        for extra in ({'batch_id':'wrong'}, {'events':{'china':[{
                'title':'Event', 'summary':'Details', 'ids':[a.id[:12]]}]}}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.result({'translations':[{'id':a.id[:12], 'zh':'Should not save'}], **extra})
            self.assertEqual(self.row('articles')['title_zh'], '')

    def test_partial_english_event_remains_pending_until_both_fields_complete(self):
        a = self.article()
        self.event(a)
        db.set_event_en('event-one', 'Title only', '')
        complete = self.patch(english, 'complete', return_value=SimpleNamespace(
            text='{"items":[{"id":"event-one","title":"English"}]}'))
        self.assertEqual(english.events(), 0)
        self.assertEqual(len(db.events_without_en()), 1)
        complete.return_value.text = '{"items":[{"id":"event-one","title":"English","summary":"Details"}]}'
        self.assertEqual(english.events(), 1)
        self.assertEqual(db.events_without_en(), [])

    def test_events_survive_midnight_expire_and_never_mix_batches(self):
        a = self.article()
        self.now -= timedelta(hours=1)
        self.event(a, 'yesterday')
        self.now += timedelta(hours=1)
        self.assertEqual(len(db.top_events('world')), 1)
        self.assertEqual(len(db.events_without_en()), 1)
        self.event(a, 'today')
        self.assertEqual(len(db.top_events('world')), 1)
        self.assertEqual([r['id'] for r in db.events_without_en()], ['today'])
        self.now += timedelta(hours=49)
        self.assertEqual(db.top_events('world'), [])

    def test_render_removes_only_obsolete_owned_pages_and_shows_summary_age(self):
        a = self.article()
        classify._save(a.id, ['科技'])
        self.brief(age=1)
        render.OUT.mkdir()
        for name in ['cat-china-0.html', 'disc-vanished.html', 'personal.html']:
            (render.OUT / name).write_text('old', encoding='utf-8')
        render.render()
        self.assertFalse((render.OUT / 'cat-china-0.html').exists())
        self.assertFalse((render.OUT / 'disc-vanished.html').exists())
        self.assertTrue((render.OUT / 'personal.html').exists())
        page = (render.OUT / render.cat_filename('world', '科技')).read_text('utf-8')
        self.assertIn('纪要生成于', page)
        self.assertIn('纪要待更新', page)
        self.assertIn(self.at(-1), page)
        self.conn.execute('DELETE FROM article_categories')
        render.render()
        self.assertFalse((render.OUT / render.cat_filename('world', '科技')).exists())

    def test_journal_preview_has_each_source_but_only_six_initially_visible(self):
        from newsagg import journals
        for i in range(1, 8):
            self.paper(i, 'a', age=1)
        self.paper(8, 'b', age=2)
        self.patch(journals, 'load_journals', return_value=(
            [{'id':'test','name':'测试','name_en':'Test'}],
            [{'id':j,'name':j,'name_en':j} for j in ['a','b']]))
        render.render()
        soup = BeautifulSoup((render.OUT / 'journals.html').read_text('utf-8'), 'html.parser')
        items = soup.select('.cat-card li[data-source]')
        self.assertEqual({li['data-source'] for li in items}, {'a', 'b'})
        self.assertEqual(sum(not li.has_attr('hidden') for li in items), 6)
        css = (render.OUT / 'style.css').read_text('utf-8')
        self.assertRegex(css, r'\[hidden\]\s*\{\s*display:\s*none\s*!important')


if __name__ == '__main__':
    unittest.main()
