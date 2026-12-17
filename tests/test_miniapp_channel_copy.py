"""تست‌های بخش «کپی کانال» مینی‌اپ (ساخت توکن‌ها، مسیرها، nonce) — بدونِ تلگرام."""
import re

import pytest

pytest.importorskip("aiohttp")
pytest.importorskip("telethon")

from aiohttp import web  # noqa: E402

from bot import miniapp_channel_copy as mcc  # noqa: E402
from bot import miniapp_v2  # noqa: E402
from bot.channel_copy_core import parse_start_args  # noqa: E402


def _parse(data, src="-1001,-1002", dst="-1009"):
    return parse_start_args(mcc._build_tokens(src, dst, data))


def test_plain_start():
    s, d, fid, fd, drop, _ = _parse({})
    assert (s, d, fid, fd, drop) == ("-1001,-1002", "-1009", 0, None, True)


def test_date_time_id_and_author():
    _, _, fid, fd, drop, _ = _parse(
        {"from_date": "1403/05/01", "from_time": "10:30", "from_id": 1200, "with_author": True}
    )
    assert fid == 1199 and fd is not None and (fd.hour, fd.minute) == (10, 30) and drop is False


def test_invalid_inputs():
    with pytest.raises(ValueError):
        _parse({"from_date": "1403/13/45"})
    with pytest.raises(ValueError):
        mcc._build_tokens("-1001", "-1009", {"from_id": "abc"})
    with pytest.raises(ValueError):
        mcc._build_tokens("-1001", "-1009", {"from_id": 0 - 5})


def test_routes_registered_and_delete_needs_nonce():
    app = web.Application()
    mcc.register(app)
    paths = {r.resource.canonical for r in app.router.routes()}
    assert {"/api/channelcopy", "/api/channelcopy/start", "/api/channelcopy/{id}"} <= paths
    assert any(m == "DELETE" and rx.match("/api/channelcopy/7") for m, rx in miniapp_v2._SENSITIVE)
    assert miniapp_v2._HEAVY.match("/api/channelcopy/start")
