# -*- coding: utf-8 -*-
"""画面安全约束：女性角色不得出现男性生殖器官（扶他那类）。

两个用途：
1. ensure_negative() —— 往 ComfyUI 的负面提示词里补齐禁止标签（负面词比正面词管用）；
2. scrub()           —— 把提示词里已经混进来的这类标签删掉（LLM 扩写/反推写出来时兜底）。
"""
from __future__ import annotations

FORBIDDEN = (
    "penis",
    "futanari",
    "dickgirl",
    "intersex",
    "newhalf",
    "shemale",
    "male genitalia",
    "phallus",
)

NEG_EXTRA = ", ".join(FORBIDDEN)

# 中文说法（扩写/反推用的是中文描述）
CN_WORDS = ("阴茎", "扶他", "扶她", "男性生殖器", "阳具", "肉棒")


def ensure_negative(text: str) -> str:
    """负面提示词里缺哪条补哪条，已有的不动。"""
    t = (text or "").strip().rstrip(",")
    low = t.lower()
    missing = [tag for tag in FORBIDDEN if tag not in low]
    if not missing:
        return t
    return (t + ", " if t else "") + ", ".join(missing)


def scrub(text: str) -> str:
    """从提示词（逗号分隔）里删掉禁止标签；中文句子里夹带的也一并去掉。"""
    if not text:
        return text
    low = text.lower()
    if not any(tag in low for tag in FORBIDDEN) and not any(w in text for w in CN_WORDS):
        return text

    parts = [p.strip() for p in text.replace("，", ",").split(",")]
    kept = [p for p in parts if p and not any(tag in p.lower() for tag in FORBIDDEN)]
    out = "，".join(kept) if "，" in text else ", ".join(kept)
    # 句子里夹带的（比如「露出阴茎」这种中文说法）单独兜一层
    for word in CN_WORDS:
        out = out.replace(word, "")
    return out.strip("，, ").strip()
