"""مینی‌اپ تلگرام (Telegram Mini App) برای سلف‌بات.

یک وب‌سرور کوچک (aiohttp) که:
  • فایل miniapp/index.html رو سرو می‌کنه،
  • API می‌ده: دستورها، وضعیت، تنظیمات، کارها، یادداشت‌ها، یادآورها، هشدار قیمت، آمار و چتِ AI،
  • فقط به «صاحب اکانت» جواب می‌ده: initData که تلگرام به مینی‌اپ می‌ده با
    BOT_TOKEN اعتبارسنجی می‌شه و user.id باید با runtime.SELF_ID برابر باشه،
  • اگه آدرس عمومی مشخص باشه، دکمه‌ی منوی بات کمکی رو روی مینی‌اپ تنظیم می‌کنه.

متغیرهای محیطی (همه اختیاری، جز BOT_TOKEN که از قبل لازمه):
  MINIAPP_ENABLED=0     → خاموش‌کردنِ کامل
  MINIAPP_URL           → آدرس https عمومی (پیش‌فرض: https://$RAILWAY_PUBLIC_DOMAIN)
  PORT                  → پورتِ وب‌سرور (Railway خودش ست می‌کنه؛ پیش‌فرض 8080)
"""

import hashlib
import hmac
import json
import logging
import os
import datetime as dt
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web

from . import config, runtime

logger = logging.getLogger("selfbot.miniapp")

STATIC_DIR = Path(__file__).resolve().parent.parent / "miniapp"
try:
    # initData قدیمی‌تر از این مقدار قبول نیست (پیش‌فرض ۲۴ ساعت؛ با MINIAPP_INITDATA_MAX_AGE قابل‌تغییر)
    INIT_DATA_MAX_AGE = max(300, int(os.getenv("MINIAPP_INITDATA_MAX_AGE", str(24 * 3600))))
except ValueError:
    INIT_DATA_MAX_AGE = 24 * 3600

_SERVICE_NAMES = {
    "telegram": "Telegram",
    "postgresql": "PostgreSQL",
    "ai": "هوش مصنوعی",
}

_commands_cache: Optional[List[Dict[str, Any]]] = None


# ---------------------------------------------------------------------------
# اعتبارسنجی initData (طبق مستندات رسمی Telegram Mini Apps)
# ---------------------------------------------------------------------------
def validate_init_data(
    init_data: str, bot_token: str, max_age: int = INIT_DATA_MAX_AGE
) -> Optional[Dict[str, Any]]:
    """اگه initData معتبر باشه اطلاعات user رو برمی‌گردونه، وگرنه None."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        return None

    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except ValueError:
        return None
    now = time.time()
    if now - auth_date > max_age or auth_date - now > 300:  # منقضی، یا تاریخِ آینده (ساختگی)
        return None

    try:
        user = json.loads(pairs.get("user", "{}"))
    except ValueError:
        return None
    return user if isinstance(user, dict) and "id" in user else None


@web.middleware
async def _auth_middleware(request: web.Request, handler):
    if request.path.startswith("/api/"):
        user = validate_init_data(
            request.headers.get("X-Init-Data", ""), config.BOT_TOKEN
        )
        if user is None:
            return web.json_response({"error": "unauthorized"}, status=401)
        if runtime.SELF_ID is None or user.get("id") != runtime.SELF_ID:
            return web.json_response({"error": "forbidden"}, status=403)
        request["tg_user"] = user
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception:
        logger.exception("خطا در %s %s", request.method, request.path)
        return web.json_response({"error": "server_error"}, status=500)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def _parse_command(raw: str) -> Dict[str, str]:
    """«`.ترجمه` `<زبان> <متن>` — ترجمه» → {cmd, args, desc}"""
    clean = raw.replace("`", "")
    left, _, desc = clean.partition(" — ")
    cmd, _, args = left.strip().partition(" ")
    return {"cmd": cmd, "args": args.strip(), "desc": desc.strip()}


def _build_commands() -> List[Dict[str, Any]]:
    from .handlers import panel  # import تنبل: جلوگیری از import حلقوی

    by_key = {c["key"]: c for c in panel.CATEGORIES}
    groups: List[Dict[str, Any]] = []
    for g in panel.V2_GROUPS:
        items: List[Dict[str, str]] = []
        for cat_key in g["cats"]:
            cat = by_key.get(cat_key)
            if not cat:
                continue
            for raw in cat["commands"]:
                item = _parse_command(raw)
                item["section"] = cat["title"]
                items.append(item)
        groups.append(
            {"key": g["key"], "emoji": g["emoji"], "title": g["title"], "items": items}
        )
    return groups


async def _commands_handler(request: web.Request) -> web.Response:
    global _commands_cache
    if _commands_cache is None:
        _commands_cache = _build_commands()
    return web.json_response({"prefix": config.PREFIX, "groups": _commands_cache})


async def _status_handler(request: web.Request) -> web.Response:
    from . import health

    report = await health.get_health_report()
    services = []
    for key, ok in report["status"].items():
        services.append(
            {
                "key": key,
                "name": _SERVICE_NAMES.get(key)
                or health.WORKER_DISPLAY_NAMES.get(key, key),
                "ok": bool(ok),
                "kind": "service" if key in _SERVICE_NAMES else "worker",
            }
        )
    return web.json_response(
        {
            "summary": report["summary"],
            "uptime": report["uptime"],
            "services": services,
            "bot": runtime.BOT_USERNAME,
            "timestamp": report["timestamp"],
        }
    )



# ---------------------------------------------------------------------------
# ابزارهای کمکی
# ---------------------------------------------------------------------------
def _iso(d: Optional[dt.datetime]) -> Optional[str]:
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).isoformat()


def _parse_iso(value: Any) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        d = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise web.HTTPBadRequest(text=json.dumps({"error": "bad_date"}), content_type="application/json")
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


async def _body(request: web.Request) -> Dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        data = None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "bad_body"}), content_type="application/json")
    return data


def _bad(msg: str, status: int = 400) -> web.Response:
    return web.json_response({"error": msg}, status=status)


def _int_id(request: web.Request, name: str = "id") -> int:
    try:
        return int(request.match_info[name])
    except (KeyError, ValueError):
        raise web.HTTPBadRequest(text=json.dumps({"error": "bad_id"}), content_type="application/json")


# ---------------------------------------------------------------------------
# تنظیمات (سوییچ‌های واقعیِ سلف‌بات)
# ---------------------------------------------------------------------------
async def _settings_get(request: web.Request) -> web.Response:
    from .handlers import settings_center as sc

    live = sc.live_status()
    items = [
        {"key": k, "label": label, "enabled": bool(live.get(k))}
        for k, label in sc.SETTINGS_KEYS.items()
    ]
    return web.json_response({"items": items})


async def _settings_set(request: web.Request) -> web.Response:
    from .handlers import settings_center as sc

    data = await _body(request)
    key, enabled = data.get("key"), data.get("enabled")
    if key not in sc.SETTINGS_KEYS or not isinstance(enabled, bool):
        return _bad("invalid_setting")
    await sc.apply_setting(key, enabled)
    return web.json_response({"key": key, "enabled": bool(sc.live_status().get(key))})


# ---------------------------------------------------------------------------
# کارها (Task Manager)
# ---------------------------------------------------------------------------
def _task_json(t: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": t["id"], "text": t["text"], "due": _iso(t.get("due_at")),
        "priority": t.get("priority", 0), "done": bool(t.get("done")),
    }


async def _tasks_get(request: web.Request) -> web.Response:
    from .repositories import tasks_repo

    open_t = await tasks_repo.list_tasks(done=False, limit=200)
    done_t = await tasks_repo.list_tasks(done=True, limit=50)
    return web.json_response({"open": [_task_json(t) for t in open_t],
                              "done": [_task_json(t) for t in done_t]})


async def _tasks_add(request: web.Request) -> web.Response:
    from .repositories import tasks_repo

    data = await _body(request)
    text = str(data.get("text", "")).strip()
    if not text or len(text) > 500:
        return _bad("invalid_text")
    prio = 1 if data.get("priority") else 0
    t = await tasks_repo.add_task(text, due_at=_parse_iso(data.get("due")), priority=prio)
    return web.json_response(_task_json(t))


async def _tasks_toggle(request: web.Request) -> web.Response:
    from .repositories import tasks_repo

    task_id = _int_id(request)
    data = await _body(request)
    ok = await tasks_repo.set_done(task_id, bool(data.get("done", True)))
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


async def _tasks_delete(request: web.Request) -> web.Response:
    from .repositories import tasks_repo

    ok = await tasks_repo.delete_task(_int_id(request))
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


# ---------------------------------------------------------------------------
# یادداشت‌ها
# ---------------------------------------------------------------------------
async def _notes_get(request: web.Request) -> web.Response:
    from .storage.notes_store import load_notes

    notes = await load_notes()
    return web.json_response({"items": [{"key": k, "text": v} for k, v in notes.items()]})


async def _notes_save(request: web.Request) -> web.Response:
    from .storage.notes_store import save_note

    data = await _body(request)
    key = "_".join(str(data.get("key", "")).split())[:64]  # بدون فاصله (مثل دستور .یادداشت)
    text = str(data.get("text", "")).strip()
    if not key or not text or len(text) > 4000:
        return _bad("invalid_note")
    await save_note(key, text)
    return web.json_response({"ok": True, "key": key})


async def _notes_delete(request: web.Request) -> web.Response:
    from .storage.notes_store import delete_note

    ok = await delete_note(request.match_info["key"])
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


# ---------------------------------------------------------------------------
# یادآورها و پیام‌های زمان‌بندی‌شده
# ---------------------------------------------------------------------------
async def _reminders_get(request: web.Request) -> web.Response:
    from .storage import scheduler_store

    jobs = (await scheduler_store.list_jobs("reminder")) + (await scheduler_store.list_jobs("schedule"))
    jobs.sort(key=lambda j: j.run_at)
    return web.json_response({"items": [
        {"id": j.id, "text": j.text, "run_at": _iso(j.run_at), "kind": j.kind} for j in jobs
    ]})


async def _reminders_add(request: web.Request) -> web.Response:
    from .storage import scheduler_store

    data = await _body(request)
    text = str(data.get("text", "")).strip()
    run_at = _parse_iso(data.get("run_at"))
    if not text or len(text) > 1000 or run_at is None:
        return _bad("invalid_reminder")
    if run_at <= dt.datetime.now(dt.timezone.utc):
        return _bad("time_in_past")
    chat_id, kind = runtime.SELF_ID, "reminder"
    if data.get("chat_id") not in (None, "", runtime.SELF_ID):
        try:
            chat_id, kind = int(data["chat_id"]), "schedule"
        except (TypeError, ValueError):
            return _bad("invalid_chat")
    job = await scheduler_store.create_job(chat_id, text, run_at, kind)
    return web.json_response({"id": job.id, "run_at": _iso(job.run_at)})


async def _reminders_delete(request: web.Request) -> web.Response:
    from .storage import scheduler_store

    ok = await scheduler_store.delete_job(_int_id(request))
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


# ---------------------------------------------------------------------------
# هشدارهای قیمت
# ---------------------------------------------------------------------------
async def _alerts_get(request: web.Request) -> web.Response:
    from .repositories import price_alert_repo

    alerts = await price_alert_repo.list_all_untriggered()
    return web.json_response({"items": [
        {"id": a.id, "label": a.item_label, "direction": a.direction, "target": a.target_price}
        for a in alerts
    ]})


async def _alerts_delete(request: web.Request) -> web.Response:
    from .repositories import price_alert_repo

    alert_id = _int_id(request)
    for a in await price_alert_repo.list_all_untriggered():
        if a.id == alert_id:
            ok = await price_alert_repo.remove_alert(a.chat_id, alert_id)
            return web.json_response({"ok": bool(ok)})
    return web.json_response({"ok": False}, status=404)


# ---------------------------------------------------------------------------
# آمار
# ---------------------------------------------------------------------------
async def _stats_get(request: web.Request) -> web.Response:
    from .storage.stats_store import STATS

    top_cmds = sorted(STATS["commands_by_name"].items(), key=lambda kv: kv[1], reverse=True)[:8]
    chats = sorted(STATS["per_chat"].items(),
                   key=lambda kv: kv[1]["messages"] + kv[1]["commands"], reverse=True)[:8]
    return web.json_response({
        "commands_total": STATS.get("commands_total", 0),
        "messages_total": STATS.get("messages_total", 0),
        "errors": STATS.get("errors", 0),
        "autopost_ok": STATS.get("autopost_ok", 0),
        "autopost_fail": STATS.get("autopost_fail", 0),
        "top_commands": [{"name": n, "count": c} for n, c in top_cmds],
        "top_chats": [
            {"title": info.get("title") or str(cid), "messages": info["messages"], "commands": info["commands"]}
            for cid, info in chats
        ],
    })


# ---------------------------------------------------------------------------
# نمای کلی (صفحه‌ی اصلی)
# ---------------------------------------------------------------------------
async def _overview_get(request: web.Request) -> web.Response:
    from .handlers import settings_center as sc
    from .repositories import tasks_repo, price_alert_repo
    from .storage import scheduler_store
    from .storage.notes_store import load_notes
    from .storage.stats_store import STATS

    open_tasks = await tasks_repo.list_tasks(done=False, limit=500)
    now = dt.datetime.now(dt.timezone.utc)
    overdue = sum(
        1 for t in open_tasks
        if t.get("due_at") and (t["due_at"] if t["due_at"].tzinfo else t["due_at"].replace(tzinfo=dt.timezone.utc)) < now
    )
    reminders = await scheduler_store.list_jobs("reminder")
    nxt = min((j for j in reminders if j.run_at), key=lambda j: j.run_at, default=None)
    live = sc.live_status()
    return web.json_response({
        "tasks_open": len(open_tasks),
        "tasks_overdue": overdue,
        "notes": len(await load_notes()),
        "reminders": len(reminders),
        "next_reminder": {"text": nxt.text, "run_at": _iso(nxt.run_at)} if nxt else None,
        "alerts": len(await price_alert_repo.list_all_untriggered()),
        "settings_on": sum(1 for v in live.values() if v),
        "settings_total": len(live),
        "commands_total": STATS.get("commands_total", 0),
        "messages_total": STATS.get("messages_total", 0),
    })


# ---------------------------------------------------------------------------
# چتِ هوش مصنوعی
# ---------------------------------------------------------------------------
_AI_SYSTEM = "تو یک دستیار هوشمند و مفید هستی. به زبانِ کاربر (پیش‌فرض فارسی) کوتاه، دقیق و دوستانه جواب بده."


async def _ai_chat(request: web.Request) -> web.Response:
    from .ai import AIDisabledError, AIRequestError, ask_ai

    data = await _body(request)
    raw = data.get("messages")
    if not isinstance(raw, list) or not raw:
        return _bad("invalid_messages")
    msgs = [{"role": "system", "content": _AI_SYSTEM}]
    for m in raw[-12:]:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
            content = str(m.get("content", ""))[:4000]
            if content.strip():
                msgs.append({"role": m["role"], "content": content})
    if len(msgs) < 2 or msgs[-1]["role"] != "user":
        return _bad("invalid_messages")
    try:
        reply = await ask_ai(msgs)
    except AIDisabledError as e:
        return _bad(f"ai_disabled: {e}", 503)
    except AIRequestError as e:
        return _bad(f"ai_error: {e}", 502)
    return web.json_response({"reply": reply or "…"})


async def _index_handler(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(
        STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"}
    )


async def _healthz(request: web.Request) -> web.Response:
    return web.Response(text="ok")


# ---------------------------------------------------------------------------
# راه‌اندازی
# ---------------------------------------------------------------------------
def public_url() -> str:
    url = os.getenv("MINIAPP_URL", "").strip()
    if not url:
        domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
        if domain:
            url = f"https://{domain}"
    return url.rstrip("/")


async def _set_menu_button(url: str) -> None:
    """دکمه‌ی منوی چتِ بات کمکی رو روی مینی‌اپ می‌ذاره (Bot API: setChatMenuButton)."""
    payload = {
        "menu_button": {
            "type": "web_app",
            "text": "🧩 مینی‌اپ",
            "web_app": {"url": url},
        }
    }
    api = f"https://api.telegram.org/bot{config.BOT_TOKEN}/setChatMenuButton"
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(api, json=payload) as resp:
                data = await resp.json()
        if data.get("ok"):
            logger.info("دکمه‌ی منوی مینی‌اپ تنظیم شد: %s", url)
        else:
            logger.warning("setChatMenuButton ناموفق بود: %s", data.get("description"))
    except Exception:
        logger.exception("تنظیم دکمه‌ی منوی مینی‌اپ شکست خورد")


async def start_miniapp_server() -> Optional[web.AppRunner]:
    """وب‌سرور مینی‌اپ رو بالا میاره. هر خطایی فقط لاگ می‌شه و سلف‌بات رو متوقف نمی‌کنه."""
    if os.getenv("MINIAPP_ENABLED", "1") == "0":
        logger.info("مینی‌اپ با MINIAPP_ENABLED=0 غیرفعال شده")
        return None
    if not config.BOT_TOKEN:
        logger.info("BOT_TOKEN ست نشده؛ مینی‌اپ بالا نمیاد")
        return None
    if not (STATIC_DIR / "index.html").exists():
        logger.warning("miniapp/index.html پیدا نشد؛ مینی‌اپ بالا نمیاد")
        return None

    try:
        try:
            from . import miniapp_v2

            # ترتیب: guard (بیرونی) → auth → user (rate-limit/nonce/timeout)
            middlewares = [miniapp_v2.guard_middleware, _auth_middleware, miniapp_v2.user_middleware]
        except Exception:
            miniapp_v2 = None
            middlewares = [_auth_middleware]
            logger.exception("لایه‌ی امنیتیِ مینی‌اپ (v2) بارگذاری نشد؛ فقط احرازهویتِ پایه فعال است")
        app = web.Application(middlewares=middlewares, client_max_size=26 * 1024 * 1024)
        app.router.add_get("/", _index_handler)
        app.router.add_get("/healthz", _healthz)
        img_dir = STATIC_DIR / "img"
        if img_dir.exists():
            app.router.add_static("/img/", img_dir)
        app.router.add_get("/api/commands", _commands_handler)
        app.router.add_get("/api/status", _status_handler)
        app.router.add_get("/api/overview", _overview_get)
        app.router.add_get("/api/settings", _settings_get)
        app.router.add_post("/api/settings", _settings_set)
        app.router.add_get("/api/tasks", _tasks_get)
        app.router.add_post("/api/tasks", _tasks_add)
        app.router.add_post("/api/tasks/{id}/done", _tasks_toggle)
        app.router.add_delete("/api/tasks/{id}", _tasks_delete)
        app.router.add_get("/api/notes", _notes_get)
        app.router.add_post("/api/notes", _notes_save)
        app.router.add_delete("/api/notes/{key}", _notes_delete)
        app.router.add_get("/api/reminders", _reminders_get)
        app.router.add_post("/api/reminders", _reminders_add)
        app.router.add_delete("/api/reminders/{id}", _reminders_delete)
        app.router.add_get("/api/alerts", _alerts_get)
        app.router.add_delete("/api/alerts/{id}", _alerts_delete)
        app.router.add_get("/api/stats", _stats_get)
        app.router.add_post("/api/ai", _ai_chat)
        try:
            from . import miniapp_ext

            miniapp_ext.register(app)
        except Exception:
            logger.exception("بخش‌های تکمیلیِ مینی‌اپ بارگذاری نشد")
        try:
            from . import miniapp_channel_copy

            miniapp_channel_copy.register(app)
        except Exception:
            logger.exception("بخش کپی کانالِ مینی‌اپ بارگذاری نشد")
        try:
            from . import miniapp_fun

            miniapp_fun.register(app)
        except Exception:
            logger.exception("بخش سرگرمیِ مینی‌اپ بارگذاری نشد")
        try:
            from . import miniapp_channel_copy

            miniapp_channel_copy.register(app)
        except Exception:
            logger.exception("بخش «کپی کانال» مینی‌اپ بارگذاری نشد")
        if miniapp_v2 is not None:
            try:
                miniapp_v2.register(app)
            except Exception:
                logger.exception("endpointهای نسخه‌ی ۲ مینی‌اپ بارگذاری نشد")

        runner = web.AppRunner(app)
        await runner.setup()
        port = int(os.getenv("PORT", "8080"))
        await web.TCPSite(runner, "0.0.0.0", port).start()
        logger.info("وب‌سرور مینی‌اپ روی پورت %s بالا اومد", port)
    except Exception:
        logger.exception("بالا آوردن وب‌سرور مینی‌اپ شکست خورد")
        return None

    url = public_url()
    if url.startswith("https://"):
        await _set_menu_button(url)
    else:
        logger.warning(
            "آدرس https عمومی پیدا نشد؛ MINIAPP_URL رو ست کن یا برای سرویس "
            "توی Railway یه Domain بساز تا دکمه‌ی منوی مینی‌اپ تنظیم بشه"
        )
    return runner
