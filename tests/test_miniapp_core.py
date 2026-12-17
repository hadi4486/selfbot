"""تست‌های هسته‌ی مینی‌اپ (بدون aiohttp/telethon/DB)."""
import logging
import time

from bot import miniapp_core as core


def test_scrub_hides_bot_token_bearer_and_keys():
    s = core.scrub("GET https://api.telegram.org/bot123456789:AAE-abcdefghijklmnopqrstuvwxyz1234/getMe failed")
    assert "AAE-abcdefghij" not in s and "bot***" in s
    assert "abcdef123456789012" not in core.scrub("Authorization: Bearer abcdef123456789012345")
    assert "sk-" in core.scrub("key sk-ABCDEFGHIJKLMNOPQRSTUV") and "ABCDEFGHIJKLMNOPQRSTUV" not in core.scrub("key sk-ABCDEFGHIJKLMNOPQRSTUV")
    assert "hunter2hunter2" not in core.scrub("password=hunter2hunter2")
    assert len(core.scrub("x" * 5000)) == 600


def test_rate_limiter_blocks_then_recovers():
    rl = core.RateLimiter()
    for i in range(3):
        assert rl.check("u", 3, 10, now=100.0 + i)[0]
    ok, wait = rl.check("u", 3, 10, now=103.0)
    assert not ok and 1 <= wait <= 10
    assert rl.check("u", 3, 10, now=111.0)[0]          # پنجره سر رفته
    assert rl.check("other", 3, 10, now=103.0)[0]      # کلیدها مستقل‌اند


def test_rate_limiter_memory_is_bounded():
    rl = core.RateLimiter(max_keys=50)
    for i in range(500):
        rl.check(f"k{i}", 5, 60, now=1000.0 + i * 0.001)
    assert len(rl._hits) <= 50


def test_nonce_single_use_user_bound_and_expiry():
    ns = core.NonceStore(ttl=10)
    n = ns.issue(7, now=0.0)
    assert not ns.consume(n, 8, now=1.0)               # کاربر دیگر
    n = ns.issue(7, now=0.0)
    assert ns.consume(n, 7, now=1.0)
    assert not ns.consume(n, 7, now=1.0)               # یک‌بارمصرف
    n2 = ns.issue(7, now=0.0)
    assert not ns.consume(n2, 7, now=50.0)             # منقضی
    assert not ns.consume("", 7) and not ns.consume("bogus", 7)


def test_nonce_store_bounded():
    ns = core.NonceStore(ttl=1000, max_items=20)
    for _ in range(100):
        ns.issue(1, now=0.0)
    assert len(ns._items) <= 20


def test_ring_log_filters_and_scrubs():
    h = core.RingLogHandler(capacity=5)
    lg = logging.getLogger("selfbot.test.ring")
    lg.setLevel(logging.INFO)
    lg.addHandler(h)
    try:
        lg.info("hello")
        lg.warning("careful token=abcdef123456")
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            lg.exception("failed")
        for i in range(10):
            lg.info("filler %d", i)
    finally:
        lg.removeHandler(h)
    assert len(h.records) == 5                           # سقف ظرفیت
    h2 = core.RingLogHandler()
    lg.addHandler(h2)
    try:
        lg.warning("careful token=abcdef123456")
        lg.error("bad thing")
    finally:
        lg.removeHandler(h2)
    errs = h2.query("ERROR")
    assert [r["msg"] for r in errs] == ["bad thing"]
    assert "abcdef123456" not in h2.query("WARNING")[1]["msg"]
    assert h2.query(q="BAD")[0]["msg"] == "bad thing"


def test_audit_records_and_is_bounded():
    core.AUDIT.clear()
    for i in range(700):
        core.audit(1, "POST", f"/api/x/{i}", 200, 3)
    assert len(core.AUDIT) == 500 and core.AUDIT[-1]["path"] == "/api/x/699"


def test_read_system_shape_and_cache():
    a = core.read_system(ttl=60)
    b = core.read_system(ttl=60)
    assert a is b                                        # از کش
    assert a["uptime_s"] >= 0 and a["process"]["pid"] > 0
    assert a["disk"] is None or 0 <= a["disk"]["percent"] <= 100
    if a["mem"]:
        assert 0 <= a["mem"]["percent"] <= 100
    time.sleep(0.05)
    c = core.read_system(ttl=0)
    assert c["cpu"]["percent"] is None or 0 <= c["cpu"]["percent"] <= 100
