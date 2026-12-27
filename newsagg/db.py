"""SQLite 读写、去重，以及**统一的滚动窗口**查询层（窗口长度见 models.WINDOW_HOURS）。

新闻首页、分类与 AI 输入只用滚动窗口内已发布的报道。
显式历史回看、同题追踪和本地检索可读取更早记录。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import DDL, SOURCE_WINDOW_HOURS, WINDOW_HOURS, Article

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "news.db"


# Only set while rendering a local copy for the offline preview.
snapshot_time: datetime | None = None


def _now() -> datetime:
    return snapshot_time or datetime.now(timezone.utc)


class _Connection(sqlite3.Connection):
    """Commit/rollback on context exit, then release the database file handle."""

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # timeout：抓取阶段是多线程并发的，各线程会各自写 dropped_titles。
    # SQLite 同一时刻只允许一个写者，撞上时默认立刻抛 "database is locked"；
    # 给 10 秒等待窗口即可，这些写入都极小，实际几乎不会等到。
    conn = sqlite3.connect(DB_PATH, timeout=10.0, factory=_Connection)
    conn.row_factory = sqlite3.Row
    return conn


# 轻量迁移表：老库缺哪列就补哪列（DDL 里的 CREATE TABLE IF NOT EXISTS 只对新库生效，
# 已存在的表不会自动长出新列，所以每次加列都要在这里登记一条）。
_MIGRATIONS = {
    "articles":  {"title_zh": "TEXT DEFAULT ''", "title_en": "TEXT DEFAULT ''",
                  "trivial": "INTEGER DEFAULT 0", "updated_at": "TEXT NOT NULL DEFAULT ''",
                  "last_seen_at": "TEXT NOT NULL DEFAULT ''"},
    "summaries": {"ai_text_en": "TEXT DEFAULT ''", "invalidated_at": "TEXT NOT NULL DEFAULT ''"},
    "events":    {"title_en": "TEXT DEFAULT ''", "summary_en": "TEXT DEFAULT ''"},
    "article_categories": {"classified_at": "TEXT NOT NULL DEFAULT ''"},
}


def init() -> None:
    with connect() as conn:
        conn.executescript(DDL)
        for table, cols in _MIGRATIONS.items():
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for col, decl in cols.items():
                if col not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        # 旧库没有分类时间，不能假定旧纪要已看过这些分类。只回填一次，
        # 让仍在窗口内的分类下一轮重新汇总；不删除旧纪要，失败时仍可保留。
        conn.execute(
            "UPDATE article_categories SET classified_at=? WHERE classified_at=''",
            (utc_now(),),
        )
        # 精确清理已确认的站点通用说明；不猜测或删除真实新闻节选。
        from .content import GOOGLE_NEWS_DESCRIPTION
        conn.execute("UPDATE articles SET excerpt='', updated_at=? WHERE lower(trim(excerpt))=?",
                     (utc_now(), GOOGLE_NEWS_DESCRIPTION.lower()))


def window_cutoff(hours: int = WINDOW_HOURS) -> str:
    """滚动窗口起点（UTC ISO8601）。所有查询共用同一口径。"""
    return (_now() - timedelta(hours=hours)).isoformat()


def _window_sql(hours: int = WINDOW_HOURS, alias: str = "") -> tuple[str, list]:
    """窗口条件片段 + 参数。个别源用更长的窗口，见 models.SOURCE_WINDOW_HOURS。

    抽出来是因为「窗口内」这个条件散落在八处查询里，逐个改必然漏掉一两个，
    而漏掉的那个会让放宽窗口的源在某一环节凭空消失（比如没被分类，于是进不了分类页）。

    两条硬性约束：
      - **只放宽、不收紧**：用 OR 拼接，某源即便配了比默认更短的窗口也不会被截掉；
      - **自带最外层括号**：调用处多为 `WHERE region=? AND <此片段>`，
        少了括号 OR 会吃掉前面的 region 条件，把别的地区漏进来。
    """
    p = f"{alias}." if alias else ""
    sql = f"({p}published_at >= ?"
    params: list = [window_cutoff(hours)]
    for sid, h in SOURCE_WINDOW_HOURS.items():
        if h <= hours:            # 不比默认窗口长就没必要加分支
            continue
        sql += f" OR ({p}source = ? AND {p}published_at >= ?)"
        params += [sid, window_cutoff(h)]
    # 包括放宽窗口的媒体在内，未来新闻仅留库，不进入页面或 AI 输入。
    # 不提前放行：到达媒体标注的发布时间后，会自然进入滚动窗口。
    params.append(utc_now())
    return "(" + sql + f") AND {p}published_at <= ?)", params


def utc_now() -> str:
    return _now().isoformat()


def today_key() -> str:
    return _now().date().isoformat()


DUP_WINDOW_HOURS = 18
"""同源同标题、且发布时间相差在此以内 -> 判为**同一篇被重复抓取**，不入库。

为什么需要：Google News 把 `when:1d`/`when:2d`/… 的查询扩展当成不同请求，同一篇文章
在不同查询下会拿到**不同的跳转 URL**，于是 `sha1(url)` 算出不同 id，同一篇被当成
两三篇入库，各自翻译、各自分类、页面上重复显示。实测全库 5953 篇里有 231 篇这种冗余。

fetch 那边的 `seen` 集合拦不住：它按 link 去重，而 link 每次都不同；且实测 67 组重复里
有 52 组是**跨次抓取**产生的，只有在入库这一层拦才兜得住。

18 小时这个值是照实测数据选的，不是拍脑袋——把全库同源同标题的相邻发布时间差排出来：

    ≤ 4.84h        231 对   全是重复抓取
    6.26 – 17.62h   13 对   仍是重复抓取（Natalie Harp 14.16h、West Bank 那篇 17.62h）
    ≥ 23.33h        17 对   **真·不同篇**：今日重点关注 / 昨夜今晨重大事件汇总 / 美股收跌
                            这类每日专栏，标题天天一样但确实是不同的两期

真专栏最小间隔 23.76h，重复抓取最大 17.62h，中间有 6 小时空档，18h 落在空档里，
距最近的真专栏还有 5.7h 余量（约等于一天周期的 75%，够专栏发稿时间漂移）。
调大到 24h 就会把每日专栏的相邻两期误杀掉——这是这个常量的硬上限。
"""

# 留档时写死这一个字符串，**不要**把具体 id 或时间差拼进去。
# dropped_by_pattern() 是按「该规则拦了多少条」升序排的，只命中一两条的规则排在最前面
# 以便复查误杀；若每条 pattern 都不同，几百条去重记录就会各自变成「只拦了 1 条的规则」
# 涌到复查列表最前面，把真正需要人看的垃圾标题规则挤到后面去。
_DUP_PATTERN = f"<重复抓取：同源同标题且发布时间相差 <{DUP_WINDOW_HOURS}h>"


def _invalidate_briefs(conn, article_id: str, region: str, changed_at: str) -> None:
    # Keep the original generation time and text so a failed refresh remains reviewable.
    conn.execute("""UPDATE summaries SET invalidated_at=? WHERE region=? AND category IN
                    (SELECT category FROM article_categories WHERE article_id=?)""",
                 (changed_at, region, article_id))


def upsert_articles(articles: list[Article]) -> int:
    """按 id(url 哈希) 去重插入，返回新增条数。

    除了 id 去重，还会拦掉「同源同标题且发布时间相近」的重复抓取，见 DUP_WINDOW_HOURS。
    被拦的一律留档到 dropped_titles，供事后复查误杀。
    """
    init()
    inserted = 0
    dup_hit: list[dict] = []
    with connect() as conn:
        for a in articles:
            from .content import clean_news_excerpt
            a.excerpt = clean_news_excerpt(a.excerpt)
            old = conn.execute("SELECT * FROM articles WHERE id=?", (a.id,)).fetchone()
            if old:
                excerpt = a.excerpt or clean_news_excerpt(old["excerpt"])
                identity_changed = any(old[k] != getattr(a, k) for k in ("title", "lang", "region"))
                changed = identity_changed or old["published_at"] != a.published_at or old["excerpt"] != excerpt
                classification_changed = identity_changed or old["excerpt"] != excerpt
                now = utc_now()
                if changed:
                    _invalidate_briefs(conn, a.id, old["region"], now)
                conn.execute(
                    """UPDATE articles SET source=?,source_name=?,region=?,title=?,lang=?,
                       published_at=?,excerpt=?,last_seen_at=?,updated_at=?,
                       title_zh=CASE WHEN ? THEN '' ELSE title_zh END,
                       title_en=CASE WHEN ? THEN '' ELSE title_en END,
                       trivial=CASE WHEN ? THEN 0 ELSE trivial END WHERE id=?""",
                    (a.source,a.source_name,a.region,a.title,a.lang,a.published_at,excerpt,
                     a.fetched_at or now, now if changed else old["updated_at"],
                     identity_changed,identity_changed,classification_changed,a.id))
                if classification_changed:
                    conn.execute("DELETE FROM article_categories WHERE article_id=?", (a.id,))
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='trivial_judged'").fetchone():
                        conn.execute("DELETE FROM trivial_judged WHERE article_id=?", (a.id,))
                continue
            # 同 URL 已在上面走更新；这里只留档「不同 URL、同源同标题」的重复。
            # 同一次调用里的多条共用这个 connection，SQLite 看得见自己刚插入、尚未提交
            # 的行，所以同一批内的重复也会被后一条的这次查询命中。
            if conn.execute(
                """SELECT 1 FROM articles
                   WHERE source=? AND title=? AND id<>?
                     AND ABS(julianday(published_at) - julianday(?)) * 24 <= ?
                   LIMIT 1""",
                (a.source, a.title, a.id, a.published_at, DUP_WINDOW_HOURS),
            ).fetchone():
                dup_hit.append({"id": a.id, "source": a.source, "source_name": a.source_name,
                                "title": a.title, "url": a.url, "pattern": _DUP_PATTERN})
                continue
            cur = conn.execute(
                """INSERT OR IGNORE INTO articles
                   (id, source, source_name, region, title, url, lang, published_at, excerpt, fetched_at, last_seen_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (a.id, a.source, a.source_name, a.region, a.title, a.url,
                 a.lang, a.published_at, a.excerpt, a.fetched_at, a.fetched_at),
            )
            inserted += cur.rowcount
    record_dropped(dup_hit)
    return inserted


# ---------- 统一的窗口内查询 ----------

def recent_articles(hours: int = WINDOW_HOURS, region: str | None = None,
                    limit: int | None = None) -> list[sqlite3.Row]:
    """窗口内文章，按发布时间从新到旧。"""
    wsql, params = _window_sql(hours)
    sql = f"SELECT * FROM articles WHERE {wsql}"
    if region:
        sql += " AND region = ?"
        params.append(region)
    sql += " ORDER BY published_at DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with connect() as conn:
        return conn.execute(sql, params).fetchall()


def recent_by_category(region: str, category: str,
                       hours: int = WINDOW_HOURS, limit: int | None = None) -> list[sqlite3.Row]:
    """窗口内某地区某分类的文章，从新到旧。"""
    wsql, wparams = _window_sql(hours, "a")
    sql = f"""SELECT a.* FROM articles a
             JOIN article_categories c ON c.article_id = a.id
             WHERE a.region=? AND c.category=? AND {wsql}
             ORDER BY a.published_at DESC"""
    params: list = [region, category, *wparams]
    if limit:
        sql += f" LIMIT {int(limit)}"
    with connect() as conn:
        return conn.execute(sql, params).fetchall()


def category_counts(region: str, hours: int = WINDOW_HOURS) -> dict[str, int]:
    """窗口内各分类计数（用于分类网格）。"""
    wsql, wparams = _window_sql(hours, "a")
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT c.category cat, COUNT(*) n FROM articles a
               JOIN article_categories c ON c.article_id = a.id
               WHERE a.region=? AND {wsql}
               GROUP BY c.category""",
            (region, *wparams),
        ).fetchall()
    return {r["cat"]: r["n"] for r in rows}


RESUMMARIZE_RATIO = 0.05   # 新增文章占比低于此值就不重算纪要


def summaries_todo(hours: int = WINDOW_HOURS) -> list[tuple[str, str]]:
    """需要生成或**重写**纪要的 (region, category)。

    两种情况要写：
      1. 还没写过；
      2. 写过，但之后新抓到或新归入该分类的文章已占 RESUMMARIZE_RATIO 以上。

    第 2 条是必要的：纪要按日期缓存，而文章窗口是滚动的，两者口径不同。
    同一天内文章可以整批换掉——早上的稿子滚出窗口、新稿子进来——若只看
    「今天写过没有」，纪要就会一直停在当天第一次运行时的素材上。
    同时比较 fetched_at 与 classified_at：文章可能先抓到、之后才分类成功，
    只有进入该分类之后才能被它的纪要看到，不能仅凭抓取时间判断。

    但也不能一有新稿就重写：汇总是整条流水线里最贵的一步，一天里多跑几次
    会反复烧额度，而多出三五篇通常改变不了纪要的内容。因此加一个比例门槛，
    只有素材确实换掉一部分才值得重写。
    """
    init()  # 单独重跑纪要或 manual 时也能迁移已有数据库。
    wsql, wparams = _window_sql(hours, "a")
    with connect() as conn:
        # 取每个分类**最近一次**纪要，而不是「今天的」。
        # 纪要的 date 是 UTC 日历日，内容窗口却是滚动的：若按日期查，
        # UTC 零点一过所有纪要就集体「消失」，阈值失去意义、当天第一次运行必然
        # 全量重算。对 UTC+8 用户那是每天早上 8 点。改看 generated_at 之后，
        # 是否重写只取决于素材换了多少，与日历翻页无关。
        done = {(r["region"], r["category"]): r["generated_at"] for r in conn.execute(
            """SELECT region, category, MAX(generated_at) AS generated_at
               FROM summaries GROUP BY region, category""")}
        invalidated = {(r["region"], r["category"]) for r in conn.execute(
            """SELECT region,category FROM summaries s WHERE invalidated_at>generated_at
               AND NOT EXISTS (SELECT 1 FROM summaries newer WHERE newer.region=s.region
                 AND newer.category=s.category AND newer.generated_at>s.generated_at)""")}
        rows = conn.execute(
            f"""SELECT a.region, c.category, a.fetched_at, a.updated_at, c.classified_at
               FROM articles a JOIN article_categories c ON c.article_id = a.id
               WHERE {wsql}""",
            wparams,
        ).fetchall()
    total: dict[tuple[str, str], int] = {}
    fresh: dict[tuple[str, str], int] = {}
    for r in rows:
        key = (r["region"], r["category"])
        total[key] = total.get(key, 0) + 1
        gen = done.get(key)
        if gen is not None and max(r["fetched_at"] or "", r["classified_at"] or "", r["updated_at"] or "") > gen:
            fresh[key] = fresh.get(key, 0) + 1
    todo = []
    for key, n in total.items():
        if key not in done or key in invalidated or done[key] < window_cutoff(hours):
            todo.append(key)                                   # 没写过
        elif fresh.get(key, 0) >= max(1, n * RESUMMARIZE_RATIO):
            todo.append(key)                                   # 素材换掉够多
    return todo


def untranslated(hours: int = WINDOW_HOURS) -> list[sqlite3.Row]:
    """窗口内需要中文译题、且尚未翻译的外文文章。"""
    wsql, wparams = _window_sql(hours)
    with connect() as conn:
        return conn.execute(
            f"""SELECT * FROM articles
               WHERE {wsql} AND lang!='zh'
                 AND (title_zh IS NULL OR title_zh='')
               ORDER BY published_at DESC""",
            wparams,
        ).fetchall()


def set_title_zh(article_id: str, title_zh: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE articles SET title_zh=? WHERE id=?", (title_zh, article_id))


# ---------- 英文界面用的译文（仅 --en 模式生成） ----------

def untranslated_en(hours: int = WINDOW_HOURS) -> list[sqlite3.Row]:
    """窗口内需要英文译题、且尚未翻译的中文文章。

    与 untranslated() 完全对称：那边是「外文原题 -> 中文译题」，
    这边是「中文原题 -> 英文译题」。两边都只新增列，不动 title。
    """
    wsql, wparams = _window_sql(hours)
    with connect() as conn:
        return conn.execute(
            f"""SELECT * FROM articles
               WHERE {wsql} AND lang='zh'
                 AND (title_en IS NULL OR title_en='')
               ORDER BY published_at DESC""",
            wparams,
        ).fetchall()


def set_title_en(article_id: str, title_en: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE articles SET title_en=? WHERE id=?", (title_en, article_id))


def summary_status(region: str, category: str, hours: int = WINDOW_HOURS) -> dict:
    """Expose the brief's own age and input changes, independently of page generation."""
    with connect() as conn:
        row = conn.execute("""SELECT * FROM summaries WHERE region=? AND category=?
                              ORDER BY generated_at DESC LIMIT 1""", (region, category)).fetchone()
    if row is None:
        return {"text": "", "text_en": "", "generated_at": "", "stale": False, "expired": False}
    expired = row["generated_at"] < window_cutoff(hours)
    articles = recent_by_category(region, category, hours)
    with connect() as conn:
        classified = {r["article_id"]: r["classified_at"] for r in conn.execute(
            "SELECT article_id,classified_at FROM article_categories WHERE category=?", (category,))}
    stale = expired or row["invalidated_at"] > row["generated_at"] or any(max(a["fetched_at"], a["updated_at"], classified.get(a["id"], ""))
                           > row["generated_at"] for a in articles)
    return {"text": "" if expired else row["ai_text"],
            "text_en": "" if expired else row["ai_text_en"] or row["ai_text"],
            "generated_at": row["generated_at"], "stale": stale, "expired": expired}


def summaries_without_en() -> list[sqlite3.Row]:
    """Translate the latest, still displayable brief for each active category."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT s.* FROM summaries s WHERE generated_at>=? AND ai_text!=''
               AND (ai_text_en IS NULL OR ai_text_en='')
               AND NOT EXISTS (SELECT 1 FROM summaries newer WHERE newer.region=s.region
                   AND newer.category=s.category AND newer.generated_at>s.generated_at)""",
            (window_cutoff(),)).fetchall()
    return [r for r in rows if recent_by_category(r["region"], r["category"])]


def set_summary_en(region: str, category: str, text_en: str,
                   date: str | None = None, generated_at: str | None = None) -> None:
    with connect() as conn:
        if date is None:
            latest = conn.execute("""SELECT date FROM summaries WHERE region=? AND category=?
                                     ORDER BY generated_at DESC LIMIT 1""", (region, category)).fetchone()
            if not latest:
                return
            date = latest["date"]
        sql = "UPDATE summaries SET ai_text_en=? WHERE region=? AND category=? AND date=?"
        params = [text_en, region, category, date]
        if generated_at is not None:
            sql += " AND generated_at=?"
            params.append(generated_at)
        conn.execute(sql, params)


def events_without_en() -> list[sqlite3.Row]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT e.* FROM events e WHERE generated_at>=?
               AND (coalesce(title_en,'')='' OR coalesce(summary_en,'')='')
               AND date=(SELECT date FROM events newer WHERE newer.region=e.region
                         ORDER BY generated_at DESC LIMIT 1)
               AND NOT EXISTS (SELECT 1 FROM event_articles ea JOIN articles a ON a.id=ea.article_id
                               WHERE ea.event_id=e.id AND a.updated_at>e.generated_at)
               ORDER BY region,rank""", (window_cutoff(),)).fetchall()
        wsql, params = _window_sql(alias="a")
        return [r for r in rows if conn.execute(
            f"""SELECT 1 FROM event_articles ea JOIN articles a ON a.id=ea.article_id
                WHERE ea.event_id=? AND a.region=? AND {wsql} LIMIT 1""",
            (r["id"], r["region"], *params)).fetchone()]


def set_event_en(event_id: str, title_en: str, summary_en: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE events SET title_en=?, summary_en=? WHERE id=?",
                     (title_en, summary_en, event_id))


def set_excerpt(article_id: str, excerpt: str) -> None:
    from .content import clean_news_excerpt
    excerpt = clean_news_excerpt(excerpt)
    with connect() as conn:
        row = conn.execute("SELECT region,excerpt FROM articles WHERE id=?", (article_id,)).fetchone()
        if row and row["excerpt"] != excerpt:
            _invalidate_briefs(conn, article_id, row["region"], utc_now())
        conn.execute("UPDATE articles SET excerpt=?,updated_at=? WHERE id=? AND excerpt!=?",
                     (excerpt, utc_now(), article_id, excerpt))


def set_trivial(article_ids: list[str]) -> int:
    """把这批文章标记为琐碎新闻（其余保持不变）。返回更新条数。"""
    if not article_ids:
        return 0
    with connect() as conn:
        cur = conn.executemany("UPDATE articles SET trivial=1 WHERE id=?",
                               [(i,) for i in article_ids])
        return cur.rowcount


def unjudged_trivial(hours: int = WINDOW_HOURS) -> list[sqlite3.Row]:
    """窗口内尚未做过琐碎判定的文章（trivial 仍为默认值 0 且未记录过判定）。

    判定结果只存 1；为区分「判过=不琐碎」和「没判过」，用 trivial_judged 表记录。
    """
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS trivial_judged (article_id TEXT PRIMARY KEY)")
        wsql, wparams = _window_sql(hours, "a")
        return conn.execute(
            f"""SELECT a.* FROM articles a
               LEFT JOIN trivial_judged j ON j.article_id = a.id
               WHERE {wsql} AND j.article_id IS NULL
               ORDER BY a.published_at DESC""",
            wparams,
        ).fetchall()


def mark_judged(article_ids: list[str]) -> None:
    """记录这批文章已做过琐碎判定，避免下次重复送审。"""
    if not article_ids:
        return
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS trivial_judged (article_id TEXT PRIMARY KEY)")
        conn.executemany("INSERT OR IGNORE INTO trivial_judged(article_id) VALUES(?)",
                         [(i,) for i in article_ids])


# ---------- 被过滤条目的留档（供复查误杀） ----------

def record_dropped(items: list[dict]) -> None:
    """记下被标题黑名单拦掉的条目。同一 URL 重复出现只累加 n_seen，不新增行。"""
    if not items:
        return
    now = utc_now()
    with connect() as conn:
        for it in items:
            conn.execute(
                """INSERT INTO dropped_titles
                   (id, source, source_name, title, url, pattern, first_seen, last_seen, n_seen)
                   VALUES (?,?,?,?,?,?,?,?,1)
                   ON CONFLICT(id) DO UPDATE SET
                     n_seen = n_seen + 1, last_seen = excluded.last_seen""",
                (it["id"], it["source"], it["source_name"], it["title"],
                 it["url"], it["pattern"], now, now),
            )


def dropped_by_pattern() -> list[sqlite3.Row]:
    """全部留档条目，按「该规则总共拦了多少条」升序排。

    升序是刻意的：拦了几十条行情页的规则基本不会错，而只命中一两条的规则
    才是误杀高发区，排在最前面最先被看到。
    """
    with connect() as conn:
        return conn.execute(
            """SELECT d.*, c.n_pattern FROM dropped_titles d
               JOIN (SELECT pattern, COUNT(*) n_pattern FROM dropped_titles
                     GROUP BY pattern) c ON c.pattern = d.pattern
               ORDER BY c.n_pattern ASC, d.pattern, d.n_seen DESC, d.title"""
        ).fetchall()


# ---------- 事件（Top5） ----------

def events_reusable(region: str, fingerprint: str, hours: int = WINDOW_HOURS) -> bool:
    """Reuse only the intact, still-visible batch saved for these exact inputs."""
    with connect() as conn:
        state = conn.execute('SELECT * FROM event_build_state WHERE region=?', (region,)).fetchone()
        if not state or state['fingerprint'] != fingerprint:
            return False
        rows = conn.execute('SELECT * FROM events WHERE region=? AND date=?',
                            (region, state['date'])).fetchall()
        if len(rows) != state['event_count'] or not rows:
            return False
        if any(r['generated_at'] != state['generated_at'] for r in rows):
            return False
    return len(top_events(region, limit=state['event_count'], hours=hours)) == state['event_count']


def save_events(region: str, events: list[dict], *, fingerprint: str | None = None) -> None:
    """覆盖写入某地区当天的 Top 事件。events: [{id,title,summary,article_ids}]"""
    date, now = today_key(), utc_now()
    with connect() as conn:
        # Manual replacements invalidate automatic reuse; failed writes roll this back too.
        conn.execute('DELETE FROM event_build_state WHERE region=?', (region,))
        old = [r[0] for r in conn.execute(
            "SELECT id FROM events WHERE region=? AND date=?", (region, date))]
        for eid in old:
            conn.execute("DELETE FROM event_articles WHERE event_id=?", (eid,))
        conn.execute("DELETE FROM events WHERE region=? AND date=?", (region, date))
        for rank, e in enumerate(events, 1):
            conn.execute(
                """INSERT INTO events(id,region,date,rank,title,summary,generated_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (e["id"], region, date, rank, e["title"], e["summary"], now),
            )
            for aid in e["article_ids"]:
                conn.execute(
                    "INSERT OR IGNORE INTO event_articles(event_id,article_id) VALUES(?,?)",
                    (e["id"], aid),
                )
        if fingerprint and events:
            conn.execute('INSERT INTO event_build_state VALUES(?,?,?,?,?)',
                         (region, fingerprint, date, now, len(events)))


def top_events(region: str, limit: int = 5, hours: int = WINDOW_HOURS) -> list[dict]:
    """最近一批仍有效的 Top 事件及窗口内成员，跨日不混合旧榜单。"""
    with connect() as conn:
        evs = conn.execute(
            """SELECT * FROM events WHERE region=? AND generated_at>=?
               AND date=(SELECT date FROM events WHERE region=? ORDER BY generated_at DESC LIMIT 1)
               ORDER BY rank LIMIT ?""",
            (region, window_cutoff(hours), region, limit),
        ).fetchall()
        wsql, wparams = _window_sql(hours, "a")
        out = []
        for e in evs:
            if conn.execute("""SELECT 1 FROM event_articles ea JOIN articles a ON a.id=ea.article_id
                               WHERE ea.event_id=? AND a.updated_at>? LIMIT 1""",
                            (e["id"], e["generated_at"])).fetchone():
                continue
            arts = conn.execute(
                f"""SELECT a.* FROM articles a
                   JOIN event_articles ea ON ea.article_id=a.id
                    WHERE ea.event_id=? AND a.region=? AND {wsql}
                   ORDER BY a.published_at DESC""",
                (e["id"], region, *wparams),
            ).fetchall()
            if arts:
                # 按媒体去重，每家只留最新一篇。首页要展示的是「这件事有几家在报」，
                # 而不是「总共几篇稿」——同一家发四篇不等于四家报道，重复徽章也没有信息量。
                by_src: dict[str, sqlite3.Row] = {}
                for a in arts:                      # arts 已按发布时间倒序
                    by_src.setdefault(a["source"], a)
                # 英文缺失（没跑 --en，或那一步被限流打断）时回退到中文，
                # 保证英文界面不会出现空标题。
                out.append({
                    "id": e["id"],
                    "title": e["title"], "summary": e["summary"],
                    "generated_at": e["generated_at"],
                    "title_en": e["title_en"] or e["title"],
                    "summary_en": e["summary_en"] or e["summary"],
                    "articles": arts,
                    "sources": list(by_src.values()),
                    "n_sources": len(by_src),
                })
    return out


# ---------- 学术期刊 ----------
#
# 这一节的函数**不被任何 AI 步骤调用**（translate / classify / events / summarize /
# english 全都只查 articles）。论文与新闻的隔离靠的就是这一点：不是靠过滤条件，
# 而是靠根本不在同一张表里。改动这一节时请保持这个性质。

PAPER_WINDOW_DAYS = 90     # 页面展示窗口：季刊也要有内容，见 journals.py 的实测数据
PAPER_PICK_DAYS = 30       # Top5 取材窗口：90 天下榜单几个月不变，失去意义
PAPER_KEEP_DAYS = 365      # 超出则清理，约 9000 行/年


def paper_cutoff(days: int = PAPER_WINDOW_DAYS) -> str:
    return (_now() - timedelta(days=days)).isoformat()


def upsert_papers(papers: list[dict]) -> int:
    """按 id(DOI 哈希) 去重插入，返回新增条数。

    更新来源元数据，保留首次抓取时间；只有原标题改变时才清空已有译题。
    """
    init()
    n = 0
    with connect() as conn:
        for p in papers:
            old = conn.execute("SELECT * FROM papers WHERE id=?", (p["id"],)).fetchone()
            if old:
                conn.execute(
                    """UPDATE papers SET journal_id=?,journal_name=?,discipline=?,sci=?,
                       title=?,doi=?,url=?,authors=?,abstract=?,published_at=?,
                       title_zh=CASE WHEN title!=? THEN '' ELSE title_zh END WHERE id=?""",
                    (p["journal_id"],p["journal_name"],p["discipline"],int(p["sci"]),
                     p["title"],p["doi"],p["url"],p["authors"],p["abstract"] or old["abstract"],
                     p["published_at"],p["title"],p["id"]))
                continue
            cur = conn.execute(
                """INSERT OR IGNORE INTO papers
                   (id, journal_id, journal_name, discipline, sci, title, doi, url,
                    authors, abstract, published_at, fetched_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (p["id"], p["journal_id"], p["journal_name"], p["discipline"],
                 1 if p["sci"] else 0, p["title"], p["doi"], p["url"],
                 p["authors"], p["abstract"], p["published_at"], p["fetched_at"]))
            n += cur.rowcount
    return n


def papers_by_discipline(discipline: str, days: int = PAPER_WINDOW_DAYS,
                         per_journal: int | None = None) -> list[sqlite3.Row]:
    """某学科窗口内的论文，按发表时间从新到旧。

    per_journal=None（默认）表示**窗口内有多少给多少**，不做截断。
    早先默认截断到每刊 60 篇，理由是「Nature 90 天近千篇会淹掉人口学的 28 篇」——
    但学科页本来就按刊分块、且有按刊筛选栏，淹不淹取决于读者勾选谁，
    截断反而让人看不到真实存量。需要限量的调用方（比如取预览）自己传值。
    """
    with connect() as conn:
        rows = conn.execute(
            """SELECT * FROM papers WHERE discipline=? AND published_at>=?
               ORDER BY published_at DESC""",
            (discipline, paper_cutoff(days))).fetchall()
    if per_journal is None:
        return rows
    out, seen = [], {}
    for r in rows:
        k = r["journal_id"]
        seen[k] = seen.get(k, 0) + 1
        if seen[k] <= per_journal:
            out.append(r)
    return out


def paper_discipline_counts(days: int = PAPER_WINDOW_DAYS) -> dict[str, int]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT discipline d, COUNT(*) n FROM papers
               WHERE published_at>=? GROUP BY discipline""",
            (paper_cutoff(days),)).fetchall()
    return {r["d"]: r["n"] for r in rows}


def papers_untranslated(limit: int) -> list[sqlite3.Row]:
    """待翻译的论文标题，最新的优先。limit 是节流用的——见 journals.TRANSLATE_PER_RUN。"""
    with connect() as conn:
        return conn.execute(
            """SELECT * FROM papers
               WHERE (title_zh IS NULL OR title_zh='') AND published_at>=?
               ORDER BY published_at DESC LIMIT ?""",
            (paper_cutoff(), int(limit))).fetchall()


def papers_untranslated_count() -> int:
    with connect() as conn:
        return conn.execute(
            """SELECT COUNT(*) c FROM papers
               WHERE (title_zh IS NULL OR title_zh='') AND published_at>=?""",
            (paper_cutoff(),)).fetchone()["c"]


def set_paper_title_zh(paper_id: str, title_zh: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE papers SET title_zh=? WHERE id=?", (title_zh, paper_id))


def pick_candidates(sci: bool, days: int = PAPER_PICK_DAYS,
                    per_journal: int = 15) -> list[sqlite3.Row]:
    """Top5 的候选池：该池内各刊最近 days 天的最新 per_journal 篇。"""
    with connect() as conn:
        rows = conn.execute(
            """SELECT * FROM papers WHERE sci=? AND published_at>=?
               ORDER BY published_at DESC""",
            (1 if sci else 0, paper_cutoff(days))).fetchall()
    out, seen = [], {}
    for r in rows:
        k = r["journal_id"]
        seen[k] = seen.get(k, 0) + 1
        if seen[k] <= per_journal:
            out.append(r)
    return out


def save_picks(pool: str, picks: list[dict]) -> None:
    """覆盖写入某池的五篇。picks: [{paper_id, reason}]"""
    now = utc_now()
    with connect() as conn:
        conn.execute("DELETE FROM paper_picks WHERE pool=?", (pool,))
        for i, p in enumerate(picks, 1):
            conn.execute(
                """INSERT INTO paper_picks(pool, rank, paper_id, reason, generated_at)
                   VALUES (?,?,?,?,?)""",
                (pool, i, p["paper_id"], p["reason"], now))


def latest_picks(pool: str) -> list[dict]:
    """某池的五篇 + 论文全文字段。论文已被清理时自动跳过，不会渲染出死链。"""
    with connect() as conn:
        rows = conn.execute(
            """SELECT k.rank, k.reason, k.reason_en, k.generated_at, p.*
               FROM paper_picks k JOIN papers p ON p.id = k.paper_id
               WHERE k.pool=? ORDER BY k.rank""", (pool,)).fetchall()
    return [dict(r) for r in rows]


def picks_stale(pool: str, hours: int = 24) -> bool:
    with connect() as conn:
        r = conn.execute(
            "SELECT MAX(generated_at) g FROM paper_picks WHERE pool=?", (pool,)).fetchone()
    return not r or not r["g"] or r["g"] < window_cutoff(hours)


def journal_metrics() -> dict[str, dict]:
    with connect() as conn:
        return {r["journal_id"]: dict(r)
                for r in conn.execute("SELECT * FROM journal_metrics")}


def save_journal_metrics(rows: list[dict]) -> None:
    now = utc_now()
    with connect() as conn:
        for r in rows:
            conn.execute(
                """INSERT OR REPLACE INTO journal_metrics
                   (journal_id, mean_citedness, h_index, works_count, refreshed_at)
                   VALUES (?,?,?,?,?)""",
                (r["journal_id"], r["mean_citedness"], r["h_index"],
                 r["works_count"], now))


def metrics_stale(days: int = 30) -> bool:
    with connect() as conn:
        r = conn.execute("SELECT MIN(refreshed_at) g FROM journal_metrics").fetchone()
    return not r or not r["g"] or r["g"] < paper_cutoff(days)


def prune_papers(days: int = PAPER_KEEP_DAYS) -> int:
    """清掉过老的论文。被选进 paper_picks 的一律保留，否则页面上的五篇会变成死链。"""
    with connect() as conn:
        cur = conn.execute(
            """DELETE FROM papers WHERE published_at < ?
               AND id NOT IN (SELECT paper_id FROM paper_picks)""",
            (paper_cutoff(days),))
        return cur.rowcount
