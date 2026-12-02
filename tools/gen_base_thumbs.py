"""给全部 Krea2 底模各渲染一张缩略图（同提示词同种子，方便横向对比）。

产出：static/krea2-base-thumbs/<name>.jpg
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import krea_anime_core as K  # noqa: E402
import mj_core as M  # noqa: E402

WS = Path(__file__).resolve().parent.parent
OUT = WS / "static" / "krea2-base-thumbs"
OUT.mkdir(parents=True, exist_ok=True)

PROMPT = ("1girl, upper body, looking at viewer, plain gradient background, soft rim light, "
          "masterpiece, very aesthetic, anime illustration")
SEED = 20261122
W, H = 832, 1216


def safe(n: str) -> str:
    return "".join(c if (c.isalnum() or c in "-_") else "_" for c in n)[:70]


def main() -> None:
    api = "http://127.0.0.1:8765"
    tk = (WS / "data" / "token.txt").read_text(encoding="utf-8").strip()
    d = json.load(urllib.request.urlopen(f"{api}/api/krea2/base-models?k={tk}", timeout=60))
    for m in d["models"]:
        name = m["name"]
        dest = OUT / (safe(name) + ".jpg")
        if dest.exists():
            print(f"跳过（已有）: {name}", flush=True)
            continue
        g = K.build_graph(PROMPT, width=W, height=H, seed=SEED, quality="std",
                          loras=[], unet=m["file"])
        t0 = time.time()
        try:
            pid = M.submit(g, "k2base")
        except Exception as exc:  # noqa: BLE001
            print(f"{name}: 提交失败 {str(exc)[:100]}", flush=True)
            continue
        ok = False
        while time.time() - t0 < 600:
            time.sleep(3)
            rec = M.history(pid)
            if not rec:
                continue
            st = (rec.get("status") or {}).get("status_str")
            if st not in ("success", "error"):
                continue
            if st == "error":
                print(f"{name}: 失败", flush=True)
                break
            imgs = M.images_all(rec)
            if not imgs:
                break
            it = imgs[0]
            q = urllib.parse.urlencode({"filename": it["filename"], "subfolder": it.get("subfolder", ""),
                                        "type": it.get("type", "output")})
            raw = urllib.request.urlopen("http://127.0.0.1:8188/view?" + q, timeout=180).read()
            dest.write_bytes(raw)
            print(f"{name}: {round(time.time()-t0)}s -> {dest.name}", flush=True)
            ok = True
            break
        if not ok:
            print(f"{name}: 没出图", flush=True)


if __name__ == "__main__":
    main()
