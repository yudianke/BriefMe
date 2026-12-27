"""AI 分类：分级策略。

第一级：仅凭标题分类。若标题含义模糊 / 无法可靠判断，模型返回 uncertain，
        **不允许强行分类**。
第二级：对 uncertain 的文章，补充其公开 preview / 正文开头，再判一次。
仍判不出的，才落到兜底分类。
"""
from __future__ import annotations


from . import db, extract
from .ai import complete, dump_bad, is_daily_limit, limit_reason, parse_items, short_id
from .models import CATEGORIES, FALLBACK_CATEGORY, WINDOW_HOURS
from .quality import batch_schema, response_blocked

BATCH = 30        # 第一级每批标题数
BATCH2 = 10       # 第二级带正文，单批更小
MAX_TOK = 1800
_CATEGORY_LIST = {"type": "array", "items": {"type": "string", "enum": CATEGORIES}}

_SYSTEM1 = (
    "你是新闻分类助手。仅根据标题，把每篇新闻归入 1-2 个最贴切的主题分类。"
    "只能使用给定分类，不要新增。"
    "如果标题过于模糊、缺乏信息，或你无法可靠判断，请把该篇标记为 uncertain=true "
    "并让 categories 为空——不要猜测、不要强行分类。"
    '严格只输出 JSON：{"assignments":[{"id":"短ID","categories":["分类"],"uncertain":false}]}'
)

_SYSTEM2 = (
    "你是新闻分类助手。下面每篇给出了标题和正文开头，请据此归入 1-2 个最贴切的分类。"
    "只能使用给定分类。现在信息更充分，请尽量给出判断。"
    '严格只输出 JSON：{"assignments":[{"id":"短ID","categories":["分类"]}]}'
)


def _unclassified(hours: int = WINDOW_HOURS) -> list:
    rows = db.recent_articles(hours)
    with db.connect() as conn:
        done = {r[0] for r in conn.execute("SELECT DISTINCT article_id FROM article_categories")}
    return [r for r in rows if r["id"] not in done]


def _save(article_id: str, cats: list[str]) -> int:
    n = 0
    now = db.utc_now()
    with db.connect() as conn:
        for c in dict.fromkeys(cats):
            if c in CATEGORIES:
                n += conn.execute(
                    "INSERT OR IGNORE INTO article_categories(article_id,category,classified_at) VALUES(?,?,?)",
                    (article_id, c, now)).rowcount
    return n


def classify(hours: int = WINDOW_HOURS) -> int:
    db.init()
    rows = _unclassified(hours)
    if not rows:
        print("没有待分类的文章。")
        return 0
    cats_str = "、".join(CATEGORIES)
    total = 0
    uncertain: list = []

    # ---- 第一级：仅标题 ----
    for i in range(0, len(rows), BATCH):
        batch = rows[i:i + BATCH]
        id_map = {r["id"][:12]: r for r in batch}
        listing = "\n".join(f"{r['id'][:12]}\t{r['title']}" for r in batch)
        user = (f"可用分类：{cats_str}\n\n"
                f"每行是「短ID<tab>标题」，为每篇返回分类；判不准的标 uncertain：\n{listing}")
        try:
            result = complete("classify", _SYSTEM1, user, max_tokens=MAX_TOK,
                              temperature=0, json_out=True,
                              schema=batch_schema(key="assignments", categories=_CATEGORY_LIST,
                                                  uncertain={"type": "boolean"}))
            if response_blocked(result):
                print(f"  [分类批 {i//BATCH + 1}] 服务拒答，保留待分类状态。")
                continue
            text = result.text or ""
        except Exception as e:
            # 日额度耗尽时后面每一批都会同样失败，接着循环只是刷屏
            if is_daily_limit(e):
                print(f"  {limit_reason(e)}分类已处理 {i} 篇。")
                return total
            print(f"  [分类批 {i//BATCH + 1} 失败] {type(e).__name__}: {e}")
            continue
        # parse_items：整段 JSON 坏掉时逐条抢救，一条坏数据不该让整批 30 篇
        # 全部退到二级——那不仅白烧一次额度，还会把二级的批次撑大。
        items = parse_items(text, "assignments")
        got = {short_id(a): a for a in items}
        for short, row in id_map.items():
            a = got.get(short)
            # Missing IDs are transport/model omissions, not evidence that more
            # article text is needed. Leave these for a future first-pass batch.
            if not a or ("categories" not in a and not a.get("uncertain")):
                continue
            cats = [c for c in (a.get("categories") or []) if c in CATEGORIES]
            if a.get("uncertain") or not cats:
                uncertain.append(row)          # 交给第二级，不强行分类
            else:
                total += _save(row["id"], cats[:2])
        # 打**实际对上号的篇数**，不是送入数：整批解析失败时打 len(batch)
        # 看上去一切正常，实际 30 篇全滑到了二级（同 aa8c3e7 在翻译里修的问题）。
        hit = sum(1 for s in id_map if s in got)
        head = f"{hit} 篇" if hit == len(batch) else f"{hit}/{len(batch)} 篇"
        if not items:
            path = dump_bad("classify1", f"b{i//BATCH + 1}", text)
            tail = f"，原文见 {path}）" if path else "）"
            head += f"（JSON 解析失败，模型输出 {len(text)} 字符{tail}"
        print(f"  [一级] 批 {i//BATCH + 1}: {head}，累计待补正文 {len(uncertain)}")

    # ---- 第二级：补正文开头再判 ----
    if uncertain:
        print(f"  [二级] {len(uncertain)} 篇标题信息不足，补充正文开头后重判…")
    for i in range(0, len(uncertain), BATCH2):
        batch = uncertain[i:i + BATCH2]
        parts, id_map = [], {}
        for r in batch:
            body = extract.backfill_excerpt(r)
            if body and body != (r["excerpt"] or ""):
                db.set_excerpt(r["id"], body)
            id_map[r["id"][:12]] = r
            parts.append(f"{r['id'][:12]}\t标题：{r['title']}\n\t正文开头：{body or '（暂无）'}")
        user = f"可用分类：{cats_str}\n\n{chr(10).join(parts)}"
        # 兜底只用于模型明确返回该文章 ID、却没给出有效分类的情况。
        # 整批有回答不代表每篇都被回答；漏答或 ID 未匹配的文章不写标签，
        # 留给下一轮重判，避免被永久定成「社会」。
        text = ""
        try:
            result = complete("classify", _SYSTEM2, user, max_tokens=MAX_TOK,
                              temperature=0, json_out=True,
                              schema=batch_schema(key="assignments", categories=_CATEGORY_LIST))
            if response_blocked(result):
                print(f"  [二级批 {i//BATCH2 + 1}] 服务拒答，保留待分类状态。")
                continue
            text = result.text or ""
            items = parse_items(text, "assignments")
            got = {short_id(a): a for a in items if "categories" in a}
        except Exception as e:
            # 日额度耗尽：直接跳出，**不要**落到下面的兜底分类。
            if is_daily_limit(e):
                print(f"  {limit_reason(e)}二级分类剩余 {len(uncertain) - i} 篇待重判。")
                break
            print(f"  [二级批 {i//BATCH2 + 1} 失败] {type(e).__name__}: {e}")
            got = {}
        done_n = 0
        for short, row in id_map.items():
            cats = [c for c in ((got.get(short) or {}).get("categories") or []) if c in CATEGORIES]
            if cats:
                total += _save(row["id"], cats[:2])
                done_n += 1
            elif short in got:
                total += _save(row["id"], [FALLBACK_CATEGORY])   # 判不准 -> 兜底
                done_n += 1
            # else: 没拿到回答，**不写库**，留给下一轮重判
        if done_n == len(batch):
            print(f"  [二级] 批 {i//BATCH2 + 1}: {len(batch)} 篇")
        else:
            path = dump_bad("classify2", f"b{i//BATCH2 + 1}", text) if text else None
            why = ("模型未返回这些文章的分类答复（漏答或 ID 未匹配）" if got
                   else f"JSON 解析失败（模型输出 {len(text)} 字符）" if text
                   else "调用失败")
            if path:
                why += f"，原文见 {path}"
            print(f"  [二级] 批 {i//BATCH2 + 1}: {done_n}/{len(batch)} 篇 —— "
                  f"{len(batch) - done_n} 篇留待下轮重判：{why}")

    print(f"分类完成，共写入 {total} 条(篇×类)标签。")
    return total


if __name__ == "__main__":
    classify()
