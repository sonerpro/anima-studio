# -*- coding: utf-8 -*-
"""给 Krea2 的 31 条画风库生成缩略图（同一主体 + 各画风段，固定 seed）。

产物：anima-api\static\krea2-style-thumbs\<id>.jpg
用法：python tools/gen_style_thumbs.py
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import krea_anime_core as K  # noqa: E402

OUT = os.path.join(HERE, "static", "krea2-style-thumbs")
BASE = "http://127.0.0.1:8188"
W, H = 512, 768
SEED = 20261123
SUBJECT = ", 1girl, solo"


SCENES = [
    "a girl standing on a train platform at sunset, dramatic clouds, city skyline, lens flare",
    "a girl in a countryside field, rolling green hills, blue sky with big clouds",
    "a girl in a school clubroom, warm afternoon light through window, desks",
    "a girl in a neon-lit city street at night, rain, signs",
    "a girl in a mecha cockpit, holographic displays, mechanical details",
    "a girl in a bright bedroom, soft daylight, clean lines",
    "a girl sitting on a bed in a dim room, cinematic rim light",
    "a girl with retro 80s hair, space background, star field",
    "a girl in a ruined city, dramatic cloudy sky",
    "a girl with digital glow, abstract geometric background",
    "a girl on a city rooftop at golden hour, cinematic composition",
    "a girl surrounded by flowers and sparkles, soft focus",
    "a girl in a realistic urban alley, muted colors, detailed background",
    "a girl in action pose, speed lines, determined expression",
    "a chibi girl, simple pastel background",
    "a girl in a flower garden, transparent watercolor washes, white paper",
    "a girl in a park, gouache texture, matte colors",
    "a girl with visible brushstrokes, impasto oil texture",
    "a girl in a forest, painted illustration, soft light",
    "a girl in misty mountains, ink wash painting, negative space",
    "a girl in a kimono, big wave pattern background, woodblock print",
    "a girl framed by ornamental floral patterns, gold linework",
    "a girl with duotone risograph print texture, grainy",
    "a girl in a comic panel, bold primary colors, halftone dots",
    "a girl in black and white manga style, screentone, high contrast",
    "a girl with flat graphic shapes, minimal poster design",
    "a girl in collage style, mixed paper textures, torn edges",
    "a stylized 3D girl, soft render, subsurface skin",
    "a claymation girl, stop-motion look, clay texture",
    "a pixel art girl, 16-bit, limited palette",
    "a girl in VHS aesthetic, scanlines, chromatic aberration, timestamp",
]


def styles():
    data = json.load(open(os.path.join(HERE, "data", "k2_styles.json"), encoding="utf-8"))
    items = data if isinstance(data, list) else (data.get("items") or [])
    # 序号必须和 server 的 enumerate 一致（k2_styles.json 里没有 id 字段）
    return [(i, it.get("name"), it.get("prompt") or "") for i, it in enumerate(items)]


def main():
    os.makedirs(OUT, exist_ok=True)
    todo = styles()
    print(f"共 {len(todo)} 条画风", flush=True)
    ok = 0
    for i, (sid, name, body) in enumerate(todo, 1):
        dst = os.path.join(OUT, f"{sid}.jpg")
        if os.path.isfile(dst) and os.path.getsize(dst) > 8000:
            print(f"[{i}/{len(todo)}] skip {name}", flush=True)
            ok += 1
            continue
        if not body.strip():
            print(f"[{i}/{len(todo)}] skip {name}（没 prompt）", flush=True)
            continue
        try:
            t0 = time.time()
            scene = SCENES[i - 1] if 0 <= i - 1 < len(SCENES) else SUBJECT.strip(", ")
            pid = K.start(body.strip() + ", " + scene, width=W, height=H, seed=SEED,
                          preset="none", loras=[], style_prefix=False, quality="std")
            while True:
                st = K.status(pid)
                if st.get("status") in ("done", "error"):
                    break
                if time.time() - t0 > 240:
                    raise RuntimeError("超时")
                time.sleep(2)
            if st.get("status") != "done":
                print(f"[{i}/{len(todo)}] FAIL {name}: {str(st.get('error'))[:100]}", flush=True)
                continue
            rec = K.M.history(pid) or {}
            imgs = K.M.images_all(rec)
            if not imgs:
                print(f"[{i}/{len(todo)}] FAIL {name}: 没图", flush=True)
                continue
            q = urllib.parse.urlencode({"filename": imgs[0]["filename"],
                                        "subfolder": imgs[0].get("subfolder", ""),
                                        "type": imgs[0].get("type", "output")})
            with urllib.request.urlopen(f"{BASE}/view?{q}", timeout=60) as r:
                raw = r.read()
            from PIL import Image
            Image.open(io.BytesIO(raw)).convert("RGB").save(dst, "JPEG", quality=88)
            ok += 1
            print(f"[{i}/{len(todo)}] ok {name} ({time.time()-t0:.0f}s)", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[{i}/{len(todo)}] ERR {name}: {exc}", flush=True)
    print(f"完成 {ok}/{len(todo)} → {OUT}", flush=True)


if __name__ == "__main__":
    main()
