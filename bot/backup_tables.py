"""
بکاپ/بازیابیِ عمومیِ جدول‌های دیتابیس (مکمّلِ `_gather_config_snapshot`).

بخش‌هایی که قبلاً توی بکاپ نبودن (کپی کانال، قوانین اعلان/اتوماسیون، پروفایل
کاربران، صندوق ورودی، یادآورهای تکراری، هشدار قیمت، اخطارهای کاربران، لاگ
فعالیت گروه، نظرسنجی‌ها، اتاق فرار، تنظیماتِ key-value) از همین‌جا dump و
restore می‌شن.

اصول:
  • هر جدول یک «کلیدِ طبیعی» داره؛ بازیابی idempotent است (دوباره‌اجرا کردن
    ردیفِ تکراری نمی‌سازه، فقط مقدارها رو به‌روز می‌کنه).
  • ستون‌های id خودکار موقعِ بازیابی نادیده گرفته می‌شن (DB خودش می‌ده)،
    به‌جز channel_copy_jobs که به‌خاطر فیلدِ children نگاشتِ id لازم داره.
  • ایندکسِ پیام‌ها (message_index) به‌خاطر حجم، توی فایلِ جداگانه‌ی
    gzip/JSONL بکاپ گرفته می‌شه (embedding ذخیره نمی‌شه؛ خودکار دوباره ساخته می‌شه).
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from sqlalchemy import DateTime, select

from .db.engine import session_scope
from .db.models import RecurringJob
from .db.models_ext import (
    AutomationRule,
    ChannelCopyJob,
    ChannelCopyTarget,
    EscapeDaily,
    EscapeScore,
    EscapeSession,
    GroupActivityLog,
    GroupPoll,
    GroupUserWarning,
    InboxItem,
    MessageIndex,
    NotificationRule,
    PriceAlert,
    Setting,
    UserProfile,
)

logger = logging.getLogger("selfbot.backup_tables")

INDEX_KIND = "selfbot_message_index_backup"
INDEX_FILE_PREFIX = "selfbot_message_index_"


@dataclass(frozen=True)
class TableSpec:
    key: str                      # اسمِ بخش توی JSON
    model: Any
    natural_key: tuple[str, ...]  # ستون‌هایی که ردیف رو یکتا می‌کنن
    label: str                    # اسمِ فارسی برای پیامِ «بازیابی شد»
    update_existing: bool = True  # اگه ردیف بود، مقدارها به‌روز بشن؟
    skip_columns: tuple[str, ...] = field(default_factory=tuple)


TABLE_SPECS: tuple[TableSpec, ...] = (
    TableSpec("channel_copy_targets", ChannelCopyTarget, ("name",), "مقصدهای کپی کانال"),
    # channel_copy_jobs جداگانه هندل می‌شه (نگاشت id برای children)
    TableSpec("notification_rules", NotificationRule,
              ("name", "trigger_type", "trigger_value", "action_type"), "قوانین اعلان"),
    TableSpec("automation_rules", AutomationRule,
              ("name", "event_type", "action_type", "action_value"), "قوانین اتوماسیون"),
    TableSpec("user_profiles", UserProfile, ("user_id",), "پروفایل کاربران"),
    TableSpec("inbox_items", InboxItem, ("chat_id", "message_id"), "صندوق ورودی"),
    TableSpec("recurring_jobs", RecurringJob,
              ("chat_id", "text", "kind", "interval_seconds", "daily_hour", "daily_minute"),
              "یادآورهای تکراری"),
    TableSpec("price_alerts", PriceAlert,
              ("chat_id", "item_key", "direction", "target_price"), "هشدارهای قیمت"),
    TableSpec("group_user_warnings", GroupUserWarning, ("chat_id", "user_id"), "اخطارهای کاربران"),
    TableSpec("group_activity_log", GroupActivityLog, ("chat_id", "log_date"), "لاگ فعالیت گروه‌ها"),
    TableSpec("group_polls", GroupPoll, ("chat_id", "message_id"), "نظرسنجی‌ها"),
    TableSpec("escape_sessions", EscapeSession, ("chat_id", "user_id"), "نشست‌های اتاق فرار"),
    TableSpec("escape_scores", EscapeScore,
              ("chat_id", "user_id", "scenario", "score", "elapsed_seconds", "created_at"),
              "امتیازهای اتاق فرار", update_existing=False),
    TableSpec("escape_daily", EscapeDaily, ("chat_id", "user_id", "day"), "چالش روزانه‌ی اتاق فرار"),
    TableSpec("settings", Setting, ("key",), "تنظیمات key-value"),
)

JOB_KEY = "channel_copy_jobs"
JOB_LABEL = "کارهای کپی کانال"


# ----------------------------------------------------------------- سریال‌سازی ---
def _col_names(model) -> list[str]:
    return [c.name for c in model.__table__.columns]


def _ser(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return None  # داده‌ی باینری (embedding) بکاپ گرفته نمی‌شه
    return value


def row_to_dict(obj: Any, *, drop_binary: bool = True) -> dict:
    return {name: _ser(getattr(obj, name)) for name in _col_names(type(obj))}


def _parse_dt(value: Any, tz_aware: bool) -> Optional[dt.datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        d = value
    else:
        try:
            d = dt.datetime.fromisoformat(str(value))
        except ValueError:
            return None
    if tz_aware and d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    if not tz_aware and d.tzinfo is not None:
        d = d.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return d


def _clean_row(model, raw: dict, *, drop_pk: bool = True, skip: Iterable[str] = ()) -> dict:
    """فقط ستون‌های شناخته‌شده؛ تاریخ‌ها به datetime؛ id های autoincrement حذف."""
    out: dict[str, Any] = {}
    skip = set(skip)
    for col in model.__table__.columns:
        if col.name in skip or col.name not in raw:
            continue
        if drop_pk and col.primary_key and col.autoincrement is not False and col.name == "id":
            continue
        val = raw[col.name]
        if isinstance(col.type, DateTime):
            val = _parse_dt(val, getattr(col.type, "timezone", False))
        out[col.name] = val
    return out


# ------------------------------------------------------------------- Dump ---
async def dump_tables() -> dict[str, list[dict]]:
    """همه‌ی جدول‌های TABLE_SPECS + کارهای کپی کانال → {section: [rows]}."""
    result: dict[str, list[dict]] = {}
    async with session_scope() as session:
        for spec in TABLE_SPECS:
            rows = (await session.execute(select(spec.model))).scalars().all()
            result[spec.key] = [row_to_dict(r) for r in rows]
        jobs = (await session.execute(select(ChannelCopyJob))).scalars().all()
        result[JOB_KEY] = [row_to_dict(j) for j in jobs]
    return result


# ---------------------------------------------------------------- Restore ---
async def _upsert_rows(session, spec: TableSpec, rows: list) -> int:
    count = 0
    model = spec.model
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        data = _clean_row(model, raw, skip=spec.skip_columns)
        if any(k not in data for k in spec.natural_key):
            continue
        stmt = select(model)
        for k in spec.natural_key:
            col = getattr(model, k)
            stmt = stmt.where(col.is_(None) if data[k] is None else col == data[k])
        try:
            async with session.begin_nested():
                existing = (await session.execute(stmt)).scalars().first()
                if existing is None:
                    session.add(model(**data))
                elif spec.update_existing:
                    for k, v in data.items():
                        if k not in spec.natural_key:
                            setattr(existing, k, v)
                else:
                    continue
                await session.flush()
            count += 1
        except Exception:  # یک ردیفِ خراب نباید کلِ بازیابی رو بخوابونه
            logger.exception("restore row failed in %s", spec.key)
    return count


def _remap_children(children: str, id_map: dict[int, int]) -> str:
    ids = []
    for part in str(children or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) in id_map:
            ids.append(str(id_map[int(part)]))
    return ",".join(ids)


async def _restore_jobs(session, rows: list) -> int:
    """
    کارهای کپی کانال: ردیفِ تکراری (source/dest/created_at) ساخته نمی‌شه.
    وضعیتِ running بعد از بازیابی → paused (تا خودکار و بدونِ اجازه شروع نشه)،
    و شناسه‌های children به idهای جدید نگاشت می‌شن.
    """
    id_map: dict[int, int] = {}
    created: list[ChannelCopyJob] = []
    count = 0
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        data = _clean_row(ChannelCopyJob, raw)
        old_id = raw.get("id")
        if "source_id" not in data or "dest_id" not in data:
            continue
        stmt = select(ChannelCopyJob).where(
            ChannelCopyJob.source_id == data["source_id"],
            ChannelCopyJob.dest_id == data["dest_id"],
        )
        if data.get("created_at") is not None:
            stmt = stmt.where(ChannelCopyJob.created_at == data["created_at"])
        try:
            async with session.begin_nested():
                existing = (await session.execute(stmt)).scalars().first()
                if existing is not None:
                    if isinstance(old_id, int):
                        id_map[old_id] = existing.id
                    continue
                if data.get("status") == "running":
                    data["status"] = "paused"
                obj = ChannelCopyJob(**data)
                session.add(obj)
                await session.flush()
                if isinstance(old_id, int):
                    id_map[old_id] = obj.id
                created.append(obj)
            count += 1
        except Exception:
            logger.exception("restore row failed in %s", JOB_KEY)
    for obj in created:
        if obj.children:
            obj.children = _remap_children(obj.children, id_map)
    await session.flush()
    return count


async def restore_tables(data: dict) -> list[str]:
    """بخش‌های جدولیِ بکاپ رو برمی‌گردونه. خروجی: برچسب‌های فارسیِ بخش‌های اعمال‌شده."""
    applied: list[str] = []
    async with session_scope() as session:
        for spec in TABLE_SPECS:
            rows = data.get(spec.key)
            if isinstance(rows, list) and rows:
                n = await _upsert_rows(session, spec, rows)
                if n:
                    applied.append(f"{spec.label} ({n})")
        jobs = data.get(JOB_KEY)
        if isinstance(jobs, list) and jobs:
            n = await _restore_jobs(session, jobs)
            if n:
                applied.append(f"{JOB_LABEL} ({n})")
    return applied


# ---------------------------------------------------------- Message index ---
_INDEX_COLS = (
    "chat_id", "message_id", "chat_title", "chat_username", "chat_kind",
    "sender_id", "sender_name", "is_out", "text", "norm_text", "date",
)


async def export_message_index(path: str, *, batch: int = 2000) -> int:
    """ایندکسِ پیام‌ها رو (بدونِ embedding) به‌صورتِ JSONL فشرده توی path می‌نویسه."""
    total = 0
    last_id = 0
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(json.dumps({"_kind": INDEX_KIND, "_version": 1,
                             "created_at": dt.datetime.now(dt.timezone.utc).isoformat()},
                            ensure_ascii=False) + "\n")
        while True:
            async with session_scope() as session:
                rows = (await session.execute(
                    select(MessageIndex).where(MessageIndex.id > last_id)
                    .order_by(MessageIndex.id).limit(batch)
                )).scalars().all()
                if not rows:
                    break
                for r in rows:
                    item = {c: _ser(getattr(r, c)) for c in _INDEX_COLS}
                    fh.write(json.dumps(item, ensure_ascii=False) + "\n")
                last_id = rows[-1].id
                total += len(rows)
    return total


async def import_message_index(path: str, *, batch: int = 500) -> int:
    """فایلِ خروجیِ export_message_index رو برمی‌گردونه (ردیف‌های تکراری نادیده گرفته می‌شن)."""
    from .repositories import message_index_repo

    total = 0
    buf: list[dict] = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        header = json.loads(fh.readline() or "{}")
        if header.get("_kind") != INDEX_KIND:
            raise ValueError("این فایل، بکاپِ ایندکسِ پیام‌های سلف‌بات نیست")
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
                row = {c: raw.get(c) for c in _INDEX_COLS}
                row["date"] = _parse_dt(row["date"], True)
                if row["date"] is None or row["chat_id"] is None or row["message_id"] is None:
                    continue
                row["text"] = row["text"] or ""
                row["norm_text"] = row["norm_text"] or ""
                row["chat_kind"] = row["chat_kind"] or "user"
                row["is_out"] = bool(row["is_out"])
            except (ValueError, TypeError):
                continue
            buf.append(row)
            if len(buf) >= batch:
                total += await message_index_repo.insert_many(buf)
                buf = []
        if buf:
            total += await message_index_repo.insert_many(buf)
    return total
