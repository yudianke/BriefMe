"""逐站抓取器（Phase 7）：给 RSS 坏掉/没有/被 Google News 漏掉的站点用。

每个源注册一个函数，签名 (src: dict, hours: int, stats: dict | None = None) -> list[Article]。
在 sources.yaml 里把 method 设为 `scrape`，fetch.py 就会来这里找同名抓取器。
只取标题 + 链接 + 发布时间（+ 可得的简介），不抓全文。
"""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

from .models import Article

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}

SCRAPERS: dict = {}
SCRAPE_SOURCE_SECONDS = 90.0
ARTICLE_TIMEOUT = 12.0


def _remaining(deadline: float, limit: float = ARTICLE_TIMEOUT) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Scraper source deadline exceeded")
    return min(left, limit)


def register(source_id: str):
    def deco(fn):
        SCRAPERS[source_id] = fn
        return fn
    return deco


def _client(timeout: float = 30.0) -> httpx.Client:
    return httpx.Client(headers=HEADERS, timeout=timeout, follow_redirects=True)


# ---- robots.txt 遵从 ----
# 逐站抓取前先看 robots.txt 是否允许。取不到 robots.txt 时按「允许」处理
# （站点没提供规则），但明确 Disallow 的路径一律不抓。
_ROBOTS: dict[str, object] = {}


def robots_allows(url: str, ua: str = UA) -> bool:
    from urllib.parse import urlsplit
    from urllib.robotparser import RobotFileParser

    parts = urlsplit(url)
    root = f"{parts.scheme}://{parts.netloc}"
    rp = _ROBOTS.get(root)
    if rp is None:
        rp = RobotFileParser()
        try:
            with httpx.Client(headers=HEADERS, timeout=10.0,
                              follow_redirects=True) as c:
                r = c.get(root + "/robots.txt")
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except Exception:
            rp.parse([])          # 拿不到就视为无限制
        _ROBOTS[root] = rp
    try:
        return rp.can_fetch(ua, url)
    except Exception:
        return True


def _get(c: httpx.Client, url: str, tries: int = 3, *, deadline: float,
         timeout: float = ARTICLE_TIMEOUT, **kw):
    """带重试的 GET。全部失败则抛出，由调用方决定是否记录。

    抓取前先查 robots.txt；被明确禁止的路径直接放弃，不做重试。
    """
    _remaining(deadline)
    if not robots_allows(url):
        raise PermissionError(f"robots.txt 不允许抓取：{url}")
    last = None
    for i in range(tries):
        try:
            r = c.get(url, timeout=_remaining(deadline, timeout), **kw)
            r.raise_for_status()
            return r
        except (TimeoutError, httpx.TimeoutException):
            raise  # A slow host must not consume the whole source budget with retries.
        except httpx.HTTPStatusError as e:
            if e.response.status_code < 500:
                raise
            last = e
        except Exception as e:
            last = e
    raise last


def _mk(src: dict, title: str, url: str, dt: datetime, excerpt: str = "") -> Article:
    return Article(
        source=src["id"], source_name=src["name"], region=src["region"],
        title=title.strip(), url=url, lang=src["lang"],
        published_at=dt.astimezone(timezone.utc).isoformat(),
        excerpt=excerpt.strip()[:300],
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


# ---------------------------------------------------------------- 参考消息
# 站点是 SPA，但有公开的频道 JSON 接口：/json/channel/{频道}/list.json
CKXX_CHANNELS = ["yaowen", "gj", "zhongguo", "junshi", "kejiyy", "guandian"]
CKXX_BASE = "https://www.cankaoxiaoxi.com/json/channel/{}/list.json"


@register("cankaoxiaoxi")
def cankaoxiaoxi(src: dict, hours: int, stats: dict | None = None) -> list[Article]:
    from . import health
    stats = stats if stats is not None else {}
    stats.update(complete=True, raw_count=0)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    deadline = time.monotonic() + SCRAPE_SOURCE_SECONDS
    out, seen, failed = [], set(), []

    # 该站单次请求要 30~50 秒，串行 6 个频道会长达数分钟，故并发拉取。
    def grab(ch: str):
        try:
            with _client(timeout=60.0) as c:
                r = _get(c, CKXX_BASE.format(ch), tries=2, deadline=deadline, timeout=60.0,
                         params={"_t": int(datetime.now().timestamp() * 1000)})
            payload = r.json()
            if not isinstance(payload, dict) or not isinstance(payload.get('list'), list):
                raise ValueError('Missing article list')
            return ch, payload['list']
        except Exception as e:
            return ch, e

    with ThreadPoolExecutor(max_workers=len(CKXX_CHANNELS)) as ex:
        results = list(ex.map(grab, CKXX_CHANNELS))

    for ch, items in results:
        if isinstance(items, Exception):
            failed.append(f"{ch}({type(items).__name__})")
            health.issue(stats, items, CKXX_BASE.format(ch), "channel")
        else:
            stats["raw_count"] += len(items)
            for raw in items:
                try:
                    # 结构为 {"list":[{"data":{...}}]}，文章字段在内层 data 里
                    it = raw.get("data") if isinstance(raw.get("data"), dict) else raw
                    url, title = (it.get("url") or "").strip(), (it.get("title") or "").strip()
                    ts = it.get("publishTime") or it.get("lastpublishTime") or ""
                    if not (url and title and ts) or url in seen:
                        continue
                    try:  # 接口给的是北京时间，无时区标记
                        dt = dateparser.parse(ts).replace(tzinfo=timezone(timedelta(hours=8)))
                    except (ValueError, OverflowError) as error:
                        raise ValueError("Invalid article date") from error
                    if dt < cutoff:
                        continue
                    seen.add(url)
                    out.append(_mk(src, title, url, dt, it.get("description") or ""))
                except (AttributeError, TypeError, ValueError, OverflowError) as error:
                    health.issue(stats, error, CKXX_BASE.format(ch), 'channel_entry')
                    stats['entries_failed'] = stats.get('entries_failed', 0) + 1
    stats.update(requests_ok=len(CKXX_CHANNELS)-len(failed), requests_failed=len(failed))
    if failed:
        print(f"    [参考消息] {len(failed)}/{len(CKXX_CHANNELS)} 个频道拉取失败：{', '.join(failed)}")
    return out


# ---------------------------------------------------------------- 联合早报
# 列表页是服务端渲染的：标题在 <a aria-label="...">，链接形如 /news/china/story20260815-xxxx。
# 列表页不带具体时刻，故对候选文章各取一次页面里的 datePublished。
ZAOBAO_LISTS = [
    "https://www.zaobao.com.sg/realtime/china",
    "https://www.zaobao.com.sg/realtime/world",
    "https://www.zaobao.com.sg/realtime/finance",
]
ZB_LINK = re.compile(r'(?:https://www\.zaobao\.com\.sg)?'
                     r'(/(?:news|finance|realtime)/(?:[\w-]+/)*story(\d{8})-\d+)(?:[?#].*)?$')
ZB_TIME = re.compile(r'"datePublished"\s*:\s*"([^"]+)"')
ZB_MAX = 60  # 单次最多解析的文章数，避免请求过多


@register("zaobao")
def zaobao(src: dict, hours: int, stats: dict | None = None) -> list[Article]:
    from . import health
    stats = stats if stats is not None else {}
    stats.update(complete=True, raw_count=0)
    now = datetime.now(timezone.utc)
    deadline = time.monotonic() + SCRAPE_SOURCE_SECONDS
    cutoff = now - timedelta(hours=hours)
    local_zone = timezone(timedelta(hours=8))
    first_day = cutoff.astimezone(local_zone).date()
    last_day = now.astimezone(local_zone).date()
    valid_days = {(first_day + timedelta(days=d)).strftime("%Y%m%d")
                  for d in range((last_day - first_day).days + 1)}

    cand: dict[str, str] = {}   # url -> title
    with _client(timeout=ARTICLE_TIMEOUT) as c:
        for lu in ZAOBAO_LISTS:
            try:
                _remaining(deadline)
                response = c.get(lu)
                if getattr(response, 'status_code', 200) >= 400:
                    response.raise_for_status()
                # Finance links may use /finance/ instead of /news/. Attribute
                # order and quoting are not part of an HTML anchor's semantics.
                matches = []
                for link in BeautifulSoup(response.text, 'html.parser').select('a[href]'):
                    match = ZB_LINK.fullmatch(link['href'])
                    title = (link.get('aria-label') or link.get_text(' ', strip=True)).strip()
                    if match and 6 <= len(title) <= 120:
                        matches.append((title, *match.groups()))
                if not matches:
                    raise ValueError('No recognized article links on listing page')
                stats['raw_count'] += len(matches)
            except Exception as error:
                health.issue(stats, error, lu, 'listing')
                continue
            for title, path, day in matches:
                if day in valid_days:
                    cand.setdefault("https://www.zaobao.com.sg" + path, title)

    errors: list[str] = []

    def one(item):
        url, title = item
        try:
            with _client(timeout=_remaining(deadline)) as c:
                response = c.get(url)
                if getattr(response, 'status_code', 200) >= 400:
                    response.raise_for_status()
                m = ZB_TIME.search(response.text)
            if not m:
                raise ValueError("No datePublished on article page")
            dt = dateparser.parse(m.group(1))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
            return _mk(src, title, url, dt) if dt >= cutoff else None
        except Exception as e:
            errors.append(type(e).__name__)
            health.issue(stats, e, url, "article")
            return None

    stats['candidates'] = len(cand)
    if len(cand) > ZB_MAX:
        health.issue(stats, RuntimeError(f'Candidate cap {ZB_MAX}/{len(cand)}'), stage='limit')
    # 并发别开太大，避免被站点限流
    with ThreadPoolExecutor(max_workers=4) as ex:
        out = [a for a in ex.map(one, list(cand.items())[:ZB_MAX]) if a]
    if not out and errors:
        from collections import Counter
        print(f"    [zaobao] {len(cand)} 个候选全部失败：{dict(Counter(errors))}")
    return out


# ---------------------------------------------------------------- 南方周末
# 无 RSS，Google News 也只收到「关于我们」这类栏目页，故直接解析列表页。
# 列表页不带时间，时间在文章页的 <span class="nfzm-content__publish" data-time="...">。
NFZM_BASE = "https://www.infzm.com"
NFZM_LISTS = [
    "https://www.infzm.com/",
    "https://www.infzm.com/topics/t995.html",   # 快讯
    "https://www.infzm.com/topics/t998.html",   # 推荐
    "https://www.infzm.com/topics/t1012.html",  # 动静
    "https://www.infzm.com/topics/t202.html",   # 深度
]
NFZM_TIME = re.compile(r'class="nfzm-content__publish"\s+data-time="([^"]+)"')
NFZM_MAX = 80          # 单次最多核对的文章数
CN_TZ = timezone(timedelta(hours=8))


@register("nanfangzhoumo")
def nanfangzhoumo(src: dict, hours: int, stats: dict | None = None) -> list[Article]:
    from . import health
    stats = stats if stats is not None else {}
    stats.update(complete=True, raw_count=0)

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    deadline = time.monotonic() + SCRAPE_SOURCE_SECONDS
    cand: dict[str, str] = {}   # url -> title

    with _client() as c:
        for lu in NFZM_LISTS:
            try:
                soup = BeautifulSoup(_get(c, lu, deadline=deadline).text, "html.parser")
                links = soup.select('a[href*="/contents/"]')
                if not links:
                    raise ValueError('No recognized article links on listing page')
                stats['raw_count'] += len(links)
            except Exception as error:
                health.issue(stats, error, lu, 'listing')
                continue
            for a in links:
                href = a.get("href", "")
                m = re.match(r"^(/contents/\d+)", href)
                if not m:
                    continue
                # 标题在 *__title 子元素里；整段 a.get_text() 会把摘要也粘进来
                el = a.select_one('[class*="__title"]') or a.find(["h1", "h2", "h3", "h4"])
                title = re.sub(r"\s+", " ", (el or a).get_text(strip=True)).strip()
                if len(title) < 6:
                    continue
                cand.setdefault(NFZM_BASE + m.group(1), title)

    errors: list[str] = []

    def one(item):
        url, title = item
        try:
            with _client(timeout=_remaining(deadline)) as c:
                html = _get(c, url, tries=2, deadline=deadline).text
                m = NFZM_TIME.search(html)
            stamp = m.group(1) if m else None
            if not stamp:
                # Allow new attributes or reordered classes. Only accept an
                # explicit publication timestamp, never the current time.
                node = BeautifulSoup(html, "html.parser").select_one(
                    '.nfzm-content__publish[data-time], meta[property="article:published_time"]')
                if node:
                    stamp = node.get('data-time') or node.get('content')
            if not stamp:
                raise ValueError("No data-time on article page")
            dt = dateparser.parse(stamp)
            if dt.tzinfo is None:       # 站点给的是北京时间
                dt = dt.replace(tzinfo=CN_TZ)
            return _mk(src, title, url, dt) if dt >= cutoff else None
        except Exception as e:
            errors.append(type(e).__name__)
            health.issue(stats, e, url, "article")
            return None

    stats['candidates'] = len(cand)
    if len(cand) > NFZM_MAX:
        health.issue(stats, RuntimeError(f'Candidate cap {NFZM_MAX}/{len(cand)}'), stage='limit')
    with ThreadPoolExecutor(max_workers=5) as ex:
        out = [a for a in ex.map(one, list(cand.items())[:NFZM_MAX]) if a]
    if not out and errors:
        from collections import Counter
        print(f"    [nanfangzhoumo] {len(cand)} 个候选全部失败：{dict(Counter(errors))}")
    return out
