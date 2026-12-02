"""MiniMax-H3 视频核心：仅保留吃猪侠两套 Hybrid 融合工作流。

1. czx_twopass（吃猪侠二采 8+8 · 虚空折叠流）：
   minimax_h3_hybrid_fl2va_ref2va_b25-49-int8 + ref2v_turbo_8step(1.0) + SageAttention
   → 0.67x 一采 8 步 (beta/16 + SplitSigmas(8) + er_sde)
   → MiniMaxH3LatentUpscaleWithModel (minimax_h3_latent_upscaler_3d_bf16 1.5x 潜空间放大)
   → 目标画幅二采 8 步 (er_sde) → 音视频解码输出 mp4。

2. czx_single（吃猪侠融合单采 10步 · 无损融合流）：
   minimax_h3_hybrid_fl2va_ref2va_b25-49-int8 + ref2v_turbo_8step(0.75)
   + comfy kitchen attention + BlockSparseAttention(sol-attn, tau=1.3)
   → 10 步高密度 ManualSigmas + er_sde → 音视频解码输出 mp4。
"""
from __future__ import annotations

import json
import random
from typing import Any

import mj_core as M

UNET_HYBRID = "minimax_h3_hybrid_fl2va_ref2va_b25-49-int8.safetensors"
CLIP = "qwen3vl_32b_minimax_h3_ultra_uncensored_heretic_int8_convrot.safetensors"
VAE_VIDEO = "minimax_h3_video_vae_int8_convrot.safetensors"
VAE_VIDEO_FP16 = "minimax_h3_video_vae_fp16.safetensors"
VAE_AUDIO = "minimax_h3_audio_vae_fp32.safetensors"
LORA_TURBO_8 = "minimax_h3\\minimax_h3_ref2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors"
LORA_CINEMA = "H3\\H3电影感去油V0.3.safetensors"
UPSCALER_3D = "minimax_h3_latent_upscaler_3d_bf16.safetensors"
SINGLE_SIGMAS = "1, .9882, .973, .9524, .9231, .878, .8, .6316, .4737, .1579, 0"
BIONIC_SIGMAS = "1, 0.99, 0.975, 0.95, 0.915, 0.87, 0.81, 0.735, 0.645, 0.545, 0.435, 0.325, 0.22, 0.13, 0.055, 0"
FPS = 24


def length_for(seconds: float) -> int:
    """H3 的帧数要满足 17k+5 的节奏；按官方公式取整。"""
    n = max(5, round(float(seconds) * FPS))
    return n + (5 - (n % 17)) % 17


def _attach_cinema_lora(g: dict[str, Any], model_ref: list[Any], cinema_lora: float,
                        node_id: str = "30") -> list[Any]:
    """可选挂载 H3电影感去油V0.3 LoRA（strength <= 0 时跳过）。"""
    w = float(cinema_lora or 0.0)
    if w > 0.0:
        g[node_id] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": model_ref, "lora_name": LORA_CINEMA, "strength_model": w},
        }
        return [node_id, 0]
    return model_ref


def _attach_refs(g: dict[str, Any], ref_images: list[str], cond_inputs: dict[str, Any]) -> None:
    for i, name in enumerate(ref_images[:6]):
        nid = f"r{i}"
        g[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
        cond_inputs[f"ref_images.ref_image_{i}"] = [nid, 0]


def build_czx_twopass_graph(
    ref_images: list[str],
    prompt: str,
    *,
    width: int = 768,
    height: int = 1344,
    seconds: float = 5.0,
    seed: int = 0,
    ref_size: str = "match",
    prefix: str = "video/h3_czx_2p",
    cinema_lora: float = 0.0,
) -> dict[str, Any]:
    """吃猪侠二采 8+8（虚空折叠流）：Hybrid 底模 + 8步Turbo(1.0) + 一采8步 → 3D潜空间1.5x放大 → 二采8步。"""
    seed = int(seed) if seed else random.randint(1, 1 << 40)
    length = length_for(seconds)
    rsize = "max" if str(ref_size or "").strip().lower() == "max" else "match"
    target_w = max(256, int(width) // 32 * 32)
    target_h = max(256, int(height) // 32 * 32)
    # 一采按约 1/1.5 的尺寸起算（32 对齐），经 3D 潜空间 1.5x 放大正好落到目标分辨率
    low_w = max(256, round(target_w / 1.5 / 32) * 32)
    low_h = max(256, round(target_h / 1.5 / 32) * 32)

    g: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET_HYBRID, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP, "type": "minimax", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_VIDEO}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_AUDIO}},
    }
    m_ref: list[Any] = ["1", 0]
    m_ref = _attach_cinema_lora(g, m_ref, cinema_lora, node_id="30")
    g["5"] = {"class_type": "MiniMaxH3MemoryEfficientSageAttentionPatch", "inputs": {"model": m_ref}}
    g["6"] = {
        "class_type": "LoraLoaderModelOnly",
        "inputs": {"model": ["5", 0], "lora_name": LORA_TURBO_8, "strength_model": 1.0},
    }

    ref_inputs: dict[str, Any] = {
        "clip": ["2", 0],
        "vae": ["3", 0],
        "audio_vae": ["4", 0],
        "prompt": prompt,
        "width": low_w,
        "height": low_h,
        "length": length,
        "ref_image_size": rsize,
    }
    _attach_refs(g, ref_images, ref_inputs)
    g["7"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": ref_inputs}

    g["8"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "er_sde"}}
    g["9"] = {
        "class_type": "BasicScheduler",
        "inputs": {"model": ["6", 0], "scheduler": "beta", "steps": 16, "denoise": 1.0},
    }
    g["10"] = {"class_type": "SplitSigmas", "inputs": {"sigmas": ["9", 0], "step": 8}}
    g["11"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["12"] = {"class_type": "BasicGuider", "inputs": {"model": ["6", 0], "conditioning": ["7", 0]}}

    # 一采：前 8 步，取 denoised_output (slot 1) 送入 3D 潜空间放大
    g["13"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {
            "noise": ["11", 0],
            "guider": ["12", 0],
            "sampler": ["8", 0],
            "sigmas": ["10", 0],
            "latent_image": ["7", 1],
        },
    }
    g["14"] = {"class_type": "LatentUpscaleModelLoader", "inputs": {"model_name": UPSCALER_3D}}
    g["15"] = {
        "class_type": "MiniMaxH3LatentUpscaleWithModel",
        "inputs": {
            "model": ["14", 0],
            "samples": ["13", 1],
            "width": target_w,
            "height": target_h,
        },
    }
    # 二采：后 8 步，在目标画幅精修
    g["16"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {
            "noise": ["11", 0],
            "guider": ["12", 0],
            "sampler": ["8", 0],
            "sigmas": ["10", 1],
            "latent_image": ["15", 0],
        },
    }
    g["17"] = {"class_type": "VAEDecode", "inputs": {"samples": ["16", 0], "vae": ["3", 0]}}
    g["18"] = {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["16", 0], "vae": ["4", 0]}}
    g["19"] = {"class_type": "CreateVideo", "inputs": {"images": ["17", 0], "audio": ["18", 0], "fps": FPS}}
    g["20"] = {
        "class_type": "SaveVideo",
        "inputs": {"video": ["19", 0], "filename_prefix": prefix, "format": "mp4", "codec": "h264"},
    }
    return g


def build_czx_single_graph(
    ref_images: list[str],
    prompt: str,
    *,
    width: int = 768,
    height: int = 1344,
    seconds: float = 5.0,
    seed: int = 0,
    ref_size: str = "match",
    prefix: str = "video/h3_czx_1p",
    sigmas: str = SINGLE_SIGMAS,
    cinema_lora: float = 0.0,
) -> dict[str, Any]:
    """吃猪侠融合单采 10步（无损融合流）：Hybrid 底模 + 8步Turbo(0.75) + sol-attn + 10步 ManualSigmas + er_sde。"""
    seed = int(seed) if seed else random.randint(1, 1 << 40)
    length = length_for(seconds)
    rsize = "max" if str(ref_size or "").strip().lower() == "max" else "match"
    target_w = max(256, int(width) // 32 * 32)
    target_h = max(256, int(height) // 32 * 32)

    g: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET_HYBRID, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP, "type": "minimax", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_VIDEO}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_AUDIO}},
        "5": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": ["1", 0], "lora_name": LORA_TURBO_8, "strength_model": 0.75},
        },
    }
    m_ref = _attach_cinema_lora(g, ["5", 0], cinema_lora, node_id="30")
    g["6"] = {
        "class_type": "ModelAttentionBackend",
        "inputs": {"model": m_ref, "attention": "comfy kitchen attention"},
    }
    g["7"] = {
        "class_type": "BlockSparseAttention",
        "inputs": {
            "model": ["6", 0],
            "selection": "sol-attn",
            "selection.tau": 1.3,
            "start_percent": 0.2,
            "end_percent": 1.0,
            "dense_blocks": "",
            "min_tokens": 12288,
            "extra_tokens": 256,
            "sink_conditioning": "exact_kv_and_rows",
            "verbose": False,
        },
    }

    ref_inputs: dict[str, Any] = {
        "clip": ["2", 0],
        "vae": ["3", 0],
        "audio_vae": ["4", 0],
        "prompt": prompt,
        "width": target_w,
        "height": target_h,
        "length": length,
        "ref_image_size": rsize,
    }
    _attach_refs(g, ref_images, ref_inputs)
    g["8"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": ref_inputs}
    g["9"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "er_sde"}}
    g["10"] = {"class_type": "ManualSigmas", "inputs": {"sigmas": sigmas or SINGLE_SIGMAS}}
    g["11"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["12"] = {"class_type": "BasicGuider", "inputs": {"model": ["7", 0], "conditioning": ["8", 0]}}
    g["13"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {
            "noise": ["11", 0],
            "guider": ["12", 0],
            "sampler": ["9", 0],
            "sigmas": ["10", 0],
            "latent_image": ["8", 1],
        },
    }
    g["14"] = {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": ["3", 0]}}
    g["15"] = {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["13", 0], "vae": ["4", 0]}}
    g["16"] = {"class_type": "CreateVideo", "inputs": {"images": ["14", 0], "audio": ["15", 0], "fps": FPS}}
    g["17"] = {
        "class_type": "SaveVideo",
        "inputs": {"video": ["16", 0], "filename_prefix": prefix, "format": "mp4", "codec": "h264"},
    }
    return g


def build_czx_bionic_graph(
    ref_images: list[str],
    prompt: str,
    *,
    width: int = 768,
    height: int = 1344,
    seconds: float = 5.0,
    seed: int = 0,
    ref_size: str = "match",
    prefix: str = "video/h3_czx_15s",
    sigmas: str = BIONIC_SIGMAS,
    cinema_lora: float = 0.0,
) -> dict[str, Any]:
    """吃猪侠天阶遵循度仿生流 15步（终章/SD2.5仿生流）：Hybrid 融合底模 + 0加速LoRA + fp16 VAE + sol-attn + 15步 ManualSigmas + er_sde。"""
    seed = int(seed) if seed else random.randint(1, 1 << 40)
    length = length_for(seconds)
    rsize = "max" if str(ref_size or "").strip().lower() == "max" else "match"
    target_w = max(256, int(width) // 32 * 32)
    target_h = max(256, int(height) // 32 * 32)

    g: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET_HYBRID, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP, "type": "minimax", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_VIDEO_FP16}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_AUDIO}},
    }
    m_ref = _attach_cinema_lora(g, ["1", 0], cinema_lora, node_id="30")
    g["5"] = {
        "class_type": "ModelAttentionBackend",
        "inputs": {"model": m_ref, "attention": "comfy kitchen attention"},
    }
    g["6"] = {
        "class_type": "BlockSparseAttention",
        "inputs": {
            "model": ["5", 0],
            "selection": "sol-attn",
            "selection.tau": 1.3,
            "start_percent": 0.2,
            "end_percent": 1.0,
            "dense_blocks": "",
            "min_tokens": 12288,
            "extra_tokens": 256,
            "sink_conditioning": "exact_kv_and_rows",
            "verbose": False,
        },
    }

    ref_inputs: dict[str, Any] = {
        "clip": ["2", 0],
        "vae": ["3", 0],
        "audio_vae": ["4", 0],
        "prompt": prompt,
        "width": target_w,
        "height": target_h,
        "length": length,
        "ref_image_size": rsize,
    }
    _attach_refs(g, ref_images, ref_inputs)
    g["7"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": ref_inputs}
    g["8"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "er_sde"}}
    g["9"] = {"class_type": "ManualSigmas", "inputs": {"sigmas": sigmas or BIONIC_SIGMAS}}
    g["10"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["11"] = {"class_type": "BasicGuider", "inputs": {"model": ["6", 0], "conditioning": ["7", 0]}}
    g["12"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {
            "noise": ["10", 0],
            "guider": ["11", 0],
            "sampler": ["8", 0],
            "sigmas": ["9", 0],
            "latent_image": ["7", 1],
        },
    }
    g["13"] = {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["3", 0]}}
    g["14"] = {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["12", 0], "vae": ["4", 0]}}
    g["15"] = {"class_type": "CreateVideo", "inputs": {"images": ["13", 0], "audio": ["14", 0], "fps": FPS}}
    g["16"] = {
        "class_type": "SaveVideo",
        "inputs": {"video": ["15", 0], "filename_prefix": prefix, "format": "mp4", "codec": "h264"},
    }
    return g


def start_ref(
    ref_images: list[str],
    prompt: str,
    *,
    width: int = 768,
    height: int = 1344,
    seconds: float = 5.0,
    seed: int = 0,
    ref_size: str = "match",
    engine: str = "czx_twopass",
    cinema_lora: float = 0.0,
    **_ignored: Any,
) -> str:
    eng = (engine or "czx_twopass").strip().lower()
    if eng in ("czx_bionic", "bionic", "prog_czx"):
        return M.submit(
            build_czx_bionic_graph(
                ref_images, prompt,
                width=width, height=height, seconds=seconds, seed=seed,
                ref_size=ref_size, cinema_lora=cinema_lora,
            ),
            "h3-czx-15s",
        )
    if eng in ("czx_single", "single", "fast"):
        return M.submit(
            build_czx_single_graph(
                ref_images, prompt,
                width=width, height=height, seconds=seconds, seed=seed,
                ref_size=ref_size, cinema_lora=cinema_lora,
            ),
            "h3-czx-1p",
        )
    return M.submit(
        build_czx_twopass_graph(
            ref_images, prompt,
            width=width, height=height, seconds=seconds, seed=seed,
            ref_size=ref_size, cinema_lora=cinema_lora,
        ),
        "h3-czx-2p",
    )


def start(
    image: str,
    prompt: str,
    *,
    width: int = 768,
    height: int = 1344,
    seconds: float = 5.0,
    seed: int = 0,
    ref_size: str = "match",
    engine: str = "czx_twopass",
    cinema_lora: float = 0.0,
    **kw: Any,
) -> str:
    """兼容单图入口：统一走吃猪侠 Hybrid 工作流。"""
    return start_ref(
        [image], prompt,
        width=width, height=height, seconds=seconds, seed=seed,
        ref_size=ref_size, engine=engine, cinema_lora=cinema_lora, **kw,
    )


def status(pid: str) -> dict[str, Any]:
    rec = M.history(pid)
    if not rec:
        return {"status": "running"}
    st = (rec.get("status") or {}).get("status_str")
    if st == "error":
        return {"status": "error", "error": json.dumps(rec.get("status"), ensure_ascii=False)[:400]}
    vids = []
    for out in (rec.get("outputs") or {}).values():
        for key in ("images", "gifs", "videos"):
            for it in out.get(key) or []:
                if str(it.get("filename", "")).lower().endswith((".mp4", ".webm", ".mov")):
                    vids.append({
                        "filename": it["filename"],
                        "subfolder": it.get("subfolder", ""),
                        "type": it.get("type", "output"),
                    })
    if not vids:
        return {"status": "running"}
    return {"status": "done", "videos": vids}
