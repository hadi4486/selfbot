"""بخش‌های تکمیلیِ API مینی‌اپ: ارسال خودکار، منشی، خلاصه‌ی روزانه، فونت، ساعت،
محافظ گروه، فیلتر کلمات، ردیاب، بکاپ، ارسال پیام، کارهای تکرارشونده و لیست چت‌ها.

همه‌ی مسیرها پشتِ همون middlewareِ احرازهویتِ bot/miniapp.py قرار دارن (فقط صاحب اکانت).
"""

import datetime as dt
import logging
from typing import Any, Dict, List

from aiohttp import web

from . import config, runtime
from .miniapp import _bad, _body, _int_id

logger = logging.getLogger("selfbot.miniapp.ext")

OK = {"ok": True}


def _chat_id(request: web.Request) -> int:
    return _int_id(request, "chat_id")


def _bool(data: Dict[str, Any], key: str):
    v = data.get(key)
    if v is None:
        return None
    if not isinstance(v, bool):
        raise web.HTTPBadRequest(text='{"error":"invalid_%s"}' % key, content_type="application/json")
    return v


def _clean_title(title: Any, fallback: Any) -> str:
    t = str(title or "").strip()[:120]
    return t or str(fallback)


# ---------------------------------------------------------------------------
# لیست چت‌ها (برای انتخابِ مقصد / گروه)
# ---------------------------------------------------------------------------
async def dialogs_get(request: web.Request) -> web.Response:
    q = request.query.get("q", "").strip().lower()
    kind = request.query.get("kind", "any")
    out: List[Dict[str, Any]] = []
    async for d in runtime.client.iter_dialogs(limit=300):
        if d.is_group:
            t = "group"
        elif d.is_channel:
            t = "channel"
        elif d.is_user:
            t = "user"
        else:
            continue
        if kind != "any" and kind != t and not (kind == "chat" and t in ("group", "channel")):
            continue
        title = d.name or str(d.id)
        if q and q not in title.lower():
            continue
        out.append({"id": d.id, "title": title, "type": t})
        if len(out) >= 60:
            break
    return web.json_response({"items": out})


# ---------------------------------------------------------------------------
# ارسال خودکار
# ---------------------------------------------------------------------------
def _autopost_json() -> Dict[str, Any]:
    from .storage.autopost_store import autopost_state as st

    return {
        "enabled": bool(st["enabled"]),
        "interval_minutes": st["interval_minutes"],
        "min_interval": config.AUTOPOST_MIN_INTERVAL_MINUTES,
        "text": st["text"],
        "chats": [{"id": int(k), "title": v} for k, v in st["chats"].items()],
    }


async def autopost_get(request: web.Request) -> web.Response:
    return web.json_response(_autopost_json())


async def autopost_set(request: web.Request) -> web.Response:
    from .storage.autopost_store import autopost_state as st, reset_autopost_timer, save_autopost

    data = await _body(request)
    enabled = _bool(data, "enabled")
    if "interval_minutes" in data:
        try:
            n = int(data["interval_minutes"])
        except (TypeError, ValueError):
            return _bad("invalid_interval")
        st["interval_minutes"] = max(n, config.AUTOPOST_MIN_INTERVAL_MINUTES)
        reset_autopost_timer()
    if "text" in data:
        text = str(data["text"])
        if len(text) > 4000:
            return _bad("invalid_text")
        st["text"] = text
    if enabled is not None:
        st["enabled"] = enabled
        if enabled:
            reset_autopost_timer()
    await save_autopost()
    return web.json_response(_autopost_json())


async def autopost_chat_add(request: web.Request) -> web.Response:
    from .storage.autopost_store import add_autopost_chat

    data = await _body(request)
    try:
        cid = int(data.get("chat_id"))
    except (TypeError, ValueError):
        return _bad("invalid_chat")
    await add_autopost_chat(cid, _clean_title(data.get("title"), cid))
    return web.json_response(_autopost_json())


async def autopost_chat_del(request: web.Request) -> web.Response:
    from .storage.autopost_store import remove_autopost_chat

    await remove_autopost_chat(_chat_id(request))
    return web.json_response(_autopost_json())


async def autopost_now(request: web.Request) -> web.Response:
    from .storage.autopost_store import set_force_now

    set_force_now(True)
    return web.json_response(OK)


# ---------------------------------------------------------------------------
# منشی
# ---------------------------------------------------------------------------
_ASSISTANT_MODES = {
    "auto": "خودکار (همه‌جا)",
    "mention": "فقط با منشن/ریپلای",
    "pm": "فقط پیوی",
    "groups": "فقط گروه‌ها",
}


def _assistant_json() -> Dict[str, Any]:
    from .storage.assistant_store import assistant_state as st

    return {
        "enabled": bool(st["enabled"]),
        "auto_detect": bool(st["auto_detect"]),
        "mode": st["mode"],
        "modes": [{"key": k, "label": v} for k, v in _ASSISTANT_MODES.items()],
        "text": st["text"],
        "delay": st["delay"],
        "ai_mode": bool(st["ai_mode"]),
        "schedule_enabled": bool(st["schedule_enabled"]),
        "windows": [
            {"id": w["id"], "label": w["label"], "start": w["start_minute"], "end": w["end_minute"]}
            for w in st.get("schedule_windows", [])
        ],
    }


async def assistant_get(request: web.Request) -> web.Response:
    return web.json_response(_assistant_json())


async def assistant_set(request: web.Request) -> web.Response:
    from .storage.assistant_store import assistant_state as st, save_assistant

    data = await _body(request)
    if "text" in data:
        text = str(data["text"]).strip()
        if not text or len(text) > 2000:
            return _bad("invalid_text")
        st["text"] = text
    if "delay" in data:
        try:
            st["delay"] = min(max(int(data["delay"]), 0), 3600)
        except (TypeError, ValueError):
            return _bad("invalid_delay")
    if "mode" in data:
        if data["mode"] not in _ASSISTANT_MODES:
            return _bad("invalid_mode")
        st["mode"] = data["mode"]
    for key in ("ai_mode", "schedule_enabled", "auto_detect"):
        v = _bool(data, key)
        if v is not None:
            st[key] = v
    enabled = _bool(data, "enabled")
    if enabled is not None:  # قفلِ دستی، هم‌رفتار با `.منشی روشن/خاموش`
        st["enabled"] = enabled
        st["auto_detect"] = False
        if enabled:
            st["replied"] = set()
    await save_assistant()
    return web.json_response(_assistant_json())


async def assistant_window_add(request: web.Request) -> web.Response:
    from .storage.assistant_store import add_schedule_window

    data = await _body(request)
    try:
        start, end = int(data.get("start")), int(data.get("end"))
    except (TypeError, ValueError):
        return _bad("invalid_window")
    label = str(data.get("label", "")).strip()[:40] or "بازه"
    if not (0 <= start <= 1439 and 0 <= end <= 1439) or start == end:
        return _bad("invalid_window")
    await add_schedule_window(label, start, end)
    return web.json_response(_assistant_json())


async def assistant_window_del(request: web.Request) -> web.Response:
    from .storage.assistant_store import remove_schedule_window

    await remove_schedule_window(_int_id(request))
    return web.json_response(_assistant_json())


# ---------------------------------------------------------------------------
# خلاصه‌ی روزانه
# ---------------------------------------------------------------------------
def _digest_json() -> Dict[str, Any]:
    from .storage.daily_digest_store import daily_digest_state as st

    return {
        "enabled": bool(st["enabled"]),
        "mode": st["mode"],
        "hour": st["hour"],
        "minute": st["minute"],
        "chats": [{"id": int(k), "title": v} for k, v in st["chats"].items()],
    }


async def digest_get(request: web.Request) -> web.Response:
    return web.json_response(_digest_json())


async def digest_set(request: web.Request) -> web.Response:
    from .storage.daily_digest_store import daily_digest_state as st, save_daily_digest

    data = await _body(request)
    enabled = _bool(data, "enabled")
    if enabled is not None:
        st["enabled"] = enabled
    if "mode" in data:
        if data["mode"] not in ("all", "custom"):
            return _bad("invalid_mode")
        st["mode"] = data["mode"]
    if "hour" in data or "minute" in data:
        try:
            h = int(data.get("hour", st["hour"]))
            m = int(data.get("minute", st["minute"]))
        except (TypeError, ValueError):
            return _bad("invalid_time")
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return _bad("invalid_time")
        st["hour"], st["minute"] = h, m
    await save_daily_digest()
    return web.json_response(_digest_json())


async def digest_chat_add(request: web.Request) -> web.Response:
    from .storage.daily_digest_store import add_digest_chat

    data = await _body(request)
    try:
        cid = int(data.get("chat_id"))
    except (TypeError, ValueError):
        return _bad("invalid_chat")
    await add_digest_chat(cid, _clean_title(data.get("title"), cid))
    return web.json_response(_digest_json())


async def digest_chat_del(request: web.Request) -> web.Response:
    from .storage.daily_digest_store import remove_digest_chat

    await remove_digest_chat(_chat_id(request))
    return web.json_response(_digest_json())


# ---------------------------------------------------------------------------
# فونتِ خودکار
# ---------------------------------------------------------------------------
def _font_json() -> Dict[str, Any]:
    from .fonts import FONT_STYLES
    from .storage.font_store import font_state

    styles = []
    for k, fn in FONT_STYLES.items():
        try:
            sample = fn("Selfbot 123")
        except Exception:
            sample = k
        styles.append({"key": k, "sample": sample})
    return {"enabled": bool(font_state["enabled"]), "style": font_state["style"], "styles": styles}


async def font_get(request: web.Request) -> web.Response:
    return web.json_response(_font_json())


async def font_set(request: web.Request) -> web.Response:
    from .fonts import FONT_STYLES
    from .storage.font_store import font_state, save_font_state

    data = await _body(request)
    enabled = _bool(data, "enabled")
    if "style" in data:
        if data["style"] not in FONT_STYLES:
            return _bad("invalid_style")
        font_state["style"] = data["style"]
    if enabled is not None:
        font_state["enabled"] = enabled
    await save_font_state()
    return web.json_response(_font_json())


# ---------------------------------------------------------------------------
# ساعتِ زنده‌ی پروفایل
# ---------------------------------------------------------------------------
def _clock_json() -> Dict[str, Any]:
    from .clock import CLOCK_STYLE_ORDER, CLOCK_STYLES, clock_state

    now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=config.TIMEZONE_OFFSET)
    styles = []
    for k in CLOCK_STYLE_ORDER:
        fn = CLOCK_STYLES.get(k)
        try:
            sample = fn(now.strftime("%H:%M")) if fn else k
        except Exception:
            sample = k
        styles.append({"key": k, "sample": sample})
    return {
        "enabled": bool(clock_state["enabled"]),
        "style": clock_state["style"],
        "base_name": clock_state.get("base_name") or "",
        "styles": styles,
    }


async def clock_get(request: web.Request) -> web.Response:
    return web.json_response(_clock_json())


async def clock_set(request: web.Request) -> web.Response:
    from .clock import CLOCK_STYLES, apply_clock_now, clock_state, persist_clock_state

    data = await _body(request)
    enabled = _bool(data, "enabled")
    if "style" in data:
        if data["style"] not in CLOCK_STYLES:
            return _bad("invalid_style")
        clock_state["style"] = data["style"]
    if "base_name" in data:
        name = str(data["base_name"]).strip()[:60]
        if not name:
            return _bad("invalid_name")
        clock_state["base_name"] = name
    if enabled is not None:
        clock_state["enabled"] = enabled
    await persist_clock_state()
    if clock_state["enabled"]:
        try:
            await apply_clock_now()
        except Exception:
            logger.exception("اعمال فوریِ ساعت شکست خورد (تسکِ پس‌زمینه بعداً اعمال می‌کنه)")
    return web.json_response(_clock_json())


# ---------------------------------------------------------------------------
# محافظ گروه + فیلتر کلمات
# ---------------------------------------------------------------------------
_MEDIA_LABELS = {
    "sticker": "استیکر", "video": "ویدیو", "audio": "صدا/آهنگ", "voice": "وویس",
    "gif": "گیف", "photo": "عکس", "game": "بازی", "poll": "نظرسنجی",
}


async def _guard_json(chat_id: int) -> Dict[str, Any]:
    from .storage import group_guard_store as gg
    from .storage.word_filter_store import get_word_filters

    words = await get_word_filters(chat_id)
    locks = gg.get_media_locks(chat_id)
    return {
        "chat_id": chat_id,
        "link": gg.is_link_filter_enabled(chat_id),
        "porn": gg.is_porn_filter_enabled(chat_id),
        "spam": gg.is_spam_filter_enabled(chat_id),
        "profanity": gg.is_profanity_filter_enabled(chat_id),
        "welcome": gg.is_welcome_enabled(chat_id),
        "welcome_text": gg.get_welcome_text(chat_id),
        "media": [{"key": k, "label": v, "locked": k in locks} for k, v in _MEDIA_LABELS.items()],
        "words": [{"word": w.word, "action": w.action} for w in words],
    }


async def guard_get(request: web.Request) -> web.Response:
    return web.json_response(await _guard_json(_chat_id(request)))


async def guard_set(request: web.Request) -> web.Response:
    from .storage import group_guard_store as gg

    cid = _chat_id(request)
    data = await _body(request)
    key, enabled = str(data.get("key", "")), data.get("enabled")
    if not isinstance(enabled, bool):
        return _bad("invalid_value")
    setters = {
        "link": gg.set_link_filter,
        "porn": gg.set_porn_filter,
        "spam": gg.set_spam_filter,
        "profanity": gg.set_profanity_filter,
        "welcome": gg.set_welcome_enabled,
    }
    if key in setters:
        await setters[key](cid, enabled)
    elif key.startswith("media:") and key[6:] in _MEDIA_LABELS:
        await gg.set_media_lock(cid, key[6:], enabled)
    else:
        return _bad("invalid_key")
    return web.json_response(await _guard_json(cid))


async def guard_welcome_text(request: web.Request) -> web.Response:
    from .storage.group_guard_store import set_welcome_text

    cid = _chat_id(request)
    text = str((await _body(request)).get("text", "")).strip()
    if not text or len(text) > 2000:
        return _bad("invalid_text")
    await set_welcome_text(cid, text)
    return web.json_response(await _guard_json(cid))


async def guard_word_add(request: web.Request) -> web.Response:
    from .storage.word_filter_store import add_word_filter

    cid = _chat_id(request)
    data = await _body(request)
    word = str(data.get("word", "")).strip()[:100]
    action = data.get("action", "delete")
    if not word or action not in ("delete", "warn", "ban"):
        return _bad("invalid_word")
    await add_word_filter(cid, word, action)
    return web.json_response(await _guard_json(cid))


async def guard_word_del(request: web.Request) -> web.Response:
    from .storage.word_filter_store import remove_word_filter

    cid = _chat_id(request)
    word = request.query.get("word", "")
    if not word:
        return _bad("invalid_word")
    await remove_word_filter(cid, word)
    return web.json_response(await _guard_json(cid))


# ---------------------------------------------------------------------------
# ردیابِ ویرایش/حذف پیام
# ---------------------------------------------------------------------------
async def _tracker_json() -> Dict[str, Any]:
    from .storage.message_tracker_store import message_tracker_state as st
    from .storage.settings_toggles import toggles

    archive = None
    if st["archive"]:
        title = str(st["archive"])
        try:
            title = getattr(await runtime.client.get_entity(st["archive"]), "title", None) or title
        except Exception:
            logger.warning("عنوانِ کانالِ آرشیو خونده نشد", exc_info=True)
        archive = {"id": st["archive"], "title": title}

    return {
        "archive": archive,
        "enabled": bool(toggles["message_tracker_enabled"]),
        "channels": [{"id": int(k), "title": v} for k, v in st["channels"].items()],
    }


async def tracker_get(request: web.Request) -> web.Response:
    return web.json_response(await _tracker_json())


async def tracker_add(request: web.Request) -> web.Response:
    from .storage.message_tracker_store import add_tracker_channel

    data = await _body(request)
    try:
        cid = int(data.get("chat_id"))
    except (TypeError, ValueError):
        return _bad("invalid_chat")
    await add_tracker_channel(cid, _clean_title(data.get("title"), cid))
    return web.json_response(await _tracker_json())


async def tracker_archive_set(request: web.Request) -> web.Response:
    from .storage.message_tracker_store import set_archive_channel

    data = await _body(request)
    try:
        cid = int(data.get("chat_id"))
    except (TypeError, ValueError):
        return _bad("invalid_chat")
    if cid >= 0:  # رسانه‌ها هیچ‌وقت نباید به پیویِ یک نفر فوروارد بشن
        return _bad("invalid_chat")
    await set_archive_channel(cid)
    return web.json_response(await _tracker_json())


async def tracker_archive_del(request: web.Request) -> web.Response:
    from .storage.message_tracker_store import set_archive_channel

    await set_archive_channel(None)
    return web.json_response(await _tracker_json())


async def tracker_del(request: web.Request) -> web.Response:
    from .storage.message_tracker_store import remove_tracker_channel

    await remove_tracker_channel(_chat_id(request))
    return web.json_response(await _tracker_json())


# ---------------------------------------------------------------------------
# بکاپ و ارسال پیام
# ---------------------------------------------------------------------------
async def backup_send(request: web.Request) -> web.Response:
    from .handlers.backup import send_settings_backup

    await send_settings_backup("📲 بکاپ گرفته‌شده از مینی‌اپ")
    return web.json_response(OK)


async def send_message(request: web.Request) -> web.Response:
    data = await _body(request)
    text = str(data.get("text", "")).strip()
    try:
        cid = int(data.get("chat_id"))
    except (TypeError, ValueError):
        return _bad("invalid_chat")
    if not text or len(text) > 4000:
        return _bad("invalid_text")
    await runtime.client.send_message(cid, text)
    return web.json_response(OK)


# ---------------------------------------------------------------------------
# کارهای تکرارشونده
# ---------------------------------------------------------------------------
def _rec_json(j) -> Dict[str, Any]:
    from .miniapp import _iso

    return {
        "id": j.id, "chat_id": j.chat_id, "text": j.text, "kind": j.kind, "active": bool(j.active),
        "interval_seconds": j.interval_seconds, "daily_hour": j.daily_hour, "daily_minute": j.daily_minute,
        "next_run_at": _iso(j.next_run_at),
    }


async def recurring_get(request: web.Request) -> web.Response:
    from .repositories import recurring_repo

    return web.json_response({"items": [_rec_json(j) for j in await recurring_repo.list_all()]})


async def recurring_add(request: web.Request) -> web.Response:
    from .repositories import recurring_repo

    data = await _body(request)
    text = str(data.get("text", "")).strip()
    if not text or len(text) > 1000:
        return _bad("invalid_text")
    try:
        chat_id = int(data.get("chat_id") or runtime.SELF_ID)
    except (TypeError, ValueError):
        return _bad("invalid_chat")
    kind = "reminder" if chat_id == runtime.SELF_ID else "schedule"
    now = dt.datetime.now(dt.timezone.utc)
    if data.get("daily"):  # "HH:MM" به وقتِ محلی
        try:
            hh, mm = [int(x) for x in str(data["daily"]).split(":")]
            assert 0 <= hh <= 23 and 0 <= mm <= 59
        except Exception:
            return _bad("invalid_time")
        off = dt.timedelta(hours=config.TIMEZONE_OFFSET)
        local_now = now + off
        target = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= local_now:
            target += dt.timedelta(days=1)
        job = await recurring_repo.create(chat_id, text, kind, target - off, daily_hour=hh, daily_minute=mm)
    else:
        try:
            minutes = int(data.get("every_minutes"))
        except (TypeError, ValueError):
            return _bad("invalid_interval")
        if not 1 <= minutes <= 60 * 24 * 30:
            return _bad("invalid_interval")
        job = await recurring_repo.create(
            chat_id, text, kind, now + dt.timedelta(minutes=minutes), interval_seconds=minutes * 60
        )
    return web.json_response(_rec_json(job))


async def recurring_active(request: web.Request) -> web.Response:
    from .repositories import recurring_repo

    data = await _body(request)
    ok = await recurring_repo.set_active(_int_id(request), bool(data.get("active", True)))
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


async def recurring_del(request: web.Request) -> web.Response:
    from .repositories import recurring_repo

    ok = await recurring_repo.delete(_int_id(request))
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


# ---------------------------------------------------------------------------
# سیستم اخطار (برای هر گروه)
# ---------------------------------------------------------------------------
async def _warns_json(chat_id: int) -> Dict[str, Any]:
    from .repositories import warn_repo

    st = await warn_repo.get_warn_settings(chat_id)
    rows = [w for w in await warn_repo.list_warnings(chat_id) if (w.warn_count or 0) > 0][:30]
    users = []
    for w in rows:
        name = str(w.user_id)
        try:
            ent = await runtime.client.get_entity(w.user_id)
            name = (getattr(ent, "first_name", None) or getattr(ent, "title", None) or name)
            if getattr(ent, "username", None):
                name += f" (@{ent.username})"
        except Exception:
            pass
        users.append({"user_id": w.user_id, "name": name, "count": w.warn_count})
    return {
        "enabled": bool(st.enabled), "warn_limit": st.warn_limit, "action": st.action_on_limit,
        "mute_minutes": st.mute_duration_minutes, "reset_days": st.auto_reset_days, "users": users,
    }


async def warns_get(request: web.Request) -> web.Response:
    return web.json_response(await _warns_json(_chat_id(request)))


async def warns_set(request: web.Request) -> web.Response:
    from .repositories import warn_repo

    cid = _chat_id(request)
    data = await _body(request)
    kw: Dict[str, Any] = {}
    enabled = _bool(data, "enabled")
    if enabled is not None:
        kw["enabled"] = enabled
    try:
        if "warn_limit" in data:
            kw["warn_limit"] = int(data["warn_limit"])
            assert 1 <= kw["warn_limit"] <= 20
        if "mute_minutes" in data:
            kw["mute_duration_minutes"] = int(data["mute_minutes"])
            assert 1 <= kw["mute_duration_minutes"] <= 10080
        if "reset_days" in data:
            kw["auto_reset_days"] = int(data["reset_days"])
            assert 0 <= kw["auto_reset_days"] <= 365
    except (TypeError, ValueError, AssertionError):
        return _bad("invalid_value")
    if "action" in data:
        if data["action"] not in ("mute", "kick", "ban"):
            return _bad("invalid_action")
        kw["action_on_limit"] = data["action"]
    await warn_repo.update_warn_settings(cid, **kw)
    return web.json_response(await _warns_json(cid))


async def warns_clear(request: web.Request) -> web.Response:
    from .repositories import warn_repo

    cid = _chat_id(request)
    try:
        uid = int((await _body(request)).get("user_id"))
    except (TypeError, ValueError):
        return _bad("invalid_user")
    await warn_repo.clear_warnings(cid, uid)
    return web.json_response(await _warns_json(cid))


# ---------------------------------------------------------------------------
# حافظه‌ی هوش مصنوعی
# ---------------------------------------------------------------------------
MEMORY_CATEGORIES = ["کاربران", "گفتگوها", "پروژه‌ها", "یادداشت‌ها", "تنظیمات"]


def _mem_json(m) -> Dict[str, Any]:
    return {"id": m.id, "category": m.category, "key": m.key, "value": m.value}


async def memory_get(request: web.Request) -> web.Response:
    from .repositories import ai_memory_repo

    q = request.query.get("q", "").strip()
    if q:
        found = await ai_memory_repo.search_memories(q)
        items = [m for lst in found.values() for m in lst][:80]
    else:
        items = await ai_memory_repo.get_recent(80)
    return web.json_response({"items": [_mem_json(m) for m in items], "categories": MEMORY_CATEGORIES})


async def memory_add(request: web.Request) -> web.Response:
    from .repositories import ai_memory_repo

    data = await _body(request)
    cat = str(data.get("category", "")).strip()[:32]
    key = str(data.get("key", "")).strip()[:128]
    val = str(data.get("value", "")).strip()
    if not cat or not key or not val or len(val) > 4000:
        return _bad("invalid_memory")
    await ai_memory_repo.save_memory(cat, key, val)
    return web.json_response(OK)


async def memory_del(request: web.Request) -> web.Response:
    from .repositories import ai_memory_repo

    ok = await ai_memory_repo.delete_by_id(_int_id(request))
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)


# ---------------------------------------------------------------------------
# پلاگین‌ها (مشاهده، بارگذاری مجدد، حذفِ پلاگین‌های نصب‌شده)
# ---------------------------------------------------------------------------
async def plugins_get(request: web.Request) -> web.Response:
    from .plugin_loader import get_all_plugins, get_plugin_commands

    cmds = get_plugin_commands()
    items = [
        {"name": n, "installed": bool(p.installed), "commands": list(cmds.get(n) or [])}
        for n, p in get_all_plugins().items()
    ]
    return web.json_response({"items": items})


async def plugins_reload(request: web.Request) -> web.Response:
    from .plugin_loader import load_plugin, unload_plugin

    name = request.match_info["name"]
    if not await unload_plugin(name):
        return _bad("not_active", 404)
    return web.json_response({"ok": (await load_plugin(name)) is not None})


async def plugins_remove(request: web.Request) -> web.Response:
    from .plugin_loader import remove_installed_plugin

    ok = await remove_installed_plugin(request.match_info["name"])
    return web.json_response({"ok": bool(ok)}, status=200 if ok else 404)



# ---------------------------------------------------------------------------
# هشدار قیمت: لیست آیتم‌ها، قیمت فعلی و افزودن
# ---------------------------------------------------------------------------
def _price_catalog():
    from .handlers.tools import PRICE_GROUPS

    return PRICE_GROUPS


async def price_items(request: web.Request) -> web.Response:
    groups = [
        {"title": title, "emoji": emoji, "items": [{"key": k, "label": lbl, "unit": unit} for k, lbl, unit in items]}
        for title, emoji, items in _price_catalog()
    ]
    return web.json_response({"groups": groups})


async def price_current(request: web.Request) -> web.Response:
    """قیمت‌های لحظه‌ای از TGJU (بهترین تلاش؛ اگه فید در دسترس نبود خالی برمی‌گردونه)."""
    from .handlers.tools import _fetch_tgju_current, parse_price_value

    prices: Dict[str, float] = {}
    try:
        current = await _fetch_tgju_current()
        for _, _, items in _price_catalog():
            for key, _lbl, _unit in items:
                raw = (current.get(key) or {}).get("p")
                if raw:
                    try:
                        prices[key] = parse_price_value(raw)
                    except ValueError:
                        pass
    except Exception:
        logger.warning("دریافت قیمت‌های لحظه‌ای ناموفق بود", exc_info=True)
    return web.json_response({"prices": prices})


async def alerts_add(request: web.Request) -> web.Response:
    from .repositories import price_alert_repo

    data = await _body(request)
    found = None
    for _, _, items in _price_catalog():
        for key, label, unit in items:
            if key == data.get("item_key"):
                found = (key, label, unit)
    direction = data.get("direction")
    try:
        target = float(str(data.get("target", "")).replace(",", "").strip())
    except ValueError:
        return _bad("invalid_target")
    if not found or direction not in ("above", "below") or not (0 < target < 1e15):
        return _bad("invalid_alert")
    alert = await price_alert_repo.add_alert(runtime.SELF_ID, found[0], found[1], direction, target)
    return web.json_response({"id": alert.id})



# ---------------------------------------------------------------------------
def register(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/dialogs", dialogs_get)
    r.add_get("/api/autopost", autopost_get)
    r.add_post("/api/autopost", autopost_set)
    r.add_post("/api/autopost/now", autopost_now)
    r.add_post("/api/autopost/chats", autopost_chat_add)
    r.add_delete("/api/autopost/chats/{chat_id}", autopost_chat_del)
    r.add_get("/api/assistant", assistant_get)
    r.add_post("/api/assistant", assistant_set)
    r.add_post("/api/assistant/windows", assistant_window_add)
    r.add_delete("/api/assistant/windows/{id}", assistant_window_del)
    r.add_get("/api/digest", digest_get)
    r.add_post("/api/digest", digest_set)
    r.add_post("/api/digest/chats", digest_chat_add)
    r.add_delete("/api/digest/chats/{chat_id}", digest_chat_del)
    r.add_get("/api/font", font_get)
    r.add_post("/api/font", font_set)
    r.add_get("/api/clock", clock_get)
    r.add_post("/api/clock", clock_set)
    r.add_get("/api/guard/{chat_id}", guard_get)
    r.add_post("/api/guard/{chat_id}", guard_set)
    r.add_post("/api/guard/{chat_id}/welcome", guard_welcome_text)
    r.add_post("/api/guard/{chat_id}/words", guard_word_add)
    r.add_delete("/api/guard/{chat_id}/words", guard_word_del)
    r.add_get("/api/tracker", tracker_get)
    r.add_post("/api/tracker/archive", tracker_archive_set)
    r.add_delete("/api/tracker/archive", tracker_archive_del)
    r.add_post("/api/tracker/chats", tracker_add)
    r.add_delete("/api/tracker/chats/{chat_id}", tracker_del)
    r.add_post("/api/backup/send", backup_send)
    r.add_post("/api/send", send_message)
    r.add_get("/api/recurring", recurring_get)
    r.add_post("/api/recurring", recurring_add)
    r.add_post("/api/recurring/{id}/active", recurring_active)
    r.add_delete("/api/recurring/{id}", recurring_del)
    r.add_get("/api/warns/{chat_id}", warns_get)
    r.add_post("/api/warns/{chat_id}", warns_set)
    r.add_post("/api/warns/{chat_id}/clear", warns_clear)
    r.add_get("/api/memory", memory_get)
    r.add_post("/api/memory", memory_add)
    r.add_delete("/api/memory/{id}", memory_del)
    r.add_get("/api/plugins", plugins_get)
    r.add_post("/api/plugins/{name}/reload", plugins_reload)
    r.add_delete("/api/plugins/{name}", plugins_remove)
    r.add_get("/api/price/items", price_items)
    r.add_get("/api/price/current", price_current)
    r.add_post("/api/alerts", alerts_add)
