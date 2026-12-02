# -*- coding: utf-8 -*-
"""MJ 4.5 鱼酥工作流的服务端封装：模板 → 参数化 → 提交。"""
from __future__ import annotations

import copy
import json
import os
import random
import time
from pathlib import Path
from typing import Any

import httpx

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "mj_template.json")
COMFY = os.environ.get("ANIMA_COMFY", "http://127.0.0.1:8188")

# 复用同一个 Client：这台机器上每次新建连接要 0.8–1.7 秒（疑似安全软件拦新 socket），
# 复用连接后是 2 毫秒级。所有 ComfyUI 调用都走 http_get / http_post，别再直接 httpx.get。
CLIENT = httpx.Client(
    timeout=httpx.Timeout(120.0, connect=5.0),
    limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
    trust_env=False,
)


def http_get(url: str, **kw) -> httpx.Response:
    return CLIENT.get(url, **kw)


def http_post(url: str, **kw) -> httpx.Response:
    return CLIENT.post(url, **kw)

# ResolutionSelector 的合法标签
RATIOS = {
    "16:9": "16:9 (Widescreen)",
    "9:16": "9:16 (Portrait Widescreen)",
    "1:1": "1:1 (Square)",
    "3:2": "3:2 (Photo)",
    "2:3": "2:3 (Portrait Photo)",
    "4:3": "4:3 (Standard)",
    "3:4": "3:4 (Portrait Standard)",
    "21:9": "21:9 (Ultrawide)",
}

NODES = {
    "prompt": "76", "resolution": "19", "latent": "22",
    "seed_moss": "16", "seed_krea": "276",
    "save_final": "407", "save_draft": "437",
    "img2img": "415", "img2img_denoise": "417", "img2img_image": "419",
    "upscale": "355",
    # 换底模时插入的 UNETLoader，以及一采（MOSS）采样器
    "swap_unet": "900", "moss_sampler": "16",
}

# ---------------------------------------------------------------- 底模可选
# 默认仍是模板原样：base+sft 走 MOSSMergePreset，再挂两个 LoRA。
MERGE_MODEL = {
    "id": "sft_merge",
    "label": "MOSS SFT · 合并流",
    "kind": "merge",
    "unet": None,
}
# 默认底模：绘真（写实向；实测同图同词，材质与皮肤明显好于合并流）
DEFAULT_MODEL = "mossPhotographic_sftInt810.safetensors"   # 写真向新模，影棚质感

# 直接整模时的显示名；没写到的就用文件名
MODEL_LABELS = {
    "dirty-mossv2-convrot8": "Dirty-Moss V2 · int8",
    "dirty-mossv2": "Dirty-Moss V2 · bf16",
    "moss-dirtymoss_int8_convrot": "Dirty-Moss V1 · int8",
    "moss_image_sft_bf16": "MOSS Image SFT · bf16",
    "moss_image_sft_int8_convrot": "MOSS Image SFT · int8",
    "moss_image_base_bf16": "MOSS Image Base · bf16",
    "moss_image_base_int8_convrot": "MOSS Image Base · int8",
    "mossphotographic_sftint810": "Photographic SFT · int8",
    "mossphotographic": "Photographic SFT",
}

_UNET_CACHE: dict[str, Any] = {"ts": 0.0, "names": []}

# 底模差异说明（按名字里的关键词匹配，长词优先匹配）。选完下拉在下面显示一行
MODEL_DESCS = [
    ("mossphotographic", "Photographic SFT：写真向新模（社区微调），皮肉质感更实；建议 8–12 步试"),
    ("dirty-mossv2", "Dirty-Moss V2：脏感与对比最重，暗部厚，适合氛围/胶片片"),
    ("dirtymoss", "Dirty-Moss V1：皮肤质感和脏感强、对比重，偏氛围片"),
    ("moss_image_sft", "MOSS SFT 微调版：指令跟随更准、细节最足；bf16 显存占用大，int8 省一半"),
    ("moss_image_base", "MOSS Base 原版：风格没被调死、可塑性最好，适合自己搭 LoRA；比 SFT 更“素”"),
    ("artius", "artiusMoss：艺术化/插画感，色彩浓、笔触重，离真人更远"),
    ("moody", "moodyMossMix：冷调情绪向，暗部厚重、饱和度低"),
    ("imagine", "mossImagine：构图和想象力强，题材跟手，出片更容易有想法"),
    ("artshoot", "rayMossArtshoot：写真向，光比和人像质感好，适合真人摄影"),
    ("miaomiao", "动漫 miaomiao：二次元脸型、上色干净，离真人最远"),
    ("pornmaster", "pornmaster：成人写实向，人体与写实皮肤优先"),
    ("refinedrealism", "绘真 refinedRealism：写实精修，五官和皮肤最接近真人"),
]

MERGE_DESC = "合并流：MOSS SFT 底模 + LoRA，兼容性最好、泛化稳，默认用它"


def _model_desc(name: str) -> str:
    key = str(name).lower()
    for needle, desc in MODEL_DESCS:
        if needle in key:
            return desc
    low = key.split("\\")[-1]
    if "bf16" in low:
        return "bf16 精度：细节最足，显存占用大、速度略慢"
    if "int8" in low:
        return "int8 量化：观感接近 bf16，显存省一半、速度更快"
    return ""


# 二采（Krea2）差异说明
KREA_DESCS = [
    # 必须排在 ultra 前面：文件名里同时带 ultra 时别被「ultra v16」抢走
    ("yogikrea2", "Ultra Realistic by Stable Yogi：12 步 / CFG 1.5，皮肤纹理与自然光最真，比 turbo 慢 3 倍多"),
    ("yogi", "Ultra Realistic by Stable Yogi：12 步 / CFG 1.5，皮肤纹理与自然光最真，比 turbo 慢 3 倍多"),
    ("moodyred", "Krea2 暗调版：偏低饱和/情绪向，成人题材更稳"),
    ("musebystable", "Krea2 Muse v30 turbo：偏柔和美型，脸更“甜”"),
    ("ultra", "Krea2 ultra v16：锐度和清晰度最高，皮肤纹理最明显"),
    ("raw", "Krea2 raw：非 turbo 原版，26 步 / CFG 3.5，细节更足但慢三倍多"),
    ("turbo_int8", "Krea2 turbo int8：和默认同源，量化版更省显存"),
    ("turbo_fp8", "Krea2 turbo fp8：默认二采的 fp8 版本，体积小、速度相当"),
]


def _krea_desc(name: str) -> str:
    key = str(name).lower()
    for needle, desc in KREA_DESCS:
        if needle in key:
            return desc
    if "turbo" in key:
        return "turbo：8 步 / CFG 1，快且稳，通用首选"
    return ""


def _known_unets() -> list[str]:
    """ComfyUI 认识的全部 UNET（含子目录）；问不到就只留合并流。"""
    if time.time() - float(_UNET_CACHE["ts"] or 0) < 20 and _UNET_CACHE["names"]:
        return list(_UNET_CACHE["names"])
    names: list[str] = []
    try:
        info = http_get(COMFY + "/object_info/UNETLoader", timeout=5).json()
        req = ((info.get("UNETLoader") or {}).get("input") or {}).get("required") or {}
        spec = req.get("unet_name") or [[]]
        names = [str(x) for x in (spec[0] or [])]
    except Exception:  # noqa: BLE001
        names = []
    _UNET_CACHE.update(ts=time.time(), names=names)
    return list(names)


def _pretty(stem: str) -> str:
    """moss-xxx_int8_convrot -> xxx，看得懂就行。"""
    s = stem
    for suffix in ("_int8_convrot", "_int8", "_convrot", "_bf16"):
        if s.lower().endswith(suffix):
            s = s[: -len(suffix)]
            break
    if s.lower().startswith("moss-"):
        s = s[5:]
    return s or stem


def _rank(stem: str) -> tuple[int, str]:
    low = stem.lower()
    if low.startswith("moss-"):
        low = low[5:]
    if low.startswith("dirty"):
        return (0, low)
    if low.startswith("moss_image_sft"):
        return (1, low)
    if low.startswith("moss_image_base"):
        return (2, low)
    return (3, low)


# 一采（MOSS）分模型自动参数预设（按关键词长词优先匹配）
# is_turbo=True 表示模型本身已做 8 步蒸馏，即使开启「快速模式」也不得再叠 MOSS-DMD LoRA
MOSS_PRESETS: list[tuple[str, dict[str, Any]]] = [
    ("sftturbo", {"steps": 8, "cfg": 1.0, "is_turbo": True}),
    ("moss_turbo", {"steps": 8, "cfg": 1.0, "is_turbo": True}),
    ("turbo", {"steps": 8, "cfg": 1.0, "is_turbo": True}),
    ("mossphotographic", {"steps": 15, "cfg": 2.8, "is_turbo": False}),
    ("photographic", {"steps": 15, "cfg": 2.8, "is_turbo": False}),
    ("refinedrealism", {"steps": 18, "cfg": 2.8, "is_turbo": False}),
    ("rayartshoot", {"steps": 18, "cfg": 3.0, "is_turbo": False}),
    ("artshoot", {"steps": 18, "cfg": 3.0, "is_turbo": False}),
    ("snofsmoss", {"steps": 18, "cfg": 2.8, "is_turbo": False}),
    ("wkb-moss", {"steps": 18, "cfg": 2.8, "is_turbo": False}),
    ("paxsinica", {"steps": 25, "cfg": 3.5, "is_turbo": False}),
    ("dirty-mossv2", {"steps": 25, "cfg": 3.0, "is_turbo": False}),
    ("dirtymoss", {"steps": 25, "cfg": 3.0, "is_turbo": False}),
    ("moody", {"steps": 25, "cfg": 3.0, "is_turbo": False}),
    ("pornmaster", {"steps": 25, "cfg": 3.0, "is_turbo": False}),
    ("oneobsession", {"steps": 25, "cfg": 3.5, "is_turbo": False}),
    ("hassaku", {"steps": 25, "cfg": 3.5, "is_turbo": False}),
    ("boleromix", {"steps": 25, "cfg": 3.5, "is_turbo": False}),
    ("hooch", {"steps": 25, "cfg": 3.5, "is_turbo": False}),
    ("miaomiao", {"steps": 25, "cfg": 3.5, "is_turbo": False}),
    ("1111_hina", {"steps": 25, "cfg": 3.5, "is_turbo": False}),
    ("moss_image_sft", {"steps": 25, "cfg": 2.8, "is_turbo": False}),
    ("moss_image_base", {"steps": 25, "cfg": 3.0, "is_turbo": False}),
    ("sft_merge", {"steps": 25, "cfg": 2.8, "is_turbo": False}),
]
MOSS_PRESET_DEFAULT: dict[str, Any] = {"steps": 20, "cfg": 2.8, "is_turbo": False}


def moss_preset(name: str | None) -> dict[str, Any]:
    """按一采 MOSS 底模名自动匹配推荐步数、CFG 与是否自带 Turbo。"""
    key = str(name or "").lower()
    for needle, val in MOSS_PRESETS:
        if needle in key:
            return dict(val)
    return dict(MOSS_PRESET_DEFAULT)


def model_list() -> list[dict[str, Any]]:
    """可选的底模：合并流 + 磁盘上所有 MOSS 整模（新文件丢进去就会出现）。"""
    mp0 = moss_preset(MERGE_MODEL["id"])
    out = [dict(MERGE_MODEL, available=True, desc=MERGE_DESC,
                steps=mp0["steps"], cfg=mp0["cfg"], is_turbo=mp0["is_turbo"])]
    found: dict[str, dict[str, Any]] = {}
    for name in _known_unets():
        stem = Path(name).stem
        key = stem.lower()
        if "moss" not in key or key in found:
            continue
        mp = moss_preset(name)
        found[key] = {
            "id": name,
            "label": MODEL_LABELS.get(key) or _pretty(stem),
            "kind": "direct",
            "unet": name,
            "available": True,
            "desc": _model_desc(name),
            "steps": mp["steps"],
            "cfg": mp["cfg"],
            "is_turbo": mp["is_turbo"],
        }
    out.extend(sorted(found.values(), key=lambda m: _rank(Path(m["id"]).stem)))
    return out


def resolve_model(model_id: str | None) -> dict[str, Any]:
    """把前端传来的 id 认成一项；认不出来就回默认，不报错。"""
    models = {m["id"]: m for m in model_list()}
    if model_id:
        if model_id in models:
            return models[model_id]
        want = Path(model_id).name.lower()
        for m in models.values():
            if m.get("unet") and Path(m["unet"]).name.lower() == want:
                return m
    return models.get(DEFAULT_MODEL, dict(MERGE_MODEL, available=True))


def model_label(model_id: str | None) -> str:
    return str(resolve_model(model_id).get("label") or "")


# ---------------------------------------------------------------- 二采底模
DEFAULT_KREA = "krea-2-turbo.safetensors"
_CKPT_HINTS = ("krea", "ink", "jade", "moyu", "mo_yu")

# 二采采样参数预设：按总步数精确匹配 start_at_step（等效保留 ~63% 一采构图，仅最后 ~37% 精修质感）
KREA_PRESET_FILE = os.path.join(HERE, "krea_presets.json")
KREA_DEFAULT_DENOISE = 0.375
KREA_PRESETS = {
    # Ultra Realistic by Stable Yogi（必须排在 ultra/turbo 之前）：12 步 / CFG 1.5 / start=8（跑最后 4 步，33% 稳构图）
    "yogikrea2": {"steps": 12, "cfg": 1.5, "start": 8},
    "yogi": {"steps": 12, "cfg": 1.5, "start": 8},
    "white_marble": {"steps": 8, "cfg": 1.0, "start": 5},
    "白玉": {"steps": 8, "cfg": 1.0, "start": 5},
    "红潮": {"steps": 8, "cfg": 1.0, "start": 5},
    "dasiwa": {"steps": 8, "cfg": 1.0, "start": 5},
    "kreamania": {"steps": 8, "cfg": 1.0, "start": 5},
    "ultra": {"steps": 8, "cfg": 1.0, "start": 5},
    "muse": {"steps": 8, "cfg": 1.0, "start": 5},
    "turbo": {"steps": 8, "cfg": 1.0, "start": 5},
    "ink": {"steps": 8, "cfg": 1.0, "start": 5},
    "jade": {"steps": 8, "cfg": 1.0, "start": 5},
    # 非蒸馏 Raw 原版：26 步 / CFG 3.5 / start=17（跑最后 9 步，~35% 重绘，防止洗毁一采构图）
    "raw": {"steps": 26, "cfg": 3.5, "start": 17},
    "base": {"steps": 26, "cfg": 3.5, "start": 17},
    "default": {"steps": 8, "cfg": 1.0, "start": 5},
}


def krea_start_step(steps: int, preset: dict[str, Any] | None = None,
                    denoise: float | None = None) -> int:
    """按二采总步数动态计算 KSamplerAdvanced 的 start_at_step，避免高步数模型把一采构图洗掉。"""
    s = max(2, int(steps or 8))
    if denoise is not None:
        d = max(0.15, min(0.85, float(denoise)))
        return max(1, min(s - 1, int(round(s * (1.0 - d)))))
    if preset and "start" in preset and int(preset.get("steps") or 0) == s:
        return max(1, min(s - 1, int(preset["start"])))
    return max(1, min(s - 1, int(round(s * (1.0 - KREA_DEFAULT_DENOISE)))))


def _krea_preset_table() -> dict[str, dict[str, Any]]:
    """内置预设；如果 krea_presets.json 存在就用它的（同名键覆盖，default 也覆盖）。"""
    table: dict[str, dict[str, Any]] = {k: dict(v) for k, v in KREA_PRESETS.items()}
    try:
        with open(KREA_PRESET_FILE, encoding="utf-8") as f:
            over = json.load(f)
        if isinstance(over, dict):
            for k, v in over.items():
                if isinstance(v, dict) and "steps" in v and "cfg" in v:
                    item: dict[str, Any] = {"steps": int(v["steps"]), "cfg": float(v["cfg"])}
                    if "start" in v:
                        item["start"] = int(v["start"])
                    table[str(k).lower()] = item
    except Exception:  # noqa: BLE001
        pass
    return table


def krea_preset(name: str | None) -> dict[str, Any]:
    """按文件名挑预设：先精确匹配（不含扩展名），再按关键字，最后 default。"""
    table = _krea_preset_table()
    stem = Path(str(name or "")).stem.lower()
    if stem in table:
        p = dict(table[stem])
        p["start"] = krea_start_step(int(p["steps"]), p)
        return p
    for key, val in table.items():
        if key != "default" and key in stem:
            p = dict(val)
            p["start"] = krea_start_step(int(p["steps"]), p)
            return p
    p = dict(table.get("default", {"steps": 8, "cfg": 1.0, "start": 5}))
    p["start"] = krea_start_step(int(p["steps"]), p)
    return p


def krea_model_list() -> list[dict[str, Any]]:
    """二采（Krea2）可选底模：分离式 UNet + AIO 单文件 checkpoint。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(name: str, kind: str, label: str) -> None:
        stem = Path(name).stem.lower()
        if stem in seen:
            return
        seen.add(stem)
        preset = krea_preset(name)
        out.append({"id": name, "label": label, "kind": kind, "name": name,
                    "steps": preset["steps"], "cfg": preset["cfg"],
                    "start_at_step": preset["start"],
                    "desc": _krea_desc(name)})

    for name in _known_unets():
        if "krea" in name.lower():
            add(name, "unet", Path(name).stem)
    try:
        info = http_get(COMFY + "/object_info/CheckpointLoaderSimple", timeout=5).json()
        ckpts = ((info.get("CheckpointLoaderSimple") or {}).get("input") or {}) \
            .get("required", {}).get("ckpt_name", [[]])[0] or []
    except Exception:  # noqa: BLE001
        ckpts = []
    for name in ckpts:
        low = str(name).lower()
        if any(k in low for k in _CKPT_HINTS):
            add(str(name), "ckpt", Path(str(name)).stem + " · AIO")
    out.sort(key=lambda m: (m["name"] != DEFAULT_KREA, m["kind"] != "unet", m["label"].lower()))
    return out


def resolve_krea(model_id: str | None) -> dict[str, Any]:
    """认不出的 id 一律回默认（krea-2-turbo 分离式 UNet）。"""
    models = {m["id"]: m for m in krea_model_list()}
    if model_id and model_id in models:
        return models[model_id]
    if model_id:
        want = Path(str(model_id)).name.lower()
        for m in models.values():
            if Path(m["name"]).name.lower() == want:
                return m
    return models.get(DEFAULT_KREA) or {
        "id": DEFAULT_KREA, "label": Path(DEFAULT_KREA).stem,
        "kind": "unet", "name": DEFAULT_KREA,
    }


def _pin_krea(graph: dict[str, Any], krea: dict[str, Any]) -> None:
    """换二采底模：分离式就换 UNetLoader 的名字；AIO 单文件插 CheckpointLoader 并接 MODEL/CLIP/VAE。"""
    if krea.get("kind") == "ckpt":
        graph["901"] = {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": krea["name"]},
            "_meta": {"title": "二采底模 · AIO"},
        }
        graph["433"]["inputs"]["model"] = ["901", 0]   # → LoRA 链 → 276
        graph["75"]["inputs"]["clip"] = ["901", 1]     # 二采正向编码
        graph["77"]["inputs"]["vae"] = ["901", 2]      # img2img 编码
        graph["277"]["inputs"]["vae"] = ["901", 2]     # 出图解码
    else:
        graph["269"]["inputs"]["unet_name"] = krea["name"]


def _pin_unet(graph: dict[str, Any], unet: str) -> None:
    """插一个 UNETLoader 并把它接到一采上：绕开合并/LoRA，直接用整模。"""
    graph[NODES["swap_unet"]] = {
        "class_type": "UNETLoader",
        "inputs": {"unet_name": unet, "weight_dtype": "default"},
        "_meta": {"title": "底模 · " + Path(unet).stem},
    }
    graph[NODES["moss_sampler"]]["inputs"]["model"] = [NODES["swap_unet"], 0]

_TEMPLATE: dict[str, Any] | None = None


def load_template() -> dict[str, Any]:
    global _TEMPLATE
    if _TEMPLATE is None:
        with open(TEMPLATE, encoding="utf-8") as f:
            _TEMPLATE = json.load(f)
    return _TEMPLATE


BEAUTY = "人物五官精致，脸型对称，皮肤细腻有质感，面部清晰，眼神有神，长相出众。"
NEG_EXTRA = (", lowres, blurry face, deformed face, asymmetric eyes, plain face, "
             "bad anatomy, messy hair, cross-eyed, skin blemishes, "
             "oily skin, shiny skin, wet look, glossy sheen, specular highlights, "
             "plastic highlight, greasy forehead, mirror finish, "
             "water droplets, sweat beads, wet skin, sparkle, glitter, "
             "salt-and-pepper noise, speckles, dusty texture")

# 关掉美颜词时改用的「真实质感」正面词（照着 draft 那张的观感写的）
REALISM = "，胶片颗粒，哑光皮肤质感，可见毛孔与细纹，织物呈哑光丝光，柔和高光带而非镜面反光，随手抓拍的纪实感"


def _new_seed() -> int:
    return random.SystemRandom().randrange(0, 2**48)


def _beautify_enabled() -> bool:
    """config.json 里的 beautify 开关（默认开）；改了要重启服务才生效。"""
    try:
        with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
            return bool(json.load(f).get("beautify", True))
    except Exception:  # noqa: BLE001
        return True


def _beautify(graph: dict[str, Any], prompt: str, mode: bool | None = None) -> None:
    """正面加锚点。mode=None 跟 config 走；True=美颜词，False=真实质感词。"""
    use_beauty = _beautify_enabled() if mode is None else bool(mode)
    text = prompt.rstrip()
    if use_beauty:
        if "五官精致" not in text:
            sep = "" if text.endswith(("。", "！", "？", "!", "?", ".")) else "，"
            text = text + sep + BEAUTY
    else:
        if "胶片颗粒" not in text:
            text = text + REALISM
    graph[NODES["prompt"]]["inputs"]["value"] = text
    neg = graph["26"]["inputs"].get("text") or ""
    if "blurry face" not in neg:
        graph["26"]["inputs"]["text"] = neg.rstrip(", ") + NEG_EXTRA


FAST_LORA = "moss\\MOSS-DMD 8步.safetensors"
FAST_STEPS = 8
FAST_CFG = 1.0
FAST_DEFAULT = False  # 默认走完整 35 步（实测那张写真题就是非极速出的）
FAST_MP = 1.5         # 极速模式的首采像素（二采再放大 1.5× 补回尺寸）


def _apply_fast(graph: dict[str, Any], strength: float = 1.0) -> None:
    """在首采模型链末端挂 DMD LoRA，并把首采压到 8 步 / CFG 1。"""
    src = graph["16"]["inputs"]["model"]
    graph["990"] = {
        "class_type": "LoraLoaderModelOnly",
        "inputs": {"lora_name": FAST_LORA, "strength_model": float(strength), "model": src},
        "_meta": {"title": "DMD 8步 加速"},
    }
    graph["16"]["inputs"]["model"] = ["990", 0]
    graph["356"]["inputs"]["value"] = FAST_STEPS
    graph["357"]["inputs"]["value"] = FAST_CFG


MOSS_STEPS_DEFAULT = 12   # Photographic SFT 实测：10–12 步性价比最高（约为 35 步细节的 91%）


# ---------------------------------------------------------------- 工作流档位
# App 顶部「工作流」选择器用。桌面端横评工作流的定稿参数搬到这里：
#   一采：merge 底模 → kromoss 8步 LoRA → feverdream 0.3 → TJFilmMoss 0.5 → RealismEnhancer 1.0
#   二采：Krea2 turbo 8步 / CFG 1 + 三连 LoRA（0.9 / 0.3 / 0.5）
FLOW_MJ = "mj"              # 老流程：模板原样，参数全走 UI
FLOW_MOBILE = "mobile"      # 手机同源：MOSS 8步 + 真人增强 → Krea2 二采
FLOW_MOSS1 = "moss1"        # 只跑一采，不进二采
FLOW_MEGA = "mega"          # 巨构巨物：一采同手机同源（不挂真人增强）→ 二采用 Yogi 12 步

FLOW_LABELS = {
    FLOW_MJ: "MJ 标准",
    FLOW_MOBILE: "手机同源",
    FLOW_MOSS1: "MOSS 一采",
    FLOW_MEGA: "巨构巨物",
}

KROMOSS_LORA = "moss\\lodestones-8-steps-dmd2-lora_resized_from_128_to_dynamic_69.safetensors"
REALISM_LORA = "MOSS-风格\\Moss-RealismEnhancer-V1.safetensors"
MEGA_KREA = "Krea2\\UltraRealisticYogiKrea2_v10_NVFP4.safetensors"

MOBILE_MOSS_LORAS = [(KROMOSS_LORA, 1.0), (REALISM_LORA, 1.0)]
MOBILE_MOSS_STEPS = 8
MOBILE_MOSS_CFG = 1.0
MOBILE_FEVERDREAM = 0.3
MOBILE_TJFILM = 0.5
MOBILE_KREA_LORAS = {"433": 0.9, "435": 0.3, "436": 0.5}


def normalize_flow(flow: Any) -> str:
    key = str(flow or "").strip().lower()
    return key if key in FLOW_LABELS else FLOW_MJ


def _prepend_loras(first: list, rest: list | None) -> list:
    """把档位自带的 LoRA 放前面；用户又手动选了同一支就不重复。"""
    seen = {"".join(ch for ch in str(n).lower() if ch.isalnum()) for n, _ in (rest or [])}
    out = [tuple(x) for x in first
           if "".join(ch for ch in str(x[0]).lower() if ch.isalnum()) not in seen]
    out.extend([tuple(x) for x in (rest or []) if x and len(x) >= 2])
    return out


# ---------------------------------------------------------------- 拒答削弱 LoRA
# 二采（Krea2）模型链末端常驻一条「去拒答」LoRA：krea2 会把暴怒、伤口、血、夸张表情
# 这类内容默认软处理掉，挂上它以后提示词跟随度明显回来，风格/构图几乎不动。
# 模板里的节点号是 902（901 被 _pin_krea 的 AIO 底模占用，别撞；460–468 也别用）。
REFUSAL_NODE = "902"
REFUSAL_LORA = "Krea2-电影感\\Krea2-RefusalReduction-v1.safetensors"   # v1 副作用最小；要更狠换 v2
REFUSAL_STRENGTH = 1.0
REFUSAL_DEFAULT = os.environ.get("ANIMA_REFUSAL", "1").strip().lower() not in (
    "0", "false", "no", "off", "")


def _norm_name(value: Any) -> str:
    return "".join(ch for ch in str(value).lower() if ch.isalnum())


def _drop_refusal(graph: dict[str, Any]) -> None:
    """摘掉拒答削弱 LoRA，把二采模型链直接接回采样器。"""
    node = graph.pop(REFUSAL_NODE, None)
    if not node:
        return
    src = node["inputs"].get("model")
    tgt = graph.get(NODES["seed_krea"])   # 276 = 二采 KSamplerAdvanced
    if tgt is not None and src and tgt["inputs"].get("model") == [REFUSAL_NODE, 0]:
        tgt["inputs"]["model"] = src


def _apply_refusal(graph: dict[str, Any], enabled: bool, strength: float) -> None:
    """开：保证二采模型链末端有这条 LoRA；关：整段摘掉。"""
    if not enabled:
        _drop_refusal(graph)
        return
    node = graph.get(REFUSAL_NODE)
    if node is None:
        tgt = graph.get(NODES["seed_krea"])
        if tgt is None:
            return
        graph[REFUSAL_NODE] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": REFUSAL_LORA,
                       "strength_model": float(strength),
                       "model": tgt["inputs"].get("model")},
            "_meta": {"title": "拒答削弱 LoRA · " + Path(REFUSAL_LORA).stem},
        }
        tgt["inputs"]["model"] = [REFUSAL_NODE, 0]
    else:
        node["inputs"]["lora_name"] = REFUSAL_LORA
        node["inputs"]["strength_model"] = float(strength)


def build_graph(*, prompt: str, count: int = 1, ratio: str = "16:9",
                prefix: str | None = None,
                image: str | None = None, denoise: float = 0.75,
                model: str | None = None,
                beautify: bool | None = None,
                krea_model: str | None = None,
                krea_steps: int | None = None,
                krea_cfg: float | None = None,
                krea_denoise: float | None = None,
                upscale: float | None = None,
                upscale_on: bool = True,
                img_scale: float | None = None,
                img_method: str = "bicubic",
                upscale_model: str | None = None,
                pose_image: str | None = None,
                pose_strength: float = 0.8,
                fast: bool | None = None,
                moss_steps: int | None = None,
                moss_cfg: float | None = None,
                flow: str | None = None,
                moss_loras: list | None = None,
                krea_loras: list | None = None,
                final_long_edge: int | None = None,
                mp: float | None = None,
                seed: int | None = None,
                neg_extra: str = "",
                refusal: bool | None = None,
                refusal_strength: float | None = None) -> dict[str, Any]:
    """一次只跑一张：2MP 下 batch>1 会吃满显存，多张由服务端串行提交。"""
    count = 1  # 保留参数，但固定单张
    graph = copy.deepcopy(load_template())
    _beautify(graph, prompt, beautify)

    # ---- 工作流档位：手机同源 / MOSS 一采 / 巨构巨物 ----
    _flow = normalize_flow(flow)
    if _flow in (FLOW_MOBILE, FLOW_MOSS1, FLOW_MEGA):
        # 巨构不挂真人增强（画面里没人，反而会往皮肤质感带）
        _extra = [(KROMOSS_LORA, 1.0)]
        if _flow != FLOW_MEGA:
            _extra.append((REALISM_LORA, 1.0))
        moss_loras = _prepend_loras(_extra, moss_loras)
        if moss_steps in (None, "", 0):
            moss_steps = MOBILE_MOSS_STEPS
        if moss_cfg is None:
            moss_cfg = MOBILE_MOSS_CFG
        fast = False                      # 加速靠 kromoss，不走 MOSS-DMD
        graph["394"]["inputs"]["strength_model"] = MOBILE_FEVERDREAM
        graph["395"]["inputs"]["strength_model"] = MOBILE_TJFILM
    if _flow in (FLOW_MOBILE, FLOW_MEGA):
        for nid, weight in MOBILE_KREA_LORAS.items():
            if nid in graph:
                graph[nid]["inputs"]["strength_model"] = float(weight)
    if _flow == FLOW_MEGA:
        krea_model = MEGA_KREA          # 巨构固定用 Yogi（预设自动给 12 步 / CFG 1.5）

    chosen = resolve_model(model)
    if chosen.get("kind") == "direct" and chosen.get("unet"):
        _pin_unet(graph, str(chosen["unet"]))

    _pin_krea(graph, resolve_krea(krea_model))

    # 拒答削弱：默认挂；用户自己在二采 LoRA 列表里已经选了同一支，就别叠两遍。
    _dup = any("refusalreduction" in _norm_name(x[0])
               for x in (krea_loras or []) if x and len(x) >= 2)
    _refusal_on = (REFUSAL_DEFAULT if refusal is None else bool(refusal)) and not _dup
    _refusal_w = float(refusal_strength if refusal_strength is not None else REFUSAL_STRENGTH)
    _apply_refusal(graph, _refusal_on, _refusal_w)

    # 二采采样参数：没显式指定就跟底模预设，并按总步数动态计算 start_at_step（防止高步数模型洗毁一采构图）
    preset = krea_preset(resolve_krea(krea_model)["name"])
    steps = int(krea_steps) if krea_steps else int(preset["steps"])
    cfg = float(krea_cfg) if krea_cfg else float(preset["cfg"])
    graph["358"]["inputs"]["value"] = steps
    graph["360"]["inputs"]["value"] = cfg
    if "276" in graph and isinstance(graph["276"].get("inputs"), dict):
        graph["276"]["inputs"]["start_at_step"] = krea_start_step(steps, preset, krea_denoise)

    res = graph[NODES["resolution"]]["inputs"]
    res["aspect_ratio"] = RATIOS.get(ratio, RATIOS["16:9"])
    graph[NODES["latent"]]["inputs"]["batch_size"] = count

    if upscale is not None:
        # 二采前的 latent 放大倍数：1.0 = 不放大（边缘最实，尺寸不变）
        graph["355"]["inputs"]["value"] = max(1.0, min(2.0, float(upscale)))

    # 放大开关：关掉时二采用原尺寸 latent，图不会被拉大
    if "460" in graph:
        graph["460"]["inputs"]["value"] = bool(upscale_on)
    if not upscale_on:
        graph["355"]["inputs"]["value"] = 1.0

    if seed is None:
        seed = _new_seed()
    seed = int(seed) & ((1 << 48) - 1)
    graph[NODES["seed_moss"]]["inputs"]["seed"] = seed
    graph[NODES["seed_krea"]]["inputs"]["noise_seed"] = seed

    if image:
        graph[NODES["img2img"]]["inputs"]["value"] = True
        graph[NODES["img2img_denoise"]]["inputs"]["value"] = float(denoise)
        graph[NODES["img2img_image"]]["inputs"]["image"] = image

    if "477" in graph:
        # 模板里锁姿态分支常驻；这里决定「走开关」还是「整段摘掉」。
        # 摘掉是为了不让 App 在没用锁姿态时白跑一遍深度估计。
        # 取「没走开关时的模型来源」：被 _pin_unet 换过就是 900，否则是 474 的 on_false
        cur = graph["16"]["inputs"]["model"]
        if isinstance(cur, list) and str(cur[0]) == "474":
            base_model = graph["474"]["inputs"]["on_false"]
        else:
            base_model = cur
        if pose_image:
            graph["472"]["inputs"]["model"] = base_model
            graph["474"]["inputs"]["on_false"] = base_model
            graph["477"]["inputs"]["value"] = True
            graph["470"]["inputs"]["image"] = pose_image
            graph["473"]["inputs"]["strength"] = max(0.0, min(1.5, float(pose_strength)))
        else:
            for k in ("470", "471", "472", "473", "474", "475", "476", "477"):
                graph.pop(k, None)
            graph["16"]["inputs"]["model"] = base_model
            graph["16"]["inputs"]["positive"] = ["25", 0]
            graph["16"]["inputs"]["negative"] = ["26", 0]
    elif pose_image:
        # 老模板兜底：现场插节点
        strength = max(0.0, min(1.5, float(pose_strength)))
        graph["470"] = {
            "class_type": "LoadImage",
            "inputs": {"image": pose_image},
            "_meta": {"title": "姿态参考图"},
        }
        graph["471"] = {
            "class_type": "DepthAnythingV2Preprocessor",
            "inputs": {"image": ["470", 0],
                       "ckpt_name": "depth_anything_v2_vitl.pth",
                       "resolution": 1024},
            "_meta": {"title": "深度图"},
        }
        graph["472"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "MOSS-风格\\moss-control.safetensors",
                       "strength_model": 1.0,
                       "model": graph["16"]["inputs"]["model"]},
            "_meta": {"title": "MOSS 控制适配器"},
        }
        graph["16"]["inputs"]["model"] = ["472", 0]
        graph["473"] = {
            "class_type": "MOSSImageControl",
            "inputs": {
                "positive": ["25", 0],
                "negative": ["26", 0],
                "vae": ["27", 0],
                "strength": strength,
                "start_percent": 0.0,
                "end_percent": 0.85,
                "color_map": ["470", 0],
                "depth_map": ["471", 0],
            },
            "_meta": {"title": "布局/色彩锁定 " + str(round(strength, 2))},
        }
        graph["16"]["inputs"]["positive"] = ["473", 0]
        graph["16"]["inputs"]["negative"] = ["473", 1]

    if upscale_on and upscale_model == "seedvr2":
        # SeedVR2（7B int8 · Conditioning 路线）：从「MOSS-Image-生图流（整合）」里那组放大照搬
        tail = (graph[NODES["save_final"]]["inputs"].get("images") or ["277", 0])
        factor = max(1.0, min(3.0, float(img_scale or 2.0)))
        graph["480"] = {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": "seedvr2_7b_int8_convrot.safetensors",
                       "weight_dtype": "default"},
            "_meta": {"title": "SeedVR2 7B int8"},
        }
        graph["481"] = {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "seedvr2_ema_vae_fp16.safetensors"},
            "_meta": {"title": "SeedVR2 VAE"},
        }
        graph["482"] = {
            "class_type": "ImageScaleBy",
            "inputs": {"image": tail, "upscale_method": "lanczos",
                       "scale_by": factor},
            "_meta": {"title": "放大 " + str(round(factor, 2)) + "×"},
        }
        graph["483"] = {
            "class_type": "SeedVR2Preprocess",
            "inputs": {"resized_images": ["482", 0]},
            "_meta": {"title": "SeedVR2 预处理"},
        }
        graph["484"] = {
            "class_type": "VAEEncodeTiled",
            "inputs": {"pixels": ["483", 0], "vae": ["481", 0],
                       "tile_size": 512, "overlap": 128,
                       "temporal_size": 64, "temporal_overlap": 8},
            "_meta": {"title": "分块编码"},
        }
        graph["485"] = {
            "class_type": "SeedVR2Conditioning",
            "inputs": {"model": ["480", 0], "vae_conditioning": ["484", 0]},
            "_meta": {"title": "SeedVR2 条件"},
        }
        graph["486"] = {
            "class_type": "KSampler",
            "inputs": {"seed": int(seed or 42) % (2 ** 48), "steps": 1, "cfg": 1.0,
                       "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0,
                       "model": ["480", 0], "positive": ["485", 0], "negative": ["485", 1],
                       "latent_image": ["484", 0]},
            "_meta": {"title": "SeedVR2 采样 1 步"},
        }
        graph["487"] = {
            "class_type": "VAEDecodeTiled",
            "inputs": {"samples": ["486", 0], "vae": ["481", 0],
                       "tile_size": 512, "overlap": 128,
                       "temporal_size": 64, "temporal_overlap": 8},
            "_meta": {"title": "分块解码"},
        }
        graph["488"] = {
            "class_type": "SeedVR2PostProcessing",
            "inputs": {"images": ["487", 0], "original_resized_images": ["482", 0],
                       "color_correction_method": "none"},
            "_meta": {"title": "SeedVR2 后处理"},
        }
        graph[NODES["save_final"]]["inputs"]["images"] = ["488", 0]
    elif upscale_on and upscale_model:
        # 超分模型放大：解码后过 ESRGAN/UltraSharp，再归一到目标倍数
        factor = 2.0 if "x2" in upscale_model.lower() else 4.0
        target = max(1.0, min(4.0, float(img_scale or factor)))
        graph["451"] = {
            "class_type": "UpscaleModelLoader",
            "inputs": {"model_name": upscale_model},
            "_meta": {"title": "超分模型 · " + upscale_model},
        }
        graph["452"] = {
            "class_type": "ImageUpscaleWithModel",
            "inputs": {"upscale_model": ["451", 0], "image": ["277", 0]},
            "_meta": {"title": "超分放大"},
        }
        tail = ["452", 0]
        if abs(target - factor) > 0.02:
            graph["453"] = {
                "class_type": "ImageScaleBy",
                "inputs": {"image": tail, "upscale_method": "lanczos",
                           "scale_by": max(0.1, target / factor)},
                "_meta": {"title": "归一到 " + str(round(target, 2)) + "×"},
            }
            tail = ["453", 0]
        graph[NODES["save_final"]]["inputs"]["images"] = tail
    elif upscale_on and img_scale and float(img_scale) > 1.001:
        # 像素空间放大：出图之后再拉尺寸，不碰 latent，边缘不会波浪
        method = img_method if img_method in ("bicubic", "lanczos", "bilinear", "area") else "bicubic"
        graph["450"] = {
            "class_type": "ImageScaleBy",
            "inputs": {"image": ["277", 0], "upscale_method": method,
                       "scale_by": max(1.0, min(3.0, float(img_scale)))},
            "_meta": {"title": "像素放大 · " + method},
        }
        graph[NODES["save_final"]]["inputs"]["images"] = ["450", 0]

    # ---- LoRA 注入：一采挂 moss_loras，二采挂 krea_loras（0 权重的跳过）
    def _chain_loras(start_link, items, tag):
        link = start_link
        for k, item in enumerate(items or []):
            try:
                name, strength = item[0], float(item[1])
            except Exception:  # noqa: BLE001
                continue
            if not name or abs(strength) < 0.001:
                continue
            nid = f"{tag}{k}"
            graph[nid] = {
                "class_type": "LoraLoaderModelOnly",
                "inputs": {"model": link, "lora_name": name,
                           "strength_model": float(strength)},
                "_meta": {"title": f"LoRA · {name} @{strength:g}"},
            }
            link = [nid, 0]
        return link

    _m_model = graph["16"]["inputs"]["model"]
    graph["16"]["inputs"]["model"] = _chain_loras(_m_model, moss_loras, "LmA")
    if "276" in graph:
        _k_model = graph["276"]["inputs"]["model"]
        graph["276"]["inputs"]["model"] = _chain_loras(_k_model, krea_loras, "LkB")

    # 首采加速与分模型参数自动适配：
    # 1. 若一采底模本身已做 Turbo 蒸馏（如 Moss_Turbo / rayMossArtshoot_sftTurbo），
    #    严禁再叠 MOSS-DMD 加速 LoRA（双重蒸馏会炸色），直接走 8 步 / CFG 1.0。
    # 2. 非快速模式且未显式指定步数/CFG 时，按所选 MOSS 底模自动匹配最优参数。
    _m_preset = moss_preset(chosen.get("id"))
    _fast = FAST_DEFAULT if fast is None else bool(fast)
    if _m_preset.get("is_turbo"):
        graph["356"]["inputs"]["value"] = int(moss_steps or _m_preset["steps"])
        graph["357"]["inputs"]["value"] = float(moss_cfg if moss_cfg is not None else _m_preset["cfg"])
    elif _fast:
        _apply_fast(graph)
    else:
        graph["356"]["inputs"]["value"] = int(moss_steps or _m_preset["steps"] or MOSS_STEPS_DEFAULT)
        graph["357"]["inputs"]["value"] = float(moss_cfg if moss_cfg is not None else _m_preset["cfg"])

    # 若显式指定了 moss_cfg（例如手机同源档固定 1.0），始终以显式值为准
    if moss_cfg is not None:
        graph["357"]["inputs"]["value"] = float(moss_cfg)

    # 分辨率：显式给了就用；没给时极速模式走 1.5MP（配合二采放大 1.5×，出图更大还更快）
    target_mp = mp if mp else (FAST_MP if _fast else None)
    if target_mp:
        graph["19"]["inputs"]["megapixels"] = float(target_mp)

    # 二采前的统一缩放（节点 420）：决定最终输出长边，默认 2048
    if final_long_edge and "420" in graph:
        graph["420"]["inputs"]["scale_to_length"] = int(final_long_edge)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    prefix = prefix or f"mj_api/{stamp}"
    graph[NODES["save_final"]]["inputs"]["filename_prefix"] = prefix + "_final"
    graph[NODES["save_draft"]]["inputs"]["filename_prefix"] = prefix + "_draft"
    if neg_extra:
        for nid in ("26",):
            node = graph.get(nid)
            if node and isinstance(node.get("inputs"), dict):
                cur = node["inputs"].get("text")
                if isinstance(cur, str):
                    node["inputs"]["text"] = cur + ", " + neg_extra

    # MOSS 一采档：最终图直接取一采解码，二采整段不参与（ComfyUI 只跑输出需要的节点）
    if _flow == FLOW_MOSS1:
        graph[NODES["save_final"]]["inputs"]["images"] = ["23", 0]
        graph.pop(NODES["save_draft"], None)
        graph.pop("437", None)
    return graph


def build_upscale_graph(*, image: str, factor: float = 2.0, method: str = "seedvr2",
                        prefix: str = "upscale/out", prompt: str = "") -> dict[str, Any]:
    """只做放大：加载一张已有图 → 放大 → 保存。支持 h3 / seedvr2 / esrgan / bicubic。"""
    factor = max(1.0, min(4.0, float(factor)))
    g: dict[str, Any] = {
        "1": {"class_type": "LoadImage", "inputs": {"image": image},
              "_meta": {"title": "源图"}},
    }
    src: list = ["1", 0]

    if method == "h3":
        long_edge = 4096 if factor >= 3.0 else 3072
        g["470"] = {
            "class_type": "Minimax H3 图像高清修复 分块",
            "inputs": {
                "图像": src,
                "模型": "minimax_h3_image_pruned_int8_convrot.safetensors",
                "CLIP": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
                "VAE": "minimax_h3_image_vae_fp16.safetensors",
                "LoRA": "H3\\minimax-H3-image-高清放大_GH.safetensors",
                "LoRA强度": 1.0,
                "提示词": (prompt or "").strip() or "保持构图与颜色不变，将图像高清还原为惊人的8K画质。",
                "输出长边": long_edge,
                "分块尺寸": 1536,
                "视觉编码尺寸": "1280",
                "种子值": random.randint(1, (1 << 50) - 1),
                "步数": 6,
                "采样器": "lcm",
                "调度器": "simple",
                "颜色匹配": "无",
                "释放模型": True,
                "LoRA2": "无",
                "LoRA2强度": 1.0,
                "LoRA数量": 1,
            },
            "_meta": {"title": f"H3 语义高清 {long_edge}px"},
        }
        src = ["470", 0]
    elif method == "seedvr2":
        g["480"] = {"class_type": "UNETLoader",
                    "inputs": {"unet_name": "seedvr2_7b_int8_convrot.safetensors",
                               "weight_dtype": "default"},
                    "_meta": {"title": "SeedVR2 7B int8"}}
        g["481"] = {"class_type": "VAELoader",
                    "inputs": {"vae_name": "seedvr2_ema_vae_fp16.safetensors"},
                    "_meta": {"title": "SeedVR2 VAE"}}
        g["482"] = {"class_type": "ImageScaleBy",
                    "inputs": {"image": src, "upscale_method": "lanczos", "scale_by": factor},
                    "_meta": {"title": "预放大 " + str(round(factor, 2)) + "×"}}
        g["483"] = {"class_type": "SeedVR2Preprocess", "inputs": {"resized_images": ["482", 0]},
                    "_meta": {"title": "预处理"}}
        g["484"] = {"class_type": "VAEEncodeTiled",
                    "inputs": {"pixels": ["483", 0], "vae": ["481", 0],
                               "tile_size": 512, "overlap": 128,
                               "temporal_size": 64, "temporal_overlap": 8},
                    "_meta": {"title": "分块编码"}}
        g["485"] = {"class_type": "SeedVR2Conditioning",
                    "inputs": {"model": ["480", 0], "vae_conditioning": ["484", 0]},
                    "_meta": {"title": "条件"}}
        g["486"] = {"class_type": "KSampler",
                    "inputs": {"seed": 42, "steps": 1, "cfg": 1.0, "sampler_name": "euler",
                               "scheduler": "simple", "denoise": 1.0, "model": ["480", 0],
                               "positive": ["485", 0], "negative": ["485", 1],
                               "latent_image": ["484", 0]},
                    "_meta": {"title": "1 步采样"}}
        g["487"] = {"class_type": "VAEDecodeTiled",
                    "inputs": {"samples": ["486", 0], "vae": ["481", 0],
                               "tile_size": 512, "overlap": 128,
                               "temporal_size": 64, "temporal_overlap": 8},
                    "_meta": {"title": "分块解码"}}
        g["488"] = {"class_type": "SeedVR2PostProcessing",
                    "inputs": {"images": ["487", 0], "original_resized_images": ["482", 0],
                               "color_correction_method": "none"},
                    "_meta": {"title": "后处理"}}
        src = ["488", 0]
    elif method == "esrgan":
        g["490"] = {"class_type": "UpscaleModelLoader",
                    "inputs": {"model_name": "RealESRGAN_x2plus.pth"},
                    "_meta": {"title": "ESRGAN x2"}}
        g["491"] = {"class_type": "ImageUpscaleWithModel",
                    "inputs": {"upscale_model": ["490", 0], "image": src},
                    "_meta": {"title": "超分"}}
        if abs(factor - 2.0) > 0.02:
            g["492"] = {"class_type": "ImageScaleBy",
                        "inputs": {"image": ["491", 0], "upscale_method": "lanczos",
                                   "scale_by": factor / 2.0},
                        "_meta": {"title": "归一到 " + str(round(factor, 2)) + "×"}}
            src = ["492", 0]
        else:
            src = ["491", 0]
    else:
        g["490"] = {"class_type": "ImageScaleBy",
                    "inputs": {"image": src, "upscale_method": "bicubic", "scale_by": factor},
                    "_meta": {"title": "bicubic " + str(round(factor, 2)) + "×"}}
        src = ["490", 0]

    g["9"] = {"class_type": "SaveImage",
              "inputs": {"images": src, "filename_prefix": prefix},
              "_meta": {"title": "保存"}}
    return g


# ---------------------------------------------------------------- 视频放大
# 两条真·视频路线（都不是逐帧图片放大）：
#   recavsr — Wan2.2 TI2V-5B 蒸馏的单步流式 VSR，原生吃 VIDEO、吐 VIDEO，音轨跟着走，
#             6 秒片子在 5070 Ti 上实测约 72 秒（70 帧 1024×576 → 4096×2304）。
#   seedvr2 — SeedVR2 3B 逐帧重构，帧序列 → CreateVideo 回封装，画质最稳但慢得多
#             （同一条片子约 331 秒，输出 1920×1080）。
FFPROBE = os.environ.get("ANIMA_FFPROBE", r"D:\ffmpeg\bin\ffprobe.exe")
FFMPEG = os.environ.get("ANIMA_FFMPEG", r"D:\ffmpeg\bin\ffmpeg.exe")

VIDEO_ENGINES: dict[str, dict[str, Any]] = {
    "recavsr": {
        "label": "ReCaVSR 4×",
        "desc": "一步流式扩散超分，原生视频、带音轨；4× 是它训练时的目标倍数，最快最省心",
        "scale_locked": True,
    },
    "seedvr2": {
        "label": "SeedVR2 3B",
        "desc": "逐帧重构再回封装，画质最稳、细节最干净；速度约慢 4–5 倍，长片要有点耐心",
        "scale_locked": False,
    },
    "rtx": {
        "label": "RTX VSR（兔0262）",
        "desc": "NVIDIA 显卡自带的 VSR，Tensor Core 实时算；8 秒片十几秒就完，4× 以内都行，画质略逊于扩散法",
        "scale_locked": False,
    },
}

RECAVSR_TRANSFORMER = "transformer.safetensors"
RECAVSR_SIZES = {"2.0": "transformer.safetensors", "4.0": "transformer.safetensors"}
VIDEO_SEEDVR2_DIT = {
    "3b": "seedvr2_ema_3b_fp8_e4m3fn.safetensors",
    "7b": "seedvr2_ema_7b_fp8_e4m3fn_mixed_block35_fp16.safetensors",
}
VIDEO_SEEDVR2_VAE = "ema_vae_fp16.safetensors"


def probe_video(path: str | os.PathLike) -> dict[str, Any]:
    """用 ffprobe 读时长/分辨率/帧率/帧数。读不到就返回空字典，别让整条流程挂掉。"""
    import subprocess

    exe = FFPROBE if os.path.isfile(FFPROBE) else "ffprobe"
    try:
        r = subprocess.run(
            [exe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,r_frame_rate,nb_frames,duration",
             "-of", "json", str(path)],
            capture_output=True, timeout=30)
        data = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
        st = (data.get("streams") or [{}])[0]
        if not st:
            return {}
        num, _, den = str(st.get("r_frame_rate") or "0/1").partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 0.0
        frames = int(st.get("nb_frames") or 0)
        dur = float(st.get("duration") or 0) or (frames / fps if fps else 0)
        return {"width": int(st.get("width") or 0), "height": int(st.get("height") or 0),
                "fps": round(fps, 3), "frame_count": frames, "duration": round(dur, 2)}
    except Exception:  # noqa: BLE001
        return {}


def build_video_upscale_graph(*, video: str, engine: str = "recavsr", scale: float = 4.0,
                              resolution: int = 1080, fps: float = 24.0,
                              kv_offload: bool = True, color_fix: str = "none", frame_gen: int = 1,
                              seed: int = 42, batch_size: int = 1,
                              dit_size: str = "3b", audio: bool = True,
                              prefix: str = "vupscale/out") -> dict[str, Any]:
    """视频放大图。video 是 ComfyUI input 目录里的相对路径。"""
    engine = engine if engine in VIDEO_ENGINES else "recavsr"

    if engine == "recavsr":
        scale = max(1.0, min(4.0, float(scale or 4.0)))
        return {
            "1": {"class_type": "LoadVideo", "inputs": {"file": video},
                  "_meta": {"title": "源视频"}},
            "2": {"class_type": "ReCaVSRLoader",
                  "inputs": {"transformer": RECAVSR_TRANSFORMER},
                  "_meta": {"title": "ReCaVSR 模型"}},
            "3": {"class_type": "ReCaVSRUpscale",
                  "inputs": {"video": ["1", 0], "model": ["2", 0], "scale": float(scale),
                             "color_fix": color_fix if color_fix in ("none", "wavelet", "adain") else "none",
                             "seed": int(seed) & 0xFFFFFFFF, "decoder": "flashdecoder",
                             "kernels": "fast", "kv_offload": bool(kv_offload), "encoder": "auto"},
                  "_meta": {"title": f"ReCaVSR {scale:g}×"}},
            "4": {"class_type": "SaveVideo",
                  "inputs": {"video": ["3", 0], "filename_prefix": prefix,
                             "format": "mp4", "codec": "h264"},
                  "_meta": {"title": "保存视频"}},
        }

    if engine == "rtx":
        scale = max(1.0, min(4.0, float(scale or 2.0)))
        fi = int(frame_gen or 1)
        if fi < 2 or fi > 4:
            fi = 1                      # 只认 2×/3×/4×，其余当不补
        out_fps = float(fps or 24) * (fi if fi > 1 else 1)
        # 顺序很重要：先补帧（在源分辨率上算，便宜），再超分。
        # 反过来（先超分再补帧）帧数×分辨率一起炸，8 秒片能跑 25 分钟以上。
        g: dict[str, Any] = {
            "1": {"class_type": "VHS_LoadVideo",
                  "inputs": {"video": video, "force_rate": 0, "custom_width": 0, "custom_height": 0,
                             "frame_load_cap": 0, "skip_first_frames": 0, "select_every_nth": 1},
                  "_meta": {"title": "源视频（拆帧）"}},
        }
        last = "1"
        if fi > 1:
            g["5"] = {"class_type": "RTXVideoFrameGeneration",
                      "inputs": {"images": ["1", 0], "generation_type": "frame rate multiplier",
                                 "generation_type.multiplier": fi, "mode": "MEDIUM",
                                 "automatic_shot_change_detection": True, "shot_change": False,
                                 "image_encoding": "8-bit RGB"},
                      "_meta": {"title": f"补帧 {fi}×（源分辨率）"}}
            last = "5"
        g["2"] = {"class_type": "RTXVideoSuperResolution",
                  "inputs": {"images": [last, 0], "resize_type": "scale by multiplier",
                             "resize_type.scale": float(scale), "quality": "ULTRA",
                             "strength": 1.0, "image_encoding": "8-bit RGB"},
                  "_meta": {"title": f"RTX VSR {scale:g}×"}}
        g["3"] = {"class_type": "CreateVideo",
                  "inputs": {"images": ["2", 0], "audio": ["1", 2], "fps": out_fps},
                  "_meta": {"title": f"回封装 {out_fps:g}fps"}}
        g["4"] = {"class_type": "SaveVideo",
                  "inputs": {"video": ["3", 0], "filename_prefix": prefix,
                             "format": "mp4", "codec": "h264"},
                  "_meta": {"title": "保存视频"}}
        return g

    # SeedVR2：帧序列 → 回封装。分辨率是短边目标（1080 = 1080p）
    d = {
        "1": {"class_type": "VHS_LoadVideo",
              "inputs": {"video": video, "force_rate": 0, "custom_width": 0, "custom_height": 0,
                         "frame_load_cap": 0, "skip_first_frames": 0, "select_every_nth": 1},
              "_meta": {"title": "源视频（拆帧）"}},
        "2": {"class_type": "SeedVR2LoadDiTModel",
              "inputs": {"model": VIDEO_SEEDVR2_DIT.get(dit_size, VIDEO_SEEDVR2_DIT["3b"]), "device": "cuda:0",
                         "blocks_to_swap": 32, "swap_io_components": False,
                         "offload_device": "cpu", "cache_model": False, "attention_mode": "sdpa"},
              "_meta": {"title": "SeedVR2 DiT"}},
        "3": {"class_type": "SeedVR2LoadVAEModel",
              "inputs": {"model": VIDEO_SEEDVR2_VAE, "device": "cuda:0",
                         "encode_tiled": True, "encode_tile_size": 1024, "encode_tile_overlap": 128,
                         "decode_tiled": True, "decode_tile_size": 1024, "decode_tile_overlap": 128,
                         "tile_debug": "false", "offload_device": "cpu", "cache_model": False},
              "_meta": {"title": "SeedVR2 VAE"}},
        "4": {"class_type": "SeedVR2VideoUpscaler",
              "inputs": {"image": ["1", 0], "dit": ["2", 0], "vae": ["3", 0],
                         "seed": int(seed) & 0x7FFFFFFF,
                         "resolution": int(resolution) or 1080, "max_resolution": 4500,
                         "batch_size": max(1, int(batch_size)), "uniform_batch_size": False,
                         "color_correction": "lab", "temporal_overlap": 0, "prepend_frames": 0,
                         "input_noise_scale": 0.0, "latent_noise_scale": 0.0,
                         "offload_device": "cpu", "enable_debug": False},
              "_meta": {"title": f"SeedVR2 放大到 {resolution}p"}},
        "5": {"class_type": "CreateVideo",
              "inputs": {"images": ["4", 0], "fps": float(fps or 24.0)},
              "_meta": {"title": "回封装"}},
        "6": {"class_type": "SaveVideo",
              "inputs": {"video": ["5", 0], "filename_prefix": prefix,
                         "format": "mp4", "codec": "h264"},
              "_meta": {"title": "保存视频"}},
    }
    if audio:
        d["5"]["inputs"]["audio"] = ["1", 2]
    return d


def poster_from_video(path: str | os.PathLike, out: str | os.PathLike, at: float = 0.3) -> bool:
    """抽第一帧当封面（ffmpeg 静默执行，失败返回 False）。"""
    import subprocess

    exe = FFMPEG if os.path.isfile(FFMPEG) else "ffmpeg"
    try:
        r = subprocess.run([exe, "-v", "error", "-y", "-ss", str(at), "-i", str(path),
                            "-frames:v", "1", "-vf", "scale=640:-2", str(out)],
                           capture_output=True, timeout=60)
        return os.path.isfile(str(out)) and os.path.getsize(str(out)) > 0
    except Exception:  # noqa: BLE001
        return False


def submit(graph: dict[str, Any], client_id: str = "mj-api") -> str:
    r = http_post(COMFY + "/prompt", json={"prompt": graph, "client_id": client_id}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"ComfyUI 拒绝任务 {r.status_code}: {r.text[:500]}")
    data = r.json()
    if data.get("node_errors"):
        raise RuntimeError(f"节点参数有错: {json.dumps(data['node_errors'], ensure_ascii=False)[:800]}")
    return data["prompt_id"]


def history(prompt_id: str) -> dict[str, Any] | None:
    data = http_get(f"{COMFY}/history/{prompt_id}", timeout=30).json()
    return data.get(prompt_id)


def images_of(record: dict[str, Any], count: int) -> list[dict[str, Any]]:
    """407 = 二采最终，437 = 单采草稿；各取前 count 张。"""
    outs = record.get("outputs", {}) or {}
    result: list[dict[str, Any]] = []
    idx = 1
    for role, nid in (("final", NODES["save_final"]), ("draft", NODES["save_draft"])):
        node = outs.get(nid) or {}
        for im in (node.get("images") or [])[:count]:
            if im.get("type") not in (None, "output"):
                continue
            result.append({"index": idx, "role": role,
                           "filename": im["filename"],
                           "subfolder": im.get("subfolder", ""),
                           "type": im.get("type", "output")})
            idx += 1
    return result

# ---------------------------------------------------------------- H3 Image 编辑模式
H3_UNET_FULL = "p-h3-image_int8_convrot.safetensors"   # int8：质感更干净，约 +6s
H3_UNET_LITE = "p-h3-image_w4a8.safetensors"           # w4a8：省显存，快一点


# 当前档位：w4a8（省显存、够快）。想换 int8 把这里改成 H3_UNET_FULL。
H3_ACTIVE = H3_UNET_LITE


def h3_unet() -> str:
    """返回当前档位；文件不在就轮到另一个。"""
    try:
        names = {str(n) for n in _known_unets()}
    except Exception:  # noqa: BLE001
        return H3_ACTIVE
    other = H3_UNET_LITE if H3_ACTIVE == H3_UNET_FULL else H3_UNET_FULL
    return H3_ACTIVE if H3_ACTIVE in names else (other if other in names else H3_ACTIVE)


H3_UNET = H3_UNET_LITE
H3_CLIP = "p-h3-image_text_encoder_w4a8.safetensors"
H3_VAE = "p-h3-image_vae_int8_convrot.safetensors"


def build_h3_edit(*, prompt: str, image: str, prefix: str, seed: int | None = None,
                  steps: int = 12, sampler: str = "er_sde", quality: str = "2K") -> dict[str, Any]:
    """H3 Image 编辑模式：image 作 <Picture 1>，只重绘不重排构图。"""
    lib = json.dumps({"version": 1, "images": [{"filename": image}]}, ensure_ascii=False)
    body = prompt.strip()
    keep = ("保持 <Picture 1> 的构图、取景范围与人物姿势不变，重绘成真人摄影；"
            "脸部按真人重画：真实亚洲女性面部结构，眼型自然（有眼白、瞳孔、上眼睑厚度）、"
            "鼻梁与鼻翼清晰、嘴唇有唇纹、下颌线明确，不要动漫大眼、不要娃娃脸、不要平面无鼻梁；"
            "体型按真人重建：自然胸型、真实腰臀比例与肌肉线条，不要动漫比例；"
            "材质要有真实摄影的质感：织物可见织纹与纤维走向，皮革可见皮纹与压痕，"
            "皮肤干燥哑光，不要水珠、汗珠、油光、斑点或亮粉；"
            "整体哑光、不塑料反光：")
    if body.startswith("Aspect ratio:"):
        text = body
    else:
        text = "Aspect ratio: 自动\nRequest: " + (keep + body if "<Picture 1>" not in body else body)
    return {
        "1": {"class_type": "H3ImageLoader", "inputs": {
            "unet_name": h3_unet(), "weight_dtype": "default",
            "clip_name": H3_CLIP, "vae_name": H3_VAE,
            "upsampler_clip_name": "none", "lora_name": "none",
            "lora_strength": 1.0, "extra_loras": {},
        }},
        "2": {"class_type": "H3ImageLibrary", "inputs": {"image_state": lib}},
        "3": {"class_type": "H3ImageGenerate", "inputs": {
            "bundle": ["1", 0], "prompt": text,
            "aspect_ratio": "自动", "quality": quality,
            "custom_width": 832, "custom_height": 1216,
            "steps": int(steps), "sampler_name": sampler,
            "seed": int(seed if seed is not None else _new_seed() % (2**31)),
            "use_prompt_upsampler": False, "image_library": ["2", 0],
        }},
        "4": {"class_type": "SaveImage", "inputs": {"images": ["3", 0], "filename_prefix": prefix}},
    }

# ---------------------------------------------------------------- H3 二采（Krea2 精修）
KREA_UNET = "krea-2-turbo.safetensors"
KREA_CLIP = "qwen3vl_4b_fp8_scaled.safetensors"
KREA_VAE = "qwen_image_vae.safetensors"
KREA_LORAS = (
    ("Krea2-电影感\\KR2-电影胶片2-TJFilmStyleKrea2_V2.safetensors", 0.9),
    ("Krea2-电影感\\krea2-Cc-MJ-影视柔光.safetensors", 0.55),
    ("Krea2-电影感\\krea2-Cc-MJ-风格滤镜.safetensors", 0.5),
)


def build_h3_refine(*, image: str, prompt: str, prefix: str, seed: int | None = None,
                    denoise: float = 0.12, steps: int = 20,
                    negative: str = "塑料感, 动漫, 插画, 噪点, 亮片, 模糊, lowres, 水珠, 汗珠, 湿身, 颗粒, 斑点, 亮粉"
                    ) -> dict[str, Any]:
    """把 H3 的结果丢进 Krea2 做一遍低幅度二采，补胶片质感和真实皮肤。"""
    graph: dict[str, Any] = {
        "269": {"class_type": "UNETLoader", "inputs": {"unet_name": KREA_UNET, "weight_dtype": "default"}},
        "270": {"class_type": "CLIPLoader", "inputs": {"clip_name": KREA_CLIP, "type": "krea2", "device": "default"}},
        "271": {"class_type": "VAELoader", "inputs": {"vae_name": KREA_VAE}},
        "300": {"class_type": "LoadImage", "inputs": {"image": image}},
        "301": {"class_type": "VAEEncode", "inputs": {"pixels": ["300", 0], "vae": ["271", 0]}},
        "302": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["270", 0]}},
        "303": {"class_type": "CLIPTextEncode", "inputs": {"text": negative, "clip": ["270", 0]}},
        "305": {"class_type": "VAEDecode", "inputs": {"samples": ["304", 0], "vae": ["271", 0]}},
        "306": {"class_type": "SaveImage", "inputs": {"images": ["305", 0], "filename_prefix": prefix}},
    }
    prev: list[Any] = ["269", 0]
    last = "269"
    for idx, (name, strength) in enumerate(KREA_LORAS, start=290):
        nid = str(idx)
        graph[nid] = {"class_type": "LoraLoaderModelOnly",
                      "inputs": {"model": prev, "lora_name": name, "strength_model": strength}}
        prev = [nid, 0]
        last = nid
    graph["304"] = {"class_type": "KSampler", "inputs": {
        "model": [last, 0], "positive": ["302", 0], "negative": ["303", 0], "latent_image": ["301", 0],
        "seed": int(seed if seed is not None else _new_seed() % (2**31)),
        "steps": int(steps), "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple",
        "denoise": float(denoise)}}
    return graph

# ---------------------------------------------------------------- H3 · 6 步（核心节点）
H3_SIGMAS_6 = ("1.0, 0.9675236940383911, 0.8875485062599182, 0.75, "
               "0.5327739119529724, 0.23200887441635132, 0.0")
H3_CORE_CLIP = "qwen3vl_32b_minimax_h3_ultra_uncensored_heretic_int8_convrot.safetensors"
H3_CORE_VAE = "minimax_h3_image_vae_fp16.safetensors"


def h3_target_size(w: int, h: int, megapixels: float = 4.0, multiple: int = 32) -> tuple[int, int]:
    """按总像素折算宽高（对齐到 32），和用户工作流的 ResizeImage 一个意思。"""
    target = megapixels * 1_000_000
    scale = (target / max(1, w * h)) ** 0.5
    nw, nh = int(round(w * scale)), int(round(h * scale))
    return max(multiple, nw // multiple * multiple), max(multiple, nh // multiple * multiple)


def build_h3_sigma(*, prompt: str, image: str, prefix: str, seed: int | None = None,
                   width: int = 1632, height: int = 2400) -> dict[str, Any]:
    """H3 六步工作流（核心节点 + 手动 sigma），不走插件。"""
    return {
        "29": {"class_type": "UNETLoader",
               "inputs": {"unet_name": h3_unet(), "weight_dtype": "default"}},
        "30": {"class_type": "CLIPLoader",
               "inputs": {"clip_name": H3_CORE_CLIP, "type": "minimax", "device": "default"}},
        "31": {"class_type": "VAELoader", "inputs": {"vae_name": H3_CORE_VAE}},
        "45": {"class_type": "LoadImage", "inputs": {"image": image}},
        "32": {"class_type": "MiniMaxH3ImageConditioning", "inputs": {
            "clip": ["30", 0], "vae": ["31", 0], "prompt": prompt,
            "width": int(width), "height": int(height), "images": {"image_1": ["45", 0]}}},
        "63": {"class_type": "BasicGuider",
               "inputs": {"model": ["29", 0], "conditioning": ["32", 0]}},
        "64": {"class_type": "RandomNoise",
               "inputs": {"noise_seed": int(seed if seed is not None else _new_seed() % (2**31))}},
        "65": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "66": {"class_type": "ManualSigmas", "inputs": {"sigmas": H3_SIGMAS_6}},
        "38": {"class_type": "SamplerCustomAdvanced", "inputs": {
            "noise": ["64", 0], "guider": ["63", 0], "sampler": ["65", 0],
            "sigmas": ["66", 0], "latent_image": ["32", 1]}},
        "42": {"class_type": "VAEDecode", "inputs": {"samples": ["38", 0], "vae": ["31", 0]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["42", 0], "filename_prefix": prefix}},
    }


# ---------------------------------------------------------------- SeedVR2 超分
SEEDVR2_UNET = "seedvr2_7b_int8_convrot.safetensors"
SEEDVR2_VAE = "seedvr2_ema_vae_fp16.safetensors"


def build_seedvr2(image: str, scale: float = 2.0, *, prefix: str = "",
                  seed: int = 666) -> dict:
    """SeedVR2 放大：ResizeImageMaskNode → Preprocess → EncodeTiled → KSampler(1步)
    → DecodeTiled → PostProcessing。跟电脑上的工作流一致。"""
    prefix = prefix or ("mj_api/" + time.strftime("%Y%m%d-%H%M%S") + "_seedvr")
    return {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": SEEDVR2_UNET, "weight_dtype": "default"},
              "_meta": {"title": "SeedVR2 UNET"}},
        "2": {"class_type": "VAELoader",
              "inputs": {"vae_name": SEEDVR2_VAE},
              "_meta": {"title": "SeedVR2 VAE"}},
        "3": {"class_type": "LoadImage",
              "inputs": {"image": image},
              "_meta": {"title": "原图"}},
        "4": {"class_type": "ResizeImageMaskNode",
              "inputs": {"input": ["3", 0], "resize_type": "scale by multiplier",
                         "resize_type.multiplier": float(scale), "scale_method": "lanczos"},
              "_meta": {"title": f"预放大 {scale}×"}},
        "5": {"class_type": "SeedVR2Preprocess",
              "inputs": {"resized_images": ["4", 0]},
              "_meta": {"title": "SeedVR2 预处理"}},
        "6": {"class_type": "VAEEncodeTiled",
              "inputs": {"pixels": ["5", 0], "vae": ["2", 0], "tile_size": 512,
                         "overlap": 128, "temporal_size": 4096, "temporal_overlap": 8},
              "_meta": {"title": "分块编码"}},
        "7": {"class_type": "SeedVR2Conditioning",
              "inputs": {"model": ["1", 0], "vae_conditioning": ["6", 0]},
              "_meta": {"title": "SeedVR2 条件"}},
        "8": {"class_type": "KSampler",
              "inputs": {"model": ["1", 0], "positive": ["7", 0], "negative": ["7", 1],
                         "latent_image": ["6", 0], "seed": int(seed or 0), "steps": 1,
                         "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple",
                         "denoise": 1.0},
              "_meta": {"title": "1 步细化"}},
        "9": {"class_type": "VAEDecodeTiled",
              "inputs": {"samples": ["8", 0], "vae": ["2", 0], "tile_size": 512,
                         "overlap": 128, "temporal_size": 4096, "temporal_overlap": 8},
              "_meta": {"title": "分块解码"}},
        "10": {"class_type": "SeedVR2PostProcessing",
               "inputs": {"images": ["9", 0], "original_resized_images": ["4", 0],
                          "color_correction_method": "none"},
               "_meta": {"title": "后处理"}},
        "11": {"class_type": "SaveImage",
               "inputs": {"images": ["10", 0], "filename_prefix": prefix + "_vr2"},
               "_meta": {"title": "保存"}},
    }


def images_all(rec: dict) -> list[dict]:
    """把 history 里所有保存出来的图摊平（不区分角色），给 SeedVR2 这类专用图用。"""
    out = []
    for _nid, node in (rec.get("outputs") or {}).items():
        for im in (node.get("images") or []):
            out.append(im)
    return out
