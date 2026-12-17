"""تست‌های بخش «سرگرمی» مینی‌اپ (منطقِ بازی‌های همزمان) — بدونِ تلگرام."""
import pytest

pytest.importorskip("aiohttp")
pytest.importorskip("telethon")

from aiohttp import web  # noqa: E402

from bot import miniapp_fun as mf  # noqa: E402


def test_love_is_deterministic_and_order_free():
    a = mf.play_love({"a": "علی", "b": "سارا"})
    b = mf.play_love({"a": "سارا", "b": "علی"})
    assert a["percent"] == b["percent"] and 0 <= a["percent"] <= 100


def test_random_and_choose_validation():
    r = mf.play_random({"min": 9, "max": 3})
    assert "عدد تصادفی" in r["text"]
    with pytest.raises(ValueError):
        mf.play_random({"min": "x", "max": 3})
    with pytest.raises(ValueError):
        mf.play_choose({"options": "فقط‌یکی"})
    assert "انتخاب شد" in mf.play_choose({"options": "الف, ب"})["text"]


def test_rps_and_slot_outcomes():
    assert mf.play_rps({"choice": "سنگ"})["outcome"] in ("win", "lose", "draw")
    with pytest.raises(ValueError):
        mf.play_rps({"choice": "x"})
    assert len(mf.play_slot({})["reels"]) == 3


def test_text_effects():
    assert mf.play_reverse({"text": "abc"})["text"] == "cba"
    assert mf.play_mock({"text": "abcd"})["text"] == "AbCd"
    with pytest.raises(ValueError):
        mf.play_mock({"text": " "})


def test_route_registered():
    app = web.Application()
    mf.register(app)
    assert "/api/fun/play" in {r.resource.canonical for r in app.router.routes()}
