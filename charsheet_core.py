"""角色设定图（Character Turnaround Sheet）核心模块。

支持两套「任意画风 1:1 保留原图画风 → 左大特写 + 右正/侧/背全身三视图 16:9 设定卡」工作流：
1. h3_image（方案 A · MiniMax H3 Image 一步直出）：
   minimax_h3_image_pruned_int8_convrot + qwen3vl_32b_minimax_h3_ultra_uncensored_heretic
   + minimax_h3_image_vae_fp16 → 官方 6 步校准 Sigma 一步直出 2048×1152（左1/3大特写 + 右2/3正/3/4侧/背三视图）。
   优势：四视角同潜空间生成，原图画风/光影/色调/服装材质高度统一、无拼缝、灰脸贴合刘海下方、无审查。

2. qwen_4way（方案 B · Qwen-Image-Edit 2511 串联四路 + BiRefNet 无缝合成）：
   qwen_image_edit_2511_fp8_lightning_4steps + multiple-angles-lora(侧/背)
   → 先生成正面全身锁定下装/外套/鞋履，再把「正面全身 + 原图」双图串联喂给 3/4 侧与背面
   → BiRefNet-General 本地抠图 + 统一 2048×1152 渐变棚拍底板无缝合成（彻底消灭拼接缝）。

两套均支持：
- gray_face=True（默认开启）：右侧三个全身人物露出的面部区域变为光滑无五官的中性浅灰假人面孔
  （藏在刘海/垂发下方，防小脸污染后续参考图采样），仅左侧大特写保留完整精致五官。
- bg_mode：auto（协调冷灰紫柔和棚拍渐变）/ purple（经典雾紫渐变）/ gray（中性浅灰棚拍）/ white（纯白底）。
"""
from __future__ import annotations

import random
from typing import Any

import mj_core as M

# 方案 A：MiniMax H3 Image（无审查一步直出 · 官方 6 步 Sigma）
H3_IMG_UNET = "minimax_h3_image_pruned_int8_convrot.safetensors"
H3_IMG_CLIP = "qwen3vl_32b_minimax_h3_ultra_uncensored_heretic_int8_convrot.safetensors"
H3_IMG_VAE = "minimax_h3_image_vae_fp16.safetensors"
H3_SIGMAS_6 = (
    "1.0, 0.9675236940383911, 0.8875485062599182, 0.75, "
    "0.5327739119529724, 0.23200887441635132, 0.0"
)

# 方案 B：Qwen-Image-Edit 2511 4步极速 + 多角度 LoRA + BiRefNet 本地抠图无缝合成
QWEN_EDIT_UNET = "qwen_image_edit\\qwen_image_edit_2511_fp8_e4m3fn_scaled_lightning_comfyui_4steps_v1.0.safetensors"
QWEN_EDIT_CLIP = "qwen_2.5_vl_7b_fp8_scaled.safetensors"
QWEN_EDIT_VAE = "qwen_image_vae.safetensors"
QWEN_ANGLE_LORA = "场景生成\\qwen-image-edit-2511-multiple-angles-lora.safetensors"
BIREFNET_MODEL = "BiRefNet-general-epoch_244.pth"

BG_DESC = {
    "auto": "a completely uniform, single-color flat muted neutral cool-gray-lavender studio wall backdrop (strictly one monochrome color across the entire image, smooth and even)",
    "purple": "a completely uniform, single-color flat muted dusty-purple studio wall backdrop (strictly one monochrome color across the entire image)",
    "gray": "a completely uniform, single-color flat neutral light-gray studio wall backdrop (strictly one monochrome color across the entire image)",
    "white": "a completely uniform pure solid white studio backdrop",
}

BG_DESC_ZH = {
    "auto": "干净均匀的中性浅灰紫色纯色棚拍背景（无杂物无地面反光无场景道具）",
    "purple": "干净均匀的柔和雾紫色纯色棚拍背景（无杂物无地面反光无场景道具）",
    "gray": "干净均匀的中性浅灰色纯色棚拍背景（无杂物无地面反光无场景道具）",
    "white": "干净纯粹的纯白色棚拍背景（无杂物无场景道具）",
}

# 方案 B 统一无缝合成底板的径向渐变配色（中心较亮 → 边缘微暗的棚拍质感）
BG_GRADIENT_HEX = {
    "auto": ("#8f85a6", "#605874"),
    "purple": ("#9482b0", "#5f4d78"),
    "gray": ("#d6d8de", "#a9adb8"),
    "white": ("#ffffff", "#f6f6f8"),
}


def build_h3_prompt(*, gray_face: bool = True, bg_mode: str = "auto", extra: str = "") -> str:
    bg = BG_DESC.get((bg_mode or "auto").strip().lower(), BG_DESC["auto"])
    if gray_face:
        face_rule = (
            "CRITICAL FACE MASKING RULE: Only the large close-up portrait on the left shows the character's "
            "fully detailed, sharp face and eyes; on the three full-body turnaround figures on the right, "
            "render each small figure's exposed facial skin area as a smooth, flat matte neutral-gray featureless mannequin face "
            "(NO eyes, NO eyebrows, NO nose, NO mouth) strictly following the jawline and tucked naturally behind the bangs "
            "and side hair strands (do NOT place a floating gray circle on top of the hair)."
        )
    else:
        face_rule = (
            "Keep the character's facial features crisp, clean, and 100% consistent with <Picture 1> across both "
            "the large close-up portrait on the left and all three full-body views on the right."
        )
    ext = f" Additional user requirement: {extra.strip()}." if (extra or "").strip() else ""
    return (
        f"Edit <Picture 1>. Strictly preserve the EXACT original art style, rendering medium (photographic/realistic or illustration/anime), "
        f"rich shading depth, skin and fabric texture, lighting quality, exact hairstyle, braids, hair ornaments, body proportions, "
        f"and EVERY garment layer and worn accessory (including innerwear, main outfit, gloves, belts, ribbons, stockings, and any outer jacket, "
        f"coat, robe, or shawl) from <Picture 1> without flattening or altering the art style, without removing gloves or accessories worn in <Picture 1>, "
        f"and without adding extra items not present in <Picture 1>. Completely remove any text, letters, logos, or graphic typography behind the character in <Picture 1>. "
        f"Preserve the EXACT facial identity, face length, cheek contour, jawline, chin shape, nose bridge, lip shape, eye spacing, and eyebrow arch "
        f"of the character in <Picture 1> with strict 1:1 likeness fidelity. "
        f"FOOTWEAR RULE: If shoes, boots, or footwear are clearly visible in <Picture 1>, reproduce that exact footwear faithfully; "
        f"if <Picture 1> does NOT show shoes or feet (such as a half-body/thigh-up crop or barefoot character), do NOT invent or add shoes—"
        f"render the character barefoot or wearing only the visible socks/stockings/tights from <Picture 1>.\n\n"
        f"Create one single unified, completely seamless 16:9 widescreen studio character turnaround reference sheet set against {bg}. "
        f"All four figures share one unbroken, undivided monochrome studio sweep space as a single cohesive image with zero vertical seam lines or split-panel edges:\n"
        f"- Positioned naturally on the left, place a large, sharply detailed chest-up bust portrait of the exact character from <Picture 1> "
        f"(framed from top of head down to just below the chest/bustline so the full head, hair, shoulders, upper outfit, and full chest are clearly visible, "
        f"with the bottom of the chest running FLUSH all the way into the very bottom border of the 16:9 canvas—STRICTLY ZERO empty gap or margin beneath the portrait, "
        f"never floating or cut off above the bottom edge, and with clean open studio space separating her right shoulder from the first standing figure).\n"
        f"- Across the right open studio space, arrange three evenly spaced, equal-height full-body views of the exact same character from head to toe "
        f"on the same ground baseline: front full-body view, side profile full-body view, and direct back full-body view. "
        f"In all three full-body views, the character stands in a poised, natural, relaxed upright stance with arms resting gracefully down at the sides "
        f"or lightly in front (never a stiff wide-spread A-pose or T-pose).\n\n"
        f"{face_rule} "
        f"Maintain 100% identical hairstyle, outfit layers, gloves/accessories, colors, and fabric textures across all four views. "
        f"Clean image with strictly NO black borders, NO panel frames, NO divider lines, NO text, NO labels, NO coordinates, and NO watermarks.{ext}"
    )


def build_h3_charsheet_graph(
    image: str,
    *,
    width: int = 2048,
    height: int = 1152,
    gray_face: bool = True,
    bg_mode: str = "auto",
    extra: str = "",
    seed: int = 0,
    steps: int = 6,
    prefix: str = "charsheet/cs_h3",
) -> dict[str, Any]:
    """方案 A：MiniMax H3 Image 一步直出 16:9 角色设定卡 + BiRefNet 0.5s 统一无缝底板净化。"""
    seed = int(seed) if seed else random.randint(1, 2**31 - 1)
    w = max(1024, min(2560, int(width) // 32 * 32))
    h = max(576, min(1536, int(height) // 32 * 32))
    bkey = (bg_mode or "auto").strip().lower()
    if bkey not in BG_GRADIENT_HEX:
        bkey = "auto"
    grad_start, grad_end = BG_GRADIENT_HEX[bkey]
    prompt = build_h3_prompt(gray_face=gray_face, bg_mode=bkey, extra=extra)
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": image}},
        "1b": {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {"image": ["1", 0], "upscale_method": "lanczos", "megapixels": 2.0, "resolution_steps": 8},
        },
        "2": {"class_type": "UNETLoader", "inputs": {"unet_name": H3_IMG_UNET, "weight_dtype": "default"}},
        "3": {"class_type": "CLIPLoader", "inputs": {"clip_name": H3_IMG_CLIP, "type": "minimax", "device": "default"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": H3_IMG_VAE}},
        "5": {
            "class_type": "MiniMaxH3ImageConditioning",
            "inputs": {
                "clip": ["3", 0],
                "vae": ["4", 0],
                "prompt": prompt,
                "width": w,
                "height": h,
                # ComfyUI V3 COMFY_AUTOGROW_V3 必须用平铺点号键名，嵌套 dict 会导致参考图被忽略！
                "images.image_1": ["1b", 0],
            },
        },
        "6": {"class_type": "BasicGuider", "inputs": {"model": ["2", 0], "conditioning": ["5", 0]}},
        "7": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "8": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "9": {"class_type": "ManualSigmas", "inputs": {"sigmas": H3_SIGMAS_6}},
        "10": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["7", 0],
                "guider": ["6", 0],
                "sampler": ["8", 0],
                "sigmas": ["9", 0],
                "latent_image": ["5", 1],
            },
        },
        "11": {
            "class_type": "VAEDecodeTiled",
            "inputs": {
                "samples": ["10", 0],
                "vae": ["4", 0],
                "tile_size": 512,
                "overlap": 64,
                "temporal_size": 64,
                "temporal_overlap": 8,
            },
        },
        # 0.5 秒本地 BiRefNet-General 抠图 → 贴到统一柔和渐变底板，彻底消灭 H3 背景拼接缝与色块
        "12": {"class_type": "LayerMask: LoadBiRefNetModel", "inputs": {"model": BIREFNET_MODEL}},
        "13": {
            "class_type": "LayerMask: BiRefNetUltraV2",
            "inputs": {
                "image": ["11", 0],
                "birefnet_model": ["12", 0],
                "detail_method": "GuidedFilter",
                "detail_erode": 1,
                "detail_dilate": 2,
                "black_point": 0.02,
                "white_point": 0.98,
                "process_detail": True,
                "device": "cuda",
                "max_megapixels": 2.5,
            },
        },
        "14": {
            "class_type": "CR Radial Gradient",
            "inputs": {
                "width": w,
                "height": h,
                "start_color": "custom",
                "end_color": "custom",
                "gradient_distance": 1.25,
                "radial_center_x": 0.5,
                "radial_center_y": 0.45,
                "start_color_hex": grad_start,
                "end_color_hex": grad_end,
            },
        },
        "15": {
            "class_type": "ImageCompositeMasked",
            "inputs": {
                "destination": ["14", 0],
                "source": ["11", 0],
                "mask": ["13", 1],
                "x": 0,
                "y": 0,
                "resize_source": False,
            },
        },
        "16": {"class_type": "SaveImage", "inputs": {"images": ["15", 0], "filename_prefix": prefix}},
    }


def build_qwen_4way_graph(
    image: str,
    *,
    gray_face: bool = True,
    bg_mode: str = "auto",
    extra: str = "",
    seed: int = 0,
    steps: int = 4,
    angle_lora_strength: float = 0.60,
    prefix: str = "charsheet/cs_qwen4",
) -> dict[str, Any]:
    """方案 B：Qwen-Image-Edit 2511 串联四路编辑 + BiRefNet 抠图无缝合成 2048×1152 角色卡。

    关键改进：
    1. 先生成正面全身 (p2) 锁定完整穿搭、外套垂坠、鞋袜与发型；
    2. 3/4 侧 (p3) 与背面 (p4) 同时以「p2 正面全身(image1) + 原图(image2)」双图参考旋转生成，彻底统一三视图；
    3. 严禁提示词诱发发夹/辫子等原图不存在的幻觉元素；
    4. 四路均经本地 BiRefNet-General 抠图后，无缝合成到同一张 2048×1152 柔和渐变棚拍底板，彻底消灭竖向拼接缝。
    """
    seed = int(seed) if seed else random.randint(1, 2**31 - 1)
    st = max(4, min(12, int(steps or 4)))
    bkey = (bg_mode or "auto").strip().lower()
    if bkey not in BG_DESC_ZH:
        bkey = "auto"
    bg_zh = BG_DESC_ZH[bkey]
    grad_start, grad_end = BG_GRADIENT_HEX[bkey]
    ext = f" 额外要求：{extra.strip()}。" if (extra or "").strip() else ""

    style_lock = (
        "严格100%忠实保持图1的原始画风、渲染质感与光影，100%精准复刻图1人物原本的发型、发长、发色、头饰耳饰以及服装的每一处真实剪裁结构"
        "（包括领口、蝴蝶结/绑带、露背或镂空位置、手套/腰带等配饰、花纹配色、漆皮/丝袜/布料光泽、外袍款式），"
        "只保留图1原本存在的元素，不擅自改款、不漏掉原图已有的手套或装饰、也不额外添加原图没有的装饰。"
        "鞋履规则：如果图1明确展示了鞋子或靴子则忠实保留原鞋；如果图1未展示鞋子或脚部（如半身图/赤脚），严禁脑补添加鞋子，请保持赤脚或仅穿图1可见的袜子/丝袜。"
    )
    single_only_zh = (
        "【硬性构图约束】画面中严格只允许出现 1 个完整人物、1 个单一视角，严禁出现多视角、三视图、拼图、分格、设定表或任何重复人物。"
    )
    face_mask_zh = (
        "仅将人物露出的面部皮肤区域绘制为光滑、完全无五官（无眼睛、无眉毛、无鼻子、无嘴巴）的中性浅灰色假人面孔，"
        "灰色区域严格贴合脸部轮廓并自然藏在刘海与两侧垂发下方（刘海发丝正常遮挡灰色面部边缘）。"
        if gray_face
        else "保持清晰的五官并与原图人物完全一致。"
    )

    p_bust = (
        f"{single_only_zh} {style_lock} "
        f"生成图1中同一角色的正面完整胸像近景特写（从头顶到胸部下沿，完整包含头肩、锁骨与整个胸部及上装细节，不露腰部），脸部居中清晰，镜头略微拉远确保人物双肩完整留在画面内部、"
        f"左右两侧各留出至少12%干净背景空白（不要让肩膀碰到画面左右边缘），底边严丝合缝延伸至画面最底部（底部不留空隙），忠实还原图1五官神态、发型头饰与胸部上装细节，{bg_zh}，无文字无水印。{ext}"
    )
    p_front = (
        f"{single_only_zh} {style_lock} "
        f"将图1中的人物转为正交平视正正面完整全身单人自然站姿（双臂自然放松垂放身侧、双腿自然直立、从头顶到脚底完整入画且上下留白约8%），"
        f"移除人物手中武器道具与原图背景文字，完整还原图1真实服装、配色与纹样。"
        f"{face_mask_zh} {bg_zh}，无文字无水印。{ext}"
    )
    p_side = (
        f"{single_only_zh} {style_lock} "
        f"以图1为主要服装与质感依据、同时对照图2的正面穿搭，生成该人物身体呈侧面轮廓的完整全身单人自然直立站姿（移除武器道具、双腿伸直自然站立、头顶到脚底完整入画且上下留白约8%），"
        f"精准还原图1侧面可见的服装剪裁、镂空、发长与配饰细节。{face_mask_zh} {bg_zh}，无文字无水印。{ext}"
    )
    p_back = (
        f"{single_only_zh} {style_lock} "
        f"以图1为主要服装与发型依据、同时对照图2的整体比例，生成该人物完全背对镜头的正背面完整全身单人自然直立站姿（移除武器道具、双腿伸直自然站立、头顶到脚底完整入画且上下留白约8%），"
        f"精准还原图1原本的背部发型、背部服装剪裁（如有露背/绑带/外袍则完整保留），{bg_zh}，无文字无水印。{ext}"
    )

    g: dict[str, Any] = {
        "1": {"class_type": "LoadImage", "inputs": {"image": image}},
        "2": {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {"image": ["1", 0], "upscale_method": "lanczos", "megapixels": 1.0, "resolution_steps": 8},
        },
        "3": {"class_type": "UNETLoader", "inputs": {"unet_name": QWEN_EDIT_UNET, "weight_dtype": "default"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": QWEN_EDIT_VAE}},
        "5": {"class_type": "CLIPLoader", "inputs": {"clip_name": QWEN_EDIT_CLIP, "type": "qwen_image", "device": "default"}},
        # 基础编辑模型（用于正面全身 + 左侧特写）
        "6": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["3", 0], "shift": 3.1}},
        "7": {"class_type": "CFGNorm", "inputs": {"model": ["6", 0], "strength": 1.0}},
        # 多角度 LoRA 模型（用于 3/4 侧 + 背面旋转）
        "8": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": ["3", 0], "lora_name": QWEN_ANGLE_LORA, "strength_model": float(angle_lora_strength)},
        },
        "9": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["8", 0], "shift": 3.1}},
        "10": {"class_type": "CFGNorm", "inputs": {"model": ["9", 0], "strength": 1.0}},
        # 公共空负向条件
        "11": {"class_type": "TextEncodeQwenImageEditPlus", "inputs": {"clip": ["5", 0], "vae": ["4", 0], "prompt": ""}},
        "12": {
            "class_type": "FluxKontextMultiReferenceLatentMethod",
            "inputs": {"conditioning": ["11", 0], "reference_latents_method": "index_timestep_zero"},
        },
        # 本地 BiRefNet-General 抠图模型（零网络下载）+ 统一 2048×1152 无缝渐变棚拍底板
        "biref_mdl": {"class_type": "LayerMask: LoadBiRefNetModel", "inputs": {"model": BIREFNET_MODEL}},
        "bg_canvas": {
            "class_type": "CR Radial Gradient",
            "inputs": {
                "width": 2048,
                "height": 1152,
                "start_color": "custom",
                "end_color": "custom",
                "gradient_distance": 1.25,
                "radial_center_x": 0.5,
                "radial_center_y": 0.45,
                "start_color_hex": grad_start,
                "end_color_hex": grad_end,
            },
        },
    }

    def add_panel(
        tag: str,
        prm: str,
        pw: int,
        ph: int,
        m_id: str,
        soff: int,
        img1_ref: list[Any],
        target_h: int,
        img2_ref: list[Any] | None = None,
    ) -> tuple[str, str, str]:
        enc_id = f"{tag}_enc"
        ref_id = f"{tag}_ref"
        lat_id = f"{tag}_lat"
        smp_id = f"{tag}_smp"
        dec_id = f"{tag}_dec"
        rmb_id = f"{tag}_rmbg"
        crp_id = f"{tag}_crop"
        scl_id = f"{tag}_scl"
        enc_inputs: dict[str, Any] = {"clip": ["5", 0], "vae": ["4", 0], "image1": img1_ref, "prompt": prm}
        if img2_ref is not None:
            enc_inputs["image2"] = img2_ref
        g[enc_id] = {"class_type": "TextEncodeQwenImageEditPlus", "inputs": enc_inputs}
        g[ref_id] = {
            "class_type": "FluxKontextMultiReferenceLatentMethod",
            "inputs": {"conditioning": [enc_id, 0], "reference_latents_method": "index_timestep_zero"},
        }
        g[lat_id] = {"class_type": "EmptySD3LatentImage", "inputs": {"width": pw, "height": ph, "batch_size": 1}}
        g[smp_id] = {
            "class_type": "KSampler",
            "inputs": {
                "model": [m_id, 0],
                "positive": [ref_id, 0],
                "negative": ["12", 0],
                "latent_image": [lat_id, 0],
                "seed": seed + soff,
                "steps": st,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        }
        g[dec_id] = {
            "class_type": "VAEDecodeTiled",
            "inputs": {
                "samples": [smp_id, 0],
                "vae": ["4", 0],
                "tile_size": 512,
                "overlap": 64,
                "temporal_size": 64,
                "temporal_overlap": 8,
            },
        }
        g[rmb_id] = {
            "class_type": "LayerMask: BiRefNetUltraV2",
            "inputs": {
                "image": [dec_id, 0],
                "birefnet_model": ["biref_mdl", 0],
                "detail_method": "GuidedFilter",
                "detail_erode": 1,
                "detail_dilate": 2,
                "black_point": 0.02,
                "white_point": 0.98,
                "process_detail": True,
                "device": "cuda",
                "max_megapixels": 2.0,
            },
        }
        # 紧贴主体包围盒裁切（头顶到鞋底），再按统一目标像素高度等比缩放，确保三视图 0.00px 高度差
        g[crp_id] = {
            "class_type": "LayerUtility: CropByMask V2",
            "inputs": {
                "image": [dec_id, 0],
                "mask": [rmb_id, 1],
                "invert_mask": False,
                "detect": "mask_area",
                "top_reserve": 0,
                "bottom_reserve": 0,
                "left_reserve": 0,
                "right_reserve": 0,
                "round_to_multiple": "None",
            },
        }
        g[scl_id] = {
            "class_type": "LayerUtility: ImageScaleByAspectRatio V2",
            "inputs": {
                "aspect_ratio": "original",
                "proportional_width": 1,
                "proportional_height": 1,
                "fit": "letterbox",
                "method": "lanczos",
                "round_to_multiple": "None",
                "scale_to_side": "height",
                "scale_to_length": target_h,
                "background_color": "#000000",
                "image": [crp_id, 0],
                "mask": [crp_id, 1],
            },
        }
        return dec_id, scl_id, scl_id

    # 1) 正面全身 (576×1152 → 统一缩放到 1008px 高)
    p2_dec, p2_img, p2_msk = add_panel("p2", p_front, 576, 1152, "7", 101, ["2", 0], 1008)
    # 2) 左侧大特写 (896×1152 宽画幅防肩部裁边 → 缩放到 1100px 高贴底)
    _, p1_img, p1_msk = add_panel("p1", p_bust, 896, 1152, "7", 0, ["2", 0], 1100)
    # 3) 3/4 侧全身：image1=真实原图 + image2=正面全身 → 统一缩放到 1008px 高
    _, p3_img, p3_msk = add_panel("p3", p_side, 576, 1152, "10", 202, ["2", 0], 1008, [p2_dec, 0])
    # 4) 正背面全身：image1=真实原图 + image2=正面全身 → 统一缩放到 1008px 高
    _, p4_img, p4_msk = add_panel("p4", p_back, 576, 1152, "10", 303, ["2", 0], 1008, [p2_dec, 0])

    def blend_node(bg_ref: list[Any], img_id: str, msk_id: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        return {
            "class_type": "LayerUtility: ImageBlendAdvance V2",
            "inputs": {
                "background_image": bg_ref,
                "layer_image": [img_id, 0],
                "layer_mask": [msk_id, 1],
                "invert_mask": False,
                "blend_mode": "normal",
                "opacity": 100,
                "x_percent": x_pct,
                "y_percent": y_pct,
                "mirror": "None",
                "scale": 1.0,
                "aspect_ratio": 1.0,
                "rotate": 0.0,
                "transform_method": "lanczos",
                "anti_aliasing": 0,
            },
        }

    # 按「正(51%) → 3/4侧(69.5%) → 背(87.5%) → 左特写(20.5%贴底)」精准居中无缝贴合到 2048×1152 底板
    g["comp1"] = blend_node(["bg_canvas", 0], p2_img, p2_msk, 51.0, 50.0)
    g["comp2"] = blend_node(["comp1", 0], p3_img, p3_msk, 69.5, 50.0)
    g["comp3"] = blend_node(["comp2", 0], p4_img, p4_msk, 87.5, 50.0)
    g["comp4"] = blend_node(["comp3", 0], p1_img, p1_msk, 20.5, 52.26)
    g["save"] = {"class_type": "SaveImage", "inputs": {"images": ["comp4", 0], "filename_prefix": prefix}}
    return g


def build_qwen21_charsheet_graph(
    image: str,
    *,
    gray_face: bool = True,
    bg_mode: str = "auto",
    extra: str = "",
    seed: int = 0,
    prefix: str = "charsheet/cs_qwen21",
) -> dict[str, Any]:
    """方案 C：Qwen2.1-Turbo 9 步 + 一致性无偏移 LoRA 一步直出 1536×864 16:9 角色设定卡。"""
    import qwen21_core as Q

    bg_zh = BG_DESC_ZH.get((bg_mode or "auto").strip().lower(), BG_DESC_ZH["auto"])
    if gray_face:
        face_rule = (
            "面部区分规则：最左侧大特写必须 1:1 清晰完整绘制原图角色的真实精致五官、明亮清晰的眼睛、眉毛、鼻梁与嘴唇（绝不能涂灰或遮挡）；"
            "仅右侧正面全身与左侧 45° 全身这两个小人的小脸涂为光滑无五官的纯中灰色假人脸（自然藏在刘海发丝下方），严禁影响左侧大特写。"
        )
    else:
        face_rule = "五官规则：最左侧大特写与右侧三个全身视角均保持与参考图 1:1 一致的清晰精致五官。"
    ext = f"\n补充要求：{extra.strip()}" if (extra or "").strip() else ""
    prompt = (
        f"基于参考图制作一张完全连贯无缝的 16:9 宽屏角色设定三视图，背景为{bg_zh}。\n"
        "严格禁止出现任何竖直分割线、拼贴边框、分栏裁切线、文字或水印，所有人物必须处于同一块完整无缝的纯色棚拍背景中。\n"
        "严格 1:1 保留参考图原有的画风、光影质感、五官特征、发型发色、发饰，以及身上全部服装层次、材质、配色与配饰，不擅自增减衣物。\n"
        "鞋履强制规则：如果参考图中明确穿了鞋或靴子，角色图三个全身视角必须严格还原与原图完全一致的同款鞋靴；"
        "如果参考图中没有穿鞋或未露出鞋子（包括半身裁切图、赤脚或仅穿袜子/丝袜），角色图默认不穿鞋（保持赤脚或仅保留原图可见的袜子/丝袜），严禁凭空添加任何鞋子。\n"
        "画面布局要求：\n"
        "1. 左侧大特写（真实清晰人脸）：大比例放大并充分占据画布整个左侧约 42% 的空间（头顶几乎贴近画布上沿、底部自然衔接至画布最下沿），"
        "人物面部正面朝前并微微向画面左侧偏转一点（约 10°–15° 朝左微侧，眼神直视镜头），**完整清晰地展示真实精致的五官、明亮双眼、鼻梁与双唇（保持正常真实肤色，绝不涂灰）**，"
        "构图严格限定为「头部 + 肩颈 + 上胸部」近景大特写，下沿精准截断在胸部正下方（约倒数第三根肋骨处），"
        "绝对不要拍到腰部、肚脐、腹部以下或下半身；人物肩袖边缘自然过渡融入纯色背景，不能有任何竖直硬切线；\n"
        "2. 右侧三视图：在画布右侧约 58% 的无缝纯色空间内，从左到右等距横向并排展示同一个角色的三个完整全身站立视图（从头顶到脚底完整入画，头脚留白一致）："
        "依次为正正面全身站姿、朝左 45° 侧面全身站姿（身体与头部朝画面左侧偏转 45°）、正背面全身站姿。\n"
        f"{face_rule}{ext}"
    )
    return Q.build_edit_graph(
        image, prompt, lora_key="consist", ratio="16:9_hd", seed=seed, prefix=prefix
    )


def start(
    image: str,
    *,
    engine: str = "h3_image",
    gray_face: bool = True,
    bg_mode: str = "auto",
    extra: str = "",
    width: int = 2048,
    height: int = 1152,
    seed: int = 0,
) -> str:
    """提交角色设定图任务到 ComfyUI，返回 prompt_id。"""
    eng = (engine or "h3_image").strip().lower()
    if eng == "qwen_4way":
        g = build_qwen_4way_graph(image, gray_face=gray_face, bg_mode=bg_mode, extra=extra, seed=seed)
    elif eng == "qwen21":
        g = build_qwen21_charsheet_graph(image, gray_face=gray_face, bg_mode=bg_mode, extra=extra, seed=seed)
    else:
        g = build_h3_charsheet_graph(
            image, width=width, height=height, gray_face=gray_face, bg_mode=bg_mode, extra=extra, seed=seed
        )
    return M.submit(g, client_id="anima-charsheet")
