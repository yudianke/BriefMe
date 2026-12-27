"""I01-I03 fixed fixtures: rendered reachability, visibility and durable fetch diagnostics."""
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from newsagg import coverage, db, fetch, health, journals, render, scrapers
from newsagg.models import Article
from tools import check_coverage


class CoverageBrowserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)
        self.news = [{'url':'https://news.test/story','title':'News','source_name':'Test'}]
        self.papers = [{'url':'https://doi.org/10.test/paper','title':'Paper','journal_name':'Journal'}]

    def write(self, name, text):
        (self.out/name).write_text(text,encoding='utf-8')

    def test_comment_substring_hidden_link_and_unreachable_old_page_cannot_pass(self):
        url=self.news[0]['url']
        self.write('index.html',f'''<!doctype html><style>.masked{{display:none}}</style>
            <!-- {url} --> <script>var raw="{url}";</script>
            <div hidden><a href="{url}">Hidden</a></div>
            <a class="masked" href="{url}">CSS hidden</a>''')
        self.write('old.html',f'<a href="{url}">Unreachable old result</a>')
        result=coverage.audit(self.out,self.news,[])
        self.assertEqual(result['pages'],1)
        self.assertTrue(any('新闻缺少' in e for e in result['errors']))

    def test_visible_navigation_reaches_both_news_and_papers(self):
        self.write('index.html','<a href="news.html">News</a><a href="papers.html">Papers</a>')
        self.write('news.html',f'<a href="{self.news[0]["url"]}">News</a>')
        self.write('papers.html',f'<a href="{self.papers[0]["url"]}">Paper</a>')
        result=coverage.audit(self.out,self.news,self.papers)
        self.assertEqual(result['pages'],3)
        self.assertEqual(result['errors'],[])

    def test_missing_paper_and_bad_internal_anchor_are_reported(self):
        self.write('index.html',f'<a href="{self.news[0]["url"]}">News</a><a href="#missing">Bad</a>')
        errors=coverage.audit(self.out,self.news,self.papers)['errors']
        self.assertTrue(any('论文缺少' in e for e in errors))
        self.assertTrue(any('无效锚点' in e for e in errors))

    def test_source_filter_breakage_is_reported_even_when_default_links_exist(self):
        self.write('index.html',f'''<div id="srcbar"><input class="srcbox" value="a" checked>
            <input class="srcbox" value="b" checked></div>
            <article data-source="a"><a href="{self.news[0]['url']}">News</a></article>''')
        result=coverage.audit(self.out,self.news,[])
        self.assertTrue(any('显隐错误' in e for e in result['errors']))

    def test_stale_reachable_page_is_reported(self):
        self.write('index.html','<header><time data-utc="2026-09-07T12:00:00+00:00"></time></header><a href="old.html">Old</a>')
        self.write('old.html',f'<header><time data-utc="2026-09-06T12:00:00+00:00"></time></header><a href="{self.news[0]["url"]}">News</a>')
        self.assertTrue(any('旧页' in e for e in coverage.audit(self.out,self.news,[])['errors']))

    def test_empty_sample_is_not_reported_as_full_coverage(self):
        (self.out/'output').mkdir()
        (self.out/'output/index.html').write_text('No sample',encoding='utf-8')
        buffer=io.StringIO()
        with patch.object(check_coverage,'ROOT',self.out), patch.object(coverage,'expected_rows',return_value=([],[])), contextlib.redirect_stdout(buffer):
            self.assertEqual(check_coverage.main(),2)
        self.assertNotIn('100%',buffer.getvalue().split('不计算')[0])
        self.assertNotIn('[OK]',buffer.getvalue())


class SourceHealthTests(unittest.TestCase):
    def setUp(self):
        self.stack=contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        tmp=self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root=Path(tmp)
        self.patch(db,'DB_PATH',new=self.root/'news.db')
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        db.init()
        self.source={'id':'fixture','name':'Fixture','region':'world','lang':'en','method':'rss','feeds':['https://feed.test/rss']}

    def patch(self,obj,name,**kwargs):
        return self.stack.enter_context(patch.object(obj,name,**kwargs))

    def test_success_empty_partial_error_and_skip_preserve_history_and_last_success(self):
        self.patch(db,'utc_now',return_value='2026-09-07T12:00:00+00:00')
        health.record('news',self.source,db.utc_now(),{'complete':True},fetched=2,inserted=0)
        last=health.latest()[0]['last_success_at']
        self.patch(db,'utc_now',return_value='2026-09-07T13:00:00+00:00')
        health.record('news',self.source,db.utc_now(),{'complete':False,'raw_count':2},fetched=1)
        self.assertEqual(health.latest()[0]['last_success_at'],last)
        error=HTTPError('https://x.test/?api_key=secret',503,'Unavailable',{},None)
        self.addCleanup(error.close)
        health.record('news',self.source,db.utc_now(),error=error)
        health.record('news',self.source,db.utc_now(),skipped='test_skip')
        rows=health.history('news','fixture')
        self.assertEqual([r['status'] for r in rows],['skipped','error','partial','success'])
        self.assertIsNone(rows[0]['fetched_count'])
        health.record('news',self.source,db.utc_now(),{'complete':True},fetched=0)
        self.assertEqual(health.latest()[0]['status'],'empty')
        self.assertNotEqual(health.latest()[0]['last_success_at'],last)
        self.assertEqual(health.history('news','fixture')[2]['details']['errors'][0]['http_status'],503)

    def test_rss_partial_http_failure_keeps_good_feed_and_records_failure(self):
        now=datetime.now(timezone.utc)
        entry={'title':'A valid news headline','link':'https://news.test/story','published':now.isoformat()}
        src={**self.source,'feeds':['https://feed.test/good','https://feed.test/bad']}
        self.patch(fetch,'load_sources',return_value=[src])
        good={'version':'rss20','entries':[entry],'status':200}
        from feedparser import FeedParserDict
        self.patch(fetch.feedparser,'parse',side_effect=[FeedParserDict(good),FeedParserDict(status=503,entries=[])])
        fetch.run(skip_probe=True)
        row=health.latest()[0]
        self.assertEqual((row['status'],row['fetched_count'],row['inserted_count']),('partial',1,1))
        self.assertEqual(row['details']['errors'][0]['http_status'],503)
        self.assertFalse(row['last_success_at'])

    def test_rss_valid_empty_differs_from_unrecognized_or_broken_payload(self):
        from feedparser import FeedParserDict
        parser=self.patch(fetch.feedparser,'parse')
        for reply,complete in [(dict(version='rss20',entries=[]),True),
                               (dict(entries=[]),False),
                               (dict(version='rss20',entries=[],bozo=True,bozo_exception=ValueError('Malformed XML')),False)]:
            parser.return_value=FeedParserDict(reply);stats={}
            self.assertEqual(fetch.fetch_source(self.source,48,stats),[])
            self.assertEqual(stats['complete'],complete)

    def test_bad_rss_entries_keep_valid_neighbors_and_report_parse_failure(self):
        from feedparser import FeedParserDict
        entry={'title':'Valid headline','link':'https://news.test/ok','published':datetime.now(timezone.utc).isoformat()}
        self.patch(fetch.feedparser,'parse',return_value=FeedParserDict(version='rss20',entries=[7,entry,{**entry,'link':'https://news.test/bad','published':'broken'}]))
        stats={};rows=fetch.fetch_source(self.source,48,stats)
        self.assertEqual([r.url for r in rows],['https://news.test/ok'])
        self.assertFalse(stats['complete'])
        self.assertEqual(stats['entries_failed'],2)

    def test_crossref_malformed_later_page_preserves_first_page(self):
        now=datetime.now(timezone.utc)
        entry={'title':['Valid research'],'DOI':'10.test/paper','published':{'date-parts':[[now.year,now.month,now.day]]}}
        self.patch(journals,'_get_json',side_effect=[{'message':{'items':[entry],'total-results':2,'next-cursor':'page2'}}, {'message':{'unexpected':'response'}}])
        stats={};rows=journals.fetch_journal({**self.source,'issn':'test','discipline':'science'},90,stats)
        self.assertEqual(len(rows),1)
        self.assertFalse(stats['complete'])
        self.assertEqual(stats['errors'][0]['stage'],'crossref_page')

    def test_crossref_bad_entry_keeps_valid_paper_and_cannot_mark_complete(self):
        now=datetime.now(timezone.utc)
        entry={'title':['Valid research'],'DOI':'10.test/paper','published':{'date-parts':[[now.year,now.month,now.day]]}}
        self.patch(journals,'_get_json',return_value={'message':{'items':[7,entry],'total-results':2}})
        stats={};rows=journals.fetch_journal({**self.source,'issn':'test','discipline':'science'},90,stats)
        self.assertEqual(len(rows),1)
        self.assertFalse(stats['complete'])
        self.assertEqual(stats['entries_failed'],1)

    def test_source_counts_distinguish_repeat_fetch_and_reading_window(self):
        now=datetime.now(timezone.utc).isoformat()
        article=Article(source='fixture',source_name='Fixture',region='world',lang='en',title='Valid headline',url='https://news.test/ok',published_at=now,fetched_at=now)
        for expected_new in (1,0):
            inserted=db.upsert_articles([article])
            health.record('news',self.source,now,{'complete':True,'raw_count':3},fetched=1,inserted=inserted)
            row=health.latest()[0]
            self.assertEqual((row['status'],row['fetched_count'],row['inserted_count'],row['window_count'],row['raw_count']),('success',1,expected_new,1,3))

    def test_journal_config_failure_does_not_break_news_status_render(self):
        self.patch(fetch,'load_sources',return_value=[self.source])
        self.patch(journals,'load_journals',side_effect=ValueError('Invalid journal config'))
        self.patch(render,'OUT',new=self.root/'output')
        self.patch(render,'LOGOS',new=self.root/'no-logos')
        health.record('journal',self.source,db.utc_now(),error=TimeoutError('Old timeout'))
        render.render()
        self.assertIn('Old timeout',(render.OUT/'source-status.html').read_text('utf-8'))
        self.assertTrue((render.OUT/'index.html').exists())

    def test_crossref_http_error_survives_retries_and_successful_later_run(self):
        err=HTTPError('https://api.crossref.org/journals/test/works?token=secret',429,'Limited',{},None)
        self.addCleanup(err.close)
        self.patch(journals.urllib.request,'urlopen',side_effect=err)
        self.patch(journals.time,'sleep')
        details=[]
        self.assertIsNone(journals._get_json('https://api.crossref.org/journals/test/works?token=secret',diagnostics=details))
        self.assertEqual(len(details),3)
        self.assertEqual(details[0]['http_status'],429)
        self.assertNotIn('secret',json.dumps(details))
        health.record('journal',self.source,db.utc_now(),{'complete':False,'errors':details})
        health.record('journal',self.source,db.utc_now(),{'complete':True},fetched=10)
        self.assertEqual(health.history('journal','fixture')[1]['details']['errors'][0]['http_status'],429)

    def test_cankaoxiaoxi_partial_channels_are_not_success(self):
        src={**self.source,'id':'cankaoxiaoxi','method':'scrape'}
        self.patch(scrapers,'CKXX_CHANNELS',new=['good','bad'])
        client=MagicMock();client.__enter__.return_value=client
        self.patch(scrapers,'_client',return_value=client)
        def response(c,url,**kwargs):
            if '/bad/' in url:raise TimeoutError('Fixture timeout')
            return SimpleNamespace(json=lambda:{'list':[]})
        self.patch(scrapers,'_get',side_effect=response)
        stats={};fetch.fetch_source(src,48,stats)
        self.assertFalse(stats['complete'])
        self.assertEqual(stats['requests_failed'],1)
        self.assertEqual(stats['errors'][0]['stage'],'channel')

    def test_state_page_renders_old_failure_after_recovery(self):
        self.patch(fetch,'load_sources',return_value=[self.source])
        self.patch(journals,'load_journals',return_value=([],[]))
        self.patch(render,'OUT',new=self.root/'output')
        self.patch(render,'LOGOS',new=self.root/'no-logos')
        health.record('news',self.source,db.utc_now(),error=TimeoutError('Earlier timeout'))
        health.record('news',self.source,db.utc_now(),{'complete':True},fetched=2)
        render.render()
        text=(render.OUT/'source-status.html').read_text('utf-8')
        self.assertIn('Earlier timeout',text)
        self.assertIn('最后完整成功',text)
        self.assertIn('source-status.html',(render.OUT/'index.html').read_text('utf-8'))


if __name__=='__main__':
    unittest.main()
