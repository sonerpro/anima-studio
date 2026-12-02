"""Qwen2.1-Turbo-9步 最终收官全功能工作台 —— 独立后端模块（qwen21_core.py）。

完整支持五大核心模式（全 9 步极速 + RTX 5070 Ti 16GB 显存稳态）：
  1. edit     : 多图/单图图像编辑（支持 1–3 张参考图 + 一致性无偏移 / 换头 / 换身 LoRA）
  2. outpaint : 图像扩展（上下左右百分比扩图 + Qwen2.1_扩图_GH_3750 LoRA）
  3. remove   : 万物元素移除（原图 + 独立黑白遮罩 → 绿色覆盖 → Qwen2.1_万物移除Remove_GH LoRA）
  4. inpaint  : 局部重绘（原图 + 独立黑白遮罩 + 可选参考图 + 一致性无偏移 LoRA）
  5. t2i      : 9 步极速文生图（8 步官方 Sigma）

独立挂载于 /qwen21 与 /api/qwen21/*，成图同步写入全站画廊（album='Qwen2.1 9步'）。
"""
from __future__ import annotations

import asyncio
import io
import json
import re
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from PIL import Image

import mj_core as M

# --------------------------------------------------------------------------- 常量

UNET_QW21 = r"Qwen\qwen_image_2.1_turbo_int8_convrot.safetensors"
CLIP_QW21 = "qwen3vl_8b_int8_convrot.safetensors"
VAE_QW21 = "qwen_image_2.1_vae_bf16.safetensors"

LORA_CONSIST = r"Qwen-功能2.1\Qwen2.1 一致性无偏移_GH_V1.0.safetensors"
LORA_REMOVE = r"Qwen-功能2.1\Qwen2.1_万物移除Remove_GH.safetensors"
LORA_OUTPAINT = r"Qwen-功能2.1\Qwen2.1_扩图_GH_3750.safetensors"
LORA_HEAD = r"Qwen-功能2.1\Qwen21-换头bfs_head_v1.1_qwen_2.1.safetensors"
LORA_BODY = r"Qwen-功能2.1\Qwen21-换身bfs_body_swap_v1.0_qwen_2.1.safetensors"

SIGMAS_9 = "1.0, 0.978453, 0.954180, 0.926626, 0.895080, 0.845148, 0.704534, 0.414568, 0.150000, 0"
SIGMAS_8 = "1.0, 0.978453, 0.954180, 0.926626, 0.895080, 0.845148, 0.704534, 0.414568, 0"

RATIO_DIMS: dict[str, tuple[int, int]] = {
    "auto": (0, 0),
    "9:16": (768, 1344),
    "2:3": (832, 1248),
    "3:4": (896, 1184),
    "1:1": (1024, 1024),
    "4:3": (1184, 896),
    "3:2": (1248, 832),
    "16:9": (1344, 768),
    "16:9_hd": (1536, 864),
}

EDIT_LORAS: dict[str, tuple[str, float, str]] = {
    "consist": (LORA_CONSIST, 0.65, "一致性无偏移（推荐）"),
    "none": ("", 0.0, "不挂 LoRA（原生编辑）"),
    "head": (LORA_HEAD, 1.0, "换头（BFS Head V1.1）"),
    "body": (LORA_BODY, 1.0, "换身（BFS Body Swap）"),
}


# --------------------------------------------------------------------------- 1. 图像编辑（单图/多图参考）


def build_edit_graph(
    image1: str,
    prompt: str,
    *,
    image2: str = "",
    image3: str = "",
    lora_key: str = "consist",
    ratio: str = "auto",
    seed: int = 0,
    clip_device: str = "cpu",
    prefix: str = "qwen21/edit",
) -> dict[str, Any]:
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    w, h = RATIO_DIMS.get(ratio, (0, 0))
    lora_file, lora_str, _ = EDIT_LORAS.get(lora_key, EDIT_LORAS["consist"])

    g: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET_QW21, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP_QW21, "type": "qwen_image", "device": clip_device}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_QW21}},
        "4": {"class_type": "LoadImage", "inputs": {"image": image1}},
        "5": {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["4", 0], "upscale_method": "lanczos", "megapixels": 1.0, "resolution_steps": 32}},
    }

    if lora_file:
        g["6"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": lora_file, "strength_model": float(lora_str)}}
        m_ref: Any = ["6", 0]
    else:
        m_ref = ["1", 0]

    g["7"] = {"class_type": "QwenImage21Cache", "inputs": {"model": m_ref, "device": "auto", "dtype": "default"}}

    if w <= 0 or h <= 0:
        g["8"] = {"class_type": "GetImageSize", "inputs": {"image": ["5", 0]}}
        w_in: Any = ["8", 0]
        h_in: Any = ["8", 1]
    else:
        w_in, h_in = w, h

    enc_inputs: dict[str, Any] = {
        "clip": ["2", 0],
        "vae": ["3", 0],
        "prompt": prompt,
        "negative_prompt": "",
        "latent_width": w_in,
        "latent_height": h_in,
        "mode": "填充",
        "ref_image_size": "自动",
        "image_01": ["5", 0],
    }
    if image2:
        g["21"] = {"class_type": "LoadImage", "inputs": {"image": image2}}
        g["22"] = {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["21", 0], "upscale_method": "lanczos", "megapixels": 1.0, "resolution_steps": 32}}
        enc_inputs["image_02"] = ["22", 0]
    if image3:
        g["23"] = {"class_type": "LoadImage", "inputs": {"image": image3}}
        g["24"] = {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["23", 0], "upscale_method": "lanczos", "megapixels": 1.0, "resolution_steps": 32}}
        enc_inputs["image_03"] = ["24", 0]

    g["9"] = {"class_type": "TextEncodeQwenImage21GH", "inputs": enc_inputs}
    g["10"] = {"class_type": "BasicGuider", "inputs": {"model": ["7", 0], "conditioning": ["9", 0]}}
    g["11"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["12"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    g["13"] = {"class_type": "ManualSigmas", "inputs": {"sigmas": SIGMAS_9}}
    g["14"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {
            "noise": ["11", 0],
            "guider": ["10", 0],
            "sampler": ["12", 0],
            "sigmas": ["13", 0],
            "latent_image": ["9", 2],
        },
    }
    g["15"] = {"class_type": "VAEDecode", "inputs": {"samples": ["14", 0], "vae": ["3", 0]}}
    g["16"] = {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["15", 0]}}
    g["17"] = {"class_type": "SaveImage", "inputs": {"images": ["16", 0], "filename_prefix": prefix}}
    return g


# --------------------------------------------------------------------------- 2. 图像扩展（扩图）


def build_outpaint_graph(
    image: str,
    *,
    prompt: str = "自然向四周扩展画面背景与环境细节，保持原图主体、光影、透视与风格完全一致",
    left: int = 25,
    right: int = 25,
    top: int = 0,
    bottom: int = 0,
    max_side: int = 1536,
    seed: int = 0,
    clip_device: str = "cpu",
    prefix: str = "qwen21/outpaint",
) -> dict[str, Any]:
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET_QW21, "weight_dtype": "default"}},
        "2": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": LORA_OUTPAINT, "strength_model": 1.0}},
        "3": {"class_type": "QwenImage21Cache", "inputs": {"model": ["2", 0], "device": "auto", "dtype": "default"}},
        "4": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP_QW21, "type": "qwen_image", "device": clip_device}},
        "5": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_QW21}},
        "6": {"class_type": "LoadImage", "inputs": {"image": image}},
        "7": {
            "class_type": "孤海外补画板可视化",
            "inputs": {
                "图像": ["6", 0],
                "单位": "百分比",
                "左": max(0, min(150, int(left))),
                "右": max(0, min(150, int(right))),
                "上": max(0, min(150, int(top))),
                "下": max(0, min(150, int(bottom))),
                "最大输出长边": max(768, min(2048, int(max_side))),
                "整除数": 32,
                "外补颜色": "#808080",
            },
        },
        "8": {"class_type": "GetImageSize", "inputs": {"image": ["7", 0]}},
        "9": {
            "class_type": "TextEncodeQwenImage21GH",
            "inputs": {
                "clip": ["4", 0],
                "vae": ["5", 0],
                "prompt": prompt or "自然扩展画面背景与细节，与原图光影风格无缝衔接",
                "negative_prompt": "",
                "latent_width": ["8", 0],
                "latent_height": ["8", 1],
                "mode": "填充",
                "ref_image_size": "自动",
                "image_01": ["7", 0],
                "mask": ["7", 1],
            },
        },
        "10": {"class_type": "BasicGuider", "inputs": {"model": ["3", 0], "conditioning": ["9", 0]}},
        "11": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "12": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "13": {"class_type": "ManualSigmas", "inputs": {"sigmas": SIGMAS_9}},
        "14": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {"noise": ["11", 0], "guider": ["10", 0], "sampler": ["12", 0], "sigmas": ["13", 0], "latent_image": ["9", 2]},
        },
        "15": {"class_type": "VAEDecode", "inputs": {"samples": ["14", 0], "vae": ["5", 0]}},
        "16": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["15", 0]}},
        "17": {"class_type": "SaveImage", "inputs": {"images": ["16", 0], "filename_prefix": prefix}},
    }


# --------------------------------------------------------------------------- 3. 元素移除（万物消除）


def build_remove_graph(
    image: str,
    mask: str,
    *,
    prompt: str = "移除图像中的绿色区域",
    seed: int = 0,
    clip_device: str = "cpu",
    prefix: str = "qwen21/remove",
) -> dict[str, Any]:
    """原图 + 独立黑白遮罩 → 局部裁剪 → 涂绿标示 → Qwen2.1_万物移除Remove_GH → 无缝贴回。"""
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET_QW21, "weight_dtype": "default"}},
        "2": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": LORA_REMOVE, "strength_model": 1.0}},
        "3": {"class_type": "QwenImage21Cache", "inputs": {"model": ["2", 0], "device": "auto", "dtype": "default"}},
        "4": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP_QW21, "type": "qwen_image", "device": clip_device}},
        "5": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_QW21}},
        "6": {"class_type": "LoadImage", "inputs": {"image": image}},
        "7": {"class_type": "LoadImageMask", "inputs": {"image": mask, "channel": "red"}},
        "8": {
            "class_type": "GH_MaskCropV2",
            "inputs": {
                "图像": ["6", 0], "遮罩": ["7", 0], "遮罩填充": True,
                "扩展系数上": 1.3, "扩展系数下": 1.4, "扩展系数左": 1.4, "扩展系数右": 1.4,
                "输出尺寸": "原像素", "自定义宽": 1024, "自定义高": 1024, "倍数取整": 0,
            },
        },
        "9": {
            "class_type": "图像缩放范围孤海",
            "inputs": {"图像": ["8", 1], "限制模式": "长边", "最小尺寸": 768, "最大尺寸": 1536, "整除数": 32},
        },
        "10": {"class_type": "GetImageSize", "inputs": {"image": ["9", 0]}},
        "11": {
            "class_type": "图像缩放V2_孤海",
            "inputs": {
                "图像": ["8", 1], "遮罩": ["8", 2], "宽度": ["10", 0], "高度": ["10", 1],
                "缩放方法": "自定义宽高", "将边缩放到": 1024, "缩放插值": "Lanczos",
                "缩放模式": "拉伸", "固定方向": "居中", "执行条件": "总是", "填充颜色": "#364254", "整除数": 0,
            },
        },
        "12": {"class_type": "LayerUtility: ColorImage", "inputs": {"width": 512, "height": 512, "color": "#00ff00"}},
        "13": {
            "class_type": "GulfSeaImageMergeMask",
            "inputs": {
                "背景图": ["11", 0], "覆盖图": ["12", 0], "遮罩": ["11", 3],
                "透明度": 0.4, "遮罩扩展": 0, "模糊半径": 0, "匹配图像大小": True,
            },
        },
        "14": {
            "class_type": "TextEncodeQwenImage21GH",
            "inputs": {
                "clip": ["4", 0], "vae": ["5", 0], "prompt": prompt or "移除图像中的绿色区域",
                "negative_prompt": "", "latent_width": ["10", 0], "latent_height": ["10", 1],
                "mode": "填充", "ref_image_size": "自动", "image_01": ["13", 0],
            },
        },
        "15": {"class_type": "BasicGuider", "inputs": {"model": ["3", 0], "conditioning": ["14", 0]}},
        "16": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "17": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "18": {"class_type": "ManualSigmas", "inputs": {"sigmas": SIGMAS_9}},
        "19": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {"noise": ["16", 0], "guider": ["15", 0], "sampler": ["17", 0], "sigmas": ["18", 0], "latent_image": ["14", 2]},
        },
        "20": {"class_type": "VAEDecode", "inputs": {"samples": ["19", 0], "vae": ["5", 0]}},
        "21": {
            "class_type": "GH_CropRestore",
            "inputs": {"接缝": ["8", 0], "裁剪图像": ["20", 0], "遮罩扩展百分比": 4, "遮罩羽化百分比": 5, "颜色还原强度": 1.0},
        },
        "22": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["21", 0]}},
        "23": {"class_type": "SaveImage", "inputs": {"images": ["22", 0], "filename_prefix": prefix}},
    }


# --------------------------------------------------------------------------- 4. 局部重绘（支持可选参考图）


def build_inpaint_graph(
    image: str,
    mask: str,
    prompt: str,
    *,
    ref_image: str = "",
    seed: int = 0,
    clip_device: str = "cpu",
    prefix: str = "qwen21/inpaint",
) -> dict[str, Any]:
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    g: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET_QW21, "weight_dtype": "default"}},
        "2": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": LORA_CONSIST, "strength_model": 0.48}},
        "3": {"class_type": "QwenImage21Cache", "inputs": {"model": ["2", 0], "device": "auto", "dtype": "default"}},
        "4": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP_QW21, "type": "qwen_image", "device": clip_device}},
        "5": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_QW21}},
        "6": {"class_type": "LoadImage", "inputs": {"image": image}},
        "7": {"class_type": "LoadImageMask", "inputs": {"image": mask, "channel": "red"}},
        "8": {
            "class_type": "GH_MaskCropV2",
            "inputs": {
                "图像": ["6", 0], "遮罩": ["7", 0], "遮罩填充": True,
                "扩展系数上": 1.3, "扩展系数下": 1.4, "扩展系数左": 1.4, "扩展系数右": 1.4,
                "输出尺寸": "原像素", "自定义宽": 1024, "自定义高": 1024, "倍数取整": 0,
            },
        },
        "9": {
            "class_type": "图像缩放范围孤海",
            "inputs": {"图像": ["8", 1], "限制模式": "长边", "最小尺寸": 768, "最大尺寸": 1536, "整除数": 32},
        },
        "10": {"class_type": "GetImageSize", "inputs": {"image": ["9", 0]}},
        "11": {
            "class_type": "图像缩放V2_孤海",
            "inputs": {
                "图像": ["8", 1], "遮罩": ["8", 2], "宽度": ["10", 0], "高度": ["10", 1],
                "缩放方法": "自定义宽高", "将边缩放到": 1024, "缩放插值": "Lanczos",
                "缩放模式": "拉伸", "固定方向": "居中", "执行条件": "总是", "填充颜色": "#364254", "整除数": 0,
            },
        },
    }
    enc_inputs: dict[str, Any] = {
        "clip": ["4", 0], "vae": ["5", 0], "prompt": prompt,
        "negative_prompt": "", "latent_width": ["10", 0], "latent_height": ["10", 1],
        "mode": "填充", "ref_image_size": "自动", "image_01": ["11", 0], "mask": ["11", 3],
    }
    if ref_image:
        g["24"] = {"class_type": "LoadImage", "inputs": {"image": ref_image}}
        g["25"] = {"class_type": "ImageScaleToTotalPixels", "inputs": {"image": ["24", 0], "upscale_method": "lanczos", "megapixels": 1.0, "resolution_steps": 32}}
        enc_inputs["image_02"] = ["25", 0]

    g["14"] = {"class_type": "TextEncodeQwenImage21GH", "inputs": enc_inputs}
    g["15"] = {"class_type": "BasicGuider", "inputs": {"model": ["3", 0], "conditioning": ["14", 0]}}
    g["16"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["17"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    g["18"] = {"class_type": "ManualSigmas", "inputs": {"sigmas": SIGMAS_9}}
    g["19"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {"noise": ["16", 0], "guider": ["15", 0], "sampler": ["17", 0], "sigmas": ["18", 0], "latent_image": ["14", 2]},
    }
    g["20"] = {"class_type": "VAEDecode", "inputs": {"samples": ["19", 0], "vae": ["5", 0]}}
    g["21"] = {
        "class_type": "GH_CropRestore",
        "inputs": {"接缝": ["8", 0], "裁剪图像": ["20", 0], "遮罩扩展百分比": 4, "遮罩羽化百分比": 5, "颜色还原强度": 1.0},
    }
    g["22"] = {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["21", 0]}}
    g["23"] = {"class_type": "SaveImage", "inputs": {"images": ["22", 0], "filename_prefix": prefix}}
    return g


# --------------------------------------------------------------------------- 5. 9 步极速文生图


def build_t2i_graph(
    prompt: str,
    *,
    ratio: str = "9:16",
    seed: int = 0,
    clip_device: str = "cpu",
    prefix: str = "qwen21/t2i",
) -> dict[str, Any]:
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    w, h = RATIO_DIMS.get(ratio, (768, 1344))
    if w <= 0 or h <= 0:
        w, h = 768, 1344
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET_QW21, "weight_dtype": "default"}},
        "2": {"class_type": "QwenImage21Cache", "inputs": {"model": ["1", 0], "device": "auto", "dtype": "default"}},
        "3": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP_QW21, "type": "qwen_image", "device": clip_device}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_QW21}},
        "5": {
            "class_type": "TextEncodeQwenImage21GH",
            "inputs": {
                "clip": ["3", 0], "vae": ["4", 0], "prompt": prompt, "negative_prompt": "",
                "latent_width": w, "latent_height": h, "mode": "填充", "ref_image_size": "自动",
            },
        },
        "6": {"class_type": "BasicGuider", "inputs": {"model": ["2", 0], "conditioning": ["5", 0]}},
        "7": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "8": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "9": {"class_type": "ManualSigmas", "inputs": {"sigmas": SIGMAS_8}},
        "10": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {"noise": ["7", 0], "guider": ["6", 0], "sampler": ["8", 0], "sigmas": ["9", 0], "latent_image": ["5", 2]},
        },
        "11": {"class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["4", 0]}},
        "12": {"class_type": "easy cleanGpuUsed", "inputs": {"anything": ["11", 0]}},
        "13": {"class_type": "SaveImage", "inputs": {"images": ["12", 0], "filename_prefix": prefix}},
    }


# --------------------------------------------------------------------------- FastAPI 独立路由


def build_qwen21_router(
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
    store_file = data_dir / "qwen21_jobs.json"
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
            job["status"] = "error"
            job["error"] = json.dumps(msgs, ensure_ascii=False)[:500] if msgs else "ComfyUI 执行出错"
            job["finished"] = time.time()
            _save_store()
            return job
        imgs = M.images_all(rec)
        if imgs:
            job["status"] = "done"
            job["finished"] = time.time()
            job["images"] = [
                {
                    "filename": i["filename"],
                    "subfolder": i.get("subfolder", ""),
                    "type": i.get("type", "output"),
                    "role": "final",
                    "url": "/api/qwen21/img?" + urllib.parse.urlencode({"fn": i["filename"], "sf": i.get("subfolder", "")}),
                }
                for i in imgs
            ]
            _save_store()
            if gallery_sync:
                try:
                    gallery_sync(job)
                except Exception:
                    pass
        return job

    async def _watch_job(jid: str) -> None:
        for _ in range(240):
            await asyncio.sleep(2.0)
            job = jobs.get(jid)
            if not job or job.get("status") in ("done", "error"):
                return
            try:
                await asyncio.to_thread(_poll_job_sync, jid)
            except Exception:
                pass

    @router.get("/qwen21")
    async def qwen21_page(request: Request) -> Response:
        """Qwen2.1-Turbo 9 步全功能独立工作台。"""
        return html_page(request, static_dir / "qwen21.html")

    @router.get("/api/qwen21/meta")
    async def qwen21_meta(request: Request) -> dict[str, Any]:
        check_token(request)
        edit_loras = []
        for k, v in EDIT_LORAS.items():
            lf = v[0]
            thumb = ("/api/mj/thumb?" + urllib.parse.urlencode({"kind": "lora", "name": lf})) if lf else ""
            edit_loras.append({"key": k, "label": v[2], "file": lf, "strength": v[1], "thumb": thumb})
        return {
            "online": comfy_online(),
            "ratios": ["auto", "9:16", "2:3", "3:4", "1:1", "4:3", "3:2", "16:9", "16:9_hd"],
            "edit_loras": edit_loras,
        }

    @router.post("/api/qwen21/upload")
    async def qwen21_upload(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
        check_token(request)
        raw = await file.read()
        if not raw:
            raise HTTPException(400, "空文件")
        if len(raw) > 40 * 1024 * 1024:
            raise HTTPException(413, "图片超过 40MB")
        combo_input.mkdir(parents=True, exist_ok=True)
        raw_name = Path(str(file.filename or "upload.png")).name
        ext = Path(raw_name).suffix.lower()
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(raw_name).stem).strip("._-") or "qw21"
        stamp = f"{time.strftime('%m%d-%H%M%S')}_{uuid.uuid4().hex[:4]}"
        if ext in (".png", ".jpg", ".jpeg", ".webp"):
            dest = combo_input / f"q21_{stem[:28]}_{stamp}{ext}"
            dest.write_bytes(raw)
        else:
            with Image.open(io.BytesIO(raw)) as im:
                im = im.convert("RGB")
                dest = combo_input / f"q21_{stem[:28]}_{stamp}.png"
                im.save(dest, format="PNG")
        return {"name": dest.name, "size": dest.stat().st_size}

    @router.post("/api/qwen21/run")
    async def qwen21_run(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        check_token(request)
        if not comfy_online():
            raise HTTPException(503, "ComfyUI 未启动（127.0.0.1:8188）")

        task = str(payload.get("task") or "edit").strip().lower()
        seed = int(payload.get("seed") or 0) or (int(time.time() * 1000) % (1 << 30))

        if task == "edit":
            img1 = Path(str(payload.get("image1") or "").strip()).name
            if not img1 or not (combo_input / img1).is_file():
                raise HTTPException(400, "请先上传主图（image1）")
            img2 = Path(str(payload.get("image2") or "").strip()).name if payload.get("image2") else ""
            img3 = Path(str(payload.get("image3") or "").strip()).name if payload.get("image3") else ""
            prompt = str(payload.get("prompt") or "").strip()
            if not prompt:
                raise HTTPException(400, "请填写编辑指令")
            lora_key = str(payload.get("lora_key") or "consist").strip()
            ratio = str(payload.get("ratio") or "auto").strip()
            graph = build_edit_graph(img1, prompt, image2=img2, image3=img3, lora_key=lora_key, ratio=ratio, seed=seed)
            label = f"Qwen2.1 编辑 · {EDIT_LORAS.get(lora_key, ('',0,'编辑'))[2]}"
            summary = prompt
        elif task == "outpaint":
            img = Path(str(payload.get("image") or "").strip()).name
            if not img or not (combo_input / img).is_file():
                raise HTTPException(400, "请先上传需要扩图的原图")
            prompt = str(payload.get("prompt") or "").strip()
            left = int(payload.get("left") or 0)
            right = int(payload.get("right") or 0)
            top = int(payload.get("top") or 0)
            bottom = int(payload.get("bottom") or 0)
            if left + right + top + bottom <= 0:
                raise HTTPException(400, "请至少设置一个方向的扩展百分比")
            graph = build_outpaint_graph(img, prompt=prompt, left=left, right=right, top=top, bottom=bottom, seed=seed)
            label = f"Qwen2.1 扩图 · L{left} R{right} T{top} B{bottom}%"
            summary = prompt or "智能扩图"
        elif task == "remove":
            img = Path(str(payload.get("image") or "").strip()).name
            mask = Path(str(payload.get("mask") or "").strip()).name
            if not img or not (combo_input / img).is_file() or not mask or not (combo_input / mask).is_file():
                raise HTTPException(400, "请先上传图片并涂抹要移除的区域")
            prompt = str(payload.get("prompt") or "移除图像中的绿色区域").strip()
            graph = build_remove_graph(img, mask, prompt=prompt, seed=seed)
            label = "Qwen2.1 万物移除"
            summary = prompt
        elif task == "inpaint":
            img = Path(str(payload.get("image") or "").strip()).name
            mask = Path(str(payload.get("mask") or "").strip()).name
            if not img or not (combo_input / img).is_file() or not mask or not (combo_input / mask).is_file():
                raise HTTPException(400, "请先上传图片并涂抹要重绘的区域")
            prompt = str(payload.get("prompt") or "").strip()
            if not prompt:
                raise HTTPException(400, "请填写局部重绘内容指令")
            ref_img = Path(str(payload.get("ref_image") or "").strip()).name if payload.get("ref_image") else ""
            graph = build_inpaint_graph(img, mask, prompt, ref_image=ref_img, seed=seed)
            label = "Qwen2.1 局部重绘"
            summary = prompt
        elif task == "t2i":
            prompt = str(payload.get("prompt") or "").strip()
            if not prompt:
                raise HTTPException(400, "请填写生图提示词")
            ratio = str(payload.get("ratio") or "9:16").strip()
            graph = build_t2i_graph(prompt, ratio=ratio, seed=seed)
            label = f"Qwen2.1 9步生图 · {ratio}"
            summary = prompt
        else:
            raise HTTPException(400, f"未知模式：{task}")

        try:
            pid = await asyncio.to_thread(M.submit, graph, f"qwen21_{task}")
        except Exception as exc:
            raise HTTPException(502, f"提交 ComfyUI 失败：{exc}") from exc

        jid = f"q21_{uuid.uuid4().hex[:10]}"
        job = {
            "id": jid,
            "pid": pid,
            "task": task,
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

    @router.get("/api/qwen21/jobs")
    async def qwen21_jobs(request: Request, limit: int = 30) -> dict[str, Any]:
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
                if imgs:
                    sf = Path(str(imgs[0].get("subfolder") or "")).as_posix().lstrip("/")
                    fn = Path(str(imgs[0].get("filename") or "")).name
                    fp = (combo_output / sf / fn) if sf else (combo_output / fn)
                    if not fp.is_file():
                        continue
            out.append(row)
        return {"jobs": out}

    @router.get("/api/qwen21/img")
    async def qwen21_img(request: Request, fn: str, sf: str = "") -> FileResponse:
        check_token(request)
        safe_fn = Path(fn).name
        safe_sf = Path(sf).as_posix().lstrip("/") if sf else ""
        if ".." in safe_sf.split("/"):
            raise HTTPException(400, "非法路径")
        target = (combo_output / safe_sf / safe_fn) if safe_sf else (combo_output / safe_fn)
        if not target.is_file():
            raise HTTPException(404, "图片不存在")
        return FileResponse(target)

    @router.get("/api/qwen21/input-img")
    async def qwen21_input_img(request: Request, name: str) -> FileResponse:
        check_token(request)
        target = combo_input / Path(name).name
        if not target.is_file():
            raise HTTPException(404, "输入图不存在")
        return FileResponse(target)

    # ---------------- 内置角色脸库 / 服装库 / 姿势库（ai-pose-gallery-zh）

    ASSET_ROOT = combo_input.parent / "custom_nodes" / "ai-pose-gallery-zh"
    _asset_cache: dict[str, list[dict[str, Any]]] = {}

    def _load_asset_catalog(kind: str) -> list[dict[str, Any]]:
        if kind in _asset_cache:
            return _asset_cache[kind]
        file_map = {
            "portrait": ASSET_ROOT / "data" / "portrait-zh.json",
            "costume": ASSET_ROOT / "data" / "costume-zh.json",
            "pose": ASSET_ROOT / "data" / "pose-zh.json",
        }
        fp = file_map.get(kind)
        if not fp or not fp.is_file():
            return []
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            return []
        items: list[dict[str, Any]] = []
        for row in raw if isinstance(raw, list) else []:
            orig = str(row.get("原图") or "").strip()
            thumb = str(row.get("缩略图") or orig).strip()
            if not orig:
                continue
            if kind == "portrait":
                title = str(row.get("标题") or row.get("发型名称") or row.get("id") or "")
                cat = str(row.get("发长") or "").strip()
                cat2 = str(row.get("分区") or "").strip()
                cat3 = ""
                sub = f"{cat} · {cat2}".strip(" ·")
                hot = (2 if row.get("精选") else 0) + (1 if row.get("热门") else 0)
            elif kind == "costume":
                title = str(row.get("服装名称") or row.get("id") or "")
                cat = str(row.get("分类") or "").strip()
                cat2 = ""
                cat3 = ""
                sub = cat
                hot = 0
            else:
                title = str(row.get("姿势名称") or row.get("id") or "")
                cat = str(row.get("体系") or "").strip()
                cat2 = str(row.get("分类") or "").strip()
                cat3 = str(row.get("角度") or "").strip()
                sub = f"{cat} · {cat2} · {cat3}".strip(" ·")
                hot = 0
            items.append({
                "id": str(row.get("id") or ""),
                "title": title,
                "cat": cat,
                "cat2": cat2,
                "cat3": cat3,
                "sub": sub,
                "hot": hot,
                "search": str(row.get("检索") or f"{title} {sub}").lower(),
                "thumb": thumb,
                "orig": orig,
            })
        if kind == "portrait":
            items.sort(key=lambda x: (-x["hot"], x["id"]))
        _asset_cache[kind] = items
        return items

    @router.get("/api/assets/list")
    async def assets_list(
        request: Request,
        kind: str = "portrait",
        cat: str = "",
        cat2: str = "",
        cat3: str = "",
        q: str = "",
        offset: int = 0,
        limit: int = 48,
    ) -> dict[str, Any]:
        check_token(request)
        kind = kind.strip().lower()
        if kind not in ("portrait", "costume", "pose"):
            raise HTTPException(400, "未知资产库类型")
        all_items = await asyncio.to_thread(_load_asset_catalog, kind)
        c1 = cat.strip()
        c2 = cat2.strip()
        c3 = cat3.strip()

        c1_counts: dict[str, int] = {}
        for x in all_items:
            if x["cat"]:
                c1_counts[x["cat"]] = c1_counts.get(x["cat"], 0) + 1
        cats = [{"name": k, "count": v} for k, v in sorted(c1_counts.items(), key=lambda kv: -kv[1])]

        after_c1 = [x for x in all_items if x["cat"] == c1] if c1 else all_items
        c2_counts: dict[str, int] = {}
        c3_counts: dict[str, int] = {}
        for x in after_c1:
            if x["cat2"]:
                c2_counts[x["cat2"]] = c2_counts.get(x["cat2"], 0) + 1
            if x["cat3"]:
                c3_counts[x["cat3"]] = c3_counts.get(x["cat3"], 0) + 1
        cats2 = [{"name": k, "count": v} for k, v in sorted(c2_counts.items(), key=lambda kv: -kv[1])]
        cats3 = [{"name": k, "count": v} for k, v in sorted(c3_counts.items(), key=lambda kv: -kv[1])]

        items = after_c1
        if c2:
            items = [x for x in items if x["cat2"] == c2]
        if c3:
            items = [x for x in items if x["cat3"] == c3]
        kw = q.strip().lower()
        if kw:
            parts = [p for p in kw.split() if p]
            items = [x for x in items if all(p in x["search"] for p in parts)]
        total = len(items)
        off = max(0, int(offset))
        lim = max(1, min(120, int(limit)))
        page = [
            {
                "id": x["id"],
                "title": x["title"],
                "sub": x["sub"],
                "orig": x["orig"],
                "thumb": "/api/assets/thumb?" + urllib.parse.urlencode({"rel": x["thumb"]}),
            }
            for x in items[off:off + lim]
        ]
        return {
            "total": total,
            "offset": off,
            "has_more": off + lim < total,
            "cats": cats,
            "cats2": cats2,
            "cats3": cats3,
            "items": page,
        }

    @router.get("/api/assets/thumb")
    async def assets_thumb(request: Request, rel: str) -> FileResponse:
        check_token(request)
        clean = Path(rel).as_posix().lstrip("/")
        if ".." in clean.split("/"):
            raise HTTPException(400, "非法路径")
        target = ASSET_ROOT / clean
        if not target.is_file():
            raise HTTPException(404, "缩略图不存在")
        mt_map = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
        return FileResponse(
            target,
            media_type=mt_map.get(target.suffix.lower()),
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.post("/api/assets/stage")
    async def assets_stage(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """将角色脸库/服装库/姿势库原图复制到 ComfyUI input 目录（webp 自动转 png 兼容全部节点）。"""
        check_token(request)
        rel = Path(str(payload.get("rel") or "")).as_posix().lstrip("/")
        if not rel or ".." in rel.split("/"):
            raise HTTPException(400, "非法路径")
        src = ASSET_ROOT / rel
        if not src.is_file():
            raise HTTPException(404, "资产文件不存在")
        combo_input.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", src.stem).strip("._-") or "asset"
        stamp = f"{time.strftime('%m%d-%H%M%S')}_{uuid.uuid4().hex[:4]}"
        if src.suffix.lower() in (".png", ".jpg", ".jpeg"):
            dest = combo_input / f"lib_{stem[:28]}_{stamp}{src.suffix.lower()}"
            dest.write_bytes(src.read_bytes())
        else:
            with Image.open(src) as im:
                im = im.convert("RGB")
                dest = combo_input / f"lib_{stem[:28]}_{stamp}.png"
                im.save(dest, format="PNG")
        return {"image": dest.name, "preview_url": "/api/qwen21/input-img?" + urllib.parse.urlencode({"name": dest.name})}

    return router
