"""Repository ردیابِ ویرایش/حذف: کانال‌های مقصد + کشِ پیام‌ها (tracked_messages)."""
import datetime as dt

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..db.engine import session_scope
from ..db.models_ext import MessageTrackerChannel, TrackedMessage


async def list_channels() -> dict:
    """chat_id (رشته) -> title"""
    async with session_scope() as session:
        rows = (await session.execute(select(MessageTrackerChannel))).scalars().all()
        return {str(row.chat_id): row.title for row in rows}


async def upsert_channel(chat_id: int, title: str) -> None:
    async with session_scope() as session:
        stmt = pg_insert(MessageTrackerChannel).values(chat_id=chat_id, title=title)
        stmt = stmt.on_conflict_do_update(
            index_elements=[MessageTrackerChannel.chat_id], set_={"title": title}
        )
        await session.execute(stmt)


async def remove_channel(chat_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            delete(MessageTrackerChannel).where(MessageTrackerChannel.chat_id == chat_id)
        )


async def clear_channels() -> None:
    async with session_scope() as session:
        await session.execute(delete(MessageTrackerChannel))


# ---------------------------------------------------------- کشِ پیام‌ها ---
def _to_dict(row) -> dict:
    return {c.name: getattr(row, c.name) for c in TrackedMessage.__table__.columns}


async def get_message(chat_id: int, msg_id: int):
    async with session_scope() as session:
        row = await session.get(TrackedMessage, (chat_id, msg_id))
        return _to_dict(row) if row else None


async def purge_older_than(hours: int) -> None:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    async with session_scope() as session:
        await session.execute(delete(TrackedMessage).where(TrackedMessage.cached_at < cutoff))


async def save_message(data: dict) -> None:
    data = {**data, "cached_at": func.now()}  # ویرایش، مهلت رو از نو شروع می‌کنه
    async with session_scope() as session:
        stmt = pg_insert(TrackedMessage).values(**data)
        stmt = stmt.on_conflict_do_update(
            index_elements=[TrackedMessage.chat_id, TrackedMessage.msg_id],
            set_={k: v for k, v in data.items() if k not in ("chat_id", "msg_id")},
        )
        await session.execute(stmt)


async def set_archived(chat_id: int, msg_id: int, archive_chat_id: int, archive_msg_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            update(TrackedMessage)
            .where(TrackedMessage.chat_id == chat_id, TrackedMessage.msg_id == msg_id)
            .values(archive_chat_id=archive_chat_id, archive_msg_id=archive_msg_id)
        )


async def pop_messages(chat_id, msg_ids: list) -> list:
    """ردیف‌های حذف‌شده رو برمی‌گردونه و پاک می‌کنه. chat_id=None یعنی پیوی/گروهِ‌ساده."""
    scope = (
        (TrackedMessage.is_channel.is_(False),)
        if chat_id is None
        else (TrackedMessage.chat_id == chat_id,)
    )
    async with session_scope() as session:
        stmt = delete(TrackedMessage).where(*scope, TrackedMessage.msg_id.in_(msg_ids))
        rows = (await session.execute(stmt.returning(TrackedMessage))).scalars().all()
        return [_to_dict(r) for r in sorted(rows, key=lambda r: r.msg_id)]
