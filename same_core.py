"""同人四组（参考图 · Qwen Edit）：一张参考图 → 4 张同角色不同背景。"""
from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any

import mj_core as M

import paths_cfg as _pc

WILD = _pc.COMFY_CUSTOM_NODES / "ComfyUI-Easy-Use" / "wildcards"
UNET = "qwen_image_edit_2511_fp8_fix_by_FeiHou.safetensors"
UNET_FAST = ("qwen_image_edit\\qwen_image_edit_2511_fp8_e4m3fn_scaled_lightning_comfyui_4steps_v1.0"
             ".safetensors")
CLIP = "qwen_2.5_vl_7b_fp8_scaled.safetensors"
VAE = "qwen_image_vae.safetensors"

OUTDOOR = ["grassland", "beach", "city street", "rooftop", "forest", "desert", "snowfield",
           "harbor", "flower field", "courtyard", "mountain trail", "seaside cliff"]
INDOOR = ["bedroom", "classroom", "library", "cafe", "kitchen", "bathroom", "studio",
          "office", "gallery", "greenhouse"]


def _lines(name: str) -> list[str]:
    p = WILD / name
    try:
        out = [ln.strip() for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines()]
    except OSError:
        return []
    return [ln for ln in out if ln and not ln.startswith("#")]


def _pick(pool: list[str], fallback: list[str]) -> str:
    src = pool or fallback
    return random.choice(src) if src else ""


def make_prompts(constraint: str = "全部室外，避免室内重复", n: int = 4,
                 artist: str = "") -> list[str]:
    """按模板拼 4 条编辑指令；约束里提到“室外”就避开室内场景。"""
    env_pool = _lines("pg_environment.txt")
    want_outdoor = "室外" in (constraint or "")
    if want_outdoor:
        env_pool = [e for e in env_pool if e.lower() in OUTDOOR] or OUTDOOR[:]
    elif "室内" in (constraint or ""):
        env_pool = [e for e in env_pool if e.lower() in INDOOR] or INDOOR[:]

    pose_pool = _lines("pg_pose.txt")
    cloth_pool = _lines("pg_clothing.txt")
    light_pool = _lines("pg_lighting.txt")
    cam_pool = _lines("pg_camera.txt")

    used_env: set[str] = set()
    out: list[str] = []
    for _ in range(n):
        env = ""
        for _try in range(12):
            cand = _pick(env_pool, OUTDOOR if want_outdoor else INDOOR)
            if cand and cand not in used_env:
                env = cand
                break
        if not env:
            env = _pick(env_pool, OUTDOOR if want_outdoor else INDOOR)
        used_env.add(env)
        pose = _pick(pose_pool, ["standing", "sitting"])
        cloth = _pick(cloth_pool, ["casual outfit"])
        light = _pick(light_pool, ["soft daylight"])
        cam = _pick(cam_pool, ["medium shot"])
        line = f"同一人物，改为{env}，{pose}，穿{cloth}，{light}，{cam}"
        if constraint:
            line += f"。约束：{constraint}"
        out.append(line)
    artist = (artist or "").strip()
    if artist:
        out = [f"{artist}, {t}" for t in out]
    return out


def build_graph(image: str, prompts: list[str], *, fast: bool = False,
                prefix: str = "mj_api/same4") -> dict[str, Any]:
    """image = ComfyUI input 目录里的文件名；prompts 长度 1–4。"""
    prompts = (prompts or [""])[:4]
    steps = 4 if fast else 20
    cfg = 1.0 if fast else 2.5
    g: dict[str, Any] = {
        "1": {"class_type": "LoadImage", "inputs": {"image": image}},
        "2": {"class_type": "ImageScaleToTotalPixels",
              "inputs": {"image": ["1", 0], "upscale_method": "lanczos",
                         "megapixels": 1.0, "resolution_steps": 8}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "4": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": CLIP, "type": "qwen_image", "device": "default"}},
        "5": {"class_type": "UNETLoader",
              "inputs": {"unet_name": (UNET_FAST if fast else UNET), "weight_dtype": "default"}},
        "6": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["5", 0], "shift": 3.1,
                                                               "sampling": "flow"}},
        "7": {"class_type": "CFGNorm", "inputs": {"model": ["6", 0], "strength": 1, "pre_cfg": False}},
        "8": {"class_type": "VAEEncode", "inputs": {"pixels": ["2", 0], "vae": ["3", 0]}},
        # 负向：空提示 + 参考图
        "10": {"class_type": "TextEncodeQwenImageEditPlus",
               "inputs": {"clip": ["4", 0], "vae": ["3", 0], "image1": ["2", 0], "prompt": ""}},
        "11": {"class_type": "FluxKontextMultiReferenceLatentMethod",
               "inputs": {"conditioning": ["10", 0], "reference_latents_method": "index_timestep_zero"}},
    }
    for i, text in enumerate(prompts):
        enc, ref, ks, dec, save = f"2{i}", f"3{i}", f"4{i}", f"5{i}", f"6{i}"
        g[enc] = {"class_type": "TextEncodeQwenImageEditPlus",
                  "inputs": {"clip": ["4", 0], "vae": ["3", 0], "image1": ["2", 0], "prompt": text}}
        g[ref] = {"class_type": "FluxKontextMultiReferenceLatentMethod",
                  "inputs": {"conditioning": [enc, 0], "reference_latents_method": "index_timestep_zero"}}
        g[ks] = {"class_type": "KSampler",
                 "inputs": {"model": ["7", 0], "positive": [ref, 0], "negative": ["11", 0],
                            "latent_image": ["8", 0],
                            "seed": random.randint(1, 1 << 40),
                            "steps": steps, "cfg": cfg, "sampler_name": "euler",
                            "scheduler": "simple", "denoise": 1.0}}
        g[dec] = {"class_type": "VAEDecode", "inputs": {"samples": [ks, 0], "vae": ["3", 0]}}
        g[save] = {"class_type": "SaveImage",
                   "inputs": {"images": [dec, 0], "filename_prefix": f"{prefix}_{i + 1}"}}
    return g


def start(image: str, prompts: list[str], *, fast: bool = False) -> str:
    return M.submit(build_graph(image, prompts, fast=fast), "same4")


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
