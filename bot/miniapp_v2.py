"""مینی‌اپ نسخه‌ی ۲ — لایه‌ی امنیت + endpointهای جدید (مرکز کنترل).

  • guard_middleware  : (بیرونی) محدودیت شکستِ احرازهویت بر اساس IP، ممیزی، no-store
  • user_middleware   : (داخلی، بعد از احرازهویت) rate-limit هر کاربر، سقف بدنه، timeout، nonce
  • endpointهای جدید  : سیستم، لاگ، اعلان‌ها، تحلیل، جستجو، اتوماسیون، قوانین اعلان، بکاپ، AI، چت‌ها

هیچ منطق کسب‌وکاری تکرار نشده؛ همه‌چیز از repositoryها/سرویس‌های موجود می‌آید.
"""

import asyncio
import datetime as dt
import hashlib
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

from aiohttp import web

from . import config, runtime
from . import miniapp_core as core
from .miniapp import _bad, _body, _int_id, _iso

logger = logging.getLogger("selfbot.miniapp.v2")

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
REQUEST_TIMEOUT = 45.0
MAX_BODY = 256 * 1024
BIG_BODY_PATHS = {"/api/backup/verify": 26 * 1024 * 1024}

RL_GENERAL = (240, 60.0)   # GET در دقیقه برای هر کاربر
RL_MUTATE = (80, 60.0)
RL_HEAVY = (25, 60.0)      # AI / جستجو / ارسال
RL_FAIL = (20, 60.0)       # شکست‌های احرازهویت برای هر IP

_limiter = core.RateLimiter()
_fail = core.RateLimiter()

_SENSITIVE = [
    ("DELETE", re.compile(r"^/api/backup/\d+$")),
    ("POST", re.compile(r"^/api/backup/\d+/restore$")),
    ("DELETE", re.compile(r"^/api/plugins/[^/]+$")),
    ("DELETE", re.compile(r"^/api/chats/-?\d+/messages/\d+$")),
    ("DELETE", re.compile(r"^/api/automation/\d+$")),
    ("DELETE", re.compile(r"^/api/channelcopy/\d+$")),
]
_HEAVY = re.compile(r"^/api/(ai(/.*)?|search|send|chats/-?\d+/messages|channelcopy/start)$")


def _client_ip(request: web.Request) -> str:
    xff = request.headers.get("X-Forwarded-For", "")
    ip = xff.split(",")[0].strip() if xff else (request.remote or "?")
    return ip[:64]


def _json_err(code: str, status: int, **extra) -> web.Response:
    return web.json_response({"error": code, **extra}, status=status)


# ---------------------------------------------------------------------------
# middlewareها
# ---------------------------------------------------------------------------
@web.middleware
async def guard_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    ip = _client_ip(request)
    if _fail.peek(ip, RL_FAIL[1]) >= RL_FAIL[0]:
        return _json_err("rate_limited", 429, retry_after=int(RL_FAIL[1]))
    t0 = time.monotonic()
    status = 500
    try:
        resp = await handler(request)
        status = resp.status
    except web.HTTPException as e:
        status = e.status
        raise
    finally:
        if status in (401, 403):
            _fail.check(ip, 10 ** 6, RL_FAIL[1])  # فقط ضربه ثبت می‌شود؛ سقف را peek اعمال می‌کند
        if request.method in MUTATING or status in (401, 403, 429):
            user = request.get("tg_user") or {}
            core.audit(user.get("id"), request.method, request.path, status, int((time.monotonic() - t0) * 1000))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@web.middleware
async def user_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    uid = int((request.get("tg_user") or {}).get("id", 0))
    method, path = request.method, request.path

    cap = BIG_BODY_PATHS.get(path, MAX_BODY)
    if request.content_length and request.content_length > cap:
        return _json_err("payload_too_large", 413)

    lim = RL_MUTATE if method in MUTATING else RL_GENERAL
    ok, wait = _limiter.check(f"{uid}:{'m' if method in MUTATING else 'g'}", lim[0], lim[1])
    if ok and (method in MUTATING or path.startswith("/api/search")) and _HEAVY.match(path):
        ok, wait = _limiter.check(f"{uid}:heavy", RL_HEAVY[0], RL_HEAVY[1])
    if not ok:
        resp = _json_err("rate_limited", 429, retry_after=wait)
        resp.headers["Retry-After"] = str(wait)
        return resp

    for m, rx in _SENSITIVE:
        if method == m and rx.match(path):
            if not core.NONCES.consume(request.headers.get("X-Nonce", ""), uid):
                return _json_err("nonce_required", 428)
            break

    try:
        return await asyncio.wait_for(handler(request), REQUEST_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning("timeout: %s %s", method, path)
        return _json_err("timeout", 504)


async def _security_headers(request: web.Request, response: web.StreamResponse) -> None:
    h = response.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "no-referrer")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if not request.path.startswith("/api/"):
        h.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors https://web.telegram.org https://*.telegram.org",
        )


async def nonce_get(request: web.Request) -> web.Response:
    uid = int(request["tg_user"]["id"])
    return web.json_response({"nonce": core.NONCES.issue(uid), "ttl": 90})


# ---------------------------------------------------------------------------
# سیستم و لاگ‌ها
# ---------------------------------------------------------------------------
async def system_get(request: web.Request) -> web.Response:
    snap = dict(core.read_system())
    snap["timezone_offset"] = config.TIMEZONE_OFFSET
    snap["bot"] = runtime.BOT_USERNAME
    snap["telegram_connected"] = bool(runtime.client and runtime.client.is_connected())
    return web.json_response(snap)


async def logs_get(request: web.Request) -> web.Response:
    q = request.query
    try:
        limit = int(q.get("limit", "100"))
    except ValueError:
        return _bad("bad_limit")
    items = core.LOG_BUFFER.query(q.get("level", ""), q.get("q", "")[:80], limit)
    return web.json_response({"items": items})


async def audit_get(request: web.Request) -> web.Response:
    return web.json_response({"items": list(reversed(core.AUDIT))[:100]})


# ---------------------------------------------------------------------------
# اعلان‌ها (فیدِ واقعی از سلامت سرویس‌ها، خطاهای اخیر، کارهای عقب‌افتاده، یادآورها)
# ---------------------------------------------------------------------------
_notif_cache: tuple = (0.0, [])


async def notifications_get(request: web.Request) -> web.Response:
    global _notif_cache
    if time.monotonic() - _notif_cache[0] < 15:
        return web.json_response({"items": _notif_cache[1]})
    from . import health
    from .repositories import tasks_repo
    from .storage import scheduler_store

    now = time.time()
    items: List[Dict[str, Any]] = []
    try:
        rep = await health.get_health_report()
        for key, ok in rep["status"].items():
            if not ok:
                name = health.WORKER_DISPLAY_NAMES.get(key, key)
                items.append({"id": f"health:{key}", "severity": "error", "title": f"{name} ناسالم است",
                              "detail": "بخش وضعیت سیستم را ببین", "ts": now, "go": "status"})
    except Exception:
        logger.exception("notifications: health")
    try:
        od = await tasks_repo.overdue_count()
        if od:
            items.append({"id": "tasks:overdue", "severity": "warn", "title": f"{od} کارِ عقب‌افتاده",
                          "detail": "موعد این کارها گذشته", "ts": now, "go": "tasks"})
    except Exception:
        logger.exception("notifications: tasks")
    try:
        soon = [j for j in await scheduler_store.list_jobs("reminder") if j.run_at]
        for j in soon:
            ra = j.run_at if j.run_at.tzinfo else j.run_at.replace(tzinfo=dt.timezone.utc)
            if 0 <= ra.timestamp() - now <= 3600:
                items.append({"id": f"rem:{j.id}", "severity": "info", "title": "یادآور تا یک ساعت دیگر",
                              "detail": j.text[:80], "ts": ra.timestamp() - 3600 + 1, "go": "reminders"})
    except Exception:
        logger.exception("notifications: reminders")
    for r in core.LOG_BUFFER.query("ERROR", "", 8):
        if now - r["ts"] < 86400:
            items.append({"id": f"log:{int(r['ts']*1000)}", "severity": "error", "title": "خطای سیستمی",
                          "detail": r["msg"][:140], "ts": r["ts"], "go": "monitor"})
    from . import ai as ai_mod
    u = ai_mod.USAGE
    if u.get("last_error") and u.get("last_error_at") and now - u["last_error_at"] < 86400:
        items.append({"id": f"ai:{int(u['last_error_at'])}", "severity": "warn", "title": "خطای سرویس هوش مصنوعی",
                      "detail": u["last_error"][:140], "ts": u["last_error_at"], "go": "prefs"})
    items.sort(key=lambda x: x["ts"], reverse=True)
    _notif_cache = (time.monotonic(), items[:30])
    return web.json_response({"items": items[:30]})


# ---------------------------------------------------------------------------
# تحلیل و گزارش
# ---------------------------------------------------------------------------
async def _safe(coro, default=None):
    try:
        return await coro
    except Exception:
        logger.exception("analytics section failed")
        return default


async def analytics_get(request: web.Request) -> web.Response:
    from . import ai as ai_mod
    from . import automation_engine
    from .repositories import ai_memory_repo, automation_repo, message_index_repo, tasks_repo
    from .storage.stats_store import STATS

    try:
        days = max(1, min(int(request.query.get("days", "14")), 90))
    except ValueError:
        return _bad("bad_days")

    daily = await _safe(message_index_repo.daily_counts(days), [])
    by_date = dict(daily)
    today = dt.datetime.now(dt.timezone.utc).date()
    series = []
    for i in range(days - 1, -1, -1):
        d = (today - dt.timedelta(days=i)).isoformat()
        series.append({"date": d, "count": by_date.get(d, 0)})

    open_t = await _safe(tasks_repo.list_tasks(done=False, limit=500), [])
    done_t = await _safe(tasks_repo.list_tasks(done=True, limit=500), [])
    rules = await _safe(automation_repo.get_rules(enabled_only=False), [])
    first, last = (await _safe(message_index_repo.date_range(), (None, None))) or (None, None)
    top = await _safe(message_index_repo.top_chats(8), [])
    exec_log = list(automation_engine.EXEC_LOG)
    top_cmds = sorted(STATS["commands_by_name"].items(), key=lambda kv: kv[1], reverse=True)[:8]

    return web.json_response({
        "days": days,
        "messages_daily": series,
        "index": {
            "total": await _safe(message_index_repo.count_all(), 0),
            "embedded": await _safe(message_index_repo.count_embedded(), 0),
            "first": _iso(first), "last": _iso(last),
            "top_chats": [{"id": c, "title": t or str(c), "count": n} for c, t, n in (top or [])],
        },
        "bot": {
            "commands_total": STATS.get("commands_total", 0), "messages_total": STATS.get("messages_total", 0),
            "errors": STATS.get("errors", 0), "autopost_ok": STATS.get("autopost_ok", 0),
            "autopost_fail": STATS.get("autopost_fail", 0),
            "top_commands": [{"name": n, "count": c} for n, c in top_cmds],
        },
        "tasks": {"open": len(open_t or []), "done": len(done_t or [])},
        "automation": {
            "rules": len(rules or []), "enabled": sum(1 for r in (rules or []) if r.enabled),
            "runs": len(exec_log), "failed": sum(1 for e in exec_log if not e["ok"]),
        },
        "memory": await _safe(ai_memory_repo.get_stats(), {}),
        "ai": {k: v for k, v in ai_mod.USAGE.items()},
        "log_errors": sum(1 for r in core.LOG_BUFFER.records if r["level"] in ("ERROR", "CRITICAL")),
    })


# ---------------------------------------------------------------------------
# جستجوی سراسری
# ---------------------------------------------------------------------------
_SEARCH_TYPES = ("tasks", "notes", "memories", "commands", "rules", "messages", "logs", "chats")
_dialogs_cache: tuple = (0.0, [])
_dialogs_lock = asyncio.Lock()


async def _dialogs(limit: int = 400) -> List[Dict[str, Any]]:
    """لیست چت‌ها با کش ۲۰ ثانیه‌ای؛ قفل جلوی هجوم درخواست‌های هم‌زمان را می‌گیرد."""
    global _dialogs_cache
    async with _dialogs_lock:
        if time.monotonic() - _dialogs_cache[0] < 20 and _dialogs_cache[1]:
            return _dialogs_cache[1]
        out = []
        async for d in runtime.client.iter_dialogs(limit=limit):
            if d.is_group:
                t = "group"
            elif d.is_channel:
                t = "channel"
            elif d.is_user:
                t = "user"
            else:
                continue
            ent = d.entity
            out.append({
                "id": d.id, "title": d.name or str(d.id), "type": t, "unread": d.unread_count or 0,
                "pinned": bool(d.pinned), "date": _iso(d.date),
                "username": getattr(ent, "username", None), "bot": bool(getattr(ent, "bot", False)),
            })
        _dialogs_cache = (time.monotonic(), out)
        return out


def _has(q: str, *fields: Any) -> bool:
    return any(q in str(f or "").lower() for f in fields)


async def search_get(request: web.Request) -> web.Response:
    from .miniapp import _build_commands
    from .repositories import ai_memory_repo, automation_repo, message_index_repo, tasks_repo
    from .semantic_search import normalize_text
    from .storage.notes_store import load_notes

    q = request.query.get("q", "").strip()[:80]
    if len(q) < 2:
        return _bad("query_too_short")
    ql = q.lower()
    only = request.query.get("type", "")
    if only and only not in _SEARCH_TYPES:
        return _bad("bad_type")
    try:
        limit = max(1, min(int(request.query.get("limit", "6" if not only else "30")), 50))
        offset = max(0, int(request.query.get("offset", "0"))) if only else 0
    except ValueError:
        return _bad("bad_paging")
    want = [only] if only else list(_SEARCH_TYPES)
    res: Dict[str, Any] = {}

    async def run(name, fn):
        if name not in want:
            return
        try:
            res[name] = await fn()
        except Exception:
            logger.exception("search %s failed", name)
            res[name] = {"items": [], "error": True}

    def page(items):
        return {"items": items[offset:offset + limit], "total": len(items)}

    async def f_tasks():
        allt = (await tasks_repo.list_tasks(done=False, limit=500)) + (await tasks_repo.list_tasks(done=True, limit=200))
        return page([{"id": t["id"], "text": t["text"], "done": bool(t.get("done"))} for t in allt if _has(ql, t["text"])])

    async def f_notes():
        n = await load_notes()
        return page([{"key": k, "text": v[:200]} for k, v in n.items() if _has(ql, k, v)])

    async def f_memories():
        found = await ai_memory_repo.search_memories(q)
        flat = [{"id": m.id, "category": c, "key": m.key, "value": m.value[:200]} for c, ms in found.items() for m in ms]
        return page(flat)

    async def f_commands():
        items = [i for g in _build_commands() for i in g["items"] if _has(ql, i["cmd"], i["desc"])]
        return page(items)

    async def f_rules():
        rs = await automation_repo.get_rules(enabled_only=False)
        return page([{"id": r.id, "name": r.name, "event": r.event_type, "action": r.action_type, "enabled": r.enabled}
                     for r in rs if _has(ql, r.name, r.action_value, r.condition)])

    async def f_messages():
        toks = [t for t in normalize_text(q).split() if t][:6]
        rows = await message_index_repo.lexical_candidates(toks, limit=offset + limit)
        return {"items": [{"chat_id": m.chat_id, "message_id": m.message_id, "chat": m.chat_title or str(m.chat_id),
                           "text": (m.text or "")[:240], "date": _iso(m.date)} for m in rows[offset:offset + limit]],
                "total": None}

    async def f_logs():
        return page(core.LOG_BUFFER.query("", q, 300))

    async def f_chats():
        return page([d for d in await _dialogs() if _has(ql, d["title"], d["username"])])

    await asyncio.gather(*(run(n, f) for n, f in [
        ("tasks", f_tasks), ("notes", f_notes), ("memories", f_memories), ("commands", f_commands),
        ("rules", f_rules), ("messages", f_messages), ("logs", f_logs), ("chats", f_chats)]))
    return web.json_response({"q": q, "results": res})


# ---------------------------------------------------------------------------
# اتوماسیون
# ---------------------------------------------------------------------------
EVENTS = ["message", "schedule", "command", "user_join", "user_leave"]
LIVE_EVENTS = ["message"]  # فقط همین رویداد واقعاً از منبعش trigger می‌شود (طبق handlers/automation.py)
ACTIONS = ["reply", "ai", "note", "schedule", "notify", "guard", "backup", "autopost"]
NEEDS_VALUE = {"reply", "ai", "note", "schedule", "notify", "guard"}
_COND_KW = re.compile(r"^[^\n]{1,100} in message$")
_COND_EQ = re.compile(r"^(sender_id|chat_id) == -?\d{1,20}$")
_GUARD_VAL = re.compile(r"^(link|porn|spam|profanity):(on|off)$")


def _rule_json(r) -> Dict[str, Any]:
    return {"id": r.id, "name": r.name, "enabled": bool(r.enabled), "event_type": r.event_type,
            "event_value": r.event_value, "condition": r.condition, "action_type": r.action_type,
            "action_value": r.action_value, "priority": r.priority, "live": r.event_type in LIVE_EVENTS,
            "created_at": _iso(getattr(r, "created_at", None))}


def _validate_rule(d: Dict[str, Any], partial: bool = False) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if "name" in d or not partial:
        name = str(d.get("name", "")).strip()
        if not name or len(name) > 64:
            raise ValueError("invalid_name")
        out["name"] = name
    if "event_type" in d or not partial:
        if d.get("event_type") not in EVENTS:
            raise ValueError("invalid_event")
        out["event_type"] = d["event_type"]
    if "action_type" in d or not partial:
        if d.get("action_type") not in ACTIONS:
            raise ValueError("invalid_action")
        out["action_type"] = d["action_type"]
    if "action_value" in d or not partial:
        val = str(d.get("action_value", "") or "").strip()
        if len(val) > 1000:
            raise ValueError("invalid_value")
        out["action_value"] = val
    if "condition" in d:
        c = str(d.get("condition") or "").strip()
        if c and not (_COND_KW.match(c) or _COND_EQ.match(c)):
            raise ValueError("invalid_condition")
        out["condition"] = c or None
    if "priority" in d:
        try:
            out["priority"] = max(-100, min(100, int(d["priority"])))
        except (TypeError, ValueError):
            raise ValueError("invalid_priority")
    if "enabled" in d:
        if not isinstance(d["enabled"], bool):
            raise ValueError("invalid_enabled")
        out["enabled"] = d["enabled"]
    at, val = out.get("action_type"), out.get("action_value")
    if at is not None and val is not None:
        if at in NEEDS_VALUE and not val:
            raise ValueError("value_required")
        if at == "guard" and not _GUARD_VAL.match(val):
            raise ValueError("invalid_guard_value")
    return out


async def automation_get(request: web.Request) -> web.Response:
    from .repositories import automation_repo

    rules = await automation_repo.get_rules(enabled_only=False)
    return web.json_response({"items": [_rule_json(r) for r in rules],
                              "meta": {"events": EVENTS, "live_events": LIVE_EVENTS, "actions": ACTIONS,
                                       "needs_value": sorted(NEEDS_VALUE), "cooldown_s": 5}})


async def automation_add(request: web.Request) -> web.Response:
    from .repositories import automation_repo

    try:
        v = _validate_rule(await _body(request))
    except ValueError as e:
        return _bad(str(e))
    if len(await automation_repo.get_rules(enabled_only=False)) >= 200:
        return _bad("too_many_rules")
    rule = await automation_repo.create_rule(
        name=v["name"], event_type=v["event_type"], action_type=v["action_type"], action_value=v["action_value"],
        condition=v.get("condition"), priority=v.get("priority", 0), enabled=v.get("enabled", True))
    return web.json_response(_rule_json(rule))


async def automation_update(request: web.Request) -> web.Response:
    from .repositories import automation_repo

    rid = _int_id(request)
    cur = await automation_repo.get_rule(rid)
    if cur is None:
        return _bad("not_found", 404)
    data = await _body(request)
    merged = {"name": cur.name, "event_type": cur.event_type, "action_type": cur.action_type,
              "action_value": cur.action_value, **data}
    try:
        v = _validate_rule(merged, partial=True)
    except ValueError as e:
        return _bad(str(e))
    rule = await automation_repo.update_rule(rid, **v)
    return web.json_response(_rule_json(rule) if rule else {"ok": False})


async def automation_toggle(request: web.Request) -> web.Response:
    from .repositories import automation_repo

    data = await _body(request)
    if not isinstance(data.get("enabled"), bool):
        return _bad("invalid_enabled")
    ok = await automation_repo.toggle_rule(_int_id(request), data["enabled"])
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


async def automation_delete(request: web.Request) -> web.Response:
    from .repositories import automation_repo

    ok = await automation_repo.delete_rule(_int_id(request))
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


async def automation_history(request: web.Request) -> web.Response:
    from . import automation_engine

    return web.json_response({"items": list(reversed(automation_engine.EXEC_LOG))[:100],
                              "note": "فقط در حافظه؛ با ری‌استارت پاک می‌شود"})


# ---------------------------------------------------------------------------
# قوانین اعلان (notification_rules)
# ---------------------------------------------------------------------------
async def notify_rules_get(request: web.Request) -> web.Response:
    from .repositories import notification_repo

    rs = await notification_repo.get_rules(enabled_only=False)
    return web.json_response({"items": [
        {"id": r.id, "name": r.name, "enabled": bool(r.enabled), "trigger_type": r.trigger_type,
         "trigger_value": (r.trigger_value or "")[:200], "action_type": r.action_type} for r in rs]})


async def notify_rules_toggle(request: web.Request) -> web.Response:
    from .repositories import notification_repo

    data = await _body(request)
    if not isinstance(data.get("enabled"), bool):
        return _bad("invalid_enabled")
    ok = await notification_repo.toggle_rule(_int_id(request), data["enabled"])
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


async def notify_rules_delete(request: web.Request) -> web.Response:
    from .repositories import notification_repo

    ok = await notification_repo.delete_rule(_int_id(request))
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


# ---------------------------------------------------------------------------
# بکاپ و بازیابی
# ---------------------------------------------------------------------------
BACKUP_PREFIX = "selfbot_config_backup_"
MAX_BACKUP_BYTES = 25 * 1024 * 1024
SNAPSHOT_KIND = "selfbot_config_backup"
SNAPSHOT_MAX_VERSION = 5


def verify_snapshot(raw: bytes) -> Dict[str, Any]:
    """اعتبارسنجی ساختاری و خلاصه‌ی محتوای بکاپ (بدون هیچ نوشتنی)."""
    info: Dict[str, Any] = {"ok": False, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "problems": []}
    if len(raw) > MAX_BACKUP_BYTES:
        info["problems"].append("file_too_large")
        return info
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        info["problems"].append("not_valid_json")
        return info
    if not isinstance(data, dict):
        info["problems"].append("not_an_object")
        return info
    if data.get("_kind") != SNAPSHOT_KIND:
        info["problems"].append("wrong_kind")
    ver = data.get("_version")
    if not isinstance(ver, int):
        info["problems"].append("missing_version")
    elif ver > SNAPSHOT_MAX_VERSION:
        info["problems"].append("version_too_new")
    if not isinstance(data.get("notes", {}), dict):
        info["problems"].append("bad_notes_section")
    info["version"], info["created_at"] = ver, data.get("created_at")
    info["sections"] = {k: (len(v) if isinstance(v, (list, dict)) else 1) for k, v in data.items() if not k.startswith("_") and k != "created_at"}
    info["ok"] = not info["problems"]
    return info


async def backup_download(request: web.Request) -> web.Response:
    from .handlers.backup import _gather_config_snapshot

    snap = await _gather_config_snapshot()
    body = json.dumps(snap, ensure_ascii=False, indent=2).encode("utf-8")
    name = f"{BACKUP_PREFIX}{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    return web.Response(body=body, content_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})


async def backup_info(request: web.Request) -> web.Response:
    from .handlers.backup import _gather_config_snapshot

    snap = await _gather_config_snapshot()
    raw = json.dumps(snap, ensure_ascii=False).encode("utf-8")
    return web.json_response(verify_snapshot(raw))


async def backup_verify_upload(request: web.Request) -> web.Response:
    raw = await request.read()
    if not raw:
        return _bad("empty_body")
    return web.json_response(verify_snapshot(raw))


async def _backup_messages(limit: int = 300):
    from telethon.tl.types import InputMessagesFilterDocument

    out = []
    async for m in runtime.client.iter_messages("me", limit=limit, filter=InputMessagesFilterDocument):
        f = m.file
        if f and f.name and f.name.startswith(BACKUP_PREFIX):
            out.append(m)
    return out


async def backup_list(request: web.Request) -> web.Response:
    msgs = await _backup_messages()
    return web.json_response({"items": [
        {"id": m.id, "name": m.file.name, "size": m.file.size, "date": _iso(m.date)} for m in msgs]})


async def _load_backup_msg(msg_id: int):
    m = await runtime.client.get_messages("me", ids=msg_id)
    if not m or not m.file or not (m.file.name or "").startswith(BACKUP_PREFIX):
        return None
    if (m.file.size or 0) > MAX_BACKUP_BYTES:
        return None
    return m


async def backup_verify_saved(request: web.Request) -> web.Response:
    m = await _load_backup_msg(_int_id(request))
    if m is None:
        return _bad("not_found", 404)
    raw = await runtime.client.download_media(m, file=bytes)
    return web.json_response(verify_snapshot(raw or b""))


async def backup_delete(request: web.Request) -> web.Response:
    m = await _load_backup_msg(_int_id(request))
    if m is None:
        return _bad("not_found", 404)
    await runtime.client.delete_messages("me", [m.id])
    return web.json_response({"ok": True})


async def backup_restore(request: web.Request) -> web.Response:
    from .handlers.backup import _apply_config_snapshot, send_settings_backup

    data = await _body(request)
    if data.get("confirm") != "RESTORE":
        return _bad("confirmation_required", 400)
    m = await _load_backup_msg(_int_id(request))
    if m is None:
        return _bad("not_found", 404)
    raw = await runtime.client.download_media(m, file=bytes)
    info = verify_snapshot(raw or b"")
    if not info["ok"]:
        return web.json_response({"error": "invalid_backup", "problems": info["problems"]}, status=422)
    # نسخه‌ی ایمنی از وضعیت فعلی، قبل از هر بازنویسی
    await send_settings_backup("🛟 نسخه‌ی ایمنی خودکار پیش از بازیابی از مینی‌اپ")
    applied = await _apply_config_snapshot(json.loads(raw.decode("utf-8")))
    logger.warning("restore from miniapp applied: %s", applied)
    return web.json_response({"ok": True, "applied": applied})


# ---------------------------------------------------------------------------
# هوش مصنوعی: اطلاعات، تست اتصال، چت با پارامتر
# ---------------------------------------------------------------------------
def _ai_models() -> List[str]:
    seen, out = set(), []
    for m in (config.AI_MODEL, config.AI_MODEL_FAST, config.AI_MODEL_CODING, config.AI_MODEL_REASONING):
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out


async def ai_info(request: web.Request) -> web.Response:
    from urllib.parse import urlparse

    from . import ai as ai_mod

    host = urlparse(config.AI_API_BASE).netloc or config.AI_API_BASE
    return web.json_response({
        "configured": bool(config.AI_API_KEY), "provider_host": host, "model": config.AI_MODEL,
        "models": _ai_models(),
        "roles": {"fast": config.AI_MODEL_FAST or None, "coding": config.AI_MODEL_CODING or None,
                  "reasoning": config.AI_MODEL_REASONING or None},
        "max_tokens": config.AI_MAX_TOKENS, "timeout": config.AI_TIMEOUT,
        "embed_model": config.AI_EMBED_MODEL, "audio_configured": bool(config.AI_AUDIO_API_KEY),
        "usage": {k: v for k, v in ai_mod.USAGE.items()},
        "editable": False,
        "note": "تنظیمات AI از متغیرهای محیطی (Railway Variables) خوانده می‌شود و از مینی‌اپ قابل‌تغییر نیست.",
    })


async def ai_test(request: web.Request) -> web.Response:
    from .ai import AIDisabledError, AIRequestError, ask_ai

    t0 = time.monotonic()
    try:
        await ask_ai([{"role": "user", "content": "ping"}], max_tokens=5)
    except AIDisabledError as e:
        return web.json_response({"ok": False, "error": "disabled", "detail": core.scrub(e, 200)})
    except AIRequestError as e:
        return web.json_response({"ok": False, "error": "request_failed", "detail": core.scrub(e, 300)})
    return web.json_response({"ok": True, "latency_ms": int((time.monotonic() - t0) * 1000)})


async def ai_chat(request: web.Request) -> web.Response:
    from .ai import AIDisabledError, AIRequestError, ask_ai

    data = await _body(request)
    raw = data.get("messages")
    if not isinstance(raw, list) or not raw:
        return _bad("invalid_messages")
    system = str(data.get("system") or "تو یک دستیار هوشمند و مفید هستی. به زبانِ کاربر (پیش‌فرض فارسی) کوتاه، دقیق و دوستانه جواب بده.")[:1500]
    msgs = [{"role": "system", "content": system}]
    for m in raw[-20:]:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
            c = str(m.get("content", ""))[:6000]
            if c.strip():
                msgs.append({"role": m["role"], "content": c})
    if len(msgs) < 2 or msgs[-1]["role"] != "user":
        return _bad("invalid_messages")
    model = data.get("model")
    if model is not None and model not in _ai_models():
        return _bad("invalid_model")
    temp = data.get("temperature")
    if temp is not None:
        if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not 0 <= temp <= 2:
            return _bad("invalid_temperature")
    mt = data.get("max_tokens")
    if mt is not None:
        if isinstance(mt, bool) or not isinstance(mt, int) or not 16 <= mt <= 4000:
            return _bad("invalid_max_tokens")
    try:
        reply = await ask_ai(msgs, max_tokens=mt, model_override=model, temperature=temp)
    except AIDisabledError as e:
        return _bad(f"ai_disabled: {core.scrub(e, 200)}", 503)
    except AIRequestError as e:
        return _bad(f"ai_error: {core.scrub(e, 300)}", 502)
    return web.json_response({"reply": reply or "…", "model": model or config.AI_MODEL})


# ---------------------------------------------------------------------------
# مدیریت تلگرام: چت‌ها، پیام‌ها، برچسب/علاقه‌مندی
# ---------------------------------------------------------------------------
_META_KEY = "miniapp_chat_meta"
_meta_lock = asyncio.Lock()


async def _meta_all() -> Dict[str, Any]:
    from .repositories import settings_repo

    data = await settings_repo.get_setting_json(_META_KEY, {})
    return data if isinstance(data, dict) else {}


def _tg_errors(fn):
    async def wrapper(request: web.Request):
        from telethon import errors

        try:
            return await fn(request)
        except errors.FloodWaitError as e:
            return _json_err("flood_wait", 429, retry_after=int(getattr(e, "seconds", 30)))
        except (errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError, errors.MessageAuthorRequiredError,
                errors.UserBannedInChannelError, errors.ChannelPrivateError) as e:
            return _json_err("telegram_forbidden", 403, detail=type(e).__name__)
        except errors.MessageNotModifiedError:
            return _json_err("not_modified", 409)
        except (errors.MessageIdInvalidError, errors.PeerIdInvalidError, ValueError) as e:
            return _json_err("telegram_invalid", 400, detail=type(e).__name__)
        except errors.RPCError as e:
            logger.warning("telegram rpc error: %s", type(e).__name__)
            return _json_err("telegram_error", 502, detail=type(e).__name__)
    wrapper.__name__ = fn.__name__
    return wrapper


def _media_kind(m) -> Optional[str]:
    for attr, name in (("photo", "photo"), ("voice", "voice"), ("video_note", "video_note"), ("video", "video"),
                       ("gif", "gif"), ("sticker", "sticker"), ("audio", "audio"), ("document", "file")):
        if getattr(m, attr, None):
            return name
    return "other" if m.media else None


def _msg_json(m) -> Dict[str, Any]:
    s = getattr(m, "sender", None)
    name = None
    if s is not None:
        name = (" ".join(x for x in (getattr(s, "first_name", None), getattr(s, "last_name", None)) if x)
                or getattr(s, "title", None) or getattr(s, "username", None))
    return {"id": m.id, "date": _iso(m.date), "text": (m.message or "")[:3000], "out": bool(m.out),
            "sender": name, "sender_id": m.sender_id, "media": _media_kind(m), "reply_to": m.reply_to_msg_id,
            "pinned": bool(getattr(m, "pinned", False)), "edited": _iso(getattr(m, "edit_date", None))}


async def chats_get(request: web.Request) -> web.Response:
    q = request.query
    kind, text = q.get("kind", "any"), q.get("q", "").strip().lower()[:80]
    try:
        limit = max(1, min(int(q.get("limit", "40")), 100))
        offset = max(0, int(q.get("offset", "0")))
    except ValueError:
        return _bad("bad_paging")
    meta = await _meta_all()
    items = []
    for d in await _dialogs():
        if kind != "any" and kind != d["type"]:
            continue
        mt = meta.get(str(d["id"]), {})
        if kind == "fav" or q.get("fav") == "1":
            if not mt.get("fav"):
                continue
        if text and not _has(text, d["title"], d["username"], mt.get("label"), mt.get("note")):
            continue
        items.append({**d, "fav": bool(mt.get("fav")), "label": mt.get("label"), "note": mt.get("note")})
    items.sort(key=lambda x: (not x["fav"], not x["pinned"]))  # پایدار: ترتیب زمانی تلگرام حفظ می‌شود
    return web.json_response({"items": items[offset:offset + limit], "total": len(items)})


@_tg_errors
async def chat_info(request: web.Request) -> web.Response:
    cid = int(request.match_info["chat_id"])
    ent = await runtime.client.get_entity(cid)
    meta = (await _meta_all()).get(str(cid), {})
    return web.json_response({
        "id": cid, "title": getattr(ent, "title", None) or " ".join(
            x for x in (getattr(ent, "first_name", None), getattr(ent, "last_name", None)) if x),
        "username": getattr(ent, "username", None), "type": type(ent).__name__,
        "members": getattr(ent, "participants_count", None), "verified": bool(getattr(ent, "verified", False)),
        "fav": bool(meta.get("fav")), "label": meta.get("label"), "note": meta.get("note"),
    })


@_tg_errors
async def messages_get(request: web.Request) -> web.Response:
    cid = int(request.match_info["chat_id"])
    q = request.query
    try:
        limit = max(1, min(int(q.get("limit", "30")), 60))
        before = int(q.get("before", "0"))
    except ValueError:
        return _bad("bad_paging")
    search = q.get("q", "").strip()[:80] or None
    pinned = q.get("pinned") == "1"
    kw: Dict[str, Any] = {"limit": limit, "offset_id": before}
    if search:
        kw["search"] = search
    if pinned:
        from telethon.tl.types import InputMessagesFilterPinned
        kw["filter"] = InputMessagesFilterPinned
    media = q.get("media")
    if media:
        from telethon.tl import types as T
        flt = {"photo": T.InputMessagesFilterPhotos, "video": T.InputMessagesFilterVideo,
               "file": T.InputMessagesFilterDocument, "voice": T.InputMessagesFilterVoice,
               "url": T.InputMessagesFilterUrl}.get(media)
        if flt is None:
            return _bad("bad_media")
        kw["filter"] = flt
    msgs = [m async for m in runtime.client.iter_messages(cid, **kw)]
    return web.json_response({"items": [_msg_json(m) for m in msgs],
                              "next_before": msgs[-1].id if len(msgs) == limit else None})


@_tg_errors
async def message_send(request: web.Request) -> web.Response:
    cid = int(request.match_info["chat_id"])
    data = await _body(request)
    text = str(data.get("text", "")).strip()
    if not text or len(text) > 4000:
        return _bad("invalid_text")
    reply = data.get("reply_to")
    if reply is not None and (isinstance(reply, bool) or not isinstance(reply, int)):
        return _bad("invalid_reply")
    m = await runtime.client.send_message(cid, text, reply_to=reply)
    return web.json_response(_msg_json(m))


@_tg_errors
async def message_edit(request: web.Request) -> web.Response:
    cid, mid = int(request.match_info["chat_id"]), _int_id(request, "mid")
    data = await _body(request)
    text = str(data.get("text", "")).strip()
    if not text or len(text) > 4000:
        return _bad("invalid_text")
    m = await runtime.client.edit_message(cid, mid, text)
    return web.json_response(_msg_json(m))


@_tg_errors
async def message_delete(request: web.Request) -> web.Response:
    cid, mid = int(request.match_info["chat_id"]), _int_id(request, "mid")
    await runtime.client.delete_messages(cid, [mid], revoke=True)
    return web.json_response({"ok": True})


@_tg_errors
async def message_pin(request: web.Request) -> web.Response:
    cid, mid = int(request.match_info["chat_id"]), _int_id(request, "mid")
    data = await _body(request)
    if not isinstance(data.get("pin"), bool):
        return _bad("invalid_pin")
    if data["pin"]:
        await runtime.client.pin_message(cid, mid, notify=False)
    else:
        await runtime.client.unpin_message(cid, mid)
    return web.json_response({"ok": True})


@_tg_errors
async def message_forward(request: web.Request) -> web.Response:
    cid, mid = int(request.match_info["chat_id"]), _int_id(request, "mid")
    data = await _body(request)
    try:
        to = int(data.get("to"))
    except (TypeError, ValueError):
        return _bad("invalid_target")
    await runtime.client.forward_messages(to, mid, cid)
    return web.json_response({"ok": True})


async def chat_meta_set(request: web.Request) -> web.Response:
    from .repositories import settings_repo

    cid = _int_id(request, "chat_id")
    data = await _body(request)
    async with _meta_lock:
        meta = await _meta_all()
        cur = dict(meta.get(str(cid), {}))
        if "fav" in data:
            if not isinstance(data["fav"], bool):
                return _bad("invalid_fav")
            cur["fav"] = data["fav"]
        if "label" in data:
            cur["label"] = str(data["label"] or "").strip()[:40] or None
        if "note" in data:
            cur["note"] = str(data["note"] or "").strip()[:500] or None
        cur = {k: v for k, v in cur.items() if v}
        if cur:
            if str(cid) not in meta and len(meta) >= 500:
                return _bad("too_many_chats")
            meta[str(cid)] = cur
        else:
            meta.pop(str(cid), None)
        await settings_repo.set_setting_json(_META_KEY, meta)
    return web.json_response({"ok": True, "meta": cur})



# ---------------------------------------------------------------------------
# قیمت لحظه‌ای (منبع: همان فید TGJU که `.قیمت` و هشدار قیمت استفاده می‌کنند)
# ---------------------------------------------------------------------------
PRICE_TTL = 10.0
_prices_cache: Dict[str, Any] = {"t": 0.0, "data": None}
_prices_lock = asyncio.Lock()


def _num(raw: Any) -> Optional[float]:
    """«1,234» / «-12.5» / «(2.1%)» → float؛ مقدار نامعتبر → None."""
    if raw is None or isinstance(raw, bool):
        return None
    t = str(raw).replace(",", "").replace("%", "").replace("(", "").replace(")", "").replace("+", "").strip()
    try:
        v = float(t)
    except ValueError:
        return None
    return v if v == v and abs(v) != float("inf") else None


def build_prices(current: Dict[str, Any], groups) -> List[Dict[str, Any]]:
    """فیدِ خام TGJU را به ساختار گروه‌بندی‌شده تبدیل می‌کند (تابع خالص، قابل‌تست)."""
    out = []
    for title, emoji, items in groups:
        rows = []
        for key, label, unit in items:
            it = current.get(key) or {}
            price = _num(it.get("p"))
            if price is None:
                rows.append({"key": key, "label": label, "unit": unit, "price": None})
                continue
            change = _num(it.get("d"))
            direction = {"high": "up", "low": "down"}.get(str(it.get("dt") or "").lower())
            if direction is None and change:
                direction = "up" if change > 0 else "down"
            if change is not None and direction == "down" and change > 0:
                change = -change
            rows.append({"key": key, "label": label, "unit": unit, "price": price, "high": _num(it.get("h")),
                         "low": _num(it.get("l")), "change": change, "change_pct": _num(it.get("dp")),
                         "direction": direction, "time": str(it.get("t") or "")[:40] or None})
        out.append({"title": title, "emoji": emoji, "items": rows})
    return out


async def prices_get(request: web.Request) -> web.Response:
    from .handlers.tools import PRICE_GROUPS, _fetch_tgju_current

    now = time.monotonic()
    c = _prices_cache
    if c["data"] is not None and now - c["t"] < PRICE_TTL:
        return web.json_response({**c["data"], "stale": False})
    async with _prices_lock:  # فقط یک درخواست به TGJU؛ بقیه منتظر نتیجه‌ی همان می‌مانند
        if c["data"] is not None and time.monotonic() - c["t"] < PRICE_TTL:
            return web.json_response({**c["data"], "stale": False})
        try:
            current = await _fetch_tgju_current()
        except Exception:
            logger.warning("prices: TGJU fetch failed", exc_info=True)
            if c["data"] is not None:
                return web.json_response({**c["data"], "stale": True})
            return _json_err("prices_unavailable", 502)
        c["data"] = {"groups": build_prices(current, PRICE_GROUPS), "fetched_at": time.time(), "source": "tgju.org"}
        c["t"] = time.monotonic()
        return web.json_response({**c["data"], "stale": False})

# ---------------------------------------------------------------------------
def register(app: web.Application) -> None:
    core.install_log_buffer()
    app.on_response_prepare.append(_security_headers)
    r = app.router
    r.add_get("/api/nonce", nonce_get)
    r.add_get("/api/system", system_get)
    r.add_get("/api/logs", logs_get)
    r.add_get("/api/audit", audit_get)
    r.add_get("/api/notifications", notifications_get)
    r.add_get("/api/prices", prices_get)
    r.add_get("/api/analytics", analytics_get)
    r.add_get("/api/search", search_get)
    r.add_get("/api/automation", automation_get)
    r.add_post("/api/automation", automation_add)
    r.add_get("/api/automation/history", automation_history)
    r.add_put("/api/automation/{id}", automation_update)
    r.add_post("/api/automation/{id}/toggle", automation_toggle)
    r.add_delete("/api/automation/{id}", automation_delete)
    r.add_get("/api/notify-rules", notify_rules_get)
    r.add_post("/api/notify-rules/{id}/toggle", notify_rules_toggle)
    r.add_delete("/api/notify-rules/{id}", notify_rules_delete)
    r.add_get("/api/backup/info", backup_info)
    r.add_get("/api/backup/download", backup_download)
    r.add_get("/api/backup/list", backup_list)
    r.add_post("/api/backup/verify", backup_verify_upload)
    r.add_get("/api/backup/{id}/verify", backup_verify_saved)
    r.add_post("/api/backup/{id}/restore", backup_restore)
    r.add_delete("/api/backup/{id}", backup_delete)
    r.add_get("/api/ai/info", ai_info)
    r.add_post("/api/ai/test", ai_test)
    r.add_post("/api/ai/chat", ai_chat)
    r.add_get("/api/chats", chats_get)
    r.add_get("/api/chats/{chat_id}", chat_info)
    r.add_post("/api/chats/{chat_id}/meta", chat_meta_set)
    r.add_get("/api/chats/{chat_id}/messages", messages_get)
    r.add_post("/api/chats/{chat_id}/messages", message_send)
    r.add_put("/api/chats/{chat_id}/messages/{mid}", message_edit)
    r.add_delete("/api/chats/{chat_id}/messages/{mid}", message_delete)
    r.add_post("/api/chats/{chat_id}/messages/{mid}/pin", message_pin)
    r.add_post("/api/chats/{chat_id}/messages/{mid}/forward", message_forward)
