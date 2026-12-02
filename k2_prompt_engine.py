"""K2 动画提示词引擎（k2-anime-prompt-engine 的本地实现）。

职责：把一句中文/英文的场景想法，转成 Krea 2 / K2 图像模型可用的
自然语言英文提示词（仅 SFW）。

优化要点：
- 规则原文从 data/k2_system_prompt.txt 读取（已补全无截断版）
- 单次生成 maxOutputTokens=2048，并检测 MAX_TOKENS 避免半句截断
- 批量抽词（n>1）默认合并为 1 次 API 请求返回 JSON 数组，RPM 消耗降低为 1/n，大幅减少 429
- 400/404/429/500/502/503 智能降级 + thinkingConfig 兼容回退
- 当云端 Gemini 全部限流或高负载时，自动回退本机 local_llm（127.0.0.1:8090）兜底
"""
from __future__ import annotations

import json
import random
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"

# 完整技能原文（热读取，按 mtime 自动更新）；缺失时回退 data/k2_system_prompt.txt
K2_ANIME_SKILL_FILE = Path(__file__).with_name("prompts") / "krea2-anime-prompt-engine.md"
_K2_SKILL_CACHE: dict[str, Any] = {"mtime": 0.0, "text": ""}
SYS_FILE = Path(__file__).with_name("data") / "k2_system_prompt.txt"
CFG_FILE = Path(__file__).with_name("config.json")

SAFE_MSG = ("这条描述涉及性化/暴露内容，按引擎的 SFW 规则我不能写。"
            "可以改成：全年龄向的服装（长袖衬衫、开衫、及膝裙）、公共场景、自然姿态。")


class SafetyBlock(RuntimeError):
    """模型判定不安全（finishReason=SAFETY）时抛这个。"""


MODEL_CHAIN = [
    "gemini-4-hydrogen",
    "gemini-3-flash-preview",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite-preview",
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-flash-latest",
]

# 短期熔断冷却：429/503/超时的模型跳过，避免每次请求都反复撞限流/高负载模型
_COOLDOWN: dict[str, float] = {}
# 不支持 thinkingConfig={thinkingBudget:0} 的模型集合（遇 400 自动记忆并跳过 thinkingConfig）
_NO_THINK_MODELS: set[str] = {"gemini-3.5-flash-lite", "gemini-flash-lite-latest"}


def _ordered_chain(preferred: str) -> list[str]:
    now = time.time()
    raw = [preferred] + [m for m in MODEL_CHAIN if m != preferred]
    healthy = [m for m in raw if _COOLDOWN.get(m, 0) <= now]
    cooling = [m for m in raw if _COOLDOWN.get(m, 0) > now]
    return healthy + cooling


def compact_system_prompt() -> str:
    """本地小模型（4096 ctx）专用精简规则：读 data/k2_system_prompt.txt，缺失退回内置。"""
    try:
        txt = SYS_FILE.read_text(encoding="utf-8").strip()
        if len(txt) > 200:
            return txt
    except Exception:
        pass
    return ENGINE_SYS


def system_prompt() -> str:
    """云端 Gemini / CLI 专用：热读取本机完整 krea2-anime-prompt-engine 技能原文（73KB 梨花版），缺失退回精简版。"""
    try:
        st = K2_ANIME_SKILL_FILE.stat()
        if st.st_mtime != _K2_SKILL_CACHE["mtime"] or not _K2_SKILL_CACHE["text"]:
            raw = K2_ANIME_SKILL_FILE.read_text(encoding="utf-8").strip()
            if len(raw) > 500:
                _K2_SKILL_CACHE["mtime"] = st.st_mtime
                _K2_SKILL_CACHE["text"] = raw
        if _K2_SKILL_CACHE["text"]:
            return _K2_SKILL_CACHE["text"]
    except Exception:
        pass
    return compact_system_prompt()


ENGINE_SYS = """You are the Krea 2 anime prompt engine (SFW only).

TASK: turn the user's scene idea (Chinese or English) into ONE English prompt for the
Krea 2 image model. Write natural, flowing English prose, not a tag dump:
55-100 words, complete grammatical sentences.

HARD RULES
- SFW ONLY. No nudity, no sexualisation, no lingerie, no suggestive posing.
- Do not add style words (anime, illustration, painting, cel shading) unless the user explicitly asks for a style.
- Do not use buzzwords like "masterpiece, best quality, 8k, ultra detailed".
- No preamble, no quotes, no numbering, no Chinese characters. Output the prompt only.
"""

THEMES = [
    "夏日庭院", "雨后街道", "图书馆午后", "海边黄昏", "樱花树下", "雪夜窗前",
    "咖啡店靠窗位", "旧书店楼梯", "天台夕阳", "神社石阶", "夜樱灯会", "电车车厢",
    "花火大会", "清晨厨房", "阁楼天窗", "雨夜便利店", "秋日公园长椅", "海边长廊",
    "图书馆书架间", "音乐教室", "和室廊下", "海边防波堤", "林间小径", "黄昏屋顶水箱",
    "露营帐篷外", "屋顶晾衣绳", "旧校舍走廊", "深夜地铁站台", "温室花房", "海边岩场",
]

MOODS = [
    "安静温柔", "略显寂寞", "清爽活泼", "神秘静谧", "慵懒午后", "雨后清新",
    "夜色微凉", "夏日微风", "初雪寂静", "黄昏微暖",
]


def build_idea(theme: str = "", mood: str = "", avoid: list[str] | None = None) -> str:
    """用户给了主题就原样交给引擎；没给才用主题池随机。"""
    t = (theme or "").strip()
    if t:
        s = t if len(t) > 3 else f"画一个女孩：{t}"
    else:
        pool_theme = random.choice(THEMES)
        m = (mood or "").strip()
        s = f"画一个女孩，场景是{pool_theme}" + (f"，情绪偏{m}" if m else "") + "。"
    if avoid:
        brief = " / ".join(x[:80] for x in avoid[-4:] if x)
        if brief:
            s += f"\n避免与以下已有画面重复（请换不同角色/动作/景别/光线）：{brief}"
    return s


def _post(key: str, model: str, idea: str, temperature: float = 1.0,
          *, max_tokens: int = 2048, use_thinking_cfg: bool = True,
          sys_override: str | None = None, req_timeout: float = 14.0) -> tuple[str, str]:
    url = GEMINI_URL.format(model=model, key=key)
    eff_think = bool(use_thinking_cfg) and (model not in _NO_THINK_MODELS)
    gen_cfg: dict[str, Any] = {
        "temperature": float(temperature),
        "maxOutputTokens": int(max_tokens if eff_think else max(max_tokens, 4096)),
        "topP": 0.95,
    }
    if eff_think:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
    body = {
        "systemInstruction": {"parts": [{"text": sys_override if sys_override is not None else system_prompt()}]},
        "contents": [{"role": "user", "parts": [{"text": idea}]}],
        "generationConfig": gen_cfg,
        "safetySettings": [
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_LOW_AND_ABOVE"},
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_MEDIUM_AND_ABOVE"},
        ],
    }
    d = _gemini_http_post(url, body, timeout=max(6.0, float(req_timeout)))
    cands = d.get("candidates") or []
    if not cands:
        fb = (d.get("promptFeedback") or {}).get("blockReason")
        raise RuntimeError(f"被拦（{fb or '空结果'}）")
    parts = ((cands[0].get("content") or {}).get("parts") or [])
    text = " ".join(str(p.get("text") or "") for p in parts if not p.get("thought")).strip()
    fr = str(cands[0].get("finishReason") or "")
    if not text:
        if fr.upper() in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST"):
            raise SafetyBlock(fr)
        raise RuntimeError(f"空文本（finishReason={fr}）")
    return text, fr


def _post_local_llm(idea: str, temperature: float = 0.9, max_tokens: int = 1024) -> str:
    """当 Gemini 全部 429/503 时，尝试本机 local_llm（OpenAI 兼容接口）兜底。"""
    port = 8090
    try:
        cfg = json.loads(CFG_FILE.read_text(encoding="utf-8"))
        ll = cfg.get("local_llm") or {}
        if not ll.get("enabled"):
            raise RuntimeError("local_llm 未启用")
        port = int(ll.get("port") or 8090)
    except Exception:
        pass
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    body = {
        "model": "local",
        "messages": [
            {"role": "system", "content": compact_system_prompt()},
            {"role": "user", "content": idea},
        ],
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=45) as r:
        d = json.loads(r.read())
    msg = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    # 去掉 Qwen3 可能带的 <think>...</think>
    msg = re.sub(r"<think>.*?</think>", "", msg, flags=re.S).strip()
    if not msg:
        raise RuntimeError("local_llm 返回空文本")
    return msg


def _clean(text: str) -> str:
    t = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S)
    t = " ".join(t.split())
    t = t.replace("**", "").replace("__", "")
    t = t.strip('"').strip("'").strip()
    for bad in ("Prompt:", "prompt:", "Here is", "Here's", "Sure,", "Sure!"):
        if t.startswith(bad):
            t = t[len(bad):].lstrip(" :")
    for marker in ("user specified", "No style mentioned", "Camera &", "Self-check", "自检"):
        i = t.find(marker)
        if i >= 0:
            t = t[:i].strip()
    return t.strip()


BAD_MARKERS = ("user specified", "style mentioned", "**", "Camera &", "自检", "字数", "word count")


def _looks_valid(text: str) -> bool:
    if any(m in text for m in BAD_MARKERS):
        return False
    if len(text.split()) < 18:
        return False
    if sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff") > 4:
        return False
    return True


def _trim_incomplete_sentence(text: str) -> str:
    """如果模型碰巧在半句截断，退回到最后一个完整句号。"""
    t = text.strip()
    if not t or t[-1] in ".!?\"'":
        return t
    last_dot = max(t.rfind("."), t.rfind("!"), t.rfind("?"))
    if last_dot >= 60:
        return t[:last_dot + 1].strip()
    return t


def _call_with_fallback(api_key: str, model: str, idea: str, *,
                        temperature: float = 1.0, max_tokens: int = 2048,
                        retries: int = 5, sys_override: str | None = None,
                        total_budget: float = 42.0) -> tuple[str, str, int]:
    """带总耗时预算（42s）、熔断跳过、模型降级与本地 LLM 兜底的统一调用。"""
    chain = _ordered_chain(model)
    idx = 0
    use_thinking = True
    last_err = ""
    deadline = time.time() + float(total_budget)
    for attempt in range(1, max(1, min(retries, len(chain) + 1)) + 1):
        rem = deadline - time.time()
        if rem < 4.0:
            last_err = last_err or "云端响应超时"
            break
        cur_model = chain[min(idx, len(chain) - 1)]
        try:
            text, fr = _post(api_key, cur_model, idea, temperature,
                             max_tokens=max_tokens, use_thinking_cfg=use_thinking,
                             sys_override=sys_override, req_timeout=min(22.0, rem))
            if fr.upper() == "MAX_TOKENS":
                trimmed = _trim_incomplete_sentence(text)
                if len(trimmed.split()) >= 25:
                    return trimmed, cur_model, attempt
                max_tokens = min(4096, max_tokens * 2)
                continue
            return text, cur_model, attempt
        except SafetyBlock:
            raise
        except urllib.error.HTTPError as e:
            body = e.read()[:240].decode("utf-8", "ignore")
            last_err = f"HTTP {e.code}: {body}"
            if e.code == 400 and cur_model not in _NO_THINK_MODELS:
                _NO_THINK_MODELS.add(cur_model)
                continue
            if e.code in (400, 404, 429, 500, 502, 503):
                if e.code == 429:
                    _COOLDOWN[cur_model] = time.time() + 300
                elif e.code in (500, 502, 503):
                    _COOLDOWN[cur_model] = time.time() + 90
                if idx + 1 < len(chain):
                    nxt = chain[idx + 1]
                    print(f"  [{cur_model}] {e.code}，熔断并降级到 {nxt}", flush=True)
                    idx += 1
                    continue
                raise RuntimeError(f"Gemini {last_err}") from None
            raise RuntimeError(f"Gemini {last_err}") from None
        except Exception as e:
            last_err = str(e)
            _COOLDOWN[cur_model] = time.time() + 90
            if idx + 1 < len(chain):
                nxt = chain[idx + 1]
                print(f"  [{cur_model}] 异常({last_err[:80]})，熔断 90s 并降级到 {nxt}", flush=True)
                idx += 1
                continue
            break

    # 云端全部失败时尝试本地 LLM 兜底
    try:
        local_text = _post_local_llm(idea, temperature=min(0.95, temperature), max_tokens=max_tokens)
        print("  [gemini 全部失败] 已自动切到本地 local_llm 兜底", flush=True)
        return local_text, "local-llm", retries
    except Exception:
        raise RuntimeError(
            f"Gemini 暂不可用（{last_err or '限流 429 / 高负载 503'}），且本地 LLM 未启动"
        ) from None


def generate(api_key: str, *, model: str = "gemini-4-hydrogen", theme: str = "",
             mood: str = "", avoid: list[str] | None = None,
             temperature: float = 0.95, retries: int = 5) -> dict[str, Any]:
    """生成一条提示词，带降级、防截断与去重。"""
    t0 = time.time()
    last = ""
    for attempt in range(1, 3):
        idea = build_idea(theme, mood, (avoid or []) + ([last] if last else []))
        try:
            raw, used_model, inner_attempts = _call_with_fallback(
                api_key, model, idea, temperature=temperature, max_tokens=2048, retries=retries
            )
        except SafetyBlock:
            return {"prompt": "", "refused": True, "message": SAFE_MSG,
                    "model": model, "took_ms": int((time.time() - t0) * 1000)}
        text = _trim_incomplete_sentence(_clean(raw))
        if not _looks_valid(text):
            zh = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
            if zh >= 6:
                return {"prompt": "", "refused": True, "message": text,
                        "model": used_model, "took_ms": int((time.time() - t0) * 1000)}
            last = text
            continue
        return {
            "prompt": text,
            "theme": idea.split("\n")[0],
            "model": used_model,
            "took_ms": int((time.time() - t0) * 1000),
            "attempts": inner_attempts,
        }
    raise RuntimeError("Gemini 没有返回符合规范的英文提示词，请稍后重试")


def _parse_batch_json(raw: str, n: int) -> list[str]:
    """从模型输出里提取 JSON 字符串数组（兼容偶发的 markdown 代码块或编号列表）。"""
    s = re.sub(r"<think>.*?</think>", "", str(raw or ""), flags=re.S).strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I).strip()
    # 1) 直接解析 JSON 数组
    l, r = s.find("["), s.rfind("]")
    if l >= 0 and r > l:
        try:
            arr = json.loads(s[l:r + 1])
            if isinstance(arr, list):
                cleaned = [_trim_incomplete_sentence(_clean(x)) for x in arr if isinstance(x, str)]
                valid = [x for x in cleaned if _looks_valid(x)]
                if valid:
                    return valid[:n]
        except Exception:
            pass
    # 2) 回退：按编号行或空行切分
    chunks = [c.strip() for c in re.split(r"\n\s*\n|(?m)^\s*\d+[\.\)]\s+", s) if c.strip()]
    valid = []
    for c in chunks:
        c2 = _trim_incomplete_sentence(_clean(c))
        if _looks_valid(c2):
            valid.append(c2)
    return valid[:n]


def generate_batch(api_key: str, n: int = 4, **kw) -> dict[str, Any]:
    """生成 n 条互不重复的提示词。n>1 时优先用 1 次批量请求减少 429 限流。"""
    n = max(1, min(8, int(n)))
    if n == 1:
        r = generate(api_key, **kw)
        return {"prompts": [r], "count": 1}

    t0 = time.time()
    theme = str(kw.get("theme") or "").strip()
    mood = str(kw.get("mood") or "").strip()
    model = str(kw.get("model") or "gemini-4-hydrogen")
    temperature = float(kw.get("temperature") or 0.95)
    retries = int(kw.get("retries") or 5)

    if theme:
        base_req = f"围绕「{theme}」创作 {n} 组彼此明显不同（不同角色或不同动作、服装、光线、构图）的画面提示词。"
    else:
        picks = random.sample(THEMES, min(n, len(THEMES)))
        base_req = f"分别围绕以下 {n} 个场景创作 {n} 组彼此不同的单人画面提示词：{'、'.join(picks)}。"
    if mood:
        base_req += f" 整体情绪偏{mood}。"
    batch_idea = (
        base_req
        + f"\n严格只输出一个合法 JSON 字符串数组，包含正好 {n} 条英文自然语言提示词，"
        + "每条 55–100 词，完整句子收尾，不要 markdown 代码块，不要解释。"
    )

    batch_sys = (
        system_prompt()
        + "\n\n---\n【批量输出覆盖协议（本次请求专用）】\n"
        "本次用户请求一次生成 N 条彼此明显不同的提示词。请完整遵循以上所有纯 SFW 安全边界、自然语言表达、画风路由、角色/IP 绑定、语义词库调用与冲突消解规则，"
        "但将输出格式覆盖为：严格只输出一个合法 JSON 字符串数组（包含正好 N 条完整的英文自然语言提示词，不要 markdown 代码块、不要编号、不要解释或自检报告）。"
        "若用户请求触犯纯 SFW 边界，则直接输出简短中文拒绝说明与安全替代建议。"
    )
    try:
        raw, used_model, attempts = _call_with_fallback(
            api_key, model, batch_idea, temperature=temperature, max_tokens=2400,
            retries=5, sys_override=batch_sys, total_budget=45.0
        )
        zh = sum(1 for ch in raw if "\u4e00" <= ch <= "\u9fff")
        parsed = _parse_batch_json(raw, n)
        if not parsed and zh >= 6:
            return {
                "prompts": [{"prompt": "", "refused": True, "message": _clean(raw),
                             "model": used_model, "took_ms": int((time.time() - t0) * 1000)}],
                "count": 1,
            }
        if parsed:
            took = int((time.time() - t0) * 1000)
            out = [{"prompt": p, "theme": theme or "随机", "model": used_model,
                    "took_ms": took, "attempts": attempts} for p in parsed]
            return {"prompts": out, "count": len(out)}
    except SafetyBlock:
        return {
            "prompts": [{"prompt": "", "refused": True, "message": SAFE_MSG,
                         "model": model, "took_ms": int((time.time() - t0) * 1000)}],
            "count": 1,
        }

    raise RuntimeError("Gemini 批量抽词解析为空，请重试或切换词库")


# ───────── Gemini CLI（走会员 OAuth 额度，不消耗 API 免费层）─────────
CLI_PATH = r"D:\nodejs\gemini.cmd"


def cli_available() -> tuple[bool, str]:
    """返回 (可用, 说明)。"""
    cred = Path.home() / ".gemini" / "oauth_creds.json"
    if not Path(CLI_PATH).is_file():
        return False, "gemini CLI 没装"
    if not cred.is_file():
        return False, "CLI 已装但没登录（需要在那台机器上跑一次 gemini 并选 Login with Google）"
    return True, "ok"


def generate_cli(theme: str = "", *, timeout: int = 180) -> dict[str, Any]:
    """用本地 gemini CLI 生成一条提示词（规则文件内容随请求一起给）。"""
    ok, why = cli_available()
    if not ok:
        raise RuntimeError(why)
    idea = build_idea(theme)
    prompt = (system_prompt() + "\n\n---\n\n用户请求：" + idea +
              "\n\n只输出提示词正文，不要任何解释。")
    t0 = time.time()
    try:
        proc = subprocess.run([CLI_PATH, "-p", prompt], capture_output=True, text=True,
                              encoding="utf-8", errors="ignore", timeout=timeout,
                              cwd=str(Path.home()))
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"CLI 超时（{timeout}s）") from None
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if not out:
        raise RuntimeError(f"CLI 没输出：{err[:200]}")
    text = _trim_incomplete_sentence(_clean(out))
    if not _looks_valid(text):
        zh = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        if zh >= 6:
            return {"prompt": "", "refused": True, "message": text,
                    "model": "gemini-cli", "took_ms": int((time.time() - t0) * 1000)}
        raise RuntimeError(f"CLI 输出不合规：{text[:120]}")
    return {"prompt": text, "model": "gemini-cli",
            "took_ms": int((time.time() - t0) * 1000), "attempts": 1}


# ───────── AI 进化能力：看图反推变体 / 语义润色改词 / 创意灵感 ─────────

def _gemini_http_post(url: str, body: dict[str, Any], timeout: float = 28.0) -> dict[str, Any]:
    """发 JSON POST 到 Gemini：优先用 curl.exe (--http1.1 --ssl-no-revoke)，遇 Schannel 握手异常(rc=35/52/55/56)自动切 requests(OpenSSL) 重试一次。"""
    payload = json.dumps(body).encode("utf-8")
    proxies = urllib.request.getproxies()
    px = proxies.get("https") or proxies.get("http") or proxies.get("all") or ""
    t_sec = max(6, int(round(float(timeout))))
    cmd = [
        "curl.exe", "-sS", "-X", "POST",
        "--http1.1", "--ssl-no-revoke",
        "-H", "Content-Type: application/json",
        "--data-binary", "@-",
        "--connect-timeout", "6",
        "--max-time", str(t_sec),
        "-w", "\n__HTTP_CODE__:%{http_code}",
    ]
    if px:
        cmd += ["-x", px]
    cmd.append(url)
    try:
        r = subprocess.run(cmd, input=payload, capture_output=True, timeout=t_sec + 4)
        raw_out = r.stdout.decode("utf-8", "ignore")
        marker = "\n__HTTP_CODE__:"
        if marker in raw_out:
            body_txt, code_s = raw_out.rsplit(marker, 1)
            code = int(code_s.strip() or 0)
            if 200 <= code < 300:
                return json.loads(body_txt)
            if code >= 400:
                import io as _io
                raise urllib.error.HTTPError(
                    url, code, f"HTTP {code}", {}, _io.BytesIO(body_txt.encode("utf-8"))
                )
        err_msg = r.stderr.decode("utf-8", "ignore").strip()
        if r.returncode in (35, 52, 55, 56):
            # Windows Schannel 偶发握手失败/代理瞬断：短暂等待后改走 requests (OpenSSL) 重试一次
            time.sleep(0.6)
            try:
                import io as _io
                import requests as _requests
                prx = {"https": px, "http": px} if px else None
                resp = _requests.post(
                    url, data=payload,
                    headers={"Content-Type": "application/json"},
                    proxies=prx, timeout=(6, max(8, t_sec)),
                )
                if 200 <= resp.status_code < 300:
                    return resp.json()
                if resp.status_code >= 400:
                    raise urllib.error.HTTPError(
                        url, resp.status_code, f"HTTP {resp.status_code}", {},
                        _io.BytesIO(resp.text.encode("utf-8")),
                    )
            except urllib.error.HTTPError:
                raise
            except Exception as req_exc:
                raise RuntimeError(f"{err_msg}; OpenSSL重试失败: {req_exc}") from None
        if r.returncode == 28 or "timed out" in err_msg.lower():
            raise TimeoutError(err_msg or f"curl timeout ({t_sec}s)")
        raise RuntimeError(err_msg or f"curl rc={r.returncode}")
    except FileNotFoundError:
        pass
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"curl timeout ({t_sec}s)") from None
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=max(6.0, float(timeout))) as resp:
        return json.loads(resp.read())


def _post_multimodal(key: str, model: str, text_prompt: str, img_b64: str = "", mime: str = "image/jpeg",
                     *, temperature: float = 0.7, max_tokens: int = 2048,
                     use_thinking_cfg: bool = True,
                     sys_override: str | None = None,
                     images: list[tuple[str, str]] | None = None,
                     safety_threshold: str = "BLOCK_LOW_AND_ABOVE",
                     req_timeout: float = 26.0) -> str:
    url = GEMINI_URL.format(model=model, key=key)
    eff_think = bool(use_thinking_cfg) and (model not in _NO_THINK_MODELS)
    gen_cfg: dict[str, Any] = {
        "temperature": float(temperature),
        "maxOutputTokens": int(max_tokens if eff_think else max(max_tokens, 4096)),
        "topP": 0.95,
    }
    if eff_think:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
    sys_text = sys_override if sys_override is not None else system_prompt()
    parts_in: list[dict[str, Any]] = []
    if images:
        for b64_i, mime_i in images:
            if b64_i:
                parts_in.append({"inlineData": {"mimeType": mime_i or "image/jpeg", "data": b64_i}})
    elif img_b64:
        parts_in.append({"inlineData": {"mimeType": mime, "data": img_b64}})
    parts_in.append({"text": text_prompt})
    body = {
        "systemInstruction": {"parts": [{"text": sys_text}]},
        "contents": [{
            "role": "user",
            "parts": parts_in,
        }],
        "generationConfig": gen_cfg,
        "safetySettings": [
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": safety_threshold},
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_MEDIUM_AND_ABOVE"},
        ],
    }
    d = _gemini_http_post(url, body, timeout=req_timeout)
    cands = d.get("candidates") or []
    if not cands:
        fb = (d.get("promptFeedback") or {}).get("blockReason")
        if fb:
            raise SafetyBlock(str(fb))
        raise RuntimeError("多模态模型未返回候选")
    parts = ((cands[0].get("content") or {}).get("parts") or [])
    text = " ".join(str(p.get("text") or "") for p in parts if not p.get("thought")).strip()
    if not text:
        fr = str(cands[0].get("finishReason") or "")
        if fr.upper() in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST"):
            raise SafetyBlock(fr)
        raise RuntimeError(f"多模态空文本（{fr}）")
    return text


_MODE_INSPIRE_FALLBACK = {
    "mj": [
        "黄昏海边礁石，白衬衫海风逆光胶片人像",
        "雨后东京涉谷街角，透明伞与霓虹倒影抓拍",
        "午后老洋房百叶窗光影，米色针织衫慵懒肖像",
        "秋日银杏大道，焦糖风衣回眸35mm街拍",
        "深夜便利店暖光玻璃窗，耳机少女电影感特写",
        "清晨咖啡馆落地窗，柔光素颜质感生活照",
    ],
    "k2real": [
        "日系35mm胶片自然光，真实细腻皮肤纹理与发丝光泽",
        "窗边柔光时尚人像，柔和阴影与真实棉麻织物质感",
        "雨夜街头霓虹反射，85mm浅景深电影级真实摄影",
        "黄昏逆光金边发丝，温暖胶片色调与自然真实神态",
        "高定棚拍柔和主光，通透肤质与精致眼部眼神光",
        "清晨户外阴天散射光，清透纪实抓拍无塑料磨皮感",
    ],
    "anima": [
        "银发红瞳，雨夜天台，风衣逆光",
        "黑长直水手服，黄昏电车窗边，海面反光",
        "白发魔女，星空图书馆，悬浮魔法书",
        "双马尾机能少女，霓虹赛博巷口，全息招牌",
        "浅金短发，夏日向日葵田，草帽微风",
        "红发剑士，飘雪古寺廊下，红伞落雪",
    ],
}


_VISION_FOCUS_ANIME = {
    "all": (
        ("换机位与姿势", "换光影与时间", "换场景与穿搭"),
        "3 variations with 3 distinct, fixed angles:\n"
        "  - Variation 1 (direction='换机位与姿势'): keep the same character, outfit, and setting, but change camera angle, framing, and pose/gesture.\n"
        "  - Variation 2 (direction='换光影与时间'): keep the same character, pose, and outfit, but transform lighting, time of day, weather, and color atmosphere.\n"
        "  - Variation 3 (direction='换场景与穿搭'): keep the same character identity and face vibe, but place them in a fresh evocative setting with a coordinated new SFW outfit."
    ),
    "pose": (
        ("低机位仰拍动态", "近景回眸特写", "坐姿倚靠松弛感"),
        "All 3 variations MUST keep the same character, outfit, and general environment, focusing strictly on changing camera angle, framing, and body pose:\n"
        "  - Variation 1 (direction='低机位仰拍动态'): dramatic low-angle shot with dynamic turning or walking motion.\n"
        "  - Variation 2 (direction='近景回眸特写'): intimate upper-body/close-up over-the-shoulder gaze with subtle hand gesture near hair or collar.\n"
        "  - Variation 3 (direction='坐姿倚靠松弛感'): relaxed seated or leaning pose with natural asymmetrical composition."
    ),
    "lighting": (
        ("黄昏逆光金边", "雨夜霓虹冷暖撞色", "清晨柔光通透"),
        "All 3 variations MUST keep the same character, pose, and outfit, focusing strictly on lighting, time of day, and atmosphere:\n"
        "  - Variation 1 (direction='黄昏逆光金边'): golden-hour sunset backlight with warm amber rim light and long shadows.\n"
        "  - Variation 2 (direction='雨夜霓虹冷暖撞色'): rainy night atmosphere with cool cyan/magenta neon reflections and wet surfaces.\n"
        "  - Variation 3 (direction='清晨柔光通透'): crisp morning diffused skylight with airy highlights and gentle shadows."
    ),
    "scene": (
        ("雨后都市街角", "复古书店/咖啡馆", "海边天台/自然风光"),
        "All 3 variations MUST keep the same character identity and vibe, relocating them into 3 distinct rich environments:\n"
        "  - Variation 1 (direction='雨后都市街角'): atmospheric urban street corner or twilight train station.\n"
        "  - Variation 2 (direction='复古书店/咖啡馆'): cozy indoor bookstore, sunlit cafe window, or gallery.\n"
        "  - Variation 3 (direction='海边天台/自然风光'): open coastal boardwalk, sunset rooftop, or flower-filled hillside."
    ),
    "outfit": (
        ("都市轻机能穿搭", "温柔针织日常风", "复古学院/礼服感"),
        "All 3 variations MUST keep the same character face, hairstyle, and vibe, redesigning 3 tasteful SFW outfits & accessories:\n"
        "  - Variation 1 (direction='都市轻机能穿搭'): stylish urban layered jacket/streetwear styling.\n"
        "  - Variation 2 (direction='温柔针织日常风'): soft cozy knitwear, cardigan, or casual layered skirt/trousers.\n"
        "  - Variation 3 (direction='复古学院/礼服感'): refined vintage academy coat, tailored blazer, or elegant dress."
    ),
    "mood": (
        ("清冷疏离电影感", "微风笑意治愈感", "戏剧张力风吹发丝"),
        "All 3 variations MUST keep the same character and core setting, transforming emotional expression and cinematic mood:\n"
        "  - Variation 1 (direction='清冷疏离电影感'): calm, introspective, melancholic gaze with quiet atmospheric tension.\n"
        "  - Variation 2 (direction='微风笑意治愈感'): gentle warm smile, soft eye contact, light airy feeling.\n"
        "  - Variation 3 (direction='戏剧张力风吹发丝'): heightened dramatic moment with wind-swept hair, falling rain/petals, and expressive gaze."
    ),
}

_VISION_FOCUS_PHOTO = {
    "all": (
        ("日系胶片街拍", "柔光棚拍时尚", "黄金逆光电影感"),
        "3 distinct photographic style-transfer variations:\n"
        "  - Variation 1 (direction='日系胶片街拍'): candid 35mm Japanese film street shot with authentic ambient light.\n"
        "  - Variation 2 (direction='柔光棚拍时尚'): soft window-lit or editorial studio portrait with clean tactile detail.\n"
        "  - Variation 3 (direction='黄金逆光电影感'): golden-hour backlit cinematic still with warm rim light and shallow depth of field."
    ),
    "pose": _VISION_FOCUS_ANIME["pose"],
    "lighting": _VISION_FOCUS_ANIME["lighting"],
    "scene": _VISION_FOCUS_ANIME["scene"],
    "outfit": _VISION_FOCUS_ANIME["outfit"],
    "mood": _VISION_FOCUS_ANIME["mood"],
}

_VISION_SYS = {
    "v6": (
        "You are an expert Anima V6 (Danbooru-tag anime illustration) visual prompt director (SFW only). "
        "You output clean, high-signal, comma-separated English Danbooru tags and concise visual phrases "
        "(14-28 tags) that plug directly into Anima V6's extra_body prompt field. "
        "Focus on pose, camera angle, framing, expression, outfit details, lighting, color palette, and setting. "
        "Do NOT include quality buzzwords (masterpiece, best quality, 8k, score_9) or character name tags unless essential. "
        "SFW only. Always return ONLY valid JSON with no markdown code fences."
    ),
    "anima": (
        "你是二次元抽卡引擎（Anima）的视觉主题词导演（全年龄 SFW）。"
        "你擅长从参考图提炼凝练、高画面感的简短中文主题词（10-26 个汉字，用中文逗号分隔发色发型、服装、姿势、场景与光影氛围）。"
        "只输出合法 JSON，不要 markdown 代码块，不要多余解释。"
    ),
    "mj": (
        "你是顶级写实人像与时尚摄影提示词导演（全年龄 SFW）。"
        "你擅长写出 60-120 字自然流畅的中文摄影提示词，注重真实肤质与毛孔、细碎发丝、织物面料纹理、明确光源方向、镜头景别与胶片色调，不堆砌画质空话。"
        "只输出合法 JSON，不要 markdown 代码块，不要多余解释。"
    ),
    "k2real": (
        "You are an expert photorealistic director for Krea 2 Anything2Real (SFW only). "
        "You translate anime/illustration references into authentic, physically believable DSLR photography prompts "
        "(55-95 words English prose) with real skin pores, fine hair strands, natural fabric weave, and realistic camera optics. "
        "Always return ONLY valid JSON with no markdown code fences."
    ),
}


def vision_prompt(api_key: str, img_bytes: bytes, mime: str = "image/jpeg", *,
                  model: str = "gemini-3.5-flash", instruction: str = "",
                  mode: str = "anime", focus: str = "all") -> dict[str, Any]:
    """多模态看图反推 + 3 条可控方向创意变体，支持 v6 / anime / anima / mj / k2real 五种工作流。"""
    import base64

    t0 = time.time()
    mode = (mode or "anime").strip().lower()
    if mode not in ("v6", "anime", "anima", "mj", "k2real"):
        mode = "anime"
    focus = (focus or "all").strip().lower()
    if focus not in _VISION_FOCUS_ANIME:
        focus = "all"

    b64 = base64.b64encode(img_bytes).decode("ascii")
    extra = f"\n用户额外要求（请优先融合进变体）：{instruction.strip()}" if (instruction or "").strip() else ""

    focus_tbl = _VISION_FOCUS_PHOTO if mode in ("mj", "k2real") else _VISION_FOCUS_ANIME
    default_dirs, focus_desc = focus_tbl[focus]
    sys_ov = _VISION_SYS.get(mode)  # anime 模式为 None -> 沿用 Krea2 规则 system_prompt()

    json_schema = (
        '严格只输出合法 JSON，不要 markdown 代码块：\n'
        '{"summary": "一句话中文概括原图主体与氛围（12-28字）", '
        '"prompt": "原图精炼反推提示词", '
        '"variations": ['
        '{"direction": "方向名", "summary": "一句话中文说明这条变体改了什么（12-28字）", "prompt": "变体提示词"}, '
        '{"direction": "方向名", "summary": "一句话中文说明这条变体改了什么（12-28字）", "prompt": "变体提示词"}, '
        '{"direction": "方向名", "summary": "一句话中文说明这条变体改了什么（12-28字）", "prompt": "变体提示词"}'
        ']}'
    )

    if mode == "v6":
        ask = (
            "Observe this image carefully and write Anima V6 extra_body prompts (SFW only, comma-separated English Danbooru tags/short phrases, 14-28 tags each, no masterpiece/best quality buzzwords):\n"
            "1. prompt: faithful visual tags capturing the reference's framing, pose, gaze/expression, outfit details, lighting, atmosphere, and background.\n"
            "2. variations: keep the character's core identity/vibe and create " + focus_desc + "\n"
            "Make sure each variation's summary is concise Chinese describing what changed, while prompt is clean English Danbooru tags ready for Anima V6."
            + extra + "\n" + json_schema
        )
    elif mode == "mj":
        ask = (
            "请仔细观察这张参考图，按写实摄影规则完成以下任务（全年龄 SFW）：\n"
            "1. prompt：用自然流畅的中文写一段 60-120 字的写实摄影提示词（包含人物特征、自然皮肤质感、发丝、服饰面料、姿势表情、光线方向、镜头景别与电影胶片色调，不要堆砌画质空话）。\n"
            "2. variations：保留原图核心人物与气质，按以下方向创作 3 条变体（每条 55-105 字中文）：\n"
            + focus_desc + extra + "\n" + json_schema
        )
    elif mode == "k2real":
        ask = (
            "Analyze this anime/illustration image and write bespoke English prompts for converting it into an "
            "authentic DSLR photograph (Krea 2 Anything2Real, SFW, 55-95 words each): faithfully preserve "
            "hairstyle, hair color, face vibe, and core character feel while translating surfaces into real skin pores, "
            "fine hair strands, tactile fabric weave, and physically believable lighting.\n"
            "1. prompt: faithful photorealistic conversion of the original image.\n"
            "2. variations: create " + focus_desc + "\n"
            "Write direction and summary in concise Chinese, and prompt in clean English prose."
            + extra + "\n" + json_schema
        )
    elif mode == "anima":
        ask = (
            "请仔细观察这张参考图，提取适合二次元抽卡引擎（Anima）的简短中文主题词（全年龄 SFW）：\n"
            "1. prompt：10-26 个汉字，用中文逗号分隔核心视觉锚点（发色发型、服饰、姿势、场景、光影氛围）。\n"
            "2. variations：保留角色核心气质，按以下方向给出 3 条变体主题词（每条 10-26 个汉字，逗号分隔）：\n"
            + focus_desc + extra + "\n" + json_schema
        )
    else:  # anime (Krea2)
        ask = (
            "Analyze this image carefully and write clean, SFW, natural-language English prompts optimized for Krea 2 "
            "(55-100 words each, flowing sentences, no buzzwords, no tag dumps, omit style words unless clearly distinct).\n"
            "1. prompt: faithful natural-language description of the reference image.\n"
            "2. variations: keep the core character vibe and create " + focus_desc + "\n"
            "Write direction and summary in concise Chinese, and prompt in clean Krea 2 English prose."
            + extra + "\n" + json_schema
        )

    chain = _ordered_chain(model)
    use_thinking = True
    last_err = ""
    raw = ""
    used_model = chain[0]
    for cur in chain:
        try:
            raw = _post_multimodal(
                api_key, cur, ask, b64, mime,
                use_thinking_cfg=use_thinking, sys_override=sys_ov,
            )
            used_model = cur
            break
        except SafetyBlock:
            return {"prompt": "", "summary": "", "variations": [], "variations_detail": [],
                    "refused": True, "message": SAFE_MSG,
                    "mode": mode, "focus": focus,
                    "model": cur, "took_ms": int((time.time() - t0) * 1000)}
        except urllib.error.HTTPError as e:
            b = e.read()[:200].decode("utf-8", "ignore")
            last_err = f"HTTP {e.code}: {b}"
            if e.code == 400 and cur not in _NO_THINK_MODELS:
                _NO_THINK_MODELS.add(cur)
                try:
                    raw = _post_multimodal(
                        api_key, cur, ask, b64, mime,
                        use_thinking_cfg=False, sys_override=sys_ov,
                    )
                    used_model = cur
                    break
                except Exception as e2:
                    last_err = str(e2)
            if e.code in (400, 404, 429, 500, 502, 503):
                if e.code == 429:
                    _COOLDOWN[cur] = time.time() + 300
                elif e.code in (500, 502, 503):
                    _COOLDOWN[cur] = time.time() + 90
                continue
            raise RuntimeError(f"视觉反推失败：{last_err}") from None
        except Exception as e:
            last_err = str(e)
            _COOLDOWN[cur] = time.time() + 90
            continue
    if not raw:
        raise RuntimeError(f"视觉反推暂不可用：{last_err}")

    s = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I).strip()
    l, r_idx = s.find("{"), s.rfind("}")
    parsed: dict[str, Any] = {}
    if l >= 0 and r_idx > l:
        try:
            parsed = json.loads(s[l:r_idx + 1])
        except Exception:
            parsed = {}

    def _norm_text(val: str) -> str:
        t = str(val or "").strip().strip('"').strip("'")
        if mode in ("mj", "anima"):
            return t
        if mode == "v6":
            t = re.sub(r"\s+", " ", t).strip(" ,")
            return t
        return _trim_incomplete_sentence(_clean(t))

    def _ok_len(val: str) -> bool:
        if mode in ("mj", "anima"):
            return len(val) >= 4
        if mode == "v6":
            return len(val) >= 12
        return len(val.split()) >= 12

    main_p = _norm_text(str(parsed.get("prompt") or ("" if parsed else s)))
    main_summary = str(parsed.get("summary") or "").strip()[:120]

    vars_detail: list[dict[str, str]] = []
    raw_vars = parsed.get("variations") or []
    for idx, v in enumerate(raw_vars[:3]):
        fallback_dir = default_dirs[idx] if idx < len(default_dirs) else f"创意变体 #{idx + 1}"
        if isinstance(v, dict):
            vp = _norm_text(str(v.get("prompt") or ""))
            vdir = str(v.get("direction") or fallback_dir).strip()[:32] or fallback_dir
            vsum = str(v.get("summary") or "").strip()[:120]
        else:
            vp = _norm_text(str(v or ""))
            vdir = fallback_dir
            vsum = ""
        if _ok_len(vp):
            vars_detail.append({"direction": vdir, "summary": vsum, "prompt": vp})

    return {
        "prompt": main_p,
        "summary": main_summary,
        "variations": [x["prompt"] for x in vars_detail],
        "variations_detail": vars_detail,
        "mode": mode,
        "focus": focus,
        "model": used_model,
        "took_ms": int((time.time() - t0) * 1000),
    }


H3_DIRECTOR_SYS = """你是「吃猪侠 H3 · 分镜导演版 v1.3.6（通用全面六模块导演版）」专业视频分镜导演（专精 MiniMax H3 Ref2VA / I2VA / FL2VA / T2VA）。

必须严格按以下【通用全面六模块导演版】顺序输出一份可直接复制送入 MiniMax H3 的中文生产级提示词正文（不要输出前言、分析过程、Markdown 代码块围栏或额外解释）：

1. 标题行（首行）：
   # H3｜《片名》｜X秒｜画幅｜MiniMax H3 <模式>｜N镜头
2. 【参考素材绑定】（有参考图时必选；纯文字 T2VA 无参考图时省略）：
   明确所附图片是身份美术参考（Ref2VA，引用 <Picture 1>..<Picture k>）还是首尾帧锚点（I2VA/FL2VA，0.00秒严格承接首帧构图、光影与初始姿态），列出核心角色/机体/服装/武器/材质锚点与全片一致性、部件守恒要求。
3. 【视觉风格】（必选）：
   具体交代题材质感、场景空间层次、光影方向与配色策略、材质细节、环境风压/大气物理反馈与整体摄影语言（禁止空洞形容词与伪技术参数）。
4. 【核心表现】（必选，紧接【视觉风格】之后）：
   用 1–3 句精炼、高密度的话概括全片核心可见动作、关键转折与最终落点。
5. 【镜头一｜起止时间｜机位景别｜镜头主题】…【镜头N｜起止时间｜机位景别｜镜头主题】（必选）：
   - 逐镜给出详实可执行的构图、机位视角与明确运镜（类型+幅度+速度+落幅），时间轴严格衔接覆盖 0.0秒至总时长。
   - 遵循 v1.3.6 动力学：惯性重叠拍（由前序动量顺势带入制动/发力，避免生硬停顿）、高潮同拍落点（决定性动作、主效果与近处环境响应同拍同框可见）、环境因果联动与清晰收尾状态；动作与机位必须单向推进，禁止在结尾恢复到 <Picture 1> 的初始姿态或起始构图，收尾必须落在一个全新的姿态、景别或视线方向上。
   - 如有对白，严格按 `说话人音色描述 (S1) 说：<d>[Chinese] 原文台词</d>`（英文写 `[English]`）落位到所属镜头内，不重复、不改写，说完明确写明闭口与神态落定；若无对白则严禁出现任何台词/叹气/笑声/旁白。
6. 【连续性与物理约束】（必选）：
   以 6–10 条编号清单形式明确跨镜头不变量、光影/风向/180度轴线与视线锚点、物理因果与防漂移约束；以正面目标状态表述为主，去除与分镜矛盾或重复的冗余禁令。
7. 【声音设计】（必选）：
   先声明总则（立体声、默认「配乐：无」、发声/静音规则），再按镜头逐镜拆解精细的同期动作音、特效音与环境音（与画面物理事件同拍不穿帮）；最后单独一行保留字幕指令：
   禁止生成对白字幕、旁白字幕及说明性字幕。

全稿使用正向具体描写，且符合全年龄 SFW 规范。"""


H3_SKILL_FILE = Path(__file__).with_name("prompts") / "h3-dialogue-director.md"
_H3_SKILL_CACHE: dict[str, Any] = {"mtime": 0.0, "text": ""}


def h3_director_system_prompt() -> str:
    """云端 Gemini 专用：动态读取最新 chizhuxia-h3-dialogue-director/SKILL.md 原文（按 mtime 自动热更新）。"""
    try:
        st = H3_SKILL_FILE.stat()
        if st.st_mtime != _H3_SKILL_CACHE["mtime"] or not _H3_SKILL_CACHE["text"]:
            raw = H3_SKILL_FILE.read_text(encoding="utf-8").strip()
            raw = re.sub(r"^---\s*\n.*?\n---\s*\n?", "", raw, count=1, flags=re.S).strip()
            _H3_SKILL_CACHE["mtime"] = st.st_mtime
            _H3_SKILL_CACHE["text"] = (
                H3_DIRECTOR_SYS
                + "\n\n以下为完整技能规范原文（请完整内化并在内部完成分镜规划，最终只输出可复制的六模块成稿正文，不要输出任何规划表、检查表、前言或代码块）：\n\n"
                + raw
            )
        return _H3_SKILL_CACHE["text"]
    except Exception:
        return H3_DIRECTOR_SYS


H3_DIRECTOR_SYS_9B = """你是「吃猪侠 H3 · 分镜导演版 v1.3.6（通用全面六模块导演版）」资深视频分镜导演，专精 MiniMax H3 视频提示词。

【核心铁律】
1. 只输出可直接复制送入 MiniMax H3 的中文生产级提示词正文：严禁输出前言、思考过程、分析表、检查表或 Markdown 代码块围栏。
2. 必须严格按以下六模块顺序逐项写全，缺一不可：
   - 标题行：`# H3｜《片名》｜X秒｜画幅｜MiniMax H3 <模式>｜N镜头`
   - `【参考素材绑定】`（有图必写）：用 `<Picture 1>`..`<Picture k>` 绑定每张图的角色/服装/场景作用，强调身份、发型、服装材质、配色与部件全片一致。
   - `【视觉风格】`：交代摄影媒介质感、场景空间层次、主光/轮廓光方向、配色策略、布料/皮肤/材质细节与风压大气反馈（用具体可见画面描写，不用空洞形容词）。
   - `【核心表现】`：1–3 句高密度概括全片核心可见动作、转折点与最终落点。
   - `【镜头一｜起止时间｜机位景别｜镜头主题】` … `【镜头N｜起止时间｜机位景别｜镜头主题】`：
     * 必须严格遵守用户指定的分镜数量与起止时间切片，严禁把多分镜合并成一个长镜头。
     * 每镜必须有明确的景别/机位视角变化 + 明确运镜（推/拉/摇/移/跟拍/环绕 + 幅度 + 速度 + 落幅；单镜 3 秒内运镜幅度须物理可实现，环绕 ≤90°、推拉 ≤25%，禁止 360° 极速环绕）。
     * 遵循 v1.3.6 动作动力学：惯性重叠拍（前序动量顺势过渡到制动或新动作）、高潮同拍落点（关键动作与发丝/衣摆/环境响应同拍同框）、单向推进（结尾落在新姿态/新景别/新视线方向，不回到起势姿态）。
     * 对白规则：若有对白，严格在所属【镜头】正文内写成 `音色描述 (S1) 说：<d>[Chinese] 原文台词</d>`（语言标签只能写 `[Chinese]` 或 `[English]`）并写明说完闭口，严禁把 `<d>` 标签或指令原文写进【声音设计】总则；若无对白，全程不开口、不出现任何台词/叹气/笑声/旁白。
   - `【连续性与物理约束】`：6–8 条编号清单，正向表述跨镜头不变量、光影与风向一致、180度轴线、视线锚点、肢体与布料物理因果。
   - `【声音设计】`：先写总则（立体声、配乐规则、人声规则），再按镜头一至镜头N逐镜列出同期动作音与环境音；最后单独一行必须保留：
     `禁止生成对白字幕、旁白字幕及说明性字幕。`"""


def build_local_h3_user_prompt(
    *,
    sec_i: int,
    ratio: str,
    mode: str,
    shots: str,
    motion: str,
    dialogue_mode: str,
    dialogue: str,
    music: bool,
    is_grid: bool,
    img_count: int,
    intent: str,
) -> tuple[int, str]:
    """为本地 9B 构造带固定六模块+N分镜时间轴填空骨架的指令，并附 /no_think 跳过思考浪费。"""
    shot_n, shot_desc = h3_shot_plan(sec_i, shots)
    mot_desc = {"subtle": "轻柔微动", "normal": "标准自然运动", "dynamic": "高动态强表现"}.get(motion, "标准自然运动")
    if dialogue_mode == "custom" and (dialogue or "").strip():
        dlg_desc = f"包含且仅包含这句台词：「{dialogue.strip()}」，用 <d>[Chinese] {dialogue.strip()}</d> 落位到最合适的一镜并写明音色与闭口"
    elif dialogue_mode == "auto":
        dlg_desc = "自然编一句 ≤14 字中文口语台词，用 <d>[Chinese] ...</d> 落位到合适镜头并写明音色与闭口"
    else:
        dlg_desc = "无对白（全程不开口，仅立体声环境音与动作声）"

    cn_nums = ["一", "二", "三", "四", "五", "六"]
    step = sec_i / shot_n
    shot_lines = []
    sound_lines = []
    for i in range(shot_n):
        t0 = round(i * step, 1)
        t1 = round(sec_i if i == shot_n - 1 else (i + 1) * step, 1)
        shot_lines.append(f"【镜头{cn_nums[i]}｜{t0:.1f}–{t1:.1f}秒｜<填写机位与景别>｜<填写镜头主题>】\n<详写本镜构图、运镜、人物逐拍动作、神态、发丝衣摆与光影环境反馈>")
        sound_lines.append(f"- 镜头{cn_nums[i]}（{t0:.1f}–{t1:.1f}秒）：<本镜同期动作声与环境音>")

    mode_name = "Ref2VA" if mode == "ref2va" else "I2VA"
    ref_line = (
        f"- 参考图共 {img_count} 张，按顺序编号为 <Picture 1>..<Picture {img_count}>\n"
        if img_count > 1 else
        ("- 参考图 1 张，编号为 <Picture 1>\n" if img_count == 1 else "")
    )
    grid_line = "- 【多宫格分镜图】：按从左到右、从上到下逐格转为全画幅连续视频，切勿出现分屏边框\n" if is_grid else ""
    intent_line = f"- 用户创作想法：{intent.strip()}\n" if (intent or "").strip() else "- 用户未写额外剧情：请仔细观察参考图中的人物造型、神态、服装与氛围，顺势编排极具画面张力的连贯分镜。\n"

    sound_dlg_rule = (
        "仅在对应镜头正文内通过 <d>[Chinese] ...</d> 发声，其余时段安静（总则内不要写 <d> 标签）"
        if (dialogue_mode == "auto" or (dialogue_mode == "custom" and (dialogue or "").strip()))
        else "无对白（全程不开口，仅立体声环境音与同期动作声）"
    )
    prompt = (
        f"请结合所附参考图，严格按照下方【必填输出骨架】直接生成完整的吃猪侠 v1.3.6 中文分镜提示词：\n"
        f"- 时长：{sec_i}秒（0.0–{sec_i:.1f}秒）｜画幅：{ratio}｜模式：MiniMax H3 {mode_name}\n"
        f"- 镜头规划：{shot_desc}\n"
        f"- 动作幅度：{mot_desc}\n"
        f"- 对白：{dlg_desc}｜配乐：{'允许克制配乐' if music else '配乐：无'}\n"
        f"{ref_line}{grid_line}{intent_line}\n"
        f"【必填输出骨架（必须严格按以下标题换行输出并逐项填满，严禁删减或合并任何镜头）】：\n"
        f"# H3｜《片名》｜{sec_i}秒｜{ratio}｜MiniMax H3 {mode_name}｜{shot_n}镜头\n\n"
        + ("【参考素材绑定】\n<说明 <Picture 1> 等参考图绑定关系与一致性锚点>\n\n" if img_count > 0 else "")
        + "【视觉风格】\n<具体写明画风质感、空间层次、光影配色、材质与摄影语言>\n\n"
        + "【核心表现】\n<1–3句概括全片核心动作、转折与收尾落点>\n\n"
        + "\n\n".join(shot_lines) + "\n\n"
        + "【连续性与物理约束】\n1. ...\n2. ...\n（写满 6–8 条正向约束）\n\n"
        + "【声音设计】\n"
        + f"- 总则：立体声；{'克制氛围配乐' if music else '配乐：无'}；{sound_dlg_rule}\n"
        + "\n".join(sound_lines) + "\n\n"
        + "禁止生成对白字幕、旁白字幕及说明性字幕。\n/no_think"
    )
    return shot_n, prompt


def h3_shot_plan(seconds: float, shots: str = "auto") -> tuple[int, str]:
    """根据视频时长与镜头模式生成明确的硬性分镜数量与时间切片骨架，防止本地 9B 偷懒只写 1 个长镜头。"""
    sec_i = max(3, min(15, int(round(float(seconds or 5)))))
    mode = (shots or "auto").strip().lower()
    if mode == "one_take":
        return 1, (
            f"严格 1 个连续镜头（一镜到底，0.0–{sec_i:.1f}秒），通过连续运镜与节拍推进表现，不要硬切"
        )
    if sec_i <= 5:
        n = 2
    elif sec_i <= 8:
        n = 3
    elif sec_i <= 12:
        n = 4
    else:
        n = 5
    cn_nums = ["一", "二", "三", "四", "五", "六"]
    step = sec_i / n
    slots = []
    for i in range(n):
        t0 = round(i * step, 1)
        t1 = round(sec_i if i == n - 1 else (i + 1) * step, 1)
        slots.append(f"【镜头{cn_nums[i]}】（{t0:.1f}–{t1:.1f}秒）")
    skeleton = " → ".join(slots)
    desc = (
        f"必须严格拆分为 {n} 个连续分镜（严禁把整段合并成 0.0–{sec_i:.1f}秒 单镜头！）："
        f"必须逐一输出 {skeleton}；"
        f"每个镜头必须带来新的景别/机位视角切换（如中景建立→近景/特写→侧面/跟拍→情绪/动作落幅）与递进动作节拍，且时间轴首尾严密衔接。"
    )
    return n, desc


def h3_director_prompt(
    api_key: str,
    img_bytes: bytes | None = None,
    mime: str = "image/jpeg",
    *,
    images: list[tuple[bytes, str]] | None = None,
    model: str = "gemini-4-neon",
    intent: str = "",
    seconds: float = 5.0,
    ratio: str = "9:16",
    motion: str = "normal",
    shots: str = "one_take",
    dialogue_mode: str = "none",
    dialogue: str = "",
    music: bool = False,
    mode: str = "i2va",
    is_grid: bool = False,
) -> dict[str, Any]:
    """按吃猪侠 H3 分镜导演技能 v1.3.6，用多模态 Gemini 看单图/多参考图/多宫格分镜直出可执行 H3 提示词。"""
    import base64

    t0 = time.time()
    sec_i = max(3, min(15, int(round(float(seconds or 5)))))
    img_pairs: list[tuple[str, str]] = []
    if images:
        for raw_b, m_i in images[:6]:
            if raw_b:
                img_pairs.append((base64.b64encode(raw_b).decode("ascii"), m_i or "image/jpeg"))
    elif img_bytes:
        img_pairs.append((base64.b64encode(img_bytes).decode("ascii"), mime or "image/jpeg"))

    eff_mode = (mode or "i2va").strip().lower()
    if len(img_pairs) > 1 or is_grid:
        eff_mode = "ref2va"
    mode_label = "Ref2VA 多参考图生视频" if eff_mode == "ref2va" else "I2VA 首帧图生视频"

    mot_map = {
        "subtle": "轻柔微动（呼吸、眨眼、微风吹拂发丝衣角、细微视线与手指变化，保持主体位置稳定）",
        "normal": "标准自然运动（清晰的起势→中段发力→发丝衣料跟随→平稳落幅，动作连贯有物理惯性）",
        "dynamic": "高动态强表现（明显重心移动、大幅度转身/抬手/迈步或环境互动，配合有力运镜与动作节奏变化）",
    }
    mot_desc = mot_map.get((motion or "normal").strip().lower(), mot_map["normal"])
    _shot_n, shot_desc = h3_shot_plan(sec_i, shots)
    dmode = (dialogue_mode or "none").strip().lower()
    dlg_txt = (dialogue or "").strip()
    if dmode == "custom" and dlg_txt:
        dlg_desc = f"包含且仅包含这一句用户指定台词（原字保留，不要改动）：「{dlg_txt}」，用 <d> 标签放在合适时间窗，并写明贴合角色气质的音色与说完闭口。"
    elif dmode == "auto":
        dlg_desc = "由导演结合画面情绪自然编一句 ≤14 字的中文口语台词，用 <d>[Chinese] ...</d> 放在最自然的时间窗并写明音色与说完闭口（若角色背对镜头或明显不适合开口则留空）。"
    else:
        dlg_desc = "本片无对白：全程不开口说话，不加任何叹气/呢喃/笑声/旁白，仅保留环境音与动作声。"
    music_desc = "允许加入克制的电影感氛围配乐，与画面节奏贴合。" if music else "配乐：无（严格不加背景音乐，只保留立体声环境音与同步动作声）。"
    idea_line = f"用户创作想法：{intent.strip()}" if (intent or "").strip() else "用户未写额外剧情：请严格观察所附参考图的人物造型、表情、场景与光线，顺势设计一段极具画面张力与真实物理感的视频分镜。"

    ref_note = ""
    if eff_mode == "ref2va":
        if len(img_pairs) > 1:
            tags = "、".join(f"<Picture {i + 1}>" for i in range(len(img_pairs)))
            ref_note = (
                f"- 参考图共 {len(img_pairs)} 张，按附送顺序依次编号为 {tags}。"
                "请在规格行下方用简短「参考映射」写明每张图提供的角色/服装/场景或分镜作用，并在对应时间窗中准确引用 <Picture k>。\n"
            )
        else:
            ref_note = "- 参考图编号为 <Picture 1>，请在提示词中简短写明其作为主体/风格或分镜参考的作用。\n"
    if is_grid:
        ref_note += (
            "- 【重要·多宫格分镜图】：所附参考图包含四宫格/多宫格分镜画面。请按从左到右、从上到下的阅读顺序逐格解读人物动作、景别变化、构图推进与情绪连贯，"
            "将其改写为流畅的全画幅连续视频时间轴（全画幅电影画面输出，切勿在成片中出现分屏黑边、网格线或宫格边框）。\n"
        )

    ask = (
        f"请严格按「吃猪侠 H3 分镜导演版 v1.3.6（通用全面六模块导演版）」规范，编写一份可直接送入 MiniMax H3 的完整提示词：\n"
        f"- 时长：{sec_i} 秒（时间轴严格覆盖 0.0秒 至 {sec_i:.1f}秒）\n"
        f"- 画幅：{ratio or '9:16'}，模式：{mode_label}\n"
        + ref_note +
        f"- 镜头结构：{shot_desc}\n"
        f"- 动作幅度：{mot_desc}\n"
        f"- 对白要求：{dlg_desc}\n"
        f"- 配乐要求：{music_desc}\n"
        f"- {idea_line}\n\n"
        "请严格按六模块顺序直接输出可复制成稿：标题行 →【参考素材绑定】(有图必选) →【视觉风格】→【核心表现】→【镜头一…N】→【连续性与物理约束】(6–10条) →【声音设计】+ 末尾「禁止生成对白字幕、旁白字幕及说明性字幕。」。不要输出任何解释或代码块。"
    )

    chain = _ordered_chain(model)
    sys_full = h3_director_system_prompt()
    last_err = ""
    raw = ""
    used_model = chain[0]
    deadline = time.time() + 50.0

    for cur in chain:
        rem = deadline - time.time()
        if rem < 6.0:
            last_err = last_err or "云端响应超时"
            break
        per_timeout = min(24.0, max(8.0, rem))
        try:
            if img_pairs:
                raw = _post_multimodal(
                    api_key, cur, ask,
                    temperature=0.72, max_tokens=3200,
                    use_thinking_cfg=True, sys_override=sys_full,
                    images=img_pairs, safety_threshold="BLOCK_ONLY_HIGH",
                    req_timeout=per_timeout,
                )
            else:
                raw, _ = _post(
                    api_key, cur, ask,
                    temperature=0.72, max_tokens=3200,
                    use_thinking_cfg=True, sys_override=sys_full,
                    req_timeout=per_timeout,
                )
            used_model = cur
            break
        except SafetyBlock:
            return {"prompt": "", "refused": True, "message": SAFE_MSG,
                    "model": cur, "skill": "chizhuxia-h3-dialogue-director v1.3.6 (live SKILL.md)",
                    "mode": eff_mode, "image_count": len(img_pairs),
                    "vision": bool(img_pairs), "took_ms": int((time.time() - t0) * 1000)}
        except urllib.error.HTTPError as e:
            b = e.read()[:240].decode("utf-8", "ignore")
            last_err = f"HTTP {e.code}: {b}"
            if e.code == 400 and cur not in _NO_THINK_MODELS:
                _NO_THINK_MODELS.add(cur)
                print(f"  [h3-director] [{cur}] 400，去掉 thinkingConfig 重试", flush=True)
                try:
                    rem2 = max(8.0, min(24.0, deadline - time.time()))
                    if img_pairs:
                        raw = _post_multimodal(
                            api_key, cur, ask,
                            temperature=0.72, max_tokens=3200,
                            use_thinking_cfg=False, sys_override=sys_full,
                            images=img_pairs, safety_threshold="BLOCK_ONLY_HIGH",
                            req_timeout=rem2,
                        )
                    else:
                        raw, _ = _post(
                            api_key, cur, ask,
                            temperature=0.72, max_tokens=3200,
                            use_thinking_cfg=False, sys_override=sys_full,
                            req_timeout=rem2,
                        )
                    used_model = cur
                    break
                except Exception as e2:
                    last_err = str(e2)
            if e.code in (400, 404, 429, 500, 502, 503):
                if e.code == 429:
                    _COOLDOWN[cur] = time.time() + 300
                elif e.code in (500, 502, 503):
                    _COOLDOWN[cur] = time.time() + 90
                print(f"  [h3-director] [{cur}] {e.code}，切换下一个云端模型", flush=True)
                continue
            raise RuntimeError(f"H3 导演写词失败：{last_err}") from None
        except Exception as e:
            last_err = str(e)
            is_tls = any(k in last_err.lower() for k in ("schannel", "handshake", "ssl", "curl: (35)", "curl: (56)"))
            _COOLDOWN[cur] = time.time() + (15 if is_tls else 90)
            print(f"  [h3-director] [{cur}] 异常({last_err[:100]})，切换下一个云端模型", flush=True)
            if is_tls:
                time.sleep(0.5)
            continue

    if not raw:
        raise RuntimeError(f"H3 导演服务暂不可用：{last_err}")

    out = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    out = re.sub(r"^```[^\n]*\n?|\n?```$", "", out).strip()
    if "禁止生成对白字幕" not in out:
        out = out.rstrip() + "\n禁止生成对白字幕、旁白字幕及说明性字幕。"
    return {
        "prompt": out,
        "model": used_model,
        "skill": "chizhuxia-h3-dialogue-director v1.3.6",
        "mode": eff_mode,
        "image_count": len(img_pairs),
        "vision": bool(img_pairs),
        "took_ms": int((time.time() - t0) * 1000),
    }


def polish_prompt(api_key: str, text: str, *, instruction: str = "",
                  model: str = "gemini-3.5-flash", temperature: float = 0.8,
                  mode: str = "anime") -> dict[str, Any]:
    """按不同工作流（anime / mj / k2real / anima）润色或改写提示词。"""
    t0 = time.time()
    mode = (mode or "anime").strip().lower()
    src = (text or "").strip()
    inst = (instruction or "").strip()
    if not src and not inst:
        raise RuntimeError("请先输入提示词或修改想法")

    sys_ov: str | None = None
    if mode == "mj":
        sys_ov = (
            "你是 Krea 2 / MOSS 写实人像与时尚摄影提示词引擎（全年龄 SFW）。"
            "请按「摄影风格+景别构图 → 主体位置/五官视线/自然摄影姿态（如S型重心偏移、45度回眸、轻倚、手部微互动） → "
            "服装统一形制与织物受光垂坠质感（通过剪裁与光影自然展现立体身形曲线） → 前中后景真实材质 → "
            "明确主光来向/柔和阴影过渡/真实哑光肤质与自然景深」的顺序，输出一段 90–160 字连贯流畅的中文写实摄影提示词。\n"
            "红线：纯自然语言成段；严禁标签串、权重语法、8K/杰作/超清/照片级真实等空泛质量词、ISO/快门数值、3D渲染术语；"
            "严禁否定句（如“无装饰/未出现生硬边界”），全部改为正向可见描述；"
            "若出现鞋履或地面必须句首锁定全身照；人物视线方向与画面留白、主光来向完全自洽。"
            "只输出中文提示词正文一段，不要标题、不要解释、不要编号、不要 markdown。"
        )
        if inst and src:
            idea = f"原描述：\n{src}\n\n修改要求：{inst}\n请排查其中的视线/光线/景别/否定词/材质冲突，并按要求重构为高质量写实人像摄影中文提示词。"
        else:
            idea = f"请将以下灵感按写实人像摄影引擎规则扩写重构为高质感中文提示词：\n{src or inst}"
    elif mode == "k2real":
        sys_ov = "You rewrite anime-to-photorealistic conversion prompts for Krea 2. Output ONLY one clean English paragraph (50-90 words, SFW) focusing on real human skin pores, fine hair strands, natural fabric weave, authentic lighting, and realistic camera optics. No explanations."
        if inst and src:
            idea = f"Original:\n{src}\n\nAdjustment: {inst}\nRewrite into a clean English photorealistic conversion prompt."
        else:
            idea = f"Rewrite and upgrade into an authentic English anime-to-real photography conversion prompt:\n{src or inst}"
    elif mode == "anima":
        sys_ov = "你是二次元抽卡主题词助手。只输出一条简短凝练的中文主题词（10-26个汉字，用中文逗号分隔发色/服装/场景/光影，全年龄 SFW），不要解释、不要引号、不要换行。"
        if inst and src:
            idea = f"原主题：{src}；要求：{inst}。请优化为一条高画面感的简短中文抽卡主题词。"
        else:
            idea = f"把「{src or inst}」扩展为一条高画面感、适合二次元抽卡的简短中文主题词（10-26字，逗号分隔）。"
    else:
        if inst and src:
            idea = (
                f"原提示词：\n{src}\n\n"
                f"修改要求：{inst}\n"
                "请在保留原主体一致性的前提下按修改要求重写为一段完整流畅的 Krea 2 英文自然语言提示词（55-110 词，仅输出提示词正文）。"
            )
        else:
            idea = (
                f"请把以下画面描述润色升级为高质量 Krea 2 英文自然语言提示词（55-100 词，补足材质、光线方向与构图，去质量空话，仅输出提示词正文）：\n{src or inst}"
            )

    raw, used_model, attempts = _call_with_fallback(
        api_key, model, idea, temperature=temperature, max_tokens=1536, retries=4, sys_override=sys_ov
    )
    if mode in ("mj", "anima"):
        out = re.sub(r"<think>.*?</think>", "", str(raw or ""), flags=re.S).strip()
        out = re.sub(r"^```[^\n]*\n?|\n?```$", "", out).strip().strip('"').strip("'")
    else:
        out = _trim_incomplete_sentence(_clean(raw))
        zh = sum(1 for ch in out if "\u4e00" <= ch <= "\u9fff")
        if zh >= 8 and not _looks_valid(out):
            return {"prompt": "", "refused": True, "message": out,
                    "model": used_model, "took_ms": int((time.time() - t0) * 1000)}
    return {
        "prompt": out,
        "mode": mode,
        "model": used_model,
        "took_ms": int((time.time() - t0) * 1000),
        "attempts": attempts,
    }


def inspire_ideas(api_key: str, *, topic: str = "", model: str = "gemini-3.5-flash",
                  mode: str = "anime") -> dict[str, Any]:
    """快速生成 6 条高画面感的中文创作灵感短句，支持 anime / mj / k2real / anima。"""
    t0 = time.time()
    mode = (mode or "anime").strip().lower()
    t = (topic or "").strip()
    if mode == "mj":
        hint = f"围绕「{t}」" if t else "覆盖胶片街拍、时尚杂志、海边逆光、雨夜都市、咖啡馆生活感等写实人像摄影题材"
        idea = f"请{hint}生成 6 条写实人像摄影中文灵感短句（每条 10-20 字，具体有光影和氛围，全年龄 SFW）。\n严格只输出 JSON 字符串数组，不要解释，不要 markdown。"
        sys_ov = "你是写实摄影灵感策划助手。只输出合法中文 JSON 字符串数组，全年龄 SFW。"
    elif mode == "k2real":
        hint = f"围绕「{t}」" if t else "覆盖日系胶片、窗边柔光、雨夜霓虹、黄昏逆光、杂志棚拍、阴天散射光等"
        idea = f"请{hint}生成 6 条适合「动漫转真人摄影」的质感与光影风格短句（每条 12-22 字中文）。\n严格只输出 JSON 字符串数组，不要解释，不要 markdown。"
        sys_ov = "你是漫转真摄影质感策划助手。只输出合法中文 JSON 字符串数组，全年龄 SFW。"
    elif mode == "anima":
        hint = f"围绕「{t}」" if t else "覆盖校园、奇幻、赛博、古风、日常等二次元抽卡题材"
        idea = f"请{hint}生成 6 条适合二次元抽卡的简短中文主题组合（每条 8-18 字，用逗号分隔发色/服装/场景，全年龄 SFW）。\n严格只输出 JSON 字符串数组，不要解释，不要 markdown。"
        sys_ov = "你是二次元抽卡主题策划助手。只输出合法中文 JSON 字符串数组，全年龄 SFW。"
    else:
        hint = f"围绕「{t}」" if t else "覆盖二次元日常、奇幻冒险、电影光影、雨夜都市、古风山水等多样题材"
        idea = (
            f"请{hint}生成 6 条适合二次元插画创作的简短中文画面灵感（每条 8-18 个汉字，具体有画面感、全年龄 SFW）。\n"
            '严格只输出一个 JSON 字符串数组，例如 ["雨后天台夕阳下的红发少女", "..."]，不要解释，不要 markdown。'
        )
        sys_ov = "你是二次元插画灵感策划助手。只输出合法的中文 JSON 字符串数组，全年龄 SFW，不要任何解释或 markdown 代码块。"

    try:
        raw, used_model, _ = _call_with_fallback(
            api_key, model, idea, temperature=1.05, max_tokens=512, retries=3, sys_override=sys_ov
        )
        s = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I).strip()
        l, r_idx = s.find("["), s.rfind("]")
        ideas: list[str] = []
        if l >= 0 and r_idx > l:
            arr = json.loads(s[l:r_idx + 1])
            ideas = [str(x).strip() for x in arr if isinstance(x, str) and str(x).strip()][:6]
    except Exception:
        ideas, used_model = [], "local-fallback"

    if not ideas:
        fb = _MODE_INSPIRE_FALLBACK.get(mode) or THEMES
        ideas = random.sample(fb, min(6, len(fb)))
    return {"ideas": ideas, "mode": mode, "model": used_model, "took_ms": int((time.time() - t0) * 1000)}

