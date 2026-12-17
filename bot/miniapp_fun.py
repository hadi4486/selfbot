"""API مینی‌اپ برای بخش «سرگرمی» (نسخه‌ی مینی‌اپیِ دستورهای `bot/handlers/fun.py`).

فقط بازی‌ها/ابزارهایی که بدونِ حالتِ چت کار می‌کنن اینجا هستن؛ داده‌ها (جواب‌های جادوگر، نمادهای اسلات،
سوال‌های «این یا اون»، فال، ترجمه‌ی کوییز) از همون ماژولِ fun.py گرفته می‌شن تا رفتار یکی بمونه.
بازی‌های وابسته به چت (مارپله، کلمه‌ساز، حدسِ کلمه، حافظه، اتاقِ فرار) فقط با دستورِ چت در دسترس‌اند.

  POST /api/fun/play   {"game": "...", ...ورودیِ هر بازی}  →  {"text": "...", ...}
  بازی‌ها: coin dice random choose rps slot 8ball love wyr fal quiz reverse mock
"""

import hashlib
import logging
import random
import re
import urllib.parse
from typing import Any, Dict

import aiohttp
from aiohttp import web

from . import runtime
from .miniapp import _bad, _body

logger = logging.getLogger("selfbot.miniapp.fun")

MAX_TEXT = 500
GAMES = ("coin", "dice", "random", "choose", "rps", "slot", "8ball", "love", "wyr", "fal", "quiz", "reverse", "mock")


def _fun():
    from .handlers import fun

    return fun


def _err(code: str, detail: str, status: int = 400) -> web.Response:
    return web.json_response({"error": code, "detail": detail}, status=status)


def _text_arg(data: Dict[str, Any], key: str = "text") -> str:
    return str(data.get(key) or "").strip()


# ---------------------------------------------------------------------------
# بازی‌های ساده (همه همزمان و بدون شبکه)
# ---------------------------------------------------------------------------
def play_coin(data):
    return {"text": f"🪙 {random.choice(['🦁 شیر', '✍️ خط'])}"}


def play_dice(data):
    n = random.randint(1, 6)
    return {"text": f"🎲 تاس: **{n}**", "value": n}


def play_random(data):
    try:
        lo, hi = int(data.get("min")), int(data.get("max"))
    except (TypeError, ValueError):
        raise ValueError("دو عدد صحیح وارد کن.")
    if lo > hi:
        lo, hi = hi, lo
    if hi - lo > 10**12:
        raise ValueError("بازه خیلی بزرگه.")
    return {"text": f"🎯 عدد تصادفی: **{random.randint(lo, hi)}**"}


def play_choose(data):
    raw = data.get("options")
    if isinstance(raw, list):
        options = [str(o).strip() for o in raw if str(o).strip()]
    else:
        arg = str(raw or "")
        options = [o.strip() for o in re.split(r",|\||\n|،", arg) if o.strip()]
        if len(options) < 2:
            options = [o.strip() for o in arg.split() if o.strip()]
    if len(options) < 2:
        raise ValueError("حداقل ۲ گزینه لازمه (با کاما یا خطِ جدید جداشون کن).")
    if len(options) > 50:
        raise ValueError("حداکثر ۵۰ گزینه.")
    return {"text": f"🎲 انتخاب شد: **{random.choice(options)}**"}


def play_rps(data):
    fun = _fun()
    arg = str(data.get("choice") or "").strip().lower()
    if arg not in fun._RPS_CANONICAL:
        raise ValueError("یکی از سنگ، کاغذ یا قیچی را انتخاب کن.")
    user = fun._RPS_CANONICAL[arg]
    bot = random.choice(["سنگ", "کاغذ", "قیچی"])
    if user == bot:
        result, outcome = "🤝 مساوی شد!", "draw"
    elif fun._RPS_BEATS[user] == bot:
        result, outcome = "🎉 بردی!", "win"
    else:
        result, outcome = "😅 باختی!", "lose"
    text = f"شما: {fun._RPS_CHOICES[user]} {user}\nمن: {fun._RPS_CHOICES[bot]} {bot}\n\n{result}"
    return {"text": text, "outcome": outcome}


def play_slot(data):
    fun = _fun()
    reels = [random.choice(fun._SLOT_EMOJIS) for _ in range(3)]
    if reels[0] == reels[1] == reels[2]:
        msg, outcome = "🎉 جکپات! هر سه یکی شدن!", "jackpot"
    elif len(set(reels)) == 2:
        msg, outcome = "✨ دوتاش یکی شدن، یه‌کم شانس آوردی!", "pair"
    else:
        msg, outcome = "😅 این دفعه نه، شانس بعدی!", "none"
    return {"text": f"🎰 [ {' | '.join(reels)} ]\n{msg}", "reels": reels, "outcome": outcome}


def play_8ball(data):
    q = _text_arg(data, "question")
    if not q:
        raise ValueError("سوالت را بنویس.")
    answer = random.choice(_fun()._MAGIC8BALL_ANSWERS)
    return {"text": f"🔮 سوال: {q}\nپاسخ جادوگر: **{answer}**"}


def play_love(data):
    a, b = _text_arg(data, "a"), _text_arg(data, "b")
    if not a or not b:
        raise ValueError("دو اسم وارد کن.")
    # همان فرمولِ دستورِ چت: برای یک جفتِ ثابت همیشه یکسان
    key = "|".join(sorted([a.lower(), b.lower()]))
    percent = int(hashlib.md5(key.encode("utf-8")).hexdigest(), 16) % 101
    if percent >= 80:
        note = "عالیه! 💞"
    elif percent >= 50:
        note = "بدک نیست 🙂"
    elif percent >= 20:
        note = "یه‌کم ضعیفه 😅"
    else:
        note = "شاید دوستیِ ساده بهتر باشه 😬"
    filled = percent // 10
    bar = "❤️" * filled + "🤍" * (10 - filled)
    return {"text": f"💘 {a} + {b}\n{bar}\n**{percent}%** — {note}", "percent": percent}


def play_wyr(data):
    a, b = random.choice(_fun()._WYR_PROMPTS)
    return {"text": f"🤔 **این یا اون؟**\n\n1️⃣ {a}\n\nیا\n\n2️⃣ {b}", "a": a, "b": b}


def play_reverse(data):
    t = _text_arg(data)
    if not t:
        raise ValueError("متن را بنویس.")
    return {"text": t[::-1]}


def play_mock(data):
    t = _text_arg(data)
    if not t:
        raise ValueError("متن را بنویس.")
    return {"text": "".join(c.upper() if i % 2 == 0 else c.lower() for i, c in enumerate(t))}


# ---------------------------------------------------------------------------
# بازی‌های async: فال (دیتابیس) و کوییز (شبکه + ترجمه‌ی AI)
# ---------------------------------------------------------------------------
async def play_fal(data):
    from .repositories import hafez_repo

    row = await hafez_repo.random_poem()
    if row is None:
        raise RuntimeError("جدولِ فال هنوز خالیه (یک‌بار `python scripts/seed_hafez.py` را اجرا کن).")
    text = f"🔮 **فالِ حافظ**\n\n{row.poem}"
    if row.interpretation:
        text += f"\n\n💬 **تفسیر:**\n{row.interpretation}"
    return {"text": text, "poem": row.poem, "interpretation": row.interpretation or ""}


async def play_quiz(data):
    fun = _fun()
    try:
        session = await runtime.get_http_session()
        async with session.get(
            "https://opentdb.com/api.php",
            params={"amount": 1, "type": "multiple", "encode": "url3986"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as r:
            res = await r.json(content_type=None)
    except Exception:
        logger.exception("کوییز: ارتباط با opentdb ناموفق")
        raise RuntimeError("ارتباط با سرویسِ کوییز (opentdb.com) برقرار نشد.")
    if res.get("response_code") != 0 or not res.get("results"):
        raise RuntimeError("سوالی پیدا نشد؛ دوباره امتحان کن.")

    q = res["results"][0]
    un = urllib.parse.unquote
    category, question, correct = un(q.get("category", "")), un(q.get("question", "")), un(q.get("correct_answer", ""))
    options = [un(a) for a in q.get("incorrect_answers", [])] + [correct]
    random.shuffle(options)
    idx = options.index(correct)  # از رویِ متنِ انگلیسی؛ ترجمه فقط متنِ نمایشی را عوض می‌کند

    translated = await fun._translate_quiz(category, question, options)
    if translated:
        category, question, options = translated
    return {"text": question, "category": category, "question": question, "options": options, "answer": idx + 1,
            "answer_text": options[idx], "translated": bool(translated)}


_SYNC = {
    "coin": play_coin, "dice": play_dice, "random": play_random, "choose": play_choose, "rps": play_rps,
    "slot": play_slot, "8ball": play_8ball, "love": play_love, "wyr": play_wyr, "reverse": play_reverse,
    "mock": play_mock,
}
_ASYNC = {"fal": play_fal, "quiz": play_quiz}


async def play(request: web.Request) -> web.Response:
    data = await _body(request)
    game = str(data.get("game") or "")
    if game not in GAMES:
        return _bad("invalid_game")
    for k in ("text", "question", "a", "b"):
        if len(str(data.get(k) or "")) > MAX_TEXT:
            return _err("too_long", f"حداکثر {MAX_TEXT} نویسه.")
    try:
        if game in _SYNC:
            res = _SYNC[game](data)
        else:
            res = await _ASYNC[game](data)
    except ValueError as e:
        return _err("invalid_input", str(e))
    except RuntimeError as e:
        return _err("unavailable", str(e), 503)
    res["game"] = game
    return web.json_response(res)


def register(app: web.Application) -> None:
    app.router.add_post("/api/fun/play", play)
