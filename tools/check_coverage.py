"""离线浏览器检查：从首页可达、实际可见的新闻和论文链接，以及筛选行为。

按首页生成时间确定数据库阅读窗口；旧孤立文件、注释和隐藏链接不能充当覆盖。
需 requirements-dev.txt 和 Edge（Windows）或 Playwright Chromium（其他系统）。
用法：python tools/check_coverage.py；退出码 0 通过、1 发现问题、2 无法完成。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

def _print(text: str) -> None:
    """Keep diagnostics usable on GBK consoles, including unusual source titles."""
    encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
    print(text.encode(encoding, errors='backslashreplace').decode(encoding))


def main() -> int:
    from newsagg.coverage import audit, expected_rows
    out = ROOT / "output"
    if not (out / 'index.html').exists():
        _print("output/ 里没有页面，先跑 python -m newsagg.render")
        return 2
    try:
        news, papers = expected_rows(out)
        result = audit(out, news, papers)
    except Exception as error:
        _print(f"[ERROR] 检查无法完成: {error}")
        return 2
    _print(f"从首页可达 {result['pages']} 页；新闻 {len(news)} 篇，论文 {len(papers)} 篇")
    if not news:
        _print("[未验证] 没有窗口内新闻样本，不计算 100% 覆盖率")
    if not papers:
        _print("[未验证] 没有窗口内论文样本")
    for message in result['errors'][:20]:
        _print(f"[FAIL] {message}")
    if result['errors']:
        return 1
    if not news and not papers:
        _print("[未验证] 空数据不能证明覆盖正常")
        return 2
    _print("[OK] 通过：真实链接可达、可见，来源筛选正常")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
