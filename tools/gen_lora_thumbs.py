# -*- coding: utf-8 -*-
"""给 Krea2 那 20 个 LoRA 生成缩略图（固定提示词 + 固定 seed，只换 LoRA）。

产物：anima-api\static\krea2-lora-thumbs\<LoRA名>.jpg
用法：python tools/gen_lora_thumbs.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import krea_anime_core as K  # noqa: E402

OUT = os.path.join(HERE, "static", "krea2-lora-thumbs")
BASE = "http://127.0.0.1:8188"
W, H = 512, 768          # 缩略图尺寸，16 的倍数
SEED = 20261122
WEIGHT = 0.8
PROMPT_FALLBACK = "1girl, solo, upper body, looking at viewer, white hair, blue eyes, simple background"


SCENES = {
    "AfterveilWornMemory": "a girl in a dusty abandoned room, faded film photo texture, grunge, muted colors",
    "enaa97": "a girl in a bright school hallway, clean cel shading, crisp lineart",
    "K2_Anime_Flat": "a girl in a sunny park, flat colors, simple shading, poster look",
    "masterpieces": "a girl in a garden with flowers, highly detailed, masterpiece key visual",
    "ta86_inkriot": "a girl with bold black outlines, high contrast, graphic poster style",
    "MythD4rkL1nes": "a girl in a dark alley, heavy shadows, dark palette, thick lines",
    "VividlySurreal": "a girl in a surreal dreamscape, vivid saturated colors, floating objects",
    "zidiusArt": "a girl by a rainy window, melancholic mood, muted tones, soft light",
    "MIDJ": "a girl on a fashion magazine cover, studio lighting, editorial pose",
    "Niji_Sweet_Spot": "a girl with sweets and pastel decorations, sweet dreamy atmosphere",
    "WaterColor": "a girl in a flower garden, transparent watercolor washes, white paper",
    "AIIllust": "a girl in a classroom, anime key visual, clean digital illustration",
    "cyberpunk": "a girl in a neon cyberpunk street at night, rain, holographic signs",
    "dark_Fantasy_90s": "a girl in a gothic castle hall, 90s dark fantasy anime, dramatic shadows",
    "ghibli": "a girl in a countryside field with big clouds, warm nostalgic anime",
    "Hyperdetailed": "a girl with extremely detailed hair and eyes, intricate rendering",
    "amber": "a girl in golden hour light, warm amber tones, sunset",
    "BArtstyle": "a girl with expressive painterly brushstrokes, art style illustration",
    "carefull": "a girl on a realistic city street, semi-realistic rendering, natural light",
    "nnegret": "a girl in clean lineart style, white background, anime line drawing",
}


def loras():
    """从 App 接口拿 20 个 LoRA（带目录的相对路径 + 触发词）。"""
    req = urllib.request.Request("http://127.0.0.1:8765/api/krea2/loras",
                                 headers={"X-Token": os.environ.get("ANIMA_TOKEN", "")})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read())
    return [(it["name"], it["file"], it.get("triggers") or []) for it in data.get("loras", [])]


def fetch_image(rec: dict) -> str | None:
    imgs = K.M.images_all(rec) if hasattr(K, "M") else []
    if not imgs:
        return None
    im = imgs[0]
    q = urllib.parse.urlencode({"filename": im["filename"],
                                "subfolder": im.get("subfolder", ""),
                                "type": im.get("type", "output")})
    with urllib.request.urlopen(f"{BASE}/view?{q}", timeout=60) as r:
        return r.read()


def main():
    os.makedirs(OUT, exist_ok=True)
    todo = loras()
    print(f"共 {len(todo)} 个 LoRA", flush=True)
    ok = 0
    for i, (name, rel, trig) in enumerate(todo, 1):
        dst = os.path.join(OUT, f"{name}.jpg")
        if os.path.isfile(dst) and os.path.getsize(dst) > 8000:
            print(f"[{i}/{len(todo)}] skip {name}（已有）", flush=True)
            ok += 1
            continue
        scene = PROMPT_FALLBACK
        for _key, _val in SCENES.items():
            if _key.lower() in name.lower():
                scene = _val + ", 1girl, solo"
                break
        prompt = scene
        if trig:
            prompt = ", ".join(trig) + ", " + prompt
        try:
            t0 = time.time()
            pid = K.start(prompt, width=W, height=H, seed=SEED, preset="none",
                          loras=[[rel, WEIGHT]], style_prefix=False, quality="std")
            while True:
                st = K.status(pid)
                if st.get("status") in ("done", "error"):
                    break
                if time.time() - t0 > 240:
                    raise RuntimeError("超时")
                time.sleep(2)
            if st.get("status") != "done":
                print(f"[{i}/{len(todo)}] FAIL {name}: {str(st.get('error'))[:120]}", flush=True)
                continue
            rec = K.M.history(pid) or {}
            raw = fetch_image(rec)
            if not raw:
                print(f"[{i}/{len(todo)}] FAIL {name}: 拿不到图", flush=True)
                continue
            from PIL import Image
            import io
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            im.save(dst, "JPEG", quality=88)
            ok += 1
            print(f"[{i}/{len(todo)}] ok {name} ({time.time()-t0:.0f}s, {len(raw)//1024}KB)", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[{i}/{len(todo)}] ERR {name}: {exc}", flush=True)
    print(f"完成 {ok}/{len(todo)}，目录：{OUT}", flush=True)


if __name__ == "__main__":
    main()
