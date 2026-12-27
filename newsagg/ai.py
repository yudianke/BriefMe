"""Provider routing and bounded AI calls.

Gemini keys stay on Gemini unless the user opts into multi-provider routing.
Local counters include every outbound attempt, even failed requests.
"""
from __future__ import annotations

import json
import os
import sqlite3
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import db, meter

_ENV = Path(__file__).resolve().parent.parent / ".env"


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key_env: str
    # role -> 模型名。role 见 ROLES；缺失的 role 会回退到 "default"。
    models: dict
    auth: str = "bearer"    # "bearer"(Authorization) | "portkey"(x-portkey-api-key)
    direct: bool = False    # True=绕过系统代理直连（用于校内网关）；False=尊重 HTTPS_PROXY
    # 透传给 create() 的 extra_body，**按模型名分别配置**。
    # 必须按模型分：同一家的不同模型对参数的支持不一样，比如 Groq 上
    # gpt-oss 接受 reasoning_effort，llama-3.3-70b 收到它会直接返回 400。
    extra: dict = field(default_factory=dict)   # 模型名 -> extra_body
    sdk: str = "openai"     # "openai"=OpenAI 兼容接口 | "anthropic"=Anthropic 原生接口
    cn: bool = False        # True=中国大陆可直连，无需代理
    # 「当日额度耗尽」的识别模式，**按 provider 分别配**。
    # 各家 429 的措辞完全不同，用一条正则通吃必然出错：要么漏判（该 break 时
    # 不 break，几十批各重试三次白等），要么误判（把每分钟限流当成日额度耗尽，
    # 直接放弃剩下的批次）。两种都实测踩过，见 _DAILY_RE 的注释。
    # None 表示沿用默认的 Groq 模式（_DAILY_RE）。
    daily_re: object = None
    # True = 该后端支持 response_format={"type":"json_object"}（OpenAI 兼容的
    # JSON 模式），由 API 层保证回复是合法 JSON，而不是靠提示词自律。
    # 为什么需要：提示词写了「严格只输出 JSON」也只是约定。实测 temperature=0
    # 下仍有约 7.5% 的批次输出**长度完整、语法却坏掉**的 JSON（1344/1424/2027
    # 字符，而完整回复本就是 1264-2157 字符，预算还剩四成，根本不是截断），
    # 一条坏数据让整批 25 条全部作废。
    # 按后端分：不支持的家收到这个参数直接 400，所以默认关，验证一家开一家。
    json_mode: bool = False


# 业务角色（各 provider 可为不同角色配不同模型；缺失则回退 "default"）
ROLES = ("classify", "translate", "summarize", "events", "compare", "default")

# —— 后端注册表：加新 provider 只改这里 ——
PROVIDERS: dict[str, Provider] = {
    "groq": Provider(
        name="groq",
        base_url="https://api.groq.com/openai/v1",
        api_key_env="GROQ_API_KEY",
        # 全部任务统一用 gpt-oss-120b：口径一致、译文风格统一。
        # 曾试过把 translate/classify 分给 llama-3.3-70b（TPM 12K 更宽、更省
        # token），但译文风格不合用，遂放弃。若日后想再分，只需在这里按 role
        # 加键，并在下面 extra 里为新模型配好它自己支持的参数。
        models={"default": "openai/gpt-oss-120b"},
        auth="bearer",
        direct=False,                       # 公网 API，尊重系统代理
        # extra 按模型名配：同一 provider 下不同模型支持的参数不同，
        # 例如 reasoning_effort 只有 gpt-oss 接受，llama 收到会直接 400。
        extra={"openai/gpt-oss-120b": {"reasoning_effort": "low"}},
    ),
    "portkey": Provider(
        name="portkey",
        base_url="https://ai-gateway.apps.cloud.rt.nyu.edu/v1",
        api_key_env="PORTKEY_API_KEY",
        models={
            "default": "@vertexai/anthropic.claude-haiku-4-5@20251001",
            "summarize": "@vertexai/anthropic.claude-sonnet-4-6",
            "events": "@vertexai/anthropic.claude-sonnet-4-6",
        },
        auth="portkey",
        direct=True,                        # 校内网关，必须绕过代理直连
    ),
    # ---------------- 中国大陆可直连 ----------------
    "deepseek": Provider(
        name="deepseek",
        base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
        models={"default": "deepseek-chat"},
        cn=True,
    ),
    "glm": Provider(   # 智谱 GLM
        name="glm",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key_env="GLM_API_KEY",
        models={"default": "glm-4-flash", "summarize": "glm-4-plus", "events": "glm-4-plus"},
        cn=True,
    ),
    "qwen": Provider(  # 阿里通义千问（DashScope 的 OpenAI 兼容模式）
        name="qwen",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key_env="QWEN_API_KEY",
        models={"default": "qwen-turbo", "summarize": "qwen-plus", "events": "qwen-plus"},
        cn=True,
    ),
    "minimax": Provider(
        name="minimax",
        base_url="https://api.minimaxi.com/v1",
        api_key_env="MINIMAX_API_KEY",
        models={"default": "MiniMax-Text-01"},
        cn=True,
    ),

    # ---------------- 境外（大陆通常需代理） ----------------
    "openai": Provider(   # ChatGPT
        name="openai",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
        models={"default": "gpt-6-luna"}, json_mode=True,
    ),
    "gemini": Provider(
        name="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key_env="GEMINI_API_KEY",
        # 上下文 1,048,576 in / 65,536 out，远超本项目所需；flash-lite 档最省。
        models={"default": "gemini-3.5-flash-lite"},
        # Gemini 的配额报错措辞与 Groq 完全不同：429 RESOURCE_EXHAUSTED，
        # 配额种类写在 quota_id 里（…PerDayPerProjectPerModel… / …PerMinute…）。
        # 用默认那条 Groq 模式会漏判，于是各批处理循环不再 break，而是每批重试三次白等。
        # 只认 PerDay/per day，**不认** RESOURCE_EXHAUSTED——后者在每分钟限流里
        # 同样出现，认了会把瞬时限流当成当日耗尽而放弃整轮（_MINUTE_RE 虽已兜底，
        # 但模式本身也不该依赖兜底）。漏判的代价只是多重试几次，方向是安全的。
        daily_re=re.compile(r"PerDay|per day", re.I),
        json_mode=True,
    ),
    "grok": Provider(     # xAI
        name="grok",
        base_url="https://api.x.ai/v1",
        api_key_env="XAI_API_KEY",
        models={"default": "grok-2-latest"},
    ),
    "claude": Provider(   # Anthropic 原生接口（非 OpenAI 兼容）
        name="claude",
        base_url="https://api.anthropic.com",
        api_key_env="ANTHROPIC_API_KEY",
        models={"default": "claude-haiku-4-5",
                "summarize": "claude-sonnet-5", "events": "claude-sonnet-5"},
        sdk="anthropic",
    ),
}

# 默认尝试顺序：第一个「.env 里有 key」的即为主用，其余作 fallback。
# 可用环境变量 AI_PROVIDERS 覆盖，例如 AI_PROVIDERS=deepseek,qwen
DEFAULT_ORDER = ["groq", "deepseek", "glm", "qwen", "minimax",
                 "openai", "gemini", "grok", "claude", "portkey"]


@dataclass
class Result:
    text: str
    provider: str
    model: str
    usage: object = None  # openai 的 usage 对象（prompt_tokens/completion_tokens/total_tokens）
    # 为什么要带出来：过去只拿 text，「输出被 max_tokens 截断」和「模型把话说完
    # 了但 JSON 语法坏了」在日志里长得一模一样，只能靠猜。有了它，一眼能分。
    # OpenAI 兼容接口叫 finish_reason（截断是 "length"），Anthropic 叫
    # stop_reason（截断是 "max_tokens"），这里统一成一个字段。
    finish_reason: str | None = None


def load_env() -> None:
    """把 .env 里的 KEY=VALUE 读进 os.environ。兼容 UTF-16(BOM)/UTF-8。"""
    if not _ENV.exists():
        return
    raw = _ENV.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16")
    elif raw.startswith(b"\xef\xbb\xbf"):
        text = raw.decode("utf-8-sig")
    else:
        text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def provider_order() -> list[str]:
    # A free-tier Gemini workflow must never silently fail over to a paid key.
    if meter.gemini_only():
        return ["gemini"]
    policy = os.environ.get("BRIEFME_GEMINI_ONLY", "auto").strip().lower()
    if policy not in {"0", "1", "auto"}:
        raise ValueError("BRIEFME_GEMINI_ONLY 只支持 auto、1 或 0")
    if policy == "1" or (policy == "auto" and os.environ.get("GEMINI_API_KEY")):
        return ["gemini"]
    env = os.environ.get("AI_PROVIDERS")
    order = [p.strip() for p in env.split(",")] if env else DEFAULT_ORDER
    return [p for p in order if p in PROVIDERS]


def available_providers() -> list[str]:
    """按顺序返回「.env 里有对应 key」的 provider。"""
    load_env()
    return [p for p in provider_order() if os.environ.get(PROVIDERS[p].api_key_env)]


def _client(p: Provider):
    import httpx
    key = os.environ[p.api_key_env]
    # direct=True 时 trust_env=False，绕过系统代理（校内网关）；否则尊重代理（公网 API）。
    http_client = httpx.Client(trust_env=not p.direct,
                               timeout=httpx.Timeout(90.0, connect=30.0))
    try:
        if p.sdk == "anthropic":
            try:
                from anthropic import Anthropic
            except ImportError as e:
                raise RuntimeError("使用 claude 需要先装 anthropic：pip install anthropic") from e
            return Anthropic(api_key=key, base_url=p.base_url,
                             max_retries=0, http_client=http_client)
        from openai import OpenAI
        headers = {"x-portkey-api-key": key} if p.auth == "portkey" else None
        # max_retries=0：限流(429)由我们自己按 retry-after 精确等待。
        return OpenAI(api_key=key, base_url=p.base_url, max_retries=0,
                      default_headers=headers, http_client=http_client)
    except Exception:
        http_client.close()
        raise


# 已确认不支持 response_format 的模型（被 400 拒过一次就记下来，不再重复试）。
_NO_JSON_MODE: set[str] = set()
_NO_SCHEMA: set[tuple[str, str]] = set()


def _accepts_schema(p: Provider, model: str) -> bool:
    return (p.name in {"gemini", "openai"} and p.json_mode and
            (p.name, model) not in _NO_SCHEMA and model not in _NO_JSON_MODE)



def _call(client, p: Provider, role: str, system: str, user: str,
          max_tokens: int, temperature: float, json_out: bool = False, schema: dict | None = None):
    """按 provider 的 SDK 类型发一次请求，统一返回 (文本, usage, finish_reason)。"""
    model = model_for(p, role)
    if p.sdk == "anthropic":
        # Anthropic 把 system 放顶层参数，不放进 messages
        r = client.messages.create(
            model=model, max_tokens=max_tokens, temperature=temperature,
            system=system, messages=[{"role": "user", "content": user}])
        text = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
        # Anthropic 没有 response_format，json_out 对它只能是提示词约束
        return text, getattr(r, "usage", None), getattr(r, "stop_reason", None)
    kw = ({"max_completion_tokens": max_tokens, "reasoning_effort": "low"}
          if p.name == "openai" and model.startswith(("gpt-5", "gpt-6"))
          else {"max_tokens": max_tokens, "temperature": temperature})
    if schema and _accepts_schema(p, model):
        kw["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "briefme_" + role, "strict": True, "schema": schema}}
    elif json_out and p.json_mode and model not in _NO_JSON_MODE:
        kw["response_format"] = {"type": "json_object"}
    # extra_body 按模型取：同一 provider 下不同模型支持的参数不同（见 Provider.extra）
    raw = client.chat.completions.with_raw_response.create(
        model=model,
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": user}],
        extra_body=p.extra.get(model) or None, **kw)
    _note_headers(model, raw.headers)   # 记录该模型余量，供下次调用前动态节流
    r = raw.parse()
    ch = r.choices[0]
    if getattr(ch.message, "refusal", None) or getattr(ch, "finish_reason", None) == "content_filter":
        return "", getattr(r, "usage", None), "refusal"
    return ((ch.message.content or ""), getattr(r, "usage", None),
            getattr(ch, "finish_reason", None))



def _drop_json_mode(e: Exception, model: str) -> bool:
    """判断这次失败是不是「后端不认 response_format」，是就记下并让调用方去参重试。

    只认最窄的一种：HTTP 400 且报错文案里点名了 response_format。
    其它 400（提示词过长、参数越界等）必须照常抛出——把它们也吞掉重试，
    等于把一个明确的错误变成一次无声的降级，问题会推迟到更难查的地方冒出来。
    """
    if model in _NO_JSON_MODE:
        return False
    if getattr(e, "status_code", None) != 400 or "response_format" not in str(e):
        return False
    _NO_JSON_MODE.add(model)
    print(f"  [JSON 模式] {model} 不支持 response_format，改回提示词约束。")
    return True


# ---------------- 动态节流 ----------------
# 过去用固定 time.sleep(1)：有余量时白等，没余量时又不够，只能靠 429 兜底。
# 改为读 OpenAI 兼容接口通用的 x-ratelimit-* 响应头：只有在本分钟剩余 token
# 确实不够下一次调用时才等，且只等到配额重置那一刻。拿不到头就不等（退化成原来
# 的行为 + 429 重试），不会因为某个 provider 不返回这些头而卡住。
# 按模型记账：不同模型的配额上限与余量是分别返回的（Groq 上 gpt-oss 是 8K TPM、
# llama-3.3-70b 是 12K），混用时若共用一份状态，阶段切换处就会拿上一个模型的
# 余量去判断下一个模型该不该等，白等或漏等。
_RL: dict[str, dict] = {}          # 模型 -> {"remaining": int, "reset": 时间戳}
_LAST_USAGE: dict[str, int] = {}   # 模型 -> 上次实际用量，作为下次的预算估计

# ---------------- 当日用量本地台账 ----------------
# Groq 免费档每个模型每天有 token 上限（gpt-oss-120b 是 20 万），但这个数字
# **不在响应头里**，只有耗尽时的 429 文案才会提到。也就是说跑之前无从判断
# 今天还剩多少。既然每次调用都会返回 usage，就在本地按天累加，做个近似台账。
# 只是近似：换机器、或在别处用同一个 key，这边都统计不到。
_USAGE_LOG = Path(__file__).resolve().parent.parent / "data" / "usage.json"


def _total_tokens(usage) -> int:
    """从各家形状不同的 usage 对象里取总 token 数。

    OpenAI 兼容接口给 total_tokens；Anthropic 给的是 input_tokens/output_tokens，
    没有 total_tokens——只认前者的话，用 Claude 的人台账会永远是空的。
    """
    if usage is None:
        return 0
    tot = getattr(usage, "total_tokens", None)
    if tot:
        return int(tot)
    a = getattr(usage, "input_tokens", 0) or 0
    b = getattr(usage, "output_tokens", 0) or 0
    return int(a) + int(b)


def _record_usage(model: str, tokens: int) -> None:
    if not tokens:
        return
    try:
        import datetime
        day = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        data = {}
        if _USAGE_LOG.exists():
            data = json.loads(_USAGE_LOG.read_text(encoding="utf-8"))
        today = data.setdefault(day, {})
        today[model] = today.get(model, 0) + tokens
        # 只留最近 7 天，避免无限增长
        for old in sorted(data)[:-7]:
            data.pop(old, None)
        _USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        _USAGE_LOG.write_text(json.dumps(data, indent=1), encoding="utf-8")
    except Exception:
        pass                            # 台账失败绝不能影响正常调用


def usage_today() -> dict[str, int]:
    """今日（UTC）各模型的累计 token 用量。"""
    try:
        import datetime
        day = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        return json.loads(_USAGE_LOG.read_text(encoding="utf-8")).get(day, {})
    except Exception:
        return {}


_DUR_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_DUR_RE = re.compile(r"([\d.]+)\s*(ms|s|m|h|d)", re.I)


def _parse_reset(v: str | None) -> float:
    """把 '690ms' / '7.66s' / '7m12s' / '1h2m' 这类时长解析成秒。

    注意 ms 必须先于 m 匹配：Groq 的 TPM 重置常常是 '690ms' 这种亚秒值，
    若按单字符扫描会把它读成 690 分钟，从而把节流变成漫长的空等。
    """
    if not v:
        return 0.0
    total = 0.0
    for num, unit in _DUR_RE.findall(str(v)):
        total += float(num) * _DUR_UNITS[unit.lower()]
    return total


def _note_headers(model: str, h) -> None:
    try:
        rem = h.get("x-ratelimit-remaining-tokens")
        if rem is None:
            return
        limit = h.get("x-ratelimit-limit-tokens")
        _RL[model] = {
            "remaining": int(rem),
            "limit": int(limit) if limit else None,
            "reset": time.time() + _parse_reset(h.get("x-ratelimit-reset-tokens")),
            "at": time.time(),
        }
    except Exception:
        pass                            # 头缺失或格式意外：当作没有余量信息


def pace(model: str, verbose: bool = True) -> None:
    """调用前按该模型的剩余配额等待。余量够就立即返回，不浪费时间。

    只等「攒够这次要用的量」，而不是等配额回满。TPM 是持续回填的令牌桶：
    reset 头给的是回满所需时间，若照它睡，缺 1000 token 也会按缺满桶来等，
    实测能白等好几倍。按 limit/60 的回填速率折算所需秒数才是对的。
    """
    st = _RL.get(model)
    if not st:
        return                                   # 还没见过这个模型，或没有余量头
    need = int(_LAST_USAGE.get(model, 1200) * 1.15)   # 留 15% 余地，避免刚好卡线
    # 桶自上次响应以来已经回填了一部分，先把这部分算进来
    limit = st["limit"]
    rate = (limit / 60.0) if limit else 0.0      # token/秒
    have = st["remaining"] + rate * (time.time() - st["at"])
    if have >= need:
        return
    wait = (need - have) / rate if rate else max(0.0, st["reset"] - time.time())
    if wait <= 0:
        # 没有 limit 也没有有效 reset（有些 provider 只回 remaining 一项）时算不出
        # 该等多久，这时**一秒都不该等**——余量的事交给 429 重试兜底。
        # 注意先判后加余量：反过来会让每次调用都白睡那点余量。
        return
    wait = min(wait + 0.3, MAX_RL_WAIT)
    if verbose and wait >= 1.0:
        # 过去这里是静音的：跑得慢时看不出是在等配额，只能盯着总时长猜
        print(f"  [配额] {model} 余量 {int(have)}/{need}，等待 {wait:.1f}s")
    time.sleep(wait)
    _RL.pop(model, None)                         # 等过就作废，等下次响应头刷新


def _is_rate_limit(e) -> bool:
    return getattr(e, "status_code", None) == 429 or "RateLimit" in type(e).__name__


# 「当日额度耗尽」与「这一分钟发太快」是两回事，必须分开处理：
# 前者要等到明天（Groq 免费档每模型每天 20 万 token），重试多少次都没用，
# 干等只会让程序卡住半小时还什么都没做；后者等几秒就恢复。
# 只认「限流类型」那一段，不能宽松地搜 per day：Groq 的 429 正文末尾常带一句
# 升级推广（…14,400 requests per day on the Dev Tier），宽松匹配会把**每分钟**
# 限流误判成当日额度耗尽，调用方于是直接放弃剩下的批次。
# 实测踩过：论文翻译因此在还剩 50 条时中止并打出「额度耗尽」，
# 但当时本机日用量才 14.6 万 / 20 万，立刻重跑就顺利跑完。
_DAILY_RE = re.compile(r"on (?:tokens|requests) per day|\((?:TPD|RPD)\)", re.I)
_USAGE_RE = re.compile(r"Limit (\d+), Used (\d+)", re.I)


# 「每分钟限流」的标记。这是**负向守卫**，优先级高于下面任何一家的日额度模式。
# 为什么需要它：两家的每分钟报错里都可能同时出现 "per day" 字样——
# Groq 尾部带升级推广语（…14,400 requests per day on the Dev Tier），
# Gemini 的 RESOURCE_EXHAUSTED 正文会列出多条配额。只按「有没有 per day」判，
# 就会把每分钟限流误判成当日耗尽，于是调用方放弃剩下所有批次。
# 反过来先认「每分钟」则不会错：带 per minute / (TPM) / PerMinute 的一定不是日额度。
_MINUTE_RE = re.compile(r"per minute|\((?:TPM|RPM)\)|PerMinute", re.I)


def _daily_re_for(provider: str | None) -> "re.Pattern":
    """某个 provider 的日额度识别模式；没单独配就用默认的 Groq 模式。"""
    p = PROVIDERS.get(provider or "")
    if p is None:
        return _DAILY_RE
    return p.daily_re or _DAILY_RE


def _is_daily_limit(e, provider: str | None = None) -> bool:
    """按 provider 的模式判断。provider=None 表示拿不到上下文，见 is_daily_limit。"""
    if isinstance(e, meter.BudgetReached):
        return True
    text = str(e)
    if _MINUTE_RE.search(text):
        return False                      # 每分钟限流：等几秒就好，绝不是日额度
    if provider is not None:
        return bool(_daily_re_for(provider).search(text))
    # 无上下文时：**任一已启用的 provider** 命中即算。
    # 只对已启用的取并集，而不是对全部 10 家取并集——后者会把没在用的家的
    # 模式也引进来，平白扩大误判面。
    return any(_daily_re_for(n).search(text)
               for n in (available_providers() or [None]))


def is_daily_limit(e) -> bool:
    """这个异常是不是「当日额度用尽」。

    给分批循环的调用方用：日额度耗尽时后面每一批都会以同样的理由失败，
    继续循环只是在刷屏和浪费时间（实测一次跑会连撞十几次）。
    与每分钟限流不同——那个等几秒就好，值得重试。

    调用方（translate/classify/summarize/paperai 的批循环）拿不到是哪个
    provider 抛的异常，所以这里对**已启用的** provider 取并集判断。
    """
    return _is_rate_limit(e) and _is_daily_limit(e)


def limit_reason(error: Exception) -> str:
    """Keep local request caps distinct from an exhausted cloud quota."""
    return str(error) if isinstance(error, meter.BudgetReached) else "接口当日额度已用尽。"


def _daily_usage(e) -> str:
    """从 429 文案里提取「已用/总额」，让用户看得见自己烧到哪了。"""
    m = _USAGE_RE.search(str(e))
    if not m:
        return ""
    limit, used = int(m.group(1)), int(m.group(2))
    return f"（已用 {used:,}/{limit:,}，剩 {limit - used:,}）"


def _retry_after(e, default: float = 20.0) -> float:
    """从 429 里取建议等待秒数：优先 retry-after 头，其次消息里的 'try again in …'。

    时长要整段解析，不能只认「秒」：日额度耗尽时 Groq 给的是
    'try again in 14m16.656s'，若用 `([\\d.]+)s` 去匹配会直接落空，
    结果就是明明知道 14 分钟后恢复，却报不出这个数。
    """
    try:
        ra = e.response.headers.get("retry-after")
        if ra:
            return float(ra) + 1.0
    except Exception:
        pass
    m = re.search(r"(?:try again in |retry in |retryDelay['\": ]+)([\dhms.]+)", str(e), re.I)
    if m:
        secs = _parse_reset(m.group(1))
        if secs > 0:
            return secs + 1.0
    return default


MAX_RL_RETRIES = 6   # 每个 provider 的总尝试次数上限，含首次请求
MAX_RL_WAIT = 75.0   # 单次等待上限（秒）。每分钟配额最多 60 秒就回满，
                     # 建议值若远大于此，说明撞的其实不是分钟级限额，别傻等。
RETRY_503_DELAYS = (5, 15, 30)
COOLDOWN_503 = 60
# 同一模型跨批次、跨任务累计连续 503 次数和最后一次失败的时间。
_BUSY: dict[tuple[str, str], tuple[int, float]] = {}


def _wait_after_503(key: tuple[str, str], retry: int) -> None:
    """连续四次 503 后，下一次实际调用前只等满一分钟，不叠加重试等待。"""
    count, last = _BUSY.get(key, (0, 0.0))
    name, model = key
    if count > len(RETRY_503_DELAYS):
        wait = last + COOLDOWN_503 - time.monotonic()
        if wait > 0:
            meter.check_retry_budget(name)
            print(f"  [连续 {count} 次 503] {name}/{model}，暂停 {wait:.0f}s 后继续。")
            time.sleep(wait)
        _BUSY.pop(key, None)
    elif count and retry:
        meter.check_retry_budget(name)
        wait = RETRY_503_DELAYS[retry - 1]
        print(f"  [503 服务繁忙] {name}/{model}，等待 {wait}s 后重试 ({retry}/{len(RETRY_503_DELAYS)})…")
        time.sleep(wait)


def model_for(p: Provider, role: str) -> str:
    """按角色取模型；未单独配置的角色回退到 default（再回退到任意一个）。"""
    override = os.getenv(f"BRIEFME_{p.name.upper()}_{role.upper()}_MODEL", "").strip()
    default = os.getenv(f"BRIEFME_{p.name.upper()}_MODEL", "").strip()
    return override or default or p.models.get(role) or p.models.get("default") or next(iter(p.models.values()))


def model_signature(role: str) -> str:
    """Never load credentials for a local-only cache lookup."""
    order = provider_order()
    names = [n for n in order if os.getenv(PROVIDERS[n].api_key_env)] or order
    return ",".join(f"{n}/{model_for(PROVIDERS[n],role)}" for n in names)


def _metered_call(client, p, role, system, user, max_tokens, temperature, json_out, schema):
    model = model_for(p, role)
    try:
        attempt = meter.reserve(p.name, model, role)
    except sqlite3.OperationalError as exc:
        if "no such table: ai_requests" not in str(exc):
            raise
        db.init()  # Also support standalone modules on an older database.
        attempt = meter.reserve(p.name, model, role)
    try:
        result = _call(client, p, role, system, user, max_tokens, temperature, json_out, schema)
    except Exception as exc:
        daily = _is_rate_limit(exc) and _is_daily_limit(exc, p.name)
        meter.finish(attempt, "daily_limit" if daily else str(getattr(exc, "status_code", None) or "error"))
        raise
    text, usage, finish = result
    status = finish if finish in {"length", "max_tokens", "refusal"} else ("ok" if text.strip() else "empty")
    meter.finish(attempt, status, usage, _total_tokens(usage) if usage is not None else None)
    return result


# A depleted provider/model is skipped by later batches until its advertised reset.
_DAILY_BLOCKED: dict[tuple[str, str], tuple[float, Exception]] = {}


def complete(role: str, system: str, user: str, max_tokens: int = 1024,
             temperature: float = 0.3, json_out: bool = False, schema: dict | None = None,
             *, provider: str | None = None, attempts: int = MAX_RL_RETRIES) -> Result:
    provs = available_providers()
    if provider:
        provs = [name for name in provs if name == provider]
    if not 1 <= attempts <= MAX_RL_RETRIES:
        raise ValueError("attempts 超出允许范围")
    if not provs:
        raise RuntimeError("没有可用的 AI provider，请检查项目 .env 配置。")
    last = None
    attempted = False
    for name in provs:
        p = PROVIDERS[name]
        mdl = model_for(p, role)
        key = (name, mdl)
        blocked = _DAILY_BLOCKED.get(key)
        if blocked and blocked[0] > time.monotonic():
            # The cached 429 belongs to an earlier call. A fallback may still be available.
            last = meter.BudgetReached(f"{name}/{mdl} 当日额度已用尽{_daily_usage(blocked[1])}。")
            last.attempted = attempted
            continue
        _DAILY_BLOCKED.pop(key, None)
        client = None
        retries_503 = 0
        try:
            client = _client(p)
            for attempt in range(attempts):
                try:
                    _wait_after_503(key, retries_503)
                    pace(mdl)
                    text, usage, fin = _metered_call(client, p, role, system, user,
                                                    max_tokens, temperature, json_out or bool(schema), schema)
                    _BUSY.pop(key, None)
                    tok = _total_tokens(usage)
                    if tok:
                        _LAST_USAGE[mdl] = tok
                        _record_usage(mdl, tok)
                    return Result(text=text, provider=name, model=mdl, usage=usage,
                                  finish_reason=fin)
                except Exception as e:
                    last = e
                    if isinstance(e, meter.BudgetReached):
                        raise
                    attempted = True
                    if getattr(e, "status_code", None) == 503:
                        count = _BUSY.get(key, (0, 0.0))[0] + 1
                        _BUSY[key] = (count, time.monotonic())
                        if retries_503 < len(RETRY_503_DELAYS) and attempt < attempts - 1:
                            retries_503 += 1
                            continue
                    else:
                        _BUSY.pop(key, None)
                    if (schema and _accepts_schema(p, mdl) and getattr(e, "status_code", None) == 400
                            and re.search(r"response[_ ]?(?:format|schema)|json[_ ]?schema|additionalproperties",
                                          str(e), re.I)):
                        _NO_SCHEMA.add(key)
                        print(f"  [{mdl}] 暂不支持该结构约束，本进程回退普通 JSON。")
                        continue
                    if (json_out or schema) and _drop_json_mode(e, mdl):
                        continue
                    if _is_rate_limit(e) and _is_daily_limit(e, name):
                        wait = max(1.0, meter.until_reset() if name == "gemini"
                                   else _retry_after(e, default=86400.0))
                        _DAILY_BLOCKED[key] = (time.monotonic() + wait, e)
                        print(f"  [当日额度用尽] {name}{_daily_usage(e)}，约 {wait / 60:.0f} 分钟后恢复；后续批次跳过该模型。")
                        break
                    if _is_rate_limit(e) and attempt < attempts - 1:
                        meter.check_retry_budget(name)
                        wait = min(_retry_after(e), MAX_RL_WAIT)
                        print(f"  [限流] {name}，等待 {wait:.0f}s 后重试 ({attempt + 1}/{MAX_RL_RETRIES})…")
                        time.sleep(wait)
                        continue
                    print(f"[provider {name} 失败] {type(e).__name__}: {e}")
                    break
        except meter.BudgetReached as exc:
            exc.attempted = attempted
            raise
        except Exception as e:
            last = e
            print(f"[provider {name} 初始化失败] {type(e).__name__}: {e}")
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
    raise last or RuntimeError("所有 AI provider 均不可用")


def _loads(s: str):
    """先按严格模式解析，失败再放宽「字符串内的裸控制字符」这一条。

    为什么必须放宽：模型偶尔会把输入行原样回显进字段值。翻译的输入是
    「短ID<tab>标题」，回显时那个**字面制表符**就被带进了 JSON 字符串里。
    JSON 规范不允许字符串内出现裸控制字符（U+0000–U+001F），严格模式会对
    整段抛 Invalid control character —— **一条畸形数据让整批全部作废**。

    实测代价很实：一次翻译 8 批里有 4 批因此颗粒无收，200 条一条都没入库，
    而日志显示的是送入条数，看上去完全正常。

    strict=False 只影响这一条规则，括号配对、逗号、转义等语法照常校验，
    坏 JSON 仍然会抛错，不会把垃圾当成功。
    """
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return json.loads(s, strict=False)


def _scan(t: str):
    """扫一遍 JSON 文本，返回 (未闭合的左括号栈, 最后一个右括号的下标)。

    必须跟踪「是否在字符串内」并处理反斜杠转义：标题里出现的花括号、方括号
    如果被当成结构括号计入栈，补括号只会补出更坏的东西。
    """
    stack, last_close, in_str, esc = [], -1, False, False
    for i, c in enumerate(t):
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "[{":
            stack.append(c)
        elif c in "]}":
            if not stack:
                return stack, last_close     # 括号本身就是坏的，交给上层放弃
            stack.pop()
            last_close = i
    return stack, last_close


def _close_brackets(t: str) -> str | None:
    """给截断在半路的 JSON 补齐右括号；补不了返回 None。

    为什么原来的「取最外层 {…} 切片」救不了截断：对
    {"items":[{..},{..},{"id":"ab 这种输入，rfind("}") 落在最后一个完整元素上，
    切出来是 {"items":[{..},{..}} —— 数组仍然没闭合，照样解析失败。
    正确做法是先砍到最后一个完整元素，再按剩余的栈把括号补齐。
    """
    stack, last_close = _scan(t)
    if not stack or last_close < 0:
        return None                          # 没截断，或一个完整元素都没有
    head = t[:last_close + 1]
    stack2, _ = _scan(head)
    if not stack2:
        return None
    head = head.rstrip().rstrip(",")
    return head + "".join("}" if c == "{" else "]" for c in reversed(stack2))


def _strip_trailing_commas(text: str) -> str:
    """Remove commas before closing brackets only outside JSON strings."""
    out = []
    in_string = escaped = False
    for i, char in enumerate(text):
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == ',':
            following = i + 1
            while following < len(text) and text[following] in ' \t\r\n':
                following += 1
            if following < len(text) and text[following] in '}]':
                continue
        out.append(char)
    return ''.join(out)


def _candidates(t: str):
    """依次产出「可能是合法 JSON」的候选串，从最保守到最激进。"""
    candidates = [t]
    # 前后带解说文字时，取最外层的一对括号
    for open_c, close_c in (("{", "}"), ("[", "]")):
        i, j = t.find(open_c), t.rfind(close_c)
        if 0 <= i < j:
            candidates.append(t[i:j + 1])
    # 尾随逗号：{"a":1,} / [1,2,]
    for candidate in candidates:
        yield candidate
        cleaned = _strip_trailing_commas(candidate)
        if cleaned != candidate:
            yield cleaned
    # 截断在半路
    fixed = _close_brackets(t)
    if fixed:
        yield fixed


def parse_json(text: str):
    """从可能带 ```json 围栏或多余文字的回复里抽出 JSON 对象/数组。"""
    if not isinstance(text, str) or not text:
        return None
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.IGNORECASE).strip()
    for cand in _candidates(t):
        try:
            return _loads(cand)
        except json.JSONDecodeError:
            continue
    return None


def parse_items(text: str, key: str = "items") -> list:
    r"""列表型载荷的容错解析：**一条坏数据只该丢一条，不该丢整批**。

    parse_json 能整段走通就用它的结果。整段坏掉时（模型偶尔在某一条里漏转义
    引号、多写一个逗号，或把输出截断在半路）退化成逐个对象扫描：本项目送给
    模型的载荷全是**扁平**对象——{"id":..,"zh":..}、{"id":..,"categories":[..]}、
    {"title":..,"summary":..,"ids":[..]}——内部不含嵌套花括号，所以
    \{[^{}]*\} 足以把每条独立切出来分别解析，坏的那条自己失败即可。
    实测「25 条全灭」的批次可以救回 22-24 条。

    前提提醒：一旦往载荷里加了嵌套对象，这个正则就不再成立，
    需要换成带括号配对的扫描（_scan 已经有现成的逻辑）。
    """
    return parse_items_detail(text, key)[0]


def _valid_item(item) -> bool:
    if not isinstance(item, dict):
        return False
    for key in ("id", "zh", "en", "title", "summary", "reason"):
        if key in item and not isinstance(item[key], str):
            return False
    for key in ("ids", "categories"):
        if key in item and (not isinstance(item[key], list)
                            or any(not isinstance(v, str) for v in item[key])):
            return False
    return "uncertain" not in item or isinstance(item["uncertain"], bool)


def parse_items_detail(text: str, key: str = "items") -> tuple[list, str]:
    """同 parse_items，但一并返回解析方式，供调用方如实归因。

    方式取值：
      "json"    整段 JSON 解析成功，条数就是模型给的条数；
      "salvage" 整段坏掉、靠逐条扫描抢救出来的，缺的那几条是**被解析吃掉的**；
      "invalid_items" JSON 完整但部分条目字段类型错误，已过滤；
      "none"    什么都没救出来。
    区分前两者很有必要：都表现为「条数比送入的少」，但一个是模型少答了，
    一个是我们没解析出来，处理方向完全不同，日志混作一谈就查不下去了。
    """
    data = parse_json(text)
    if isinstance(data, dict):
        got = data.get(key)
        if isinstance(got, list) and got:
            valid = [item for item in got if _valid_item(item)]
            return valid, "json" if len(valid) == len(got) else "invalid_items"
    elif isinstance(data, list) and data:
        valid = [item for item in data if _valid_item(item)]
        return valid, "json" if len(valid) == len(data) else "invalid_items"
    if not isinstance(text, str) or not text:
        return [], "none"
    out = []
    for m in re.finditer(r"\{[^{}]*\}", text):
        try:
            obj = _loads(m.group(0))
        except json.JSONDecodeError:
            continue                          # 坏的只丢这一条
        if _valid_item(obj):
            out.append(obj)
    return out, ("salvage" if out else "none")


def short_id(item, key: str = "id") -> str:
    """从一条 item 里取短ID，容忍模型把整行「短ID<tab>标题」回显进 id 字段。

    见 aa8c3e7：取第一个制表符之前的部分就能还原出短ID，不必丢掉这一条。
    """
    value = item.get(key, "") if isinstance(item, dict) else ""
    return value.split("\t", 1)[0].strip() if isinstance(value, str) else ""


def map_items(items: list, id_map: dict, value_key: str = "zh"):
    """把模型条目映射回真实 ID，返回 (可用的 [(真实ID, 值)], ID对不上数, 值为空数)。

    写库由调用方自己做（各模块的目标表不同），这里只负责映射和计数。
    抽出来是因为 translate 和 paperai 的归因逻辑完全一样，各写一份就会出现
    一边修了、另一边还在打「模型只返回 25 条」这种自相矛盾日志的情况。
    """
    pairs, unmapped, empty = [], 0, 0
    for item in items:
        full = id_map.get(short_id(item))
        raw = item.get(value_key) if isinstance(item, dict) else None
        val = raw.strip() if isinstance(raw, str) else ""
        if not full:
            unmapped += 1
        elif not val:
            empty += 1
        else:
            pairs.append((full, val))
    return pairs, unmapped, empty


def explain_shortfall(n_batch: int, ok: int, items: list, text: str, fin=None,
                      unmapped: int = 0, empty: int = 0, dup: int = 0,
                      mode: str = "json") -> str:
    """如实说清楚为什么没能全部落库。

    过去只分「解析失败」和「模型只返回 N 条」两种，于是出现过
    「24/25 条 —— 1 条未落库：模型只返回 25 条」这种自相矛盾的日志：
    模型确实返回了 25 条，真正的原因是其中一条 ID 对不上或译文为空。
    """
    if not items:
        tail = f"，finish_reason={fin}" if fin else ""
        return f"JSON 解析失败（模型输出 {len(text)} 字符{tail}）"
    parts = []
    if len(items) < n_batch:
        # 「模型少答了」和「JSON 坏了只抢救回这些」必须分开说，否则查不下去
        if mode == "invalid_items":
            parts.append(f"已过滤字段类型错误的条目，剩余 {len(items)} 条")
        else:
            parts.append(f"JSON 局部损坏，只抢救回 {len(items)} 条"
                         if mode == "salvage" else f"模型只返回 {len(items)} 条")
    if unmapped:
        parts.append(f"{unmapped} 条 ID 对不上")
    if empty:
        parts.append(f"{empty} 条译文为空")
    if dup:
        parts.append(f"{dup} 条 ID 重复")
    return "；".join(parts) or f"模型返回 {len(items)} 条但只落库 {ok} 条"


# 解析失败的原始输出落盘处；data/ 已在 .gitignore 里。
_BAD_DIR = Path(__file__).resolve().parent.parent / "data" / "badjson"
_BAD_KEEP = 50


def dump_bad(role: str, tag: str, text: str) -> str | None:
    """把解析失败的原始输出写到 data/badjson/，返回路径；失败返回 None。

    过去日志里只有一个字符数，等发现丢数据时原始输出早没了，「被截断」和
    「语法坏了」根本分不出来，只能靠反推。几 KB 的落盘换来下次一眼看清。
    整体吞异常：debug 辅助绝不能反过来把主流程搞挂。
    """
    try:
        _BAD_DIR.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{role}-{tag}")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        f = _BAD_DIR / f"{safe}-{stamp}.txt"
        n = 2
        while f.exists():                     # 同一秒内重试会撞名
            f = _BAD_DIR / f"{safe}-{stamp}-{n}.txt"
            n += 1
        f.write_text(text or "", encoding="utf-8")
        olds = sorted(_BAD_DIR.glob("*.txt"), key=lambda q: q.stat().st_mtime)
        for q in olds[:-_BAD_KEEP]:
            q.unlink()
        return str(f)
    except Exception:
        return None


def quota_report() -> None:
    """Show local counters without consuming a provider request."""
    load_env()
    db.init()
    stats = meter.stats()
    cap = stats["cap"] if stats["cap"] is not None else "未设置"
    print(f"Gemini 本机请求（太平洋时间 {stats['day']}）：{stats['used']}，本地日上限：{cap}")
    print("最近七个配额日（含失败与重试）：")
    for row in stats["rows"]:
        print(f"  {row['quota_day']} {row['model']} {row['role']}: "
              f"{row['requests']} 次，{row['tokens'] or 0:,} tokens（已上报）")
    print("项目实际额度请看 https://aistudio.google.com/rate-limit")


def smoke_test() -> None:
    """python -m newsagg.ai --smoke-test 用当前主用 provider 发一句最小请求。"""
    provs = available_providers()
    print("可用 provider（按顺序）:", provs or "（无——检查 .env 是否有对应 key）")
    if not provs:
        return
    try:
        r = complete("classify",
                     "You are a helpful assistant. Answer in one short word only.",
                     "Reply with exactly: ok", max_tokens=200)
        print(f"✅ 成功  provider={r.provider}  model={r.model}")
        print(f"回复: {r.text.strip()!r}")
        u = r.usage
        if u is not None:
            print(f"token 用量: prompt={getattr(u,'prompt_tokens',None)} "
                  f"completion={getattr(u,'completion_tokens',None)} "
                  f"total={getattr(u,'total_tokens',None)}")
    except Exception as e:
        print(f"❌ 失败: {type(e).__name__}: {e}")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="AI 配额与连通性")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--quota", action="store_true", help="本地统计，不调用模型（默认）")
    group.add_argument("--smoke-test", action="store_true", help="发送真实测试请求，消耗额度")
    if parser.parse_args().smoke_test:
        smoke_test()
    else:
        quota_report()
