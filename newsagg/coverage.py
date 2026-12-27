"""Offline browser audit of generated news and paper links, starting at the homepage."""
from __future__ import annotations

import mimetypes
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

from . import db


def expected_rows(out: Path) -> tuple[list, list]:
    soup = BeautifulSoup((out/'index.html').read_text('utf-8'), 'html.parser')
    stamp = soup.select_one('header [data-utc]')
    if not stamp:
        raise ValueError('首页缺少生成时间，无法确定检查窗口')
    instant = datetime.fromisoformat(stamp['data-utc'])
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)
    def readonly():
        conn = sqlite3.connect(db.DB_PATH.resolve().as_uri()+'?mode=ro', uri=True, factory=db._Connection)
        conn.row_factory = sqlite3.Row
        return conn
    with patch.object(db,'datetime',Clock), patch.object(db,'connect',side_effect=readonly):
        news = [dict(r) for r in db.recent_articles()]
        with db.connect() as conn:
            papers = [dict(r) for r in conn.execute('SELECT * FROM papers WHERE published_at>=?',
                                                  (db.paper_cutoff(),))]
    return news, papers


VISIBLE = """el => {
 if (!el.getClientRects().length) return false;
 for (let p=el;p && p.nodeType===1;p=p.parentElement) {
   const s=getComputedStyle(p);
   if (s.display==='none'||s.visibility==='hidden'||s.visibility==='collapse'||+s.opacity===0) return false;
 }
 return true;
}"""


def launch_browser(pw):
    """Use a headless, ephemeral browser. Never use the user's existing profile."""
    from playwright.sync_api import Error
    preferred = os.environ.get("BRIEFME_BROWSER")
    channels = [preferred] if preferred else (["msedge", "chrome", None] if os.name == "nt" else [None, "chrome"])
    for channel in channels:
        try:
            return pw.chromium.launch(headless=True, channel=channel)
        except Error:
            if channel == channels[-1]:
                raise
            print(f"[browser] {channel or 'chromium'} 启动失败，尝试其他本地浏览器。")


def audit(out: Path, news: list, papers: list, *, check_filters: bool = True) -> dict:
    from playwright.sync_api import sync_playwright
    out = out.resolve()
    errors, seen_links, visited = [], set(), set()
    snapshots = set()
    index_soup = BeautifulSoup((out/'index.html').read_text('utf-8'),'html.parser')
    require_stamp = index_soup.select_one('header [data-utc]') is not None
    origin = 'http://briefme.test/'
    with sync_playwright() as pw:
        browser = launch_browser(pw)
        try:
            context = browser.new_context(service_workers='block')
            context.add_init_script("localStorage.clear();")
            def route(request):
                url = urlsplit(request.request.url)
                path = (out/unquote(url.path.lstrip('/'))).resolve()
                if url.netloc != 'briefme.test' or not path.is_relative_to(out) or not path.is_file():
                    request.abort()
                    if url.netloc == 'briefme.test':
                        errors.append(f'本地资源缺失: {url.path}')
                    return
                request.fulfill(body=path.read_bytes(), content_type=mimetypes.guess_type(str(path))[0] or 'application/octet-stream')
            context.route('**/*',route)
            page = context.new_page()
            page.on('pageerror',lambda error:errors.append(f'页面脚本错误: {error}'))
            todo = ['index.html']
            while todo:
                name = todo.pop()
                if name in visited:
                    continue
                visited.add(name)
                page.goto(origin+name,wait_until='load')
                stamp = page.locator('header [data-utc]').first
                if stamp.count():
                    snapshots.add(stamp.get_attribute('data-utc'))
                elif require_stamp:
                    errors.append(f'{name}: 可达页面缺少生成时间，疑似旧页')
                links = page.locator('a[href]').evaluate_all('''els => {
                    const visible = '''+VISIBLE+''';
                    return els.filter(visible).map(el=>({url:el.href,text:el.textContent.trim()}));
                }''')
                for link in links:
                    url = urlsplit(link['url'])
                    if url.netloc == 'briefme.test':
                        target = unquote(url.path.lstrip('/')) or name
                        path = (out/target).resolve()
                        if not path.is_relative_to(out) or not path.is_file():
                            errors.append(f'{name}: 无效站内链接 {target}')
                        elif path.suffix=='.html':
                            if url.fragment:
                                soup = BeautifulSoup(path.read_text('utf-8'),'html.parser')
                                if not soup.find(id=unquote(url.fragment)):
                                    errors.append(f'{name}: 无效锚点 {target}#{url.fragment}')
                            if target not in visited:
                                todo.append(target)
                    elif link['text'] and url.scheme in {'http','https'}:
                        seen_links.add(link['url'])
                if check_filters:
                    failures = page.evaluate('''() => {
                        const visible = '''+VISIBLE+''';
                        const boxes=[...document.querySelectorAll('.srcbox')], errors=[];
                        if(!boxes.length) return errors;
                        const picks=[...document.querySelectorAll('.pick-item')];
                        if(picks.length && !document.getElementById('pickFilterNote')) errors.push('缺少精选筛选范围说明');
                        function select(value) {
                            boxes.forEach(b=>b.checked=value===null || b.value===value);
                            boxes[0].dispatchEvent(new Event('change',{bubbles:true}));
                        }
                        function check(value, trivia=false) {
                            document.querySelectorAll('.cat-card[data-counts]').forEach(card=>{
                                const counts=JSON.parse(card.dataset.counts);
                                const tcounts=JSON.parse(card.dataset.trivialCounts||'{}');
                                const sum=c=>value===null ? Object.values(c).reduce((a,b)=>a+b,0) : c[value]||0;
                                const total=sum(counts)-(trivia?sum(tcounts):0);
                                const items=[...card.querySelectorAll('li[data-source]')].filter(visible);
                                if(total>0 && (!visible(card)||!items.length)) errors.push('卡片有内容但筛选后不可见: '+value);
                                if(total===0 && visible(card)) errors.push('空卡片未隐藏: '+value);
                                if(items.some(i=>value!==null && i.dataset.source!==value)) errors.push('卡片包含被排除来源');
                                if(trivia && items.some(i=>i.dataset.trivial==='1')) errors.push('琐碎预览未隐藏');
                                const badge=card.querySelector('.count');
                                if(badge && Number(badge.textContent)!==total) errors.push('卡片计数错误');
                            });
                            document.querySelectorAll('article[data-source], [data-src-section]').forEach(el=>{
                                const source=el.dataset.source || el.dataset.srcSection;
                                const expected=(value===null||source===value) && !(trivia && el.dataset.trivial==='1');
                                if(visible(el)!==expected) errors.push('来源区块显隐错误: '+source);
                                if(el.hasAttribute('data-src-section')) el.querySelectorAll('.paper, li[data-trivial]').forEach(it=>{
                                    const shown=expected && !(trivia && it.dataset.trivial==='1');
                                    if(visible(it)!==shown) errors.push('来源区块条目显隐错误: '+source);
                                });
                                if(el.hasAttribute('data-src-section')) {
                                    const badge=el.querySelector('.count');
                                    const count=[...el.querySelectorAll('.paper, li[data-trivial]')].filter(visible).length;
                                    if(badge && Number(badge.textContent)!==count) errors.push('分组计数错误: '+source);
                                }
                            });
                            const empty=document.getElementById('allHidden');
                            const hasResults=[...document.querySelectorAll('.cat-card, article[data-source], [data-src-section] .paper, [data-src-section] li[data-trivial]')].some(visible);
                            if(empty && visible(empty)===hasResults) errors.push('筛选空状态错误');
                            const artCount=document.getElementById('artCount');
                            if(artCount) {
                                const actual=[...document.querySelectorAll('article[data-source], [data-src-section] .paper, [data-src-section] li[data-trivial]')].filter(visible).length;
                                if(Number(artCount.textContent)!==actual) errors.push('筛选总数错误');
                            }
                            if(picks.some(p=>!visible(p))) errors.push('浏览筛选错误地隐藏了五篇精选');
                        }
                        boxes.forEach(b=>{select(b.value);check(b.value)});
                        select('__none__');check('__none__');
                        select(null);check(null);
                        const trivial=document.getElementById('trivialToggle');
                        if(trivial) {
                            trivial.click();check(null,true);
                            boxes.forEach(b=>{select(b.value);check(b.value,true)});
                            select('__none__');check('__none__',true);
                            trivial.click();select(null);check(null);
                        }
                        return errors;
                    }''')
                    errors.extend(f'{name}: {message}' for message in failures)
            if len(snapshots)>1:
                errors.append('可达页面混入不同生成时间的旧页')
            for label, rows in [('新闻',news),('论文',papers)]:
                for row in rows:
                    if row['url'] not in seen_links:
                        errors.append(f"{label}缺少可达且可见的链接: [{row.get('source_name',row.get('journal_name',''))}] {row['title'][:60]} ({row['url']})")
        finally:
            browser.close()
    return {'pages':len(visited), 'visible_urls':len(seen_links), 'errors':list(dict.fromkeys(errors))}
