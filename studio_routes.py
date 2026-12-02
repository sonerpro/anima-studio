"""Anima Studio 独立路由模块（从 server.py 抽离，负责实时采样预览、SSE 推送、独立画廊页、AI 视觉反推/润色/灵感与系统显存概览）。"""
from __future__ import annotations

import asyncio
import io
import json
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

import variants_store


def _infer_mode_from_job(job: dict[str, Any] | None) -> str:
    if not job:
        return "anime"
    k = str(job.get("kind") or "").strip().lower()
    album = str(job.get("album") or "").strip()
    label = str(job.get("model_label") or job.get("project_label") or "").strip()
    if k == "v6" or album == "V6":
        return "v6"
    if k == "anima" or album == "Anima":
        return "anima"
    if album == "Krea2 动漫" or "Krea2 动漫" in label:
        return "anime"
    if album in ("漫转真", "二采") or "漫转" in label:
        return "k2real"
    if k == "mj":
        return "mj"
    return "anime"


def _compress_image_for_vision(path: Path) -> tuple[bytes, str]:
    raw = path.read_bytes()
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            im = im.convert("RGB")
            im.thumbnail((1024, 1024))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=86)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        mime = "image/png" if raw.startswith(b"\x89PNG") else "image/jpeg"
        return raw, mime


def build_studio_router(
    *,
    check_token: Callable[[Request], None],
    html_page: Callable[[Request, Any], Response],
    static_dir: Any,
    preview_store: dict[str, Any],
    step_progress: dict[str, Any],
    current_pid: dict[str, Any],
    jobs: dict[str, Any] | None = None,
    image_path_fn: Callable[[dict[str, Any]], Path | None] | None = None,
    load_config: Callable[[], dict[str, Any]] | None = None,
    k2engine: Any = None,
) -> APIRouter:
    router = APIRouter()

    def _gemini_cfg() -> tuple[str, str]:
        cfg = load_config() if load_config else {}
        g = cfg.get("gemini") or {}
        key = str(g.get("api_key") or "").strip()
        model = str(g.get("model") or "gemini-4-hydrogen")
        if not g.get("enabled") or not key:
            raise HTTPException(400, "未配置 Gemini API Key（config.json → gemini.api_key）")
        return key, model

    def _snapshot(pid: str = "") -> dict[str, Any]:
        target = (pid or "").strip() or str(current_pid.get("pid") or "")
        sp = step_progress.get(target) or {}
        pv = preview_store.get(target) or {}
        val = int(sp.get("value") or 0)
        mx = int(sp.get("max") or 0)
        pct = round(val / mx, 3) if mx > 0 else 0.0
        return {
            "pid": target,
            "step": val,
            "max_steps": mx,
            "pct": pct,
            "has_preview": bool(pv.get("jpeg")),
            "preview_ts": float(pv.get("ts") or 0.0),
        }

    @router.get("/gallery")
    async def gallery_page(request: Request) -> Response:
        """独立全站画廊页（按工作流筛选 + 一键接力漫转真 / H3 视频 / 放大 / AI 反推变体）。"""
        return html_page(request, static_dir / "gallery.html")

    @router.get("/variants")
    async def variants_page(request: Request) -> Response:
        """独立创意提示词库页：查看所有保存的反推/变体提示词，及每条提示词生成过的图片。"""
        return html_page(request, static_dir / "variants.html")

    @router.get("/api/variants")
    async def api_variants_list(
        request: Request,
        mode: str = "",
        q: str = "",
        has_images: int = 0,
        limit: int = 40,
        offset: int = 0,
    ) -> dict[str, Any]:
        check_token(request)
        return variants_store.query_records(
            jobs, image_path_fn,
            mode=mode, q=q, has_images=bool(has_images),
            limit=limit, offset=offset,
        )

    @router.get("/api/variants/by-source")
    async def api_variants_by_source(
        request: Request,
        job_id: str = "",
        index: int = 1,
        image_name: str = "",
        mode: str = "",
    ) -> dict[str, Any]:
        check_token(request)
        return variants_store.query_by_source(
            jobs, image_path_fn,
            job_id=job_id, index=index, image_name=image_name, mode=mode,
        )

    @router.get("/api/variants/thumb/{record_id}")
    async def api_variants_thumb(request: Request, record_id: str) -> FileResponse:
        check_token(request)
        p = variants_store.thumb_file_for(record_id)
        if not p:
            raise HTTPException(404, "未找到原图缩略图")
        return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

    @router.delete("/api/variants/{record_id}")
    async def api_variants_delete(request: Request, record_id: str) -> dict[str, Any]:
        check_token(request)
        ok = variants_store.delete_record(record_id)
        if not ok:
            raise HTTPException(404, "记录不存在")
        return {"ok": True, "id": record_id}

    @router.delete("/api/variants/{record_id}/items/{item_id}")
    async def api_variants_delete_item(request: Request, record_id: str, item_id: str) -> dict[str, Any]:
        check_token(request)
        ok = variants_store.delete_item(record_id, item_id)
        if not ok:
            raise HTTPException(404, "条目不存在")
        return {"ok": True, "id": record_id, "item_id": item_id}

    @router.get("/api/live/progress")
    async def live_progress(request: Request, pid: str = "") -> dict[str, Any]:
        check_token(request)
        return _snapshot(pid)

    @router.get("/api/live/preview")
    async def live_preview(request: Request, pid: str = "") -> Response:
        check_token(request)
        target = (pid or "").strip() or str(current_pid.get("pid") or "")
        pv = preview_store.get(target)
        if not pv or not pv.get("jpeg"):
            return Response(status_code=204)
        blob: bytes = pv["jpeg"]
        mime = str(pv.get("mime") or ("image/png" if blob.startswith(b"\x89PNG") else "image/jpeg"))
        return Response(content=blob, media_type=mime, headers={"Cache-Control": "no-store, max-age=0"})

    @router.get("/api/live/stream")
    async def live_stream(request: Request, pid: str = "") -> StreamingResponse:
        """SSE 实时推送：采样步数或预览帧变化时立即推送。"""
        check_token(request)

        async def event_gen():
            last_key = None
            last_hb = time.time()
            while True:
                if await request.is_disconnected():
                    break
                snap = _snapshot(pid)
                key = (snap["pid"], snap["step"], snap["max_steps"], round(snap["preview_ts"], 1))
                now = time.time()
                if key != last_key:
                    last_key = key
                    last_hb = now
                    yield f"data: {json.dumps(snap, ensure_ascii=False)}\n\n"
                elif now - last_hb >= 15.0:
                    last_hb = now
                    yield ": hb\n\n"
                await asyncio.sleep(0.45)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.post("/api/ai/vision-prompt")
    async def ai_vision_prompt(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """多模态看图反推 + 3 条可控方向创意变体，支持 job_id+index 或 ComfyUI input 文件名，并自动持久化保存。"""
        check_token(request)
        if k2engine is None:
            raise HTTPException(500, "提示词引擎未加载")
        key, model = _gemini_cfg()
        raw_mode = str(payload.get("mode") or "").strip().lower()
        focus = str(payload.get("focus") or "all").strip().lower()
        instruction = str(payload.get("instruction") or "").strip()
        image_name = str(payload.get("image_name") or "").strip()
        save_flag = bool(payload.get("save", True))
        p: Path | None = None
        src_meta: dict[str, Any] = {}
        src_job: dict[str, Any] | None = None
        if image_name:
            cfg = load_config() if load_config else {}
            out_dir = Path(str(cfg.get("output_dir") or ""))
            cand = out_dir.parent / "input" / Path(image_name).name
            if cand.is_file():
                p = cand
                src_meta = {
                    "key": variants_store.make_source_key(image_name=cand.name),
                    "image_name": cand.name,
                    "label": cand.name,
                }
        if p is None:
            jid = str(payload.get("job_id") or "").strip()
            idx = int(payload.get("index") if payload.get("index") is not None else 1)
            job = (jobs or {}).get(jid)
            if not job:
                raise HTTPException(404, "未找到对应任务记录或来源图")
            src_job = job
            imgs = job.get("images") or []
            im = next((x for x in imgs if int(x.get("index") if x.get("index") is not None else -1) == idx), None)
            if im is None and imgs:
                im = imgs[0]
            if not im or not image_path_fn:
                raise HTTPException(404, "未找到对应图片")
            real_idx = int(im.get("index") if im.get("index") is not None else idx)
            p = image_path_fn(im)
            src_meta = {
                "key": variants_store.make_source_key(jid, real_idx),
                "job_id": jid,
                "index": real_idx,
                "filename": im.get("filename") or "",
                "subfolder": im.get("subfolder") or "",
                "label": (job.get("model_label") or job.get("project_label") or job.get("album") or ""),
            }
            if job.get("kind") == "v6":
                src_meta.update({
                    "role": job.get("role") or "",
                    "scene": job.get("scene") or "",
                    "project": job.get("project") or "miao",
                    "level": job.get("level") or "sfw",
                    "ratio": job.get("ratio") or "9:16",
                })
        if not p or not p.is_file():
            raise HTTPException(404, "磁盘上已无该图片文件")

        mode = raw_mode if raw_mode and raw_mode != "auto" else _infer_mode_from_job(src_job)
        img_bytes, mime = await asyncio.to_thread(_compress_image_for_vision, p)
        try:
            res = await asyncio.to_thread(
                k2engine.vision_prompt, key, img_bytes, mime,
                model=model, instruction=instruction, mode=mode, focus=focus,
            )
        except Exception as exc:
            raise HTTPException(502, f"视觉反推失败：{exc}") from None

        if save_flag and not res.get("refused") and (res.get("prompt") or res.get("variations_detail")):
            rec = variants_store.save_record(
                source=src_meta,
                mode=res.get("mode") or mode,
                focus=res.get("focus") or focus,
                instruction=instruction,
                model=res.get("model") or model,
                took_ms=int(res.get("took_ms") or 0),
                reverse_prompt=str(res.get("prompt") or ""),
                reverse_summary=str(res.get("summary") or ""),
                variations=res.get("variations_detail") or res.get("variations") or [],
                upload_bytes=(img_bytes if not src_meta.get("job_id") else None),
            )
            res["record"] = variants_store.hydrate_record(rec, jobs, image_path_fn)
        return res

    @router.post("/api/ai/upload-vision")
    async def ai_upload_vision(request: Request) -> dict[str, Any]:
        """直接上传手机相册图片进行多模态看图反推 + 3 条可控方向创意变体，并持久化保存。"""
        check_token(request)
        if k2engine is None:
            raise HTTPException(500, "提示词引擎未加载")
        key, model = _gemini_cfg()
        form = await request.form()
        up = form.get("file")
        if up is None or not hasattr(up, "read"):
            raise HTTPException(400, "请先选择一张图片")
        mode = str(form.get("mode") or "mj").strip().lower()
        focus = str(form.get("focus") or "all").strip().lower()
        instruction = str(form.get("instruction") or "").strip()
        raw = await up.read()
        if not raw:
            raise HTTPException(400, "图片文件为空")

        def _shrink(data: bytes) -> tuple[bytes, str]:
            try:
                from PIL import Image
                im = Image.open(io.BytesIO(data)).convert("RGB")
                im.thumbnail((1024, 1024))
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=85)
                return buf.getvalue(), "image/jpeg"
            except Exception:
                return data, "image/jpeg"

        img_bytes, mime = await asyncio.to_thread(_shrink, raw)
        try:
            res = await asyncio.to_thread(
                k2engine.vision_prompt, key, img_bytes, mime,
                model=model, instruction=instruction, mode=mode, focus=focus,
            )
        except Exception as exc:
            raise HTTPException(502, f"识图反推失败：{exc}") from None

        if not res.get("refused") and (res.get("prompt") or res.get("variations_detail")):
            fname = str(getattr(up, "filename", "") or "上传参考图")
            rec = variants_store.save_record(
                source={"label": fname},
                mode=res.get("mode") or mode,
                focus=res.get("focus") or focus,
                instruction=instruction,
                model=res.get("model") or model,
                took_ms=int(res.get("took_ms") or 0),
                reverse_prompt=str(res.get("prompt") or ""),
                reverse_summary=str(res.get("summary") or ""),
                variations=res.get("variations_detail") or res.get("variations") or [],
                upload_bytes=img_bytes,
            )
            res["record"] = variants_store.hydrate_record(rec, jobs, image_path_fn)
        return res

    @router.post("/api/ai/polish")
    async def ai_polish(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """按工作流模式（anime / mj / k2real / anima）润色或按指令改写提示词。"""
        check_token(request)
        if k2engine is None:
            raise HTTPException(500, "提示词引擎未加载")
        key, model = _gemini_cfg()
        text = str(payload.get("prompt") or "").strip()
        instruction = str(payload.get("instruction") or "").strip()
        mode = str(payload.get("mode") or "anime").strip().lower()
        if not text and not instruction:
            raise HTTPException(400, "请先输入提示词或修改要求")
        try:
            return await asyncio.to_thread(
                k2engine.polish_prompt, key, text, instruction=instruction, model=model, mode=mode
            )
        except Exception as exc:
            raise HTTPException(502, f"润色失败：{exc}") from None

    @router.get("/api/ai/inspire")
    async def ai_inspire(request: Request, topic: str = "", mode: str = "anime") -> dict[str, Any]:
        """生成 6 条对应工作流的高画面感中文创作灵感胶囊。"""
        check_token(request)
        if k2engine is None:
            raise HTTPException(500, "提示词引擎未加载")
        key, model = _gemini_cfg()
        try:
            return await asyncio.to_thread(k2engine.inspire_ideas, key, topic=topic, model=model, mode=mode)
        except Exception as exc:
            raise HTTPException(502, f"灵感生成失败：{exc}") from None

    @router.get("/api/system/overview")
    async def system_overview(request: Request) -> dict[str, Any]:
        """查询本机 ComfyUI GPU 显存占用与 AI 引擎状态。"""
        check_token(request)
        cfg = load_config() if load_config else {}
        comfy_url = str(cfg.get("comfy") or "http://127.0.0.1:8188").rstrip("/")

        def _fetch_stats() -> dict[str, Any]:
            try:
                with urllib.request.urlopen(comfy_url + "/system_stats", timeout=2.0) as r:
                    d = json.loads(r.read())
                devs = d.get("devices") or []
                gpu = devs[0] if devs else {}
                vtot = float(gpu.get("vram_total") or 0) / (1024 ** 3)
                vfree = float(gpu.get("vram_free") or 0) / (1024 ** 3)
                vused = max(0.0, vtot - vfree)
                return {
                    "comfy_online": True,
                    "gpu_name": str(gpu.get("name") or "GPU").split(":")[0].strip(),
                    "vram_used_gb": round(vused, 1),
                    "vram_total_gb": round(vtot, 1),
                    "vram_pct": round((vused / vtot) * 100) if vtot > 0 else 0,
                }
            except Exception:
                return {"comfy_online": False, "gpu_name": "", "vram_used_gb": 0, "vram_total_gb": 0, "vram_pct": 0}

        stats = await asyncio.to_thread(_fetch_stats)
        g = cfg.get("gemini") or {}
        stats["ai_model"] = str(g.get("model") or "") if g.get("enabled") else ""
        return stats

    return router
