"""Anima-V6 独立项目：两条工作流的 API 图构建器。

设计上与 `anima_core`（app 首页那套 DeepSeek + wildcard）**完全无关**：
提示词由 ComfyUI 那边的 `AnimaV6RandomPrompt` 节点生成（档位/角色/场景都在面板里配），
这里只负责把参数装进图、提交、等图。

对应 ComfyUI 面板里的两条工作流：
  art   = ▶▷Anima-艺术构图哑光_29B_16x9（native-node 版）  1280×720 → ×1.5 → 6 步二采
  miao  = ▶▷Anima-miaomiaoHarem_anima12_8步竖屏（native-node 版） 720×1280 / 8 步
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Any

COMFY = os.environ.get("ANIMA_COMFY", "http://127.0.0.1:8188")

# ---------------------------------------------------------------- 常量

CLIP_NAME = "qwen_3_06b_base.safetensors"
VAE_NAME = "qwen_image_vae.safetensors"

ART = dict(
    key="art",
    label="29B 艺术构图",
    desc="29B 底模 + 16 步首采 + 1.5× 像素放大 + 6 步二采，出 1920×1080",
    unet=r"Anima\anima29B_v10_bf16.safetensors",
    # 2026-11-22 实测修正：light 0.8 + konya 0.3 会把画面拉成「3D 塑料」、手脚粘连；
    # 按插件作者 LoRA 指南换成 turbo .85 / light .30 / masterpiece .60
    loras=[(r"anima\anima-turbo-lora-v0.2.safetensors", 0.85),
           (r"anima\anima-base-1-light-concepts-v31.safetensors", 0.30),
           (r"anima\anima-base-1-masterpiece-v51.safetensors", 0.60)],
    positive_extra="",
    negative=("worst quality, low quality, score_1, score_2, score_3, lowres, jpeg artifacts, blurry, "
              "bad anatomy, extra limbs, deformed hands, extra digits, close-up, portrait, text, watermark, "
              "signature, glossy skin, shiny skin, oily skin, glistening, wet look, sweaty skin, glossy lips, "
              "wet hair, heavy makeup, oil painting style"),
    steps=16, cfg=2.0, sampler="er_sde", scheduler="beta",
    second=dict(steps=6, cfg=2.0, denoise=0.20),
    # 作者原版是 1536×864：同一 16 步下 1280×720 会「球大、人小、画面发空」，长边必须 1536
    sizes={"16:9": (1536, 864), "9:16": (864, 1536), "1:1": (1152, 1152), "3:4": (1152, 1536), "4:3": (1536, 1152)},
    default_ratio="16:9",
    prefix="V6/艺术构图",
)

MIAO = dict(
    key="miao",
    label="miaomiaoHarem 竖屏",
    desc="二次元合并版 8 步直出，720×1280，链路最短",
    unet=r"Anima\miaomiaoHarem_anima12.safetensors",
    loras=[(r"anima\anima-turbo-lora-v0.2.safetensors", 1.00),
           (r"anima\konyaKarasue_Anima1_lora_V42.safetensors", 0.30),
           (r"anima\kinokohime_v2.safetensors", 0.60),
           (r"anima\basic hands.safetensors", 0.50)],
    positive_extra=", @4x0style, perfect hands",
    negative=("worst quality, low quality, score_1, score_2, score_3, artist name, simple background, lowres, "
              "(bad), text, error, fewer, extra, missing, worst quality, jpeg artifacts, low quality, watermark, "
              "unfinished, displeasing, oldest, early, signature, artistic error, username, scan, [abstract], "
              "english text, shiny hair, extra toes"),
    steps=8, cfg=1.0, sampler="er_sde", scheduler="beta",
    second=None,
    sizes={"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (1024, 1024), "3:4": (912, 1216), "4:3": (1216, 912)},
    default_ratio="9:16",
    prefix="V6/miaomiaoHarem",
)

PROJECTS = {"art": ART, "miao": MIAO}

LEVELS = ["sfw", "suggestive", "explicit", "hardcore", "extreme", "any"]

# 档位中文名与口径（对齐插件 README 的档位速查表）
LEVEL_INFO = [
    {"key": "sfw", "zh": "安全", "desc": "无任何暴露向内容，最保守"},
    {"key": "suggestive", "zh": "暗示", "desc": "有暗示但不露：泳装 · 高开叉 · 镂空 · 短裙"},
    {"key": "explicit", "zh": "裸露", "desc": "明显裸露或透视"},
    {"key": "hardcore", "zh": "硬核", "desc": "性行为 / 性道具 / 束缚"},
    {"key": "extreme", "zh": "极端", "desc": "群体 / 极端内容"},
    {"key": "any", "zh": "不限", "desc": "不设上限，全库开放"},
]


# ---------------------------------------------------------------- 小工具

def _prompt_node(pid: str, *, level: str, seed: int, selected: str, extra: str,
                 scene: str = "") -> dict[str, Any]:
    """ComfyUI 那边 AnimaV6RandomPrompt 的完整输入（required 全填，optional 用默认）。

    强制场景走引擎自己的约定：`fields.n_canon = 3.0` + `options.n_canon` 里只有该场景 = 3.0
    （与面板「套用场景」写进去的东西逐字一致，见插件 js 第 3841 行附近）。
    """
    weights = ""
    if scene:
        weights = json.dumps({"fields": {"n_canon": 3.0},
                              "options": {"n_canon": {scene: 3.0}}}, ensure_ascii=False)
    return {
        pid: {
            "class_type": "AnimaV6RandomPrompt",
            "inputs": {
                "nsfw_level": level,
                "seed": seed,
                "tag_cap": "48",
                "base_prob": 0.65,
                "disabled_sections": "",
                "lock_fields": "",
                "force_role": "",
                "weights_json": weights,
                "extra_body": extra,
                "appearance_follow": True,
                "selected_roles": selected,
                "big_breasts": False,
                "role_works": "",
                "breast_size": "不指定",
                "outfit_style": "随机",
                "role_fav_only": False,
                "hair_follow": True,
                "hair_len_pick": "角色标签发型",
                "hair_tie_pick": "角色标签发型",
                "hair_curl_pick": "角色标签发型",
                "hair_acc_pick": "角色标签发型",
                "role_pick": True,
                "scene_pick": not bool(scene),
            },
        }
    }


def _build(project: dict[str, Any], *, seed: int, width: int, height: int, level: str,
           role: str, extra: str, second_pass: bool, prefix: str, scene: str = "") -> dict[str, Any]:
    g: dict[str, Any] = {
        "10": {"class_type": "UNETLoader", "inputs": {"unet_name": project["unet"], "weight_dtype": "default"}},
        "12": {"class_type": "CLIPLoader",
               "inputs": {"clip_name": CLIP_NAME, "type": "stable_diffusion", "device": "default"}},
        "13": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_NAME}},
        "40": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
    }
    model, clip = ["10", 0], ["12", 0]
    for i, (name, w) in enumerate(project["loras"]):
        nid = str(20 + i)
        g[nid] = {"class_type": "LoraLoader",
                  "inputs": {"model": model, "clip": clip, "lora_name": name,
                             "strength_model": w, "strength_clip": w}}
        model, clip = [nid, 0], [nid, 1]

    g["30"] = {"class_type": "ModelAttentionBackend",
               "inputs": {"model": model, "attention": "comfy kitchen attention"}}
    g.update(_prompt_node("31", level=level, seed=seed, selected=role, extra=extra, scene=scene))
    g["32"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": clip, "text": ["31", 0]}}
    g["33"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": clip, "text": project["negative"]}}
    g["34"] = {"class_type": "KSampler", "inputs": {
        "model": ["30", 0], "positive": ["32", 0], "negative": ["33", 0], "latent_image": ["40", 0],
        "seed": seed, "steps": project["steps"], "cfg": project["cfg"],
        "sampler_name": project["sampler"], "scheduler": project["scheduler"], "denoise": 1.0}}
    g["35"] = {"class_type": "VAEDecode", "inputs": {"samples": ["34", 0], "vae": ["13", 0]}}

    if project.get("second") and second_pass:
        s = project["second"]
        g["36"] = {"class_type": "ImageScaleBy", "inputs": {"image": ["35", 0], "upscale_method": "lanczos", "scale_by": 1.5}}
        g["37"] = {"class_type": "VAEEncodeTiled", "inputs": {
            "pixels": ["36", 0], "vae": ["13", 0], "tile_size": 512, "overlap": 64,
            "temporal_size": 4096, "temporal_overlap": 8}}
        g["38"] = {"class_type": "KSampler", "inputs": {
            "model": ["30", 0], "positive": ["32", 0], "negative": ["33", 0], "latent_image": ["37", 0],
            "seed": seed + 1, "steps": s["steps"], "cfg": s["cfg"],
            "sampler_name": project["sampler"], "scheduler": project["scheduler"], "denoise": s["denoise"]}}
        g["39"] = {"class_type": "VAEDecode", "inputs": {"samples": ["38", 0], "vae": ["13", 0]}}
        g["41"] = {"class_type": "LazySwitchKJ", "inputs": {
            "switch": True, "on_false": ["35", 0], "on_true": ["39", 0]}}
        image = ["41", 0]
    else:
        image = ["35", 0]

    g["42"] = {"class_type": "SaveImage", "inputs": {"images": image, "filename_prefix": prefix}}
    return g


# ---------------------------------------------------------------- 对外

def build(project_key: str, *, seed: int, ratio: str | None = None, level: str = "sfw",
          role: str = "", extra: str = "", second_pass: bool = True,
          prefix: str | None = None, scene: str = "") -> dict[str, Any]:
    project = PROJECTS.get(project_key) or ART
    w, h = project["sizes"].get(ratio or project["default_ratio"], project["sizes"][project["default_ratio"]])
    if level not in LEVELS:
        level = "sfw"
    pfx = prefix or f'{project["prefix"]}/{time.strftime("%Y%m%d-%H%M%S")}'
    return _build(project, seed=seed, width=w, height=h, level=level, role=role,
                  extra=extra, second_pass=second_pass, prefix=pfx, scene=scene)


def submit(graph: dict[str, Any], client_id: str = "anima-v6") -> str:
    body = json.dumps({"prompt": graph, "client_id": client_id}).encode()
    req = urllib.request.Request(COMFY + "/prompt", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())["prompt_id"]


def history(prompt_id: str) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"{COMFY}/history/{prompt_id}", timeout=60) as r:
            d = json.loads(r.read())
    except Exception:
        return None
    return d.get(prompt_id)


def images_of(record: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for node in (record.get("outputs") or {}).values():
        for img in (node.get("images") or []):
            out.append({"filename": img["filename"], "subfolder": img.get("subfolder", ""),
                        "type": img.get("type", "output")})
    return out


def wardrobe_health() -> dict[str, Any]:
    try:
        with urllib.request.urlopen(f"{COMFY}/anima-wardrobe-v6/health", timeout=20) as r:
            return json.loads(r.read())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def options() -> dict[str, Any]:
    return {
        "projects": [{"key": p["key"], "label": p["label"], "desc": p["desc"],
                      "sizes": list(p["sizes"]), "default_ratio": p["default_ratio"],
                      "second": bool(p.get("second")), "steps": p["steps"]}
                     for p in PROJECTS.values()],
        "levels": LEVEL_INFO,
        "wardrobe": wardrobe_health(),
    }
