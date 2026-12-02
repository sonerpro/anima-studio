# -*- coding: utf-8 -*-
"""Anima 四组随机 —— 把 ComfyUI 工作流当函数调的那一小层。"""
from __future__ import annotations

import copy
import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any

import httpx

COMFY = os.environ.get("ANIMA_COMFY", "http://127.0.0.1:8188")
HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATH = os.path.join(HERE, "api_template.json")

# 4 条分支各自的节点 id（来自 make_template.py 对历史记录的核对）
BRANCHES = [
    {"seed": 20, "wild_a": 24, "wild_b": 60, "switch": 64, "concat": 28,
     "llm": 32, "encode": 36, "ksampler": 44, "decode": 48, "save": 52, "show": 56},
    {"seed": 21, "wild_a": 25, "wild_b": 61, "switch": 65, "concat": 29,
     "llm": 33, "encode": 37, "ksampler": 45, "decode": 49, "save": 53, "show": 57},
    {"seed": 22, "wild_a": 26, "wild_b": 62, "switch": 66, "concat": 30,
     "llm": 34, "encode": 38, "ksampler": 46, "decode": 50, "save": 54, "show": 58},
    {"seed": 23, "wild_a": 27, "wild_b": 63, "switch": 67, "concat": 31,
     "llm": 35, "encode": 39, "ksampler": 47, "decode": 51, "save": 55, "show": 59},
]
SHARED = {"unet": 10, "lora": 11, "clip": 12, "vae": 13, "negative": 14,
          "theme": 16, "adult": 18, "latent": 40, "resolution": 41}

# 常用画幅（与 AnimaResolutionSelector 里的标签一字不差）
RESOLUTIONS = {
    "832x1216": {"label": "832x1216 (13:19) (竖屏)", "width": 832, "height": 1216, "name": "竖屏 2:3"},
    "896x1152": {"label": "896x1152 (7:9) (竖屏)", "width": 896, "height": 1152, "name": "竖屏 7:9"},
    "896x1344": {"label": "896x1344 (2:3) (竖屏)", "width": 896, "height": 1344, "name": "竖屏 2:3 大"},
    "1024x1024": {"label": "1024x1024 (1:1) (方形)", "width": 1024, "height": 1024, "name": "方形"},
    "1216x832": {"label": "1216x832 (19:13) (横屏)", "width": 1216, "height": 832, "name": "横屏 3:2"},
    "1344x896": {"label": "1344x896 (3:2) (横屏)", "width": 1344, "height": 896, "name": "横屏 3:2 大"},
}
DEFAULT_RESOLUTION = "832x1216"
# Anima 底模（下拉里显示这些）
ANIMA_MODELS = {
    "anima-aesthetic-v1.1.safetensors": {
        "label": "Anima Aesthetic v1.1",
        "desc": "默认：偏写真、皮肤与布料质感稳",
    },
    "anima-base-v1.0.safetensors": {
        "label": "Anima Base v1.0",
        "desc": "原版底模：更中性，风格靠 LoRA 拉",
    },
    "NovaAnimeAMV70.safetensors": {
        "label": "Nova Anime AM v7 · 2.9B",
        "desc": "社区新版：提示词与上下文处理更好，动漫味更足",
    },
    "Anima\\anima29B_v10_bf16.safetensors": {
        "label": "Anima 29B v10 · 2.92B",
        "desc": "40 块的大号底模：构图与细节更强，走慢档 28 步",
    },
    "Anima\\miaomiaoHarem_anima12.safetensors": {
        "label": "miaomiaoHarem anima12 · 2.09B",
        "desc": "二次元向合并版：亮、油润、特写强，走快档 16 步",
    },
}
DEFAULT_ANIMA_MODEL = "anima-aesthetic-v1.1.safetensors"

# 每个底模自带一套采样参数：选中哪个模型就用哪套，不用手动切。
# 依据 2026-11-22 本机 A/B：2.09B 用 16 步 / cfg2 / er_sde / beta 比 28 步快 43%
# 且锐度不降；2.92B（Nova / 29B）在低 cfg 短步下会欠采样发糊，必须 28 步 / cfg4 / euler。
_FAST_SAMPLING = dict(steps=16, cfg=2.0, sampler_name="er_sde", scheduler="beta")
_SLOW_SAMPLING = dict(steps=28, cfg=4.0, sampler_name="euler", scheduler="simple")
MODEL_SAMPLING: dict[str, dict[str, Any]] = {
    "anima-aesthetic-v1.1.safetensors": _FAST_SAMPLING,
    "anima-base-v1.0.safetensors": _FAST_SAMPLING,
    "Anima\\miaomiaoHarem_anima12.safetensors": _FAST_SAMPLING,
    "NovaAnimeAMV70.safetensors": _SLOW_SAMPLING,
    "Anima\\anima29B_v10_bf16.safetensors": _SLOW_SAMPLING,
}
DEFAULT_SAMPLING = _SLOW_SAMPLING

# ---------------------------------------------------------------- Blender 3D 风格开关
# Civitai 3028260「Moss/Anima-Stylr-Blender3D渲染(nai5其八）」的 Anima 版。
# 触发词 @blender；辅助词是作者给的三段，单独用建议全填，叠别的 LoRA 时只填触发词。
# 它的卖点就是油润/抛光的 3D 质感，而模板常备的负面词里正好有一串「油皮 / 塑料感」，
# 两个方向对打会把风格洗成半截 —— 所以开关一开，负面词那边的对打项也要摘掉。
BLENDER_LORA = os.environ.get(
    "ANIMA_BLENDER_LORA",
    r"anima\Anima-画风-Blender3D渲染(nai5其八）V2.0.safetensors")
BLENDER_SLOT = 3          # 5 槽里塞第 3 个（1=turbo、2=masterpiece，都不动）
BLENDER_STRENGTH = float(os.environ.get("ANIMA_BLENDER_STRENGTH", "0.8"))
# 作者给的三句辅助词里「wet oily skin look」实测会把连衣裙换成敞开外套 + 湿亮身体，
# 去掉它之后 3D 渲染的体积感/高光还在、服装也能保住（2026-11-20 同 seed 横评）。
BLENDER_TEXT = ("@blender, dreamy smooth polished body rendering, "
                "anime style with realistic skin reflection")
BLENDER_NEG_OFF = (
    "wet skin", "oily skin", "sweaty skin", "water droplets", "water stains",
    "glossy skin", "plastic sheen", "specular streaks", "shiny forehead", "damp hair",
)

# ---------------------------------------------------------------- Anima 官方硬规则
# 来源：sceneworks prompt guide + ComfyUI-AnimaTool Prompt Guide
#  - 顺序：质量/安全 → 人数 → 角色 → 作品 → @画师 → 外观 → 标签 → 环境
#  - 画师必须带 @，不带"几乎无效"
#  - 必须显式写 safe / sensitive / nsfw / explicit 之一
SAFETY_PREFIX = "masterpiece, best quality, score_7, {safety}"
ARTIST_SYS = (
    "\n7) 画师名必须带 @ 前缀（例如 @wlop、@ciloranko）：输入里的画师若没带 @，输出时补上；"
    "画师名本身一个字都不许改。"
)
# gender -> 用哪张抽签表（文件在 Impact 的 custom_wildcards 里）
# 注意：pgM_base.txt 是 ComfyUI 那几条老工作流在用的混合表，别改它；
# App 自己用 pgF_base（纯女）/ pgMale_base（纯男）/ pgB_base（混合）。
BASE_WILDCARDS = {"female": "pgF_base", "male": "pgMale_base", "auto": "pgB_base"}


def _has_quality_prefix(text: str) -> bool:
    head = str(text or "").lower()[:60]
    return "masterpiece" in head or "best quality" in head


def _has_safety_tag(text: str) -> bool:
    low = f",{str(text or '').lower()},"
    return any(t in low for t in (",safe,", ",nsfw,", ",sensitive,", ",explicit,"))


def _with_safety_prefix(theme: str, adult: bool) -> str:
    """官方正面前缀补在主题最前面。

    2026-11-22 用户意见：成人开关（adult）已经决定抽 A 套还是 B 套词，
    成人模式下不再额外强写 nsfw（会把成人向权重抬高一档，极端 pose 容易崩图）；
    全年龄模式保留 safe，用来压住抽签里漏出来的成人词。
    """
    if _has_quality_prefix(theme):
        if adult or _has_safety_tag(theme):
            return theme
        return f"{theme}, safe"
    prefix = "masterpiece, best quality, score_7"
    if not adult:
        prefix += ", safe"
    return f"{prefix}, {theme}"


def _pick_base_wildcard(graph: dict[str, Any], gender: str) -> None:
    """把各分支的 __pgM_base__ / __pgF_base__ / __pgB_base__ 换成对应性别的抽签表。

    2026-11-22：pgM_base 原来是 55 女 + 30 男的混合表，普通模式四支都用它，
    实测 17.5% 的分支会抽到 1boy / mature male，和主题里强插的 1girl 打架。
    现在 female -> pgF_base（纯女 55），male -> pgM_base（纯男 30），auto -> pgB_base（原混合表）。
    """
    want = BASE_WILDCARDS.get((gender or "").strip().lower(), "pgF_base")
    for node in graph.values():
        if node.get("class_type") != "ImpactWildcardProcessor":
            continue
        text = str(node.get("inputs", {}).get("wildcard_text") or "")
        if not text:
            continue
        for old in ("pgM_base", "pgF_base", "pgB_base"):
            text = text.replace(f"__{old}__", f"__{want}__")
        node["inputs"]["wildcard_text"] = text


# 2026-11-22：服装换成 V6 衣橱的整套（2403 套），场景只取「地点」——
# V6 的 scene 是镜头配方（姿势/光/视角一起锁），不是场地，不能拿来当背景抽。
WARDROBE_SWAP = {
    "pg_clothing": "aw_clothing",
    "pgA_clothing": "aw_clothing",
    "pg_environment": "aw_place",
    "pgA_environment": "aw_place",
}


# ---------------------------------------------------------------- 服装抽签（字段级）
# 2026-11-22：服装不再交给 ComfyUI 的 wildcard 整行抽，改成 App 自己抽，
# 这样主题里写了「白色丝袜」时，可以只把套装里的袜子换掉，而不是两件并存。
LEG_KEYS = ("socks", "stocking", "thighhigh", "pantyhose", "tights", "legwear", "kneehigh")
_OUTFITS: list[str] | None = None


def _outfits() -> list[str]:
    global _OUTFITS
    if _OUTFITS is None:
        path = os.path.join(HERE, "data", "aw_clothing.txt")
        try:
            with open(path, encoding="utf-8") as f:
                _OUTFITS = [ln.strip() for ln in f if ln.strip()]
        except Exception:  # noqa: BLE001
            _OUTFITS = []
    return _OUTFITS


def _legwear_terms(text: str) -> list[str]:
    """主题里点名的腿部单品（white stockings / black thighhighs …）。"""
    out = []
    for part in str(text or "").split(","):
        t = part.strip()
        if t and any(k in t.lower() for k in LEG_KEYS):
            out.append(t)
    return out


def pick_outfit(theme: str) -> str:
    """随机抽一套服装；主题点名了腿部单品，就把套装里的袜子/丝袜换成主题的。"""
    lines = _outfits()
    if not lines:
        return ""
    line = random.choice(lines)
    if not _legwear_terms(theme):
        return line
    tags = [x.strip() for x in line.split(",") if x.strip()]
    kept = [x for x in tags if not any(k in x.lower() for k in LEG_KEYS)]
    return ", ".join(kept)


def _pick_wardrobe(graph: dict[str, Any], *, random_clothing: bool = True,
                   random_scene: bool = True) -> None:
    """服装/地点换成衣橱库；关掉哪个就把那一段从抽签里摘掉（交给主题决定）。"""
    for node in graph.values():
        if node.get("class_type") != "ImpactWildcardProcessor":
            continue
        text = str(node.get("inputs", {}).get("wildcard_text") or "")
        if not text:
            continue
        for old, new in WARDROBE_SWAP.items():
            text = text.replace(f"__{old}__", f"__{new}__")
        keep = []
        for part in (x.strip() for x in text.split(",")):
            if not part:
                continue
            if part == "__aw_clothing__" and not random_clothing:
                continue
            if part == "__aw_place__" and not random_scene:
                continue
            keep.append(part)
        node["inputs"]["wildcard_text"] = ", ".join(keep)


def translate_theme_local(theme: str, port: int = 8090, timeout: float = 90.0) -> str:
    """把中文主题翻成 danbooru 标签串（quick 模式用）。失败返回空串，调用方保留原文。"""
    sys_prompt = (
        "你是 danbooru 标签翻译器。把中文主题翻成 3~8 个英文 booru 标签：小写、"
        "用空格不用下划线、逗号分隔、按重要性排序。只输出标签串，不要解释、不要引号。"
    )
    r = httpx.post(
        f"http://127.0.0.1:{int(port)}/v1/chat/completions",
        json={"messages": [{"role": "system", "content": sys_prompt},
                           {"role": "user", "content": str(theme)}],
              "max_tokens": 200, "temperature": 0.2},
        timeout=timeout,
    )
    r.raise_for_status()
    text = str(r.json()["choices"][0]["message"]["content"] or "").strip()
    text = text.strip('"').strip()
    if not text or len(text) >= 300:
        return ""
    # 本地 4B 常把同一个意思吐两遍（brownthighhighs / white hair twin tails），去重
    seen: set[str] = set()
    kept: list[str] = []
    covered: set[str] = set()
    for part in text.split(","):
        p = part.strip()
        if not p:
            continue
        words = set(p.lower().replace("_", " ").split())
        if not words:
            continue
        key = " ".join(sorted(words))
        if key in seen:
            continue
        # 整段只是前面几段词的拼接（模型爱这么补一句），丢掉
        if words <= covered:
            continue
        seen.add(key)
        covered |= words
        kept.append(p)
    return ", ".join(kept)


def _loras_root() -> str | None:
    """从 config.json 的 output_dir（…\\ComfyUI\\output）反推 models\\loras。"""
    try:
        with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
            out = str(json.load(f).get("output_dir") or "")
    except Exception:  # noqa: BLE001
        return None
    if not out:
        return None
    return os.path.join(os.path.dirname(os.path.normpath(out)), "models", "loras")


def _strip_neg(text: str) -> str:
    """把和 Blender LoRA 对打的油皮/塑料词从负面里摘掉，其余字原样保留。"""
    parts = [p.strip() for p in str(text).split(",")]
    non_empty = [p for p in parts if p]
    kept = [p for p in non_empty if p.lower() not in BLENDER_NEG_OFF]
    if len(kept) == len(non_empty):
        return text
    return ", ".join(kept)


def _apply_blender(graph: dict[str, Any], count: int) -> None:
    """开风格：占一个 LoRA 槽 + 摘掉对打的负面词 + 给每支正向提示词接上触发词。"""
    root = _loras_root()
    want = os.path.join(root, BLENDER_LORA) if root else None
    if want and not os.path.isfile(want):
        raise RuntimeError(
            f"Blender 3D 风格的 LoRA 还没放进来：{BLENDER_LORA}（应该在 {want}）。"
            "放好后刷新页面重开即可。")

    lora = graph.get(str(SHARED["lora"]))
    if lora is not None:
        lora["inputs"][f"lora_{BLENDER_SLOT}_名称"] = BLENDER_LORA
        lora["inputs"][f"权重_{BLENDER_SLOT}_强度"] = BLENDER_STRENGTH

    neg = graph.get(str(SHARED["negative"]))
    if neg is not None:
        neg["inputs"]["text"] = _strip_neg(neg["inputs"].get("text") or "")

    # 触发词要落在 DeepSeek 改词之后，所以给每支编码器前面插一个拼接节点（68–71 空着）
    for i, br in enumerate(BRANCHES[:count]):
        enc = graph.get(str(br["encode"]))
        if not enc:
            continue
        src = enc.get("inputs", {}).get("text")
        if not (isinstance(src, list) and len(src) == 2):
            continue
        cid = str(68 + i)
        graph[cid] = {
            "class_type": "StringConcatenate",
            "inputs": {"string_a": src, "string_b": BLENDER_TEXT, "delimiter": ", "},
            "_meta": {"title": f"分支{i + 1} · Blender 触发词（开关）"},
        }
        enc["inputs"]["text"] = [cid, 0]
        show = graph.get(str(br["show"]))
        if show is not None and show.get("inputs", {}).get("text") == src:
            show["inputs"]["text"] = [cid, 0]

# 性别锁定：主题追加标签 + 负面词 + 给 DeepSeek 编辑器追加一条硬规则
GENDER_TERMS = {
    "female": {
        "theme": ", 1girl, solo, female",
        "neg": (", male face, masculine face, manly face, beard, mustache, stubble, adam's apple, "
                "male body, muscular male, broad shoulders, multiple boys, 2boys, boys, man, men"),
        "sys": "\n6) 性别锁定女性：输出标签串必须以 1girl, solo, female 开头（这三个必须是前三个标签，"
               "一个都不能省），随后才跟抽取到的标签；禁止出现 1boy / 2boys / male / male focus / manly face / multiple boys / man / men（抽到也删掉）；"
               "下颌线要柔和，眉眼女性化。",
    },
    "male": {
        "theme": ", 1boy, solo, male",
        "neg": (", 1girl, female, feminine face, soft jawline, makeup, lipstick, blush, "
                "long eyelashes, breasts, cleavage, multiple girls, 2girls, girls, woman, women"),
        "sys": "\n6) 性别锁定男性：输出标签串必须以 1boy, solo, male focus 开头（这三个必须是前三个标签，"
               "一个都不能省）；禁止出现 1girl / 2girls / female / breasts / cleavage / feminine face / multiple girls / woman（抽到也删掉）；"
               "下颌线要有棱角，眉眼男性化。",
    },
}


_TEMPLATE: dict[str, Any] | None = None


def load_template() -> dict[str, Any]:
    global _TEMPLATE
    if _TEMPLATE is None:
        with open(TEMPLATE_PATH, encoding="utf-8") as f:
            _TEMPLATE = json.load(f)
    return _TEMPLATE


def new_seed() -> int:
    return random.SystemRandom().randrange(0, 2**63 - 1)


def build_graph(*, theme: str, adult: bool, count: int = 4, gender: str = "female",
                resolution: str = DEFAULT_RESOLUTION,
                seeds: list[int] | None = None,
                model: str | None = None,
                rewrite: str = "deepseek",
                blender: bool = False,
                prefix: str | None = None,
                random_clothing: bool = True,
                random_scene: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """返回 (可直接 POST /prompt 的图, 每条分支的 seed 信息)。"""
    count = max(1, min(4, int(count)))
    graph = copy.deepcopy(load_template())
    res = RESOLUTIONS.get(resolution) or RESOLUTIONS[DEFAULT_RESOLUTION]

    # 按性别换抽签表（别让女性主题抽到 1boy），并补上官方正面前缀（质量 + 安全标签）
    _pick_base_wildcard(graph, gender)
    # 服装改由 App 自己抽（要能按字段覆盖主题点名的单品），所以这里只保留地点
    _pick_wardrobe(graph, random_clothing=False, random_scene=random_scene)
    theme = _with_safety_prefix(theme, adult)

    terms = GENDER_TERMS.get((gender or "").strip().lower())
    if terms:
        theme = theme.rstrip(", ") + terms["theme"]
    graph[str(SHARED["theme"])]["inputs"]["value"] = theme
    if terms:
        neg_node = graph.get(str(SHARED["negative"]))
        if neg_node:
            neg_node["inputs"]["text"] = str(neg_node["inputs"].get("text") or "") + terms["neg"]
    # 画师必须带 @（Anima 硬规则），对四支的 DeepSeek 都追加一条
    for node in graph.values():
        if node.get("class_type") == "DeepSeekChat" and isinstance(node.get("inputs"), dict):
            node["inputs"]["system"] = str(node.get("inputs").get("system") or "") + ARTIST_SYS
            if terms:
                node["inputs"]["system"] = str(node["inputs"]["system"]) + terms["sys"]
    if model:
        graph[str(SHARED["unet"])]["inputs"]["unet_name"] = model

    # 采样参数跟着底模走（选哪个模型就用它那套，防止 29B 被快档参数洗糊）
    sampling = MODEL_SAMPLING.get(model or DEFAULT_ANIMA_MODEL, DEFAULT_SAMPLING)
    for node in graph.values():
        if node.get("class_type") == "KSampler":
            node["inputs"].update(sampling)

    # 改词线路：deepseek（原流程）/ quick（跳过 LLM，脚本补画质与景别）/ skip（纯本地标签）
    mode = (rewrite or "deepseek").strip().lower()
    if mode in ("quick", "skip"):
        shot = random.choice(["full body", "cowboy shot", "upper body"])
        extra = ""
        if mode == "quick":
            # 质量词已经由 SAFETY_PREFIX 补在最前，这里只补景别与补充画质，避免重复三遍
            extra = (f", {shot}, looking at viewer, very aesthetic, "
                     "absurdres, highres, newest")
        theme_node = graph.get(str(SHARED["theme"]))
        if theme_node is not None:
            theme_node["inputs"]["value"] = str(theme_node["inputs"].get("value") or "") + extra

        # 四支都要绕开 DeepSeekChat：凡是引用 32–35 的输入（每支的编码器 36–39 +
        # 最终提示词 56–59）一律改指到各自那支的「主题+抽签」拼接节点（28–31），
        # 然后把四个 DeepSeek 节点整个摘掉。只改一支的话另外三支照样联网等几十秒。
        llm_to_concat = {str(br["llm"]): str(br["concat"]) for br in BRANCHES}
        for node in graph.values():
            for key, val in list(node.get("inputs", {}).items()):
                if isinstance(val, list) and val and str(val[0]) in llm_to_concat:
                    node["inputs"][key] = [llm_to_concat[str(val[0])], 0]
        for llm_id in llm_to_concat:
            graph.pop(llm_id, None)
        # quick/skip 直接拼主题+抽签，分隔符得是逗号；原来的中文标签会直接进 CLIP
        for i in range(count):
            c = graph.get(str(BRANCHES[i]["concat"]))
            if c is not None:
                c["inputs"]["delimiter"] = ", "

    graph[str(SHARED["adult"])]["inputs"]["value"] = bool(adult)
    graph[str(SHARED["resolution"])]["inputs"].update({
        "使用自定义分辨率": False,
        "分辨率": res["label"],
        "自定义宽度": res["width"],
        "自定义高度": res["height"],
    })

    stamp = time.strftime("%Y%m%d-%H%M%S")
    prefix = prefix or f"anima_api/{stamp}"
    info: list[dict[str, Any]] = []

    # 裁掉不用的分支
    drop: set[str] = set()
    for i, br in enumerate(BRANCHES):
        if i >= count:
            drop |= {str(v) for k, v in br.items() if k != "seed"} | {str(br["seed"])}
    if drop:
        for nid in drop:
            graph.pop(nid, None)
        for node in graph.values():
            for key, val in list(node.get("inputs", {}).items()):
                if isinstance(val, list) and len(val) == 2 and str(val[0]) in drop:
                    del node["inputs"][key]

    if blender:
        _apply_blender(graph, count)

    if random_clothing:
        # 每支单独抽一套衣服（四张不能穿同一套），主题点名的腿部单品会盖掉套装里的
        for i, br in enumerate(BRANCHES[:count]):
            outfit = pick_outfit(theme)
            if not outfit:
                continue
            cid, did = str(80 + i), str(84 + i)
            graph[cid] = {"class_type": "PrimitiveStringMultiline",
                          "inputs": {"value": outfit},
                          "_meta": {"title": f"分支{i + 1} · 服装（衣橱抽）"}}
            graph[did] = {"class_type": "StringConcatenate",
                          "inputs": {"string_a": [str(br["concat"]), 0],
                                     "string_b": [cid, 0], "delimiter": ", "}}
            enc = graph.get(str(br["encode"]))
            if enc is not None:
                enc["inputs"]["text"] = [did, 0]
            show = graph.get(str(br["show"]))
            if show is not None:
                show["inputs"]["text"] = [did, 0]

    for i, br in enumerate(BRANCHES[:count]):
        s = int(seeds[i]) if seeds and i < len(seeds) else new_seed()
        graph[str(br["seed"])]["inputs"]["seed"] = s
        for k in ("wild_a", "wild_b"):
            graph[str(br[k])]["inputs"]["mode"] = "populate"
            graph[str(br[k])]["inputs"]["populated_text"] = ""
        graph[str(br["ksampler"])]["inputs"]["seed"] = new_seed()
        graph[str(br["save"])]["inputs"]["filename_prefix"] = f"{prefix}_g{i + 1}"
        info.append({"index": i + 1, "wildcard_seed": s,
                     "ksampler_seed": graph[str(br["ksampler"])]["inputs"]["seed"]})

    # Text Input Switch 的语义：boolean=True -> text_a（B 套，含成人标签）
    return graph, info


def expanded_tags(wildcard_text: str, seed: int, base: str = COMFY) -> str:
    """问 ComfyUI 要「这个 seed 抽出来的标签」（少数 Impact 版本这个路由坏了，仅作兜底）。"""
    r = httpx.post(base + "/impact/wildcards",
                   json={"text": wildcard_text, "seed": int(seed)}, timeout=30)
    r.raise_for_status()
    return r.json().get("text", "")


def tags_from_png(path: str | Path, adult: bool) -> dict[int, str]:
    """从出图的 PNG 元数据里读回这一轮抽到的原始标签（服务端会先把 populate 展开再执行）。"""
    from PIL import Image

    with Image.open(path) as im:
        raw = im.info.get("prompt")
    if not raw:
        return {}
    graph = json.loads(raw)
    key = "wild_b" if adult else "wild_a"
    out: dict[int, str] = {}
    for i, br in enumerate(BRANCHES):
        node = graph.get(str(br[key]))
        if node:
            out[i + 1] = str(node.get("inputs", {}).get("populated_text", "")).strip()
    return out


def submit(graph: dict[str, Any], client_id: str = "anima-api") -> str:
    r = httpx.post(COMFY + "/prompt", json={"prompt": graph, "client_id": client_id}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"ComfyUI 拒绝任务 {r.status_code}: {r.text[:500]}")
    data = r.json()
    if data.get("node_errors"):
        raise RuntimeError(f"节点参数有错: {json.dumps(data['node_errors'], ensure_ascii=False)[:800]}")
    return data["prompt_id"]


def history(prompt_id: str) -> dict[str, Any] | None:
    r = httpx.get(f"{COMFY}/history/{prompt_id}", timeout=30)
    r.raise_for_status()
    data = r.json()
    return data.get(prompt_id)


def images_of(record: dict[str, Any]) -> list[dict[str, Any]]:
    """把 SaveImage 的输出按分支 id 收集起来。"""
    outs = record.get("outputs", {}) or {}
    result = []
    for i, br in enumerate(BRANCHES):
        node = outs.get(str(br["save"]))
        if not node:
            continue
        for im in node.get("images", []) or []:
            if im.get("type") != "output":
                continue
            result.append({"index": i + 1, "filename": im["filename"],
                           "subfolder": im.get("subfolder", ""), "type": im.get("type", "output")})
    return result


def texts_of(record: dict[str, Any]) -> dict[int, str]:
    """ShowText|pysssss 的 ui 输出 —— 最终提示词。"""
    outs = record.get("outputs", {}) or {}
    texts: dict[int, str] = {}
    for i, br in enumerate(BRANCHES):
        node = outs.get(str(br["show"]))
        if node and isinstance(node.get("text"), list) and node["text"]:
            texts[i + 1] = str(node["text"][0]).strip()
    return texts


# ---------------------------------------------------------------- 「Anima 照图」（/anima-clone）
# 和首页那套 4 路通配符抽签是一条完全独立的线：
#   参考图 -> PixAI Tagger 反推成 booru 标签 -> 手动勾选/改 -> 直接文生图（1~4 张）
# 不复用 api_template.json，避免两边的节点 id / 抽签逻辑互相打架。

CLONE_LORAS = [
    ("Anima-风格\\anima-turbo-lora-v0.1.safetensors", 0.4),
    ("anima\\anima-base-1-masterpiece-v51.safetensors", 0.55),
]
# 负面词（和首页模板一致）；照图那条线单独一份，改它不影响抽卡
NEGATIVE_DEFAULT = (
    "worst quality, low quality, score_1, score_2, watermark, text, signature, "
    "jpeg artifacts, penis, futanari, dickgirl, intersex, newhalf, shemale, "
    "male genitalia, phallus, wet skin, oily skin, sweaty skin, water droplets, "
    "water stains, glossy skin, plastic sheen, specular streaks, shiny forehead, damp hair"
)
# PixAITaggerPlus 的 7 路文字输出（顺序照节点定义）
TAGGER_OUTPUTS = ["tags_string", "character_tags", "copyright_tags", "general_tags",
                  "artist-style_tags", "meta_tags", "rating_tags"]
# Anima 这几种分辨率的宽高都是 16 的倍数
CLONE_RESOLUTIONS = {
    "832x1216": (832, 1216),
    "1024x1024": (1024, 1024),
    "1216x832": (1216, 832),
    "896x1152": (896, 1152),
}


def wait_prompt(prompt_id: str, timeout: float = 300.0, interval: float = 1.5
                ) -> dict[str, Any]:
    """轮询到这次 prompt 跑完，返回 history 记录。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        rec = history(prompt_id)
        if rec:
            return rec
        time.sleep(interval)
    raise RuntimeError(f"等了 {timeout:.0f} 秒还没跑完：{prompt_id}")


def tagger_graph(image_name: str) -> dict[str, Any]:
    """只跑反推、不出图：LoadImage -> PixAITaggerPlus -> 7 个 ShowText。"""
    g: dict[str, Any] = {
        "1": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "2": {"class_type": "PixAITaggerPlus", "inputs": {
            "image": ["1", 0],
            "model": "pixai-tagger-v1.0",
            "threshold_mode": "custom",
            "general_threshold": 0.17,
            "character_threshold": 0.27,
            "copyright_threshold": 0.24,
            "style_threshold": 0.15,
            "meta_threshold": 0.17,
            "rating_threshold": 0.41,
            "device": "auto",
            "config_override": "auto",
            "sort_by_confidence": True,
            "character_first": True,
            "include_style": True,
            "include_meta": True,
            "include_rating": True,
            "replace_underscore": True,   # Anima 要空格，不要下划线
            "exclude_tags": "",
            "unload_after_run": True,
        }},
    }
    for i, _name in enumerate(TAGGER_OUTPUTS):
        g[str(10 + i)] = {"class_type": "ShowText|pysssss", "inputs": {"text": ["2", i]}}
    return g


def preview_tags(image_name: str, timeout: float = 180.0) -> dict[str, str]:
    """反推一张图，返回 {分类: 标签串}。tagger 秒级，不用起任何 LLM。"""
    rec = wait_prompt(submit(tagger_graph(image_name), client_id="anima-clone"), timeout=timeout)
    outs = rec.get("outputs") or {}
    result: dict[str, str] = {}
    for i, name in enumerate(TAGGER_OUTPUTS):
        node = outs.get(str(10 + i)) or {}
        text = node.get("text")
        if isinstance(text, list):
            text = text[0] if text else ""
        result[name] = str(text or "").strip()
    return result


def build_tag_graph(*, tags: str, artist: str = "", count: int = 2,
                    resolution: str = "832x1216", model: str | None = None,
                    adult: bool = True, seeds: list[int] | None = None,
                    prefix: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """照图那条线：一段标签 + 可选画师 -> 1~4 张图。

    - 画师由用户手选/锁定，**不再随机抽取**（和首页抽卡的根本区别）
    - 顺序按 Anima 官方：质量/安全 -> 标签 -> @画师
    """
    count = max(1, min(4, int(count)))
    width, height = CLONE_RESOLUTIONS.get(resolution) or CLONE_RESOLUTIONS["832x1216"]

    body = str(tags or "").strip().strip(",")
    artist = str(artist or "").strip()
    if artist:
        # 手选的画师统一成 @name（Anima 硬规则），已经带 @ 的不重复加
        parts = []
        for raw in re.split(r"[,，]", artist):
            name = raw.strip().lstrip("@")
            if not name:
                continue
            if name.lower().startswith("artist:"):
                name = name.split(":", 1)[1].strip()
            parts.append("@" + name)
        artist = ", ".join(parts)
    head = _with_safety_prefix(body, adult)
    positive = f"{head}, {artist}" if artist else head

    g: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {
            "unet_name": model or DEFAULT_ANIMA_MODEL, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {
            "clip_name": "qwen_3_06b_base.safetensors", "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_vae.safetensors"}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {
            "text": NEGATIVE_DEFAULT, "clip": ["2", 0]}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {
            "width": width, "height": height, "batch_size": 1}},
    }
    # LoRA 串（turbo + masterpiece），用原生节点，不依赖 ZML 的 5 槽
    last = "1"
    for i, (name, strength) in enumerate(CLONE_LORAS):
        nid = f"6{i}"
        g[nid] = {"class_type": "LoraLoaderModelOnly", "inputs": {
            "model": [last, 0], "lora_name": name, "strength_model": strength}}
        last = nid

    stamp = prefix or f"anima_clone/{time.strftime('%Y%m%d-%H%M%S')}"
    info: list[dict[str, Any]] = []
    for i in range(count):
        base = 100 + i * 10
        s = int(seeds[i]) if seeds and i < len(seeds) else new_seed()
        g[str(base)] = {"class_type": "CLIPTextEncode", "inputs": {"text": positive, "clip": ["2", 0]}}
        g[str(base + 1)] = {"class_type": "KSampler", "inputs": {
            "seed": s, "steps": 28, "cfg": 4.5, "sampler_name": "er_sde",
            "scheduler": "simple", "denoise": 1.0,
            "model": [last, 0], "positive": [str(base), 0],
            "negative": ["4", 0], "latent_image": ["5", 0]}}
        g[str(base + 2)] = {"class_type": "VAEDecode", "inputs": {"samples": [str(base + 1), 0], "vae": ["3", 0]}}
        g[str(base + 3)] = {"class_type": "SaveImage", "inputs": {
            "images": [str(base + 2), 0], "filename_prefix": f"{stamp}_g{i + 1}"}}
        info.append({"index": i + 1, "seed": s})
    return g, info


def images_of_tag(record: dict[str, Any], count: int = 4) -> list[dict[str, Any]]:
    """照图那条线的 SaveImage 输出（节点 id 100/110/120/130）。"""
    outs = record.get("outputs") or {}
    result: list[dict[str, Any]] = []
    for i in range(count):
        node = outs.get(str(100 + i * 10 + 3))
        if not node:
            continue
        for im in node.get("images", []) or []:
            if im.get("type") == "output":
                result.append({"index": i + 1, "filename": im["filename"],
                               "subfolder": im.get("subfolder", ""), "type": "output"})
    return result
