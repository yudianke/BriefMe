"""外文标题 -> 中文译题。

原则：**只新增 title_zh，绝不修改 title**。前端把英文原题作为主标题展示，
中文译题作为副标题；中文源不翻译。
"""
from __future__ import annotations


from . import db
from .ai import (complete, dump_bad, explain_shortfall, is_daily_limit,
                 map_items, parse_items_detail)

BATCH = 25
# 2600 而不是 1800：开了 JSON 模式后 Gemini 输出的是**缩进过的** JSON，同样内容
# 字符数约为紧凑写法的 1.7 倍。实测一批 25 条的 completion 是 927 / 1233 token
# （1432 / 2022 字符，finish_reason 均为 stop，即完整回复），1233 已经占掉旧预算
# 1800 的 68%——标题再长一些就会真的被截断。留出余量比事后抢救划算。
# 代价可以忽略：Gemini 按**实际**输出计费，预算调大不等于多花钱；
# 而 events.py 里「不能随意调大」那条注释是 Groq 特有的（它按 max_tokens 预扣
# TPM），即便换回 Groq，880 + 2600 也远在 8000 的 TPM 之内。
MAX_TOK = 2600

_SYSTEM = (
    "你是新闻标题翻译。把每条英文新闻标题翻译成简洁、准确的中文标题，"
    "保留人名/地名/机构的通用中文译名，不加评论、不扩写、不加书名号。"
    '严格只输出 JSON：{"items":[{"id":"短ID","zh":"中文标题"}]}'
)


def _store(items: list, id_map: dict) -> tuple[int, int, int, int]:
    """把模型返回的条目写库，返回 (落库数, ID对不上, 译文为空, ID重复)。

    落库数按**不同的 article id** 去重计数：模型偶尔会把同一个短ID返回两次，
    按条目数计会得到 25/25 的假象，实际只写进去 24 行。
    """
    pairs, unmapped, empty = map_items(items, id_map, "zh")
    stored = set()
    for full, zh in pairs:
        db.set_title_zh(full, zh)
        stored.add(full)
    return len(stored), unmapped, empty, len(pairs) - len(stored)


def translate(hours: int = 24) -> int:
    rows = db.untranslated(hours)
    if not rows:
        print("没有待翻译的标题。")
        return 0
    done = 0
    quota_out = False
    for i in range(0, len(rows), BATCH):
        batch = rows[i:i + BATCH]
        n = i // BATCH + 1
        id_map = {r["id"][:12]: r["id"] for r in batch}
        listing = "\n".join(f"{r['id'][:12]}\t{r['title']}" for r in batch)
        user = f"把下面每行「短ID<tab>英文标题」翻译为中文：\n{listing}"

        text, fin, items, mode = None, None, [], "none"
        ok = unmapped = empty = dup = 0
        # 整批归零才重试一次：解析失败多半是这次采样恰好把 JSON 写坏了，
        # 换一次就好。只差一两条不重试——不值得为一条再花一次调用。
        # （这和 ai.complete 里的限流重试是两回事，那个管 429，这个管解析。）
        for attempt in (1, 2):
            try:
                res = complete("translate", _SYSTEM, user, max_tokens=MAX_TOK,
                               temperature=0, json_out=True)
            except Exception as e:
                # 日额度耗尽时后面每一批都会同样失败，接着循环只是刷屏
                if is_daily_limit(e):
                    print(f"  翻译因当日额度耗尽中止，已完成 {done} 条，明日续。")
                    quota_out = True
                else:
                    print(f"  [翻译批 {n} 失败] {type(e).__name__}: {e}")
                break
            text, fin = res.text, res.finish_reason
            items, mode = parse_items_detail(text)
            ok, unmapped, empty, dup = _store(items, id_map)
            done += ok
            if ok or attempt == 2:
                break
            print(f"  翻译批 {n}: 整批未落库，换一次采样重试…")

        if quota_out:
            break
        if text is None:
            continue                      # 调用本身失败，上面已经打过日志
        if ok == len(batch):
            print(f"  翻译批 {n}: {ok} 条")
            continue
        why = explain_shortfall(len(batch), ok, items, text, fin,
                                unmapped, empty, dup, mode)
        if not items:
            # 原始输出落盘：只打字符数的话，等发现丢数据时早就无从复盘了
            path = dump_bad("translate", f"b{n}", text)
            if path:
                why += f"，原文见 {path}"
        print(f"  翻译批 {n}: {ok}/{len(batch)} 条 "
              f"—— {len(batch) - ok} 条未落库：{why}")
    print(f"翻译完成，共 {done} 条中文译题。")
    return done


if __name__ == "__main__":
    translate()
