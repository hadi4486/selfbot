"""دودِ UI مینی‌اپ با Chromium بدونِ سرور/تلگرام (اختیاری؛ نیاز: pip install playwright && playwright install chromium).

پاسخ‌های API فقط داخل این تست و با route-interception ساخته می‌شوند؛ هیچ‌چیز از این داده‌ها وارد محصول نمی‌شود.
اجرا:  python tools/ui_smoke.py [پوشه‌ی خروجی اسکرین‌شات]
"""
import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("ui_shots")
OUT.mkdir(exist_ok=True, parents=True)
NOW = time.time()
ISO = "2026-12-14T10:00:00+00:00"

FIX = {
    r"/api/nonce": {"nonce": "n"},
    r"/api/prices": {"fetched_at": NOW, "stale": False, "source": "tgju.org", "groups": [
        {"title": "ارز", "emoji": "💵", "items": [{"key": "price_dollar_rl", "label": "دلار آمریکا", "unit": "ریال", "price": 1234500, "high": 1240000, "low": 1200000, "change": 5000, "change_pct": 0.4, "direction": "up", "time": "12:30"}, {"key": "price_eur", "label": "یورو", "unit": "ریال", "price": None}]},
        {"title": "طلا", "emoji": "🥇", "items": [{"key": "ons", "label": "انس جهانی طلا", "unit": "دلار", "price": 2650.75, "change": -12.5, "change_pct": 0.5, "direction": "down"}, {"key": "geram18", "label": "طلای ۱۸ عیار", "unit": "ریال", "price": 58000000}]},
        {"title": "سکه", "emoji": "🪙", "items": [{"key": "sekee", "label": "سکه امامی", "unit": "ریال", "price": 450000000}]}]},
    r"/api/price/items": {"groups": [{"title": "ارز", "emoji": "💵", "items": [{"key": "price_dollar_rl", "label": "دلار آمریکا", "unit": "ریال"}, {"key": "price_eur", "label": "یورو", "unit": "ریال"}]}]},
    r"/api/price/current": {"prices": {"price_dollar_rl": 1234500}},
    r"/api/system": {"uptime_s": 98765, "cpu": {"percent": 37.5, "cores": 4, "load": [0.5, 0.4, 0.3]}, "mem": {"total": 2**31, "used": 2**30, "percent": 50.0}, "disk": {"total": 2**36, "used": 2**35, "percent": 50.0}, "process": {"rss": 150_000_000, "threads": 12, "pid": 1}, "timezone_offset": 3.5, "telegram_connected": True, "bot": "b"},
    r"/api/logs.*": {"items": [{"ts": NOW, "level": "ERROR", "logger": "selfbot.x", "msg": "boom <b>x</b>"}, {"ts": NOW, "level": "INFO", "logger": "selfbot.y", "msg": "ok"}]},
    r"/api/audit": {"items": [{"ts": NOW, "user": 1, "method": "POST", "path": "/api/send", "status": 200, "ms": 12}]},
    r"/api/notifications": {"items": [{"id": "a", "severity": "error", "title": "خطا <img src=x onerror=alert(1)>", "detail": "d", "ts": NOW, "go": "monitor"}]},
    r"/api/status": {"uptime": "۱ روز", "summary": "5/6 OK", "services": [{"name": "PostgreSQL", "ok": True, "kind": "service"}, {"name": "worker", "ok": False, "kind": "worker"}]},
    r"/api/overview": {"tasks_open": 3, "tasks_overdue": 1, "notes": 4, "reminders": 2, "next_reminder": {"text": "آب", "run_at": ISO}, "alerts": 1, "settings_on": 3, "settings_total": 8},
    r"/api/tasks": {"open": [{"id": 1, "text": "خرید", "due": ISO, "priority": 1, "done": False}], "done": [{"id": 2, "text": "تمام", "due": None, "priority": 0, "done": True}]},
    r"/api/stats": {"commands_total": 5, "messages_total": 9, "autopost_ok": 1, "errors": 0, "top_commands": [{"name": "پرسش", "count": 3}], "top_chats": [{"title": "گروه", "messages": 4, "commands": 1}]},
    r"/api/memory": {"items": [{"id": 1, "category": "پروژه‌ها", "key": "k", "value": "v"}], "categories": ["پروژه‌ها", "کاربران"]},
    r"/api/analytics.*": {"days": 14, "messages_daily": [{"date": f"2026-12-{i:02d}", "count": i * 3} for i in range(1, 15)], "index": {"total": 120, "embedded": 100, "first": ISO, "last": ISO, "top_chats": [{"id": 1, "title": "گروه", "count": 50}]}, "bot": {"commands_total": 40, "messages_total": 900, "errors": 2, "autopost_ok": 3, "autopost_fail": 1, "top_commands": [{"name": "پرسش", "count": 9}]}, "tasks": {"open": 3, "done": 5}, "automation": {"rules": 2, "enabled": 1, "runs": 4, "failed": 1}, "memory": {}, "ai": {"requests": 5, "errors": 1, "prompt_tokens": 100, "completion_tokens": 50, "last_latency_ms": 800, "last_error": None, "by_model": {}}, "log_errors": 1},
    r"/api/ai/info": {"configured": True, "provider_host": "api.example.com", "model": "m1", "models": ["m1", "m2"], "roles": {}, "max_tokens": 600, "timeout": 30, "embed_model": "e", "audio_configured": False, "usage": {"requests": 5, "errors": 1, "prompt_tokens": 100, "completion_tokens": 50, "last_error": "x"}, "editable": False, "note": "n"},
    r"/api/ai/chat": {"reply": "سلام! چطور کمک کنم؟", "model": "m1"},
    r"/api/ai/test": {"ok": True, "latency_ms": 420},
    r"/api/automation/history": {"items": [{"ts": NOW, "rule_id": 1, "name": "r1", "action": "reply", "ok": True, "error": ""}]},
    r"/api/automation": {"items": [{"id": 1, "name": "سلام", "enabled": True, "event_type": "message", "event_value": None, "condition": "سلام in message", "action_type": "reply", "action_value": "سلام 👋", "priority": 0, "live": True, "created_at": ISO}, {"id": 2, "name": "ورود", "enabled": False, "event_type": "user_join", "event_value": None, "condition": None, "action_type": "backup", "action_value": "", "priority": 0, "live": False, "created_at": ISO}], "meta": {"events": ["message", "schedule", "command", "user_join", "user_leave"], "live_events": ["message"], "actions": ["reply", "ai", "note", "schedule", "notify", "guard", "backup", "autopost"], "needs_value": ["reply"], "cooldown_s": 5}},
    r"/api/notify-rules": {"items": [{"id": 1, "name": "n1", "enabled": True, "trigger_type": "keyword", "trigger_value": "x", "action_type": "notify"}]},
    r"/api/backup/info": {"ok": True, "size": 2048, "sha256": "a" * 64, "problems": [], "version": 4, "sections": {"notes": 3, "tasks": 2}},
    r"/api/backup/list": {"items": [{"id": 5, "name": "selfbot_config_backup_20261201.json", "size": 2048, "date": ISO}]},
    r"/api/chats\?.*": {"items": [{"id": 111, "title": "دوستان", "type": "group", "unread": 3, "pinned": True, "date": ISO, "username": "friends", "bot": False, "fav": True, "label": "کار", "note": None}, {"id": 222, "title": "علی", "type": "user", "unread": 0, "pinned": False, "date": ISO, "username": None, "bot": False, "fav": False, "label": None, "note": None}], "total": 2},
    r"/api/chats/111": {"id": 111, "title": "دوستان", "fav": True, "label": "کار", "note": None},
    r"/api/chats/111/messages.*": {"items": [{"id": 9, "date": ISO, "text": "سلام <script>x</script>", "out": False, "sender": "علی", "sender_id": 2, "media": None, "reply_to": None, "pinned": False, "edited": None}, {"id": 10, "date": ISO, "text": "خوبی؟", "out": True, "sender": "من", "sender_id": 1, "media": "photo", "reply_to": 9, "pinned": True, "edited": ISO}], "next_before": 5},
    r"/api/search.*": {"q": "سلام", "results": {"tasks": {"items": [{"id": 1, "text": "سلام کن", "done": False}], "total": 1}, "notes": {"items": [], "total": 0}, "messages": {"items": [{"chat_id": 111, "message_id": 9, "chat": "دوستان", "text": "سلام", "date": ISO}], "total": None}, "logs": {"items": [], "total": 0}}},
}
FALLBACK = {"items": [], "tasks": [], "groups": [], "services": [], "settings": []}

PAGES = ["home", "prices", "tasks", "chats", "search", "automation", "monitor", "analytics", "notifs", "backup", "prefs", "ai", "more", "notes", "reminders", "settings", "status", "stats", "cmds", "memory", "plugins", "tools"]


def route(r):
    path = re.sub(r"^https?://[^/]+", "", r.request.url)
    for pat, body in FIX.items():
        if re.fullmatch(pat, path):
            return r.fulfill(status=200, content_type="application/json", body=json.dumps(body))
    return r.fulfill(status=200, content_type="application/json", body=json.dumps(FALLBACK))


def main():
    errors, results = [], []
    state = {"page": "-"}
    html = (ROOT / "miniapp" / "index.html").read_text(encoding="utf-8")
    with sync_playwright() as p:
        b = p.chromium.launch()
        for name, vp, mobile in (("mobile", {"width": 390, "height": 844}, True), ("desktop", {"width": 1280, "height": 800}, False)):
            for theme in ("dark", "light"):
                ctx = b.new_context(viewport=vp, is_mobile=mobile, has_touch=mobile, locale="fa-IR")
                ctx.add_init_script(f"window.localStorage.setItem('sb_theme','{theme}');window.Telegram={{WebApp:{{ready(){{}},expand(){{}},setHeaderColor(){{}},setBackgroundColor(){{}},initData:'x',initDataUnsafe:{{user:{{id:1,first_name:'هادی'}}}},colorScheme:'{theme}',onEvent(){{}},HapticFeedback:{{impactOccurred(){{}},notificationOccurred(){{}}}},BackButton:{{show(){{}},hide(){{}},onClick(){{}}}}}}}};")
                pg = ctx.new_page()
                pg.on("pageerror", lambda e, n=f"{name}/{theme}": errors.append(f"[{n}/{state['page']}] pageerror: {e}"))
                pg.on("console", lambda m, n=f"{name}/{theme}": errors.append(f"[{n}/{state['page']}] console.error: {m.text}") if m.type == "error" and "favicon" not in m.text and "telegram-web-app" not in m.text and "Failed to load resource" not in m.text else None)
                pg.route("**/api/**", route)
                pg.route("**/telegram.org/**", lambda r: r.fulfill(status=200, content_type="application/javascript", body=""))
                pg.route("http://app.test/", lambda r: r.fulfill(status=200, content_type="text/html", body=html))
                pg.goto("http://app.test/")
                pg.wait_for_selector("#hd h1")
                assert pg.evaluate("document.documentElement.dir") == "rtl", "RTL missing"
                assert pg.evaluate("document.documentElement.getAttribute('data-theme')") == theme
                for page in PAGES:
                    state["page"] = page
                    pg.evaluate(f"document.querySelector('[data-go=\"{page}\"]') ? 0 : 0")
                    pg.evaluate("""p => { const b = document.createElement('button'); b.dataset.go = p; b.style.display='none'; document.body.appendChild(b); b.click(); b.remove(); }""", page)
                    pg.wait_for_timeout(250)
                    overflow = pg.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 2")
                    if overflow:
                        errors.append(f"[{name}/{theme}/{page}] horizontal overflow")
                    if page in ("home", "prices", "chats", "automation", "monitor", "analytics", "ai", "more", "backup") and theme == "dark" or (page in ("analytics", "chats") and theme == "light"):
                        pg.screenshot(path=str(OUT / f"{name}_{theme}_{page}.png"))
                    results.append((name, theme, page))
                # قیمت لحظه‌ای: جستجو، فیلتر گروه، میان‌بر هشدار
                state["page"] = "prices-func"
                pg.evaluate("p => { const b=document.createElement('button'); b.dataset.go=p; document.body.appendChild(b); b.click(); b.remove(); }", "prices")
                pg.wait_for_selector("#pr-out .row")
                assert pg.locator("#pr-out .row").count() == 5, "expected 5 price rows"
                assert "۱٬۲۳۴" in pg.inner_text("#pr-out") or "123" in pg.inner_text("#pr-out"), "toman price missing"
                assert pg.locator("#pr-out .badge.ok").count() >= 1 and pg.locator("#pr-out .badge.bad").count() >= 1, "change badges"
                pg.fill("#pr-q", "سکه"); pg.wait_for_timeout(100)
                assert pg.locator("#pr-out .row").count() == 1, "search filter"
                pg.fill("#pr-q", ""); pg.click('[data-prg="طلا"]'); pg.wait_for_timeout(100)
                assert pg.locator("#pr-out .row").count() == 2, "group filter"
                pg.click('[data-prg=""]'); pg.click('[data-pr-alert="price_eur"]') if False else pg.click('[data-pr-alert="price_dollar_rl"]')
                pg.wait_for_selector("#al-item"); assert pg.input_value("#al-item") == "price_dollar_rl", "alert shortcut preselect"
                pg.keyboard.press("Escape"); pg.evaluate("document.querySelector('.sheet-bg')&&document.querySelector('.sheet-bg').remove()")
                # XSS: اعلان با payload باید escape شده باشد
                pg.click("#btn-bell"); pg.wait_for_selector(".sheet")
                assert pg.evaluate("!!document.querySelector('.sheet img')") is False, "XSS in notification!"
                pg.screenshot(path=str(OUT / f"{name}_{theme}_notifs_sheet.png"))
                ctx.close()
        b.close()
    print(f"pages visited: {len(results)}")
    if errors:
        print("\n".join(sorted(set(errors))))
        sys.exit(1)
    print("UI smoke: OK")


if __name__ == "__main__":
    main()
