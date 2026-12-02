"""Centralized path resolution for Anima Studio (open-source edition).

All local ComfyUI paths are resolved from config.json (`comfyui_dir` or `output_dir`)
or the ANIMA_COMFYUI_DIR environment variable — zero hardcoded drive letters.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"


def _read_cfg() -> dict:
    try:
        if CONFIG_PATH.is_file():
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def get_comfyui_dir() -> Path:
    env_dir = (os.environ.get("ANIMA_COMFYUI_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    cfg = _read_cfg()
    cdir = str(cfg.get("comfyui_dir") or "").strip()
    if cdir:
        return Path(cdir)
    out_dir = str(cfg.get("output_dir") or "").strip()
    if out_dir:
        p = Path(out_dir)
        return p.parent if p.name.lower() == "output" else p
    return HERE / "ComfyUI"


COMFYUI_DIR = get_comfyui_dir()
COMFY_OUTPUT = COMFYUI_DIR / "output"
COMFY_INPUT = COMFYUI_DIR / "input"
COMFY_DIFFUSION_MODELS = COMFYUI_DIR / "models" / "diffusion_models"
COMFY_CUSTOM_NODES = COMFYUI_DIR / "custom_nodes"
PROMPTS_DIR = HERE / "prompts"
