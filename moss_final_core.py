"""MOSS 最终收官流 —— 完全独立的后端模块（工作流构图 + FastAPI 路由 + 独立历史记录）。

不修改、不干扰既有项目与任务表，独立挂载在 /moss-final 与 /api/moss-final/*。
针对 RTX 5070 Ti（16GB VRAM）做稳态适配：
  - CLIPLoader（Qwen3.5-9B / Qwen3-4B）默认 device="cpu"，避免与 UNET 同驻爆显存；
  - 二采 1.5x 细化使用 VAEDecodeTiled；
  - 边界框排版本地 LLM 启用生成后自动卸载；
  - 所有流程末尾挂载 easy cleanGpuUsed 及时归还显存。
"""
from __future__ import annotations

import asyncio
import io
import json
import re
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from PIL import Image

import mj_core as M

# --------------------------------------------------------------------------- 常量与默认模型

DEFAULT_UNET_25 = r"Moss_image\Moss-PaxSinica_V3_int8_convrot-25步★★★★.safetensors"
DEFAULT_UNET_8 = r"Moss_image\Moss_Turbo-winpic_v1_int8-8步★★.safetensors"
DEFAULT_UNET_LAYOUT = r"Moss_image\moss_image_sft_int8_convrot.safetensors"
DEFAULT_UNET_ZIT = r"z_image\ZiT-超越真实BEYOND REALITY-V30.safetensors"

DEFAULT_CLIP_MOSS = "qwen3.5_9b_int8_convrot.safetensors"
DEFAULT_CLIP_ZIT = "qwen_3_4b.safetensors"
DEFAULT_VAE_SMALL = "flux2-vae_small.safetensors"
DEFAULT_VAE_FULL = "flux2-vae.safetensors"
DEFAULT_VAE_AE = "ae.safetensors"
DEFAULT_LORA_A2R = r"Moss_image\Moss-漫转真real2anime.safetensors"
DEFAULT_LLM_LAYOUT = r"Q35-4B-G-UD\Qwen3.5-4B-UD-Q4_K_XL.gguf"

DEFAULT_NEG = (
    "worst quality, bad anatomy, watermark, jpeg artifact, amputee, severed hands, "
    "severed feet, twisted arms, twisted legs, multiple arms, multiple fingers, "
    "multiple thighs, oily skin."
)
DEFAULT_A2R_PROMPT = "保持原图人物的细节，将人物和背景转为写实风格，摄影级光影"

RATIO_MAP: dict[str, str] = {
    "9:16": "9:16 (Portrait Widescreen)",
    "2:3": "2:3 (Portrait Photo)",
    "3:4": "3:4 (Portrait Standard)",
    "1:1": "1:1 (Square)",
    "4:3": "4:3 (Standard)",
    "3:2": "3:2 (Photo)",
    "16:9": "16:9 (Widescreen)",
}

LAYOUT_MODES = [
    "自动排版(官方skill)",
    "竖版海报",
    "横版横幅",
    "方形",
    "四宫格",
    "九宫格",
    "只扩写(无框位)",
]

LAYOUT_SHORTCUTS = [
    "无",
    "白底三视图",
    "白底四视图",
    "九宫格[导演]分镜",
    "四宫格[剧情]分镜",
    "四宫格[视角]分镜",
]

# --------------------------------------------------------------------------- 1. 特调文生图（25步 Spectrum / 8步 Turbo + 可选二采）


def build_t2i_graph(
    prompt: str,
    *,
    negative: str = DEFAULT_NEG,
    unet: str = DEFAULT_UNET_25,
    mode: str = "25",  # "25" | "8"
    ratio: str = "9:16",
    mp: float = 1.0,
    seed: int = 0,
    refine: bool = False,
    clip_device: str = "cpu",
    prefix: str = "moss_final/t2i",
) -> dict[str, Any]:
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    ar = RATIO_MAP.get(ratio, "9:16 (Portrait Widescreen)")
    is_turbo = str(mode) == "8"
    steps = 8 if is_turbo else 25
    cfg = 1.0 if is_turbo else 2.5
    vae_name = DEFAULT_VAE_FULL if is_turbo else DEFAULT_VAE_SMALL
    unet_name = (unet or (DEFAULT_UNET_8 if is_turbo else DEFAULT_UNET_25)).strip()

    g: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": unet_name, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": DEFAULT_CLIP_MOSS, "type": "moss_image", "device": clip_device}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae_name}},
        "4": {"class_type": "ModelAttentionBackend", "inputs": {"model": ["1", 0], "attention": "comfy kitchen attention"}},
        "5": {
            "class_type": "SkipLayerGuidanceDiTSimple",
            "inputs": {
                "model": ["4", 0],
                "double_layers": "",
                "single_layers": "22",
                "start_percent": 0.0,
                "end_percent": 1.0,
            },
        },
        "6": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": prompt}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": negative or DEFAULT_NEG}},
        "8": {"class_type": "ResolutionSelector", "inputs": {"aspect_ratio": ar, "megapixels": float(mp), "multiple": 16}},
        "9": {"class_type": "EmptyLatentImage", "inputs": {"width": ["8", 0], "height": ["8", 1], "batch_size": 1}},
    }

    if is_turbo:
        model_ref = ["5", 0]
    else:
        g["10"] = {
            "class_type": "SpectrumMOSSImageAdaptive",
            "inputs": {
                "model": ["5", 0],
                "warmup_steps": 7,
                "detail_guard_steps": 1,
                "tail_actual_steps": 1,
                "post_guard_horizon_cap": 2,
                "window_size": 2.0,
                "flex_window": 0.5,
                "cache_device": "main_device",
                "error_tolerance": 1.0,
                "debug": False,
                "warn_unverified_sampler": False,
            },
        }
        model_ref = ["10", 0]

    g["11"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": model_ref,
            "positive": ["6", 0],
            "negative": ["7", 0],
            "latent_image": ["9", 0],
            "seed": seed,
            "steps": steps,
            "cfg": cfg,
            "sampler_name": "er_sde",
            "scheduler": "simple",
            "denoise": 1.0,
        },
    }

    if refine and not is_turbo:
        # 一采图同步存盘（后缀 _pass1，页面隐藏仅作留底，删二采时联动一并删除）
        g["18"] = {"class_type": "VAEDecode", "inputs": {"samples": ["11", 0], "vae": ["3", 0]}}
        g["19"] = {"class_type": "SaveImage", "inputs": {"images": ["18", 0], "filename_prefix": f"{prefix}_pass1"}}
        g["12"] = {
            "class_type": "LatentUpscaleBy",
            "inputs": {"samples": ["11", 0], "upscale_method": "bicubic", "scale_by": 1.5},
        }
        g["13"] = {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["5", 0],
                "add_noise": "enable",
                "noise_seed": (seed + 137) % (1 << 30),
                "steps": 25,
                "cfg": 2.5,
                "sampler_name": "er_sde",
                "scheduler": "simple",
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["12", 0],
                "start_at_step": 8,
                "end_at_step": 25,
                "return_with_leftover_noise": "disable",
            },
        }
        g["14"] = {
            "class_type": "VAEDecodeTiled",
            "inputs": {"samples": ["13", 0], "vae": ["3", 0], "tile_size": 512, "overlap": 64, "temporal_size": 64, "temporal_overlap": 8},
        }
        g["15"] = {
            "class_type": "ImageSmartSharpen+",
            "inputs": {"image": ["14", 0], "noise_radius": 7, "preserve_edges": 0.75, "sharpen": 5.0, "ratio": 0.5},
        }
        g["16"] = {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["15", 0]}}
        g["17"] = {"class_type": "SaveImage", "inputs": {"images": ["16", 0], "filename_prefix": f"{prefix}_pass2"}}
    else:
        g["12"] = {"class_type": "VAEDecode", "inputs": {"samples": ["11", 0], "vae": ["3", 0]}}
        g["13"] = {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["12", 0]}}
        g["14"] = {"class_type": "SaveImage", "inputs": {"images": ["13", 0], "filename_prefix": prefix}}

    return g


# --------------------------------------------------------------------------- 2. 动漫转真实（漫转真）


def build_a2r_graph(
    image: str,
    prompt: str = DEFAULT_A2R_PROMPT,
    *,
    negative: str = DEFAULT_NEG,
    unet: str = DEFAULT_UNET_25,
    lora_strength: float = 1.0,
    mp: float = 1.2,
    seed: int = 0,
    clip_device: str = "cpu",
    prefix: str = "moss_final/a2r",
) -> dict[str, Any]:
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    mp = max(0.6, min(1.8, float(mp)))
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": image}},
        "2": {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {"image": ["1", 0], "upscale_method": "lanczos", "megapixels": mp, "resolution_steps": 32},
        },
        "3": {"class_type": "GetImageSize", "inputs": {"image": ["2", 0]}},
        "4": {"class_type": "EmptyLatentImage", "inputs": {"width": ["3", 0], "height": ["3", 1], "batch_size": 1}},
        "5": {"class_type": "UNETLoader", "inputs": {"unet_name": unet or DEFAULT_UNET_25, "weight_dtype": "default"}},
        "6": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": ["5", 0], "lora_name": DEFAULT_LORA_A2R, "strength_model": float(lora_strength)},
        },
        "7": {"class_type": "ModelAttentionBackend", "inputs": {"model": ["6", 0], "attention": "comfy kitchen attention"}},
        "8": {
            "class_type": "SkipLayerGuidanceDiTSimple",
            "inputs": {"model": ["7", 0], "double_layers": "", "single_layers": "22", "start_percent": 0.0, "end_percent": 1.0},
        },
        "9": {
            "class_type": "SpectrumMOSSImageAdaptive",
            "inputs": {
                "model": ["8", 0],
                "warmup_steps": 7,
                "detail_guard_steps": 1,
                "tail_actual_steps": 1,
                "post_guard_horizon_cap": 2,
                "window_size": 2.0,
                "flex_window": 0.5,
                "cache_device": "main_device",
                "error_tolerance": 1.0,
                "debug": False,
                "warn_unverified_sampler": False,
            },
        },
        "10": {"class_type": "CLIPLoader", "inputs": {"clip_name": DEFAULT_CLIP_MOSS, "type": "moss_image", "device": clip_device}},
        "11": {"class_type": "VAELoader", "inputs": {"vae_name": DEFAULT_VAE_SMALL}},
        "12": {
            "class_type": "TextEncodeMOSSImageEdit",
            "inputs": {
                "clip": ["10", 0],
                "vae": ["11", 0],
                "prompt": prompt or DEFAULT_A2R_PROMPT,
                "edit_format": "ai-toolkit",
                "image_strength": 1.0,
                "images.image_0": ["2", 0],
            },
        },
        "13": {
            "class_type": "TextEncodeMOSSImageEdit",
            "inputs": {
                "clip": ["10", 0],
                "vae": ["11", 0],
                "prompt": negative or DEFAULT_NEG,
                "edit_format": "ai-toolkit",
                "image_strength": 1.0,
                "images.image_0": ["2", 0],
            },
        },
        "14": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["9", 0],
                "positive": ["12", 0],
                "negative": ["13", 0],
                "latent_image": ["4", 0],
                "seed": seed,
                "steps": 25,
                "cfg": 2.5,
                "sampler_name": "er_sde",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        },
        "15": {"class_type": "VAEDecode", "inputs": {"samples": ["14", 0], "vae": ["11", 0]}},
        "16": {
            "class_type": "LayerColor: Levels",
            "inputs": {
                "image": ["15", 0],
                "channel": "RGB",
                "black_point": 0,
                "white_point": 245,
                "gray_point": 1.1,
                "output_black_point": 0,
                "output_white_point": 255,
            },
        },
        "17": {
            "class_type": "ImageSmartSharpen+",
            "inputs": {"image": ["16", 0], "noise_radius": 7, "preserve_edges": 0.75, "sharpen": 5.0, "ratio": 0.5},
        },
        "18": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["17", 0]}},
        "19": {"class_type": "SaveImage", "inputs": {"images": ["18", 0], "filename_prefix": prefix}},
    }


# --------------------------------------------------------------------------- 3. 画框海报排版（边界框控制）


def build_layout_graph(
    prompt: str,
    *,
    layout_mode: str = "自动排版(官方skill)",
    shortcut: str = "无",
    ratio: str = "9:16",
    mp: float = 1.0,
    unet: str = DEFAULT_UNET_LAYOUT,
    seed: int = 0,
    refine: bool = False,
    clip_device: str = "cpu",
    prefix: str = "moss_final/layout",
) -> dict[str, Any]:
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    ar = RATIO_MAP.get(ratio, "9:16 (Portrait Widescreen)")
    if layout_mode not in LAYOUT_MODES:
        layout_mode = "自动排版(官方skill)"
    if shortcut not in LAYOUT_SHORTCUTS:
        shortcut = "无"

    g: dict[str, Any] = {
        "1": {"class_type": "ResolutionSelector", "inputs": {"aspect_ratio": ar, "megapixels": float(mp), "multiple": 16}},
        "2": {
            "class_type": "TE_image_pro_moss_layout",
            "inputs": {
                "增强方式": "本地 llama.cpp",
                "prompt": prompt,
                "版式选择": layout_mode,
                "width": ["1", 0],
                "height": ["1", 1],
                "max_length": 4096,
                "seed": seed,
                "输出语言": "中文",
                "本地模型": DEFAULT_LLM_LAYOUT,
                "生成后卸载本地模型": True,
                "api_base_url": "",
                "API模型(responses格式)": "",
                "api_key": "",
                "快捷功能": shortcut,
            },
        },
        "3": {"class_type": "UNETLoader", "inputs": {"unet_name": unet or DEFAULT_UNET_LAYOUT, "weight_dtype": "default"}},
        "4": {"class_type": "CLIPLoader", "inputs": {"clip_name": DEFAULT_CLIP_MOSS, "type": "moss_image", "device": clip_device}},
        "5": {"class_type": "VAELoader", "inputs": {"vae_name": DEFAULT_VAE_SMALL}},
        "6": {"class_type": "ModelAttentionBackend", "inputs": {"model": ["3", 0], "attention": "comfy kitchen attention"}},
        "7": {
            "class_type": "SkipLayerGuidanceDiTSimple",
            "inputs": {"model": ["6", 0], "double_layers": "", "single_layers": "22", "start_percent": 0.0, "end_percent": 1.0},
        },
        "8": {
            "class_type": "SpectrumMOSSImageAdaptive",
            "inputs": {
                "model": ["7", 0],
                "warmup_steps": 7,
                "detail_guard_steps": 1,
                "tail_actual_steps": 1,
                "post_guard_horizon_cap": 2,
                "window_size": 2.0,
                "flex_window": 0.5,
                "cache_device": "main_device",
                "error_tolerance": 1.0,
                "debug": False,
                "warn_unverified_sampler": False,
            },
        },
        # 直接使用 TE_image_pro_moss_layout 输出[0]「完整版式提示词」，避免静态 boxes 缓存串图
        "9": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["4", 0], "text": ["2", 0]}},
        "10": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["4", 0], "text": DEFAULT_NEG}},
        "11": {"class_type": "EmptyFlux2LatentImage", "inputs": {"width": ["1", 0], "height": ["1", 1], "batch_size": 1}},
        "12": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["8", 0],
                "positive": ["9", 0],
                "negative": ["10", 0],
                "latent_image": ["11", 0],
                "seed": seed,
                "steps": 25,
                "cfg": 2.5,
                "sampler_name": "er_sde",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        },
    }

    if refine:
        g["18"] = {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["5", 0]}}
        g["19"] = {"class_type": "SaveImage", "inputs": {"images": ["18", 0], "filename_prefix": f"{prefix}_pass1"}}
        g["13"] = {"class_type": "LatentUpscaleBy", "inputs": {"samples": ["12", 0], "upscale_method": "bicubic", "scale_by": 1.5}}
        g["14"] = {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["7", 0],
                "add_noise": "enable",
                "noise_seed": (seed + 211) % (1 << 30),
                "steps": 25,
                "cfg": 2.5,
                "sampler_name": "er_sde",
                "scheduler": "simple",
                "positive": ["9", 0],
                "negative": ["10", 0],
                "latent_image": ["13", 0],
                "start_at_step": 8,
                "end_at_step": 25,
                "return_with_leftover_noise": "disable",
            },
        }
        g["15"] = {
            "class_type": "VAEDecodeTiled",
            "inputs": {"samples": ["14", 0], "vae": ["5", 0], "tile_size": 512, "overlap": 64, "temporal_size": 64, "temporal_overlap": 8},
        }
        g["16"] = {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["15", 0]}}
        g["17"] = {"class_type": "SaveImage", "inputs": {"images": ["16", 0], "filename_prefix": f"{prefix}_pass2"}}
    else:
        g["13"] = {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["5", 0]}}
        g["14"] = {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["13", 0]}}
        g["15"] = {"class_type": "SaveImage", "inputs": {"images": ["14", 0], "filename_prefix": prefix}}

    return g


# --------------------------------------------------------------------------- 4. ZiT 局部修复（带遮罩重绘）


def build_inpaint_graph(
    image: str,
    mask: str,
    *,
    extra_prompt: str = "",
    use_wd14: bool = True,
    denoise: float = 0.5,
    seed: int = 0,
    clip_device: str = "cpu",
    prefix: str = "moss_final/inpaint",
) -> dict[str, Any]:
    """image = 未破坏 RGB 的原图；mask = 黑底白笔触遮罩 PNG（LoadImageMask 读取 red 通道）。"""
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    denoise = max(0.15, min(0.95, float(denoise)))

    g: dict[str, Any] = {
        "1": {"class_type": "LoadImage", "inputs": {"image": image}},
        "20": {"class_type": "LoadImageMask", "inputs": {"image": mask, "channel": "red"}},
        "2": {
            "class_type": "GH_MaskCropV2",
            "inputs": {
                "图像": ["1", 0],
                "遮罩": ["20", 0],
                "遮罩填充": True,
                "扩展系数上": 1.2,
                "扩展系数下": 1.2,
                "扩展系数左": 1.2,
                "扩展系数右": 1.2,
                "输出尺寸": "原像素",
                "自定义宽": 1024,
                "自定义高": 1024,
                "倍数取整": 0,
            },
        },
        "4": {
            "class_type": "图像缩放范围孤海",
            "inputs": {
                "图像": ["2", 1],
                "限制模式": "长边",
                "最小尺寸": 1024,
                "最大尺寸": 2048,
                "整除数": 32,
            },
        },
        "3": {"class_type": "GetImageSize", "inputs": {"image": ["4", 0]}},
        "15": {
            "class_type": "图像缩放V2_孤海",
            "inputs": {
                "图像": ["2", 1],
                "遮罩": ["2", 2],
                "宽度": ["3", 0],
                "高度": ["3", 1],
                "缩放方法": "自定义宽高",
                "将边缩放到": 1024,
                "缩放插值": "Lanczos",
                "缩放模式": "拉伸",
                "固定方向": "居中",
                "执行条件": "总是",
                "填充颜色": "#364254",
                "整除数": 0,
            },
        },
        "5": {"class_type": "UNETLoader", "inputs": {"unet_name": DEFAULT_UNET_ZIT, "weight_dtype": "default"}},
        "6": {"class_type": "CLIPLoader", "inputs": {"clip_name": DEFAULT_CLIP_ZIT, "type": "lumina2", "device": clip_device}},
        "7": {"class_type": "VAELoader", "inputs": {"vae_name": DEFAULT_VAE_AE}},
    }

    if use_wd14:
        g["8"] = {
            "class_type": "WD14Tagger|pysssss",
            "inputs": {
                "image": ["15", 0],
                "model": "wd-vit-tagger-v3",
                "threshold": 0.35,
                "character_threshold": 0.85,
                "replace_underscore": False,
                "trailing_comma": False,
                "exclude_tags": "",
            },
        }
        g["9"] = {
            "class_type": "CR Text Concatenate",
            "inputs": {"text1": extra_prompt or "", "text2": ["8", 0], "separator": ", "},
        }
        prompt_ref: Any = ["9", 0]
    else:
        prompt_ref = extra_prompt or "high detail, natural skin texture, sharp focus"

    g["10"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": ["6", 0], "text": prompt_ref}}
    g["11"] = {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["10", 0]}}
    g["12"] = {
        "class_type": "InpaintModelConditioning",
        "inputs": {
            "positive": ["10", 0],
            "negative": ["11", 0],
            "vae": ["7", 0],
            "pixels": ["15", 0],
            "mask": ["15", 3],
            "noise_mask": True,
        },
    }
    g["13"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": ["5", 0],
            "positive": ["12", 0],
            "negative": ["12", 1],
            "latent_image": ["12", 2],
            "seed": seed,
            "steps": 8,
            "cfg": 1.0,
            "sampler_name": "euler",
            "scheduler": "simple",
            "denoise": denoise,
        },
    }
    g["14"] = {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": ["7", 0]}}
    g["16"] = {
        "class_type": "GH_CropRestore",
        "inputs": {
            "接缝": ["2", 0],
            "裁剪图像": ["14", 0],
            "遮罩扩展百分比": 4,
            "遮罩羽化百分比": 5,
            "颜色还原强度": 1.0,
        },
    }
    g["17"] = {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["16", 0]}}
    g["18"] = {"class_type": "SaveImage", "inputs": {"images": ["17", 0], "filename_prefix": prefix}}
    return g


# --------------------------------------------------------------------------- 模型百科与效果图匹配

# 按关键字匹配每款 MOSS 模型的中文名、分类、推荐参数与效果说明
MOSS_MODEL_PROFILES: list[tuple[str, dict[str, Any]]] = [
    ("paxsinica_v3", {
        "title": "PaxSinica V3（东亚写实主力）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "东亚审美与电影感写实人像旗舰特调，皮肤通透、光影自然、构图稳定，适合主力人像与漫转真。",
        "fallback_thumb": "Moss-绮真mossRefinedRealism_v10_int8.png",
    }),
    ("paxsinica_v2", {
        "title": "PaxSinica V2（东亚清透写实）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "V3 前代版本，色调略偏清新柔和，日常街拍与自然光东亚人像表现干净自然。",
        "fallback_thumb": "Moss-绮真mossRefinedRealism_v10_int8.png",
    }),
    ("dirtymossv2", {
        "title": "DirtyMoss V2（胶片质感写实）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "偏欧陆/胶片纪实质感，明暗对比与颗粒感强，皮肤与服装纹理粗粝真实、去 AI 塑料感。",
        "fallback_thumb": "Moss-dirtyMoss_int8_convrot.png",
    }),
    ("dirtymoss", {
        "title": "DirtyMoss V1（粗粝纪实写实）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "经典胶片抓拍风，暗调氛围与皮肤毛孔质感突出，适合街拍、夜拍与复古人像。",
        "fallback_thumb": "Moss-dirtyMoss_int8_convrot.png",
    }),
    ("refinedrealism_v30", {
        "title": "绮真 RefinedRealism V3（精致商业人像）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "高精商业时尚摄影质感，五官精致、皮肤细腻通透、打光干净，适合棚拍/杂志感人像。",
        "fallback_thumb": "Moss-绮真mossRefinedRealism_v10_int8.png",
    }),
    ("refinedrealism", {
        "title": "绮真 RefinedRealism V1（经典精修写实）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "初代绮真写实融合版，人物面部与材质干净耐看，适合商业人像与优雅时尚摄影。",
        "fallback_thumb": "Moss-绮真mossRefinedRealism_v10_int8.png",
    }),
    ("photographic", {
        "title": "Photographic SFT（纯摄影质感）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "专注真实相机镜头语言（景深、自然光、色彩科学），减少过度美颜，还原真实照片观感。",
        "fallback_thumb": "mossPhotographic_sftInt810.preview.webp",
    }),
    ("rayartshoot", {
        "title": "RayArtshoot V1.2（艺术写真摄影）",
        "cat": "艺术电影",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "偏艺术杂志与情绪写真风格，光影戏剧感强、色彩高级，适合概念摄影与氛围大片。",
        "fallback_thumb": "rayMossArtshoot_sftTurboV1.preview.png",
    }),
    ("raymossartshoot", {
        "title": "RayArtshoot Turbo V1（8步艺术摄影）",
        "cat": "8步极速",
        "steps_hint": "8步 · CFG 1.0",
        "desc": "RayArtshoot 极速蒸馏版，8 步即可出高氛围感艺术写真，适合快速试构图与抽卡。",
        "fallback_thumb": "rayMossArtshoot_sftTurboV1.preview.png",
    }),
    ("turbo-winpic", {
        "title": "MOSS Turbo Winpic V1（8步全能极速）",
        "cat": "8步极速",
        "steps_hint": "8步 · CFG 1.0",
        "desc": "收官流官方 8 步极速主力，速度比 25 步快约 3 倍，适合快速批量抽卡、测试提示词。",
        "fallback_thumb": "moss_image_sft_int8_convrot.preview.jpg",
    }),
    ("1111_hina", {
        "title": "1111 Hina R4（日系清新写实）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "日系清透少女/日常摄影取向，肤色白净柔和、逆光与自然环境光表现优秀。",
        "fallback_thumb": "moss_image_sft_int8_convrot.preview.jpg",
    }),
    ("moody-mix-v6", {
        "title": "Moody Mix V6（暗调电影情绪）",
        "cat": "艺术电影",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "强情绪暗调电影感，擅长霓虹夜景、雨夜、低饱和冷暖对冲光影与故事感氛围。",
        "fallback_thumb": "Moss-moodyMossMix_v2025STEPSCFG3_int8_convrot.png",
    }),
    ("moodymossmix", {
        "title": "MoodyMoss Mix V20（电影暗调融合）",
        "cat": "艺术电影",
        "steps_hint": "25步 · CFG 2.5~3.0",
        "desc": "浓郁电影感色调与阴影层次，适合氛围人像、暗调场景与故事分镜。",
        "fallback_thumb": "Moss-moodyMossMix_v2025STEPSCFG3_int8_convrot.png",
    }),
    ("artiusmoss", {
        "title": "ArtiusMoss V10（美学插画/半写实）",
        "cat": "艺术电影",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "介于写实与精致插画之间的唯美美学风格，色彩层次细腻、幻想感与装饰细节丰富。",
        "fallback_thumb": "Moss-artiusMoss_v10_int8.png",
    }),
    ("mossimagine", {
        "title": "MossImagine（创意场景/幻想全能）",
        "cat": "艺术电影",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "想象力与大场景构图表现力强，适合概念设定、奇幻场景与跨风格创意图。",
        "fallback_thumb": "Moss-mossImagine_int8_convrot.png",
    }),
    ("snofsmoss", {
        "title": "SnofsMoss V1 SFT（均衡微调写实）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "基于官方 SFT 做的均衡写实微调，构图服从度高、风格不偏激，适合泛用人像与生活照。",
        "fallback_thumb": "moss_image_sft_int8_convrot.preview.jpg",
    }),
    ("wkb-moss", {
        "title": "WKB MOSS V1.1（立体光影特调）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "体积光与立体感突出，画面通透锐利，适合户外人像、穿搭与质感特写。",
        "fallback_thumb": "moss_image_sft_int8_convrot.preview.jpg",
    }),
    ("pornmaster", {
        "title": "大师 MasterMoss V1（强立体写实）",
        "cat": "写实人像",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "高细节人体结构与皮肤质感特调，光影雕塑感强（日常可配合优雅摄影词走高端写真风）。",
        "fallback_thumb": "Moss-大师pornmasterMoss_v1_int8_convrot.png",
    }),
    ("oneobsession", {
        "title": "OneObsession V1（高精二次元主力）",
        "cat": "动漫二次元",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "收官流 4 星二次元主力！线条精致、赛璐璐与厚涂平衡极佳，角色立绘与插画完成度极高。",
        "fallback_thumb": "Moss-动漫miaomiaoHaremMOSS_baseV10_int8.png",
    }),
    ("boleromix", {
        "title": "BoleroMix V1.10（华丽细腻动漫）",
        "cat": "动漫二次元",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "偏华丽日系插画风，眼神高光与发丝细节丰富，色彩明亮通透，适合精致二次元角色。",
        "fallback_thumb": "Moss-动漫miaomiaoHaremMOSS_baseV10_int8.png",
    }),
    ("hassaku", {
        "title": "HassakuMOSS（经典日系二次元）",
        "cat": "动漫二次元",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "知名 Hassaku 系列 MOSS 移植版，典型日系萌系/轻小说插画审美，构图稳、表情生动。",
        "fallback_thumb": "Moss-动漫miaomiaoHaremMOSS_baseV10_int8.png",
    }),
    ("hooch_moss", {
        "title": "Hooch MOSS V10（质感厚涂动漫）",
        "cat": "动漫二次元",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "偏半厚涂与氛围光影的二次元风格，背景与光感层次比纯平涂更丰富。",
        "fallback_thumb": "Moss-动漫miaomiaoHaremMOSS_baseV10_int8.png",
    }),
    ("miaomiaoharem", {
        "title": "MiaoMiao MOSS V10（清新萌系动漫）",
        "cat": "动漫二次元",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "清新明亮的日系二次元画风，人物比例讨喜、色彩柔和干净，适合日常番剧感角色图。",
        "fallback_thumb": "Moss-动漫miaomiaoHaremMOSS_baseV10_int8.png",
    }),
    ("moss_image_sft", {
        "title": "官方 MOSS SFT（指令/海报排版底座）",
        "cat": "官方底座",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "官方 SFT 微调基座，中文文字渲染、复杂指令遵循与画框海报排版准确率最高（画框流默认）。",
        "fallback_thumb": "moss_image_sft_int8_convrot.preview.jpg",
    }),
    ("moss_image_base", {
        "title": "官方 MOSS Base（原生底座/搭LoRA）",
        "cat": "官方底座",
        "steps_hint": "25步 · CFG 2.5",
        "desc": "未偏向特定画风的原生底模，风格可塑性最大，适合挂载各类风格 LoRA 或做融合底座。",
        "fallback_thumb": "moss_image_base_int8_convrot.preview.jpg",
    }),
]

import paths_cfg as _pc

COMFY_DIFFUSION_ROOT = _pc.COMFY_DIFFUSION_MODELS


def _unet_slug(unet_name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._-]+", "_", Path(unet_name).stem)
    return s.strip("._-")[:80] or "moss"


def _match_profile(unet_name: str) -> dict[str, Any]:
    low = Path(unet_name).stem.lower()
    for key, prof in MOSS_MODEL_PROFILES:
        if key in low:
            return dict(prof)
    is_turbo = "8步" in low or "turbo" in low
    is_anime = "动漫" in low
    return {
        "title": Path(unet_name).stem,
        "cat": "8步极速" if is_turbo else ("动漫二次元" if is_anime else "写实人像"),
        "steps_hint": "8步 · CFG 1.0" if is_turbo else "25步 · CFG 2.5",
        "desc": "MOSS 特调微调模型，支持自然语言中文提示词与 Spectrum 加速。",
        "fallback_thumb": "moss_image_sft_int8_convrot.preview.jpg",
    }


def _find_thumb_path(unet_name: str, custom_thumb_dir: Path | None = None) -> tuple[Path | None, bool]:
    """返回 (缩略图路径, 是否为专属实拍图)。"""
    slug = _unet_slug(unet_name)
    if custom_thumb_dir:
        for ext in (".jpg", ".png", ".webp"):
            p = custom_thumb_dir / f"{slug}{ext}"
            if p.is_file():
                return p, True

    stem = Path(unet_name).stem
    for folder in (COMFY_DIFFUSION_ROOT / "Moss_image", COMFY_DIFFUSION_ROOT):
        for suffix in (".png", ".preview.png", ".preview.jpg", ".preview.webp", ".jpg", ".webp"):
            cand = folder / f"{stem}{suffix}"
            if cand.is_file():
                return cand, True

    prof = _match_profile(unet_name)
    fb = prof.get("fallback_thumb")
    if fb:
        for folder in (COMFY_DIFFUSION_ROOT / "Moss_image", COMFY_DIFFUSION_ROOT):
            cand = folder / fb
            if cand.is_file():
                return cand, False
    return None, False


def list_moss_unets(custom_thumb_dir: Path | None = None) -> list[dict[str, Any]]:
    """实时查询 ComfyUI UNETLoader 中的 Moss_image 底模，附带中文说明与效果图地址。"""
    try:
        with urllib.request.urlopen(f"{M.COMFY}/object_info/UNETLoader", timeout=4) as r:
            data = json.loads(r.read().decode("utf-8"))
        all_unets = data["UNETLoader"]["input"]["required"]["unet_name"][0]
    except Exception:
        all_unets = [DEFAULT_UNET_25, DEFAULT_UNET_8, DEFAULT_UNET_LAYOUT]

    items: list[dict[str, Any]] = []
    seen_stems: set[str] = set()
    # 优先保留带 Moss_image\ 前缀的条目，过滤根目录重复的同名文件
    ordered = sorted(all_unets, key=lambda s: (0 if s.lower().startswith("moss_image\\") else 1, s.lower()))
    for u in ordered:
        if "moss" not in u.lower():
            continue
        short = Path(u).stem
        if short.lower() in seen_stems:
            continue
        seen_stems.add(short.lower())
        stars = short.count("★")
        prof = _match_profile(u)
        is_turbo = prof["cat"] == "8步极速" or "8步" in short or "turbo" in short.lower()
        tpath, exact = _find_thumb_path(u, custom_thumb_dir)
        v_sig = int(tpath.stat().st_mtime) if (tpath and tpath.is_file()) else 0
        thumb_url = ("/api/moss-final/thumb?" + urllib.parse.urlencode({"unet": u, "v": v_sig})) if tpath else ""
        items.append({
            "value": u,
            "label": short,
            "title": prof["title"],
            "cat": prof["cat"],
            "steps_hint": prof["steps_hint"],
            "desc": prof["desc"],
            "stars": stars,
            "turbo": is_turbo,
            "tag": prof["cat"],
            "thumb": thumb_url,
            "thumb_exact": exact,
        })

    items.sort(key=lambda x: (-x["stars"], x["turbo"], x["cat"], x["label"].lower()))
    return items


# --------------------------------------------------------------------------- FastAPI 独立路由


def build_moss_final_router(
    *,
    check_token: Callable[[Request], None],
    html_page: Callable[[Request, Path], Response],
    comfy_online: Callable[[], bool],
    static_dir: Path,
    combo_input: Path,
    combo_output: Path,
    data_dir: Path,
    gallery_sync: Callable[[dict[str, Any]], None] | None = None,
) -> APIRouter:
    router = APIRouter()
    store_file = data_dir / "moss_final_jobs.json"
    custom_thumb_dir = static_dir / "moss-thumbs"
    jobs: dict[str, dict[str, Any]] = {}
    job_order: list[str] = []

    def _load_store() -> None:
        if not store_file.is_file():
            return
        try:
            raw = json.loads(store_file.read_text(encoding="utf-8"))
            for row in raw if isinstance(raw, list) else []:
                jid = str(row.get("id") or "")
                if jid:
                    jobs[jid] = row
                    job_order.append(jid)
        except Exception:
            pass

    def _save_store() -> None:
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            tail = [jobs[j] for j in job_order[-120:] if j in jobs]
            store_file.write_text(json.dumps(tail, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    _load_store()

    def _sync_to_gallery(job: dict[str, Any]) -> None:
        if not gallery_sync or job.get("status") != "done":
            return
        imgs = job.get("images") or []
        if not imgs:
            return
        try:
            gallery_sync(job)
        except Exception:
            pass

    def _poll_job_sync(jid: str) -> dict[str, Any]:
        job = jobs.get(jid)
        if not job:
            raise HTTPException(404, "任务不存在")
        if job.get("status") in ("done", "error"):
            return job
        pid = str(job.get("pid") or "")
        if not pid:
            return job
        try:
            rec = M.history(pid)
        except Exception:
            rec = None
        if not rec:
            return job
        st = (rec.get("status") or {}).get("status_str")
        if st == "error":
            msgs = (rec.get("status") or {}).get("messages") or []
            err = json.dumps(msgs, ensure_ascii=False)[:500] if msgs else "ComfyUI 执行出错"
            job["status"] = "error"
            job["error"] = err
            job["finished"] = time.time()
            _save_store()
            return job
        imgs = M.images_all(rec)
        if imgs:
            job["status"] = "done"
            job["finished"] = time.time()
            has_pass2 = any("_pass2" in str(i.get("filename") or "").lower() for i in imgs)
            job["images"] = [
                {
                    "filename": i["filename"],
                    "subfolder": i.get("subfolder", ""),
                    "type": i.get("type", "output"),
                    "role": ("draft" if (has_pass2 and "_pass1" in str(i.get("filename") or "").lower()) else "final"),
                    "url": "/api/moss-final/img?" + urllib.parse.urlencode(
                        {"fn": i["filename"], "sf": i.get("subfolder", "")}
                    ),
                }
                for i in imgs
            ]
            _save_store()
            _sync_to_gallery(job)
        return job

    async def _watch_job(jid: str) -> None:
        for _ in range(360):  # 最多等 12 分钟
            await asyncio.sleep(2.0)
            job = jobs.get(jid)
            if not job or job.get("status") in ("done", "error"):
                return
            try:
                await asyncio.to_thread(_poll_job_sync, jid)
            except Exception:
                pass

    @router.get("/moss-final")
    async def moss_final_page(request: Request) -> Response:
        """MOSS 最终收官流独立工作台。"""
        return html_page(request, static_dir / "moss_final.html")

    @router.get("/api/moss-final/meta")
    async def moss_final_meta(request: Request) -> dict[str, Any]:
        check_token(request)
        unets = await asyncio.to_thread(list_moss_unets, custom_thumb_dir)
        return {
            "online": comfy_online(),
            "unets": unets,
            "default_unet_25": DEFAULT_UNET_25,
            "default_unet_8": DEFAULT_UNET_8,
            "default_unet_layout": DEFAULT_UNET_LAYOUT,
            "default_a2r_prompt": DEFAULT_A2R_PROMPT,
            "ratios": list(RATIO_MAP.keys()),
            "layout_modes": LAYOUT_MODES,
            "layout_shortcuts": LAYOUT_SHORTCUTS,
        }

    @router.post("/api/moss-final/upload")
    async def moss_final_upload(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
        """上传原图或带透明遮罩的 PNG 到 ComfyUI input 目录。"""
        check_token(request)
        raw = await file.read()
        if not raw:
            raise HTTPException(400, "空文件")
        if len(raw) > 40 * 1024 * 1024:
            raise HTTPException(413, "图片超过 40MB")
        combo_input.mkdir(parents=True, exist_ok=True)
        raw_name = Path(str(file.filename or "upload.png")).name
        ext = Path(raw_name).suffix.lower()
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(raw_name).stem).strip("._-") or "moss"
        stamp = f"{time.strftime('%m%d-%H%M%S')}_{uuid.uuid4().hex[:4]}"
        if ext in (".png", ".jpg", ".jpeg", ".webp"):
            dest = combo_input / f"mf_{stem[:32]}_{stamp}{ext}"
            dest.write_bytes(raw)
        else:
            with Image.open(io.BytesIO(raw)) as im:
                im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
                dest = combo_input / f"mf_{stem[:32]}_{stamp}.png"
                im.save(dest, format="PNG")
        return {"name": dest.name, "size": dest.stat().st_size}

    @router.post("/api/moss-final/run")
    async def moss_final_run(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        check_token(request)
        if not comfy_online():
            raise HTTPException(503, "ComfyUI 未启动（127.0.0.1:8188）")

        task = str(payload.get("task") or "t2i").strip().lower()
        seed = int(payload.get("seed") or 0) or (int(time.time() * 1000) % (1 << 30))
        clip_device = "default" if str(payload.get("clip_device") or "cpu") == "gpu" else "cpu"
        used_unet = ""

        if task == "t2i":
            prompt = str(payload.get("prompt") or "").strip()
            if not prompt:
                raise HTTPException(400, "请填写提示词")
            mode = "8" if str(payload.get("speed") or "25") == "8" else "25"
            unet = str(payload.get("unet") or (DEFAULT_UNET_8 if mode == "8" else DEFAULT_UNET_25)).strip()
            used_unet = unet
            ratio = str(payload.get("ratio") or "9:16").strip()
            refine = bool(payload.get("refine", False)) and mode == "25"
            neg = str(payload.get("negative") or DEFAULT_NEG).strip()
            graph = build_t2i_graph(
                prompt, negative=neg, unet=unet, mode=mode, ratio=ratio,
                seed=seed, refine=refine, clip_device=clip_device,
            )
            label = f"文生图 · {'8步Turbo' if mode == '8' else ('25步+二采' if refine else '25步Spectrum')}"
            summary = prompt
        elif task == "anime2real":
            image = Path(str(payload.get("image") or "").strip()).name
            if not image or not (combo_input / image).is_file():
                raise HTTPException(400, "请先上传需要漫转真的图片")
            prompt = str(payload.get("prompt") or DEFAULT_A2R_PROMPT).strip() or DEFAULT_A2R_PROMPT
            unet = str(payload.get("unet") or DEFAULT_UNET_25).strip()
            used_unet = unet
            mp = float(payload.get("mp") or 1.2)
            lora_strength = float(payload.get("lora_strength") or 1.0)
            graph = build_a2r_graph(
                image, prompt, unet=unet, lora_strength=lora_strength,
                mp=mp, seed=seed, clip_device=clip_device,
            )
            label = f"漫转真 · {mp:.1f}MP"
            summary = prompt
        elif task == "layout":
            prompt = str(payload.get("prompt") or "").strip()
            if not prompt:
                raise HTTPException(400, "请填写海报/排版需求")
            layout_mode = str(payload.get("layout_mode") or "自动排版(官方skill)").strip()
            shortcut = str(payload.get("shortcut") or "无").strip()
            ratio = str(payload.get("ratio") or "9:16").strip()
            unet = str(payload.get("unet") or DEFAULT_UNET_LAYOUT).strip()
            used_unet = unet
            refine = bool(payload.get("refine", False))
            graph = build_layout_graph(
                prompt, layout_mode=layout_mode, shortcut=shortcut, ratio=ratio,
                unet=unet, seed=seed, refine=refine, clip_device=clip_device,
            )
            label = f"画框排版 · {layout_mode}" + ("+二采" if refine else "")
            summary = prompt
        elif task == "inpaint":
            orig_img = Path(str(payload.get("image") or "").strip()).name
            mask_img = Path(str(payload.get("mask") or "").strip()).name
            if not orig_img or not (combo_input / orig_img).is_file():
                raise HTTPException(400, "请先上传需要修复的原图")
            if not mask_img or not (combo_input / mask_img).is_file():
                raise HTTPException(400, "请先在图上涂抹需要修复的区域")
            extra_prompt = str(payload.get("prompt") or "").strip()
            use_wd14 = bool(payload.get("use_wd14", True))
            denoise = float(payload.get("denoise") or 0.5)
            graph = build_inpaint_graph(
                orig_img, mask_img, extra_prompt=extra_prompt, use_wd14=use_wd14,
                denoise=denoise, seed=seed, clip_device=clip_device,
            )
            label = f"ZiT 局部修复 · denoise {denoise:.2f}"
            summary = extra_prompt or "WD14 自动反推局部修复"
        else:
            raise HTTPException(400, f"未知模式：{task}")

        try:
            pid = await asyncio.to_thread(M.submit, graph, f"moss_final_{task}")
        except Exception as exc:
            raise HTTPException(502, f"提交 ComfyUI 失败：{exc}") from exc

        jid = f"mf_{uuid.uuid4().hex[:10]}"
        job = {
            "id": jid,
            "pid": pid,
            "task": task,
            "unet": used_unet,
            "label": label,
            "prompt": summary,
            "seed": seed,
            "status": "running",
            "created": time.time(),
            "images": [],
        }
        jobs[jid] = job
        job_order.append(jid)
        _save_store()
        asyncio.create_task(_watch_job(jid))
        return job

    @router.get("/api/moss-final/jobs")
    async def moss_final_jobs(request: Request, limit: int = 30) -> dict[str, Any]:
        check_token(request)
        n = max(1, min(100, limit))
        out = []
        for jid in reversed(job_order[-n:]):
            if jid not in jobs:
                continue
            row = jobs[jid]
            if row.get("status") == "running":
                row = await asyncio.to_thread(_poll_job_sync, jid)
            if row.get("status") == "done":
                imgs = row.get("images") or []
                vis = [im for im in imgs if im.get("role") != "draft"] or imgs
                if vis:
                    sf = Path(str(vis[0].get("subfolder") or "")).as_posix().lstrip("/")
                    fn = Path(str(vis[0].get("filename") or "")).name
                    fp = (combo_output / sf / fn) if sf else (combo_output / fn)
                    if not fp.is_file():
                        continue
            out.append(row)
        return {"jobs": out}

    @router.get("/api/moss-final/job/{jid}")
    async def moss_final_job(request: Request, jid: str) -> dict[str, Any]:
        check_token(request)
        return await asyncio.to_thread(_poll_job_sync, jid)

    @router.get("/api/moss-final/img")
    async def moss_final_img(request: Request, fn: str, sf: str = "") -> FileResponse:
        check_token(request)
        safe_fn = Path(fn).name
        safe_sf = Path(sf).as_posix().lstrip("/") if sf else ""
        if ".." in safe_sf.split("/"):
            raise HTTPException(400, "非法路径")
        target = (combo_output / safe_sf / safe_fn) if safe_sf else (combo_output / safe_fn)
        if not target.is_file():
            raise HTTPException(404, "图片不存在")
        return FileResponse(target)

    @router.get("/api/moss-final/input-img")
    async def moss_final_input_img(request: Request, name: str) -> FileResponse:
        check_token(request)
        safe = Path(name).name
        target = combo_input / safe
        if not target.is_file():
            raise HTTPException(404, "输入图不存在")
        return FileResponse(target)

    @router.get("/api/moss-final/thumb")
    async def moss_final_thumb(request: Request, unet: str) -> FileResponse:
        check_token(request)
        tpath, _exact = _find_thumb_path(unet, custom_thumb_dir)
        if not tpath or not tpath.is_file():
            raise HTTPException(404, "暂无效果图")
        # 自动生成 360x480 轻量 JPEG 缩略图缓存（把 4MB 原厂 PNG 压到 ~35KB，手机秒开不丢图）
        cache_dir = custom_thumb_dir / "_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        mtime = int(tpath.stat().st_mtime)
        cached = cache_dir / f"{_unet_slug(unet)}_{mtime}.jpg"
        if not cached.is_file():
            try:
                with Image.open(tpath) as im:
                    im = im.convert("RGB")
                    im.thumbnail((360, 480))
                    im.save(cached, format="JPEG", quality=84, optimize=True)
            except Exception:
                return FileResponse(tpath, headers={"Cache-Control": "public, max-age=3600"})
        return FileResponse(cached, headers={"Cache-Control": "public, max-age=86400"})

    @router.post("/api/moss-final/set-thumb")
    async def moss_final_set_thumb(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """将某张已生成的结果图保存为对应 MOSS 模型的专属效果图封面。"""
        check_token(request)
        unet = str(payload.get("unet") or "").strip()
        fn = Path(str(payload.get("filename") or "")).name
        sf = Path(str(payload.get("subfolder") or "")).as_posix().lstrip("/")
        if not unet or not fn or ".." in sf.split("/"):
            raise HTTPException(400, "参数不完整")
        src = (combo_output / sf / fn) if sf else (combo_output / fn)
        if not src.is_file():
            raise HTTPException(404, "原图不存在")
        custom_thumb_dir.mkdir(parents=True, exist_ok=True)
        dest = custom_thumb_dir / f"{_unet_slug(unet)}.jpg"
        with Image.open(src) as im:
            im = im.convert("RGB")
            im.thumbnail((512, 680))
            im.save(dest, format="JPEG", quality=88)
        return {"ok": True, "thumb": "/api/moss-final/thumb?" + urllib.parse.urlencode({"unet": unet, "v": int(time.time())})}

    # ---------------- 云端提示词生成（接入 krea2-portrait-photography-engine 与 krea2-anime-prompt-engine）

    PORTRAIT_SKILL_DIR = _pc.PROMPTS_DIR / "krea2-portrait-photography-engine"
    _portrait_sys_cache: dict[str, Any] = {"mtime": 0.0, "text": ""}

    def _portrait_system_prompt() -> str:
        files = [
            PORTRAIT_SKILL_DIR / "SKILL.md",
            PORTRAIT_SKILL_DIR / "references" / "krea2-photography-rules.md",
            PORTRAIT_SKILL_DIR / "references" / "vocabulary-and-examples.md",
        ]
        mt = sum((f.stat().st_mtime for f in files if f.is_file()), 0.0)
        if mt != _portrait_sys_cache["mtime"] or not _portrait_sys_cache["text"]:
            parts = []
            for f in files:
                if f.is_file():
                    parts.append(f.read_text(encoding="utf-8").strip())
            base = "\n\n---\n\n".join(parts)
            override_tail = (
                "\n\n【MOSS 生图直出格式约束（覆盖默认双语模板）】\n"
                "当前输出将直接填入 MOSS-Image 提示词框用于生图，请严格遵守上述全部写实摄影美学、镜头物理、自然光影与全年龄 SFW 优雅剪裁规范，\n"
                "但**只输出一段可直接用于 MOSS 生图的完整中文电影感摄影提示词正文**（120–260 字，自然语言连贯成段），\n"
                "严禁输出 Markdown 标题、编号、双语对照、解释说明或画幅建议。"
            )
            _portrait_sys_cache["mtime"] = mt
            _portrait_sys_cache["text"] = base + override_tail
        return _portrait_sys_cache["text"]

    @router.post("/api/moss-final/prompt")
    async def moss_final_prompt(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """调用云端 Gemini（带多模型降级与本地 LLM 兜底），分别使用 K2 写实写真技能 / K2 二次元技能生成提示词。"""
        check_token(request)
        import k2_prompt_engine as k2eng

        cfg_path = static_dir.parent / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        gcfg = cfg.get("gemini") or {}
        api_key = str(gcfg.get("api_key") or "").strip()
        model = str(gcfg.get("model") or "gemini-4-hydrogen").strip()
        if not api_key:
            raise HTTPException(400, "未配置 Gemini API Key（config.json → gemini.api_key）")

        style = str(payload.get("style") or "auto").strip().lower()
        idea = str(payload.get("idea") or "").strip()
        unet = str(payload.get("unet") or "").strip()
        prof = _match_profile(unet) if unet else None
        model_cat = prof["cat"] if prof else ""
        model_title = prof["title"] if prof else ""
        model_desc = prof["desc"] if prof else ""

        # 自动根据所选模型路由：动漫模型走 krea2-anime-prompt-engine，其余走写实/艺术视觉引擎并注入该模型专属风格偏置
        effective_style = style
        if style == "auto":
            effective_style = "anime" if model_cat == "动漫二次元" else "portrait"

        model_hint = ""
        if prof:
            low_u = Path(unet).stem.lower()
            if "mossimagine" in low_u:
                model_hint = (
                    f"【当前目标模型：{model_title}】该模型极擅长奇幻/科幻大场景、史诗级世界观构图与充满想象力的概念画面。"
                    "请重点构思奇幻建筑、魔法/光影奇观、云海浮岛、秘境遗迹或星际旅人等富有想象力的场景（不必局限于普通人像街拍），"
                    "强化空间纵深、大气透视与史诗光影。"
                )
            elif "artiusmoss" in low_u:
                model_hint = (
                    f"【当前目标模型：{model_title}】该模型擅长唯美半写实与美学插画质感。"
                    "请强化梦幻柔和色彩、精致服饰纹理、花影/微光粒子等唯美装饰细节与浪漫艺术氛围。"
                )
            elif "moody" in low_u:
                model_hint = (
                    f"【当前目标模型：{model_title}】该模型专精暗调电影情绪。"
                    "请强化低饱和暗调、雨夜/霓虹/黄昏/室内冷暖光对冲、戏剧性阴影与电影叙事氛围。"
                )
            elif "dirtymoss" in low_u:
                model_hint = (
                    f"【当前目标模型：{model_title}】该模型专精复古胶片纪实质感。"
                    "请强化 35mm 胶片颗粒、抓拍感、自然皮肤肌理、强明暗反差与去 AI 塑料感的真实生活氛围。"
                )
            elif "rayartshoot" in low_u or "raymossartshoot" in low_u:
                model_hint = (
                    f"【当前目标模型：{model_title}】该模型专精艺术杂志与情绪写真摄影。"
                    "请强化雕塑感布光、高级色彩搭配、考究构图与时尚杂志大片张力。"
                )
            elif "1111_hina" in low_u:
                model_hint = (
                    f"【当前目标模型：{model_title}】该模型专精日系清新空气感写实人像。"
                    "请强化逆光发丝、通透白净肤质、浅景深散景与柔和清新的日常光影。"
                )
            elif "refinedrealism" in low_u:
                model_hint = (
                    f"【当前目标模型：{model_title}】该模型专精高精商业时尚人像。"
                    "请强化精致五官、细腻布料与金属材质反光、干净高级的商业级打光。"
                )
            elif "photographic" in low_u:
                model_hint = (
                    f"【当前目标模型：{model_title}】该模型专精纯真实相机镜头感。"
                    "请突出真实光学镜头焦段、自然环境光与克制真实的色彩科学，避免过度修饰。"
                )
            else:
                model_hint = f"【当前目标模型：{model_title}（{model_cat}）】特点：{model_desc}。请让场景题材、光影与质感充分契合该模型的优势。"

        try:
            if effective_style == "anime":
                theme_in = idea
                if model_hint:
                    theme_in = (f"{idea}（契合模型特点：{model_title} - {model_desc}）" if idea else f"契合模型特点：{model_title} - {model_desc}")
                res = await asyncio.to_thread(
                    k2eng.generate, api_key, model=model, theme=theme_in
                )
                return {
                    "prompt": res["prompt"],
                    "model": res.get("model", model),
                    "style": "anime",
                    "target_unet_title": model_title,
                }
            else:
                sys_p = _portrait_system_prompt()
                if idea:
                    user_msg = (
                        f"{model_hint}\n\n"
                        f"请把下面这个简短想法，按照上述目标模型特点与高质量视觉/摄影规范扩写成一段完整、全年龄 SFW、可直接用于 MOSS 生图的中文提示词正文（不要标题或多余解释）：\n{idea}"
                    )
                else:
                    user_msg = (
                        f"{model_hint}\n\n"
                        "请紧扣上述当前目标模型的最擅长题材，随机构思一个极具视觉表现力、全年龄 SFW 的精彩场景，"
                        "直接输出一段可直接用于 MOSS 生图的完整中文提示词正文（120–260 字，不要标题、编号或解释）。"
                    )
                text, used_model, _att = await asyncio.to_thread(
                    k2eng._call_with_fallback,
                    api_key, model, user_msg,
                    temperature=1.0, max_tokens=1024, sys_override=sys_p,
                )
                clean = text.strip().strip('"').strip("'").strip("`").strip()
                return {
                    "prompt": clean,
                    "model": used_model,
                    "style": "portrait",
                    "target_unet_title": model_title,
                }
        except k2eng.SafetyBlock as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, f"云端抽词失败：{exc}") from exc

    return router
