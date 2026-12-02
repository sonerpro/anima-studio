"""创意提示词持久化存储与原图/衍生图双向关联（data/variants.json）。

职责：
- 持久化保存每次「AI 看图反推 & 创意变体」生成的原图反推 + 各条创意变体（含维度、中文摘要、模式、方向）；
- 记录每条创意提示词实际触发生成的任务 job_id；
- 读取时从内存 JOBS 动态水合实时状态（排队/渲染中/已完成）与衍生图缩略图列表，
  支持在原图 Lightbox、反推弹窗、以及独立「创意词库」页面三处无缝查看。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
STORE_PATH = DATA_DIR / "variants.json"
THUMB_DIR = DATA_DIR / "variant_thumbs"
MAX_RECORDS = 500

_LOCK = threading.Lock()


def make_source_key(job_id: str = "", index: int | None = None, image_name: str = "") -> str:
    jid = str(job_id or "").strip()
    if jid:
        idx = int(index) if index is not None else 1
        return f"{jid}:{idx}"
    nm = Path(str(image_name or "").strip()).name
    if nm:
        return f"input:{nm}"
    return f"upload:{uuid.uuid4().hex[:8]}"


def _load_unlocked() -> dict[str, Any]:
    if not STORE_PATH.is_file():
        return {"version": 1, "records": []}
    try:
        d = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("records"), list):
            return d
    except Exception:
        pass
    return {"version": 1, "records": []}


def _save_unlocked(data: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STORE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STORE_PATH)


def save_upload_thumb(record_id: str, img_bytes: bytes) -> str:
    """为直接上传（无 job_id）的原图落一张缩略图，供创意词库页展示。"""
    if not img_bytes:
        return ""
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch for ch in str(record_id) if ch.isalnum() or ch in ("_", "-"))
    if not safe:
        return ""
    dest = THUMB_DIR / f"{safe}.jpg"
    try:
        import io
        from PIL import Image

        with Image.open(io.BytesIO(img_bytes)) as im:
            im = im.convert("RGB")
            im.thumbnail((640, 640))
            im.save(dest, format="JPEG", quality=84)
    except Exception:
        try:
            dest.write_bytes(img_bytes)
        except Exception:
            return ""
    return f"/api/variants/thumb/{safe}"


def thumb_file_for(record_id: str) -> Path | None:
    safe = "".join(ch for ch in str(record_id) if ch.isalnum() or ch in ("_", "-"))
    if not safe:
        return None
    p = THUMB_DIR / f"{safe}.jpg"
    return p if p.is_file() else None


def save_record(
    *,
    source: dict[str, Any],
    mode: str,
    focus: str = "all",
    instruction: str = "",
    model: str = "",
    took_ms: int = 0,
    reverse_prompt: str = "",
    reverse_summary: str = "",
    variations: list[dict[str, Any]] | None = None,
    upload_bytes: bytes | None = None,
) -> dict[str, Any]:
    now = time.time()
    rec_id = "vr_" + uuid.uuid4().hex[:10]
    src = dict(source or {})
    if not src.get("key"):
        src["key"] = make_source_key(
            str(src.get("job_id") or ""),
            src.get("index"),
            str(src.get("image_name") or ""),
        )
    if upload_bytes and not src.get("job_id"):
        thumb_url = save_upload_thumb(rec_id, upload_bytes)
        if thumb_url:
            src["upload_thumb"] = thumb_url

    items: list[dict[str, Any]] = []
    if (reverse_prompt or "").strip():
        items.append({
            "id": "vi_" + uuid.uuid4().hex[:8],
            "kind": "reverse",
            "direction": "原图精炼反推",
            "summary": str(reverse_summary or "").strip(),
            "prompt": str(reverse_prompt).strip(),
            "generated": [],
        })
    for idx, v in enumerate(variations or [], 1):
        if isinstance(v, dict):
            ptxt = str(v.get("prompt") or "").strip()
            direction = str(v.get("direction") or f"创意变体 #{idx}").strip()
            summary = str(v.get("summary") or "").strip()
        else:
            ptxt = str(v or "").strip()
            direction = f"创意变体 #{idx}"
            summary = ""
        if not ptxt:
            continue
        items.append({
            "id": "vi_" + uuid.uuid4().hex[:8],
            "kind": "variant",
            "direction": direction,
            "summary": summary,
            "prompt": ptxt,
            "generated": [],
        })

    rec: dict[str, Any] = {
        "id": rec_id,
        "created": now,
        "updated": now,
        "source": src,
        "mode": str(mode or "anime").strip().lower(),
        "focus": str(focus or "all").strip().lower(),
        "instruction": str(instruction or "").strip(),
        "model": str(model or ""),
        "took_ms": int(took_ms or 0),
        "items": items,
    }
    with _LOCK:
        data = _load_unlocked()
        recs = list(data.get("records") or [])
        recs.insert(0, rec)
        data["records"] = recs[:MAX_RECORDS]
        _save_unlocked(data)
    return rec


def link_job(
    variant_id: str,
    item_id: str,
    job_id: str,
    *,
    mode: str = "",
    prompt_used: str = "",
) -> bool:
    vid = str(variant_id or "").strip()
    iid = str(item_id or "").strip()
    jid = str(job_id or "").strip()
    if not vid or not iid or not jid:
        return False
    with _LOCK:
        data = _load_unlocked()
        recs = data.get("records") or []
        for rec in recs:
            if rec.get("id") != vid:
                continue
            for it in rec.get("items") or []:
                if it.get("id") != iid:
                    continue
                gens = list(it.get("generated") or [])
                if not any(g.get("job_id") == jid for g in gens):
                    gens.insert(0, {
                        "job_id": jid,
                        "mode": str(mode or rec.get("mode") or "").strip().lower(),
                        "created": time.time(),
                        "prompt": str(prompt_used or "")[:240],
                    })
                it["generated"] = gens[:40]
                rec["updated"] = time.time()
                _save_unlocked(data)
                return True
    return False


def delete_record(record_id: str) -> bool:
    rid = str(record_id or "").strip()
    if not rid:
        return False
    with _LOCK:
        data = _load_unlocked()
        recs = list(data.get("records") or [])
        nxt = [r for r in recs if r.get("id") != rid]
        if len(nxt) == len(recs):
            return False
        data["records"] = nxt
        _save_unlocked(data)
    p = thumb_file_for(rid)
    if p:
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass
    return True


def delete_item(record_id: str, item_id: str) -> bool:
    rid = str(record_id or "").strip()
    iid = str(item_id or "").strip()
    if not rid or not iid:
        return False
    with _LOCK:
        data = _load_unlocked()
        recs = list(data.get("records") or [])
        changed = False
        new_recs = []
        for r in recs:
            if r.get("id") == rid:
                old_items = list(r.get("items") or [])
                kept = [x for x in old_items if x.get("id") != iid]
                if len(kept) != len(old_items):
                    changed = True
                if kept:
                    r["items"] = kept
                    r["updated"] = time.time()
                    new_recs.append(r)
            else:
                new_recs.append(r)
        if not changed:
            return False
        data["records"] = new_recs
        _save_unlocked(data)
    return True


def _img_ver(im: dict[str, Any]) -> str:
    seed = f"{im.get('filename') or ''}|{im.get('subfolder') or ''}|r20261121b"
    return format(zlib.crc32(seed.encode("utf-8")) & 0xFFFFFFFF, "08x")


def _job_images(
    job: dict[str, Any],
    image_path_fn: Callable[[dict[str, Any]], Path | None] | None,
    *,
    mode: str = "",
    variant_id: str = "",
    item_id: str = "",
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    jid = str(job.get("id") or "")
    label = (job.get("model_label") or job.get("project_label")
             or job.get("flow_label") or job.get("album") or "")
    stamp = time.strftime("%m-%d %H:%M", time.localtime(float(job.get("created") or 0)))
    for im in sorted(job.get("images") or [], key=lambda x: int(x.get("index") or 0)):
        if image_path_fn and image_path_fn(im) is None:
            continue
        idx = int(im.get("index") if im.get("index") is not None else 0)
        ver = _img_ver(im)
        out.append({
            "job_id": jid,
            "index": idx,
            "filename": im.get("filename") or "",
            "subfolder": im.get("subfolder") or "",
            "label": label,
            "time": stamp,
            "prompt": str(job.get("extra") or job.get("prompt") or "")[:400],
            "thumb": f"/api/job/{jid}/thumb/{idx}?v={ver}",
            "view": f"/api/job/{jid}/view/{idx}?v={ver}",
            "img": f"/api/job/{jid}/img/{idx}?dl=1&v={ver}",
            "mode": mode,
            "variant_id": variant_id,
            "item_id": item_id,
        })
    return out


def hydrate_record(
    rec: dict[str, Any],
    jobs: dict[str, Any] | None,
    image_path_fn: Callable[[dict[str, Any]], Path | None] | None,
) -> dict[str, Any]:
    jmap = jobs or {}
    out = dict(rec)
    src = dict(rec.get("source") or {})
    sjid = str(src.get("job_id") or "").strip()
    sidx = int(src.get("index") if src.get("index") is not None else 1)
    src_exists = False
    if sjid and sjid in jmap:
        sjob = jmap[sjid]
        simgs = sjob.get("images") or []
        sim = next((x for x in simgs if int(x.get("index") if x.get("index") is not None else -1) == sidx), None)
        if sim is None and simgs:
            sim = simgs[0]
            sidx = int(sim.get("index") if sim.get("index") is not None else 0)
        if sim and (not image_path_fn or image_path_fn(sim) is not None):
            ver = _img_ver(sim)
            src["index"] = sidx
            src["thumb"] = f"/api/job/{sjid}/thumb/{sidx}?v={ver}"
            src["view"] = f"/api/job/{sjid}/view/{sidx}?v={ver}"
            src["img"] = f"/api/job/{sjid}/img/{sidx}?dl=1&v={ver}"
            src["filename"] = sim.get("filename") or src.get("filename") or ""
            src["subfolder"] = sim.get("subfolder") or src.get("subfolder") or ""
            if not src.get("label"):
                src["label"] = (sjob.get("model_label") or sjob.get("project_label")
                                or sjob.get("album") or "")
            if sjob.get("kind") == "v6":
                src.setdefault("role", sjob.get("role") or "")
                src.setdefault("scene", sjob.get("scene") or "")
                src.setdefault("project", sjob.get("project") or "miao")
                src.setdefault("level", sjob.get("level") or "sfw")
                src.setdefault("ratio", sjob.get("ratio") or "9:16")
            src_exists = True
    elif src.get("upload_thumb"):
        src["thumb"] = src["upload_thumb"]
        src["view"] = src["upload_thumb"]
        src["img"] = src["upload_thumb"]
        src_exists = True
    src["exists"] = src_exists
    out["source"] = src
    out["time"] = time.strftime("%m-%d %H:%M", time.localtime(float(rec.get("created") or 0)))

    derived_all: list[dict[str, Any]] = []
    seen_img: set[tuple[str, int]] = set()
    total_pending = 0
    hydrated_items: list[dict[str, Any]] = []

    for raw_it in rec.get("items") or []:
        it = dict(raw_it)
        it_imgs: list[dict[str, Any]] = []
        it_jobs: list[dict[str, Any]] = []
        it_pending = 0
        for g in raw_it.get("generated") or []:
            gjid = str(g.get("job_id") or "")
            gmode = str(g.get("mode") or rec.get("mode") or "")
            job = jmap.get(gjid)
            if not job:
                continue
            status = str(job.get("status") or "done")
            if status in ("queued", "running"):
                it_pending += 1
            jimgs = _job_images(
                job, image_path_fn, mode=gmode,
                variant_id=str(rec.get("id") or ""),
                item_id=str(raw_it.get("id") or ""),
            )
            it_jobs.append({
                "job_id": gjid,
                "mode": gmode,
                "status": status,
                "stage": str(job.get("stage") or ""),
                "error": str(job.get("error") or ""),
                "created": float(g.get("created") or job.get("created") or 0),
                "image_count": len(jimgs),
            })
            for im in jimgs:
                it_imgs.append(im)
                k = (im["job_id"], im["index"])
                if k not in seen_img:
                    seen_img.add(k)
                    derived_all.append(im)
        it["images"] = it_imgs
        it["jobs"] = it_jobs
        it["pending_count"] = it_pending
        total_pending += it_pending
        hydrated_items.append(it)

    out["items"] = hydrated_items
    out["derived_images"] = derived_all
    out["derived_count"] = len(derived_all)
    out["pending_count"] = total_pending
    return out


def query_records(
    jobs: dict[str, Any] | None,
    image_path_fn: Callable[[dict[str, Any]], Path | None] | None,
    *,
    mode: str = "",
    source_key: str = "",
    q: str = "",
    has_images: bool = False,
    limit: int = 40,
    offset: int = 0,
) -> dict[str, Any]:
    with _LOCK:
        raw_recs = list(_load_unlocked().get("records") or [])
    want_mode = str(mode or "").strip().lower()
    want_src = str(source_key or "").strip()
    ql = str(q or "").strip().lower()

    matched: list[dict[str, Any]] = []
    for r in raw_recs:
        if want_mode and str(r.get("mode") or "").lower() != want_mode:
            continue
        if want_src and str((r.get("source") or {}).get("key") or "") != want_src:
            continue
        hr = hydrate_record(r, jobs, image_path_fn)
        if has_images and hr["derived_count"] == 0 and hr["pending_count"] == 0:
            continue
        if ql:
            hay = " ".join([
                str((hr.get("source") or {}).get("label") or ""),
                str(hr.get("instruction") or ""),
                str(hr.get("mode") or ""),
                " ".join(
                    f"{x.get('direction','')} {x.get('summary','')} {x.get('prompt','')}"
                    for x in hr.get("items") or []
                ),
            ]).lower()
            if ql not in hay:
                continue
        matched.append(hr)

    total = len(matched)
    off = max(0, int(offset))
    lim = max(1, min(200, int(limit)))
    return {
        "total": total,
        "offset": off,
        "has_more": off + lim < total,
        "records": matched[off:off + lim],
    }


def query_by_source(
    jobs: dict[str, Any] | None,
    image_path_fn: Callable[[dict[str, Any]], Path | None] | None,
    *,
    job_id: str = "",
    index: int | None = None,
    image_name: str = "",
    mode: str = "",
) -> dict[str, Any]:
    skey = make_source_key(job_id, index, image_name)
    res_all = query_records(jobs, image_path_fn, source_key=skey, limit=50, offset=0)
    all_recs = res_all["records"]
    want_mode = str(mode or "").strip().lower()
    filtered = [r for r in all_recs if not want_mode or r.get("mode") == want_mode]

    derived: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    prompt_cnt = 0
    pending_cnt = 0
    for r in all_recs:
        prompt_cnt += len(r.get("items") or [])
        pending_cnt += int(r.get("pending_count") or 0)
        for im in r.get("derived_images") or []:
            k = (im["job_id"], im["index"])
            if k not in seen:
                seen.add(k)
                derived.append(im)
    return {
        "source_key": skey,
        "records": filtered,
        "all_record_count": len(all_recs),
        "prompt_count": prompt_cnt,
        "derived_images": derived,
        "derived_count": len(derived),
        "pending_count": pending_cnt,
    }


def get_record_hydrated(
    record_id: str,
    jobs: dict[str, Any] | None,
    image_path_fn: Callable[[dict[str, Any]], Path | None] | None,
) -> dict[str, Any] | None:
    rid = str(record_id or "").strip()
    with _LOCK:
        raw_recs = list(_load_unlocked().get("records") or [])
    for r in raw_recs:
        if r.get("id") == rid:
            return hydrate_record(r, jobs, image_path_fn)
    return None
