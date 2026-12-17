"""
ردیابِ ویرایش/حذفِ پیام (`.ردیاب`).

با events.MessageEdited/events.MessageDeleted تلتون: هر پیامِ ورودی (نه
خروجی - توضیح پایین) که می‌بینیم رو موقتاً کش می‌کنیم؛ اگه بعداً طرفِ مقابل
(توی پیوی یا هر گروه/کانالی) اون پیام رو ویرایش یا حذف کنه، نسخه‌ی قبلی‌ش
رو به کانال(های) مقصدِ تنظیم‌شده می‌فرستیم:
  • پیوی: فقط متن/رسانه + نامِ فرستنده.
  • گروه/کانال: متن/رسانه + نامِ فرستنده + نامِ گروه/کانال.

چرا فقط پیام‌های ورودی کش می‌شن (نه event.out):
  تقریباً همه‌ی دستورهای این پروژه با event.edit() روی پیامِ خروجیِ خودشون
  کار می‌کنن - یعنی هر بار یه دستور می‌زنی، خودش از دیدِ تلگرام یه
  «ویرایشِ پیامِ خروجی»‌ه. اگه خروجی‌ها رو هم ردیابی می‌کردیم، هر اجرای
  دستوری توی کل ربات یه false positive می‌شد.

چرا دو کشِ جداگانه لازمه، نه یه دیکشنریِ ساده‌ی (chat_id, message_id):
  تلگرام برای رویدادِ حذف دو نوع آپدیتِ متفاوت می‌فرسته:
    • UpdateDeleteMessages (پیوی/گروهِ‌ساده): فقط message_id - بدونِ
      chat_id! چون فضای شناسه‌ی پیام برای این دو نوع چت، از دیدِ خودِ
      اکانتِ ما، یکتاست (طبقِ مستنداتِ Telethon: «message identifier alone
      is enough to uniquely identify a message only if it's not from a
      megagroup or channel») - یعنی می‌تونیم فقط با message_id (بدونِ
      دونستنِ چت) پیام رو توی کشِ خودمون پیدا کنیم.
    • UpdateDeleteChannelMessages (کانال/سوپرگروه): message_id + channel_id
      - چون فضای شناسه‌ی پیام مخصوصِ خودِ همون کانالِه (بینِ کانال‌های
      مختلف می‌تونه تکرار بشه)، این‌جا chat_id لازم و همیشه موجوده.
  به همین خاطر: _pv_cache فقط با message_id ایندکس می‌شه (پیوی+گروهِ‌ساده)،
  _channel_cache با (chat_id, message_id) (کانال/سوپرگروه) - دقیقاً همون
  تفکیکی که event.is_channel توی assistant.py هم برای همین منظور استفاده
  می‌کنه.

کشِ پیام‌ها توی PostgreSQL (جدولِ tracked_messages) ذخیره می‌شه: رم مصرف
نمی‌کنه و بعد از ری‌استارت هم می‌مونه. بدونِ سقفِ تعداده و هر پیام ۴۸ ساعت نگه داشته می‌شه.

هماهنگی با `.حذف`/`.پاکسازی`: اون دو دستور می‌تونن با ریپلای، پیامِ کسِ
دیگه‌ای رو هم حذف کنن (مثلاً پاک‌سازیِ یه گروه) - این حذفِ عمدیِ خودِ owner
است، نه تصمیمِ فرستنده‌ی اصلی، پس نباید گزارش بشه. bot/self_delete_registry.py
دقیقاً همین تفکیک رو انجام می‌ده (نگاه کن به bot/handlers/messages.py).
"""
import asyncio
import logging

from telethon import errors, events
from telethon.extensions import BinaryReader

from ..config import PREFIX
from ..repositories import message_tracker_repo as repo
from ..runtime import client
from ..self_delete_registry import consume as _consume_self_deleted
from ..storage.message_tracker_store import (
    add_tracker_channel,
    clear_tracker_channels,
    message_tracker_state,
    remove_tracker_channel,
    set_archive_channel,
)
from ..storage.settings_toggles import set_toggle, toggles
from ..storage.stats_store import record_error as _record_error
from ..utils import pat

logger = logging.getLogger("selfbot.handlers.message_tracker")

_MAX_AGE_HOURS = 48
_CLEANUP_INTERVAL_SECONDS = 30 * 60

_forward_slot = asyncio.Semaphore(1)  # فورواردها یکی‌یکی، برای کم‌شدنِ FloodWait
_pending: dict = {}  # (chat_id, msg_id) -> تسکِ فورواردِ در حالِ اجرا


# ------------------------------------------------------------- رسانه ---
def _media_id(msg):
    """شناسه‌ی عکس/فایلِ واقعی؛ پیش‌نمایشِ لینک، لوکیشن، نظرسنجی و... None می‌شن."""
    media = msg.media
    obj = getattr(media, "photo", None) or getattr(media, "document", None)
    return getattr(obj, "id", None)


async def _forward_to_archive(msg, key: tuple, archive: int):
    """فورواردِ سمتِ سرور (بدونِ دانلود)؛ (chat_id، message_id) نسخه‌ی آرشیو رو برمی‌گردونه."""
    try:
        async with _forward_slot:
            copy = await _with_flood_retry(lambda: client.forward_messages(archive, msg))
        if not copy:
            return None
        await repo.set_archived(*key, archive, copy.id)
        return (archive, copy.id)
    except Exception as e:
        logger.warning("فوروارد به کانالِ آرشیو ناموفق بود: %r", e)
        return None


def _start_archive(msg, key: tuple) -> None:
    archive = message_tracker_state["archive"]
    if not archive or _media_id(msg) is None or not message_tracker_state["channels"]:
        return
    if getattr(msg.media, "ttl_seconds", None) or getattr(msg, "noforwards", False):
        return  # یک‌بارمصرف یا محافظت‌شده
    task = asyncio.ensure_future(_forward_to_archive(msg, key, archive))
    _pending[key] = task
    task.add_done_callback(lambda t: _pending.pop(key, None) if _pending.get(key) is t else None)


def _is_own_channel(chat_id) -> bool:
    """کانال‌های گزارش و آرشیو خودشون ردیابی نمی‌شن."""
    return str(chat_id) in message_tracker_state["channels"] or chat_id == message_tracker_state["archive"]


# ------------------------------------------------------------- کش‌کردن ---
def _media_kind(msg):
    """یه برچسبِ کوتاهِ فارسی برای نوعِ رسانه، یا None اگه پیام رسانه نداره."""
    if not msg.media or getattr(msg.media, "webpage", None) is not None:
        return None
    if msg.photo:
        return "🖼 عکس"
    if msg.video:
        return "🎞 ویدیو"
    if msg.voice:
        return "🎙 پیامِ صوتی"
    if msg.audio:
        return "🎵 صوت"
    if msg.gif:
        return "🎞 گیف"
    if msg.sticker:
        return "🎭 استیکر"
    if msg.document:
        return "📎 فایل"
    return "📎 رسانه"


async def _sender_display_name(event) -> str:
    try:
        sender = await event.get_sender()
    except Exception:
        sender = None
    if sender is None:
        return str(event.sender_id) if event.sender_id else "ناشناس"
    name = f"{getattr(sender, 'first_name', '') or ''} {getattr(sender, 'last_name', '') or ''}".strip()
    return name or (getattr(sender, "username", None) or getattr(sender, "title", None) or str(event.sender_id))


async def _cache_incoming(event) -> None:
    """روی هر پیامِ ورودی (تازه یا تازه‌ویرایش‌شده) صدا زده می‌شه تا نسخه‌ی فعلی‌ش کش بشه."""
    msg = event.message
    try:
        chat = await event.get_chat()
    except Exception:
        chat = None

    is_private = bool(event.is_private)
    is_channel_scoped = bool(event.is_channel)  # کانال یا سوپرگروه - فضای شناسه‌ی جدا

    chat_title = None
    if not is_private:
        chat_title = getattr(chat, "title", None) or str(event.chat_id)

    media_id = _media_id(msg)
    key = (event.chat_id, event.id)
    old = await repo.get_message(*key)
    same_media = old is not None and old["media_id"] == media_id

    data = {
        "chat_id": event.chat_id,
        "msg_id": event.id,
        "is_channel": is_channel_scoped,
        "is_private": is_private,
        "chat_title": chat_title,
        "sender_name": await _sender_display_name(event),
        "text": (msg.raw_text or "").replace("\x00", ""),
        "media_kind": _media_kind(msg),
        "media_id": media_id,
        "media": bytes(msg.media) if media_id is not None else None,
        # استیکر و ویدیوی گرد کپشن نمی‌گیرن
        "no_caption": bool(msg.sticker or msg.video_note),
        "archive_chat_id": old["archive_chat_id"] if same_media else None,
        "archive_msg_id": old["archive_msg_id"] if same_media else None,
    }
    await repo.save_message(data)
    if not same_media:
        _start_archive(msg, key)


@client.on(events.NewMessage(incoming=True))
async def _tracker_cache_hook(event):
    if not toggles["message_tracker_enabled"]:
        return
    if _is_own_channel(event.chat_id):
        return
    try:
        await _cache_incoming(event)
    except Exception:
        logger.exception("خطا در کش‌کردنِ پیام برای ردیابِ ویرایش/حذف")


# ------------------------------------------------------- ارسالِ گزارش ---
def _truncate(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _format_header(info: dict, title_line: str) -> list:
    lines = [title_line, "", f"👤 فرستنده: {info['sender_name']}"]
    if not info["is_private"]:
        lines.append(f"💬 چت: {info['chat_title']}")
    lines.append("")
    return lines


async def _with_flood_retry(send):
    try:
        return await send()
    except errors.FloodWaitError as e:
        await asyncio.sleep(e.seconds + 1)
        return await send()


async def _send_media(chat_id: int, info: dict, caption: str) -> bool:
    sources = []
    task = _pending.get((info["chat_id"], info["msg_id"]))
    ref = await task if task else None
    if not ref and info["archive_msg_id"]:
        ref = (info["archive_chat_id"], info["archive_msg_id"])
    if ref:
        try:
            copy = await client.get_messages(ref[0], ids=ref[1])  # ارجاعِ تازه
            if copy and copy.media:
                sources.append(copy.media)
        except Exception as e:
            logger.warning("خواندنِ نسخه‌ی آرشیو ناموفق بود: %r", e)
    try:
        sources.append(BinaryReader(info["media"]).tgread_object())  # بدونِ آرشیو: ارجاعِ اصلی
    except Exception as e:
        logger.warning("بازسازیِ رسانه از دیتابیس ناموفق بود: %r", e)

    error = None
    for source in sources:
        try:
            await _with_flood_retry(lambda: client.send_file(chat_id, source, caption=caption, parse_mode=None))
            return True
        except Exception as e:
            error = e
    logger.warning("ارسالِ رسانه به کانالِ ردیاب ممکن نشد؛ فقط متن فرستاده می‌شه: %r", error)
    return False


async def _dispatch(text: str, media_info=None) -> None:
    for chat_id_str in list(message_tracker_state["channels"].keys()):
        try:
            chat_id = int(chat_id_str)
            remaining = text
            if media_info is not None:
                no_caption = media_info["no_caption"] or len(text) > 1000
                if await _send_media(chat_id, media_info, "" if no_caption else text):
                    if not no_caption:
                        continue
                else:
                    remaining = text + "\n\n⚠️ رسانه قابلِ بازیابی نبود"
            for i in range(0, len(remaining), 4000):  # سقفِ طولِ پیامِ تلگرام
                part = remaining[i : i + 4000]
                await _with_flood_retry(lambda: client.send_message(chat_id, part, parse_mode=None))
        except Exception:
            _record_error()
            logger.exception("خطا در ارسالِ گزارشِ ردیاب به چتِ %s", chat_id_str)


async def _send_delete_alert(info: dict) -> None:
    lines = _format_header(info, "🗑 پیامِ حذف‌شده")
    if info["media_kind"]:
        lines.append(f"({info['media_kind']})")
    body = info["text"] or ("" if info["media_kind"] else "(بدون متن)")
    if body:
        lines.append(body)
    await _dispatch("\n".join(lines).strip(), media_info=info if info["media_id"] is not None else None)


async def _send_edit_alert(info: dict, new_text: str, media_changed: bool = False) -> None:
    lines = _format_header(info, "✏️ پیامِ ویرایش‌شده")
    lines.append("متنِ قبلی:")
    lines.append(info["text"] or "(بدون متن)")
    lines.append("")
    lines.append("متنِ جدید:")
    lines.append(new_text or "(بدون متن)")
    if media_changed:
        lines.append("\n(رسانه عوض شده؛ این رسانه‌ی قبلیه)")
    await _dispatch("\n".join(lines).strip(), media_info=info if media_changed else None)


# --------------------------------------------------------- ویرایش ---
@client.on(events.MessageEdited(incoming=True))
async def _tracker_edited_hook(event):
    if not toggles["message_tracker_enabled"]:
        return
    channels = message_tracker_state["channels"]
    if not channels or _is_own_channel(event.chat_id):
        return
    try:
        await _handle_edit(event)
    except Exception:
        _record_error()
        logger.exception("خطا در ردیابیِ ویرایشِ پیام")


async def _handle_edit(event) -> None:
    old = await repo.get_message(event.chat_id, event.id)
    await _cache_incoming(event)  # نسخه‌ی تازه ذخیره بشه، برای ویرایش‌های بعدی
    if old is None:
        return  # قبلاً ندیده بودیمش؛ چیزی برای مقایسه نیست

    new_text = event.message.raw_text or ""
    media_changed = old["media_id"] is not None and old["media_id"] != _media_id(event.message)
    if old["text"] == new_text and not media_changed:
        return  # فقط چیزِ دیگه‌ای عوض شده (پین/واکنش/...)

    await _send_edit_alert(old, new_text, media_changed)


# ----------------------------------------------------------- حذف ---
@client.on(events.MessageDeleted())
async def _tracker_deleted_hook(event):
    if not toggles["message_tracker_enabled"]:
        return
    if not message_tracker_state["channels"]:
        return
    try:
        await _handle_deleted(event)
    except Exception:
        _record_error()
        logger.exception("خطا در ردیابیِ حذفِ پیام")


async def _handle_deleted(event) -> None:
    # chat_id فقط برای کانال/سوپرگروه ست می‌شه؛ پیوی/گروهِ‌ساده = None
    for info in await repo.pop_messages(event.chat_id, list(event.deleted_ids)):
        # حذفِ عمدیِ خودمون (.حذف/.پاکسازی) گزارش نمی‌شه
        if not _consume_self_deleted(info["chat_id"], info["msg_id"]):
            await _send_delete_alert(info)


# ------------------------------------------------------- پاکسازیِ دوره‌ای ---
async def message_tracker_cleanup_worker():
    """موقعِ بالا اومدن و بعدش هر ۳۰ دقیقه، پیام‌های قدیمی‌تر از ۴۸ ساعت رو پاک می‌کنه."""
    from .. import health

    name = "message_tracker_cleanup"
    while True:
        try:
            await repo.purge_older_than(_MAX_AGE_HOURS)
            health.update_worker_status(name, "ok", interval=_CLEANUP_INTERVAL_SECONDS)
        except Exception as e:
            logger.exception("خطا در پاکسازیِ دوره‌ایِ کشِ ردیاب")
            health.update_worker_status(name, "error", str(e), interval=_CLEANUP_INTERVAL_SECONDS)
        await asyncio.sleep(_CLEANUP_INTERVAL_SECONDS)


# ------------------------------------------------------------- دستور ---
def _tracker_status_text() -> str:
    status = "روشن ✅" if toggles["message_tracker_enabled"] else "خاموش ❌"
    channels = message_tracker_state["channels"]
    if channels:
        lines = "\n".join(f"   – {title} (`{cid}`)" for cid, title in channels.items())
        dest_line = f"{len(channels)} کانال/چت\n{lines}"
    else:
        dest_line = f"هیچ‌کدام (اول با `{PREFIX}ردیاب افزودن` اضافه کن)"
    return (
        "🕵️ **ردیابِ ویرایش/حذفِ پیام**\n\n"
        f"• وضعیت: {status}\n"
        f"• کانال(های) مقصد: {dest_line}\n"
        f"• کانالِ آرشیوِ رسانه: {message_tracker_state['archive'] or 'خاموش'}\n\n"
        "وقتی طرفِ مقابل (توی پیوی یا هر گروه/کانالی) پیامی که قبلاً دیده بودیم رو "
        "ویرایش یا حذف کنه، نسخه‌ی قبلی‌ش به همین کانال(ها) فرستاده می‌شه.\n\n"
        f"راهنما:\n"
        f"`{PREFIX}ردیاب روشن/خاموش`\n"
        f"`{PREFIX}ردیاب تنظیم <chat_id>` (لیست رو پاک می‌کنه و فقط همین یکی رو می‌ذاره)\n"
        f"`{PREFIX}ردیاب افزودن <chat_id>` (به لیست اضافه می‌کنه)\n"
        f"`{PREFIX}ردیاب حذف <chat_id>`\n"
        f"`{PREFIX}ردیاب پاک` (کل لیست)\n"
        f"`{PREFIX}ردیاب آرشیو <chat_id>` / `{PREFIX}ردیاب آرشیو خاموش`\n\n"
        "نکته: دستور رو داخلِ خودِ کانال/گروهِ مقصد بفرست (بدونِ آرگومان) تا همون‌جا اضافه/تنظیم بشه؛ "
        "یا آیدیِ عددیِ چت رو مستقیم بده."
    )


def _resolve_target_chat_id(event, rest: str) -> int:
    rest = rest.strip()
    return int(rest) if rest.lstrip("-").isdigit() else event.chat_id


@client.on(events.NewMessage(outgoing=True, pattern=pat(["ردیاب", "tracker"])))
async def message_tracker_handler(event):
    raw = (event.pattern_match.group(1) or "").strip()
    parts = raw.split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1] if len(parts) > 1 else ""

    if not sub:
        return await event.edit(_tracker_status_text())

    if sub in ("روشن", "on"):
        await set_toggle("message_tracker_enabled", True)
        return await event.edit(_tracker_status_text())

    if sub in ("خاموش", "off"):
        await set_toggle("message_tracker_enabled", False)
        return await event.edit(_tracker_status_text())

    if sub in ("آرشیو", "archive"):
        if rest.strip().lower() in ("خاموش", "off"):
            await set_archive_channel(None)
            return await event.edit("🗑 کانالِ آرشیو خاموش شد")
        chat_id = _resolve_target_chat_id(event, rest)
        if chat_id >= 0:
            return await event.edit("❌ آرشیو باید کانال یا گروه باشه، نه پیوی")
        try:
            await client.get_entity(chat_id)
        except Exception as e:
            _record_error()
            return await event.edit(f"❌ خطا در پیداکردنِ چت: {e}")
        await set_archive_channel(chat_id)
        return await event.edit("✅ کانالِ آرشیوِ رسانه تنظیم شد")

    if sub in ("تنظیم", "set"):
        chat_id = _resolve_target_chat_id(event, rest)
        try:
            chat = await client.get_entity(chat_id)
        except Exception as e:
            _record_error()
            return await event.edit(f"❌ خطا در پیداکردنِ چت: {e}")
        title = getattr(chat, "title", None) or getattr(chat, "first_name", None) or str(chat_id)
        await clear_tracker_channels()
        await add_tracker_channel(chat_id, title)
        return await event.edit(f"✅ کانالِ ردیاب روی «{title}» تنظیم شد (کانال‌های قبلی پاک شدن)")

    if sub in ("افزودن", "add"):
        chat_id = _resolve_target_chat_id(event, rest)
        try:
            chat = await client.get_entity(chat_id)
        except Exception as e:
            _record_error()
            return await event.edit(f"❌ خطا در پیداکردنِ چت: {e}")
        title = getattr(chat, "title", None) or getattr(chat, "first_name", None) or str(chat_id)
        await add_tracker_channel(chat_id, title)
        return await event.edit(f"✅ «{title}» به لیستِ مقصدهای ردیاب اضافه شد")

    if sub in ("حذف", "remove"):
        chat_id = _resolve_target_chat_id(event, rest)
        removed = await remove_tracker_channel(chat_id)
        if removed:
            return await event.edit(f"🗑 «{removed}» از لیستِ مقصدهای ردیاب حذف شد")
        return await event.edit("این چت توی لیستِ مقصدهای ردیاب نبود")

    if sub in ("پاک", "clear"):
        await clear_tracker_channels()
        return await event.edit("🗑 همه‌ی کانال‌های مقصدِ ردیاب پاک شدن")

    await event.edit(f"دستور نامعتبره. برای وضعیتِ کامل: `{PREFIX}ردیاب`")
