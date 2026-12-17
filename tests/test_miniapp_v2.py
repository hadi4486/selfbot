"""تست‌های لایه‌ی امنیت و منطق اعتبارسنجی مینی‌اپ (نسخه‌ی ۲).

سرور واقعی aiohttp (aiohttp.test_utils) بدون نیاز به دیتابیس/تلگرام: فقط endpointهایی که
به‌خودیِ‌خود وابسته به DB نیستند و یک endpoint حساسِ ساختگی برای تست nonce.
"""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot import config, runtime
from bot import miniapp, miniapp_core as core, miniapp_v2

TOKEN = "123456:TEST_TOKEN_for_unit_tests_only_0000"
OWNER = 4242


def make_init_data(user_id=OWNER, auth_date=None, token=TOKEN, tamper=False) -> str:
    auth_date = int(time.time()) if auth_date is None else auth_date
    pairs = {"auth_date": str(auth_date), "query_id": "AAH", "user": json.dumps({"id": user_id, "first_name": "T"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if tamper:
        pairs["user"] = json.dumps({"id": 1, "first_name": "evil"})
    return urlencode(pairs)


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(config, "BOT_TOKEN", TOKEN)
    monkeypatch.setattr(runtime, "SELF_ID", OWNER, raising=False)
    miniapp_v2._limiter._hits.clear()
    miniapp_v2._fail._hits.clear()
    core.AUDIT.clear()


async def _client():
    app = web.Application(
        middlewares=[miniapp_v2.guard_middleware, miniapp._auth_middleware, miniapp_v2.user_middleware],
        client_max_size=6 * 1024 * 1024)

    async def ok(request):
        return web.json_response({"ok": True})

    async def slow(request):
        import asyncio
        await asyncio.sleep(5)
        return web.json_response({"ok": True})

    app.on_response_prepare.append(miniapp_v2._security_headers)
    app.router.add_get("/api/nonce", miniapp_v2.nonce_get)
    app.router.add_get("/api/system", miniapp_v2.system_get)
    app.router.add_get("/api/logs", miniapp_v2.logs_get)
    app.router.add_get("/api/ping", ok)
    app.router.add_get("/api/slow", slow)
    app.router.add_post("/api/plugins/{name}/x", ok)
    app.router.add_delete("/api/plugins/{name}", ok)
    app.router.add_post("/api/echo", ok)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


H = lambda **kw: {"X-Init-Data": make_init_data(**kw)}


# --- initData ---------------------------------------------------------------
def test_init_data_validation_cases():
    v = miniapp.validate_init_data
    assert v(make_init_data(), TOKEN)["id"] == OWNER
    assert v(make_init_data(tamper=True), TOKEN) is None
    assert v(make_init_data(token="999:other"), TOKEN) is None
    assert v(make_init_data(auth_date=int(time.time()) - 10 * 86400), TOKEN) is None
    assert v(make_init_data(auth_date=int(time.time()) + 3600), TOKEN) is None   # تاریخ آینده
    assert v("", TOKEN) is None and v("garbage", TOKEN) is None


# --- auth + headers ---------------------------------------------------------
async def test_unauthenticated_and_foreign_user_are_rejected(patched):
    c = await _client()
    try:
        assert (await c.get("/api/ping")).status == 401
        assert (await c.get("/api/ping", headers={"X-Init-Data": "x"})).status == 401
        assert (await c.get("/api/ping", headers=H(user_id=999))).status == 403
        r = await c.get("/api/ping", headers=H())
        assert r.status == 200
        assert r.headers["Cache-Control"] == "no-store"
        assert r.headers["X-Content-Type-Options"] == "nosniff"
    finally:
        await c.close()


async def test_repeated_auth_failures_get_blocked(patched):
    c = await _client()
    try:
        for _ in range(miniapp_v2.RL_FAIL[0]):
            await c.get("/api/ping")
        r = await c.get("/api/ping", headers=H())   # حتی درخواست معتبر از همان IP موقتاً بلاک است
        assert r.status == 429
    finally:
        await c.close()


async def test_per_user_rate_limit(patched, monkeypatch):
    monkeypatch.setattr(miniapp_v2, "RL_GENERAL", (3, 60.0))
    c = await _client()
    try:
        codes = [(await c.get("/api/ping", headers=H())).status for _ in range(5)]
        assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]
    finally:
        await c.close()


# --- nonce (ضدِ replay) -----------------------------------------------------
async def test_sensitive_route_requires_single_use_nonce(patched):
    c = await _client()
    try:
        r = await c.delete("/api/plugins/foo", headers=H())
        assert r.status == 428
        nonce = (await (await c.get("/api/nonce", headers=H())).json())["nonce"]
        r = await c.delete("/api/plugins/foo", headers={**H(), "X-Nonce": nonce})
        assert r.status == 200
        r = await c.delete("/api/plugins/foo", headers={**H(), "X-Nonce": nonce})   # replay
        assert r.status == 428
        assert (await c.post("/api/plugins/foo/x", headers=H())).status == 200      # مسیر غیرحساس
    finally:
        await c.close()


async def test_mutations_are_audited_and_body_capped(patched):
    c = await _client()
    try:
        await c.post("/api/echo", json={"a": 1}, headers=H())
        assert any(a["path"] == "/api/echo" and a["method"] == "POST" for a in core.AUDIT)
        r = await c.post("/api/echo", data="x" * (miniapp_v2.MAX_BODY + 10), headers=H())
        assert r.status == 413
    finally:
        await c.close()


async def test_timeout_returns_504(patched, monkeypatch):
    monkeypatch.setattr(miniapp_v2, "REQUEST_TIMEOUT", 0.05)
    c = await _client()
    try:
        assert (await c.get("/api/slow", headers=H())).status == 504
    finally:
        await c.close()


async def test_system_and_logs_endpoints(patched):
    c = await _client()
    try:
        j = await (await c.get("/api/system", headers=H())).json()
        assert "uptime_s" in j and "cpu" in j and "timezone_offset" in j
        r = await c.get("/api/logs?level=ERROR&limit=5", headers=H())
        assert r.status == 200 and isinstance((await r.json())["items"], list)
        assert (await c.get("/api/logs?limit=abc", headers=H())).status == 400
    finally:
        await c.close()


# --- اعتبارسنجی قوانین اتوماسیون -------------------------------------------
def test_validate_rule_accepts_valid_and_rejects_invalid():
    v = miniapp_v2._validate_rule
    ok = v({"name": "سلام", "event_type": "message", "action_type": "reply", "action_value": "hi",
            "condition": "سلام in message"})
    assert ok["condition"] == "سلام in message"
    assert v({"name": "g", "event_type": "message", "action_type": "guard", "action_value": "spam:on"})
    assert v({"name": "b", "event_type": "message", "action_type": "backup"})["action_value"] == ""
    for bad in (
        {"name": "", "event_type": "message", "action_type": "reply", "action_value": "x"},
        {"name": "a", "event_type": "nope", "action_type": "reply", "action_value": "x"},
        {"name": "a", "event_type": "message", "action_type": "rm -rf", "action_value": "x"},
        {"name": "a", "event_type": "message", "action_type": "reply"},                              # مقدار لازم
        {"name": "a", "event_type": "message", "action_type": "guard", "action_value": "spam"},
        {"name": "a", "event_type": "message", "action_type": "reply", "action_value": "x", "condition": "1==1; drop"},
        {"name": "a" * 65, "event_type": "message", "action_type": "reply", "action_value": "x"},
        {"name": "a", "event_type": "message", "action_type": "reply", "action_value": "x" * 1001},
    ):
        with pytest.raises(ValueError):
            v(bad)


def test_validate_rule_equality_conditions():
    v = miniapp_v2._validate_rule
    base = {"name": "a", "event_type": "message", "action_type": "reply", "action_value": "x"}
    assert v({**base, "condition": "sender_id == 123"})["condition"] == "sender_id == 123"
    assert v({**base, "condition": "chat_id == -100123"})
    with pytest.raises(ValueError):
        v({**base, "condition": "user_id == 1"})


# --- بکاپ -------------------------------------------------------------------
def _snap(**over):
    d = {"_kind": "selfbot_config_backup", "_version": 4, "created_at": "2026-01-01T00:00:00+00:00",
         "notes": {"a": "b"}, "tasks": [1, 2]}
    d.update(over)
    return json.dumps(d).encode()


def test_verify_snapshot():
    v = miniapp_v2.verify_snapshot
    r = v(_snap())
    assert r["ok"] and r["sections"] == {"notes": 1, "tasks": 2} and len(r["sha256"]) == 64
    assert "wrong_kind" in v(_snap(_kind="x"))["problems"]
    assert "version_too_new" in v(_snap(_version=99))["problems"]
    assert "missing_version" in v(_snap(_version="4"))["problems"]
    assert "bad_notes_section" in v(_snap(notes=[1]))["problems"]
    assert "not_valid_json" in v(b"{oops")["problems"]
    assert "not_an_object" in v(b"[1]")["problems"]
    assert "not_valid_json" in v(b"\xff\xfe")["problems"]
    assert "file_too_large" in v(b" " * (miniapp_v2.MAX_BACKUP_BYTES + 1))["problems"]
    assert not v(b"{}")["ok"]


# --- قیمت لحظه‌ای ------------------------------------------------------------
_GROUPS = [("ارز", "💵", [("price_dollar_rl", "دلار", "ریال"), ("price_eur", "یورو", "ریال")]),
           ("طلا", "🥇", [("ons", "انس", "دلار")])]


def test_build_prices_parses_and_handles_missing():
    cur = {"price_dollar_rl": {"p": "1,234,500", "h": "1,240,000", "l": "1,200,000", "d": "5,000", "dp": "0.4", "dt": "high", "t": "12:30"},
           "ons": {"p": "2,650.75", "d": "-12.5", "dt": "low"}}
    g = miniapp_v2.build_prices(cur, _GROUPS)
    usd, eur = g[0]["items"]
    assert usd["price"] == 1234500 and usd["change"] == 5000 and usd["direction"] == "up" and usd["change_pct"] == 0.4
    assert usd["high"] == 1240000 and usd["time"] == "12:30"
    assert eur == {"key": "price_eur", "label": "یورو", "unit": "ریال", "price": None}      # نبودن در فید
    ons = g[1]["items"][0]
    assert ons["price"] == 2650.75 and ons["change"] == -12.5 and ons["direction"] == "down"


def test_build_prices_is_robust_to_garbage():
    g = miniapp_v2.build_prices({"price_eur": {"p": "abc"}, "price_dollar_rl": {"p": "nan"}, "ons": {"p": "100", "d": "x", "dt": "weird"}}, _GROUPS)
    assert g[0]["items"][0]["price"] is None and g[0]["items"][1]["price"] is None
    ons = g[1]["items"][0]
    assert ons["price"] == 100 and ons["change"] is None and ons["direction"] is None


def test_build_prices_negative_sign_matches_direction():
    g = miniapp_v2.build_prices({"ons": {"p": "10", "d": "3", "dt": "low"}}, _GROUPS)
    assert g[1]["items"][0]["change"] == -3 and g[1]["items"][0]["direction"] == "down"
