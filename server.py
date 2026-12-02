# -*- coding: utf-8 -*-
"""
Anima 四组随机 · 手机端服务

把 ComfyUI 的「▶▷Anima-四组随机（DeepSeek）」工作流包成一个 HTTP 服务：
  * POST /api/generate  {theme, adult, count, resolution}  -> 立刻返回 job id
  * GET  /api/job/{id}                                     -> 进度 / 图片 / 最终提示词
  * GET  /api/jobs                                         -> 最近的任务
  * GET  /（手机网页）
  * GET  /api/health

启动:  python server.py            （默认 0.0.0.0:8765）
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import gc
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import zlib
import threading
import time
import uuid
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import urllib.parse

import httpx
import uvicorn
from fastapi import FastAPI, File, Form, UploadFile, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image

import anima_core as core
import h3_video_core as h3vid
import charsheet_core as cscore
import k2_core as k2core
import krea_anime_core as kaanime
import k2_prompt_engine as k2engine
import same_core as samecore
import mj_core as mjcore
import safety

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
try:
    import mj_prompt as mjlib
except Exception:  # noqa: BLE001
    mjlib = None

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
STATIC = HERE / "static"
CONFIG_PATH = HERE / "config.json"
JOBS_PATH = DATA / "jobs.json"
THUMBS = DATA / "thumbs"
VIEWS = DATA / "views"

# 「看图」用的中间尺寸：原图 6MB 的 PNG，缩到 1440 长边存 JPEG 只有 300~500KB
VIEW_MAX = 1440
VIEW_QUALITY = 92
IMMUTABLE = "public, max-age=2592000, immutable"

import paths_cfg as _pc

COMBO_OUTPUT = _pc.COMFY_OUTPUT

DEFAULT_CONFIG = {
    "token": "",
    "require_token": False,
    "port": 8765,
    "host": "0.0.0.0",
    "comfy": "http://127.0.0.1:8188",
    "comfyui_dir": str(_pc.COMFYUI_DIR),
    "output_dir": str(COMBO_OUTPUT),
    "default_theme": "白发",
    "default_adult": False,
    "default_count": 4,
    "default_resolution": core.DEFAULT_RESOLUTION,
    "max_jobs_kept": 3000,
}

STAGE_QUEUED = "排队中"
STAGE_LLM = "抽签 + DeepSeek 整理中"
STAGE_RENDER = "渲染中"


@asynccontextmanager
async def lifespan(_: FastAPI):
    _load_jobs()
    try:
        print("补回历史图:", import_archive(), "条")
    except Exception as _exc:  # noqa: BLE001
        print("历史图补回失败", _exc)
    task = asyncio.create_task(worker())
    task_prog = asyncio.create_task(progress_listener())
    task_h3 = asyncio.create_task(_h3_reconcile())
    try:
        yield
    finally:
        task.cancel()
        task_prog.cancel()
        task_h3.cancel()


app = FastAPI(title="Anima 四组随机 API", docs_url="/api/docs",
              openapi_url="/api/openapi.json", lifespan=lifespan)
# JSON 和页面都压一下：外网线路下 /api/jobs 这种大响应能小一个数量级
try:
    from starlette.middleware.gzip import GZipMiddleware

    app.add_middleware(GZipMiddleware, minimum_size=800)
except Exception:  # noqa: BLE001
    pass


@app.middleware("http")
async def static_cache_headers(request: Request, call_next):
    """静态资源必须回源校验（no-cache + ETag）：改完页面手机上刷新就生效，
    不然 1 天的强缓存会让旧 JS 一直跑（踩过：删图逻辑改了但手机还在跑老脚本）。"""
    resp = await call_next(request)
    path = request.url.path
    if path.startswith("/static/"):
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "no-store"
        if path.endswith(".js"):
            print(f"[static] {path}?{request.url.query}", flush=True)
    return resp


# ---------------------------------------------------------------- config / jobs

def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as exc:  # noqa: BLE001
            print("config.json 读坏了，用默认值:", exc)
    # 口令单独存一份：config.json 被重写或读坏都不会换口令
    token_file = DATA / "token.txt"
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        token = ""
    if not token:
        token = str(cfg.get("token") or "").strip() or secrets.token_urlsafe(12)
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        token_file.write_text(token, encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    cfg["token"] = token
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


CFG = load_config()
COMBO_OUTPUT = Path(CFG["output_dir"])
COMBO_INPUT = COMBO_OUTPUT.parent / "input"
VIDEO_OUT = COMBO_OUTPUT / "vupscale"
VIDEO_EXTS = (".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi")
VIDEO_MAX_MB = 800
CORE = core

DATA.mkdir(parents=True, exist_ok=True)
THUMBS.mkdir(parents=True, exist_ok=True)
VIEWS.mkdir(parents=True, exist_ok=True)

JOBS: dict[str, dict[str, Any]] = {}
JOB_ORDER: list[str] = []
JOBS_LOCK = asyncio.Lock()
WORK_QUEUE: asyncio.Queue[str] = asyncio.Queue()

# ComfyUI websocket 报过来的采样进度：prompt_id -> {value, max}
# （这版 ComfyUI 只把事件推给自家前端，收不到时用下面的耗时估算兜底）
STEP_PROGRESS: dict[str, dict[str, int]] = {}
# 采样预览帧：prompt_id -> {jpeg: bytes, ts: float}
PREVIEW: dict[str, dict[str, Any]] = {}
CURRENT_PID: dict[str, str] = {"pid": ""}

# 每张图的耗时估计（秒），用真实耗时做指数平滑，进度百分比靠它推进
EST: dict[str, float] = {"anima": 30.0, "mj": 85.0}


def _job_kind(job: dict[str, Any]) -> str:
    return "mj" if job.get("kind") == "mj" else "anima"


def _estimate_fraction(job: dict[str, Any]) -> float:
    """当前这一轮跑到哪了（0~0.95），按已用时 / 预计用时估算。"""
    if job.get("status") != "running":
        return 0.0
    started = float(job.get("round_started") or 0)
    if not started:
        return 0.0
    per_round = max(1, int(job.get("count") or 1))
    expect = max(3.0, float(EST[_job_kind(job)]) * per_round)
    return max(0.0, min(0.95, (time.time() - started) / expect))


def _bump_estimate(job: dict[str, Any], seconds: float) -> None:
    """用这一轮的真实耗时修正估计值（指数平滑 0.3）。"""
    if seconds <= 0:
        return
    key = _job_kind(job)
    EST[key] = 0.7 * EST[key] + 0.3 * seconds

# ComfyUI 的进度事件只发给「提交任务的那个 clientId」（execution.py 里带着 server.client_id），
# 所以监听连接和所有提交都必须用同一个固定 id，否则收不到。
WS_CLIENT_ID = "anima-api"
WS_STATE: dict[str, Any] = {"connected": False, "events": 0, "last": 0.0, "error": ""}


async def progress_listener() -> None:
    """连 ComfyUI 的 /ws，把每个 prompt 的采样步数记下来，前端才能显示真实百分比。"""
    try:
        import websockets
    except Exception:  # noqa: BLE001
        return
    base = CFG["comfy"].rstrip("/")
    url = base.replace("http://", "ws://").replace("https://", "wss://") + "/ws?clientId=" + WS_CLIENT_ID
    while True:
        try:
            async with websockets.connect(url, max_size=2 ** 22, open_timeout=8, ping_interval=20) as ws:
                WS_STATE.update(connected=True, error="")
                async for raw in ws:
                    WS_STATE["last"] = time.time()
                    WS_STATE["events"] = int(WS_STATE["events"]) + 1
                    # 二进制帧：前 4 字节是事件类型（1=PREVIEW_IMAGE，2=带元数据预览），
                    # 接下来 4 字节是图片格式（1=JPEG，2=PNG），实际图片字节从偏移 8 开始
                    if isinstance(raw, (bytes, bytearray)):
                        if len(raw) > 12:
                            etype = int.from_bytes(raw[:4], "big")
                            if etype in (1, 2):
                                pid_now = CURRENT_PID.get("pid") or ""
                                if pid_now:
                                    payload_b = bytes(raw[8:]) if etype == 1 else bytes(raw[4:])
                                    j_idx = payload_b.find(b"\xff\xd8\xff")
                                    p_idx = payload_b.find(b"\x89PNG")
                                    if j_idx >= 0 and (p_idx < 0 or j_idx < p_idx):
                                        img_bytes, mime = payload_b[j_idx:], "image/jpeg"
                                    elif p_idx >= 0:
                                        img_bytes, mime = payload_b[p_idx:], "image/png"
                                    else:
                                        img_bytes, mime = payload_b, "image/jpeg"
                                    PREVIEW[pid_now] = {"jpeg": img_bytes, "mime": mime, "ts": time.time()}
                        continue
                    try:
                        msg = json.loads(raw)
                    except Exception:  # noqa: BLE001
                        continue
                    kind = msg.get("type")
                    data = msg.get("data") or {}
                    pid = data.get("prompt_id")
                    if not pid:
                        continue
                    if kind in ("execution_start", "executing"):
                        CURRENT_PID["pid"] = pid
                    if kind == "progress":
                        STEP_PROGRESS[pid] = {
                            "value": int(data.get("value") or 0),
                            "max": max(1, int(data.get("max") or 1)),
                        }
                    elif kind == "execution_start":
                        STEP_PROGRESS.setdefault(pid, {"value": 0, "max": 1})
                    elif kind in ("execution_error", "execution_interrupted"):
                        STEP_PROGRESS.pop(pid, None)
                        PREVIEW.pop(pid, None)
                    elif kind == "executing" and data.get("node") is None:
                        STEP_PROGRESS.pop(pid, None)
        except Exception:  # noqa: BLE001
            await asyncio.sleep(3)


def _load_jobs() -> None:
    if not JOBS_PATH.exists():
        return
    try:
        raw = json.loads(JOBS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    for job in raw.get("jobs", []):
        jid = job.get("id")
        if not jid:
            continue
        if job.get("status") in ("queued", "running"):
            job["status"] = "error"
            job["stage"] = "服务重启，任务中断"
            job["error"] = "服务重启，任务中断"
        JOBS[jid] = job
        JOB_ORDER.append(jid)
    print(f"载入 {len(JOB_ORDER)} 条历史任务", flush=True)


ARCHIVE_DIRS = ("anima_api", "mj_api", "charsheet", "V6", "upscale", "Video", "Krea2", "same", "mega", "qwen21")


def _classify_archive_file(sub: str, name: str) -> tuple[str, str, str, bool]:
    """根据子目录与文件名精确归类：(kind, album, model_label, is_video)。"""
    sub_l = sub.lower()
    name_l = name.lower()
    is_vid = name_l.endswith((".mp4", ".webm", ".mov", ".mkv", ".m4v"))
    if sub_l.startswith("qwen21"):
        return "mj", "Qwen2.1 9步", "Qwen2.1 9步", is_vid
    if sub_l.startswith("charsheet"):
        return "mj", "角色图", "角色设定图", is_vid
    if sub_l.startswith("v6"):
        return "v6", "V6", "Anima V6", is_vid
    if sub_l.startswith("upscale"):
        return ("vupscale" if is_vid else "upscale"), ("视频" if is_vid else "放大"), ("视频放大" if is_vid else "图片放大"), is_vid
    if sub_l.startswith("video"):
        return "video", "H3 视频", "H3 视频", True
    if sub_l.startswith("krea2") or name_l.startswith("krea2anime_"):
        return "mj", "Krea2 动漫", "Krea2 动漫", is_vid
    if name_l.startswith("k2real_"):
        return "mj", "漫转真", "漫转真 · K2", is_vid
    if name_l.startswith("k2second_"):
        return "mj", "二采", "Krea2 二采", is_vid
    if sub_l.startswith("same"):
        return "mj", "同人四组", "同人四组", is_vid
    if sub_l.startswith("mega"):
        return "mj", "巨构", "巨构巨物", is_vid
    if sub_l.startswith("mj_api"):
        return "mj", "MJ 4.5", "MJ 4.5", is_vid
    return "anima", "Anima", "Anima", is_vid


def import_archive(limit_files: int = 2500) -> int:
    """把输出目录里没有对应任务记录的老图/视频补成“历史条目”，按相册精准归类并隐藏一采草稿。"""
    known: set[str] = set()
    for job in JOBS.values():
        for im in job.get("images") or []:
            key = f"{im.get('subfolder') or ''}/{im.get('filename') or ''}"
            known.add(key)
    made = 0
    files: list[tuple[float, str, str]] = []
    for d in ARCHIVE_DIRS:
        root = COMBO_OUTPUT / d
        if not root.is_dir():
            continue
        exts = ("*.png", "*.mp4") if d in ("Video", "upscale") else ("*.png",)
        for pat in exts:
            for p in root.rglob(pat):
                # 有一采/二采配对的草稿图留在磁盘，不单独展示进画廊
                pl = p.name.lower()
                if "_pass1" in pl or "_draft" in pl:
                    continue
                try:
                    rel = p.relative_to(COMBO_OUTPUT)
                except ValueError:
                    continue
                sub = str(rel.parent).replace("\\", "/")
                key = f"{'' if sub == '.' else sub}/{p.name}"
                if key in known:
                    continue
                files.append((p.stat().st_mtime, sub, p.name))
    files.sort(reverse=True)
    for mtime, sub, name in files[:limit_files]:
        jid = "arc" + __import__("hashlib").md5(f"{sub}/{name}".encode()).hexdigest()[:8]
        if jid in JOBS:
            continue
        kind, album, mlabel, is_vid = _classify_archive_file(sub, name)
        im_obj: dict[str, Any] = {
            "index": 0, "role": "final", "filename": name,
            "subfolder": "" if sub == "." else sub,
        }
        if is_vid:
            im_obj["kind"] = "video"
        job = {
            "id": jid, "kind": kind, "album": album,
            "created": mtime, "started": mtime, "finished": mtime,
            "prompt": "", "count": 1, "rounds": 1, "total_images": 1, "done_images": 1,
            "status": "done", "stage": "历史", "archived": True,
            "images": [im_obj],
            "model_label": mlabel, "look_label": "",
        }
        JOBS[jid] = job
        JOB_ORDER.append(jid)
        made += 1
    JOB_ORDER.sort(key=lambda j: JOBS[j].get("created", 0))
    return made


def _save_jobs() -> None:
    # 磁盘补回的历史条目不入库：每次启动扫目录重建，避免 jobs.json 越滚越大
    jobs = [JOBS[j] for j in JOB_ORDER if j in JOBS and not JOBS[j].get("archived")]
    tmp = JOBS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({"jobs": jobs}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(JOBS_PATH)


def _remember(job: dict[str, Any]) -> None:
    JOBS[job["id"]] = job
    JOB_ORDER.append(job["id"])
    while len(JOB_ORDER) > int(CFG["max_jobs_kept"]):
        old = JOB_ORDER.pop(0)
        JOBS.pop(old, None)
    _save_jobs()


_LAST_SAVE: dict[str, float] = {}


async def touch(job: dict[str, Any], force: bool = False) -> None:
    """落盘任务状态；进度类更新节流，避免每 1.2 秒写一次磁盘。"""
    async with JOBS_LOCK:
        now = time.time()
        if not force and now - _LAST_SAVE.get(job["id"], 0) < 4:
            return
        _LAST_SAVE[job["id"]] = now
        _save_jobs()


# ---------------------------------------------------------------- helpers

import variants_store


def _link_variant_job(job: dict[str, Any] | None, payload: dict[str, Any], mode: str,
                      prompt_used: str = "") -> None:
    if not job:
        return
    vid = str(payload.get("variant_id") or "").strip()
    viid = str(payload.get("variant_item_id") or "").strip()
    if not vid or not viid:
        return
    job["variant_ref"] = {"variant_id": vid, "item_id": viid, "mode": mode}
    try:
        variants_store.link_job(vid, viid, str(job.get("id") or ""), mode=mode, prompt_used=prompt_used)
    except Exception:  # noqa: BLE001
        pass


async def _k2_watch(pid: str, limit: int = 240) -> None:
    """后台兜底监控 Krea2 / 漫转真任务：即使前端切页或锁屏，也能把成图写回 JOBS。"""
    for _ in range(limit):
        await asyncio.sleep(3)
        jid = K2_PID2JOB.get(pid)
        job = JOBS.get(jid) if jid else None
        if job and job.get("status") in ("done", "error", "cancelled"):
            return
        try:
            st = await asyncio.to_thread(k2core.status, pid)
        except Exception:  # noqa: BLE001
            continue
        if st.get("status") in ("done", "error"):
            try:
                _k2_finish(pid, st)
            except Exception:  # noqa: BLE001
                pass
            return


def check_token(request: Request) -> None:
    """口令校验：config.json 里 require_token=false（默认）时直接放开，不需要 ?k=。"""
    if not CFG.get("require_token"):
        return
    supplied = request.headers.get("x-token") or request.query_params.get("k") or ""
    if not secrets.compare_digest(supplied, CFG["token"]):
        raise HTTPException(status_code=401, detail="口令不对（把地址里的 ?k= 带上）")


def job_public(job: dict[str, Any]) -> dict[str, Any]:
    out = dict(job)
    # 相册（工作流）归类：画廊按这个分组
    if not out.get("album"):
        jid = str(out.get("id") or "")
        label = str(out.get("model_label") or "")
        k = out.get("kind")
        if jid.startswith("k2") or "漫转" in label or "二采" in label:
            out["album"] = "二采" if "二采" in label else "漫转真"
        elif k == "upscale":
            out["album"] = "放大"
        elif k in ("video", "vupscale"):
            out["album"] = "视频"
        elif k == "mj":
            lab = label.lower()
            out["album"] = "MOSS 一采" if ("一采" in label or "moss1" in lab) else "MJ 4.5"
        else:
            out["album"] = "Anima"
    # 老任务没有 kind 字段，画廊按 kind 筛会整批漏掉；这里补一个默认值
    if not out.get("kind"):
        pid = str(out.get("id") or "")
        out["kind"] = "mj" if pid.startswith(("mj", "k2")) else "anima"
    total = job.get("total_images") or job.get("count", 4)
    done = job.get("done_images", 0)
    out["progress"] = round(min(1.0, done / total), 3) if total else 0.0
    # 当前这张的采样步数（ComfyUI websocket 报的），前端用它画细腻一点的进度
    step = STEP_PROGRESS.get(str(job.get("prompt_id") or ""))
    if step and job.get("status") in ("running", "queued"):
        value = int(step.get("value") or 0)
        mx = max(1, int(step.get("max") or 1))
        out["step"] = {"value": value, "max": mx, "percent": round(100 * value / mx)}
    elif job.get("status") == "running" and job.get("round_started"):
        # 拿不到真实采样进度时，按已用时推一个平滑的百分比（标注 estimated）
        frac = _estimate_fraction(job)
        done_now = min(1.0, (done + frac) / total) if total else 0.0
        out["step"] = {"value": round(frac * 100), "max": 100,
                       "percent": round(done_now * 100), "estimated": True}
    if job.get("status") == "running":
        out["elapsed"] = round(time.time() - job.get("started", time.time()), 1)
    elif job.get("status") == "done" and job.get("started") and job.get("finished"):
        out["elapsed"] = round(job["finished"] - job["started"], 1)
    # 图片 URL 带上文件名指纹：删图会让同一任务里的图重新编号，序号会指向别的图，
    # 而浏览器按 URL 缓存缩略图/大图（immutable），不加指纹就会出现“缩略图和大图不匹配”
    def _imgver(im: dict[str, Any]) -> str:
        # 2026-11-21 重建过 jobs.json / 清过缩略图缓存：加个批次标签，强制手机端丢掉旧的缓存 URL
        seed = f"{im.get('filename') or ''}|{im.get('subfolder') or ''}|r20261121b"
        return format(zlib.crc32(seed.encode("utf-8")) & 0xFFFFFFFF, "08x")

    def _media_urls(im: dict[str, Any]) -> dict[str, str]:
        ver = _imgver(im)
        _fn = str(im.get("filename") or "").lower()
        if im.get("kind") == "video" or _fn.endswith((".mp4", ".webm", ".mov", ".mkv")):
            base = f"/api/job/{job['id']}/video/{im['index']}?v={ver}"
            return {"thumb": f"/api/job/{job['id']}/poster/{im['index']}?v={ver}",
                    "view": base, "full": base}
        return {"thumb": f"/api/job/{job['id']}/thumb/{im['index']}?v={ver}",
                "view": f"/api/job/{job['id']}/view/{im['index']}?v={ver}",
                "full": f"/api/job/{job['id']}/img/{im['index']}?v={ver}"}

    out["images"] = [{**im, **_media_urls(im)} for im in job.get("images", [])]
    return out


def comfy_online() -> bool:
    try:
        r = mjcore.http_get(CFG["comfy"] + "/system_stats", timeout=3)
        return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False


def _scan_output(prefix: str, count: int) -> int:
    """数一数已经落盘的图（prefix 形如 anima_api/20261116-220512）。"""
    folder = COMBO_OUTPUT / Path(prefix).parent
    base = Path(prefix).name
    if not folder.is_dir():
        return 0
    seen: set[int] = set()
    for p in folder.glob(base + "_g*.png"):
        m = re.search(r"_g(\d+)_", p.name)
        if m:
            seen.add(int(m.group(1)))
    return len([i for i in seen if 1 <= i <= count])


def _view_url(comfy: str, item: dict[str, Any]) -> str:
    params = httpx.QueryParams({
        "filename": item["filename"],
        "subfolder": item.get("subfolder", ""),
        "type": item.get("type", "output"),
    })
    return f"{comfy}/view?{params}"


def _image_path(item: dict[str, Any]) -> Path | None:
    sub = item.get("subfolder") or ""
    p = COMBO_OUTPUT / sub / item["filename"] if sub else COMBO_OUTPUT / item["filename"]
    return p if p.is_file() else None


# ---------------------------------------------------------------- worker

async def run_upscale_job(job: dict[str, Any]) -> None:
    """只放大：提交一张图的放大图，轮询到出图。"""
    job["status"] = "running"
    job["stage"] = "放大中"
    job.setdefault("started", time.time())
    await touch(job, force=True)
    graph = mjcore.build_upscale_graph(
        image=job["source_image"], factor=float(job.get("factor") or 2.0),
        method=str(job.get("method") or "seedvr2"), prefix=job["prefix"],
        prompt=str(job.get("upscale_prompt") or ""))
    pid = await asyncio.to_thread(mjcore.submit, graph, WS_CLIENT_ID)
    job["prompt_id"] = pid
    started = time.time()
    while True:
        if job.get("cancel_requested") or job.get("status") == "error":
            raise RuntimeError(job.get("error") or "已取消")
        if time.time() - started > 1800:
            raise RuntimeError("等了 30 分钟还没跑完")
        rec = await asyncio.to_thread(mjcore.history, pid)
        if rec:
            break
        await asyncio.sleep(2)

    outs = (rec or {}).get("outputs") or {}
    images: list[dict[str, Any]] = []
    for node in outs.values():
        for im in node.get("images") or []:
            if im.get("type") not in (None, "output"):
                continue
            images.append({"index": len(images) + 1, "role": "final",
                           "filename": im["filename"],
                           "subfolder": im.get("subfolder", "")})
    if not images:
        raise RuntimeError("ComfyUI 没返回图片")
    job["images"] = images
    job["done_images"] = len(images)
    job["status"] = "done"
    job["stage"] = "完成"
    job["finished"] = time.time()
    await touch(job, force=True)


async def run_video_upscale_job(job: dict[str, Any]) -> None:
    """高清视频放大：提交一条视频放大图，轮询到 mp4 落盘（长片允许跑很久）。"""
    job["status"] = "running"
    job["stage"] = "视频放大中"
    job.setdefault("started", time.time())
    await touch(job, force=True)
    engine = str(job.get("engine") or "recavsr")
    graph = mjcore.build_video_upscale_graph(
        video=job["video"], engine=engine,
        scale=float(job.get("factor") or 4.0),
        resolution=int(job.get("resolution") or 1080),
        fps=float(job.get("fps") or 24.0),
        kv_offload=bool(job.get("kv_offload", True)),
        color_fix=str(job.get("color_fix") or "none"),
        seed=int(job.get("seed") or 42),
        frame_gen=int(job.get("frame_gen") or 1),
        prefix=job["prefix"])
    pid = await asyncio.to_thread(mjcore.submit, graph, WS_CLIENT_ID)
    job["prompt_id"] = pid
    started = time.time()
    while True:
        if job.get("cancel_requested") or job.get("status") == "error":
            raise RuntimeError(job.get("error") or "已取消")
        if time.time() - started > 7200:
            raise RuntimeError("等了 2 小时还没跑完")
        rec = await asyncio.to_thread(mjcore.history, pid)
        if rec:
            break
        # 长片没有细进度可拿，至少让页面别看着像卡死
        mins = int((time.time() - started) // 60)
        if mins:
            job["stage"] = f"视频放大中 · 已跑 {mins} 分钟"
        await asyncio.sleep(3)

    outs = (rec or {}).get("outputs") or {}
    videos: list[dict[str, Any]] = []
    for node in outs.values():
        for im in node.get("images") or []:
            if im.get("type") not in (None, "output"):
                continue
            if not str(im.get("filename") or "").lower().endswith(tuple(VIDEO_EXTS)):
                continue
            meta = im.get("metadata") or {}
            videos.append({"index": len(videos) + 1, "role": "video", "kind": "video",
                           "filename": im["filename"], "subfolder": im.get("subfolder", ""),
                           "meta": {"width": meta.get("width"), "height": meta.get("height"),
                                    "fps": meta.get("fps"), "duration": meta.get("duration"),
                                    "frame_count": meta.get("frame_count")}})
    if not videos:
        raise RuntimeError("ComfyUI 没返回视频")
    # 抽一帧当封面，页面里先看得到东西
    for v in videos:
        p = _image_path(v)
        if not p:
            continue
        poster = THUMBS / f"{job['id']}_{v['index']}.jpg"
        if not poster.is_file():
            await asyncio.to_thread(mjcore.poster_from_video, p, poster)
    job["images"] = videos
    job["done_images"] = len(videos)
    job["videos"] = videos
    job["status"] = "done"
    job["stage"] = "完成"
    job["finished"] = time.time()
    await touch(job, force=True)


async def worker() -> None:
    while True:
        jid = await WORK_QUEUE.get()
        job = JOBS.get(jid)
        if not job:
            continue
        # 排队期间被取消/已结束的任务，不要再拿去跑（否则取消形同虚设，白占显存）
        if job.get("status") in ("error", "done"):
            WORK_QUEUE.task_done()
            continue
        try:
            if job.get("kind") == "mj":
                await run_mj_job(job)
            elif job.get("kind") == "upscale":
                await run_upscale_job(job)
            elif job.get("kind") == "vupscale":
                await run_video_upscale_job(job)
            else:
                await run_job(job)
        except Exception as exc:  # noqa: BLE001
            job["status"] = "error"
            job["error"] = str(exc)
            job["stage"] = "出错"
            job["finished"] = time.time()
            await touch(job, force=True)
        finally:
            WORK_QUEUE.task_done()


async def _run_anima_round(job: dict[str, Any], rnd: int = 0) -> None:
    """跑一轮（job["count"] 张）。多轮时每轮独立 prefix、重新抽 seed；出错抛异常。"""
    rounds = max(1, int(job.get("rounds") or 1))
    per = max(1, int(job["count"]))
    prefix = job["prefix"] if rounds <= 1 else f"{job['prefix']}_r{rnd + 1}"
    tag = f"第 {rnd + 1}/{rounds} 轮 · " if rounds > 1 else ""
    _artist = (job.get("artist") or "").strip()
    _theme = (f"{_artist}, {job['theme']}" if _artist else job["theme"])
    graph, seeds = core.build_graph(
        theme=_theme, adult=job["adult"], count=per,
        resolution=job["resolution"], seeds=None, prefix=prefix,
        model=job.get("model") or core.DEFAULT_ANIMA_MODEL,
        rewrite=str(job.get("rewrite") or "deepseek"),
        gender=str(job.get("gender") or "female"),
        blender=bool(job.get("blender")),
        random_clothing=bool(job.get("random_clothing", True)),
        random_scene=bool(job.get("random_scene", True)),
    )
    # AniFrame 风格：换第 3 条 LoRA + 官方推荐采样参数
    try:
        _style = str(job.get("style") or "")
        if _style in ("anifr", "anifr_dreamy") and "11" in graph:
            _l = graph["11"]["inputs"]
            _l["lora_3_名称"] = ("anima\\ANIFR_Dreamy.safetensors" if _style == "anifr_dreamy"
                                 else "anima\\ANIFR_V1.1.safetensors")
            _l["权重_3_强度"] = 0.9
            for _k, _v in graph.items():
                if _v.get("class_type") == "KSampler":
                    _v["inputs"].update({"steps": 30, "cfg": 4.5,
                                         "sampler_name": "er_sde", "scheduler": "simple"})
            job["model_label"] = "AniFrame 照片感"
    except Exception as _e:  # noqa: BLE001
        print("[anima] AniFrame 风格套用失败:", _e, flush=True)
    job["seeds"] = seeds
    job["stage"] = tag + "正在提交给 ComfyUI"
    await touch(job, force=True)

    try:
        pid = await asyncio.to_thread(core.submit, graph, WS_CLIENT_ID)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"提交失败：{exc}") from exc

    job["prompt_id"] = pid
    if job.get("cancel_requested"):
        try:
            await asyncio.to_thread(mjcore.http_post, CFG["comfy"] + "/interrupt", timeout=10)
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError("已取消")
    job["status"] = "queued"
    job["stage"] = tag + STAGE_QUEUED
    await touch(job, force=True)

    started = time.time()
    missing = 0
    while True:
        if job.get("cancel_requested") or job.get("status") == "error":
            raise RuntimeError(job.get("error") or "已取消")
        if time.time() - started > 900:
            raise RuntimeError("等了 15 分钟还没跑完")

        rec = await asyncio.to_thread(core.history, pid)
        if rec:
            break

        # —— 进度：排队位置 / 已落盘几张
        try:
            q = (await asyncio.to_thread(mjcore.http_get, CFG["comfy"] + "/queue", timeout=5)).json()
        except Exception:  # noqa: BLE001
            q = {}
        running = [it[1] for it in (q.get("queue_running") or []) if len(it) > 1]
        pending = [it[1] for it in (q.get("queue_pending") or []) if len(it) > 1]
        if pid in running or pid in pending:
            missing = 0
        else:
            missing += 1
            if missing >= 15:
                raise RuntimeError("ComfyUI 那边找不到这个任务了（可能被别的操作打断）")
        if pid in running:
            if not job.get("started"):
                job["started"] = time.time()
            if job["status"] != "running":
                job["status"] = "running"
                job["started"] = job.get("started") or time.time()
                job["round_started"] = time.time()
                job["stage"] = tag + STAGE_LLM
                await touch(job, force=True)
            done = await asyncio.to_thread(_scan_output, prefix, per)
            if done != job.get("round_done", 0):
                job["round_done"] = done
                job["stage"] = f"{tag}{STAGE_RENDER} {done}/{per}"
                await touch(job)
            elif done == 0 and job.get("stage") != tag + STAGE_LLM:
                job["stage"] = tag + STAGE_LLM
                await touch(job)
        elif pid in pending:
            pos = pending.index(pid) + 1
            if job.get("queue_position") != pos:
                job["queue_position"] = pos
                job["stage"] = tag + f"排队中（第 {pos} 位）"
                await touch(job)
        await asyncio.sleep(1.2)

    # —— 结束：解析结果
    status = (rec.get("status") or {}).get("status_str")
    if status != "success":
        msg = "执行失败"
        for m in (rec.get("status") or {}).get("messages", []):
            if m and m[0] == "execution_error":
                msg = (m[1].get("exception_message") or msg)[:500]
        raise RuntimeError(msg)

    images = core.images_of(rec)
    texts = core.texts_of(rec)
    job["images"] = images
    job["prompts"] = [{"index": i, "text": texts.get(i, "")} for i in range(1, per + 1)]
    _bump_estimate(job, (time.time() - float(job.get("round_started") or time.time())) / per)

    # 顺手把「这一轮抽到的原始标签」带回去，方便手机上回看
    try:
        tags: dict[int, str] = {}
        for im in images:
            p = _image_path(im)
            if p:
                tags = await asyncio.to_thread(core.tags_from_png, p, job["adult"])
                break
        job["tags"] = [{"index": i, "text": tags.get(i, "")} for i in range(1, per + 1)]
    except Exception:  # noqa: BLE001
        job["tags"] = []


async def run_job(job: dict[str, Any]) -> None:
    """按 job["rounds"] 连跑多轮，每轮 count 张；图片索引跨轮累加。"""
    rounds = max(1, min(99, int(job.get("rounds") or 1)))
    per = max(1, int(job["count"]))
    job["total_images"] = per * rounds
    images_all: list[dict[str, Any]] = []
    prompts_all: list[dict[str, Any]] = []
    tags_all: list[dict[str, Any]] = []
    seeds_all: list[dict[str, Any]] = []

    for rnd in range(rounds):
        if job.get("status") == "error":
            job["images"] = list(images_all)
            job["done_images"] = len(images_all)
            await touch(job, force=True)
            return
        try:
            job["round_done"] = 0
            await _run_anima_round(job, rnd)
        except Exception as exc:  # noqa: BLE001
            # 用户取消时 cancel_job 已经把状态和文案写好了，别覆盖成"出错"
            if job.get("status") != "error":
                job.update(status="error", stage="出错", error=str(exc), finished=time.time())
            job["images"] = list(images_all)
            job["done_images"] = len(images_all)
            await touch(job, force=True)
            return

        off = len(images_all)
        for k, im in enumerate(job.get("images") or [], 1):
            item = dict(im)
            item["index"] = off + k
            item["round"] = rnd + 1
            images_all.append(item)
        for key, bag in (("prompts", prompts_all), ("tags", tags_all), ("seeds", seeds_all)):
            for entry in job.get(key) or []:
                row = dict(entry)
                row["index"] = off + int(entry.get("index", 1))
                row["round"] = rnd + 1
                bag.append(row)

        job["images"] = list(images_all)
        job["prompts"] = list(prompts_all)
        job["tags"] = list(tags_all)
        job["seeds"] = list(seeds_all)
        job["done_images"] = len(images_all)
        job["status"] = "running"
        if rounds > 1:
            job["stage"] = (f"第 {rnd + 1}/{rounds} 轮完成 · 累计 "
                            f"{len(images_all)}/{job['total_images']} 张")
            await touch(job, force=True)

    job["status"] = "done"
    job["stage"] = "完成"
    job["finished"] = time.time()
    await touch(job, force=True)
    await asyncio.to_thread(_prewarm, job)


# ---------------------------------------------------------------- MJ 任务

def _scan_mj_output(prefix: str, total: int) -> int:
    folder = COMBO_OUTPUT / Path(prefix).parent
    base = Path(prefix).name
    if not folder.is_dir():
        return 0
    return min(total, len(list(folder.glob(base + "_*.png"))))


def _comfy_input_dir() -> Path | None:
    """ComfyUI 的 input 目录：LoadImage 只认这里面的文件名。"""
    try:
        p = Path(CFG["output_dir"]).parent / "input"
        return p if p.is_dir() else None
    except Exception:  # noqa: BLE001
        return None


def _stage_for_i2i(src: Path, jid: str) -> str:
    """把源图拷进 ComfyUI 的 input 目录，返回 LoadImage 能用的文件名。"""
    d = _comfy_input_dir()
    if d is None:
        raise HTTPException(500, "找不到 ComfyUI 的 input 目录，检查 config.json 的 output_dir")
    name = f"anima_src_{jid}{src.suffix.lower() or '.png'}"
    shutil.copyfile(src, d / name)
    return name


async def _h3_refine(job: dict[str, Any], out: list[dict[str, Any]], prefix: str,
                      index: int) -> list[dict[str, Any]]:
    """H3 出图后可选地过一遍 MOSS+Krea2 二采（比单纯 Krea2 干净、也快）。"""
    if not job.get("refine"):
        return out
    raw = out[0]
    path = _image_path(raw)
    if not path:
        return out
    job["stage"] = f"第 {index + 1}/{job['count']} 张 · 二采精修"
    await touch(job, force=True)
    try:
        staged = _stage_for_i2i(path, job["id"])
        graph = mjcore.build_graph(
            prompt=job.get("prompt") or "",
            count=1, ratio=job.get("ratio") or "3:4", image=staged,
            denoise=float(job.get("refine_denoise") or 0.55),
            model=job.get("model"), krea_model=job.get("krea"),
            krea_steps=job.get("krea_steps"), krea_cfg=job.get("krea_cfg"),
            upscale_on=False, beautify=False, seed=job.get("seed"))
        pid = await asyncio.to_thread(mjcore.submit, graph, WS_CLIENT_ID)
        started = time.time()
        while time.time() - started < 900:
            if job.get("cancel_requested"):
                return out
            await asyncio.sleep(1.5)
            rec = await asyncio.to_thread(mjcore.history, pid)
            if not rec:
                continue
            if (rec.get("status") or {}).get("status_str") != "success":
                return out
            for node in (rec.get("outputs") or {}).values():
                for img in (node.get("images") or []):
                    return [
                        dict(raw, role="draft"),
                        {"index": 2, "role": "final", "filename": img["filename"],
                         "subfolder": img.get("subfolder", ""), "type": img.get("type", "output")},
                    ]
            return out
    except Exception:  # noqa: BLE001
        return out
    return out


async def _seedvr_pass(job: dict[str, Any], part: list[dict[str, Any]],
                        prefix: str) -> list[dict[str, Any]]:
    """对成品做 SeedVR2 超分（2×/4×），返回追加的图记录。"""
    try:
        scale = float(job.get("upscale_scale") or 2.0)
    except (TypeError, ValueError):
        scale = 2.0
    out: list[dict[str, Any]] = []
    src = next((im for im in part if im.get("role") == "final"), part[0] if part else None)
    if not src:
        return out
    path = _image_path(src)
    if not path:
        return out
    job["stage"] = f"SeedVR2 {scale:g}× 超分中"
    await touch(job, force=True)
    name = _stage_for_i2i(Path(path), job["id"] + "vr")
    graph = mjcore.build_seedvr2(name, scale, prefix=prefix + "_vr2", seed=666)
    pid = await asyncio.to_thread(mjcore.submit, graph, WS_CLIENT_ID)
    started = time.time()
    while time.time() - started < 1800:
        if job.get("cancel_requested"):
            return out
        await asyncio.sleep(2)
        rec = await asyncio.to_thread(mjcore.history, pid)
        if not rec:
            continue
        if (rec.get("status") or {}).get("status_str") != "success":
            return out
        for im in mjcore.images_all(rec):
            out.append(dict(im, role="放大", note=f"SeedVR2 {scale:g}×"))
        return out
    return out


async def _run_moss2_once(job: dict[str, Any], index: int, prefix: str) -> list[dict[str, Any]]:
    """MOSS 二采工作流：源图直接 MOSS 重绘（锁结构 0.85 / 幅度 0.55）+ Krea2 二采。"""
    job["stage"] = f"第 {index + 1}/{job['count']} 张 · MOSS 二采（0.55 · 锁结构）"
    await touch(job, force=True)
    graph = mjcore.build_graph(
        prompt=job.get("prompt_full") or job.get("prompt") or "",
        count=1, ratio=job.get("ratio") or "3:4", image=job["source_image"],
        denoise=float(job.get("chain_denoise") or 0.55),
        model=job.get("model"), krea_model=job.get("krea"),
        krea_steps=job.get("krea_steps"), krea_cfg=job.get("krea_cfg"),
        upscale_on=bool(job.get("upscale_on")), upscale=job.get("upscale"),
        img_scale=job.get("img_scale"), img_method=job.get("img_method"),
        upscale_model=job.get("upscale_model"),
        beautify=False,
        pose_image=(None if job.get("no_pose") else job["source_image"]),
        pose_strength=float(job.get("chain_pose") or 0.85),
        moss_steps=job.get("moss_steps"),
        final_long_edge=job.get("final_long_edge"),
        moss_loras=job.get("moss_loras"),
        krea_loras=job.get("krea_loras"),
        refusal=job.get("refusal"),
        refusal_strength=job.get("refusal_strength"),
        flow=job.get("flow"),
        prefix=prefix, seed=job.get("seed"))
    pid = await asyncio.to_thread(mjcore.submit, graph, WS_CLIENT_ID)
    if not job.get("started"):
        job["started"] = time.time()
        job["round_started"] = job["started"]
    out: list[dict[str, Any]] = []
    started = time.time()
    while time.time() - started < 1200:
        if job.get("cancel_requested"):
            raise RuntimeError("已取消")
        await asyncio.sleep(1.5)
        rec = await asyncio.to_thread(mjcore.history, pid)
        if not rec:
            continue
        if (rec.get("status") or {}).get("status_str") != "success":
            raise RuntimeError("MOSS 生成失败")
        imgs = mjcore.images_of(rec, 1)
        if imgs:
            return [dict(im, index=i + 1) for i, im in enumerate(imgs)]
        raise RuntimeError("没有输出")
    raise RuntimeError("超时")


async def _run_chain_once(job: dict[str, Any], index: int, prefix: str) -> list[dict[str, Any]]:
    """三段式：读图写词 → H3 六步 → MOSS 锁结构（一采+Krea2 二采）。"""
    src_name = job["source_image"]
    src_path = _image_path({"filename": job.get("source_file"), "subfolder": job.get("source_sub"),
                            "type": "output"}) if job.get("source_file") else None

    prompt = str(job.get("prompt_full") or job.get("prompt") or "").strip()
    if len(prompt) < 20 and src_path:
        job["stage"] = f"第 {index + 1}/{job['count']} 张 · 读图写提示词"
        await touch(job, force=True)
        try:
            ok = await asyncio.to_thread(_start_vision)
            if ok:
                prompt = await asyncio.to_thread(_vision_real_convert, src_path)
        except Exception:  # noqa: BLE001
            prompt = ""
        finally:
            try:
                await asyncio.to_thread(_stop_vision)
            except Exception:  # noqa: BLE001
                pass
    if not prompt:
        prompt = (job.get("prompt") or "").strip() or (
            "真人摄影：保持人物的姿势与服装款式，重绘成真实照片；"
            "皮肤哑光有毛孔，织物有织纹，柔和自然光，胶片质感")

    # ② H3 六步
    job["stage"] = f"第 {index + 1}/{job['count']} 张 · H3 六步"
    await touch(job, force=True)
    w, h = mjcore.h3_target_size(*_source_size(src_path)) if src_path else (1632, 2400)
    g1 = mjcore.build_h3_sigma(prompt=prompt, image=src_name, prefix=prefix + "_h3",
                               seed=job.get("seed"), width=w, height=h)
    pid = await asyncio.to_thread(mjcore.submit, g1, WS_CLIENT_ID)
    if not job.get("started"):
        job["started"] = time.time()
        job["round_started"] = job["started"]
    h3_img = await _wait_images(job, pid, 900)

    # ③ MOSS 锁结构（内容=H3 结果，骨架=源图）
    job["stage"] = f"第 {index + 1}/{job['count']} 张 · MOSS 锁结构重绘"
    await touch(job, force=True)
    h3_path = _image_path(h3_img)
    staged = await asyncio.to_thread(_stage_for_i2i, h3_path, job["id"])
    g2 = mjcore.build_graph(
        prompt=prompt, count=1, ratio=job.get("ratio") or "3:4", image=staged,
        denoise=float(job.get("chain_denoise") or 0.55),
        model=job.get("model"), krea_model=job.get("krea"),
        krea_steps=job.get("krea_steps"), krea_cfg=job.get("krea_cfg"),
        upscale_on=False, beautify=False,
        pose_image=src_name, pose_strength=float(job.get("chain_pose") or 0.85),
        seed=job.get("seed"))
    pid2 = await asyncio.to_thread(mjcore.submit, g2, WS_CLIENT_ID)
    final = await _wait_images(job, pid2, 1200)
    return [dict(h3_img, role="draft"), dict(final, index=2, role="final")]


def _source_size(path: Path | None) -> tuple[int, int]:
    if not path:
        return 1632, 2400
    try:
        from PIL import Image as _Img
        with _Img.open(path) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return 1632, 2400


async def _wait_images(job: dict[str, Any], pid: str, timeout: int) -> dict[str, Any]:
    started = time.time()
    while time.time() - started < timeout:
        if job.get("cancel_requested") or job.get("status") == "error":
            raise RuntimeError(job.get("error") or "已取消")
        await asyncio.sleep(1.5)
        rec = await asyncio.to_thread(mjcore.history, pid)
        if not rec:
            continue
        if (rec.get("status") or {}).get("status_str") != "success":
            raise RuntimeError("生成失败")
        for node in (rec.get("outputs") or {}).values():
            for img in (node.get("images") or []):
                return {"index": 1, "role": "final", "filename": img["filename"],
                        "subfolder": img.get("subfolder", ""), "type": img.get("type", "output")}
    raise RuntimeError("超时")


async def _run_h3_once(job: dict[str, Any], index: int, prefix: str) -> list[dict[str, Any]]:
    """H3 Image 编辑模式跑一张。"""
    graph = mjcore.build_h3_edit(prompt=job["prompt_full"], image=job["source_image"],
                                 prefix=prefix, seed=job.get("seed"))
    job["stage"] = f"第 {index + 1}/{job['count']} 张 · 提交中"
    await touch(job, force=True)
    pid = await asyncio.to_thread(mjcore.submit, graph, WS_CLIENT_ID)
    job["prompt_id"] = pid
    job["status"] = "queued"
    if not job.get("started"):
        job["started"] = time.time()
        job["round_started"] = job["started"]
    await touch(job, force=True)

    started = time.time()
    while True:
        if job.get("cancel_requested") or job.get("status") == "error":
            raise RuntimeError(job.get("error") or "已取消")
        if time.time() - started > 1200:
            raise RuntimeError("H3 超时")
        await asyncio.sleep(1.5)
        rec = await asyncio.to_thread(mjcore.history, pid)
        if not rec:
            continue
        st = (rec.get("status") or {}).get("status_str")
        if st != "success":
            raise RuntimeError("H3 生成失败")
        out: list[dict[str, Any]] = []
        for node in (rec.get("outputs") or {}).values():
            for img in (node.get("images") or []):
                out.append({"index": len(out) + 1, "role": "final",
                            "filename": img["filename"],
                            "subfolder": img.get("subfolder", ""),
                            "type": img.get("type", "output")})
        if out:
            return await _h3_refine(job, out, prefix, index)
        raise RuntimeError("H3 没有输出图片")


async def _run_mj_once(job: dict[str, Any], index: int, prefix: str) -> list[dict[str, Any]]:
    """跑一张，返回 final + draft。失败抛异常。"""
    graph = mjcore.build_graph(prompt=str(job.get("prompt_full") or job["prompt"]), count=1,
                               ratio=job["ratio"], prefix=prefix,
                               model=job.get("model"),
                               beautify=job.get("beautify"),
                               krea_model=job.get("krea"),
                               krea_steps=job.get("krea_steps"),
                               krea_cfg=job.get("krea_cfg"),
                               image=job.get("source_image"),
                               denoise=float(job.get("denoise") or 0.75),
                               upscale=job.get("upscale"),
                               upscale_on=bool(job.get("upscale_on", True)),
                               img_scale=job.get("img_scale"),
                               img_method=job.get("img_method"),
                               upscale_model=job.get("upscale_model"),
                               pose_image=job.get("pose_image"),
                               pose_strength=float(job.get("pose_strength") or 0.8),
                               moss_steps=job.get("moss_steps"),
                               fast=job.get("fast"),
                               mp=job.get("mp"),
                               seed=job.get("seed"),
                               moss_loras=job.get("moss_loras"),
                               krea_loras=job.get("krea_loras"),
                               refusal=job.get("refusal"),
                               refusal_strength=job.get("refusal_strength"),
                               flow=job.get("flow"),
                               neg_extra=str(job.get("neg_extra") or ""))
    job["stage"] = f"第 {index + 1}/{job['count']} 张 · 提交中"
    await touch(job, force=True)
    pid = await asyncio.to_thread(mjcore.submit, graph, WS_CLIENT_ID)
    job["prompt_id"] = pid
    if job.get("cancel_requested"):
        try:
            await asyncio.to_thread(mjcore.http_post, CFG["comfy"] + "/interrupt", timeout=10)
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError("已取消")
    job["status"] = "queued"
    job["stage"] = f"第 {index + 1}/{job['count']} 张 · 排队中"
    if not job.get("started"):
        job["started"] = time.time()
        job["round_started"] = job["started"]
    await touch(job, force=True)

    started = time.time()
    while True:
        if job.get("cancel_requested") or job.get("status") == "error":
            raise RuntimeError(job.get("error") or "已取消")
        if time.time() - started > 1200:
            raise RuntimeError("等了 20 分钟还没跑完")
        rec = await asyncio.to_thread(mjcore.history, pid)
        if rec:
            break
        try:
            q = (await asyncio.to_thread(mjcore.http_get, CFG["comfy"] + "/queue", timeout=5)).json()
        except Exception:  # noqa: BLE001
            q = {}
        running = [it[1] for it in (q.get("queue_running") or []) if len(it) > 1]
        pending = [it[1] for it in (q.get("queue_pending") or []) if len(it) > 1]
        if pid in running:
            if job.get("queue_position"):
                job["queue_position"] = 0
            if job.get("status") != "running":
                job["round_started"] = time.time()
            if job.get("status") != "error":
                job["status"] = "running"
            job["stage"] = f"第 {index + 1}/{job['count']} 张 · 渲染中"
        elif pid in pending:
            pos = pending.index(pid) + 1
            job["queue_position"] = pos
            job["stage"] = f"第 {index + 1}/{job['count']} 张 · 排队第 {pos} 位"
        await asyncio.sleep(2)

    if (rec.get("status") or {}).get("status_str") != "success":
        msg = "执行失败"
        for m in (rec.get("status") or {}).get("messages", []):
            if m and m[0] == "execution_error":
                msg = (m[1].get("exception_message") or msg)[:500]
        raise RuntimeError(msg)
    _bump_estimate(job, time.time() - float(job.get("round_started") or time.time()))
    return mjcore.images_of(rec, 1)


async def run_mj_job(job: dict[str, Any]) -> None:
    """多张 = 串行跑多次单张，避免 batch 把显存吃满。"""
    images: list[dict[str, Any]] = []
    try:
        for i in range(int(job.get("count") or 1)):
            if job.get("status") == "error":
                return
            _runner = _run_moss2_once
            part = await _runner(job, i, f"{job['prefix']}_r{i + 1}")
            if str(job.get("upscale_mode") or "") == "seedvr":
                extra = await _seedvr_pass(job, part, f"{job['prefix']}_r{i + 1}")
                if extra:
                    base = max([im.get("index") or 0 for im in part] or [0])
                    for k, im in enumerate(extra):
                        im["index"] = base + 1 + k
                    part = part + extra
            for im in part:
                im["index"] = len(images) + 1
                images.append(im)
            job["images"] = images
            job["done_images"] = len(images)
            job["stage"] = f"已完成 {len(images)}/{job['total_images']} 张"
            await touch(job, force=True)
    except Exception as exc:  # noqa: BLE001
        if job.get("cancel_requested"):
            job.update(status="error", stage="已取消", error="手动取消",
                       finished=time.time(), images=images, done_images=len(images))
        else:
            job.update(status="error", stage="出错", error=str(exc),
                       finished=time.time(), images=images, done_images=len(images))
        await touch(job, force=True)
        return

    job["prompts"] = [{"index": 1, "text": job["prompt"]}]
    job["status"] = "done"
    job["stage"] = "完成"
    job["finished"] = time.time()
    await touch(job, force=True)
    await asyncio.to_thread(_prewarm, job)


# ---------------------------------------------------------------- routes

@app.get("/")
async def index(request: Request) -> Response:
    return _html_page(request, STATIC / "index.html")


def _unify_head() -> str:
    """统一层的两行注入；版本号取文件 mtime，改完刷新页面就生效（不用手改 v=）。"""
    def v(name: str) -> int:
        try:
            return int((STATIC / name).stat().st_mtime)
        except OSError:
            return 0
    navv = v("nav.js")
    return (f'<link rel="stylesheet" href="/static/unify.css?v={v("unify.css")}">\n'
            f'<script src="/static/unify.js?v={v("unify.js")}" defer></script>\n'
            # nav.js 全局注入：没自己引的页面（照图 clone.html）也能有汉堡菜单/抽屉
            f'<script src="/static/nav.js?v={navv}" defer></script>\n')


def _html_page(request: Request, path: Path) -> Response:
    """HTML 页面：注入全局统一层（白天黑夜开关 + 本工作流最近图片条），带 ETag。"""
    try:
        st = path.stat()
        raw = path.read_bytes()
    except OSError:
        raise HTTPException(404) from None
    unify = _unify_head()
    def _v(name: str) -> int:
        try:
            return int((STATIC / name).stat().st_mtime)
        except OSError:
            return 0
    theme_v, studio_css_v, studio_js_v = _v("theme.css"), _v("studio.css"), _v("studio.js")
    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}-u4-{theme_v:x}-{studio_css_v:x}-{studio_js_v:x}-{abs(hash(unify)) & 0xffffff:x}"'
    if (request.headers.get("if-none-match") or "") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-store"})
    from fastapi.responses import HTMLResponse
    html = raw.decode("utf-8", "replace")
    if theme_v and 'href="/static/theme.css"' in html:
        html = html.replace('href="/static/theme.css"', f'href="/static/theme.css?v={theme_v}"', 1)
    if studio_css_v and 'href="/static/studio.css"' in html:
        html = html.replace('href="/static/studio.css"', f'href="/static/studio.css?v={studio_css_v}"', 1)
    if studio_js_v and 'src="/static/studio.js"' in html:
        html = html.replace('src="/static/studio.js"', f'src="/static/studio.js?v={studio_js_v}"', 1)
    if "</body>" in html:
        html = html.replace("</body>", unify + "</body>", 1)
    else:
        html += unify
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "ETag": etag})


@app.get("/app.apk")
async def app_apk() -> FileResponse:
    """手机直接下载装 App，不用数据线。"""
    apks = sorted((HERE / "dist").glob("Anima-*.apk"))
    if not apks:
        raise HTTPException(404, "还没打包 APK")
    p = apks[-1]
    return FileResponse(p, media_type="application/vnd.android.package-archive",
                        filename=p.name)


@app.get("/api/staticsig")
async def staticsig() -> dict[str, Any]:
    """静态资源指纹（最新修改时间）：页面靠它发现自己过期，自动重载，
    避免手机上一直跑旧 JS（踩过：改了删图逻辑但手机还在跑老脚本）。"""
    sig = 0.0
    try:
        for p in STATIC.glob("*"):
            if p.is_file():
                sig = max(sig, p.stat().st_mtime)
    except OSError:
        pass
    return {"sig": int(sig)}


@app.get("/api/meta")
async def meta() -> dict[str, Any]:
    moss_models = mjcore.model_list()
    for m in moss_models:
        unet_ref = m.get("unet") or "moss_image_sft_int8_convrot.safetensors"
        m["thumb"] = "/api/moss-final/thumb?" + urllib.parse.urlencode({"unet": unet_ref})
    krea_models = mjcore.krea_model_list()
    for km in krea_models:
        kn = km.get("name") or km.get("id") or ""
        km["thumb"] = ("/api/mj/thumb?" + urllib.parse.urlencode({"kind": "krea", "name": kn})) if _mj_find_thumb("krea", kn) else ""
    return {
        "resolutions": [{"key": k, **v} for k, v in core.RESOLUTIONS.items()],
        "defaults": {
            "theme": CFG["default_theme"],
            "adult": CFG["default_adult"],
            "count": CFG["default_count"],
            "resolution": CFG["default_resolution"],
        },
        "counts": [1, 2, 3, 4],
        "anima_models": [{"id": k, **v} for k, v in core.ANIMA_MODELS.items()],
        "default_anima_model": core.DEFAULT_ANIMA_MODEL,
        "comfy": comfy_online(),
        "models": moss_models,
        "default_model": mjcore.DEFAULT_MODEL,
        "krea_models": krea_models,
        "default_krea": mjcore.DEFAULT_KREA,
    }


@app.get("/api/health")
async def health(request: Request) -> dict[str, Any]:
    # 手机 App 的局域网探测不带 token、只等 1.5 秒；这里直接快回，避免误判成“外网”
    if CFG.get("require_token") and not (request.headers.get("x-token") or request.query_params.get("k")):
        return {"ok": True}
    online = comfy_online()
    stats: dict[str, Any] = {}
    if online:
        try:
            s = (await asyncio.to_thread(mjcore.http_get, CFG["comfy"] + "/system_stats", timeout=5)).json()
            dev = (s.get("devices") or [{}])[0]
            raw = dev.get("name") or ""
            parts = [p.strip() for p in raw.split(":") if p.strip()]
            name = next((p for p in parts if any(k in p for k in ("NVIDIA", "RTX", "AMD", "Intel"))),
                        parts[0] if parts else "")
            name = name.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "")
            name = re.sub(r"^\d+\s+", "", name)
            stats = {"gpu": name,
                     "vram_free_gb": round(dev.get("vram_free", 0) / 1024**3, 1)}
        except Exception:  # noqa: BLE001
            pass
    return {"comfy": online, **stats, "queue": WORK_QUEUE.qsize(),
            "lan": f"{lan_ip()}:{CFG['port']}", "ipv6": cached_ipv6(),
            "ws": {"connected": bool(WS_STATE["connected"]),
                   "events": int(WS_STATE["events"]),
                   "last": int(WS_STATE["last"] or 0),
                   "tracking": len(STEP_PROGRESS)}}


@app.post("/api/generate")
async def generate(request: Request, payload: dict[str, Any]) -> JSONResponse:
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")

    theme = str(payload.get("theme") or "").strip()
    if len(theme) > 1200:
        raise HTTPException(400, "主题太长了（上限 1200 字）")
    theme = safety.scrub(theme)
    if not theme:
        raise HTTPException(400, "主题不能为空")
    artist = str(payload.get("artist") or "").strip()
    if len(artist) > 2000:
        raise HTTPException(400, "画师串太长了（上限 2000 字）")
    artist = safety.scrub(artist)
    adult = bool(payload.get("adult", CFG["default_adult"]))
    gender = str(payload.get("gender") or "female").strip().lower()
    if gender not in ("female", "male", "auto"):
        gender = "female"
    try:
        count = int(payload.get("count") or CFG["default_count"])
    except (TypeError, ValueError):
        count = CFG["default_count"]
    count = max(1, min(4, count))
    rewrite = str(payload.get("rewrite") or "deepseek").strip().lower()
    if rewrite not in ("deepseek", "quick", "skip"):
        rewrite = "deepseek"
    model = str(payload.get("model") or core.DEFAULT_ANIMA_MODEL)
    if model not in core.ANIMA_MODELS:
        model = core.DEFAULT_ANIMA_MODEL
    resolution = payload.get("resolution") or CFG["default_resolution"]
    if resolution not in core.RESOLUTIONS:
        raise HTTPException(400, f"不认识的画幅 {resolution}")
    # quick / skip 不经过 DeepSeek：中文主题先翻成 tag 串，翻译失败就保留原文
    theme_input = theme
    if rewrite in ("quick", "skip"):
        translated = await asyncio.to_thread(_translate_theme_for_quick, theme)
        if translated:
            theme = translated
    try:
        rounds = int(payload.get("rounds") or 1)
    except (TypeError, ValueError):
        rounds = 1
    rounds = max(1, min(99, rounds))
    blender = bool(payload.get("blender"))
    # 衣橱：服装/地点是否随机（关掉就交给主题自己描述）
    random_clothing = bool(payload.get("random_clothing", True))
    random_scene = bool(payload.get("random_scene", True))
    style = str(payload.get("style") or "").strip().lower()
    if style not in ("anifr", "anifr_dreamy"):
        style = ""

    seeds = payload.get("seeds")
    if seeds is not None:
        if not isinstance(seeds, list) or not all(isinstance(s, int) and s >= 0 for s in seeds):
            raise HTTPException(400, "seeds 得是非负整数数组")

    jid = uuid.uuid4().hex[:10]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    job: dict[str, Any] = {
        "id": jid,
        "created": time.time(),
        "theme": theme,
        "theme_input": theme_input,
        "artist": artist,
        "model": model,
        "rewrite": rewrite,
        "blender": blender,
        "random_clothing": random_clothing,
        "random_scene": random_scene,
        "style": style,
        "adult": adult,
        "gender": gender,
        "count": count,
        "rounds": rounds,
        "total_images": count * rounds,
        "resolution": resolution,
        "seeds": seeds or [],
        "prefix": f"anima_api/{stamp}_{jid}",
        "status": "queued",
        "stage": "排队中" if rounds == 1 else f"排队中（共 {rounds} 轮）",
        "queue_position": WORK_QUEUE.qsize() + 1,
        "done_images": 0,
        "images": [],
        "prompts": [],
        "tags": [],
        "error": None,
    }
    _link_variant_job(job, payload, "anima", theme_input)
    async with JOBS_LOCK:
        _remember(job)
    await WORK_QUEUE.put(jid)
    return JSONResponse(job_public(job))


# ---------------------------------------------------------------- 扩写

EXPAND_SYS = (
    "你是专业的 Krea 2 / MOSS 写实人像与时尚摄影提示词引擎。当前主题是「{theme}」。\n"
    "下面会给你一段随机素材（可能杂乱或与主题无关）。请以主题为唯一核心，严格按写实人像摄影法则，重写为一段连贯、物理自洽、可直接生图的中文自然语言摄影提示词（约 120–180 字）。\n"
    "视觉锚定顺序（严格按此顺序自然成段）：\n"
    "1) 摄影风格 + 景别构图：首句点明主题与摄影基调（如 35mm 复古胶片人像 / 清新时尚大片 / 自然光纪实 / 极简棚拍 / 电影感街拍），并锁定景别（全身照 / 七分身 / 中景半身 / 近景特写）与构图重心（如三分法、画面一侧留白）；若描写鞋履或地面，句首必须明确锁定“全身照”；\n"
    "2) 主体外观、视线与自然姿态：年龄默认二十五六岁成年人（20–55 岁，除非主题明确指定其他成年年龄；严禁少女、少年、学生、萝莉、正太、十几岁等词）；明确人物视线方向且指向画面留白更多的一侧；拒绝僵硬罚站，运用重心偏移的对立平衡 S 型站姿、45 度侧身回眸、轻倚墙面/栏杆、椅缘虚坐伸腿或指尖轻抚锁骨/挽发等自然摄影姿态；\n"
    "3) 身形曲线与服装材质光学：统一服装形制（不混搭冲突款式），通过合身剪裁、微侧身姿态与光影垂坠自然呈现立体流畅的身形曲线；按由上到下写出面料可见质感（如挺括棉质、轻盈褶皱裙摆、半透明丝纱光泽、皮革/针织纹理），每件服饰道具都必须紧扣主题，删掉素材里无关的随机元素；女性角色仅保留自然女性身体特征；\n"
    "4) 环境前中后景：写实交代背景建筑/墙面、真实地面材质与柔和虚化的前景层次；\n"
    "5) 光影方向与镜头光学：明确主光来向（如左前 45 度柔和日光、黄昏逆光发丝轮廓光、树影斑驳或影棚柔光）、高光落点、柔和阴影过渡、自然哑光肤质与细微毛孔、自然景深与通透色调。\n"
    "绝对红线：\n"
    "- 纯自然语言连贯成段，禁止逗号标签串、禁止权重符号与分段符；\n"
    "- 禁止空泛质量套话（如 8K、超清、杰作、极致细节、照片级真实、获奖摄影）和无意义参数（如 ISO 400、1/250s、环境光遮蔽、疑似某物）；\n"
    "- 正向描述原则：禁止在正向词里写“无装饰”“没有杂物”“未出现生硬边界”等否定句，全部改为正向可见状态（如“极简素色墙面”“柔和渐变的阴影过渡”）；\n"
    "- 只输出中文正文一段，不要标题、不要编号、不要解释、不要 Markdown。"
)

AGE_CUE = re.compile(r"(岁|熟女|熟龄|年长|中年|阿姨|妈妈|姐姐|老)")
AGE_RE = re.compile(r"[一二三四五六七八九十百]{1,4}岁(?:出头|上下|左右)?|\d{1,2}\s*岁")


def _lock_age(text: str, theme: str) -> str:
    """主题没点名年龄时，把成稿里的年龄统一成 25 岁左右。"""
    if AGE_CUE.search(theme or ""):
        return text
    return AGE_RE.sub("二十五六岁", text)

EXPAND_RETRY = (
    "上一次写偏了：成稿里没有体现主题「{theme}」。这次必须把主题作为唯一核心，"
    "第一句就写清「{theme}」，服装、场景、道具都按主题重新组织，不要保留素材里无关的内容。"
)

_LLM_LOCK = threading.Lock()
_LLM_PROC: subprocess.Popen | None = None


def _kill_port(port: int) -> None:
    """兜底：把监听这个端口的进程干掉（兼容不是本服务启动的）。"""
    if os.name != "nt":
        return
    try:
        raw = subprocess.run(["netstat", "-ano", "-p", "tcp"],
                             capture_output=True, timeout=10).stdout
        # 别用 text=True：中文系统上 taskkill/netstat 混着 GBK，UTF-8 解码会炸
        out = (raw or b"").decode("mbcs", "ignore")
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3].upper() == "LISTENING":
                subprocess.run(["taskkill", "/F", "/PID", parts[4]],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10)
                return
    except Exception:  # noqa: BLE001
        pass


def _stop_local_llm() -> None:
    """出图前释放本地 LLM 占的显存。"""
    global _LLM_PROC
    if _LLM_PROC is not None:
        try:
            _LLM_PROC.terminate()
            _LLM_PROC.wait(timeout=8)
        except Exception:  # noqa: BLE001
            try:
                _LLM_PROC.kill()
            except Exception:  # noqa: BLE001
                pass
        _LLM_PROC = None
    port = int((CFG.get("local_llm") or {}).get("port", 8090))
    if _port_open(port):
        _kill_port(port)


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _start_local_llm() -> bool:
    global _LLM_PROC
    cfg = CFG.get("local_llm") or {}
    if not cfg.get("enabled"):
        return False
    port = int(cfg.get("port", 8090))
    if _port_open(port):
        return True
    py, model = cfg.get("python"), cfg.get("model")
    if not (py and model and Path(py).is_file() and Path(model).is_file()):
        return False
    with _LLM_LOCK:
        if _port_open(port):
            return True
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        _LLM_PROC = subprocess.Popen(
            [py, str(HERE / "tools" / "local_llm_server.py"), model,
             str(port), str(cfg.get("n_ctx", 4096))],
            cwd=str(HERE), creationflags=flags,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(80):
            if _port_open(port):
                return True
            time.sleep(0.5)
    return False


def _free_comfy_memory() -> None:
    """让 ComfyUI 把模型卸掉，腾出显存给本地 LLM。"""
    try:
        mjcore.http_post(CFG["comfy"] + "/free",
                         json={"unload_models": True, "free_memory": True}, timeout=20)
    except Exception as exc:  # noqa: BLE001
        print("[anima] 释放 ComfyUI 显存失败:", exc, flush=True)


CJK_RE = re.compile(r"[\u3400-\u9fff]")


def _translate_theme_for_quick(theme: str) -> str:
    """quick / skip 模式不走 DeepSeek，中文主题直接进 CLIP 等于噪声。

    这里用本地 4B 翻成 tag 串；按约定用完立刻卸模型（别常驻）。
    失败返回空串，调用方保留原文。
    """
    if not CJK_RE.search(theme or ""):
        return ""
    try:
        _free_comfy_memory()
        if not _start_local_llm():
            return ""
        port = int((CFG.get("local_llm") or {}).get("port", 8090))
        out = core.translate_theme_local(theme, port=port)
        if out:
            print(f"[anima] 主题翻译: {theme!r} -> {out!r}", flush=True)
        return out
    except Exception as exc:  # noqa: BLE001
        print("[anima] 主题翻译失败:", exc, flush=True)
        return ""
    finally:
        _stop_local_llm()


_VL_PROC: subprocess.Popen | None = None
_VL_LOCK = threading.Lock()

_VL_ACTIVE_KEY: str = ""


def _start_local_vl(cfg_key: str = "local_vl") -> bool:
    """起本地视觉模型（9B 或 27B + mmproj），返回端口是否就绪。"""
    global _VL_PROC, _VL_ACTIVE_KEY
    cfg = CFG.get(cfg_key) or {}
    if not cfg.get("enabled"):
        return False
    port = int(cfg.get("port", 8091))
    if _port_open(port) and _VL_ACTIVE_KEY == cfg_key:
        return True
    py, model, mmproj = cfg.get("python"), cfg.get("model"), cfg.get("mmproj")
    if not all(p and Path(p).is_file() for p in (py, model, mmproj)):
        return False
    with _VL_LOCK:
        if _port_open(port):
            if _VL_ACTIVE_KEY == cfg_key:
                return True
            _stop_local_vl()
        flags = 0x08000000 if os.name == "nt" else 0
        # 27B 加载前先通知 ComfyUI 释放显存，避免 16GB 显存争抢导致加载失败或极慢
        if cfg_key == "local_vl_27b":
            try:
                mjcore.http_post(f"{CFG['comfy']}/free", json={"unload_models": True, "free_memory": True}, timeout=8)
                time.sleep(1.0)
            except Exception:  # noqa: BLE001
                pass
        ngl = int(cfg.get("n_gpu_layers", -1))
        _VL_PROC = subprocess.Popen(
            [py, str(HERE / "tools" / "local_vl_server.py"), model, mmproj,
             str(port), str(cfg.get("n_ctx", 8192)), str(ngl)],
            cwd=str(HERE), creationflags=flags,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        _VL_ACTIVE_KEY = cfg_key
        for _ in range(240):   # 27B 加载略慢，最多等 120 秒
            if _port_open(port):
                return True
            time.sleep(0.5)
    return False


def _stop_local_vl() -> None:
    global _VL_PROC
    if _VL_PROC is not None:
        try:
            _VL_PROC.terminate()
            _VL_PROC.wait(timeout=10)
        except Exception:  # noqa: BLE001
            try:
                _VL_PROC.kill()
            except Exception:  # noqa: BLE001
                pass
        _VL_PROC = None
    port = int((CFG.get("local_vl") or {}).get("port", 8091))
    if _port_open(port):
        _kill_port(port)


SIG_ELEMENTS = {
    "猫娘": ["猫耳"],
    "猫耳娘": ["猫耳"],
    "狐娘": ["狐耳"],
    "护士": ["护士服", "护士帽"],
    "女仆": ["女仆装", "女仆"],
    "赛博朋克": ["赛博", "霓虹", "义体", "机械"],
}


def _theme_ok(text: str, theme: str) -> bool:
    """主题核心词 + 标志性元素有没有落进成稿。"""
    if not theme:
        return True
    if theme not in text:
        grams = {theme[i:i + 2] for i in range(len(theme) - 1)}
        hit = sum(1 for g in grams if g in text) if grams else 1
        if hit < max(1, len(grams) // 2):
            return False
    for kw, needles in SIG_ELEMENTS.items():
        if kw in theme and not any(n in text for n in needles):
            return False
    return True


def _strip_theme_label(text: str, theme: str) -> str:
    """去掉模型爱加的「主题：」「**猫娘**，」这类开头标签。"""
    text = (text or "").replace("**", "").lstrip()
    text = re.sub(r"^主题\s*[:：]\s*", "", text)
    if theme:
        text = re.sub(r"^" + re.escape(theme) + r"\s*[:：]\s*", "", text)
        text = re.sub(r"^" + re.escape(theme) + r"\s*[，,。]\s*", "", text)
        text = re.sub(r"^" + re.escape(theme) + r"\s*\n+\s*", "", text)
    return text.lstrip()


def _local_expand(text: str, theme: str, retry: bool = False) -> str:
    port = int((CFG.get("local_llm") or {}).get("port", 8090))
    system = (EXPAND_RETRY.format(theme=theme) if retry
              else EXPAND_SYS.format(theme=theme or "（没给，按素材）"))
    r = mjcore.http_post(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        json={"messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": f"主题：{theme or '（无）'}\n素材：\n{text}"},
        ], "max_tokens": 900, "temperature": 0.7},
        timeout=180,
    )
    r.raise_for_status()
    out = r.json()["choices"][0]["message"]["content"].strip()
    out = re.sub(r"<think>.*?</think>", "", out, flags=re.S).strip()
    out = _strip_theme_label(out, theme)
    out = _lock_age(out, theme)
    out = safety.scrub(out) or out
    return out.replace("少女", "年轻女性").replace("少年", "年轻男性")


def _deepseek_expand(text: str, theme: str, retry: bool = False) -> str:
    cfg_path = str(CFG.get("deepseek_config") or "").strip()
    system = (EXPAND_RETRY.format(theme=theme) if retry
              else EXPAND_SYS.format(theme=theme or "（没给，按素材）"))
    user_msg = f"主题：{theme or '（无）'}\n素材：\n{text}"
    if cfg_path and Path(cfg_path).is_file():
        dcfg = json.load(open(cfg_path, encoding="utf-8"))
        r = mjcore.http_post(
            dcfg.get("base_url", "https://api.deepseek.com").rstrip("/") + "/chat/completions",
            headers={"Authorization": "Bearer " + dcfg["api_key"]},
            json={"model": "deepseek-chat",
                  "messages": [
                      {"role": "system", "content": system},
                      {"role": "user", "content": user_msg},
                  ],
                  "max_tokens": 900, "temperature": 0.7, "stream": False},
            timeout=90,
        )
        r.raise_for_status()
        out = r.json()["choices"][0]["message"]["content"].strip()
    else:
        g_cfg = CFG.get("gemini") or {}
        g_key = str(g_cfg.get("api_key") or CFG.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or "").strip()
        g_model = str(g_cfg.get("model") or CFG.get("gemini_model") or "gemini-3-flash-preview").strip()
        if not g_key or k2engine is None:
            raise RuntimeError("未配置云端 API Key（config.json → gemini.api_key）")
        raw, _used, _att = k2engine._call_with_fallback(
            g_key, g_model, user_msg, temperature=0.75, max_tokens=1536, retries=3, sys_override=system
        )
        out = re.sub(r"<think>.*?</think>", "", str(raw or ""), flags=re.S).strip()
        out = re.sub(r"^```[^\n]*\n?|\n?```$", "", out).strip().strip('"').strip("'")
    out = _strip_theme_label(out, theme)
    out = _lock_age(out, theme)
    out = safety.scrub(out) or out
    return out.replace("少女", "年轻女性").replace("少年", "年轻男性")


@app.post("/api/mj/expand")
async def mj_expand(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """扩写：跑完就把本地模型卸掉，别一直占着显存。"""
    engine = str(payload.get("engine") or "auto")
    try:
        return await _mj_expand_inner(request, payload)
    finally:
        if engine in ("auto", "local"):
            await asyncio.to_thread(_stop_local_llm)


async def _mj_expand_inner(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    check_token(request)
    draft = str(payload.get("draft") or "").strip()
    if not draft:
        raise HTTPException(400, "草稿不能为空")
    theme = str(payload.get("theme") or "").strip()
    engine = str(payload.get("engine") or "auto")
    if engine not in ("auto", "local", "deepseek", "off"):
        raise HTTPException(400, "engine 只能是 auto/local/deepseek/off")
    if engine == "off":
        return {"text": draft, "engine": "off", "ms": 0}

    t0 = time.time()
    best: tuple[str, str] | None = None

    if engine in ("auto", "local"):
        ok = await asyncio.to_thread(_start_local_llm)
        if ok:
            try:
                text = await asyncio.to_thread(_local_expand, draft, theme)
                if theme and not _theme_ok(text, theme):
                    text2 = await asyncio.to_thread(_local_expand, draft, theme, True)
                    if len(text2) > len(text) * 0.5:
                        text = text2
                best = ("local", text)
            except Exception as exc:  # noqa: BLE001
                if engine == "local":
                    raise HTTPException(502, f"本地扩写失败：{exc}") from exc
        elif engine == "local":
            raise HTTPException(503, "本地模型没开，也没法自动启动")

    if best and (not theme or _theme_ok(best[1], theme)):
        return {"text": best[1], "engine": best[0], "theme_ok": True,
                "ms": round((time.time() - t0) * 1000)}

    if engine in ("auto", "deepseek"):
        try:
            text = await asyncio.to_thread(_deepseek_expand, draft, theme)
            if theme and not _theme_ok(text, theme):
                text = await asyncio.to_thread(_deepseek_expand, draft, theme, True)
            ok = _theme_ok(text, theme)
            if ok or best is None:
                return {"text": text, "engine": "deepseek", "theme_ok": ok,
                        "ms": round((time.time() - t0) * 1000)}
        except Exception as exc:  # noqa: BLE001
            if engine == "deepseek":
                raise HTTPException(502, f"DeepSeek 扩写失败：{exc}") from exc

    if best:
        return {"text": best[1], "engine": best[0], "theme_ok": _theme_ok(best[1], theme),
                "ms": round((time.time() - t0) * 1000),
                "note": "主题可能没完全落到成稿，可以手改或再点一次"}
    return {"text": draft, "engine": "none", "ms": round((time.time() - t0) * 1000),
            "note": "本地和 DeepSeek 都不可用，先返回草稿"}


# ---------------------------------------------------------------- 视觉反推

VISION_SYS = (
    "你是画面描述编辑，输出直接喂给 MOSS 图像模型的提示词。看这张图，写一段中文自然语言，一遍写完。\n"
    "【按这个优先级写，越靠前越重要】\n"
    "1) 主体：几个人、年龄感、体型、脸型五官、肤色、发型（长度/刘海/发尾/受光）、表情与视线；\n"
    "2) 姿势与动作：躯干朝向、头部角度、肩线、重心、双臂与手指、双腿与接触面，左右用画面坐标；\n"
    "3) 构图：画幅方向、景别、机位高度与角度、主体占比、裁切位置；\n"
    "4) 服装与材质：内外层次、领口、连接件、配色、褶皱、可见的反射与纹理；\n"
    "5) 环境：空间结构、地面墙面、家具布景、可辨认的天色时间；\n"
    "6) 光线：主光方向与软硬、冷暖、补光、高光与投影方向；\n"
    "7) 风格：主导媒介（真人摄影/插画/3D）以及判断依据（边缘、笔触、颗粒）。\n"
    "【铁律】\n"
    "- 只写这张图里真实存在的东西。看不见的不写，不用「似乎」「大概」「应该是」补；\n"
    "- 被挡住或被裁掉的部分，写清是什么挡住的（例如「胸口开得低，但乳房仍在背心里」），不替它补内容；\n"
    "- 只有乳房确实直接可见才写乳头乳晕，只有下体确实直接可见才写外阴阴户，"
    "只有背面确实可见才写臀缝肛门；看不见就一概不提；\n"
    "- 只描述这一张图，禁止把别的图、别的版本或印象里的特征混进来；\n"
    "- 款式拿不准用中性词（上衣 / 下装 / 内搭），不要硬猜泳衣、短裙这类具体品类；"
    "有裤腿分叉就是短裤，不是短裙；发色按自然光的阴影判断，拿不准写浅棕 / 亚麻这类中性色，别默认金色；\\n"
    "- 动笔前先确认三件事：发色、下装是短裤还是短裙、主光从画面哪一侧来（看高光和投影的方向），"
    "这三样写错会直接毁掉出图；\\n"
    "- 只输出纯文本，最多两段；不要小标题、不要 ** # - 这类标记、不要分点、不要解释；\n"
    "- 人物一律成年人，禁止少女、少年、学生、萝莉等词；\n"
    "- 篇幅 250~350 字。写完在心里核对一遍：画面里没有的删掉，猜出来的改成中性词，再输出。"
)


_VISION_PROC: subprocess.Popen | None = None


def _start_vision() -> bool:
    global _VISION_PROC
    cfg = CFG.get("vision") or {}
    if not cfg.get("enabled"):
        return False
    port = int(cfg.get("port", 8095))
    if _port_open(port):
        return True
    py, model, mmproj = cfg.get("python"), cfg.get("model"), cfg.get("mmproj")
    if not (py and model and mmproj and Path(py).is_file()
            and Path(model).is_file() and Path(mmproj).is_file()):
        return False
    with _LLM_LOCK:
        if _port_open(port):
            return True
        flags = 0x08000000 if os.name == "nt" else 0
        _VISION_PROC = subprocess.Popen(
            [py, str(HERE / "tools" / "vision_server.py"), model, mmproj,
             str(port), str(cfg.get("n_ctx", 8192))],
            cwd=str(HERE), creationflags=flags,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(120):
            if _port_open(port):
                return True
            time.sleep(0.5)
    return False


def _stop_vision() -> None:
    global _VISION_PROC
    if _VISION_PROC is not None:
        try:
            _VISION_PROC.terminate()
            _VISION_PROC.wait(timeout=8)
        except Exception:  # noqa: BLE001
            try:
                _VISION_PROC.kill()
            except Exception:  # noqa: BLE001
                pass
        _VISION_PROC = None
    port = int((CFG.get("vision") or {}).get("port", 8095))
    if _port_open(port):
        _kill_port(port)


def _vision_call(path: Path, extra: str = "") -> str:
    port = int((CFG.get("vision") or {}).get("port", 8095))
    b64 = base64.b64encode(path.read_bytes()).decode()
    r = mjcore.http_post(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        json={"messages": [{"role": "user", "content": [
            {"type": "text", "text": VISION_SYS + extra},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
        ]}], "max_tokens": 1200, "temperature": 0.55},
        timeout=300,
    )
    r.raise_for_status()
    text = r.json()["choices"][0]["message"]["content"].strip()
    return re.sub(r"^(画面描述|描述|提示词|Prompt)\s*[:：]\s*", "", text, flags=re.I).strip()


def _vision_reverse(path: Path) -> str:
    """单遍反推：5S 顺序 + MOSS 优先级。太短（<80 字）才重试一次。"""
    text = _vision_call(path)
    if len(text.strip()) < 80:
        try:
            text = _vision_call(path) or text
        except Exception:  # noqa: BLE001
            pass
    return text


def _ratio_value(name: str) -> float:
    """"16:9" -> 1.777…；认不出就按 1 处理。"""
    try:
        a, b = str(name).split(":")
        return float(a) / max(1e-6, float(b))
    except Exception:  # noqa: BLE001
        return 1.0


def _norm_look(payload: dict[str, Any]) -> bool | None:
    """look=beauty / real，或 beautify=true/false；没给就是 None（跟 config 走）。"""
    look = str(payload.get("look") or "").strip().lower()
    if look in ("beauty", "美颜"):
        return True
    if look in ("real", "真实", "realistic"):
        return False
    if "beautify" in payload:
        return bool(payload.get("beautify"))
    return None


def _make_mj_job(prompt: str, count: int = 1, ratio: str = "16:9",
                 model: str | None = None,
                 beautify: bool | None = None,
                 krea: str | None = None,
                 krea_steps: int | None = None,
                 krea_cfg: float | None = None,
                 seed: int | None = None,
                 fast: bool | None = None,
    moss_steps: int | None = None,
                 source: str | None = None,
                 denoise: float | None = None,
                 upscale: float | None = None,
                 upscale_on: bool = True,
                 upscale_mode: str | None = None,
                 upscale_scale: float | None = None,
                 moss_loras: list | None = None,
                 krea_loras: list | None = None,
                 img_scale: float | None = None,
                 img_method: str | None = None,
                 upscale_model: str | None = None,
                 pose_image: str | None = None,
                 pose_strength: float | None = None,
                 mp: float | None = None,
                 refusal: bool | None = None,
                 refusal_strength: float | None = None,
                 flow: str | None = None) -> dict[str, Any]:
    jid = uuid.uuid4().hex[:10]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    flow = mjcore.normalize_flow(flow)
    if flow == mjcore.FLOW_MEGA and not krea:
        krea = mjcore.MEGA_KREA      # 巨构巨物固定走 Yogi 写实底模
    model = mjcore.resolve_model(model)["id"]
    if beautify is None:
        beautify = mjcore._beautify_enabled()
    krea_info = mjcore.resolve_krea(krea)
    preset = mjcore.krea_preset(krea_info["name"])
    return {
        "id": jid, "kind": "mj", "created": time.time(),
        "prompt": prompt, "count": count,
        "total_images": count if flow == mjcore.FLOW_MOSS1 else count * 2,
        "ratio": ratio, "prefix": f"mj_api/{stamp}_{jid}",
        "flow": flow,
        "flow_label": mjcore.FLOW_LABELS.get(flow, flow),
        "beautify": bool(beautify),
        "look_label": "美颜" if beautify else "真实",
        "krea": krea_info["id"],
        "krea_label": krea_info["label"],
        "krea_steps": int(krea_steps or preset["steps"]),
        "krea_cfg": float(krea_cfg or preset["cfg"]),
        "seed": int(seed) if seed not in (None, "") else None,
        "fast": (mjcore.FAST_DEFAULT if fast is None else bool(fast)),
        "moss_steps": moss_steps,
        "mp": mp,
        "model": model, "model_label": mjcore.model_label(model),
        "source_image": source,
        "denoise": float(denoise) if denoise is not None else None,
        "upscale": float(upscale) if upscale is not None else None,
        "upscale_on": bool(upscale_on),
        "upscale_mode": upscale_mode or ("pixel" if upscale_on else "none"),
        "upscale_scale": float(upscale_scale or 2.0),
        "moss_loras": moss_loras or [],
        "krea_loras": krea_loras or [],
        "img_scale": float(img_scale) if img_scale is not None else None,
        "img_method": img_method or "bicubic",
        "upscale_model": upscale_model,
        "pose_image": pose_image,
        "pose_strength": float(pose_strength) if pose_strength is not None else None,
        # 拒答削弱（krea2 二采专用）：None = 跟服务端默认（开）
        "refusal": mjcore.REFUSAL_DEFAULT if refusal is None else bool(refusal),
        "refusal_strength": float(refusal_strength) if refusal_strength is not None
                            else float(mjcore.REFUSAL_STRENGTH),
        "status": "queued", "stage": "排队中",
        "queue_position": WORK_QUEUE.qsize() + 1,
        "done_images": 0, "images": [], "prompts": [], "error": None,
    }


# ---------------------------------------------------------------- 视觉反推 end

MJ_RATIOS = ["16:9", "9:16", "1:1", "3:2", "2:3", "4:3", "3:4", "21:9"]


@app.post("/api/mj/generate")
async def mj_generate(request: Request, payload: dict[str, Any]) -> JSONResponse:
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")

    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "提示词不能为空")
    prompt = safety.scrub(prompt) or prompt
    if len(prompt) > 5000:
        raise HTTPException(400, "提示词太长了")
    try:
        count = int(payload.get("count") or 1)
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(2, count))
    ratio = payload.get("ratio") or "16:9"
    if ratio not in mjcore.RATIOS:
        raise HTTPException(400, f"不认识的画幅 {ratio}")
    model = str(payload.get("model") or "").strip()
    model_ids = {m["id"] for m in mjcore.model_list()}
    if model and model not in model_ids:
        raise HTTPException(400, f"不认识的底模 {model}")

    # 出图前把本地扩写模型停掉，腾出显存
    await asyncio.to_thread(_stop_local_llm)

    job = _make_mj_job(prompt, count, ratio, model or mjcore.DEFAULT_MODEL,
                       _norm_look(payload), payload.get("krea"),
                       payload.get("krea_steps"), payload.get("krea_cfg"),
                       payload.get("seed"),
                       fast=payload.get("fast"),
                       moss_steps=payload.get("moss_steps"),
                       mp=payload.get("mp"),
                       upscale_mode=payload.get("upscale_mode"),
                       upscale_scale=payload.get("upscale_scale"),
                       moss_loras=payload.get("moss_loras"),
                       krea_loras=payload.get("krea_loras"),
                       upscale_on=(True if payload.get("upscale_on") is None
                                   else bool(payload.get("upscale_on"))),
                       refusal=payload.get("refusal"),
                       refusal_strength=payload.get("refusal_strength"),
                       flow=payload.get("flow") or mjcore.FLOW_MOBILE,
                       upscale=1.5 if payload.get("upscale_on") is not False else 1.0)
    _link_variant_job(job, payload, "mj", prompt)
    async with JOBS_LOCK:
        _remember(job)
    await WORK_QUEUE.put(job["id"])
    return JSONResponse(job_public(job))


def _cut_selfcheck(text: str) -> str:
    """反推结果末尾常带模型自我核对（“请核对：…”），当提示词用要切掉。"""
    for mark in ("\n请核对", "请核对：", "\n核对：", "已确认：", "\n（已核对"):
        i = text.find(mark)
        if i > 40:
            text = text[:i]
            break
    return text.strip()


REAL_CONVERT_EXTRA = (
    "\n\n【本次特殊要求：动漫转真人摄影】\n"
    "这张图多半是动漫/插画/二次元。请把它当成『要转成真人摄影』的底稿，"
    "只输出可直接用于真人摄影生成的描述：\n"
    "1) 只写真人世界存在的东西：真实的人物（肤色、毛孔、面部骨骼、年龄感）、"
    "真实的服装（面料、剪裁、褶皱、配饰、材质的哑光光泽与织纹）、真实的场景与光线（光源方向、色温、阴影）；\n"
    "   服装与鞋包一律按哑光写，禁止出现「反光、亮面、光滑、镜面、漆皮」这类词；\n"
    "2) 禁止出现这些词：插画、动漫、二次元、赛璐璐、CG、渲染、卡通、手绘、画风、画师、artist、anime、illustration；\n"
    "3) 五官按真人写，不要写「大眼 / 娃娃脸 / 光滑皮肤」；眼睛大小、鼻子、下颌都按真人比例；"
    "皮肤写哑光质感（毛孔、细纹、不均匀肤色），明确不要油光/湿光/塑料高光；\n"
    "4) 必须保留：姿势、构图、服装款式与配色、光源方向、画幅比例；\n"
    "5) 结尾用一句话写人物的哑光皮肤质感（毛孔、细纹、不均匀肤色），不要油光，"
    "服装要写面料（棉、羊毛、皮革、丝袜的织纹）；\n"
    "6) 只输出正文，不要小标题、不要自我核对、不要写「适合转成/可以做成」这类元话语；"
    "中文 200–350 字。"
)


def _vision_real_convert(path: Path) -> str:
    """把动漫图读成『真人摄影』的描述（用于重绘面板的视觉描述）。"""
    text = _vision_call(path, REAL_CONVERT_EXTRA)
    if len(text.strip()) < 80:
        try:
            text = _vision_call(path, REAL_CONVERT_EXTRA) or text
        except Exception:  # noqa: BLE001
            pass
    return text


def _path_from_payload(payload: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """从 payload 解析出图片路径：先按 job_id+index，再退到 filename/subfolder/type。"""
    jid = str(payload.get("job_id") or "")
    src = JOBS.get(jid) if jid else None
    if src:
        try:
            _idx = payload.get("index")
            index = int(_idx) if _idx is not None and str(_idx).strip() != "" else 1
        except (TypeError, ValueError):
            index = 1
        im = next((x for x in src.get("images", []) if x.get("index") == index), None)
        if im:
            return _image_path(im), im
    fn = str(payload.get("filename") or "")
    if fn:
        item = {"filename": fn,
                "subfolder": str(payload.get("subfolder") or ""),
                "type": str(payload.get("type") or "output")}
        return _image_path(item), item
    return None, None


async def _auto_describe(path: str) -> str:
    """读图写词（给重绘兜底用）：开视觉模型 → 反推 → 立刻卸载。"""
    await asyncio.to_thread(_stop_local_llm)
    if not await asyncio.to_thread(_start_vision):
        return ""
    try:
        text = await asyncio.to_thread(_vision_real_convert, path)
    except Exception:  # noqa: BLE001
        return ""
    finally:
        await asyncio.to_thread(_stop_vision)
    text = _cut_selfcheck((text or "").strip())
    return text if len(text) >= 40 else ""


@app.post("/api/mj/describe")
async def mj_describe(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """只让视觉模型读图写描述，不排任务。重绘面板用它填提示词。"""
    check_token(request)
    job_id = str(payload.get("job_id") or "")
    try:
        _idx = payload.get("index")
        index = int(_idx) if _idx is not None and str(_idx).strip() != "" else 1
    except (TypeError, ValueError):
        raise HTTPException(400, "index 不对") from None
    path, _im = _path_from_payload(payload)
    if not path:
        raise HTTPException(404, "找不到这张图")

    await asyncio.to_thread(_stop_local_llm)
    ok = await asyncio.to_thread(_start_vision)
    if not ok:
        raise HTTPException(503, "视觉模型没开起来（看 config.json 的 vision 路径）")
    try:
        text = await asyncio.wait_for(asyncio.to_thread(_vision_real_convert, path), timeout=120)
    except asyncio.TimeoutError:
        raise HTTPException(504, "读图超时（120 秒），先直接用提示词重绘，或稍后重试") from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"反推失败：{exc}") from exc
    finally:
        await asyncio.to_thread(_stop_vision)   # 用完就卸，显存还给 ComfyUI

    text = _cut_selfcheck((text or "").strip())
    if len(text) < 40:
        raise HTTPException(502, "反推结果太短，可能没读到图")
    text = _lock_age(text, "") or text
    return {"text": text, "chars": len(text)}


@app.post("/api/mj/from-image")
async def mj_from_image(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """把一张已生成的图，用本地视觉模型反推成提示词，再排一个 MJ 任务。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    job_id = str(payload.get("job_id") or "")
    try:
        _idx = payload.get("index")
        index = int(_idx) if _idx is not None and str(_idx).strip() != "" else 1
    except (TypeError, ValueError):
        raise HTTPException(400, "index 不对") from None
    src = JOBS.get(job_id)
    if not src:
        _p2, _it2 = _path_from_payload(payload)
        if not _p2:
            raise HTTPException(404, "没有这个任务")
        src = {"id": job_id or "disk", "images": [_it2], "prompt": ""}
    im = next((x for x in src.get("images", []) if x.get("index") == index), None)
    if not im:
        raise HTTPException(404, "这张图不存在")
    path = _image_path(im)
    if not path:
        raise HTTPException(404, "图片文件不在了")

    # 先放掉扩写模型，腾显存给视觉模型
    await asyncio.to_thread(_stop_local_llm)
    ok = await asyncio.to_thread(_start_vision)
    if not ok:
        raise HTTPException(503, "视觉模型没开起来（看 config.json 的 vision 路径）")
    try:
        try:
            prompt = await asyncio.to_thread(_vision_reverse, path)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"反推失败：{exc}") from exc
        if len(prompt) < 40:
            raise HTTPException(502, "反推结果太短，可能没读到图")
        prompt = _lock_age(prompt, "")
        prompt = safety.scrub(prompt) or prompt
    finally:
        # 反推一结束就卸掉视觉模型，显存立刻还给 ComfyUI
        await asyncio.to_thread(_stop_vision)

    try:
        with Image.open(path) as _im:
            w, h = _im.size
    except Exception:  # noqa: BLE001
        w, h = 1, 1
    ratio = "2:3" if h > w * 1.25 else ("16:9" if w > h * 1.25 else "1:1")

    # 反推用的视觉模型已经在上面的 finally 里卸掉了，这里只兜底清一次扩写模型
    await asyncio.to_thread(_stop_local_llm)

    job = _make_mj_job(prompt, 1, ratio, payload.get("model"), _norm_look(payload),
                       payload.get("krea"), payload.get("krea_steps"),
                       payload.get("krea_cfg"), payload.get("seed"))
    async with JOBS_LOCK:
        _remember(job)
    await WORK_QUEUE.put(job["id"])
    return {"prompt": prompt, "ratio": ratio, "job": job_public(job)}


MATERIALS_PATH = HERE / "materials.json"


def load_materials() -> dict[str, Any]:
    try:
        return json.loads(MATERIALS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"groups": [], "items": []}


FAMILY_WORDS = [
    (("渔网", "网袜"), ["渔网"]),
    (("漆皮", "乳胶", "皮衣", "亮皮"), ["漆皮"]),
    (("哑光皮", "牛皮"), ["哑光皮"]),
    (("牛仔", "丹宁"), ["牛仔"]),
    (("天鹅绒", "丝绒", "绒面"), ["天鹅绒"]),
    (("羊毛", "呢子", "毛呢"), ["羊毛"]),
    (("真丝", "丝绸", "缎面"), ["真丝"]),
    (("网纱", "薄纱"), ["网纱"]),
    (("蕾丝",), ["蕾丝", "莫奈", "巴洛克"]),
    (("格纹", "格子", "菱格"), ["格调"]),
    (("渐变", "晕染"), ["晕染"]),
    (("吊带",), ["吊带"]),
    (("巴洛克", "花纹丝袜", "大花"), ["巴洛克"]),
    (("千针", "超薄"), ["千针"]),
    (("无缝",), ["80D无缝"]),
    (("哑光", "天鹅绒"), ["80D哑光", "天鹅绒"]),
    (("大腿袜", "过膝袜"), ["大腿袜"]),
    (("提花",), ["后提花"]),
    (("月白", "纱彩"), ["月白"]),
    (("肌のイト", "水岛空"), ["肌のイト"]),
    (("丝袜", "连裤袜", "打底袜", "过膝", "袜"), ["袜", "千针", "热恋", "莫奈", "巴洛克", "格调", "吊带", "晕染"]),
    (("金属", "金饰", "银饰"), ["金属"]),
]
COLOR_WORDS = [
    (("藏蓝", "藏青", "深蓝"), ["藏蓝", "蓝"]),
    (("浆果红", "酒红", "暗红", "红"), ["浆果红", "酒红", "红"]),
    (("奶灰", "浅灰", "智感灰"), ["奶灰", "浅灰", "智感灰", "灰"]),
    (("奶咖", "摩卡棕", "摩卡", "深咖"), ["奶咖", "摩卡", "咖"]),
    (("白皙", "纯白", "奶白", "象牙"), ["白皙", "白"]),
    (("自然肤", "深肤", "肤色", "裸粉", "裸", "肉"), ["自然肤", "深肤", "白皙肤", "肤色", "裸", "肤"]),
    (("黑",), ["黑"]),
    (("白",), ["白"]),
    (("灰",), ["灰"]),
    (("咖", "棕", "褐", "咖啡"), ["咖", "棕"]),
    (("砂",), ["砂"]),
    (("粉",), ["粉", "肉桂"]),
    (("青", "蓝绿", "薄荷"), ["青"]),
]


def score_material(item: dict[str, Any], prompt: str) -> int:
    name = str(item.get("name") or "")
    text = str(item.get("text") or "")
    s = 0
    for words, tags in FAMILY_WORDS:
        if any(w in prompt for w in words):
            if any(t in name or t in text for t in tags):
                s += 3
            break
    for words, tags in COLOR_WORDS:
        if any(w in prompt for w in words):
            if any(t in name for t in tags):
                s += 3
            break
    for ch in set(name.replace("·", "").replace(" ", "")):
        if ch in prompt and ch not in "袜类":
            s += 1
    # 提示词提到袜子时：袜类加权、布料类降权
    if any(w in prompt for w in ("袜", "过膝", "连裤", "吊带")):
        grp = str(item.get("group") or "")
        if grp.startswith("系列·") or grp == "hosiery":
            s += 2
        elif grp in ("fabric", "leather", "metal"):
            s -= 3
    return s


COLOR_TOKENS = ("黑", "白", "灰", "咖", "棕", "褐", "肤", "裸", "粉", "红", "蓝", "紫", "绿", "米", "砂")


def _material_color_conflict(prompt: str, item: dict[str, Any]) -> bool:
    """提示词里带颜色时，材质条目的颜色与之不同就跳过，避免改色。"""
    have = {c for c in COLOR_TOKENS if c in prompt}
    if not have:
        return False
    name = str(item.get("name") or "")
    mine = {c for c in COLOR_TOKENS if c in name}
    return bool(mine) and not (mine & have)


def _texture_only(full: str, hits: list[dict[str, Any]]) -> list[str]:
    """从材质描述里只保留质感短语，丢掉颜色、D 数、系列名。"""
    parts = [s.strip() for s in str(full).split("；") if s.strip()]
    out = []
    for part in parts:
        segs = [s.strip() for s in part.split("：")[-1].split("，") if s.strip()]
        keep = [s for s in segs if not any(c in s for c in COLOR_TOKENS)
                and "D " not in s and "材质" not in s]
        if keep:
            out.append("，".join(keep))
    return out


def match_materials(prompt: str, limit: int = 2) -> list[dict[str, Any]]:
    """按提示词给材质打分；只返回最高分（并列最多 limit 条）。"""
    items = load_materials().get("items", [])
    scored = sorted(((score_material(it, prompt), it) for it in items), key=lambda x: -x[0])
    if not scored or scored[0][0] < 4:
        return []          # 没明确命中就不加，避免给白丝塞进"黑色"描述
    best = scored[0][0]
    return [it for sc, it in scored if sc == best][:limit]


def resolve_materials(ids: list[str]) -> tuple[str, str, list[dict[str, Any]]]:
    """(追加的正面描述, 追加的负面词, 命中条目)。"""
    data = load_materials()
    want = {str(x) for x in (ids or [])}
    hit = [it for it in data.get("items", []) if it.get("id") in want]
    text = "；".join(str(it.get("text") or "") for it in hit if it.get("text"))
    neg = ", ".join(str(it.get("neg") or "") for it in hit if it.get("neg"))
    return text, neg, hit


@app.get("/api/material/match")
async def material_match(q: str = "") -> dict[str, Any]:
    """给面板用：按提示词文本返回会自动选中的材质（只读，不推理）。"""
    text = (q or "").strip()
    hits = match_materials(text) if text else []
    return {"items": [{"id": it.get("id"), "name": it.get("name"),
                       "text": it.get("text")} for it in hits]}


@app.get("/api/materials")
async def get_materials() -> dict[str, Any]:
    return load_materials()


MATTE_SUFFIX = (
    "\n\n【画面约束·每次重绘都生效】真人摄影质感；皮肤哑光、可见毛孔与细纹，不油亮、不磨皮；"
    "织物呈哑光丝光，只保留柔和高光带，不出现镜面反射、湿光或塑料反光；"
    "皮革一律为哑光皮革（包括鞋与包）：写出细密皮纹、压痕与褶皱，光泽是柔和的皮面漫反射，"
    "不要漆皮、不要镜面亮面；"
    "主光为柔光、方向明确，暗部保留细节，不用均匀光照抹平体积；"
    "胶片颗粒细，避免塑料感与过度光滑。"
)


@app.post("/api/mj/redraw")
async def mj_redraw(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """以某张已生成的图为底重绘（img2img）：构图/姿势/配色基本不动，只换质感或局部内容。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    job_id = str(payload.get("job_id") or "")
    try:
        _idx = payload.get("index")
        index = int(_idx) if _idx is not None and str(_idx).strip() != "" else 1
    except (TypeError, ValueError):
        raise HTTPException(400, "index 不对") from None
    src = JOBS.get(job_id)
    if not src:
        raise HTTPException(404, "没有这个任务")
    im = next((x for x in src.get("images", []) if x.get("index") == index), None)
    if not im:
        raise HTTPException(404, "这张图不存在")
    path = _image_path(im)
    if not path:
        raise HTTPException(404, "图片文件不在了")

    try:
        denoise = float(payload.get("denoise") or 0.45)
    except (TypeError, ValueError):
        denoise = 0.45
    denoise = max(0.15, min(0.85, denoise))

    try:
        upscale = float(payload.get("upscale") or 1.0)
    except (TypeError, ValueError):
        upscale = 1.0
    upscale = max(1.0, min(2.0, upscale))

    try:
        img_scale = float(payload.get("img_scale") or 1.0)
    except (TypeError, ValueError):
        img_scale = 1.0
    img_scale = max(1.0, min(3.0, img_scale))
    img_method = str(payload.get("img_method") or "bicubic")
    if img_method not in ("bicubic", "lanczos", "bilinear", "area"):
        img_method = "bicubic"
    upscale_model = str(payload.get("upscale_model") or "").strip() or None
    upscale_on = payload.get("upscale_on")
    upscale_on = True if upscale_on is None else bool(upscale_on)

    pose_lock = bool(payload.get("pose_lock"))
    try:
        pose_strength = float(payload.get("pose_strength") or 0.8)
    except (TypeError, ValueError):
        pose_strength = 0.8
    pose_strength = max(0.0, min(1.5, pose_strength))

    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        # 没给提示词就沿用源任务的（多数时候源图的提示词就够用了）
        prompt = str(src.get("prompt") or "").strip()
    _eng = str(payload.get("engine") or "").lower()
    if not prompt and _eng != "chain":
        # 三段式允许空提示词：进链路后由视觉模型读图生成
        raise HTTPException(400, "没有提示词：源任务没存，也没有传 prompt")

    prompt_full = prompt.rstrip() + MATTE_SUFFIX

    mat_ids = payload.get("materials") or []
    auto_picked: list[str] = []
    if not mat_ids and payload.get("auto_material", True):
        auto_picked = [it["id"] for it in match_materials(prompt)
                       if not _material_color_conflict(prompt, it)]
        mat_ids = auto_picked
    mat_text, mat_neg, mat_hit = resolve_materials(mat_ids)
    if mat_text:
        # 只追加「质感」部分：条目描述里的颜色/厚度会和源图打架（实测把黑丝改成了浅灰 80D）
        texture = "；".join(_texture_only(mat_text, mat_hit))
        if texture:
            prompt_full = prompt_full.rstrip() + "\n材质质感：" + texture
            prompt = prompt.rstrip() + "\n材质质感：" + texture

    # 重绘前先腾显存
    await asyncio.to_thread(_stop_local_llm)
    await asyncio.to_thread(_stop_vision)

    name = await asyncio.to_thread(_stage_for_i2i, path, job_id + str(index))
    job = _make_mj_job(prompt, 1, src.get("ratio") or "16:9", payload.get("model"),
                       _norm_look(payload), payload.get("krea"),
                       payload.get("krea_steps"), payload.get("krea_cfg"),
                       payload.get("seed"), source=name, denoise=denoise,
                       upscale=upscale, upscale_on=upscale_on, img_scale=img_scale,
                       img_method=img_method, upscale_model=upscale_model,
                       pose_image=(name if pose_lock else None),
                       pose_strength=pose_strength)
    job["prompt_full"] = prompt_full
    try:
        _src_item = next(x for x in src.get("images", []) if x.get("index") == index)
        job["source_file"] = _src_item.get("filename")
        job["source_sub"] = _src_item.get("subfolder", "")
    except Exception:  # noqa: BLE001
        pass
    eng = str(payload.get("engine") or "").lower()
    job["engine"] = "moss2"   # 只保留 MOSS 二采这条链路
    job["refine"] = bool(payload.get("refine", False))
    job["chain_denoise"] = float(payload.get("chain_denoise") or 0.55)
    # 提示词还是骨架（没等到前端读图）就直接服务端补一份，否则模型会收到无意义文本
    _ptxt = str(job.get("prompt") or "")
    if (not _ptxt.strip()) or ("保留：" in _ptxt and len(_ptxt) < 200):
        _auto = await _auto_describe(path)
        if _auto:
            job["prompt"] = _auto
            job["prompt_full"] = _auto
            job["auto_described"] = True

    # 年龄：用户填了就用它压住年龄感（不写就按默认的年轻成年）
    _age_line = "年轻成年，约 25 岁上下"
    try:
        _age = int(payload.get("age_hint") or 0)
    except (TypeError, ValueError):
        _age = 0
    if 18 <= _age <= 70:
        job["age_hint"] = _age
        _age_line = f"约 {_age} 岁"

    # 脸的真实感靠词：重绘统一补一句（用户自己写了「磨皮/毛孔」就不重复加）
    _pf = str(job.get("prompt") or "")
    if _pf and "不要磨皮" not in _pf and "毛孔" not in _pf:
        job["prompt"] = (_pf.rstrip() +
                         "\n脸：真实亚洲女性，" + _age_line + "，眼睛偏小、双眼皮自然、"
                         "鼻梁有高度、嘴唇偏薄，皮肤哑光有毛孔、不要磨皮")
        job["prompt_full"] = job.get("prompt_full") or job["prompt"]

    # 画幅：默认跟随源图（锁结构硬塞别的比例会崩）；
    # 指定了具体画幅就用「补边」把源图变成目标比例，再锁结构。
    _want_ratio = str(payload.get("force_ratio") or "").strip()
    try:
        from PIL import Image as _Img
        import io as _io
        _im = _Img.open(_io.BytesIO(Path(path).read_bytes()))
        _im.load()
        _w, _h = _im.size
        if _want_ratio and _want_ratio in mjcore.RATIOS:
            _asp = _ratio_value(_want_ratio)
            _tw, _th = (_w, round(_w / _asp)) if _w / _h < _asp else (round(_h * _asp), _h)
            _tw += _tw % 8
            _th += _th % 8
            # 保留整幅主体，四周补灰边，靠模型把两边补成场景（不锁结构，避免画重）
            _c = _im.convert("RGB")
            _canvas = _Img.new("RGB", (_tw, _th), (110, 110, 118))
            _canvas.paste(_c, ((_tw - _w) // 2, (_th - _h) // 2))
            _tmp = Path(path).with_name(f"pad_{job['id']}_{_tw}x{_th}.png")
            with open(_tmp, "wb") as _f:
                _canvas.save(_f, "PNG")
            job["source_image"] = _stage_for_i2i(_tmp, job["id"] + "pad")
            job["no_pose"] = True
            job["_pad_path"] = str(_tmp)
            job["ratio"] = _want_ratio
        else:
            _asp = _w / max(1, _h)
            job["ratio"] = min(mjcore.RATIOS.keys(),
                               key=lambda r: abs(_ratio_value(r) - _asp))
    except Exception:  # noqa: BLE001
        pass

    job["upscale_mode"] = str(payload.get("upscale_mode") or ("pixel" if payload.get("upscale_on") else "none"))
    try:
        job["upscale_scale"] = float(payload.get("upscale_scale") or 2.0)
    except (TypeError, ValueError):
        job["upscale_scale"] = 2.0
    try:
        _l = payload.get("moss_loras") or []
        job["moss_loras"] = [[str(x[0]), float(x[1])] for x in _l if x and len(x) >= 2]
    except Exception:  # noqa: BLE001
        job["moss_loras"] = []
    try:
        _l = payload.get("krea_loras") or []
        job["krea_loras"] = [[str(x[0]), float(x[1])] for x in _l if x and len(x) >= 2]
    except Exception:  # noqa: BLE001
        job["krea_loras"] = []
    job["moss_steps"] = int(payload.get("moss_steps") or 12)
    job["final_long_edge"] = int(payload.get("final_long_edge") or 2048)
    # 也可以给「目标像素数」，按源图（或补边后）比例换算成长边
    try:
        _mp = float(payload.get("final_mp") or 0)
    except (TypeError, ValueError):
        _mp = 0.0
    if _mp > 0:
        try:
            from PIL import Image as _Img2
            import io as _io2
            _img2 = _Img2.open(_io2.BytesIO(Path(job.get("_pad_path") or path).read_bytes()))
            _img2.load()
            _aw, _ah = _img2.size
            _a = _aw / max(1, _ah)
            _h = (_mp * 1_000_000 / _a) ** 0.5
            _w = _h * _a
            job["final_long_edge"] = int(round(max(_w, _h) / 8) * 8)
        except Exception:  # noqa: BLE001
            pass
    job["chain_pose"] = float(payload.get("chain_pose") or 0.85)
    job["refine_denoise"] = float(payload.get("refine_denoise") or 0.55)
    job["source_job"] = job_id
    job["source_index"] = index
    job["materials"] = [it.get("id") for it in mat_hit]
    job["neg_extra"] = mat_neg
    async with JOBS_LOCK:
        _remember(job)
    await WORK_QUEUE.put(job["id"])
    return {"prompt": prompt, "denoise": denoise, "upscale": upscale,
            "upscale_on": upscale_on, "img_scale": img_scale, "img_method": img_method,
            "upscale_model": upscale_model, "pose_lock": pose_lock,
            "pose_strength": pose_strength,
            "materials": job["materials"], "auto": auto_picked, "job": job_public(job)}


@app.get("/api/presets")
async def get_presets(request: Request) -> dict[str, Any]:
    """提示词预设 + 最近用过的提示词（去重）。"""
    check_token(request)
    presets = [p for p in (CFG.get("prompt_presets") or []) if isinstance(p, dict)]
    seen, recent = set(), []
    for jid in reversed(JOB_ORDER):
        p = str((JOBS.get(jid) or {}).get("prompt") or "").strip()
        if not p or p in seen:
            continue
        seen.add(p)
        recent.append(p[:140])
        if len(recent) >= 15:
            break
    return {"presets": presets, "recent": recent}


@app.post("/api/presets")
async def save_preset(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    check_token(request)
    name = str(payload.get("name") or "").strip()[:40]
    text = str(payload.get("prompt") or "").strip()
    if not name or not text:
        raise HTTPException(400, "名字和提示词都要有")
    presets = [p for p in (CFG.get("prompt_presets") or []) if isinstance(p, dict) and p.get("name") != name]
    presets.insert(0, {"name": name, "prompt": text})
    CFG["prompt_presets"] = presets[:30]
    try:
        CONFIG_PATH.write_text(json.dumps(CFG, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"存不进 config.json：{exc}") from exc
    return {"ok": True, "count": len(CFG["prompt_presets"])}


@app.post("/api/upscale")
async def make_upscale(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """单独放大：给一张已有的图，排一个只放大的任务。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    job_id = str(payload.get("job_id") or "")
    try:
        _idx = payload.get("index")
        index = int(_idx) if _idx is not None and str(_idx).strip() != "" else 1
    except (TypeError, ValueError):
        raise HTTPException(400, "index 不对") from None
    src = JOBS.get(job_id)
    if not src:
        raise HTTPException(404, "没有这个任务")
    im = next((x for x in src.get("images", []) if x.get("index") == index), None)
    if not im:
        raise HTTPException(404, "这张图不存在")
    path = _image_path(im)
    if not path:
        raise HTTPException(404, "图片文件不在了")

    try:
        factor = float(payload.get("factor") or 2.0)
    except (TypeError, ValueError):
        factor = 2.0
    factor = max(1.0, min(4.0, factor))
    method = str(payload.get("method") or "h3")
    if method not in ("h3", "seedvr2", "esrgan", "bicubic"):
        method = "seedvr2"
    up_prompt = str(payload.get("prompt") or "").strip()

    await asyncio.to_thread(_stop_local_llm)
    await asyncio.to_thread(_stop_vision)
    name = await asyncio.to_thread(_stage_for_i2i, path, job_id + str(index) + "up")

    jid = uuid.uuid4().hex[:10]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    label = {"h3": "H3 语义高清", "seedvr2": "SeedVR2 7B", "esrgan": "ESRGAN", "bicubic": "bicubic"}[method]
    job = {
        "id": jid, "kind": "upscale", "created": time.time(),
        "prompt": f"放大 {factor}× · {label}", "count": 1, "total_images": 1,
        "ratio": "", "prefix": f"upscale/{stamp}_{jid}",
        "status": "queued", "stage": "排队中", "queue_position": WORK_QUEUE.qsize() + 1,
        "done_images": 0, "images": [], "prompts": [], "error": None,
        "model_label": label, "look_label": "",
        "source_job": job_id, "source_index": index,
        "source_image": name, "factor": factor, "method": method,
        "upscale_prompt": up_prompt,
        "upscale_model": method if method != "bicubic" else None,
    }
    async with JOBS_LOCK:
        _remember(job)
    await WORK_QUEUE.put(jid)
    return job_public(job)


# ---------------------------------------------------------------- 高清视频放大
_VIDEO_META_CACHE: dict[tuple[str, float, int], dict[str, Any]] = {}


def _video_entry(path: Path) -> dict[str, Any]:
    """一个可放大的视频条目：名字、大小、时长/分辨率（ffprobe 结果按 mtime+size 缓存）。"""
    st = path.stat()
    key = (path.name, st.st_mtime, st.st_size)
    meta = _VIDEO_META_CACHE.get(key)
    if meta is None:
        meta = mjcore.probe_video(path)
        if len(_VIDEO_META_CACHE) > 400:
            _VIDEO_META_CACHE.clear()
        _VIDEO_META_CACHE[key] = meta
    return {"name": path.name, "size": st.st_size, "mtime": st.st_mtime, **meta}


def _video_file(name: str) -> Path | None:
    """只认白名单目录里的文件（input / output.video / output.vupscale），禁止跳出目录。

    H3 生成的片子落在 output/video，以前这里只查 input，页面就选不到自己的成片。
    """
    base = Path(str(name or "")).name
    if not base or base != str(name or ""):
        return None
    if not base.lower().endswith(VIDEO_EXTS):
        return None
    for folder in (COMBO_INPUT, COMBO_OUTPUT / "video", COMBO_OUTPUT / "vupscale"):
        p = folder / base
        if p.is_file():
            return p
    return None


@app.get("/api/video/list")
async def list_videos(request: Request, limit: int = 60) -> dict[str, Any]:
    check_token(request)
    seen: dict[str, Path] = {}
    for folder in (COMBO_INPUT, COMBO_OUTPUT / "video", COMBO_OUTPUT / "vupscale"):
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            if p.is_file() and p.name.lower().endswith(VIDEO_EXTS) and p.name not in seen:
                seen[p.name] = p
    files = list(seen.values())
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for p in files[: max(1, min(200, limit))]:
        try:
            out.append(await asyncio.to_thread(_video_entry, p))
        except OSError:
            continue
    return {"videos": out, "engines": mjcore.VIDEO_ENGINES}


@app.get("/api/video/src")
async def video_source(request: Request, name: str = "") -> Any:
    """源视频（选中后先看一眼，别盲目放大）。"""
    check_token(request)
    p = _video_file(name)
    if not p:
        raise HTTPException(404, "input 里没有这个视频")
    from fastapi.responses import FileResponse

    return FileResponse(p, media_type=_VIDEO_MIME.get(p.suffix.lower(), "video/mp4"))


K2_PID2JOB: dict[str, str] = {}


K2_MERGE: dict[str, tuple[str, str]] = {}


def _k2_register(pid: str, prompt: str, label: str, src: str,
                 source_job: str = "", role: str = "k2real",
                 album: str = "") -> dict[str, Any] | None:
    """有源任务就把结果并进去（B 方案）；没有源任务才单独建条目。"""
    src_job = JOBS.get(source_job) if source_job else None
    if src_job is not None:
        K2_MERGE[pid] = (source_job, role)
        job = dict(src_job)
        job["k2_last_pid"] = pid
        return None
    jid = "k2" + pid[:8]
    now = time.time()
    job = {
        "id": jid, "kind": "mj", "created": now, "started": now,
        "prompt": prompt or "", "prompt_full": prompt or "",
        "count": 1, "rounds": 1, "total_images": 1, "done_images": 0,
        "status": "running", "stage": label, "model_label": label,
        "source_image": src, "prompt_id": pid, "k2_pid": pid,
        "images": [],
    }
    if album:
        job["album"] = album
    _remember(job)
    K2_PID2JOB[pid] = jid
    return job


def _k2_finish(pid: str, st: dict[str, Any]) -> None:
    merge = K2_MERGE.get(pid)
    if merge:
        sjid, role = merge
        job = JOBS.get(sjid)
        if job is not None:
            if st.get("status") == "done":
                imgs = job.get("images") or []
                nxt = max([int(i.get("index") or 0) for i in imgs] + [0]) + 1
                for it in st.get("images") or []:
                    imgs.append({"index": nxt, "role": role, "filename": it["filename"],
                                 "subfolder": it.get("subfolder", ""), "type": it.get("type", "output")})
                    nxt += 1
                job["images"] = imgs
                job["k2_images"] = (job.get("k2_images") or 0) + len(st.get("images") or [])
                _save_jobs()
            elif st.get("status") == "error":
                job["k2_error"] = str(st.get("error") or "")[:200]
                _save_jobs()
        return
    jid = K2_PID2JOB.get(pid)
    job = JOBS.get(jid) if jid else None
    if not job:
        return
    if st.get("status") == "done":
        imgs = []
        for i, it in enumerate(st.get("images") or [], 1):
            imgs.append({"index": i, "role": "final",
                         "filename": it["filename"], "subfolder": it.get("subfolder", ""),
                         "type": it.get("type", "output")})
        job["images"] = imgs
        job["done_images"] = len(imgs)
        job["status"] = "done"
        job["finished"] = time.time()
        job["elapsed"] = round(job["finished"] - job.get("started", job["finished"]), 1)
    elif st.get("status") == "error":
        job["status"] = "error"
        job["error"] = str(st.get("error") or "")[:300]
        job["finished"] = time.time()
    _save_jobs()


@app.post("/api/k2/upload")
async def k2_upload(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    """上传参考图进 ComfyUI 的 input 目录（兼容手机相册各种格式/无后缀名/中文名，返回 name 和 image）。"""
    check_token(request)
    raw_name = str(file.filename or "upload.jpg")
    base = Path(raw_name).name.strip() or "upload.jpg"
    ext = Path(base).suffix.lower()
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(400, "空文件")
    if len(raw_bytes) > 40 * 1024 * 1024:
        raise HTTPException(413, "图片太大（上限 40 MB）")

    allowed = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
    COMBO_INPUT.mkdir(parents=True, exist_ok=True)
    stem_clean = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(base).stem).strip("._-") or "img"
    stamp = f"{time.strftime('%m%d-%H%M%S')}_{uuid.uuid4().hex[:4]}"

    if ext in allowed:
        dest = COMBO_INPUT / f"{stem_clean[:40]}_{stamp}{ext}"
        try:
            dest.write_bytes(raw_bytes)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"存盘失败：{exc}") from exc
        return {"name": dest.name, "image": dest.name, "size": len(raw_bytes)}

    # 手机端可能传无后缀、.jfif、.heic、或非标准 MIME：用 PIL 转成标准 JPEG 落盘
    import io as _io
    try:
        with Image.open(_io.BytesIO(raw_bytes)) as im:
            im = im.convert("RGB")
            dest = COMBO_INPUT / f"{stem_clean[:40]}_{stamp}.jpg"
            im.save(dest, format="JPEG", quality=94)
        written = dest.stat().st_size
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"不支持的图片格式（{ext or '无后缀'}）：{exc}") from exc
    return {"name": dest.name, "image": dest.name, "size": written}


@app.post("/api/k2/real")
async def k2_real(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """提交一次漫转真（Krea2 Anything2Real V3）。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    name = str(payload.get("image") or "").strip()
    src = COMBO_INPUT / Path(name).name
    if not src.is_file():
        raise HTTPException(404, "input 里没有这张图，先上传")
    prompt = str(payload.get("prompt") or k2core.PROMPT_DEFAULT).strip() or k2core.PROMPT_DEFAULT
    try:
        mp = float(payload.get("mp") or 1.5)
    except (TypeError, ValueError):
        mp = 1.5
    mp = max(0.5, min(3.0, mp))
    try:
        seed = int(payload.get("seed") or 0)
    except (TypeError, ValueError):
        seed = 0
    try:
        unet = str(payload.get("unet") or "").strip() or None
        pid = await asyncio.to_thread(k2core.start, src.name, prompt, mp=mp, seed=seed, unet=unet)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"提交失败：{exc}") from exc
    reg = _k2_register(pid, prompt, "漫转真 · K2", src.name,
                       source_job=str(payload.get("job_id") or ""), role="k2real")
    if reg is not None:
        _link_variant_job(reg, payload, "k2real", prompt)
        _save_jobs()
    asyncio.create_task(_k2_watch(pid))
    return {"pid": pid, "job_id": (reg["id"] if reg else ""), "image": src.name, "prompt": prompt}


K2_PRESET_HINTS = (
    (("turbo", "muse"), 8, 1.0),
    (("raw", "base", "moody"), 26, 3.5),
    (("ultra",), 8, 1.0),
)


def _k2_preset_for(name: str) -> tuple[int, float]:
    low = name.lower()
    for keys, steps, cfg in K2_PRESET_HINTS:
        if any(k in low for k in keys):
            return steps, cfg
    return 8, 1.0


@app.get("/api/k2/models")
async def k2_models(request: Request) -> dict[str, Any]:
    """漫转可用的 Krea2 底模（排除 NVFP4）+ 建议步数/CFG。"""
    check_token(request)
    try:
        info = await asyncio.to_thread(
            lambda: mjcore.http_get(CFG["comfy"] + "/object_info/UNETLoader", timeout=8).json())
        names = ((info.get("UNETLoader") or {}).get("input") or {}).get("required", {}) \
            .get("unet_name", [[]])[0] or []
    except Exception:  # noqa: BLE001
        names = []
    out = []
    for n in names:
        low = str(n).lower()
        if "krea" not in low:
            continue
        if "nvfp4" in low or "yogi" in low:   # 用户要求漫转不用 NVFP4
            continue
        if "raw" in low or "base" in low:     # 原始底模在编辑链里必糊，直接不上架
            continue
        steps, cfg = _k2_preset_for(n)
        note = ""
        if "raw" in low or "base" in low:
            steps, cfg = 14, 2.5
            note = "raw 原始底模：编辑链会糊，不推荐"
        has_th = _mj_find_thumb("krea", n) is not None
        out.append({
            "id": n,
            "label": Path(n).stem,
            "steps": steps,
            "cfg": cfg,
            "note": note,
            "thumb": ("/api/mj/thumb?" + urllib.parse.urlencode({"kind": "krea", "name": n})) if has_th else "",
        })
    # int8 turbo 作为默认，排在第一个
    def _rank(m: dict) -> tuple:
        low = m["id"].lower()
        if "turbo_int8" in low:
            return (0, m["label"])
        return (1, m["label"])
    out.sort(key=_rank)
    for i, m in enumerate(out):
        m["default"] = (i == 0)
    return {"models": out}


@app.post("/api/k2/prepare")
async def k2_prepare(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """只准备参考图（复制进 input），不提交生成——进页面默认不自动开跑。"""
    check_token(request)
    path, _item = _path_from_payload(payload)
    if not path or not Path(path).is_file():
        raise HTTPException(404, "找不到这张图")
    sp = Path(path)
    name = f"k2src_{time.strftime('%m%d-%H%M%S')}_{sp.stem[:24]}{sp.suffix or '.png'}"
    dest = COMBO_INPUT / name
    COMBO_INPUT.mkdir(parents=True, exist_ok=True)
    try:
        dest.write_bytes(sp.read_bytes())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"复制图片失败：{exc}") from exc
    return {"image": dest.name}


@app.post("/api/k2/from-image")
async def k2_from_image(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """把画廊里已有的图直接送进漫转真（不用先上传）。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    path, _item = _path_from_payload(payload)
    if not path or not Path(path).is_file():
        raise HTTPException(404, "找不到这张图")
    src = Path(path)
    name = f"k2src_{time.strftime('%m%d-%H%M%S')}_{src.stem[:24]}{src.suffix or '.png'}"
    dest = COMBO_INPUT / name
    COMBO_INPUT.mkdir(parents=True, exist_ok=True)
    try:
        dest.write_bytes(src.read_bytes())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"复制图片失败：{exc}") from exc
    prompt = str(payload.get("prompt") or k2core.PROMPT_DEFAULT).strip() or k2core.PROMPT_DEFAULT
    try:
        unet = str(payload.get("unet") or "").strip() or None
        pid = await asyncio.to_thread(k2core.start, dest.name, prompt, mp=1.5, seed=0, unet=unet)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"提交失败：{exc}") from exc
    _k2_register(pid, prompt, "漫转真 · K2", dest.name,
                 source_job=str(payload.get("job_id") or ""), role="k2real")
    return {"pid": pid, "image": dest.name}


@app.post("/api/k2/second")
async def k2_second(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """把漫转出来的图接着走 Krea2 二采。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    name = str(payload.get("image") or "").strip()
    filename = str(payload.get("filename") or "").strip()
    src: Path | None = None
    if name:
        cand = COMBO_INPUT / Path(name).name
        if cand.is_file():
            src = cand
    if src is None and filename:
        cand2 = COMBO_OUTPUT / Path(payload.get("subfolder") or "").name / Path(filename).name
        if cand2.is_file():
            dst = COMBO_INPUT / f"k2in_{time.strftime('%m%d-%H%M%S')}_{Path(filename).stem[:20]}.png"
            COMBO_INPUT.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(cand2.read_bytes())
            src = dst
    if src is None:
        raise HTTPException(404, "找不到要二采的图")
    prompt = str(payload.get("prompt") or "").strip()
    try:
        denoise = float(payload.get("denoise") or 0.4)
    except (TypeError, ValueError):
        denoise = 0.4
    denoise = max(0.1, min(0.7, denoise))
    model = str(payload.get("model") or "").strip() or None
    loras = payload.get("loras") or None
    try:
        pid = await asyncio.to_thread(k2core.second_start, src.name, prompt,
                                      denoise=denoise, mp=1.5, model=model, loras=loras)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"提交失败：{exc}") from exc
    _k2_register(pid, prompt, "Krea2 二采 · MJ 同源", src.name,
                 source_job=str(payload.get("job_id") or ""), role="k2second")
    return {"pid": pid, "image": src.name, "denoise": denoise}


@app.post("/api/same/start")
async def same_start(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """同人四组：一张参考图 + 场景约束 → 4 张同角色不同背景。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    src: Path | None = None
    name = str(payload.get("image") or "").strip()
    if name:
        cand = COMBO_INPUT / Path(name).name
        if cand.is_file():
            src = cand
    if src is None:
        path, _item = _path_from_payload(payload)
        if path and Path(path).is_file():
            sp = Path(path)
            dst = COMBO_INPUT / f"same_{time.strftime('%m%d-%H%M%S')}_{sp.stem[:20]}{sp.suffix or '.png'}"
            COMBO_INPUT.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(sp.read_bytes())
            src = dst
    if src is None:
        raise HTTPException(404, "找不到参考图")
    constraint = str(payload.get("constraint") or "全部室外，避免室内重复").strip()
    fast = bool(payload.get("fast"))
    artist = str(payload.get("artist") or "").strip()[:2000]
    try:
        prompts = await asyncio.to_thread(samecore.make_prompts, constraint, 4, artist)
        pid = await asyncio.to_thread(samecore.start, src.name, prompts, fast=fast)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"提交失败：{exc}") from exc
    _k2_register(pid, constraint, "同人四组 · Qwen Edit" + ("（极速）" if fast else ""),
                 src.name, album="同人四组")
    return {"pid": pid, "image": src.name, "prompts": prompts, "fast": fast}


_K2_STYLES: list[dict[str, Any]] = []


def _load_k2_styles() -> list[dict[str, Any]]:
    global _K2_STYLES
    if _K2_STYLES:
        return _K2_STYLES
    p = HERE / "data" / "k2_styles.json"
    try:
        _K2_STYLES = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        _K2_STYLES = []
    return _K2_STYLES


@app.get("/api/krea2/base-models")
async def krea2_base_models(request: Request) -> dict[str, Any]:
    """本地可用的 Krea2 底模（供画质/底模对比用）。"""
    check_token(request)
    out: list[dict[str, Any]] = []
    root = COMBO_OUTPUT.parent / "models" / "diffusion_models"
    for folder in (root, root / "Krea2"):
        if not folder.is_dir():
            continue
        for p in sorted(folder.glob("*.safetensors")):
            low = p.name.lower()
            if "krea" not in low:
                continue
            rel = str(p.relative_to(root))
            out.append({"file": rel.replace("/", "\\"),
                        "name": p.stem,
                        "gb": round(p.stat().st_size / 1e9, 1),
                        "thumb": _base_thumb(p.stem)})
    return {"models": out}


_TRIG_CACHE: dict[str, list[str]] = {}


_TAG_CACHE: dict[str, list[str]] = {}


def _lora_tags() -> dict[str, list[str]]:
    global _TAG_CACHE
    if _TAG_CACHE:
        return _TAG_CACHE
    p = HERE / "data" / "k2_lora_tags.json"
    try:
        _TAG_CACHE = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        _TAG_CACHE = {}
    return _TAG_CACHE


def _lora_triggers() -> dict[str, list[str]]:
    global _TRIG_CACHE
    if _TRIG_CACHE:
        return _TRIG_CACHE
    p = HERE / "data" / "k2_lora_triggers.json"
    try:
        _TRIG_CACHE = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        _TRIG_CACHE = {}
    return _TRIG_CACHE


@app.get("/api/krea2/artist-styles")
async def krea2_artist_styles(request: Request) -> dict[str, Any]:
    """画师串库（来自「画风分享」两张表：Anima 23 条 / 光辉系 39 条，带示例图）。"""
    check_token(request)
    p = STATIC / "krea2-styles" / "index.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise HTTPException(404, "画师串库还没生成")
    groups = []
    for name, items in data.items():
        groups.append({"name": name, "items": [
            {"artist": it.get("artist") or "", "prompt": it.get("prompt") or "",
             "thumb": it.get("thumb") or "", "our": it.get("our") or "",
             "our_at": it.get("our_at") or "", "base": it.get("base") or "",
             "thumb_sm": it.get("thumb_sm") or "", "our_sm": it.get("our_sm") or "",
             "our_at_sm": it.get("our_at_sm") or ""}
            for it in items]})
    return {"groups": groups,
            "total": sum(len(g["items"]) for g in groups)}


_LORA_ZH = [
    ("ghibli", "吉卜力"),
    ("cyberpunk", "赛博朋克"),
    ("dark_Fantasy_90s", "90s 暗黑奇幻"),
    ("Hyperdetailed", "超细节插画"),
    ("WaterColor", "水彩"),
    ("K2_Anime_Flat", "平涂动漫"),
    ("ta86_inkriot", "粗黑线墨"),
    ("MythD4rkL1nes", "暗色粗线"),
    ("VividlySurreal", "鲜艳超现实"),
    ("zidiusArt", "忧郁笔触"),
    ("MIDJ", "杂志构图"),
    ("Niji_Sweet_Spot", "Niji 甜美"),
    ("AIIllust", "AI 番剧插画"),
    ("amber", "琥珀色调"),
    ("BArtstyle", "艺术笔触"),
    ("carefull", "半写实"),
    ("nnegret", "线稿动漫"),
    ("AfterveilWornMemory", "褪色记忆"),
    ("enaa97", "enaa97 笔触"),
    ("masterpieces", "杰作精修"),
    ("Houtei9", "河底9 画风"),
    ("wooupp", "si 笔触"),
    ("H4LPH4S9", "电影光影"),
    ("rda", "真实细节二次元"),
    ("Afterlight", "Afterlight 光影"),
]


def _lora_zh(name: str) -> str:
    """LoRA 的中文说明（按文件名关键词，20 条一张表）。"""
    low = str(name or "").lower()
    for key, zh in _LORA_ZH:
        if key.lower() in low:
            return zh
    return ""


def _base_thumb(name: str) -> str:
    """Krea2 底模缩略图（tools/gen_base_thumbs.py 生成到 static/krea2-base-thumbs/）。"""
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in str(name or ""))[:70]
    if not safe:
        return ""
    f = STATIC / "krea2-base-thumbs" / f"{safe}.jpg"
    if not f.is_file():
        return ""
    return "/static/krea2-base-thumbs/" + urllib.parse.quote(f"{safe}.jpg")


def _lora_thumb(stem: str) -> str:
    """LoRA 缩略图（tools/gen_lora_thumbs.py 生成到 static/krea2-lora-thumbs/）。"""
    f = STATIC / "krea2-lora-thumbs" / f"{stem}.jpg"
    if not f.is_file():
        return ""
    return "/static/krea2-lora-thumbs/" + urllib.parse.quote(f"{stem}.jpg")


@app.get("/api/krea2/library")
async def krea2_library(request: Request) -> dict[str, Any]:
    """Krea2 动漫页的三个「库」：LoRA / 底模 / 画风，都带缩略图。"""
    check_token(request)
    lib = STATIC / "k2-lib"
    manifests: dict[str, dict[str, str]] = {}
    for key in ("manifest", "base_manifest"):
        try:
            manifests[key] = json.loads((lib / f"{key}.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            manifests[key] = {}
    lora_thumbs = manifests["manifest"].get("loras", {}) if isinstance(manifests["manifest"].get("loras"), dict) else {}
    style_thumbs = manifests["manifest"].get("styles", {}) if isinstance(manifests["manifest"].get("styles"), dict) else {}
    base_thumbs = manifests["base_manifest"]

    trig = await asyncio.to_thread(_lora_triggers)
    tags = await asyncio.to_thread(_lora_tags)
    root = COMBO_OUTPUT.parent / "models" / "loras"
    loras: list[dict[str, Any]] = []
    for folder in ("Krea2-二次元", "Krea2-动漫2", "Krea2-动漫", "K2"):
        d = root / folder
        if not d.is_dir():
            continue
        for p_ in sorted(d.glob("*.safetensors")):
            rel = folder + chr(92) + p_.name
            words: list[str] = []
            for w in trig.get(p_.name) or []:
                for piece in str(w).split(","):
                    piece = piece.strip()
                    if piece and piece not in words:
                        words.append(piece)
            loras.append({"file": rel, "name": p_.stem, "folder": folder,
                          "triggers": words, "tags": tags.get(p_.name) or [],
                          "mb": round(p_.stat().st_size / 1e6),
                          "thumb": lora_thumbs.get(rel) or ""})

    bases: list[dict[str, Any]] = []
    droot = COMBO_OUTPUT.parent / "models" / "diffusion_models"
    seen: set[str] = set()
    for folder in (droot / "Krea2", droot):
        if not folder.is_dir():
            continue
        for p_ in sorted(folder.glob("*.safetensors")):
            if "Krea2" not in (p_.name + str(folder.name)):
                continue
            if p_.stem in seen:
                continue
            seen.add(p_.stem)
            thumb = ""
            for key, url in base_thumbs.items():
                if key.lower() in p_.stem.lower() or p_.stem.lower().startswith(key.lower()):
                    thumb = url
                    break
            bases.append({"file": p_.name, "name": p_.stem,
                          "gb": round(p_.stat().st_size / 1e9, 1),
                          "thumb": thumb})

    styles: list[dict[str, Any]] = []
    for s in await asyncio.to_thread(_load_k2_styles):
        nm = s.get("name") or ""
        styles.append({"name": nm, "group": s.get("group") or "",
                       "prompt": s.get("prompt") or "",
                       "thumb": style_thumbs.get(nm) or ""})

    return {"loras": loras, "basemodels": bases, "styles": styles,
            "counts": {"loras": len(loras), "basemodels": len(bases), "styles": len(styles)}}


@app.get("/api/krea2/loras")
async def krea2_loras(request: Request) -> dict[str, Any]:
    """Krea2 动漫相关 LoRA 全量列表（带触发词），给「自由组合」面板用。"""
    check_token(request)
    trig = await asyncio.to_thread(_lora_triggers)
    root = COMBO_OUTPUT.parent / "models" / "loras"
    out: list[dict[str, Any]] = []
    for folder in ("Krea2-二次元", "Krea2-动漫2", "Krea2-动漫", "K2"):
        d = root / folder
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.safetensors")):
            words = trig.get(p.name) or []
            flat: list[str] = []
            for w in words:
                for piece in str(w).split(","):
                    piece = piece.strip()
                    if piece and piece not in flat:
                        flat.append(piece)
            out.append({"file": folder + chr(92) + p.name, "name": p.stem,
                        "folder": folder, "triggers": flat,
                        "tags": _lora_tags().get(p.name, []),
                        "zh": _lora_zh(p.stem),
                        "thumb": _lora_thumb(p.stem),
                        "mb": round(p.stat().st_size / 1e6)})
    return {"loras": out}


def _mj_find_thumb(kind: str, name: str) -> Path | None:
    """查找二采底模（Krea2）或二采 LoRA 对应的本地预览图。"""
    clean = Path(str(name or "").replace("\\", "/")).as_posix().lstrip("/")
    if not clean or ".." in clean.split("/"):
        return None
    mroot = COMBO_OUTPUT.parent / "models"
    bases = [mroot / "loras"] if kind == "lora" else [mroot / "diffusion_models", mroot / "checkpoints"]
    suffixes = (".preview.png", ".preview.jpg", ".preview.jpeg", ".preview.webp", ".png", ".jpg", ".jpeg", ".webp")
    for base in bases:
        cand = base / clean
        parent = cand.parent
        stem = cand.stem
        if parent.is_dir():
            for suf in suffixes:
                p = parent / f"{stem}{suf}"
                if p.is_file():
                    return p
                p2 = parent / f"{cand.name}{suf}"
                if p2.is_file():
                    return p2
    if kind == "lora":
        st_dir = STATIC / "krea2-lora-thumbs"
        stem = Path(clean).stem
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            p = st_dir / f"{stem}{ext}"
            if p.is_file():
                return p
    return None


@app.get("/api/mj/thumb")
async def mj_thumb(request: Request, kind: str = "lora", name: str = "") -> FileResponse:
    """将二采底模 / LoRA 的本地预览图实时压缩为 360x480 JPEG 缓存返回（手机端秒开）。"""
    import hashlib as _hl
    from PIL import Image as _PILImage

    check_token(request)
    k = kind.strip().lower()
    if k not in ("krea", "lora"):
        raise HTTPException(400, "未知类型")
    src = _mj_find_thumb(k, name)
    if not src:
        raise HTTPException(404, "无预览图")
    cache_dir = STATIC / "mj-thumbs" / "_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    sig = _hl.md5(f"{k}:{src}:{src.stat().st_mtime_ns}".encode("utf-8")).hexdigest()[:16]
    dst = cache_dir / f"{sig}.jpg"
    if not dst.is_file():
        def _build() -> None:
            with _PILImage.open(src) as im:
                im = im.convert("RGB")
                im.thumbnail((360, 480))
                im.save(dst, format="JPEG", quality=82, optimize=True)
        await asyncio.to_thread(_build)
    return FileResponse(dst, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/mj/krea-loras")
async def mj_krea_loras(request: Request) -> dict[str, Any]:
    """MJ 4.5 二采可用全部 Krea2 LoRA（写实/电影/人像优先，含全部 Krea2 子目录与缩略图）。"""
    check_token(request)
    root = COMBO_OUTPUT.parent / "models" / "loras"
    folders = (
        "krea2-CC大佬loras",
        "Krea2-电影感",
        "K2",
        "Krea2-功能",
        "Krea2-二次元",
        "Krea2-动漫",
        "Krea2-动漫2",
    )
    out: list[dict[str, Any]] = []
    for folder in folders:
        d = root / folder
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.safetensors")):
            rel = folder + chr(92) + p.name
            has_th = _mj_find_thumb("lora", rel) is not None
            out.append({
                "file": rel,
                "name": p.stem,
                "folder": folder,
                "thumb": ("/api/mj/thumb?" + urllib.parse.urlencode({"kind": "lora", "name": rel})) if has_th else "",
            })
    return {"loras": out}


@app.get("/api/krea2/presets")
async def krea2_presets(request: Request) -> dict[str, Any]:
    """风格预设 + 每条 LoRA 的触发词（来自 C 站 trainedWords）。"""
    check_token(request)
    trig = await asyncio.to_thread(_lora_triggers)
    out = []
    for key, loras in kaanime.PRESETS.items():
        words: list[str] = []
        for name, _w in loras:
            base = str(name).split("\\")[-1].split("/")[-1]
            for w in trig.get(base, []) or []:
                for piece in str(w).split(","):
                    piece = piece.strip()
                    if piece and piece not in words:
                        words.append(piece)
        out.append({"key": key, "loras": [n for n, _ in loras], "triggers": words})
    return {"presets": out}


def _style_thumb(sid: int) -> str:
    """画风缩略图（tools/gen_style_thumbs.py 生成）。"""
    f = STATIC / "krea2-style-thumbs" / f"{sid}.jpg"
    return f"/static/krea2-style-thumbs/{sid}.jpg" if f.is_file() else ""


@app.get("/api/krea2/styles")
async def krea2_styles(request: Request) -> dict[str, Any]:
    """画风库（来自 B 站梨花版的提示词引擎第 8 章）。"""
    check_token(request)
    items = await asyncio.to_thread(_load_k2_styles)
    groups: dict[str, list[dict[str, Any]]] = {}
    for i, it in enumerate(items):
        groups.setdefault(it.get("group") or "其他", []).append(
            {"id": i, "name": it.get("name") or "", "prompt": it.get("prompt") or "",
             "thumb": _style_thumb(i)})
    return {"groups": [{"name": k, "items": v} for k, v in groups.items()], "total": len(items)}


@app.post("/api/krea2/anime/start")
async def krea2_anime_start(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """Krea2 动漫文生图：提示词可以来自 /api/mj/random 的本地词库。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    prompt = str(payload.get("prompt") or "").strip()
    theme = str(payload.get("theme") or "").strip()
    if len(prompt) < 2 and len(theme) < 2:
        raise HTTPException(400, "提示词太短")
    try:
        count = max(1, min(4, int(payload.get("count") or 1)))
    except (TypeError, ValueError):
        count = 1
    preset = str(payload.get("preset") or "lihua5").strip().lower()
    _custom = payload.get("loras")
    custom_loras: list[list[Any]] | None = None
    if isinstance(_custom, list):
        cleaned: list[list[Any]] = []
        for it in _custom[:6]:
            if not isinstance(it, dict):
                continue
            nm = str(it.get("file") or "").strip()
            if not nm:
                continue
            try:
                w = float(it.get("weight") if it.get("weight") is not None else 0.8)
            except (TypeError, ValueError):
                w = 0.8
            cleaned.append([nm, round(max(0.0, min(1.5, w)), 2)])
        custom_loras = cleaned or None
    try:
        width = int(payload.get("width") or 832)
        height = int(payload.get("height") or 1216)
    except (TypeError, ValueError):
        width, height = 832, 1216
    width = max(512, min(2048, width // 8 * 8))
    height = max(512, min(2048, height // 8 * 8))
    seeds = []
    pids = []
    for _ in range(count):
        try:
            pid = await asyncio.to_thread(kaanime.start, prompt, width=width, height=height,
                                          preset=preset,
                                          strength=float(payload.get("strength") or 1.0),
                                          quality=str(payload.get("quality") or "hd"),
                                          unet=str(payload.get("unet") or ""),
                                          loras=custom_loras,
                                          style_prefix=bool(payload.get("style_prefix", False)),
                                          theme=theme)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"提交失败：{exc}") from exc
        pids.append(pid)
    job_ids: list[str] = []
    for _p in pids:
        reg = _k2_register(_p, prompt, "Krea2 动漫", prompt[:40], album="Krea2 动漫")
        if reg is not None:
            _link_variant_job(reg, payload, "anime", prompt)
            job_ids.append(str(reg["id"]))
        asyncio.create_task(_k2_watch(_p))
    if job_ids and (payload.get("variant_id") or payload.get("variant_item_id")):
        _save_jobs()
    try:
        final_prompt = kaanime.compose_prompt(prompt, theme,
                                              bool(payload.get("style_prefix", False)))
    except Exception:  # noqa: BLE001
        final_prompt = prompt or theme
    if str(payload.get("quality") or "hd").lower() == "hd":
        if width in (832, 0):
            width = 1440
        if height in (1216, 0):
            height = 1984
    return {"pids": pids, "job_ids": job_ids, "count": count, "preset": preset,
            "width": width, "height": height, "prompt": final_prompt}


def _h3_attach_by_file(job: dict[str, Any]) -> bool:
    """ComfyUI 历史丢了（重启/清过 history）时，用输出目录里新出现的视频兜底。"""
    try:
        folder = COMBO_OUTPUT / "video"
        if not folder.is_dir():
            return False
        used = set()
        for j in JOBS.values():
            for im in j.get("images") or []:
                used.add(str(im.get("filename") or ""))
        started = float(job.get("started") or 0) - 5
        cands = sorted((p for p in folder.glob("*.mp4") if p.stat().st_mtime >= started),
                       key=lambda x: x.stat().st_mtime)
        pick = next((p for p in cands if p.name not in used), None)
        if not pick:
            return False
        job["images"] = [{"index": 1, "role": "final", "filename": pick.name,
                          "subfolder": "video", "type": "output", "kind": "video"}]
        job["status"] = "done"
        job["stage"] = "H3 视频 · 已完成（按文件补录）"
        job["finished"] = time.time()
        job["done_images"] = 1
        _save_jobs()
        return True
    except Exception:  # noqa: BLE001
        return False


async def _h3_watch(pid: str, limit: int = 480) -> None:
    """后台盯 H3 任务：完成/失败都写回任务记录，不依赖前端轮询。"""
    for _ in range(limit):
        await asyncio.sleep(5)
        try:
            st = await asyncio.to_thread(h3vid.status, pid)
        except Exception:  # noqa: BLE001
            continue
        if st.get("status") in ("done", "error"):
            try:
                _k2_finish(pid, {"status": st.get("status"), "error": st.get("error"),
                                 "images": [{"filename": v["filename"], "subfolder": v.get("subfolder", ""),
                                             "type": "output", "kind": "video"} for v in (st.get("videos") or [])]})
            except Exception:  # noqa: BLE001
                pass
            if st.get("status") == "error":
                jid = K2_PID2JOB.get(pid)
                job = JOBS.get(jid) if jid else None
                if job and not (job.get("images") or []):
                    _h3_attach_by_file(job)
            return
        # 历史查不到 + 队列空了：按文件兜底
        jid = K2_PID2JOB.get(pid)
        job = JOBS.get(jid) if jid else None
        if job and not (job.get("images") or []):
            try:
                q = mjcore.http_get(CFG["comfy"] + "/queue", timeout=5).json()
                idle = not (q.get("queue_running") or q.get("queue_pending"))
            except Exception:  # noqa: BLE001
                idle = False
            if idle and time.time() - float(job.get("started") or 0) > 90:
                _h3_attach_by_file(job)


async def _h3_reconcile() -> None:
    """启动时把「重启时中断但 ComfyUI 已完成或仍在跑」的 H3 视频/角色图任务自动补回或续盯。"""
    await asyncio.sleep(2)
    for job in list(JOBS.values()):
        album = job.get("album") or ""
        if album not in ("H3 视频", "角色图"):
            continue
        is_interrupted = (
            job.get("status") == "running"
            or (job.get("status") == "error" and "服务重启" in str(job.get("error") or "") and not (job.get("images") or []))
        )
        if not is_interrupted:
            continue
        pid = str(job.get("prompt_id") or job.get("k2_pid") or "")
        if not pid:
            continue
        K2_PID2JOB[pid] = str(job.get("id") or "")
        try:
            st = await asyncio.to_thread(h3vid.status if album == "H3 视频" else k2core.status, pid)
        except Exception:  # noqa: BLE001
            continue
        if st.get("status") == "done":
            imgs = (
                [{"filename": v["filename"], "subfolder": v.get("subfolder", ""), "type": "output", "kind": "video"}
                 for v in (st.get("videos") or [])]
                if album == "H3 视频"
                else (st.get("images") or [])
            )
            if imgs:
                job.pop("error", None)
                _k2_finish(pid, {"status": "done", "images": imgs})
        elif st.get("status") == "running":
            # 如果 ComfyUI 里真的还在跑/排队，自动恢复监听
            try:
                q = mjcore.http_get(CFG["comfy"] + "/queue", timeout=5).json()
                active = {x[1] for x in (q.get("queue_running") or []) + (q.get("queue_pending") or []) if len(x) > 1}
            except Exception:  # noqa: BLE001
                active = set()
            if pid in active:
                job["status"] = "running"
                job.pop("error", None)
                _save_jobs()
                asyncio.create_task(_h3_watch(pid) if album == "H3 视频" else _k2_watch(pid))
        if album == "H3 视频" and not (job.get("images") or []) and job.get("status") != "running":
            _h3_attach_by_file(job)


# _h3_reconcile 已统一迁移至 lifespan 启动与回收


DIRECTOR_SYS = (
    "你是分镜导演，把用户的意图（可留空）写成一段几秒钟的短片分镜。"
    "规则：1) 每条只写画面能看见/听见的东西，禁止抽象词（唯美/电影感/氛围感）；"
    "2) 动作要含量化（角度、幅度、时间），并写出动力链：发根→中段→发梢、受力→传导→落定；"
    "3) 光源要写世界位置和受光面（例：主光来自右后方窗户，受光面固定在画面右侧）；"
    "4) 结尾状态写姿态与视线；5) 环境声只写环境与动作声，不写台词；"
    "6) 分镜拆两段：action 是前半段（起势到中段），action2 是后半段（中段到收势），两段要能接上；"
    "7) 台词你自己编一句（默认必须有）：贴人物当下的状态和场景，口语、不超过 15 个字；"
    "   只有在明确不适合开口时才给空串（背对镜头说话、嘴里有东西、正在大笑或尖叫）；"
    "   speaker 写声音质感（例：a calm, slightly hoarse female voice），不要写人名；"
    "8) 全部用中文（speaker 用英文），每条不超过 60 字。只输出 JSON，不要解释、不要代码块。"
)


@app.post("/api/h3/fill")
async def h3_fill(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """用本地 LLM 按导演 skill 的规则把意图拆成六个字段。"""
    check_token(request)
    intent = str(payload.get("intent") or "").strip()
    if len(intent) < 2 and not str(payload.get("image") or "").strip() and not payload.get("job_id"):
        raise HTTPException(400, "先写一句意图，或先选一张首帧图")
    medium = {"live": "真人写真", "anime": "2D 动画", "cg": "3D CG"}.get(
        str(payload.get("medium") or "live"), "真人写真")
    camera = str(payload.get("camera") or "push_slow")
    img_path: Path | None = None
    name = str(payload.get("image") or "").strip()
    if name:
        cand = COMBO_INPUT / Path(name).name
        if cand.is_file():
            img_path = cand
    if img_path is None and payload.get("job_id"):
        try:
            _p, _it = _path_from_payload(payload)
            if _p and Path(_p).is_file():
                img_path = Path(_p)
        except Exception:  # noqa: BLE001
            img_path = None

    _sec = float(payload.get("seconds") or 5)
    _beat_a = 0.8
    _beat_b = max(_beat_a + 1.0, _sec - 1.2)
    if intent:
        _intent_line = f"意图：{intent}\n"
    else:
        _intent_line = ("意图：（用户没写，请自己设计一个符合画面姿势的自然动作，"
                        "不要凭空加转身/走动/换景，优先呼吸、视线、手指、发丝、衣物这些小动作）\n")
    _motion = str(payload.get("motion") or "medium").strip().lower()
    _motion_word = {"small": "小幅度（呼吸/视线/手指/衣物这类），不要整体位移",
                    "medium": "中等幅度（上身转动、抬手、重心转移）",
                    "large": "大幅度（起身、转身、迈步、肢体大摆动），结尾姿态要和开场明显不同"}.get(_motion, "")
    question = (f"媒介：{medium}；镜头运动：{camera}；时长：{_sec:.0f} 秒；动作幅度：{_motion_word}。\n"
                + _intent_line +
                f"动作窗口按 {_beat_a:.1f}s → {_beat_b:.1f}s 写，结尾 {_beat_b:.1f}s → {_sec:.0f}s 写落定。\n"
                "输出 JSON，键固定为 anchor（身份锚：服装/发型/姿态/场景，必须来自画面）、"
                "action（前半段动作与动力链）、action2（后半段动作，接住 action）、"
                "light（光源坐标，要符合画面里的实际光向）、ending（结尾状态）、sound（环境声）、"
                "speech（你编的一句台词，不适合说话就给空串）、speaker（英文声音质感描述）。")
    text = ""
    used_vl = False
    _vl_ok = False
    if img_path is not None:
        try:
            _vl_ok = await asyncio.to_thread(_start_local_vl)
            if not _vl_ok:
                print("[h3-fill] 视觉模型没起来（检查 config.json 的 local_vl）", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[h3-fill] 视觉模型启动异常: {exc}", flush=True)
    if _vl_ok:
        used_vl = True
        port = int((CFG.get("local_vl") or {}).get("port", 8091))
        try:
            import base64 as _b64
            raw = await asyncio.to_thread(img_path.read_bytes)
            b64 = _b64.b64encode(raw).decode()
            suffix = img_path.suffix.lower().lstrip(".") or "png"
            mime = "image/jpeg" if suffix in ("jpg", "jpeg") else f"image/{suffix}"
            body = {
                "model": "local-vl",
                "messages": [
                    {"role": "system", "content": DIRECTOR_SYS},
                    {"role": "user", "content": [
                        {"type": "text", "text": question},
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                    ]},
                ],
                "temperature": 0.6,
                "max_tokens": 800,
            }
            r = await asyncio.to_thread(mjcore.http_post,
                                        f"http://127.0.0.1:{port}/v1/chat/completions",
                                        json=body, timeout=600)
            r.raise_for_status()
            text = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        except Exception as exc:  # noqa: BLE001
            print(f"[h3-fill] 视觉失败，退回文本模型: {exc}", flush=True)
            text = ""
        finally:
            await asyncio.to_thread(_stop_local_vl)
    if not text:
        # 没有图或视觉失败 -> 退回纯文本 4B
        if not await asyncio.to_thread(_start_local_llm):
            raise HTTPException(503, "本地模型没起来（config.json 的 local_llm / local_vl）")
        port = int((CFG.get("local_llm") or {}).get("port", 8090))
        body = {
            "model": "local",
            "messages": [{"role": "system", "content": DIRECTOR_SYS},
                         {"role": "user", "content": question}],
            "temperature": 0.7,
            "max_tokens": 700,
        }
        try:
            r = await asyncio.to_thread(mjcore.http_post, f"http://127.0.0.1:{port}/v1/chat/completions",
                                        json=body, timeout=180)
            r.raise_for_status()
            text = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        finally:
            await asyncio.to_thread(_stop_local_llm)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise HTTPException(502, f"模型没给出 JSON：{text[:120]}")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        raise HTTPException(502, "模型输出不是合法 JSON")
    out = {k: str(data.get(k) or "").strip()[:200]
           for k in ("anchor", "action", "action2", "light", "ending", "sound", "speech", "speaker")}
    return {"fields": out, "raw": text[:400], "vision": used_vl}


@app.post("/api/h3/compose")
async def h3_compose(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """把「导演模式」里的字段拼成 H3 的 I2VA / FL2VA 提示词骨架。"""
    check_token(request)

    def _s(key: str, default: str = "") -> str:
        return str(payload.get(key) or default).strip()

    mode = _s("mode", "i2va").lower()
    seconds = 5.0
    try:
        seconds = max(2.0, min(20.0, float(payload.get("seconds") or 5)))
    except (TypeError, ValueError):
        seconds = 5.0
    sec = f"{seconds:.2f}"

    medium_map = {
        "live": "Live-action photograph, cinematic",
        "anime": "2D-animated, cinematic",
        "cg": "Fully computer-generated character animation, cinematic",
    }
    medium = medium_map.get(_s("medium", "live"), medium_map["live"])

    anchor = _s("anchor")
    speech = _s("speech")
    speaker = _s("speaker") or "the young woman with a calm voice"
    action = _s("action")
    action2 = _s("action2")
    motion = _s("motion", "medium").lower()
    MOTION_HINT = {
        "small": "Overall movement stays small and contained: breathing, gaze, fingers, fabric settling.",
        "medium": "",
        "large": ("Overall movement is large and readable: the body changes its placement in the frame, "
                  "limbs swing through wide arcs, hair and clothing are displaced by the motion, "
                  "and the pose at the end is clearly different from the opening pose."),
    }
    light = _s("light")
    ending = _s("ending")
    sound = _s("soundscape")
    music = _s("music") or "N/A"

    cam_map = {
        "push_slow": "The camera pushes in with small amplitude at slow speed.",
        "pull_slow": "The camera pulls out with small amplitude at slow speed.",
        "static": "The camera holds a static shot.",
        "truck_right": "The camera trucks right with small amplitude at slow speed.",
        "pan_left": "The camera pans left with small amplitude at slow speed.",
        "handheld": "The camera holds a near-static frame with a slight handheld shake.",
    }
    camera = cam_map.get(_s("camera", "push_slow"), cam_map["push_slow"])

    beats: list[str] = []
    t0 = 0.0
    if mode == "fl2va":
        header = (f"How the reference pictures align with the target video — Picture 1 (from Shot 1) aligns "
                  f"with the 0.00-second mark of the target video; Picture 2 (from Shot 1) aligns with the "
                  f"{sec}-second mark of the target video.")
    elif mode == "l2va":
        header = (f"How the reference pictures align with the target video — <Picture 1> (from [Shot 1]) "
                  f"aligns with the {sec}-second mark of the target video.")
    else:
        header = ("For the target video, at 0.00 seconds into the target video, "
                  "<Picture 1> (from [Shot 1]) is fully referenced.")

    opening = f"[Shot 1] {medium}."
    if anchor:
        opening += f" The frame keeps the exact opening state of <Picture 1>: {anchor}"
        if not anchor.endswith("."):
            opening += "."
    if light:
        opening += f" {light}"
        if not light.endswith("."):
            opening += "."

    if action:
        start = 0.8
        end = max(start + 0.6, seconds - 1.0)
        if action2:
            mid = start + (end - start) / 2
            beats.append(f"From {start:.1f} to {mid:.1f} seconds {action}".replace("..", "."))
            beats.append(f"From {mid:.1f} to {end:.1f} seconds {action2}".replace("..", "."))
        else:
            beats.append(f"From {start:.1f} to {end:.1f} seconds {action}".replace("..", "."))
    if MOTION_HINT.get(motion):
        beats.append(MOTION_HINT[motion])
    if speech:
        # 台词按 H3 规范写：说话人 + (S1) + <d>[语言] 文本</d>，插在动作窗之后
        lang = "Chinese" if re.search(r"[\u3400-\u9fff]", speech) else "English"
        beats.append(f"While she moves, {speaker} (S1) says: <d>[{lang}] {speech}</d>")
    if ending:
        beats.append(f"Toward the end {ending}")
    if camera:
        beats.append(camera)

    desc = " ".join([opening] + [b if b.endswith(".") else b + "." for b in beats])
    parts = [header, "", "integrated_multimodal_description: " + desc]
    parts.append("")
    _sound = sound if sound else ""
    if speech:
        _sound = (_sound + "; " if _sound else "") + "her voice close and clear in the room"
    parts.append("overall_soundscape: " + (_sound or "N/A"))
    parts.append("")
    parts.append("non_diegetic_music: " + music)
    prompt = "\n".join(parts)
    try:
        frames = h3vid.length_for(seconds)
    except Exception:  # noqa: BLE001
        frames = max(5, round(seconds * 24))
    return {"prompt": prompt, "chars": len(prompt), "seconds": seconds, "frames": frames}


@app.post("/api/h3/director")
async def h3_director(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """按吃猪侠 H3 分镜导演技能 v1.3.6 看图写 H3 提示词，支持 auto(云端优先+本地兜底) / local(本地无审查9B) / gemini。"""
    check_token(request)
    cfg = load_config()
    g = cfg.get("gemini") or {}
    api_key = str(g.get("api_key") or "").strip()
    model = str(g.get("model") or "gemini-3.5-flash").strip()
    backend = str(payload.get("director_backend") or "auto").strip().lower()
    if backend not in ("auto", "gemini", "local", "local27b"):
        backend = "auto"
    if backend == "gemini" and (not g.get("enabled") or not api_key):
        raise HTTPException(400, "未配置 Gemini API Key（可切换为「本地无审查 9B」）")

    img_paths: list[Path] = []
    raw_imgs = payload.get("images")
    if isinstance(raw_imgs, list):
        for nm in raw_imgs[:6]:
            s = str(nm or "").strip()
            if s:
                cand = COMBO_INPUT / Path(s).name
                if cand.is_file() and cand not in img_paths:
                    img_paths.append(cand)
    name = str(payload.get("image") or "").strip()
    if name and not img_paths:
        cand = COMBO_INPUT / Path(name).name
        if cand.is_file():
            img_paths.append(cand)
    if not img_paths and payload.get("job_id"):
        try:
            _p, _it = _path_from_payload(payload)
            if _p and Path(_p).is_file():
                img_paths.append(Path(_p))
        except Exception:  # noqa: BLE001
            pass

    intent = str(payload.get("intent") or "").strip()
    if not img_paths and len(intent) < 2:
        raise HTTPException(400, "请先上传参考图或输入画面想法")

    def _prep_imgs(paths: list[Path], max_side: int) -> list[tuple[bytes, str]]:
        import io as _io
        out_list: list[tuple[bytes, str]] = []
        for p in paths:
            raw = p.read_bytes()
            try:
                with Image.open(_io.BytesIO(raw)) as im:
                    im = im.convert("RGB")
                    im.thumbnail((max_side, max_side))
                    buf = _io.BytesIO()
                    im.save(buf, format="JPEG", quality=88)
                    out_list.append((buf.getvalue(), "image/jpeg"))
            except Exception:  # noqa: BLE001
                out_list.append((raw, "image/png" if raw.startswith(b"\x89PNG") else "image/jpeg"))
        return out_list

    is_grid = bool(payload.get("is_grid", False))
    # 四宫格/多宫格给多模态模型更高分辨率（1280px），普通图 896px 兼顾清晰度与速度
    img_list = await asyncio.to_thread(_prep_imgs, img_paths, 1280 if is_grid else 896) if img_paths else []

    try:
        seconds = max(3.0, min(15.0, float(payload.get("seconds") or 5)))
    except (TypeError, ValueError):
        seconds = 5.0
    ratio = str(payload.get("ratio") or "9:16")
    motion = str(payload.get("motion") or "normal")
    shots = str(payload.get("shots") or "auto")
    dialogue_mode = str(payload.get("dialogue_mode") or "none")
    dialogue = str(payload.get("dialogue") or "")
    music = bool(payload.get("music", False))
    mode = str(payload.get("mode") or ("ref2va" if (len(img_list) > 1 or is_grid) else "i2va")).strip().lower()

    res: dict[str, Any] | None = None
    gemini_err = ""
    if backend in ("auto", "gemini") and g.get("enabled") and api_key:
        try:
            res = await asyncio.to_thread(
                k2engine.h3_director_prompt,
                api_key,
                images=img_list,
                model=model,
                intent=intent,
                seconds=seconds,
                ratio=ratio,
                motion=motion,
                shots=shots,
                dialogue_mode=dialogue_mode,
                dialogue=dialogue,
                music=music,
                mode=mode,
                is_grid=is_grid,
            )
        except Exception as exc:  # noqa: BLE001
            gemini_err = str(exc)

    need_local = (
        backend in ("local", "local27b")
        or (backend == "auto" and (res is None or res.get("refused") or not res.get("prompt")))
    )
    if need_local:
        vl_cfg_key = "local_vl_27b" if backend == "local27b" else "local_vl"
        vl_label = "本地无审查 27B-VL" if backend == "local27b" else "本地无审查 9B-VL"
        t_fb = time.time()
        sec_i = max(3, min(15, int(round(seconds))))
        shot_n, local_ask = k2engine.build_local_h3_user_prompt(
            sec_i=sec_i,
            ratio=ratio,
            mode=mode,
            shots=shots,
            motion=motion,
            dialogue_mode=dialogue_mode,
            dialogue=dialogue,
            music=music,
            is_grid=is_grid,
            img_count=len(img_list),
            intent=intent,
        )
        local_sys = k2engine.H3_DIRECTOR_SYS_9B
        if img_list:
            _vl_ok = False
            try:
                _vl_ok = await asyncio.to_thread(_start_local_vl, vl_cfg_key)
            except Exception:  # noqa: BLE001
                _vl_ok = False
            if _vl_ok:
                try:
                    import base64 as _b64
                    port = int((CFG.get(vl_cfg_key) or {}).get("port", 8091))
                    # 给本地 9B 视觉模型用 640px（多宫格 960px），省一半视觉 token 防止挤爆上下文
                    local_imgs = await asyncio.to_thread(_prep_imgs, img_paths, 960 if is_grid else 640)
                    u_parts: list[dict[str, Any]] = [{"type": "text", "text": local_ask}]
                    for raw_b, m_i in local_imgs[:4]:
                        u_parts.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:{m_i};base64,{_b64.b64encode(raw_b).decode('ascii')}"},
                        })
                    # Qwen3.8-27B 非思考模式官方推荐参数：temp=0.7, top_p=0.8, top_k=20, min_p=0.0, presence_penalty=1.5, repeat_penalty=1.0
                    body = {
                        "model": "local-vl",
                        "messages": [
                            {"role": "system", "content": local_sys},
                            {"role": "user", "content": u_parts},
                        ],
                        "temperature": 0.7 if backend == "local27b" else 0.55,
                        "top_p": 0.8 if backend == "local27b" else 0.9,
                        "top_k": 20,
                        "min_p": 0.0,
                        "presence_penalty": 1.5 if backend == "local27b" else 0.6,
                        "repeat_penalty": 1.0 if backend == "local27b" else 1.08,
                        "max_tokens": (3600 if backend == "local27b" else 2600),
                    }
                    r_vl = await asyncio.to_thread(
                        mjcore.http_post, f"http://127.0.0.1:{port}/v1/chat/completions", json=body,
                        timeout=(420 if backend == "local27b" else 300),
                    )
                    r_vl.raise_for_status()
                    txt = ((r_vl.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S).strip()
                    txt = re.sub(r"^```[^\n]*\n?|\n?```$", "", txt).strip()
                    # 结构兜底自检：若要求多分镜但 9B 偷懒少于 2 镜，自动补发一次纯文本快速拆镜
                    if txt and shot_n > 1 and len(re.findall(r"【镜头[一二三四五六\d]", txt)) < 2:
                        _, fix_plan = k2engine.h3_shot_plan(sec_i, shots)
                        fix_body = {
                            "model": "local-vl",
                            "messages": [
                                {"role": "system", "content": local_sys},
                                {"role": "user", "content": (
                                    f"下面这份 H3 分镜初稿把 {sec_i} 秒合并成了单镜头，请你保留原有角色、画风与六模块结构，"
                                    f"严格按以下要求拆分为 {shot_n} 个连续镜头并同步补齐【声音设计】逐镜拆解：\n{fix_plan}\n\n"
                                    f"【初稿】\n{txt}\n\n只输出修改后的完整六模块正文。\n/no_think"
                                )},
                            ],
                            "temperature": 0.5,
                            "top_p": 0.9,
                            "repeat_penalty": 1.08,
                            "max_tokens": 2600,
                        }
                        try:
                            r_fix = await asyncio.to_thread(
                                mjcore.http_post, f"http://127.0.0.1:{port}/v1/chat/completions", json=fix_body, timeout=180
                            )
                            if r_fix.status_code == 200:
                                txt2 = ((r_fix.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                                txt2 = re.sub(r"<think>.*?</think>", "", txt2, flags=re.S).strip()
                                txt2 = re.sub(r"^```[^\n]*\n?|\n?```$", "", txt2).strip()
                                if len(re.findall(r"【镜头[一二三四五六\d]", txt2)) >= 2:
                                    txt = txt2
                        except Exception:  # noqa: BLE001
                            pass
                    if txt:
                        # 自动补齐模块间换行，避免 9B 偶尔把各【模块】黏成一行
                        txt = re.sub(r"([^\n])(【(?:参考素材绑定|视觉风格|核心表现|镜头[一二三四五六\d]|连续性与物理约束|声音设计))", r"\1\n\n\2", txt)
                        txt = re.sub(r"([^\n])(禁止生成对白字幕)", r"\1\n\n\2", txt)
                        if "禁止生成对白字幕" not in txt:
                            txt += "\n\n禁止生成对白字幕、旁白字幕及说明性字幕。"
                        res = {
                            "prompt": txt,
                            "model": vl_label,
                            "skill": "chizhuxia-h3-dialogue-director v1.3.6",
                            "mode": mode,
                            "image_count": len(img_list),
                            "vision": True,
                            "took_ms": int((time.time() - t_fb) * 1000),
                        }
                except Exception as fb_exc:  # noqa: BLE001
                    gemini_err = f"{gemini_err}; 本地9B视觉失败: {fb_exc}".strip("; ")
                finally:
                    await asyncio.to_thread(_stop_local_vl)
            else:
                gemini_err = f"{gemini_err}; 本地9B视觉模型未启动".strip("; ")
        else:
            _ll_ok = False
            try:
                _ll_ok = await asyncio.to_thread(_start_local_llm)
            except Exception:  # noqa: BLE001
                _ll_ok = False
            if _ll_ok:
                try:
                    port = int((CFG.get("local_llm") or {}).get("port", 8090))
                    body = {
                        "model": "local",
                        "messages": [
                            {"role": "system", "content": local_sys},
                            {"role": "user", "content": local_ask},
                        ],
                        "temperature": 0.7,
                        "max_tokens": 1200,
                    }
                    r_ll = await asyncio.to_thread(
                        mjcore.http_post, f"http://127.0.0.1:{port}/v1/chat/completions", json=body, timeout=180
                    )
                    r_ll.raise_for_status()
                    txt = ((r_ll.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S).strip()
                    txt = re.sub(r"^```[^\n]*\n?|\n?```$", "", txt).strip()
                    if txt:
                        # 自动补齐模块间换行，避免 9B 偶尔把各【模块】黏成一行
                        txt = re.sub(r"([^\n])(【(?:参考素材绑定|视觉风格|核心表现|镜头[一二三四五六\d]|连续性与物理约束|声音设计))", r"\1\n\n\2", txt)
                        txt = re.sub(r"([^\n])(禁止生成对白字幕)", r"\1\n\n\2", txt)
                        if "禁止生成对白字幕" not in txt:
                            txt += "\n\n禁止生成对白字幕、旁白字幕及说明性字幕。"
                        res = {
                            "prompt": txt,
                            "model": "本地无审查 4B",
                            "skill": "chizhuxia-h3-dialogue-director v1.3.6",
                            "mode": mode,
                            "image_count": 0,
                            "vision": False,
                            "took_ms": int((time.time() - t_fb) * 1000),
                        }
                except Exception as fb_exc:  # noqa: BLE001
                    gemini_err = f"{gemini_err}; 本地4B失败: {fb_exc}".strip("; ")
                finally:
                    await asyncio.to_thread(_stop_local_llm)

    if res is None:
        raise HTTPException(502, f"H3 导演写词失败：{gemini_err or '未配置可用模型'}")
    res["seconds"] = seconds
    res["frames"] = h3vid.length_for(seconds)
    return res


_H3_DIR_TASKS: dict[str, dict[str, Any]] = {}


@app.post("/api/h3/director/start")
async def h3_director_start(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """异步启动 H3 导演写词（避免 27B 耗时 2–4 分钟导致手机端 HTTP 长连接被掐断）。"""
    check_token(request)
    tid = f"h3d_{uuid.uuid4().hex[:10]}"
    _H3_DIR_TASKS[tid] = {"id": tid, "status": "running", "created": time.time(), "result": None, "error": ""}

    async def _worker() -> None:
        try:
            r = await h3_director(request, payload)
            _H3_DIR_TASKS[tid]["status"] = "done"
            _H3_DIR_TASKS[tid]["result"] = r
        except HTTPException as he:
            _H3_DIR_TASKS[tid]["status"] = "error"
            _H3_DIR_TASKS[tid]["error"] = str(he.detail)
        except Exception as exc:  # noqa: BLE001
            _H3_DIR_TASKS[tid]["status"] = "error"
            _H3_DIR_TASKS[tid]["error"] = str(exc)

    asyncio.create_task(_worker())
    if len(_H3_DIR_TASKS) > 40:
        for old_k in list(_H3_DIR_TASKS.keys())[:-40]:
            _H3_DIR_TASKS.pop(old_k, None)
    return {"task_id": tid, "status": "running"}


@app.get("/api/h3/director/poll/{tid}")
async def h3_director_poll(request: Request, tid: str) -> dict[str, Any]:
    check_token(request)
    t = _H3_DIR_TASKS.get(tid)
    if not t:
        raise HTTPException(404, "导演任务不存在或已过期")
    return {
        "id": tid,
        "status": t["status"],
        "elapsed": round(time.time() - float(t.get("created") or time.time()), 1),
        "result": t.get("result"),
        "error": t.get("error") or "",
    }


@app.post("/api/h3/start")
async def h3_start(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """MiniMax-H3：首帧图 + 提示词 → 视频（支持极速 / T8 渐进 6+2 / 吃猪侠 15 步仿生渐进）。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    prompt = str(payload.get("prompt") or "").strip()
    if len(prompt) < 2:
        raise HTTPException(400, "提示词太短")
    src: Path | None = None
    name = str(payload.get("image") or "").strip()
    if name:
        cand = COMBO_INPUT / Path(name).name
        if cand.is_file():
            src = cand
    if src is None:
        path, _it = _path_from_payload(payload)
        if path and Path(path).is_file():
            sp = Path(path)
            dst = COMBO_INPUT / f"h3_{time.strftime('%m%d-%H%M%S')}_{sp.stem[:20]}{sp.suffix or '.png'}"
            COMBO_INPUT.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(sp.read_bytes())
            src = dst
    if src is None:
        raise HTTPException(404, "需要一张首帧图")
    ratio = str(payload.get("ratio") or "auto").strip().lower()
    dims = {"16:9": (1344, 768), "9:16": (768, 1344), "1:1": (1024, 1024), "3:4": (960, 1280)}
    if ratio in ("auto", "", "follow"):
        # 跟随首帧方向：竖图出竖屏，横图出横屏
        try:
            with Image.open(src) as _im:
                ratio = "9:16" if _im.height > _im.width else "16:9"
        except Exception:  # noqa: BLE001
            ratio = "16:9"
    width, height = dims.get(ratio, (1344, 768))
    # 允许直接指定像素（页面「画质」用），按 32 对齐
    try:
        _w = int(payload.get("width") or 0)
        _h = int(payload.get("height") or 0)
        if _w >= 512 and _h >= 512:
            width, height = _w // 32 * 32, _h // 32 * 32
    except (TypeError, ValueError):
        pass
    try:
        seconds = float(payload.get("seconds") or 5)
    except (TypeError, ValueError):
        seconds = 5
    seconds = max(2, min(20, seconds))
    engine = str(payload.get("engine") or "czx_twopass").strip().lower()
    if engine not in ("czx_twopass", "czx_single", "czx_bionic"):
        engine = "czx_bionic" if engine in ("bionic", "prog_czx") else ("czx_single" if engine in ("single", "fast") else "czx_twopass")
    ref_size = "max" if str(payload.get("ref_size") or "").strip().lower() == "max" else "match"
    try:
        _cinema = float(payload.get("cinema_lora", 0.0))
    except (TypeError, ValueError):
        _cinema = 0.0
    _cinema = max(0.0, min(1.5, _cinema))
    try:
        pid = await asyncio.to_thread(
            h3vid.start, src.name, prompt, width=width, height=height,
            seconds=seconds, ref_size=ref_size, engine=engine, cinema_lora=_cinema,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"提交失败：{exc}") from exc
    size_tag = "·max" if ref_size == "max" else ""
    if engine == "czx_bionic":
        _label = f"H3 吃猪侠天阶仿生 15步 (1图{size_tag})"
    elif engine == "czx_single":
        _label = f"H3 吃猪侠融合单采 10步 (1图{size_tag})"
    else:
        _label = f"H3 吃猪侠二采 8+8 (1图{size_tag})"
    _k2_register(pid, prompt, _label, src.name, album="H3 视频")
    asyncio.create_task(_h3_watch(pid))
    return {"pid": pid, "image": src.name, "engine": engine, "ref_size": ref_size,
            "width": width, "height": height,
            "seconds": seconds, "length": h3vid.length_for(seconds)}


@app.post("/api/h3/ref/start")
async def h3_ref_start(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """吃猪侠两套 H3 Hybrid 工作流入口：czx_twopass（二采 8+8 3D放大）/ czx_single（融合单采 10步）。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    prompt = str(payload.get("prompt") or "").strip()
    if len(prompt) < 2:
        raise HTTPException(400, "提示词太短")
    names: list[str] = []
    raw_imgs = payload.get("images")
    if isinstance(raw_imgs, list):
        for nm in raw_imgs[:6]:
            s = str(nm or "").strip()
            if s and (COMBO_INPUT / Path(s).name).is_file():
                fn = Path(s).name
                if fn not in names:
                    names.append(fn)
    if not names:
        for key in ("ref1", "ref2", "ref3", "ref4", "ref5", "ref6", "image"):
            nm = str(payload.get(key) or "").strip()
            if nm and (COMBO_INPUT / Path(nm).name).is_file():
                fn = Path(nm).name
                if fn not in names:
                    names.append(fn)
    if not names:
        raise HTTPException(404, "至少要上传一张参考图")
    ratio = str(payload.get("ratio") or "auto").strip().lower()
    dims = {"16:9": (1344, 768), "9:16": (768, 1344), "1:1": (1024, 1024), "3:4": (960, 1280)}
    if ratio in ("auto", "", "follow"):
        try:
            with Image.open(COMBO_INPUT / names[0]) as _im:
                ratio = "9:16" if _im.height > _im.width else "16:9"
        except Exception:  # noqa: BLE001
            ratio = "16:9"
    width, height = dims.get(ratio, (768, 1344))
    try:
        _w = int(payload.get("width") or 0)
        _h = int(payload.get("height") or 0)
        if _w >= 384 and _h >= 384:
            width = max(384, min(2048, _w // 32 * 32))
            height = max(384, min(2048, _h // 32 * 32))
    except (TypeError, ValueError):
        pass
    try:
        seconds = max(2.0, min(20.0, float(payload.get("seconds") or 5)))
    except (TypeError, ValueError):
        seconds = 5.0
    is_grid = bool(payload.get("is_grid", False))
    ref_size = "max" if (is_grid or str(payload.get("ref_size") or "").strip().lower() == "max") else "match"
    engine = str(payload.get("engine") or "czx_twopass").strip().lower()
    if engine not in ("czx_twopass", "czx_single", "czx_bionic"):
        engine = "czx_bionic" if engine in ("bionic", "prog_czx") else ("czx_single" if engine in ("single", "fast") else "czx_twopass")
    try:
        _cinema = float(payload.get("cinema_lora", 0.0))
    except (TypeError, ValueError):
        _cinema = 0.0
    _cinema = max(0.0, min(1.5, _cinema))
    try:
        pid = await asyncio.to_thread(
            h3vid.start_ref, names, prompt,
            width=width, height=height, seconds=seconds,
            ref_size=ref_size, engine=engine, cinema_lora=_cinema,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"提交失败：{exc}") from exc
    size_tag = "·max" if ref_size == "max" else ""
    if engine == "czx_bionic":
        _label = f"H3 吃猪侠天阶仿生 15步 ({len(names)}图{size_tag})"
    elif engine == "czx_single":
        _label = f"H3 吃猪侠融合单采 10步 ({len(names)}图{size_tag})"
    else:
        _label = f"H3 吃猪侠二采 8+8 ({len(names)}图{size_tag})"
    _k2_register(pid, prompt, _label, names[0], album="H3 视频")
    asyncio.create_task(_h3_watch(pid))
    return {"pid": pid, "refs": names, "engine": engine, "ref_size": ref_size,
            "width": width, "height": height,
            "seconds": seconds, "length": h3vid.length_for(seconds)}


@app.get("/api/h3/poll")
async def h3_poll(request: Request, pid: str = "") -> dict[str, Any]:
    check_token(request)
    if not pid:
        raise HTTPException(400, "缺 pid")
    st = await asyncio.to_thread(h3vid.status, pid)
    out: dict[str, Any] = {"status": st.get("status")}
    if st.get("error"):
        out["error"] = st["error"]
    if st.get("status") == "done":
        k = request.query_params.get("k") or ""
        out["videos"] = [
            {"url": "/api/h3/video?" + urllib.parse.urlencode(
                {"filename": v["filename"], "subfolder": v.get("subfolder", ""), "k": k})}
            for v in (st.get("videos") or [])
        ]
    if st.get("status") in ("done", "error"):
        _k2_finish(pid, {"status": st.get("status"), "error": st.get("error"),
                         "images": [{"filename": v["filename"], "subfolder": v.get("subfolder", ""),
                                     "type": "output", "kind": "video"} for v in (st.get("videos") or [])]})
    return out


@app.get("/api/h3/video")
async def h3_video(request: Request, filename: str = "", subfolder: str = "") -> Any:
    check_token(request)
    p = COMBO_OUTPUT / Path(subfolder or "").name / Path(filename).name if subfolder else COMBO_OUTPUT / Path(filename).name
    if not p.is_file():
        raise HTTPException(404, "没有这个视频")
    dl = str(request.query_params.get("dl") or "") in ("1", "true", "yes")
    return FileResponse(p, media_type="video/mp4",
                        filename=p.name if dl else None)


@app.get("/api/active-tasks")
async def active_tasks(request: Request) -> dict[str, Any]:
    """全站跨页实时任务状态：自动对账 K2/Krea2 任务 + 返回进行中与近 10 分钟已完成任务。"""
    check_token(request)
    now = time.time()

    def _job_href(j: dict[str, Any]) -> str:
        album = str(j.get("album") or j.get("model_label") or "")
        kind = str(j.get("kind") or "anima")
        if "角色图" in album:
            return "/charsheet"
        if "Krea2" in album:
            return "/anime"
        if "漫转真" in album:
            return "/k2"
        if "H3" in album or kind == "video":
            return "/h3"
        if "同人" in album:
            return "/same"
        if kind == "v6":
            return "/anima-v6"
        if kind == "upscale":
            return "/upscale"
        if kind == "vupscale":
            return "/video"
        if kind == "mj":
            return "/mj"
        return "/"

    def _comfy_queue() -> tuple[int, int, set[str]]:
        try:
            url = str(load_config().get("comfy") or "http://127.0.0.1:8188").rstrip("/") + "/queue"
            with urllib.request.urlopen(url, timeout=1.5) as r:
                q = json.loads(r.read())
            qr = q.get("queue_running") or []
            qp = q.get("queue_pending") or []
            active_pids = {str(x[1]) for x in (qr + qp) if isinstance(x, list) and len(x) > 1}
            return len(qr), len(qp), active_pids
        except Exception:
            return 0, 0, set()

    comfy_run, comfy_pend, live_pids = await asyncio.to_thread(_comfy_queue)

    # 自动对账：即使前端切走了页面，也把 ComfyUI 已跑完的 K2/Krea2 任务落盘
    k2_running = [
        JOBS[jid] for jid in reversed(JOB_ORDER[-120:])
        if jid in JOBS and JOBS[jid].get("status") in ("running", "queued") and JOBS[jid].get("k2_pid")
    ]
    for job in k2_running[:8]:
        pid = str(job.get("k2_pid") or "")
        if not pid or pid in live_pids:
            continue
        try:
            st = await asyncio.to_thread(k2core.status, pid)
            if st.get("status") in ("done", "error"):
                _k2_finish(pid, st)
            elif now - float(job.get("created") or now) > 900:
                job["status"] = "error"
                job["error"] = "任务已不在 ComfyUI 队列中"
                job["finished"] = now
                _save_jobs()
        except Exception:
            pass

    running: list[dict[str, Any]] = []
    recent_done: list[dict[str, Any]] = []
    for jid in reversed(JOB_ORDER[-120:]):
        j = JOBS.get(jid)
        if not j:
            continue
        st = str(j.get("status") or "")
        label = str(j.get("album") or j.get("model_label") or j.get("kind") or "任务")
        href = _job_href(j)
        if st in ("running", "queued"):
            started = float(j.get("started") or j.get("created") or now)
            if now - started > 3600:
                continue
            running.append({
                "id": jid,
                "label": label,
                "stage": str(j.get("stage") or ("排队中" if st == "queued" else "生成中")),
                "status": st,
                "done": int(j.get("done_images") or 0),
                "total": int(j.get("total_images") or j.get("count") or 1),
                "elapsed": max(0, int(now - started)),
                "href": href,
                "prompt": str(j.get("prompt") or "")[:60],
            })
        elif st in ("done", "error"):
            fin = float(j.get("finished") or j.get("created") or 0)
            if now - fin <= 600 and len(recent_done) < 8:
                imgs = j.get("images") or []
                thumb = ""
                if imgs:
                    im = imgs[0]
                    fn = im.get("filename") or ""
                    sf = im.get("subfolder") or ""
                    if fn:
                        thumb = f"/api/thumb?filename={urllib.parse.quote(fn)}&subfolder={urllib.parse.quote(sf)}&type={urllib.parse.quote(im.get('type') or 'output')}"
                recent_done.append({
                    "id": jid,
                    "label": label,
                    "status": st,
                    "count": len(imgs),
                    "error": str(j.get("error") or "")[:80],
                    "ago": max(0, int(now - fin)),
                    "href": href,
                    "thumb": thumb,
                    "prompt": str(j.get("prompt") or "")[:60],
                })

    return {
        "running": running[:12],
        "recent_done": recent_done,
        "comfy_running": comfy_run,
        "comfy_pending": comfy_pend,
    }


@app.get("/api/k2/poll")
async def k2_poll(request: Request, pid: str = "") -> dict[str, Any]:
    """查漫转真进度；完成时给可以直接显示的 URL。"""
    check_token(request)
    if not pid:
        raise HTTPException(400, "缺 pid")
    st = await asyncio.to_thread(k2core.status, pid)
    if st.get("status") in ("done", "error"):
        _k2_finish(pid, st)
    else:
        sp = STEP_PROGRESS.get(pid) or {}
        pv = PREVIEW.get(pid) or {}
        if sp:
            st["step"] = int(sp.get("value") or 0)
            st["max_steps"] = int(sp.get("max") or 0)
        if pv.get("jpeg"):
            st["has_preview"] = True
            st["preview_ts"] = float(pv.get("ts") or 0.0)
    out: dict[str, Any] = {"status": st.get("status")}
    if st.get("error"):
        out["error"] = st["error"]
    if st.get("status") == "done":
        out["images"] = [
            {"url": "/api/k2/img?" + urllib.parse.urlencode(
                {"filename": i["filename"], "subfolder": i.get("subfolder", ""),
                 "type": i.get("type", "output")})}
            for i in (st.get("images") or [])
        ]
    return out


@app.get("/api/k2/img")
async def k2_img(request: Request, filename: str = "", subfolder: str = "", type: str = "output") -> Any:
    """把 ComfyUI 的输出图转给手机（带口令校验）。"""
    check_token(request)
    base = COMBO_OUTPUT if type == "output" else COMBO_INPUT
    p = base / Path(subfolder or "").name / Path(filename).name if subfolder else base / Path(filename).name
    if not p.is_file():
        raise HTTPException(404, "没有这张图")
    return FileResponse(p, media_type="image/png")


@app.post("/api/video/upload")
async def upload_video(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    """手机/浏览器导入视频：落到 ComfyUI 的 input 目录，LoadVideo 才认。"""
    check_token(request)
    raw = str(file.filename or "video.mp4")
    base = Path(raw).name.strip() or "video.mp4"
    if not base.lower().endswith(VIDEO_EXTS):
        raise HTTPException(400, "只收 mp4 / mov / webm / mkv 这些格式")
    base = re.sub(r'[\\/:*?"<>|]+', "_", base)
    dest = COMBO_INPUT / base
    if dest.exists():
        stem, ext = Path(base).stem, Path(base).suffix
        dest = COMBO_INPUT / f"{stem}_{time.strftime('%m%d-%H%M%S')}{ext}"
    COMBO_INPUT.mkdir(parents=True, exist_ok=True)
    limit = VIDEO_MAX_MB * 1024 * 1024
    try:
        _cl = int(request.headers.get("content-length") or 0)
    except (TypeError, ValueError):
        _cl = 0
    if _cl and _cl > limit + (2 * 1024 * 1024):
        raise HTTPException(413, f"视频太大（上限 {VIDEO_MAX_MB} MB）")
    written = 0
    try:
        with dest.open("wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > limit:
                    raise HTTPException(413, f"视频太大（上限 {VIDEO_MAX_MB} MB）")
                f.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        dest.unlink(missing_ok=True)
        raise HTTPException(500, f"存盘失败：{exc}") from exc
    if written == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, "传上来是空文件")
    # 不在这里跑 ffprobe：50MB 视频 + 阻塞子进程会让客户端「到 100% 后一直等」
    st = dest.stat()
    entry = {"name": dest.name, "size": st.st_size, "mtime": st.st_mtime}
    # 顺手把元数据丢到线程里预热，列表点进来时通常已经有值
    async def _warm():
        try:
            meta = await asyncio.to_thread(mjcore.probe_video, dest)
            if meta:
                _VIDEO_META_CACHE[(dest.name, st.st_mtime, st.st_size)] = meta
        except Exception:  # noqa: BLE001
            pass
    try:
        asyncio.create_task(_warm())
    except Exception:  # noqa: BLE001
        pass
    return entry


@app.post("/api/video/upscale")
async def make_video_upscale(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """排一个高清视频放大任务（ReCaVSR / SeedVR2）。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    name = str(payload.get("video") or "").strip()
    path = _video_file(name)
    if not path:
        raise HTTPException(404, "找不到这个视频（input / output.video / output.vupscale）")
    # LoadVideo 只认 ComfyUI 的 input 目录：源片在 output 里就先拷一份过去
    if path.parent != COMBO_INPUT:
        dest = COMBO_INPUT / path.name
        if not dest.is_file() or dest.stat().st_size != path.stat().st_size:
            COMBO_INPUT.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(shutil.copyfile, path, dest)
        name = dest.name
        path = dest
    engine = str(payload.get("engine") or "recavsr").strip().lower()
    if engine not in mjcore.VIDEO_ENGINES:
        raise HTTPException(400, f"不认识的引擎 {engine}")
    meta = mjcore.probe_video(path)
    try:
        factor = float(payload.get("factor") or (4.0 if engine == "recavsr" else 0))
    except (TypeError, ValueError):
        factor = 4.0
    try:
        resolution = int(payload.get("resolution") or 1080)
    except (TypeError, ValueError):
        resolution = 1080
    if engine == "recavsr":
        factor = max(1.0, min(4.0, factor or 4.0))
    else:
        resolution = max(480, min(2160, resolution))
    color_fix = str(payload.get("color_fix") or "none")
    kv = payload.get("kv_offload")
    kv = True if kv is None else bool(kv)
    try:
        frame_gen = int(payload.get("frame_gen") or 1)
    except (TypeError, ValueError):
        frame_gen = 1
    if engine != "rtx" or frame_gen < 2 or frame_gen > 4:
        frame_gen = 1

    await asyncio.to_thread(_stop_local_llm)
    await asyncio.to_thread(_stop_vision)

    jid = uuid.uuid4().hex[:10]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    label = mjcore.VIDEO_ENGINES[engine]["label"]
    label = label.replace(" 4×", "").strip()   # 引擎名自带 4×，实际倍数看 tail
    tail = f"{factor:g}×" if engine in ("recavsr", "rtx") else f"{resolution}p"
    if frame_gen > 1:
        tail += f" + 补帧{frame_gen}×"
    job = {
        "id": jid, "kind": "vupscale", "created": time.time(),
        "prompt": f"高清视频 · {label} · {tail}", "count": 1, "total_images": 1,
        "ratio": "", "prefix": f"vupscale/{stamp}_{jid}",
        "status": "queued", "stage": "排队中", "queue_position": WORK_QUEUE.qsize() + 1,
        "done_images": 0, "images": [], "prompts": [], "error": None,
        "model_label": label, "look_label": "",
        "video": name, "engine": engine, "factor": factor, "resolution": resolution,
        "fps": float(meta.get("fps") or payload.get("fps") or 24.0),
        "kv_offload": kv, "color_fix": color_fix, "source_meta": meta,
        "frame_gen": frame_gen,
    }
    async with JOBS_LOCK:
        _remember(job)
    await WORK_QUEUE.put(jid)
    return job_public(job)


def _job_media_item(job_id: str, index: int, kind: str = "video") -> tuple[dict[str, Any], Path] | None:
    job = JOBS.get(job_id)
    if not job:
        return None
    def _is_media(im: dict[str, Any]) -> bool:
        if kind == "any" or im.get("kind") == kind:
            return True
        if kind == "video":
            return str(im.get("filename") or "").lower().endswith((".mp4", ".webm", ".mov", ".mkv", ".m4v"))
        return False

    item = next((im for im in (job.get("images") or [])
                 if int(im.get("index") or 0) == index and _is_media(im)), None)
    if not item:
        return None
    p = _image_path(item)
    return (item, p) if p else None


_VIDEO_MIME = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
               ".webm": "video/webm", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo"}


@app.get("/api/job/{job_id}/video/{index}")
async def job_video(request: Request, job_id: str, index: int) -> Any:
    """结果视频：filename=1 强制下载，否则内联播放（FileResponse 自带 Range，能拖进度条）。"""
    check_token(request)
    got = _job_media_item(job_id, index)
    if not got:
        raise HTTPException(404, "这个视频不存在")
    item, path = got
    from fastapi.responses import FileResponse

    dl = str(request.query_params.get("filename") or "") in ("1", "true", "yes") or \
        str(request.query_params.get("dl") or "") in ("1", "true", "yes")
    return FileResponse(path, media_type=_VIDEO_MIME.get(path.suffix.lower(), "video/mp4"),
                        filename=item["filename"] if dl else None)


@app.get("/api/job/{job_id}/poster/{index}")
async def job_poster(request: Request, job_id: str, index: int) -> Any:
    """结果视频的封面帧（ffmpeg 抽的第一帧，缓存在 THUMBS）。"""
    check_token(request)
    cache = THUMBS / f"{job_id}_{index}.jpg"
    if not cache.is_file():
        got = _job_media_item(job_id, index)
        if not got:
            raise HTTPException(404, "这个视频不存在")
        _, path = got
        cache.parent.mkdir(parents=True, exist_ok=True)
        ok = await asyncio.to_thread(mjcore.poster_from_video, path, cache)
        if not ok:
            raise HTTPException(404, "抽帧失败")
    from fastapi.responses import FileResponse

    return FileResponse(cache, media_type="image/jpeg")


def _purge_job_cache(jid: str) -> None:
    """删图后必须清掉这个任务的缩略图/大图缓存：缓存按 {job}_{index}_{width} 命名，
    删掉一张后剩余图会重新编号，缓存不清就会把被删的图顶到新序号上（表现为删不掉）。"""
    for folder in (THUMBS, VIEWS):
        try:
            for p in folder.glob(f"{jid}_*"):
                try:
                    p.unlink()
                except OSError:
                    pass
        except OSError:
            pass


def _delete_items(items: list[Any]) -> dict[str, Any]:
    """按 (job_id, index) 删文件、清缓存、从任务里摘掉，索引重排。"""
    print(f"[delete] 收到 {len(items)} 项: {items}", flush=True)
    deleted = 0
    failed = 0
    touched: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        jid = str(it.get("job_id") or "")
        try:
            idx = int(it.get("index") or 0)
        except (TypeError, ValueError):
            continue
        job = JOBS.get(jid)
        if not job:
            print(f"[delete] 找不到任务 {jid}", flush=True)
            continue
        imgs = job.get("images") or []
        hit = next((im for im in imgs if int(im.get("index") or 0) == idx), None)
        if not hit:
            have = [im.get("index") for im in imgs]
            print(f"[delete] {jid} 没有 index={idx}（现有 {have}）", flush=True)
            continue
        path = _image_path(hit)
        print(f"[delete] jid={jid} idx={idx} 现有={len(imgs)} path={path} exists={bool(path and path.is_file())}",
              flush=True)
        if path is None:
            # 找不到文件就别假装删了：留着条目，让用户知道这张还在
            failed += 1
            print(f"[delete] {jid} idx={idx} 找不到文件，跳过", flush=True)
            continue
        if path is not None:
            ok = False
            last = None
            for attempt in range(3):
                try:
                    try:
                        os.chmod(path, 0o666)
                    except OSError:
                        pass
                    path.unlink()
                    ok = True
                    break
                except OSError as e:  # 句柄没释放完，等一下再试
                    last = e
                    gc.collect()
                    time.sleep(0.25 * (attempt + 1))
            if not ok:
                failed += 1
                print(f"[delete] 删不掉 {path}: {last}", flush=True)
                continue
        # 二采（final）删掉时，把对应隐藏的一采草稿一并删掉（支持 _rN_ 轮次配对、单轮 draft 配对及磁盘 _pass2/_pass1 配对）
        try:
            _fn_hit = str(hit.get("filename") or "")
            if hit.get("role") != "draft":
                _m = re.search(r"_r(\d+)_", _fn_hit)
                if _m:
                    _rnd = _m.group(1)
                    _drops = [im for im in (job.get("images") or [])
                              if im.get("role") == "draft"
                              and re.search(rf"_r{_rnd}_", str(im.get("filename") or ""))]
                else:
                    _drops = [im for im in (job.get("images") or []) if im.get("role") == "draft"]
                for _d in _drops:
                    _dp = _image_path(_d)
                    if _dp and _dp.is_file():
                        try:
                            os.chmod(_dp, 0o666)
                        except OSError:
                            pass
                        try:
                            _dp.unlink()
                            print(f"[delete] 顺带删掉一采草稿 {_dp.name}", flush=True)
                        except OSError as _e:  # noqa: BLE001
                            print(f"[delete] 草稿删不掉 {_dp}: {_e}", flush=True)
                    job["images"] = [x for x in (job.get("images") or []) if x is not _d]
                # 磁盘历史条目的 _pass2 -> _pass1 兜底联动删除
                if "_pass2" in _fn_hit.lower() and path is not None:
                    _sib = path.parent / re.sub(r"_pass2", "_pass1", path.name, flags=re.I)
                    if _sib.is_file():
                        try:
                            _sib.unlink()
                            print(f"[delete] 顺带删掉磁盘一采 {_sib.name}", flush=True)
                        except OSError:
                            pass
        except Exception as _e:  # noqa: BLE001
            print(f"[delete] 草稿级联出错: {_e}", flush=True)
        job["images"] = [im for im in (job.get("images") or []) if im is not hit]
        # 同一文件可能被别的任务（磁盘历史）也引用着，一并清掉
        try:
            _fn = hit.get("filename")
            _sub = hit.get("subfolder") or ""
            if _fn:
                for _other_id, _other in list(JOBS.items()):
                    if _other_id == jid:
                        continue
                    _oimgs = _other.get("images") or []
                    _keep = [x for x in _oimgs
                             if not ((x.get("filename") == _fn) and ((x.get("subfolder") or "") == _sub))]
                    if len(_keep) != len(_oimgs):
                        _other["images"] = _keep
                        _other["done_images"] = len(_keep)
                        touched.add(_other_id)
                        print(f"[delete] 顺带清掉 {_other_id} 里重复的 {_fn}", flush=True)
        except Exception as _e:  # noqa: BLE001
            print(f"[delete] 清理重复条目出错: {_e}", flush=True)
        for key in ("prompts", "tags", "seeds"):
            if job.get(key):
                job[key] = [e for e in job[key] if int(e.get("index") or 0) != idx]
        deleted += 1
        touched.add(jid)

    for jid in touched:
        job = JOBS.get(jid)
        if not job:
            continue
        imgs = sorted(job.get("images") or [], key=lambda x: int(x.get("index") or 0))
        for n, im in enumerate(imgs, 1):
            im["index"] = n
        for key in ("prompts", "tags", "seeds"):
            rows = sorted(job.get(key) or [], key=lambda x: int(x.get("index") or 0))
            for n, r in enumerate(rows, 1):
                r["index"] = n
            job[key] = rows
        job["done_images"] = len(imgs)
        # 索引变了，旧缩略图/大图缓存会对不上，整组清掉按需重建
        _purge_job_cache(jid)
        if not imgs:
            JOBS.pop(jid, None)
            if jid in JOB_ORDER:
                JOB_ORDER.remove(jid)

    _save_jobs()
    print(f"[delete] 完成 deleted={deleted} failed={failed} 影响任务={len(touched)}", flush=True)
    return {"ok": True, "deleted": deleted, "failed": failed, "jobs": len(touched)}


@app.post("/api/gallery/delete")
async def gallery_delete(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """删图：按 (job_id, index) 删文件、清缓存、从任务里摘掉，索引重排。"""
    check_token(request)
    items = payload.get("items") or []
    if not isinstance(items, list):
        raise HTTPException(400, "items 要是数组")
    return _delete_items(items)


@app.get("/api/krea2/random-cli")
async def krea2_random_cli(request: Request) -> dict[str, Any]:
    """走本机 Gemini CLI（会员 OAuth 额度）生成提示词。"""
    check_token(request)
    theme = (request.query_params.get("theme") or "").strip()
    ok, why = k2engine.cli_available()
    if not ok:
        raise HTTPException(400, why)
    try:
        r = await asyncio.to_thread(k2engine.generate_cli, theme)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"CLI 生成失败：{exc}") from None
    if r.get("refused"):
        return {"prompts": [], "refused": True, "message": r.get("message", ""),
                "engine": "gemini-cli", "model": "gemini-cli"}
    return {"prompts": [r["prompt"]], "refused": False, "message": "",
            "engine": "gemini-cli", "model": "gemini-cli"}


@app.get("/api/krea2/random-ai")
async def krea2_random_ai(request: Request) -> dict[str, Any]:
    """用 Gemini + K2 提示词引擎（data/k2_system_prompt.txt 为规则）生成提示词。"""
    check_token(request)
    cfg = load_config()
    g = (cfg.get("gemini") or {})
    key = str(g.get("api_key") or "").strip()
    if not g.get("enabled") or not key:
        raise HTTPException(400, "没配 Gemini key（config.json → gemini.api_key）")
    theme = (request.query_params.get("theme") or "").strip()
    mood = (request.query_params.get("mood") or "").strip()
    try:
        n = max(1, min(4, int(request.query_params.get("n") or 1)))
    except ValueError:
        n = 1
    model = str(g.get("model") or "gemini-3.5-flash")
    temp = float(g.get("temperature") or 0.85)
    try:
        out = await asyncio.to_thread(k2engine.generate_batch, key, n, model=model,
                                      theme=theme, mood=mood, temperature=temp)
    except Exception as exc:  # noqa: BLE001
        # Gemini 全线限流/超时时，服务端直接用本地 2498 词库兜底，避免前端抽卡报错
        if mjlib is not None:
            try:
                lib = await asyncio.to_thread(mjlib.load_lib)
                fb_prompts = [await asyncio.to_thread(mjlib.compose, lib, False, theme, None) for _ in range(n)]
                fb_prompts = [p for p in fb_prompts if p]
                if fb_prompts:
                    return {"prompts": fb_prompts, "refused": False, "message": f"Gemini 暂忙，已自动切换本地词库（{exc}）",
                            "engine": "local-wildcard-fallback", "model": "本地词库兜底", "fallback": True}
            except Exception:
                pass
        raise HTTPException(502, f"Gemini 生成失败：{exc}") from None
    items = out.get("prompts", [])
    prompts = [p["prompt"] for p in items if p.get("prompt")]
    refused = [p for p in items if p.get("refused")]
    actual_model = (items[0].get("model") if items else "") or model
    return {"prompts": prompts,
            "refused": bool(refused),
            "message": (refused[0].get("message") if refused else ""),
            "engine": "krea2-anime-prompt-engine (live SKILL)", "model": actual_model}


@app.get("/api/mj/random")
async def mj_random(request: Request) -> dict[str, Any]:
    check_token(request)
    if mjlib is None:
        raise HTTPException(500, "词库模块没加载")
    theme = (request.query_params.get("theme") or "").strip()
    adult = (request.query_params.get("adult") or "") in ("1", "true", "yes")
    try:
        seed = int(request.query_params.get("seed") or 0) or None
    except ValueError:
        seed = None
    lib = await asyncio.to_thread(mjlib.load_lib)
    text = await asyncio.to_thread(mjlib.compose, lib, adult, theme, seed)
    return {"prompt": text, "seed": seed}


# /gallery、/api/live/preview、/api/live/progress 由独立模块 studio_routes.py 挂载
import studio_routes as _studio_routes

app.include_router(
    _studio_routes.build_studio_router(
        check_token=check_token,
        html_page=_html_page,
        static_dir=STATIC,
        preview_store=PREVIEW,
        step_progress=STEP_PROGRESS,
        current_pid=CURRENT_PID,
        jobs=JOBS,
        image_path_fn=_image_path,
        load_config=load_config,
        k2engine=k2engine,
    )
)

# /moss-final 与 /api/moss-final/* 由完全独立的 moss_final_core.py 挂载
import moss_final_core as _moss_final_core


def _sync_moss_final_job_to_gallery(job: dict[str, Any]) -> None:
    """将 /moss-final 完成的成图同步到全站画廊 JOBS（album='MOSS 收官流'），幂等防重。"""
    jid = str(job.get("id") or "")
    imgs = job.get("images") or []
    if not jid or not imgs:
        return
    if jid in JOBS and (JOBS[jid].get("images") or []):
        return
    created = float(job.get("created") or time.time())
    finished = float(job.get("finished") or time.time())
    entry = {
        "id": jid,
        "kind": "mj",
        "album": "MOSS 收官流",
        "created": created,
        "started": created,
        "finished": finished,
        "prompt": str(job.get("prompt") or ""),
        "prompt_full": str(job.get("prompt") or ""),
        "count": len(imgs),
        "rounds": 1,
        "total_images": len(imgs),
        "done_images": len(imgs),
        "status": "done",
        "stage": "完成",
        "model_label": str(job.get("label") or "MOSS 收官流"),
        "prompt_id": str(job.get("pid") or ""),
        "images": [
            {
                "index": idx,
                "role": im.get("role") or "final",
                "filename": im["filename"],
                "subfolder": im.get("subfolder", ""),
                "type": im.get("type", "output"),
            }
            for idx, im in enumerate(imgs, 1)
        ],
    }
    _remember(entry)
    _save_jobs()


app.include_router(
    _moss_final_core.build_moss_final_router(
        check_token=check_token,
        html_page=_html_page,
        comfy_online=comfy_online,
        static_dir=STATIC,
        combo_input=COMBO_INPUT,
        combo_output=COMBO_OUTPUT,
        data_dir=STATIC.parent / "data",
        gallery_sync=_sync_moss_final_job_to_gallery,
    )
)

# /qwen21 与 /api/qwen21/* 由独立模块 qwen21_core.py 挂载
import qwen21_core as _qwen21_core


def _sync_qwen21_job_to_gallery(job: dict[str, Any]) -> None:
    jid = str(job.get("id") or "")
    imgs = job.get("images") or []
    if not jid or not imgs:
        return
    if jid in JOBS and (JOBS[jid].get("images") or []):
        return
    created = float(job.get("created") or time.time())
    finished = float(job.get("finished") or time.time())
    entry = {
        "id": jid, "kind": "mj", "album": "Qwen2.1 9步",
        "created": created, "started": created, "finished": finished,
        "prompt": str(job.get("prompt") or ""), "prompt_full": str(job.get("prompt") or ""),
        "count": len(imgs), "rounds": 1, "total_images": len(imgs), "done_images": len(imgs),
        "status": "done", "stage": "完成", "model_label": str(job.get("label") or "Qwen2.1 9步"),
        "prompt_id": str(job.get("pid") or ""),
        "images": [
            {"index": idx, "role": "final", "filename": im["filename"],
             "subfolder": im.get("subfolder", ""), "type": im.get("type", "output")}
            for idx, im in enumerate(imgs, 1)
        ],
    }
    _remember(entry)
    _save_jobs()


app.include_router(
    _qwen21_core.build_qwen21_router(
        check_token=check_token,
        html_page=_html_page,
        comfy_online=comfy_online,
        static_dir=STATIC,
        combo_input=COMBO_INPUT,
        combo_output=COMBO_OUTPUT,
        data_dir=STATIC.parent / "data",
        gallery_sync=_sync_qwen21_job_to_gallery,
    )
)


@app.get("/h3")
async def h3_page(request: Request) -> Response:
    """MiniMax-H3 视频：首帧 → 视频。"""
    return _html_page(request, STATIC / "h3.html")


@app.post("/api/charsheet/start")
async def charsheet_start(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """任意风格人物图 → 16:9 角色设定图（左大特写 + 右正/3/4侧/背三视图），支持 H3 Image / Qwen-Edit 四路 / 双方案对比。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    src: Path | None = None
    name = str(payload.get("image") or "").strip()
    if name:
        cand = COMBO_INPUT / Path(name).name
        if cand.is_file():
            src = cand
    if src is None and payload.get("job_id"):
        path, _it = _path_from_payload(payload)
        if path and Path(path).is_file():
            sp = Path(path)
            dst = COMBO_INPUT / f"cs_{time.strftime('%m%d-%H%M%S')}_{sp.stem[:20]}{sp.suffix or '.png'}"
            COMBO_INPUT.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(sp.read_bytes())
            src = dst
    if src is None:
        raise HTTPException(404, "请先上传或从画廊送入一张人物图")

    engine = str(payload.get("engine") or "h3_image").strip().lower()
    if engine not in ("h3_image", "qwen_4way", "qwen21", "both"):
        engine = "h3_image"
    gray_face = bool(payload.get("gray_face", True))
    bg_mode = str(payload.get("bg_mode") or "auto").strip().lower()
    if bg_mode not in ("auto", "purple", "gray", "white"):
        bg_mode = "auto"
    extra = str(payload.get("extra") or "").strip()
    try:
        width = max(1024, min(2560, int(payload.get("width") or 2048) // 32 * 32))
        height = max(576, min(1536, int(payload.get("height") or 1152) // 32 * 32))
    except (TypeError, ValueError):
        width, height = 2048, 1152

    engines = ["h3_image", "qwen_4way"] if engine == "both" else [engine]
    tasks: list[dict[str, Any]] = []
    face_tag = "·涂灰脸" if gray_face else ""
    for eng in engines:
        try:
            pid = await asyncio.to_thread(
                cscore.start, src.name,
                engine=eng, gray_face=gray_face, bg_mode=bg_mode,
                extra=extra, width=width, height=height,
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"提交失败（{eng}）：{exc}") from exc
        if eng == "qwen_4way":
            label = f"角色图 · Qwen四路拼卡{face_tag}"
            desc = f"Qwen-Edit 2511 四路拼卡（{bg_mode}{face_tag}）" + (f" · {extra}" if extra else "")
        elif eng == "qwen21":
            label = f"角色图 · Qwen2.1 9步{face_tag}"
            desc = f"Qwen2.1-Turbo 9步直出（1536×864·{bg_mode}{face_tag}）" + (f" · {extra}" if extra else "")
        else:
            label = f"角色图 · H3 Image直出{face_tag}"
            desc = f"MiniMax H3 Image 一步直出（{width}×{height}·{bg_mode}{face_tag}）" + (f" · {extra}" if extra else "")
        _k2_register(pid, desc, label, src.name, album="角色图")
        asyncio.create_task(_k2_watch(pid))
        tasks.append({"pid": pid, "engine": eng, "label": label})
    return {"tasks": tasks, "pids": [t["pid"] for t in tasks], "image": src.name, "gray_face": gray_face}


@app.get("/charsheet")
async def charsheet_page(request: Request) -> Response:
    """角色设定图（左大特写 + 右三视图，保留原图画风）。"""
    return _html_page(request, STATIC / "charsheet.html")


@app.get("/anime")
async def anime_page(request: Request) -> Response:
    """Krea2 动漫（本地词库抽签 + Krea2 出图）。"""
    return _html_page(request, STATIC / "anime.html")


@app.get("/same")
async def same_page(request: Request) -> Response:
    """同人四组（参考图 · Qwen Edit）。"""
    return _html_page(request, STATIC / "same.html")


@app.get("/k2")
async def k2_page(request: Request) -> Response:
    """漫转真（Krea2 Anything2Real V3）。"""
    return _html_page(request, STATIC / "k2.html")


@app.get("/mj")
async def mj_page(request: Request) -> Response:
    return _html_page(request, STATIC / "mj.html")


@app.get("/moss")
async def moss_page(request: Request) -> Response:
    """MOSS 一采：单独一条工作流，只跑一采不进二采。"""
    return _html_page(request, STATIC / "moss.html")


@app.get("/mega")
async def mega_page(request: Request) -> Response:
    """巨构巨物：一采同手机同源（不挂真人增强），二采用 Yogi 12 步。"""
    return _html_page(request, STATIC / "mega.html")


@app.get("/upscale")
async def upscale_page(request: Request) -> Response:
    return _html_page(request, STATIC / "upscale.html")


@app.get("/video")
async def video_page(request: Request) -> Response:
    return _html_page(request, STATIC / "video.html")


@app.get("/api/video/jobs")
async def list_video_jobs(request: Request, limit: int = 60) -> dict[str, Any]:
    check_token(request)
    n = max(1, min(2000, limit))
    items = [job_public(JOBS[j]) for j in reversed(JOB_ORDER[-2000:])
             if j in JOBS and (JOBS[j].get("kind") == "vupscale")]
    return {"jobs": items[:n], "total": len(items), "engines": mjcore.VIDEO_ENGINES}


@app.get("/api/job/{job_id}")
async def get_job(request: Request, job_id: str) -> dict[str, Any]:
    check_token(request)
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "没有这个任务")
    return job_public(job)


@app.post("/api/job/{job_id}/cancel")
async def cancel_job(request: Request, job_id: str) -> dict[str, Any]:
    check_token(request)
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "没有这个任务")
    if job.get("status") in ("done", "error"):
        return {"ok": True, "already": True}
    pid = job.get("prompt_id")
    if pid:
        try:
            await asyncio.to_thread(mjcore.http_post, CFG["comfy"] + "/queue",
                                    json={"delete": [pid]}, timeout=10)
            await asyncio.to_thread(mjcore.http_post, CFG["comfy"] + "/interrupt", timeout=10)
        except Exception:  # noqa: BLE001
            pass
    # 独立标记：执行循环中途会把 status 写回 queued/running，不能只靠 status 判断取消
    job["cancel_requested"] = True
    job.update(status="error", stage="已取消", error="手动取消", finished=time.time())
    await touch(job, force=True)
    return {"ok": True}


@app.get("/api/jobs")
async def list_jobs(request: Request, limit: int = 24, kind: str = "") -> dict[str, Any]:
    check_token(request)
    n = max(1, min(2000, limit))
    items = [job_public(JOBS[j]) for j in reversed(JOB_ORDER[-2000:]) if j in JOBS]
    if kind:
        items = [x for x in items if (x.get("kind") or "anima") == kind]
    else:
        # 高清视频任务不进普通画廊/放大页：那里按图片处理，塞进去会点开一个 <img src=mp4>
        items = [x for x in items if x.get("kind") != "vupscale"]
    return {"jobs": items[:n], "total": len(items)}


def _open_image(item: dict[str, Any]) -> Image.Image:
    """读图：本地有就用本地，没有就问 ComfyUI 拿。

    注意：本地文件先读进内存再开，别让 PIL 一直占着句柄，否则删图时会 PermissionError。
    """
    p = _image_path(item)
    if p:
        import io as _io3
        return Image.open(_io3.BytesIO(Path(p).read_bytes()))
    r = mjcore.http_get(_view_url(CFG["comfy"], item), timeout=60)
    r.raise_for_status()
    return Image.open(__import__("io").BytesIO(r.content))


def _clip_size(img: Image.Image, max_edge: int) -> Image.Image:
    """按最长边缩，绝不放大。"""
    w, h = img.size
    edge = max(w, h)
    if edge <= max_edge:
        return img
    scale = max_edge / edge
    return img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)


def _make_thumb(item: dict[str, Any], path: Path) -> bytes:
    try:
        img = _open_image(item).convert("RGB")
    except Exception:  # noqa: BLE001  视频/坏文件不该把缩略图接口打成 500
        raise HTTPException(404, "这张没有缩略图")
    img.thumbnail((560, 820))
    buf = __import__("io").BytesIO()
    img.save(buf, "JPEG", quality=84, optimize=True)
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def _make_view(item: dict[str, Any], path: Path, max_edge: int, fmt: str = "jpeg") -> bytes:
    img = _open_image(item).convert("RGB")
    img = _clip_size(img, max_edge)
    buf = __import__("io").BytesIO()
    if fmt == "webp":
        img.save(buf, "WEBP", quality=90, method=4)
    else:
        img.save(buf, "JPEG", quality=VIEW_QUALITY, optimize=True, progressive=True)
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def _prewarm(job: dict[str, Any]) -> None:
    """任务一完成就把缩略图和看图图先做好，手机上点开就是秒开。"""
    for im in job.get("images", []):
        key = f"{job['id']}_{im['index']}"
        try:
            t = THUMBS / f"{key}.jpg"
            if not t.is_file():
                _make_thumb(im, t)
            for fmt, ext in (("webp", "webp"), ("jpeg", "jpg")):
                v = VIEWS / f"{key}_{VIEW_MAX}.{ext}"
                if not v.is_file():
                    _make_view(im, v, VIEW_MAX, fmt)
        except Exception:  # noqa: BLE001
            pass


@app.get("/api/job/{job_id}/size")
async def job_size(request: Request, job_id: str, index: int = 1) -> dict[str, Any]:
    """给重绘面板用：取这张图的像素尺寸。"""
    check_token(request)
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404)
    im = next((x for x in job.get("images", []) if x.get("index") == index), None)
    if not im:
        raise HTTPException(404)
    p = _image_path(im)
    if not p:
        raise HTTPException(404)
    import io as _io
    from PIL import Image as _Img
    with _Img.open(_io.BytesIO(Path(p).read_bytes())) as img:
        return {"w": img.size[0], "h": img.size[1]}


@app.get("/api/job/{job_id}/preview")
async def job_preview(request: Request, job_id: str) -> Response:
    """实时采样预览（ComfyUI 推来的中间帧），没有就返回 204。"""
    check_token(request)
    item = PREVIEW.get(job_id)
    if not item or not item.get("jpeg"):
        return Response(status_code=204)
    return Response(item["jpeg"], media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/job/{job_id}/img/{index}")
async def job_image(request: Request, job_id: str, index: int, dl: int = 0) -> Response:
    """原图（PNG），给「保存到相册」用；dl=1 时加 Content-Disposition，
    安卓 WebView 只有收到 attachment 才会触发 DownloadListener。"""
    check_token(request)
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404)
    item = next((im for im in job.get("images", []) if im["index"] == index), None)
    if not item:
        raise HTTPException(404, "还没有这张图")
    extra = {"Cache-Control": IMMUTABLE}
    p = _image_path(item)
    _fn = str(item.get("filename") or (p.name if p else "")).lower()
    _is_vid = item.get("kind") == "video" or _fn.endswith((".mp4", ".webm", ".mov", ".mkv", ".m4v"))
    if _is_vid and p:
        ext = p.suffix.lower() or ".mp4"
        mime = _VIDEO_MIME.get(ext, "video/mp4")
        dl_name = (item.get("filename") or f"anima_{job_id}_{index}{ext}") if dl else None
        return FileResponse(p, media_type=mime, filename=dl_name)
    if dl:
        fname = f"anima_{job_id}_{index}.png"
        extra["Content-Disposition"] = f'attachment; filename="{fname}"'
    if p:
        return FileResponse(p, media_type="image/png", headers=extra)
    r = mjcore.http_get(_view_url(CFG["comfy"], item), timeout=60)
    if r.status_code != 200:
        raise HTTPException(502, "取图失败")
    return Response(r.content, media_type=r.headers.get("content-type", "image/png"),
                    headers=extra)


@app.get("/api/job/{job_id}/view/{index}")
async def job_view(request: Request, job_id: str, index: int, w: int = VIEW_MAX) -> Response:
    """看图专用：缩到 w 长边、自动选 WebP（约 80–100KB），落盘缓存。"""
    check_token(request)
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404)
    item = next((im for im in job.get("images", []) if im["index"] == index), None)
    if not item:
        raise HTTPException(404)
    max_edge = max(320, min(2560, int(w or VIEW_MAX)))
    use_webp = "image/webp" in (request.headers.get("accept") or "")
    fmt, ext = ("webp", "webp") if use_webp else ("jpeg", "jpg")
    cache = VIEWS / f"{job_id}_{index}_{max_edge}.{ext}"
    if cache.is_file():
        return FileResponse(cache, media_type=f"image/{fmt}", headers={"Cache-Control": IMMUTABLE})
    data = await asyncio.to_thread(_make_view, item, cache, max_edge, fmt)
    return Response(data, media_type=f"image/{fmt}", headers={"Cache-Control": IMMUTABLE})


@app.get("/api/job/{job_id}/thumb/{index}")
async def job_thumb(request: Request, job_id: str, index: int, w: int = 560) -> Response:
    """列表用的小图；w 可调（默认 560 长边，九宫格用 360 就够）。"""
    check_token(request)
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404)
    wide = max(160, min(1200, int(w or 560)))
    cache = THUMBS / (f"{job_id}_{index}.webp" if wide == 560 else f"{job_id}_{index}_{wide}.webp")
    if cache.is_file():
        return FileResponse(cache, media_type="image/webp",
                            headers={"Cache-Control": IMMUTABLE})
    item = next((im for im in job.get("images", []) if im["index"] == index), None)
    if not item:
        raise HTTPException(404)

    def make() -> bytes:
        img = _open_image(item).convert("RGB")
        img.thumbnail((wide, round(wide * 1.465)))
        buf = __import__("io").BytesIO()
        # WebP 比同质量 JPEG 小 35% 左右，缩略图是流量大头（Gallery 一次 600+ 张）
        img.save(buf, "WEBP", quality=78, method=4)
        data = buf.getvalue()
        cache.write_bytes(data)
        return data

    data = await asyncio.to_thread(make)
    return Response(data, media_type="image/webp", headers={"Cache-Control": IMMUTABLE})


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


# ---------------------------------------------------------------- main

def lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:  # noqa: BLE001
        return "127.0.0.1"


_IPV6_CACHE: dict[str, Any] = {"ts": 0.0, "ip": ""}


def cached_ipv6() -> str:
    """global_ipv6() 要起一次 PowerShell，缓存 60 秒，别每个请求都查。"""
    if time.time() - float(_IPV6_CACHE["ts"] or 0) < 60 and _IPV6_CACHE["ip"]:
        return str(_IPV6_CACHE["ip"])
    ip = global_ipv6()
    _IPV6_CACHE.update(ts=time.time(), ip=ip)
    return ip


def global_ipv6() -> str:
    """拿一个能对外的 IPv6 地址：优先 SuffixOrigin=Link（跟着 MAC 走，跨前缀也不变），
    不要临时地址（每几十分钟换一个）。"""
    try:
        import subprocess
        ps = ("Get-NetIPAddress -AddressFamily IPv6 | Where-Object "
              "{$_.IPAddress -notlike 'fe80*' -and $_.IPAddress -notlike '::1'} | "
              "Sort-Object @{Expression={if($_.SuffixOrigin -eq 'Link'){0}else{1}}},"
              "@{Expression={$_.ValidLifetime}} | Select-Object -First 1 | "
              "ForEach-Object {$_.IPAddress}")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                             capture_output=True, text=True, timeout=10)
        ip = (out.stdout or "").strip().splitlines()
        if ip:
            return ip[0].strip()
    except Exception:  # noqa: BLE001
        pass
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.connect(("2400:3200::1", 53))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:  # noqa: BLE001
        return ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(CFG["port"]))
    ap.add_argument("--host", default=CFG["host"])
    ap.add_argument("--open", action="store_true", help="启动后打开浏览器")
    args = ap.parse_args()

    token = CFG["token"]
    # require_token=false 时地址里不再带 ?k=
    suffix = f"?k={token}" if CFG.get("require_token") else ""
    url = f"http://{lan_ip()}:{args.port}/{suffix}"
    v6 = global_ipv6()
    print("=" * 64)
    print("  Anima 四组随机 · 手机端")
    print(f"  本机:   http://127.0.0.1:{args.port}/{suffix}")
    print(f"  手机:   {url}")
    if v6:
        print(f"  IPv6:   http://[{v6}]:{args.port}/{suffix}")
    print(f"  ComfyUI: {CFG['comfy']}  ({'在线' if comfy_online() else '没连上'})")
    print("=" * 64, flush=True)
    (HERE / "访问地址.txt").write_text(f"手机打开：{url}\n", encoding="utf-8")
    if args.open:
        webbrowser.open(f"http://127.0.0.1:{args.port}/{suffix}")
    try:
        if args.host in ("", "::", "0.0.0.0"):
            sock = socket.create_server(("::", args.port), family=socket.AF_INET6,
                                        backlog=2048, dualstack_ipv6=True)
            uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])
        else:
            uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    except OSError as exc:
        if getattr(exc, "winerror", None) == 10048 or "10048" in str(exc):
            print(f"\n端口 {args.port} 已经被占用了 —— 多半是服务已经在跑。")
            print("要重启就先运行「停止服务.bat」，或者改 config.json 里的 port。")
        else:
            print(f"绑定端口失败：{exc}")
            raise


# ---------------------------------------------------------------- Anima 照图（/anima-clone）
# 和首页「Anima 抽卡」是两条独立的线：这条只有「参考图反推 -> 标签 -> 出图」，
# 画师由用户手选（不再随机抽签），模板也不复用 api_template.json。

@app.get("/anima-clone")
async def anima_clone_page(request: Request) -> Response:
    """Anima 照图：传一张参考图，反推成标签再出图。"""
    return _html_page(request, STATIC / "clone.html")


@app.post("/api/clone/upload")
async def clone_upload(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    """把参考图存进 ComfyUI 的 input 目录（LoadImage 只认那里）。"""
    check_token(request)
    raw = str(file.filename or "ref.png")
    base = Path(raw).name.strip() or "ref.png"
    if Path(base).suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
        raise HTTPException(400, "只收 png / jpg / webp / bmp")
    base = re.sub(r'[\\/:*?"<>|]+', "_", base)
    COMBO_INPUT.mkdir(parents=True, exist_ok=True)
    dest = COMBO_INPUT / f"ref_{time.strftime('%m%d-%H%M%S')}_{base}"
    written = 0
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with tmp.open("wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > 40 * 1024 * 1024:
                    raise HTTPException(413, "图片太大（上限 40 MB）")
                f.write(chunk)
        tmp.replace(dest)
    except HTTPException:
        tmp.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        raise HTTPException(500, f"存盘失败：{exc}") from exc
    if written == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, "空文件")
    return {"name": dest.name, "size": written}


def _tag_merge(tags: dict[str, str]) -> str:
    """把 tagger 的几路输出合成一条可直接出图的串（Anima 顺序 + 安全标签归一化）。"""
    def _clean(text: str) -> list[str]:
        return [t.strip() for t in str(text or "").split(",") if t.strip()]

    general = _clean(tags.get("general_tags"))
    meta = [t for t in _clean(tags.get("meta_tags"))
            if t.lower() not in ("ai-generated", "highres", "absurdres")]
    rating_raw = str(tags.get("rating_tags") or "").lower()
    safety = "safe"
    for key, val in (("explicit", "explicit"), ("nsfw", "nsfw"), ("sensitive", "sensitive"),
                     ("rating:e", "explicit"), ("rating:q", "nsfw"), ("rating:s", "sensitive")):
        if key in rating_raw:
            safety = val
            break
    head = f"masterpiece, best quality, score_7, {safety}"
    body = ", ".join(dict.fromkeys(general + meta))
    return f"{head}, {body}" if body else head


@app.post("/api/clone/preview")
async def clone_preview(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """反推：给一张 input 里的图，返回分类标签 + 合成好的标签串。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    name = Path(str(payload.get("image") or "")).name
    if not name or not (COMBO_INPUT / name).is_file():
        raise HTTPException(404, "input 里没有这张图，先上传")
    try:
        tags = await asyncio.to_thread(core.preview_tags, name)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"反推失败：{exc}") from exc
    return {"image": name, "tags": tags, "merged": _tag_merge(tags)}


@app.post("/api/clone/generate")
async def clone_generate(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """按标签出图（1~4 张）。画师是手选的，不会随机抽。"""
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    tags = str(payload.get("tags") or "").strip()
    if not tags:
        raise HTTPException(400, "标签不能为空")
    artist = str(payload.get("artist") or "").strip()
    try:
        count = int(payload.get("count") or 2)
    except (TypeError, ValueError):
        count = 2
    count = max(1, min(4, count))
    resolution = str(payload.get("resolution") or "832x1216")
    if resolution not in core.CLONE_RESOLUTIONS:
        resolution = "832x1216"
    model = str(payload.get("model") or core.DEFAULT_ANIMA_MODEL)
    if model not in core.ANIMA_MODELS:
        model = core.DEFAULT_ANIMA_MODEL
    adult = bool(payload.get("adult", CFG["default_adult"]))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    try:
        graph, info = core.build_tag_graph(
            tags=tags, artist=artist, count=count, resolution=resolution,
            model=model, adult=adult, prefix=f"anima_clone/{stamp}")
        pid = await asyncio.to_thread(core.submit, graph, "anima-clone")
        rec = await asyncio.to_thread(core.wait_prompt, pid, 300)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"出图失败：{exc}") from exc
    images = core.images_of_tag(rec, count)
    return {"prompt_id": pid, "images": images, "seeds": info,
            "prompt": graph["100"]["inputs"]["text"]}


@app.get("/api/clone/view")
async def clone_view(request: Request, filename: str, subfolder: str = "") -> FileResponse:
    """把 output 里的图给前端看（手机连不到 8188，走这个口）。"""
    check_token(request)
    safe_name = Path(filename).name
    path = COMBO_OUTPUT / subfolder / safe_name if subfolder else COMBO_OUTPUT / safe_name
    if not path.is_file():
        raise HTTPException(404, "图不见了")
    return FileResponse(path)


# ---------------------------------------------------------------- Anima V6（独立项目）
# 与首页 anima_core（DeepSeek + wildcard）完全无关：提示词由 ComfyUI 侧的 V6 引擎节点生成。
import v6_core as v6core  # noqa: E402


@app.get("/anima-v6")
async def anima_v6_page(request: Request) -> Response:
    """Anima V6 · 独立项目：29B 艺术构图 / miaomiaoHarem 竖屏。"""
    return _html_page(request, STATIC / "v6.html")


@app.get("/api/v6/options")
async def v6_options(request: Request) -> dict[str, Any]:
    check_token(request)
    return v6core.options()


async def _v6_run(job: dict[str, Any]) -> None:
    job["status"] = "running"
    job.setdefault("started", time.time())
    got: list[dict[str, Any]] = []
    try:
        for i in range(int(job["count"])):
            job["stage"] = f"出图 {i + 1}/{job['count']}"
            await touch(job, force=True)
            graph = await asyncio.to_thread(
                v6core.build, job["project"], seed=job["seeds"][i], ratio=job["ratio"],
                level=job["level"], role=job.get("role") or "", extra=job.get("extra") or "",
                second_pass=bool(job.get("second_pass")), scene=job.get("scene") or "",
                prefix=f"V6/{job['project']}/{job['prefix']}_{i + 1}")
            pid = await asyncio.to_thread(v6core.submit, graph, WS_CLIENT_ID)
            job["prompt_id"] = pid
            item = await _wait_images(job, pid, timeout=int(CFG.get("job_timeout") or 1800))
            item["index"] = i + 1
            got.append(item)
            job["images"] = list(got)
            await touch(job, force=True)
        job["status"] = "done"
        job["stage"] = "完成"
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(exc)
        job["stage"] = "失败"
    finally:
        job["finished"] = time.time()
        await touch(job, force=True)


@app.post("/api/v6/generate")
async def v6_generate(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    check_token(request)
    if not comfy_online():
        raise HTTPException(503, "ComfyUI 没开（127.0.0.1:8188）")
    project = str(payload.get("project") or "art").strip().lower()
    if project not in v6core.PROJECTS:
        raise HTTPException(400, "不认识的项目")
    proj = v6core.PROJECTS[project]
    ratio = str(payload.get("ratio") or proj["default_ratio"])
    if ratio not in proj["sizes"]:
        raise HTTPException(400, f"这个项目没有 {ratio} 画幅")
    level = str(payload.get("level") or "sfw").strip().lower()
    if level not in v6core.LEVELS:
        raise HTTPException(400, "档位不对")
    try:
        count = max(1, min(4, int(payload.get("count") or 1)))
    except (TypeError, ValueError):
        count = 1
    second_pass = bool(proj.get("second")) and bool(payload.get("second_pass", True))
    seed_in = payload.get("seed")
    try:
        seed_in = int(seed_in) if seed_in not in (None, "") else None
    except (TypeError, ValueError):
        seed_in = None
    seeds = [(seed_in + i) if (seed_in is not None and seed_in >= 0)
             else (secrets.randbelow(2 ** 31 - 2) + 1) for i in range(count)]
    jid = uuid.uuid4().hex[:10]
    role = str(payload.get("role") or "").strip()
    scene = str(payload.get("scene") or "").strip()
    job = {
        "id": jid, "kind": "v6", "created": time.time(), "status": "queued", "stage": "排队中",
        "project": project, "project_label": proj["label"], "model_label": proj["label"],
        "prompt": f"{proj['label']} · 档位 {level}" + (" · 角色 " + role if role else "")
                  + (" · 场景 " + scene if scene else ""),
        "role": role,
        "scene": scene,
        "extra": str(payload.get("extra") or "").strip(),
        "level": level, "ratio": ratio, "count": count, "seeds": seeds,
        "second_pass": second_pass, "album": "V6",
        "prefix": f"{time.strftime('%Y%m%d-%H%M%S')}_{jid}",
        "images": [],
    }
    _link_variant_job(job, payload, "v6", job["extra"])
    _remember(job)
    asyncio.create_task(_v6_run(job))
    return job_public(job)




# ---- Anima V6：场景 / 角色选择器（数据来自 ComfyUI 侧 V6 插件，这里只做代理与筛选）
import urllib.request as _urllib_request  # noqa: E402


def _v6_fetch(path: str, timeout: int = 60):
    with _urllib_request.urlopen("http://127.0.0.1:8188/anima-wardrobe-v6" + path, timeout=timeout) as r:
        return json.loads(r.read())


@app.get("/api/v6/scenes")
async def v6_scenes(request: Request, q: str = "", group: str = "", limit: int = 300,
                    offset: int = 0, fav_only: int = 0) -> dict[str, Any]:
    """场景列表（782 条）：可按关键词 / 分组过滤，支持分页（offset/limit）。"""
    check_token(request)
    data = await asyncio.to_thread(_v6_fetch, "/scenes")
    items = data.get("scenes") or []
    favs = _v6_fav_load().get("scenes") or []
    ql = q.strip().lower()
    out = []
    for s in items:
        if group and s.get("group") != group:
            continue
        if ql and not (ql in str(s.get("id", "")).lower() or ql in str(s.get("zh", "")).lower()
                       or ql in str(s.get("desc", "")).lower() or ql in str(s.get("theme", "")).lower()):
            continue
        out.append({
            "id": s.get("id"), "zh": s.get("zh"), "group": s.get("group"),
            "theme": s.get("theme"), "level": s.get("level"), "desc": s.get("desc"),
            "fav": s.get("id") in favs,
            "thumb": f"/api/v6/thumb/scene/{urllib.parse.quote(str(s.get('id')))}",
        })
    if fav_only:
        order = {sid: i for i, sid in enumerate(favs)}
        out = sorted([s for s in out if s["id"] in order], key=lambda s: order[s["id"]])
    else:
        out.sort(key=lambda s: 0 if s["fav"] else 1)
    total = len(out)
    off = max(0, offset)
    lim = max(1, min(1000, limit))
    window = out[off:off + lim]
    return {"total": total, "shown": len(window), "offset": off, "has_more": off + lim < total,
            "groups": data.get("groups") or [], "favorites": favs, "scenes": window}


@app.get("/api/v6/characters")
async def v6_characters(request: Request, q: str = "", work: str = "", limit: int = 120,
                        offset: int = 0, sort: str = "pop", fav_only: int = 0) -> dict[str, Any]:
    """角色列表（2432 位）：支持作品筛选、热门/名称排序、分页（offset/limit）。"""
    check_token(request)
    data = await asyncio.to_thread(_v6_fetch, "/characters")
    items = data.get("characters") or []
    favs = _v6_fav_load().get("characters") or []
    ql = q.strip().lower()
    out = []
    for c in items:
        if work and str(c.get("work_id") or c.get("work") or "") != work:
            continue
        if ql and not (ql in str(c.get("tag", "")).lower() or ql in str(c.get("name", "")).lower()
                       or ql in str(c.get("zh", "")).lower() or ql in str(c.get("work", "")).lower()):
            continue
        out.append({
            "tag": c.get("tag"), "name": c.get("name"), "zh": c.get("zh"),
            "work": c.get("work"), "work_id": c.get("work_id"), "pop": int(c.get("pop") or 0),
            "fav": c.get("tag") in favs,
            # 缩略图文件名不是 tag（如 furina_genshin_impact），要用插件给的 thumb 字段
            "thumb": f"/api/v6/thumb/char/{urllib.parse.quote(str(c.get('thumb') or c.get('tag')))}",
        })
    if fav_only:
        order = {t: i for i, t in enumerate(favs)}
        out = sorted([c for c in out if c["tag"] in order], key=lambda c: order[c["tag"]])
    elif sort == "name":
        out.sort(key=lambda c: (0 if c["fav"] else 1, str(c.get("name") or "")))
    else:
        out.sort(key=lambda c: (0 if c["fav"] else 1, -c["pop"]))
    total = len(out)
    off = max(0, offset)
    lim = max(1, min(400, limit))
    window = out[off:off + lim]
    return {"total": total, "shown": len(window), "offset": off, "has_more": off + lim < total,
            "sort": sort, "favorites": favs,
            "works": (data.get("works") or [])[:60], "characters": window}


@app.get("/api/v6/thumb/{kind}/{name}")
async def v6_thumb(request: Request, kind: str, name: str) -> Response:
    """缩略图代理：手机连不到 8188，所以从本服务转一手。"""
    check_token(request)
    prefix = {"char": "/thumb/", "scene": "/scene-thumb/", "outfit": "/outfit-thumb/"}.get(kind)
    if not prefix:
        raise HTTPException(404, "不认识的缩略图类型")
    url = "http://127.0.0.1:8188/anima-wardrobe-v6" + prefix + urllib.parse.quote(name)
    try:
        with _urllib_request.urlopen(url, timeout=30) as r:
            blob = r.read()
            ctype = r.headers.get("Content-Type") or "image/webp"
    except Exception:
        raise HTTPException(404, "缩略图没有") from None
    return Response(content=blob, media_type=ctype, headers={"Cache-Control": "public, max-age=86400"})




# ---- Anima V6：场景/角色收藏（存 data/v6_favorites.json，跨设备同一份）
V6_FAV_FILE = HERE / "data" / "v6_favorites.json"


def _v6_fav_load() -> dict[str, Any]:
    try:
        d = json.loads(V6_FAV_FILE.read_text(encoding="utf-8"))
        return {"scenes": list(d.get("scenes") or []), "characters": list(d.get("characters") or [])}
    except Exception:
        return {"scenes": [], "characters": []}


def _v6_fav_save(d: dict[str, Any]) -> None:
    V6_FAV_FILE.parent.mkdir(parents=True, exist_ok=True)
    V6_FAV_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


@app.get("/api/v6/favorites")
async def v6_fav_get(request: Request) -> dict[str, Any]:
    check_token(request)
    return _v6_fav_load()


@app.post("/api/v6/favorites/toggle")
async def v6_fav_toggle(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """kind=scene|char，id=场景 id 或角色 tag；返回最新收藏表。"""
    check_token(request)
    kind = "scenes" if str(payload.get("kind") or "").startswith("s") else "characters"
    ident = str(payload.get("id") or "").strip()
    if not ident:
        raise HTTPException(400, "id 不能为空")
    d = _v6_fav_load()
    lst = [x for x in d.get(kind) or [] if x != ident]
    if ident not in (d.get(kind) or []):
        lst.insert(0, ident)
    d[kind] = lst[:500]
    _v6_fav_save(d)
    return d




# ---------------------------------------------------------------- 全局：最近图片（所有页面共用）
@app.get("/api/recent")
async def api_recent(request: Request, kinds: str = "", albums: str = "", limit: int = 24,
                     offset: int = 0) -> dict[str, Any]:
    """按工作流（kind / album）回最近生成的图片，倒序。

    kinds  : 逗号分隔，如 "mj" / "v6" / "video,vupscale"
    albums : 可选，逗号分隔，用来把 mj 系再细分（漫转真 / Krea2 动漫 / H3 视频 / 同人四组 / 二采）
    """
    check_token(request)
    want_kinds = {k.strip() for k in str(kinds).split(",") if k.strip()}
    want_albums = {a.strip() for a in str(albums).split(",") if a.strip()}
    items: list[dict[str, Any]] = []
    for jid in reversed(JOB_ORDER):
        job = JOBS.get(jid)
        if not job:
            continue
        imgs = job.get("images") or []
        if not imgs:
            continue
        job_kind = str(job.get("kind") or ("mj" if str(jid).startswith(("mj", "k2")) else "anima"))
        if want_kinds and job_kind not in want_kinds:
            continue
        album = str(job.get("album") or "")
        if not album:
            try:
                album = str(job_public(job).get("album") or "")
            except Exception:
                album = ""
        if want_albums and album not in want_albums:
            continue
        label = (job.get("model_label") or job.get("project_label")
                 or job.get("flow_label") or album or "")
        stamp = time.strftime("%m-%d %H:%M", time.localtime(float(job.get("created") or 0)))
        for im in sorted(imgs, key=lambda x: int(x.get("index") or 0)):
            if im.get("role") == "draft":        # 一采草稿图只存盘不展示，删二采时一起删
                continue
            if _image_path(im) is None:          # 文件已不在（历史残留）就跳过，别给前端 404 缩略图
                continue
            # ⚠️ 有的任务 index 是 0 起（历史/磁盘任务），不能写 `or 1`，否则整条链 404
            idx = int(im.get("index") if im.get("index") is not None else 0)
            _fn_low = str(im.get("filename") or "").lower()
            is_vid = im.get("kind") == "video" or _fn_low.endswith((".mp4", ".webm", ".mov", ".mkv", ".m4v"))
            entry: dict[str, Any] = {
                "job_id": jid, "index": idx, "kind": job_kind, "album": album,
                "is_video": is_vid,
                "label": label, "time": stamp,
                "filename": im.get("filename") or "",
                "subfolder": im.get("subfolder") or "",
                "prompt": str(job.get("prompt") or "")[:400],
                "view": f"/api/job/{jid}/video/{idx}" if is_vid else f"/api/job/{jid}/view/{idx}",
                "img": f"/api/job/{jid}/video/{idx}?filename=1" if is_vid else f"/api/job/{jid}/img/{idx}?dl=1",
                "thumb": f"/api/job/{jid}/poster/{idx}" if is_vid else f"/api/job/{jid}/thumb/{idx}",
            }
            if job_kind == "v6":
                entry["role"] = str(job.get("role") or "")
                entry["project"] = str(job.get("project") or "miao")
                entry["level"] = str(job.get("level") or "sfw")
                entry["ratio"] = str(job.get("ratio") or "9:16")
            items.append(entry)
    total = len(items)
    off = max(0, int(offset))
    lim = max(1, min(200, int(limit)))
    return {"total": total, "offset": off, "has_more": off + lim < total, "items": items[off:off + lim]}




# ---- 画师串收藏（key = "组名|画师串"）
ARTIST_FAV_FILE = HERE / "data" / "artist_favorites.json"


def _artist_fav_load() -> list[str]:
    try:
        d = json.loads(ARTIST_FAV_FILE.read_text(encoding="utf-8"))
        return [str(x) for x in (d.get("items") or [])]
    except Exception:
        return []


@app.get("/api/artist/favorites")
async def artist_fav_get(request: Request) -> dict[str, Any]:
    check_token(request)
    return {"items": _artist_fav_load()}


@app.post("/api/artist/favorites/toggle")
async def artist_fav_toggle(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    check_token(request)
    key = str(payload.get("key") or "").strip()
    if not key:
        raise HTTPException(400, "key 不能为空")
    items = _artist_fav_load()
    if key in items:
        items = [x for x in items if x != key]
    else:
        items.insert(0, key)
    ARTIST_FAV_FILE.parent.mkdir(parents=True, exist_ok=True)
    ARTIST_FAV_FILE.write_text(json.dumps({"items": items[:500]}, ensure_ascii=False, indent=1),
                               encoding="utf-8")
    return {"items": items}




if __name__ == "__main__":
    main()
