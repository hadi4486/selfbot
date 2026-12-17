from .conftest import requires_db


@requires_db
async def test_gather_and_apply_config_snapshot_roundtrip():
    from bot.handlers.backup import _apply_config_snapshot, _gather_config_snapshot
    from bot.storage.assistant_store import assistant_state
    from bot.storage.notes_store import load_notes, save_note

    await save_note("hello", "world")
    snapshot = await _gather_config_snapshot()
    assert snapshot["_kind"] == "selfbot_config_backup"
    assert snapshot["notes"]["hello"] == "world"

    snapshot["notes"]["hello2"] = "world2"
    snapshot["assistant"]["text"] = "restored text"
    applied = await _apply_config_snapshot(snapshot)
    assert "یادداشت‌ها" in applied
    assert "منشی" in applied

    notes = await load_notes()
    assert notes["hello2"] == "world2"
    assert assistant_state["text"] == "restored text"


@requires_db
async def test_schedule_windows_survive_backup_roundtrip():
    from bot.handlers.backup import _apply_config_snapshot, _gather_config_snapshot
    from bot.storage.assistant_store import add_schedule_window, assistant_state, clear_schedule_windows

    await clear_schedule_windows()
    await add_schedule_window("خواب", 23 * 60, 8 * 60)
    assistant_state["schedule_enabled"] = True

    snapshot = await _gather_config_snapshot()
    assert snapshot["assistant"]["schedule_enabled"] is True
    assert snapshot["assistant"]["schedule_windows"] == [
        {"label": "خواب", "start_minute": 23 * 60, "end_minute": 8 * 60}
    ]

    # وانمود کن یه بکاپِ قدیمی‌تر داریم با یه بازه‌ی متفاوت و لایه‌ی خاموش -
    # بازگردانی باید کاملاً جایگزین کنه (نه merge با چیزی که الان هست).
    snapshot["assistant"]["schedule_enabled"] = False
    snapshot["assistant"]["schedule_windows"] = [
        {"label": "کاری", "start_minute": 9 * 60, "end_minute": 13 * 60}
    ]
    await _apply_config_snapshot(snapshot)

    assert assistant_state["schedule_enabled"] is False
    assert len(assistant_state["schedule_windows"]) == 1
    restored = assistant_state["schedule_windows"][0]
    assert (restored["label"], restored["start_minute"], restored["end_minute"]) == ("کاری", 9 * 60, 13 * 60)


@requires_db
async def test_all_sections_roundtrip_including_channel_copy():
    """هر بخشی که قبلاً از بکاپ جا می‌افتاد (کپی کانال، قوانین، پروفایل، ...) باید برگرده."""
    from bot import backup_tables
    from bot.db.engine import session_scope
    from bot.db.models_ext import (
        ChannelCopyJob, ChannelCopyTarget, NotificationRule, PriceAlert, UserProfile,
    )
    from bot.handlers.backup import _apply_config_snapshot, _gather_config_snapshot
    from sqlalchemy import delete, select

    async with session_scope() as session:
        session.add(ChannelCopyTarget(name="مقصد۱", chat_id=-100123, title="T"))
        child = ChannelCopyJob(source_id=1, dest_id=2, last_id=50, copied=40, status="paused")
        session.add(child)
        await session.flush()
        session.add(ChannelCopyJob(source_id=3, dest_id=4, status="running", children=str(child.id)))
        session.add(NotificationRule(name="r", trigger_type="keyword", trigger_value="x", action_type="notify"))
        session.add(PriceAlert(chat_id=1, item_key="usd", item_label="دلار", direction="above", target_price=10.0))
        session.add(UserProfile(user_id=7, tags="VIP", is_vip=True))

    snapshot = await _gather_config_snapshot()
    for key in ("channel_copy_targets", "channel_copy_jobs", "notification_rules",
                "price_alerts", "user_profiles", "settings"):
        assert key in snapshot
    assert snapshot["_version"] == 5

    async with session_scope() as session:
        for model in (ChannelCopyJob, ChannelCopyTarget, NotificationRule, PriceAlert, UserProfile):
            await session.execute(delete(model))

    applied = await _apply_config_snapshot(snapshot)
    assert any("کپی کانال" in a for a in applied)

    async with session_scope() as session:
        targets = (await session.execute(select(ChannelCopyTarget))).scalars().all()
        jobs = (await session.execute(select(ChannelCopyJob).order_by(ChannelCopyJob.id))).scalars().all()
        assert [t.name for t in targets] == ["مقصد۱"]
        assert len(jobs) == 2
        assert all(j.status != "running" for j in jobs)          # running → paused
        assert jobs[0].last_id == 50 and jobs[0].copied == 40    # نقطه‌ی ادامه حفظ می‌شه
        assert jobs[1].children == str(jobs[0].id)               # children به id جدید نگاشت شد

    # idempotent: بازیابیِ دوباره، ردیفِ تکراری نمی‌سازه
    await _apply_config_snapshot(snapshot)
    async with session_scope() as session:
        assert len((await session.execute(select(ChannelCopyJob))).scalars().all()) == 2
        assert len((await session.execute(select(PriceAlert))).scalars().all()) == 1


def test_remap_children_and_row_cleaning():
    from bot.backup_tables import _remap_children

    assert _remap_children("5, 6,x,9", {5: 50, 6: 60}) == "50,60"
    assert _remap_children("", {1: 2}) == ""
