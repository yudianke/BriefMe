"""BriefMe — run a fresh edition, or work entirely from saved material."""
from __future__ import annotations

import argparse
import importlib
import sys
import time
import webbrowser

from newsagg import ai, db, fetch, meter, render
from newsagg.models import WINDOW_HOURS
from newsagg.render import OUT
from newsagg.translation_batches import print_summary


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="BriefMe · 每日简讯", allow_abbrev=False)
    actions = p.add_mutually_exclusive_group()
    actions.add_argument("--no-ai", action="store_true", help="更新来源，不调用 AI")
    actions.add_argument("--manual", action="store_true", help="抓取并导出手动任务，不调用 AI")
    actions.add_argument("--lite", action="store_true", help="仅用 Gemini 生成两组 Top 5 与论文精选，默认最多 4 次请求")
    actions.add_argument("--preview", action="store_true", help="按最近快照时间在独立目录离线预览")
    actions.add_argument("--render-only", action="store_true", help="按当前时间重新渲染本地数据库，不联网")
    actions.add_argument("--serve", action="store_true", help="用本机浏览器阅读已有 output，共享跨页收藏")
    actions.add_argument("--mobile", action="store_true", help="把已有首页导出为单个手机网页，不抓取")
    actions.add_argument("--pdf", action="store_true", help="用 Playwright 导出已有首页为每日 PDF，不抓取")
    sources = p.add_mutually_exclusive_group()
    sources.add_argument("--cn-only", action="store_true", help="仅抓取国内媒体")
    sources.add_argument("--all", action="store_true", help="跳过探测，抓取全部媒体")
    p.add_argument("--en", action="store_true", help="补充 AI 英文版，消耗额外额度")
    p.add_argument("--research", action="store_true", help="同时抓取可选科研来源，纳入探索，无额外 AI 请求")
    p.add_argument("--compare", action="store_true", help="让 Gemini 从两侧报道中挑选原文对照，整轮最多一次，计入总上限")
    p.add_argument("--max-requests", type=int, metavar="N", help="本次运行最多发起 N 次模型调用，含重试")
    p.add_argument("--no-open", action="store_true", help="完成后不自动打开浏览器")
    return p


def main(argv=None) -> None:
    p = parser()
    args = p.parse_args(sys.argv[1:] if argv is None else argv)
    offline = args.preview or args.render_only or args.serve or args.mobile or args.pdf
    if offline and (args.all or args.cn_only or args.en or args.research or args.compare
                    or args.max_requests is not None):
        p.error("离线操作不能与抓取或模型选项合用")
    if args.compare and (args.no_ai or args.manual or args.max_requests == 0):
        p.error("--compare 需要启用 Gemini 请求")
    if args.en and (args.no_ai or args.lite):
        p.error("--en 需要完整 AI 或手动模式")
    if args.cn_only and args.research:
        p.error("--research 需要境外网络")
    if args.max_requests is not None and (args.max_requests < 0 or args.no_ai or args.manual):
        p.error("--max-requests 需要 AI 模式及非负整数")
    if offline:
        from newsagg import viewer
        try:
            viewer.offline(args)
        except (OSError, RuntimeError, ValueError) as exc:
            p.error(str(exc))
        return

    if args.lite and args.max_requests is None:
        args.max_requests = 4
    with meter.run_budget(args.max_requests, gemini_only=args.lite):
        start_update(p, args)


def start_update(p, args):
    no_ai = args.no_ai or args.max_requests == 0
    manual = args.manual
    want_en = args.en
    if not no_ai and not manual:
        ai.load_env()
        try:
            names = ai.available_providers()
            meter.limit("BRIEFME_GEMINI_RPD")
            meter.limit("BRIEFME_GEMINI_RPM")
        except ValueError as error:
            p.error(str(error))
        if not names:
            print("[AI] 无可用密钥，保留来源列表，跳过模型调用。")
            no_ai = True
        else:
            print("[AI] " + " → ".join(names))
            if names == ["gemini"]:
                print("仅用 Gemini。请在 AI Studio 确认项目是 Free Tier。")
    run_pipeline(args, no_ai, manual, want_en)


def run_pipeline(args, no_ai, manual, want_en):
    t0 = time.time()
    translation_reports = []
    steps = [("Top5 事件", "newsagg.events", "build_all")]
    if not args.lite:
        # Keep translated titles stable across successive full runs. A small explicit
        # budget prioritises the two headline lists even on a cold database.
        limited = args.max_requests is not None or (not no_ai and not manual and
                                                   meter.limit("BRIEFME_GEMINI_RPD") is not None)
        steps.insert(1 if limited else 0, ("翻译外文标题", "newsagg.translate", "translate"))
        steps.extend([
            ("AI 分类", "newsagg.classify", "classify"),
            ("分类事件纪要", "newsagg.summarize", "summarize"),
        ])
    total = 2 + (len(steps) + int(want_en) if not no_ai and not manual else 0)
    db.init()
    print("=" * 54, f"\n[1/{total}] 抓取（窗口 {WINDOW_HOURS}h）")
    cn_only = args.cn_only
    overseas_ok = fetch.run(hours=WINDOW_HOURS, cn_only=cn_only, skip_probe=args.all)
    skip_journals = cn_only or overseas_ok is False

    # 学术期刊的**抓取**：不调用 AI，放在这里没有代价。
    # 它的 AI 环节（译题 + 五篇精选）刻意放到全部新闻步骤之后，见下方 journal_ai()。
    if skip_journals:
        print("\n[学术期刊] 本轮仅抓国内源，跳过境外期刊；可用 --all 强制尝试。")
        from newsagg import health, journals
        try:
            for source in journals.load_journals()[1]:
                health.record('journal', source, db.utc_now(),
                              skipped='cn_only' if cn_only else 'overseas_probe_failed')
        except Exception as e:
            print(f'  [状态记录中断] {type(e).__name__}: {e}；不影响新闻部分。')
    else:
        try:
            from newsagg import journals
            from newsagg.db import PAPER_WINDOW_DAYS
            print(f"\n[学术期刊] 抓取（窗口 {PAPER_WINDOW_DAYS} 天）")
            journals.fetch()
        except Exception as e:
            print(f"  [中断] {type(e).__name__}: {e}\n  不影响新闻部分，下一轮会重试。")

    if args.research and not skip_journals:
        try:
            from newsagg import research
            research.fetch()
        except Exception as exc:
            print(f"[科研来源] {type(exc).__name__}: {exc}，保留历史记录。")

    def journal_ai() -> None:
        if skip_journals or no_ai or manual:
            return
        try:
            from newsagg import paperai
            print("\n[学术期刊] AI 精选" if args.lite else "\n[学术期刊] AI 精选与译题")
            paperai.pick_all()
            if not args.lite:
                paperai.translate_papers(reports=translation_reports)
        except Exception as e:
            print(f"  [中断] {type(e).__name__}: {e}\n  不影响新闻部分，下一轮会重试。")

    if manual:
        from newsagg import manual as mn
        print("\n[手动模式] 导出待办，不调用 AI API")
        counts = mn.export(en=want_en)
        for k, v in counts.items():
            print(f"  {k:<10} {v}")
        print(f"\n  待办已写入 {mn.MANUAL}")
        print("  下一步：根据 manual/ 中的说明处理待办")
    elif no_ai:
        print("\n[跳过 AI] 只更新来源和本地页面。")
    else:
        step_no = 1
        for label, mod_name, fn_name in steps:
            step_no += 1
            print(f"\n[{step_no}/{total}] {label}")
            try:
                fn = getattr(importlib.import_module(mod_name), fn_name)
                kwargs = {"reports": translation_reports} if fn_name == "translate" else {}
                fn(hours=WINDOW_HOURS, **kwargs)
            except RuntimeError as e:      # 没有可用 provider
                print(f"  [跳过] {e}")
                break
            except Exception as e:         # 限流等中断：已完成的部分照常渲染
                print(f"  [中断] {type(e).__name__}: {e}\n  已完成的部分会照常渲染，重跑可续。")
        # 英文版放在最后：它翻译的是上面几步的产物，缺了也只是英文界面回退中文
        if want_en:
            step_no += 1
            print(f"\n[{step_no}/{total}] 英文版 AI 内容（--en）")
            try:
                from newsagg import english
                english.run_all(hours=WINDOW_HOURS, reports=translation_reports)
            except RuntimeError as e:
                print(f"  [跳过] {e}")
            except Exception as e:
                print(f"  [中断] {type(e).__name__}: {e}\n  英文缺失的部分会回退显示中文。")

        if args.compare:
            try:
                from newsagg import stories
                stories.compare()
            except Exception as exc:
                print(f"  [同题对读] {type(exc).__name__}，保留本地对读。")

    journal_ai()

    print(f"\n[{total}/{total}] 渲染")
    mode = "manual" if manual else "no-ai" if no_ai else "lite" if args.lite else "full"
    meter.record_run(t0, mode)
    render.render(hours=WINDOW_HOURS)

    print("=" * 54)
    print_summary(translation_reports)
    print(f"完成，用时 {time.time() - t0:.1f}s")
    if args.no_open:
        return
    index = OUT / "index.html"
    print(f"打开: {index}")
    try:
        webbrowser.open(index.as_uri())
    except Exception:
        pass


if __name__ == "__main__":
    main()
