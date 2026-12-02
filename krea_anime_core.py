"""Krea2 动漫：文生图（梨花五槽 LoRA + int8 turbo + ConditioningZeroOut）。"""
from __future__ import annotations

import json
import random
import re
import time
from pathlib import Path
from typing import Any

import mj_core as M

UNET = "Krea2\\krea2_turbo_int8_convrot.safetensors"

# 质量档：统一用梨花版 int8 convrot + qwen3vl_4b_bf16 + euler/simple，切换分辨率无需重载模型
QUALITY = {
    "std": {"unet": "Krea2\\krea2_turbo_int8_convrot.safetensors", "clip": "qwen3vl_4b_bf16.safetensors",
            "sampler": "euler", "scheduler": "simple", "width": 832, "height": 1216, "label": "标准"},
    "hd": {"unet": "Krea2\\krea2_turbo_int8_convrot.safetensors", "clip": "qwen3vl_4b_bf16.safetensors",
           "sampler": "euler", "scheduler": "simple", "width": 1440, "height": 1984, "label": "高清"},
}
CLIP = "qwen3vl_4b_bf16.safetensors"
VAE = "qwen_image_vae.safetensors"
NEG = ("worst quality, low quality, blurry, photo, photorealistic, 3d render, "
       "extra fingers, bad hands, watermark, text, jpeg artifacts")

LIHUA_FIVE = [
    ["K2\\krea2-masterpieces-v51.safetensors", 0.6],
    ["K2\\Houtei9 style.safetensors", 0.4],
    ["K2\\si_(wooupp)_000001000.safetensors", 0.5],
    ["K2\\@H4LPH4S9 电影光影.safetensors", 0.8],
    ["K2\\rda v1.2.safetensors", 0.45],
]

DEFAULT_LORAS = LIHUA_FIVE

PRESETS = {
    # 梨花五槽默认主力
    "lihua5": LIHUA_FIVE,
    # 新下载的热门四条
    "ai": [["Krea2-动漫2\\AIIllustOjisan_Krea2.safetensors", 0.8]],
    "hd": [["Krea2-动漫2\\HyperdetailedIllustrationKrea2.safetensors", 0.8]],
    "ghibli": [["Krea2-动漫2\\ghibli_style_krea2.safetensors", 0.9]],
    "cyber": [["Krea2-动漫2\\cpa_krea2_cyberpunk_anime.safetensors", 0.8]],
    "dark": [["Krea2-动漫2\\dark_Fantasy_90s_anime_krea2.safetensors", 0.8]],
    "ai_hd": [["Krea2-动漫2\\AIIllustOjisan_Krea2.safetensors", 0.7],
              ["Krea2-动漫2\\HyperdetailedIllustrationKrea2.safetensors", 0.5]],
    # 旧的一批（留档）
    "carefull": [["Krea2-动漫\\carefull_style_krea_v1.safetensors", 0.8]],
    "line": [["Krea2-动漫\\nnegret_krea2_linanime_v3.safetensors", 0.8]],
    "both": [
        ["Krea2-动漫\\carefull_style_krea_v1.safetensors", 0.8],
        ["Krea2-动漫\\nnegret_krea2_linanime_v3.safetensors", 0.5],
    ],
    "amber": [["Krea2-动漫\\amber-style-krea2-base-e08.safetensors", 0.7]],
    "bart": [["Krea2-动漫\\BArtstyle-KREA2-V2-1024.safetensors", 0.7]],
}


def build_graph(prompt: str, *, width: int = 1440, height: int = 1984, seed: int = 0,
                loras: list | None = None, steps: int = 8, cfg: float = 1.0,
                prefix: str = "mj_api/krea2anime", quality: str = "hd",
                unet: str = "") -> dict[str, Any]:
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    q = QUALITY.get(str(quality or "hd").lower()) or QUALITY["hd"]
    g: dict[str, Any] = {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": unet or q["unet"], "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": q["clip"], "type": "krea2", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
    }
    link: list[Any] = ["1", 0]
    use_loras = DEFAULT_LORAS if loras is None else loras
    for i, (name, w) in enumerate(use_loras):
        nid = f"9{i}"
        g[nid] = {"class_type": "LoraLoaderModelOnly",
                  "inputs": {"model": link, "lora_name": name, "strength_model": float(w)}}
        link = [nid, 0]
    g["4"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": prompt or ""}}
    if float(cfg) <= 1.05:
        # 梨花官方 Krea2 Turbo：CFG=1 时负向置零，省一次 Qwen3-VL 编码
        g["5"] = {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["4", 0]}}
    else:
        g["5"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": NEG}}
    g["6"] = {"class_type": "EmptyLatentImage",
              "inputs": {"width": int(width), "height": int(height), "batch_size": 1}}
    g["7"] = {"class_type": "KSampler",
              "inputs": {"model": link, "positive": ["4", 0], "negative": ["5", 0],
                         "latent_image": ["6", 0], "seed": seed, "steps": int(steps),
                         "cfg": float(cfg), "sampler_name": q["sampler"], "scheduler": q["scheduler"],
                         "denoise": 1.0}}
    g["8"] = {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}}
    g["10"] = {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": prefix}}
    return g


STYLE_PREFIX = "anime illustration, cel shading, clean lineart, flat colors, "


import paths_cfg as _pc

WILD = _pc.COMFY_CUSTOM_NODES / "ComfyUI-Easy-Use" / "wildcards"


def _pick(name: str, n: int = 1) -> list[str]:
    try:
        lines = [x.strip() for x in (WILD / name).read_text(encoding="utf-8", errors="ignore").splitlines()]
    except OSError:
        return []
    lines = [x for x in lines if x and not x.startswith("#")]
    random.shuffle(lines)
    return lines[:n]


def theme_prompt(theme: str, style_prefix: bool = False) -> str:
    """主题词 + 随机姿势/环境/光线/镜头（不随机服装，免得和主题打架）。"""
    parts: list[str] = []
    if style_prefix:
        parts.append(STYLE_PREFIX.rstrip(", "))
    parts.append(theme.strip())
    parts += _pick("pg_pose.txt", 1)
    parts += _pick("pg_environment.txt", 1)
    parts += _pick("pg_lighting.txt", 1)
    parts += _pick("pg_camera.txt", 1)
    return ", ".join([p for p in parts if p])


def compose_prompt(text: str, theme: str = "", style_prefix: bool = False) -> str:
    """拼最终提示词：保留自然语言大小写与句子结构，不强加画风词和中文尾巴。"""
    body = sanitize_prompt(enforce_styles((text or "").strip()))
    th = (theme or "").strip()
    if th and not body:
        return theme_prompt(th, style_prefix)
    parts: list[str] = []
    if style_prefix and not body.lower().startswith("anime"):
        parts.append(STYLE_PREFIX.rstrip(", "))
    if th and th.lower() not in body.lower():
        parts.append(th)
    if body:
        parts.append(body)
    return ", ".join([p for p in parts if p])


def start(prompt: str = "", *, width: int = 0, height: int = 0, seed: int = 0,
          preset: str = "lihua5", steps: int = 8, cfg: float = 1.0,
          strength: float = 1.0, style_prefix: bool = False, theme: str = "",
          quality: str = "hd", unet: str = "",
          loras: list | None = None) -> str:
    if loras:
        use_loras = [[n, round(float(w) * float(strength), 3)] for n, w in loras]
    elif str(preset or "").strip().lower() in ("none", "no", "off"):
        use_loras = []
    else:
        use_loras = PRESETS.get(str(preset or "lihua5")) or DEFAULT_LORAS
        use_loras = [[n, round(float(w) * float(strength), 3)] for n, w in use_loras]
    prompt = compose_prompt(prompt, theme, style_prefix)
    q_key = str(quality or "hd").lower()
    if q_key == "hd":
        if int(width or 0) in (0, 832):
            width = 1440
        if int(height or 0) in (0, 1216):
            height = 1984
    else:
        width = int(width or 832)
        height = int(height or 1216)
    return M.submit(build_graph(prompt, width=width, height=height, seed=seed,
                                loras=use_loras, steps=steps, cfg=cfg,
                                quality=q_key, unet=unet), "krea2-anime")


def status(pid: str) -> dict[str, Any]:
    rec = M.history(pid)
    if not rec:
        return {"status": "running"}
    st = (rec.get("status") or {}).get("status_str")
    if st == "error":
        return {"status": "error", "error": json.dumps(rec.get("status"), ensure_ascii=False)[:400]}
    imgs = M.images_all(rec)
    if not imgs:
        return {"status": "running"}
    return {"status": "done", "images": [
        {"filename": i["filename"], "subfolder": i.get("subfolder", ""), "type": i.get("type", "output")}
        for i in imgs]}


# ---------------- 引擎规则移植（梨花版提示词引擎 2.1 / 2.2 / 8.5） ----------------
QUALITY_WORDS = (
    "masterpiece", "best quality", "high quality", "ultra detailed", "ultra-detailed",
    "8k", "4k", "hdr", "award-winning", "award winning", "highly detailed",
    "extremely detailed", "insanely detailed", "top quality",
    "very aesthetic", "absurdres", "highres",
)

_QUALITY_RE = re.compile(
    r"(?i)(?:^|(?<=[\s,;.]))(?:" + "|".join(re.escape(w) for w in QUALITY_WORDS) + r")(?=$|[\s,;.\)])"
)

# 互斥画风对（引擎 8.5）：同时出现时只保留先出现的那个
EXCLUSIVE_STYLES = [
    ("watercolor", ("oil painting", "impasto", "gouache")),
    ("flat graphic", ("3d render", "photorealistic render", "octane render")),
    ("cel shading", ("modern digital", "no grain")),
    ("black and white manga", ("neon", "vivid color")),
]


def sanitize_prompt(text: str) -> str:
    """删质量空话、压多余空格与孤立逗号，完整保留自然语言大小写与句子结构。"""
    s = (text or "").strip()
    if not s:
        return ""
    s = _QUALITY_RE.sub("", s)
    s = re.sub(r"\s*,\s*,+", ", ", s)
    s = re.sub(r"\s+([,.;!?])", r"\1", s)
    s = " ".join(s.split())
    return s.strip(" ,;")


def enforce_styles(text: str) -> str:
    """互斥画风：同一段里冲突时保留先出现的那个，删掉后一个的触发词。"""
    s = text
    low = s.lower()
    for keep, conflicts in EXCLUSIVE_STYLES:
        if keep in low:
            for c in conflicts:
                if c in low:
                    s = re.sub(re.escape(c), "", s, flags=re.I)
                    low = s.lower()
    return " ".join(s.split())
