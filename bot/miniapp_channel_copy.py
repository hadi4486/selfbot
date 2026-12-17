"""API مینی‌اپ برای «کپی کانال» (همان قابلیتِ `.کپی‌کانال`).

هیچ منطقِ جدیدی برای کپی ننوشته شده؛ همه‌چیز از همان توابعِ `bot/handlers/channel_copy.py`
(پیدا کردنِ کانال، اعتبارسنجی، پیدا کردنِ مرزِ تاریخ، اجرای کار، توقف/ادامه) استفاده می‌کند تا
رفتارِ مینی‌اپ و دستورِ چت یکی بماند.

Endpointها (همه پشتِ احرازهویتِ صاحبِ اکانت):
  GET    /api/channelcopy                 فهرستِ کارها + تنظیماتِ سرعت
  GET    /api/channelcopy/find?q=         جستجو بینِ کانال/گروه‌هایی که عضوشان هستی
  GET    /api/channelcopy/folders         پوشه‌های تلگرام (برای کپیِ همه‌ی کانال‌های یک پوشه)
  POST   /api/channelcopy/start           شروعِ کار (یک/چند مبدأ یا پوشه → یک مقصد)
  POST   /api/channelcopy/{id}/stop       توقف (بعد از دسته‌ی جاری)
  POST   /api/channelcopy/{id}/resume     ادامه (کارِ تمام‌شده ⇒ فقط پست‌های تازه)
  DELETE /api/channelcopy/{id}            حذف (نیازمندِ nonce؛ فقط کارِ غیرِ فعال)
"""

import asyncio
import datetime as dt
import logging
import time
from typing import Any, Dict, List, Optional, Set

from aiohttp import web

from . import config, runtime
from .channel_copy_core import STATUS_LABELS, format_from_date, parse_start_args
from .miniapp import _bad, _body, _int_id

logger = logging.getLogger("selfbot.miniapp.channel_copy")

START_WAIT_SECONDS = 35.0   # کمی کمتر از timeoutِ ۴۵ثانیه‌ایِ middleware
MAX_SOURCES = 50

_STARTING = False
_BG: Set[asyncio.Task] = set()


def _cc():
    """ماژولِ هندلر را دیر import می‌کنیم (telethon و بقیه‌ی هندلرها همراهش می‌آیند)."""
    from .handlers import channel_copy as cc

    return cc


def _repo():
    from .repositories import channel_copy_repo as repo

    return repo


def _err(code: str, status: int = 400, detail: str = "") -> web.Response:
    body: Dict[str, Any] = {"error": code}
    if detail:
        body["detail"] = detail
    return web.json_response(body, status=status)


# ---------------------------------------------------------------------------
# سریال‌سازیِ کار
# ---------------------------------------------------------------------------
def _iso(d: Optional[dt.datetime]) -> Optional[str]:
    return d.isoformat() if isinstance(d, dt.datetime) else None


def _job_json(job: Dict[str, Any], kids: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    cc = _cc()
    jid = job["id"]
    task = cc._TASKS.get(jid)
    alive = bool(task and not task.done())
    live = cc._LIVE.get(jid, {}) or {}
    copied, skipped, total = int(job["copied"]), int(job["skipped"]), int(job.get("total_hint") or 0)

    percent = min(int((copied + skipped) * 100 / total), 100) if total > 0 else None

    # زمانِ باقی‌مانده: همان فرمولِ format_status
    eta = None
    t0, c0 = live.get("t0"), live.get("copied0", 0)
    if job["status"] == "running" and t0 is not None and copied > c0 and total > 0:
        rate = (copied - c0) / max(time.time() - t0, 1)
        remaining = max(total - copied - skipped, 0)
        if rate > 0 and remaining:
            eta = int(remaining / rate)

    child_ids = [int(x) for x in str(job.get("children") or "").split(",") if x.strip().isdigit()]
    out: Dict[str, Any] = {
        "id": jid,
        "source_title": job["source_title"] or str(job["source_id"]),
        "dest_title": job["dest_title"] or str(job["dest_id"]),
        "status": job["status"],
        "status_label": STATUS_LABELS.get(job["status"], job["status"]),
        "alive": alive,
        "copied": copied,
        "skipped": skipped,
        "total": total,
        "percent": percent,
        "eta_seconds": eta,
        "last_id": int(job["last_id"]),
        "with_author": not job.get("drop_author", True),
        "watch": bool(job.get("watch")),
        "from_date": format_from_date(job["from_date"]) if job.get("from_date") else None,
        "state": live.get("state") or "",
        "error": job.get("last_error") or "",
        "is_group": bool(child_ids),
        "children": [],
        "can_stop": alive,
        "can_resume": not alive,
        "can_delete": not alive,
    }
    if kids:
        out["children"] = [
            {
                "id": k["id"],
                "source_title": k["source_title"] or str(k["source_id"]),
                "status": k["status"],
                "status_label": STATUS_LABELS.get(k["status"], k["status"]),
                "copied": int(k["copied"]),
                "skipped": int(k["skipped"]),
                "total": int(k.get("total_hint") or 0),
                "error": k.get("last_error") or "",
            }
            for k in kids
        ]
        # اگر هیچ بچه‌ای زنده نیست ولی والد مانده، حذف/ادامه معنی دارد؛ ولی اگر بچه‌ای زنده است حذف ممنوع
        if any((cc._TASKS.get(k["id"]) and not cc._TASKS[k["id"]].done()) for k in kids):
            out["can_delete"] = False
    return out


# ---------------------------------------------------------------------------
# فهرست
# ---------------------------------------------------------------------------
async def jobs_get(request: web.Request) -> web.Response:
    cc, repo = _cc(), _repo()
    jobs = await repo.list_jobs(40)
    hidden: Set[int] = set()
    for j in jobs:
        for x in str(j.get("children") or "").split(","):
            if x.strip().isdigit():
                hidden.add(int(x))
    items = []
    for j in jobs:
        if j["id"] in hidden:
            continue
        kids = await repo.list_children(j["id"]) if j.get("children") else []
        items.append(_job_json(j, kids))
    per_hour = int(config.CHANNEL_COPY_BATCH_SIZE * 3600 / (config.CHANNEL_COPY_DELAY_SECONDS + 1))
    return web.json_response(
        {
            "items": items,
            "busy": cc._running_id(),
            "config": {
                "batch_size": config.CHANNEL_COPY_BATCH_SIZE,
                "delay_seconds": int(config.CHANNEL_COPY_DELAY_SECONDS),
                "daily_limit": config.CHANNEL_COPY_DAILY_LIMIT,
                "watch_seconds": int(config.CHANNEL_COPY_WATCH_SECONDS),
                "per_hour": per_hour,
            },
        }
    )


# ---------------------------------------------------------------------------
# جستجوی کانال و پوشه
# ---------------------------------------------------------------------------
def _can_post_hint(ent) -> bool:
    """فقط یک راهنما برای مرتب‌سازیِ لیستِ مقصد (بررسیِ دقیق موقعِ شروع انجام می‌شه)."""
    if not getattr(ent, "broadcast", False):
        return True
    if getattr(ent, "creator", False):
        return True
    rights = getattr(ent, "admin_rights", None)
    return bool(rights and getattr(rights, "post_messages", False))


async def find_get(request: web.Request) -> web.Response:
    cc = _cc()
    from telethon import utils as tl_utils

    q = cc._norm_search(request.query.get("q", ""))
    out: List[Dict[str, Any]] = []
    seen: Set[int] = set()
    async for d in runtime.client.iter_dialogs(limit=600):
        ent = getattr(d, "entity", None)
        if not cc._is_channel_like(ent):
            continue
        pid = tl_utils.get_peer_id(ent)
        if pid in seen:
            continue
        title = cc._title(ent)
        uname = getattr(ent, "username", None) or ""
        if q and q not in cc._norm_search(f"{title} {uname} {pid}"):
            continue
        seen.add(pid)
        out.append(
            {
                "id": pid,
                "title": title,
                "username": uname,
                "type": "channel" if getattr(ent, "broadcast", False) else "group",
                "protected": bool(getattr(ent, "noforwards", False)),
                "can_post": _can_post_hint(ent),
            }
        )
        if len(out) >= 60:
            break
    return web.json_response({"items": out})


async def folders_get(request: web.Request) -> web.Response:
    names = await _cc()._folder_names()
    return web.json_response({"items": [{"id": fid, "name": name} for fid, name in sorted(names.items())]})


# ---------------------------------------------------------------------------
# شروع
# ---------------------------------------------------------------------------
def _build_tokens(src_raw: str, dst_raw: str, data: Dict[str, Any]) -> List[str]:
    """ورودیِ ساخت‌یافته → همان توکن‌هایی که دستورِ چت می‌دهد (تا از همان پارسر استفاده شود)."""
    tokens = [src_raw, dst_raw]
    date = str(data.get("from_date") or "").strip()
    tm = str(data.get("from_time") or "").strip()
    if date:
        tokens += ["از", date]
        if tm:
            tokens += ["ساعت", tm]
    elif tm:
        tokens += ["از", tm]
    fid = data.get("from_id")
    if fid not in (None, "", 0):
        try:
            n = int(fid)
        except (TypeError, ValueError):
            raise ValueError("شماره‌ی پیامِ شروع نامعتبره.")
        if n < 1:
            raise ValueError("شماره‌ی پیامِ شروع باید بزرگ‌تر از صفر باشه.")
        tokens += ["از", str(n)]
    if data.get("with_author") is True:
        tokens.append("با‌نام")
    return tokens


async def _start(src_raw: str, dst_raw: str, parsed: tuple, watch: bool) -> Dict[str, Any]:
    """همان مسیرِ «شروع» در هندلر، بدونِ event/edit. خروجی: {ok, job_id, count, notes} یا {error, detail}."""
    cc, repo = _cc(), _repo()
    from telethon import utils as tl_utils

    _s, _d, from_id, from_date, drop_author, _marks = parsed

    if cc._running_id() is not None:
        return {"error": "busy", "detail": "یک کپی در حالِ اجراست؛ همزمان فقط یکی مجازه (توقف یا صبر کن)."}

    try:
        resolved, dst, err = await cc._resolve_start_pair(src_raw, dst_raw, None)
    except ValueError as e:
        return {"error": "bad_ref", "detail": str(e)}
    if err or not resolved or dst is None:
        return {"error": "resolve_failed", "detail": err or "کانال‌ها پیدا نشدن (باید عضوشون باشی)."}

    # کانال‌هایِ «محتوای محافظت‌شده» در حالتِ چندکاناله رد می‌شن (دورزدنی در کار نیست)
    notes: List[str] = []
    if len(resolved) > 1:
        ok_list = []
        for ent, ref in resolved:
            if getattr(ent, "noforwards", False):
                notes.append(f"• {cc._title(ent)}: محتوای محافظت‌شده → رد شد")
            else:
                ok_list.append((ent, ref))
        resolved = ok_list
        if not resolved:
            return {"error": "all_protected", "detail": "همه‌ی کانال‌های انتخابی «محتوای محافظت‌شده» دارن."}

    verr = await cc._validate_pair(resolved[0][0], dst)
    if verr and len(resolved) <= 1:
        return {"error": "invalid_pair", "detail": verr}
    dst_pid = tl_utils.get_peer_id(dst)

    jobs: List[Dict[str, Any]] = []
    for src, ref in resolved:
        sid = tl_utils.get_peer_id(src)
        start_after = from_id
        this_date = from_date
        # «از این به بعد» بدونِ تاریخ/شماره: از آخرین نقطه‌ی کپیِ قبلیِ همین جفت‌کانال ادامه بده
        if watch and from_id == 0 and from_date is None:
            last_id, prev_job = await repo.last_progress(sid, dst_pid)
            if prev_job is not None and last_id > 0:
                start_after = last_id
                notes.append(f"• {cc._title(src)}: از پیامِ #{last_id + 1} (ادامه‌ی کپیِ قبلی)")
        if this_date is not None:
            try:
                found_id = await cc._start_id_by_date(src, this_date, start_after=start_after)
            except Exception as e:
                logger.exception("خطا در پیدا کردنِ مرزِ تاریخ")
                return {"error": "date_search_failed", "detail": f"پیدا کردنِ پیام‌هایِ این تاریخ ({cc._title(src)}) ناموفق بود: {e}"}
            if not found_id:
                notes.append(f"• {cc._title(src)}: از این تاریخ پیامی نبود → رد شد")
                continue
            start_after = int(found_id) - 1
            notes.append(f"• {cc._title(src)}: شروع از {format_from_date(this_date)} (پیامِ #{found_id})")
        total = 0
        try:
            total = int(getattr(await runtime.client.get_messages(src, limit=0), "total", 0) or 0)
            if start_after > 0:
                before = int(
                    getattr(await runtime.client.get_messages(src, max_id=start_after + 1, limit=0), "total", 0) or 0
                )
                if 0 <= before < total:
                    total -= before
        except Exception:
            logger.debug("total شمارش نشد", exc_info=True)

        jobs.append(
            await repo.create_job(
                source_id=sid, source_title=cc._title(src), source_ref=ref or str(sid),
                dest_id=dst_pid, dest_title=cc._title(dst), dest_ref=dst_raw,
                last_id=start_after, total_hint=total, drop_author=drop_author,
                from_date=this_date, watch=watch,
            )
        )

    if not jobs:
        return {"error": "no_jobs", "detail": "هیچ کاری ساخته نشد (هیچ مبدأیی از این تاریخ پیام نداشت).", "notes": notes}

    parent = None
    if len(jobs) > 1:
        parent = await repo.create_job(
            source_id=jobs[0]["source_id"], source_title=f"{len(jobs)} کانالِ مبدأ",
            source_ref=src_raw, dest_id=dst_pid, dest_title=cc._title(dst), dest_ref=dst_raw,
            last_id=0, total_hint=0, drop_author=drop_author, from_date=from_date, watch=watch,
        )
        await repo.set_job_meta(parent["id"], children=",".join(str(j["id"]) for j in jobs))
        await repo.set_status(parent["id"], "running", "")

    for j in jobs:
        cc._spawn(j["id"])
    if parent is not None:
        cc._spawn_coordinator(parent["id"])

    return {"ok": True, "job_id": (parent or jobs[0])["id"], "count": len(jobs), "notes": notes}


async def _guarded_start(src_raw: str, dst_raw: str, parsed: tuple, watch: bool) -> Dict[str, Any]:
    global _STARTING
    try:
        return await _start(src_raw, dst_raw, parsed, watch)
    except Exception as e:  # هر خطای پیش‌بینی‌نشده → پیامِ روشن، نه ۵۰۰
        logger.exception("شروعِ کپی کانال از مینی‌اپ ناموفق بود")
        return {"error": "internal", "detail": f"خطای پیش‌بینی‌نشده: {e!r}"}
    finally:
        _STARTING = False


def _notify_when_done(task: "asyncio.Task") -> None:
    """وقتی شروع بیشتر از START_WAIT_SECONDS طول کشید، نتیجه رو توی Saved Messages خبر بده."""
    _BG.discard(task)
    try:
        res = task.result()
    except Exception:
        return
    cc = _cc()
    if res.get("ok"):
        text = f"▶️ کپی کانال #{res['job_id']} (از مینی‌اپ) شروع شد."
    else:
        text = f"⚠️ شروعِ کپی کانال (از مینی‌اپ) انجام نشد: {res.get('detail') or res.get('error')}"
    t = asyncio.ensure_future(cc._notify(text))
    _BG.add(t)
    t.add_done_callback(_BG.discard)


async def jobs_start(request: web.Request) -> web.Response:
    global _STARTING
    data = await _body(request)

    # ---- اعتبارسنجیِ ورودی ----
    try:
        dest = int(data.get("dest"))
    except (TypeError, ValueError):
        return _err("invalid_dest", 400, "مقصد انتخاب نشده.")
    sources = data.get("sources")
    folder = data.get("folder")
    if folder not in (None, ""):
        try:
            folder = int(folder)
        except (TypeError, ValueError):
            return _err("invalid_folder", 400, "شماره‌ی پوشه نامعتبره.")
        if not (0 <= folder <= 255):
            return _err("invalid_folder", 400, "شماره‌ی پوشه نامعتبره.")
        src_raw = f"پوشه:{folder}"
    else:
        if not isinstance(sources, list) or not sources or len(sources) > MAX_SOURCES:
            return _err("invalid_sources", 400, f"حداقل یک و حداکثر {MAX_SOURCES} کانالِ مبدأ انتخاب کن.")
        try:
            ids = [int(x) for x in sources]
        except (TypeError, ValueError):
            return _err("invalid_sources", 400, "مبدأها نامعتبرن.")
        ids = list(dict.fromkeys(ids))  # حذفِ تکراری با حفظِ ترتیب
        if dest in ids:
            return _err("same_chat", 400, "مبدأ و مقصد یکی‌ان.")
        src_raw = ",".join(str(i) for i in ids)
    for k in ("watch", "with_author"):
        if data.get(k) is not None and not isinstance(data.get(k), bool):
            return _err(f"invalid_{k}", 400)
    watch = bool(data.get("watch"))

    try:
        parsed = parse_start_args(_build_tokens(src_raw, str(dest), data))
    except ValueError as e:
        return _err("invalid_range", 400, str(e))

    if _STARTING:
        return _err("busy", 409, "یک شروعِ دیگر در حالِ انجامه؛ چند ثانیه صبر کن.")
    _STARTING = True
    task = asyncio.ensure_future(_guarded_start(src_raw, str(dest), parsed, watch))
    _BG.add(task)
    try:
        res = await asyncio.wait_for(asyncio.shield(task), START_WAIT_SECONDS)
    except asyncio.TimeoutError:
        # کار در پس‌زمینه ادامه می‌دهد؛ نتیجه در Saved Messages اعلام می‌شود
        task.add_done_callback(_notify_when_done)
        return web.json_response(
            {"pending": True, "detail": "پیدا کردنِ نقطه‌ی شروع طول کشید؛ در پس‌زمینه ادامه داره و نتیجه توی Saved Messages میاد."},
            status=202,
        )
    _BG.discard(task)
    if res.get("ok"):
        return web.json_response(res)
    status = 409 if res.get("error") == "busy" else 400
    return web.json_response(res, status=status)


# ---------------------------------------------------------------------------
# توقف / ادامه / حذف
# ---------------------------------------------------------------------------
async def job_stop(request: web.Request) -> web.Response:
    cc, repo = _cc(), _repo()
    jid = _int_id(request)
    if jid not in cc._TASKS:
        return _err("not_running", 409, f"کار #{jid} الان در حالِ اجرا نیست.")
    ids = [jid]
    job = await repo.get_job(jid)
    if job and job.get("children"):  # کارِ گروهی: بچه‌ها هم باید متوقف بشن، نه فقط سازمان‌دهنده
        ids += [int(x) for x in str(job["children"]).split(",") if x.strip().isdigit()]
    for i in ids:
        ev = cc._STOP.get(i)
        if ev is not None:
            ev.set()
    return web.json_response({"ok": True})


async def job_resume(request: web.Request) -> web.Response:
    cc, repo = _cc(), _repo()
    jid = _int_id(request)
    job = await repo.get_job(jid)
    if not job:
        return _err("not_found", 404, "کاری با این شماره نیست.")

    busy = cc._running_id()
    if busy is not None and busy != job["id"]:
        return _err("busy", 409, "یک کپی در حالِ اجراست؛ همزمان فقط یکی مجازه.")

    if job.get("children"):
        kids = await repo.list_children(job["id"])
        pending = [k for k in kids if k["status"] != "watching"]
        if not pending:
            return web.json_response({"ok": True, "message": "این کار در حالتِ «از این به بعد» فعاله و پیام‌های تازه رو خودش می‌گیره."})
        for k in pending:
            await repo.set_status(k["id"], "running", "")
            cc._spawn(k["id"])
        if job["status"] != "running" or job["id"] not in cc._TASKS:
            await repo.set_status(job["id"], "running", "")
            cc._spawn_coordinator(job["id"])
        return web.json_response({"ok": True, "message": f"{len(pending)} کانال از پیامِ آخرشون به بعد ادامه می‌دن."})

    if job["status"] == "watching" and job["id"] in cc._TASKS:
        return web.json_response({"ok": True, "message": "این کار از قبل در حالتِ «از این به بعد» فعاله."})

    await repo.set_status(job["id"], "running", "")
    cc._spawn(job["id"])
    tail = "پیام‌های تازه‌ی بعدش کپی می‌شن" if job["status"] == "done" else "ادامه‌ی کپی از همون‌جا"
    return web.json_response({"ok": True, "message": f"از پیامِ #{job['last_id'] + 1} به بعد ادامه پیدا کرد ({tail})."})


async def job_delete(request: web.Request) -> web.Response:
    cc, repo = _cc(), _repo()
    jid = _int_id(request)
    job = await repo.get_job(jid)
    if not job:
        return _err("not_found", 404, "کاری با این شماره نیست.")
    kids = await repo.list_children(jid) if job.get("children") else []
    if jid in cc._TASKS or any(k["id"] in cc._TASKS for k in kids):
        return _err("running", 409, "این کار در حالِ اجراست؛ اول متوقفش کن.")
    for k in kids:
        await repo.delete_job(k["id"])
    ok = await repo.delete_job(jid)
    return web.json_response({"ok": bool(ok)})


# ---------------------------------------------------------------------------
def register(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/channelcopy", jobs_get)
    r.add_get("/api/channelcopy/find", find_get)
    r.add_get("/api/channelcopy/folders", folders_get)
    r.add_post("/api/channelcopy/start", jobs_start)
    r.add_post("/api/channelcopy/{id}/stop", job_stop)
    r.add_post("/api/channelcopy/{id}/resume", job_resume)
    r.add_delete("/api/channelcopy/{id}", job_delete)
