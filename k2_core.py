"""K2 漫转真（Krea2 Anything2Real V3）：动漫图 -> 真人照片。

对应面板工作流 `02_图像编辑\▶▷K2-漫转真Anything2Real-V3(目前最佳方案).json`：
LoadImage → 1.5MP 缩放 → Easy_QwenEdit2509 出条件与 latent → Krea2 8 步出图
→ ×1.2 再编码 → 4 步 er_sde/denoise 0.18 精修 → 保存。
"""
from __future__ import annotations

import json
import time
from typing import Any

import mj_core as M

PROMPT_DEFAULT = ("transform the image to a realistic photograph. Keep the person's clothing unchanged: same garments, same coverage, do not remove, open or shorten any clothing.")
SYS_DEFAULT = (
    "Describe the key features of the input image (color, shape, size, texture, objects, "
    "background), then explain how the user's text instruction should alter or modify the image. "
    "Generate a new image that meets the user's requirements while maintaining consistency with the "
    "original input where appropriate."
)
UNET = "Krea2\\krea2_turbo_int8_convrot.safetensors"
LORA = "Krea2-功能\\Krea2_Anything2RealCharacters-V3.safetensors"
CLIP = "qwen3vl_4b_fp8_scaled.safetensors"
VAE = "qwen_image_vae.safetensors"


def build_graph(image: str, prompt: str = PROMPT_DEFAULT, *, mp: float = 1.5,
                seed: int = 0, prefix: str = "mj_api/k2real",
                unet: str | None = None, steps: int = 8, cfg: float = 1.0,
                refine_steps: int = 4, refine_denoise: float = 0.18) -> dict[str, Any]:
    """image = ComfyUI input 目录里的文件名。"""
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": image}},
        "2": {"class_type": "ImageScaleToTotalPixels",
              "inputs": {"image": ["1", 0], "upscale_method": "lanczos",
                         "megapixels": float(mp), "resolution_steps": 8}},
        "3": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": CLIP, "type": "krea2", "device": "default"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "5": {"class_type": "UNETLoader", "inputs": {"unet_name": (unet or UNET),
                                                    "weight_dtype": "default"}},
        "6": {"class_type": "LoraLoaderModelOnly",
              "inputs": {"model": ["5", 0], "lora_name": LORA, "strength_model": 1.0}},
        "7": {"class_type": "Krea2OstrisEditModelPatch",
              "inputs": {"model": ["6", 0], "kv_cache": True}},
        "8": {"class_type": "Easy_QwenEdit2509",
              "inputs": {"clip": ["3", 0], "vae": ["4", 0],
                         "image1": ["2", 0], "latent_image": ["2", 0],
                         "auto_resize": "crop", "vl_size": 384,
                         "prompt": prompt, "system_prompt": SYS_DEFAULT}},
        "9": {"class_type": "FluxKontextMultiReferenceLatentMethod",
              "inputs": {"conditioning": ["8", 0], "reference_latents_method": "index_timestep_zero"}},
        "10": {"class_type": "FluxKontextMultiReferenceLatentMethod",
               "inputs": {"conditioning": ["8", 1], "reference_latents_method": "index_timestep_zero"}},
        "11": {"class_type": "KSampler",
               "inputs": {"model": ["7", 0], "positive": ["9", 0], "negative": ["10", 0],
                          "latent_image": ["8", 2], "seed": seed,
                          "steps": max(2, int(steps)), "cfg": float(cfg),
                          "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "12": {"class_type": "VAEDecode", "inputs": {"samples": ["11", 0], "vae": ["4", 0]}},
        "13": {"class_type": "ImageScaleBy",
               "inputs": {"image": ["12", 0], "upscale_method": "lanczos", "scale_by": 1.2}},
        "14": {"class_type": "VAEEncode", "inputs": {"pixels": ["13", 0], "vae": ["4", 0]}},
        "15": {"class_type": "KSampler",
               "inputs": {"model": ["7", 0], "positive": ["9", 0], "negative": ["10", 0],
                          "latent_image": ["14", 0], "seed": seed,
                          "steps": max(2, int(refine_steps)), "cfg": float(cfg),
                          "sampler_name": "er_sde", "scheduler": "simple",
                          "denoise": float(refine_denoise)}},
        "16": {"class_type": "VAEDecode", "inputs": {"samples": ["15", 0], "vae": ["4", 0]}},
        "17": {"class_type": "SaveImage",
               "inputs": {"images": ["16", 0], "filename_prefix": prefix}},
    }


def start(image: str, prompt: str = PROMPT_DEFAULT, *, mp: float = 1.5, seed: int = 0,
          unet: str | None = None, steps: int = 8, cfg: float = 1.0,
          refine_steps: int = 4, refine_denoise: float = 0.18) -> str:
    """提交任务，返回 ComfyUI 的 prompt_id。"""
    return M.submit(build_graph(image, prompt, mp=mp, seed=seed, unet=unet, steps=steps, cfg=cfg,
                                refine_steps=refine_steps, refine_denoise=refine_denoise), "k2real")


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


def second_graph(image: str, prompt: str, *, denoise: float = 0.4, mp: float = 1.5,
                 model: str = "krea-2-turbo.safetensors", steps: int = 8, cfg: float = 1.0,
                 loras: list | None = None, seed: int = 0,
                 prefix: str = "mj_api/k2second") -> dict[str, Any]:
    """MJ 4.5 同源工作流的“后半段”二采：Krea2 + 三条电影感 LoRA + KSamplerAdvanced 续跑。

    denoise 换算成 start_at_step：start = steps - round(steps*denoise)。
    """
    seed = int(seed) if seed else int(time.time() * 1000) % (1 << 30)
    steps = max(2, int(steps))
    start_at = max(0, min(steps - 1, steps - max(1, round(steps * float(denoise)))))
    loras = loras or [
        ["Krea2-电影感\\KR2-电影胶片2-TJFilmStyleKrea2_V2.safetensors", 0.9],
        ["Krea2-电影感\\krea2-Cc-MJ-影视柔光.safetensors", 0.3],
        ["Krea2-电影感\\krea2-Cc-MJ-风格滤镜.safetensors", 0.5],
    ]
    g: dict[str, Any] = {
        "900": {"class_type": "LoadImage", "inputs": {"image": image}},
        "901": {"class_type": "ImageScaleToTotalPixels",
                "inputs": {"image": ["900", 0], "upscale_method": "lanczos",
                           "megapixels": float(mp), "resolution_steps": 8}},
        "902": {"class_type": "CLIPLoader",
                "inputs": {"clip_name": CLIP, "type": "krea2", "device": "default"}},
        "903": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "904": {"class_type": "UNETLoader", "inputs": {"unet_name": model, "weight_dtype": "default"}},
    }
    link: list[Any] = ["904", 0]
    for i, (name, strength) in enumerate(loras):
        nid = f"93{i}"
        g[nid] = {"class_type": "LoraLoaderModelOnly",
                  "inputs": {"model": link, "lora_name": name, "strength_model": float(strength)}}
        link = [nid, 0]
    g["908"] = {"class_type": "CLIPTextEncode",
                "inputs": {"clip": ["902", 0], "text": prompt or ""}}
    g["909"] = {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["908", 0]}}
    g["910"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["901", 0], "vae": ["903", 0]}}
    g["911"] = {"class_type": "KSamplerAdvanced",
                "inputs": {"model": link, "positive": ["908", 0], "negative": ["909", 0],
                           "latent_image": ["910", 0], "add_noise": "enable", "noise_seed": seed,
                           "steps": steps, "cfg": float(cfg), "sampler_name": "er_sde",
                           "scheduler": "beta", "start_at_step": start_at, "end_at_step": 10000,
                           "return_with_leftover_noise": "disable"}}
    g["912"] = {"class_type": "VAEDecode", "inputs": {"samples": ["911", 0], "vae": ["903", 0]}}
    g["913"] = {"class_type": "ImageScaleToTotalPixels",
                "inputs": {"image": ["912", 0], "upscale_method": "lanczos",
                           "megapixels": 2.0, "resolution_steps": 8}}
    g["914"] = {"class_type": "SaveImage", "inputs": {"images": ["913", 0], "filename_prefix": prefix}}
    return g


def second_start(image: str, prompt: str = "", *, denoise: float = 0.4, mp: float = 1.5,
                 model: str | None = None, steps: int | None = None, cfg: float | None = None,
                 loras: list | None = None, seed: int = 0) -> str:
    """提交二采任务，返回 ComfyUI prompt_id。"""
    import mj_core as _M
    model = model or _M.DEFAULT_KREA
    preset = _M.krea_preset(model)
    g = second_graph(image, prompt, denoise=denoise, mp=mp, model=model,
                     steps=int(steps or preset["steps"]), cfg=float(cfg or preset["cfg"]),
                     loras=loras, seed=seed)
    return _M.submit(g, "k2second")
