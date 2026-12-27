"""Offline regressions for Top5 reuse, fair enrichment and filtered empty states."""
import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from newsagg import db, events, journals
from newsagg.ai import Result
from newsagg.models import Article


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        root = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(db, 'DB_PATH', Path(root)/'news.db'))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.now = datetime(2026, 9, 8, 23, 30, tzinfo=timezone.utc)
        owner = self
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return owner.now.astimezone(tz) if tz else owner.now.replace(tzinfo=None)
        self.stack.enter_context(patch.object(db, 'datetime', Clock))
        db.init()

    def read(self, table):
        with db.connect() as conn:
            return [dict(r) for r in conn.execute(f'SELECT * FROM {table} ORDER BY 1')]


class TopFiveReuseTests(DatabaseTests):
    def setUp(self):
        super().setUp()
        self.article = Article(source='economist', source_name='Economist', region='world', lang='en',
                               title='Research news', url='https://test.invalid/news',
                               excerpt='Original facts', published_at=(self.now-timedelta(hours=1)).isoformat(),
                               fetched_at=self.now.isoformat())
        db.upsert_articles([self.article])
        answer = json.dumps({'events':[{'title':'事件','summary':'事实纪要','ids':[self.article.id[:12]]}]})
        self.ai = self.stack.enter_context(patch.object(events, 'complete', return_value=Result(
            text=answer, provider='fixture', model='fixture', finish_reason='stop')))
        self.stack.enter_context(patch.object(events, 'dump_bad', return_value=''))

    def build(self):
        return events.build('world')

    def test_repeat_fetch_and_midnight_keep_event_ids_english_and_generation_time(self):
        self.assertEqual(self.build(), 1)
        row = self.read('events')[0]
        db.set_event_en(row['id'], 'English event', 'English summary')
        before = self.read('events')
        state = self.read('event_build_state')
        self.now += timedelta(hours=1)
        db.upsert_articles([self.article])
        self.assertEqual(self.build(), 0)
        self.assertEqual(self.ai.call_count, 1)
        self.assertEqual(self.read('events'), before)
        self.assertEqual(self.read('event_build_state'), state)
        self.assertEqual(db.events_without_en(), [])

    def test_candidate_content_translation_and_prompt_version_trigger_regeneration(self):
        self.build()
        for column, value in [('excerpt','Corrected facts'), ('title_zh','新译题'), ('published_at', self.now.isoformat())]:
            with self.subTest(column=column):
                with db.connect() as conn:
                    conn.execute(f'UPDATE articles SET {column}=? WHERE id=?', (value,self.article.id))
                self.assertEqual(self.build(), 1)
        with patch.object(events, 'PROMPT_VERSION', events.PROMPT_VERSION+1):
            self.assertEqual(self.build(), 1)
        with patch.object(events, '_SYSTEM', events._SYSTEM+'\nUpdated instruction'):
            self.assertEqual(self.build(), 1)
        self.assertEqual(self.ai.call_count, 6)

    def test_expired_batch_regenerates_even_for_extended_window_source(self):
        self.stack.enter_context(patch.dict(db.SOURCE_WINDOW_HOURS, {'economist':168}))
        self.build()
        self.now += timedelta(hours=49)
        self.assertTrue(db.recent_articles())  # Simulate a configured extended source window.
        self.assertEqual(self.build(), 1)
        self.assertEqual(self.ai.call_count, 2)

    def test_missing_batch_and_manual_replacement_invalidate_reuse(self):
        self.build()
        with db.connect() as conn:
            conn.execute('DELETE FROM events')
        self.assertEqual(self.build(), 1)
        db.save_events('world', [{'id':'manual', 'title':'Manual', 'summary':'Manual facts', 'article_ids':[self.article.id]}])
        self.assertEqual(self.read('event_build_state'), [])
        self.assertEqual(self.build(), 1)

    def test_failed_regeneration_preserves_success_fingerprint_and_retries_later(self):
        self.build()
        state, before = self.read('event_build_state'), self.read('events')
        with db.connect() as conn:
            conn.execute("UPDATE articles SET title_zh='Changed input'")
        self.ai.side_effect = RuntimeError('Fixture failure')
        self.assertEqual(self.build(), 0)
        self.assertEqual(self.build(), 0)
        self.assertEqual(self.ai.call_count, 3)
        self.assertEqual(self.read('event_build_state'), state)
        self.assertEqual(self.read('events'), before)
        self.ai.side_effect = None
        self.assertEqual(self.build(), 1)

    def test_batch_and_fingerprint_write_roll_back_together(self):
        self.build()
        state, before = self.read('event_build_state'), self.read('events')
        with self.assertRaises(KeyError):
            db.save_events('world', [{'id':'broken'}], fingerprint='bad')
        self.assertEqual(self.read('event_build_state'), state)
        self.assertEqual(self.read('events'), before)

    def test_candidate_addition_expiry_and_region_are_part_of_cache_key(self):
        self.build()
        extra = Article(source='other',source_name='Other',region='world',lang='en',title='Additional report',
                        url='https://test.invalid/extra',published_at=(self.now-timedelta(hours=47)).isoformat(),fetched_at=self.now.isoformat())
        db.upsert_articles([extra])
        # One merged event covering every candidate is valid even with fewer than five.
        self.ai.return_value = Result(text=json.dumps({'events':[{'title':'事件','summary':'合并纪要',
            'ids':[self.article.id[:12],extra.id[:12]]}]}),provider='fixture',model='fixture',finish_reason='stop')
        self.assertEqual(self.build(),1)
        self.now += timedelta(hours=2)
        self.ai.return_value = Result(text=json.dumps({'events':[{'title':'事件','summary':'纪要',
            'ids':[self.article.id[:12]]}]}),provider='fixture',model='fixture',finish_reason='stop')
        self.assertEqual(self.build(),1)
        self.assertFalse(db.events_reusable('china',self.read('event_build_state')[0]['fingerprint']))

    def test_legacy_events_without_fingerprint_regenerate_once(self):
        db.save_events('world',[{'id':'legacy','title':'Old','summary':'Old summary','article_ids':[self.article.id]}])
        self.assertEqual(self.build(),1)
        self.assertEqual(self.build(),0)
        self.ai.assert_called_once()

    def test_full_five_event_batch_reuses_but_missing_members_force_regeneration(self):
        articles = [self.article]
        for i in range(4):
            articles.append(Article(source=f's{i}',source_name=f'Source {i}',region='world',lang='en',
                title=f'Report {i}',url=f'https://test.invalid/{i}',published_at=self.now.isoformat(),fetched_at=self.now.isoformat()))
        db.upsert_articles(articles)
        self.ai.return_value = Result(text=json.dumps({'events':[{'title':f'Event {i}','summary':f'Facts {i}',
            'ids':[a.id[:12]]} for i,a in enumerate(articles)]}),provider='fixture',model='fixture',finish_reason='stop')
        self.assertEqual(self.build(),5)
        self.assertEqual(self.build(),0)
        self.assertEqual(self.ai.call_count,1)
        with db.connect() as conn:
            conn.execute('DELETE FROM event_articles WHERE article_id=?',(self.article.id,))
        self.assertEqual(self.build(),5)
        self.assertEqual(len(db.top_events('world')),5)


class FairAbstractTests(DatabaseTests):
    def paper(self, journal, i, days=0, abstract=''):
        doi = f'10.test/{journal}-{i}'
        return dict(id=hashlib.sha1(doi.encode()).hexdigest(), doi=doi, journal_id=journal,
                    journal_name=journal, sci=True, discipline='test', title=doi, authors='',
                    url='https://doi.org/'+doi, fetched_at=self.now.isoformat(), abstract=abstract,
                    published_at=(self.now-timedelta(days=days, minutes=i)).isoformat())

    def test_large_journal_cannot_exhaust_budget_before_small_journals(self):
        papers = [self.paper('a',i) for i in range(300)] + [self.paper('b',i) for i in range(2)] + [self.paper('c',i) for i in range(3)]
        selected = journals.abstract_candidates(papers, 7, 30)
        self.assertEqual([p['journal_id'] for p in selected], ['a','b','c','a','b','c','a'])
        self.assertEqual(selected[0]['doi'], '10.test/a-0')
        self.assertEqual(journals.abstract_candidates(list(reversed(papers)),7,30), selected)

    def test_empty_abstract_recent_unique_items_only_and_unused_quota_is_redistributed(self):
        papers = [self.paper('a',i) for i in range(4)] + [self.paper('b',0),self.paper('c',0,days=40),self.paper('c',1,abstract='Known')]
        papers.append(dict(papers[0]))
        selected = journals.abstract_candidates(papers,260,30)
        self.assertEqual(len(selected), 5)
        self.assertEqual(len({p['doi'] for p in selected}), 5)
        self.assertEqual(journals.abstract_candidates(papers,0,30), [])
        self.assertEqual(journals.abstract_candidates([],260,30), [])

    def test_backfill_uses_fair_order_reuses_saved_abstract_and_keeps_request_cap(self):
        known = self.paper('a',0,abstract='Already saved')
        db.upsert_papers([known])
        papers = [self.paper('a',i) for i in range(5)] + [self.paper('b',0)]
        with patch.object(journals,'_get_json',return_value={'abstract_inverted_index':{'Fresh':[0],'abstract':[1]}}) as request, patch.object(journals.time,'sleep'):
            self.assertEqual(journals.backfill_abstracts(papers,limit=2),2)
            self.assertEqual(request.call_count,2)
            self.assertIn('a-1',request.call_args_list[0].args[0])
            self.assertIn('b-0',request.call_args_list[1].args[0])
        self.assertEqual(papers[0]['abstract'],'Already saved')
        self.assertEqual(papers[-1]['abstract'],'Fresh abstract')
        self.assertEqual(papers[2]['abstract'],'')

    def test_failed_lookups_still_respect_fair_order_and_budget(self):
        papers = [self.paper('a',i) for i in range(8)] + [self.paper('b',0)]
        with patch.object(journals,'_get_json',return_value=None) as request, patch.object(journals.time,'sleep'):
            self.assertEqual(journals.backfill_abstracts(papers,limit=2),0)
            self.assertEqual(request.call_count,2)
            self.assertIn('b-0',request.call_args_list[1].args[0])
        self.assertTrue(all(not p['abstract'] for p in papers))


class FilterStateBrowserTests(unittest.TestCase):
    def test_real_filter_updates_group_counts_empty_state_and_restores(self):
        from playwright.sync_api import sync_playwright
        root = Path(__file__).resolve().parents[1]
        script = (root/'templates/srcfilter.js').read_text('utf-8')
        css = (root/'templates/style.css').read_text('utf-8')
        with sync_playwright() as pw:
            from newsagg.coverage import launch_browser
            browser = launch_browser(pw)
            try:
                page = browser.new_page()
                errors=[]
                page.on('pageerror',lambda error:errors.append(str(error)))
                for layout in ('groups','articles','cards'):
                    with self.subTest(layout=layout):
                        if layout=='groups':
                            content='<section data-src-section data-source="a"><span class="count">2</span><ul><li data-trivial="1">Trivia</li><li data-trivial="1">Trivia two</li></ul></section><section data-src-section data-source="b"><span class="count">1</span><ul><li data-trivial="0">News</li></ul></section>'
                        elif layout=='articles':
                            content='<article data-source="a" data-trivial="1">Trivia</article><article data-source="b" data-trivial="0">News</article>'
                        else:
                            content='<section class="cat-card" data-counts=\'{"a":1,"b":1}\' data-trivial-counts=\'{"a":1}\'><span class="count">2</span><ul><li data-source="a" data-trivial="1">Trivia</li><li data-source="b" data-trivial="0">News</li></ul></section>'
                        page.set_content('<style>'+css+'</style><div id="srcbar"><input type="checkbox" class="srcbox" value="a" checked><input type="checkbox" class="srcbox" value="b" checked></div><button id="trivialToggle">Trivia</button><button id="srcToggle">All</button><span id="artCount"></span><p id="allHidden" hidden></p>'+content+'<script>'+script+'</script>')
                        page.locator('.srcbox[value="b"]').uncheck()
                        page.locator('#trivialToggle').click()
                        self.assertTrue(page.locator('#allHidden').is_visible())
                        self.assertIn('当前筛选',page.locator('#allHidden').inner_text())
                        if layout=='groups':
                            self.assertEqual(page.locator('[data-source="a"] .count').inner_text(),'0')
                            self.assertEqual(page.locator('#artCount').inner_text(),'0')
                        page.locator('#trivialToggle').click()
                        self.assertFalse(page.locator('#allHidden').is_visible())
                        if layout=='groups':
                            self.assertEqual(page.locator('[data-source="a"] .count').inner_text(),'2')
                        page.locator('.srcbox[value="a"]').uncheck()
                        self.assertIn('取消勾选',page.locator('#allHidden').inner_text())
                        page.locator('#srcToggle').click()
                        self.assertFalse(page.locator('#allHidden').is_visible())
                self.assertEqual(errors,[])
            finally:
                browser.close()


if __name__ == '__main__':
    unittest.main()
