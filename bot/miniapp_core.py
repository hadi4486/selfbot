"""هسته‌ی بدون‌وابستگیِ مینی‌اپ: محدودکننده‌ی نرخ، لاگ حلقه‌ای، ممیزی (audit)،
nonce یک‌بارمصرف و خواندن منابع سیستم.

عمداً هیچ import از aiohttp/telethon ندارد تا به‌سادگی تست‌پذیر باشد.
همه‌چیز فقط در حافظه است (با ری‌استارت صفر می‌شه) و اندازه‌ی همه‌ی ساختارها محدوده.
"""

import logging
import os
import re
import secrets
import shutil
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# پاک‌سازی رازها از متن لاگ/خطا
# ---------------------------------------------------------------------------
_SECRET_PATTERNS = [
    (re.compile(r"bot\d{6,}:[A-Za-z0-9_\-]{20,}"), "bot***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}"), r"\1***"),
    (re.compile(r"(?i)\b(sk|pk|rk)-[A-Za-z0-9_\-]{16,}"), "sk-***"),
    (re.compile(r"(?i)((?:api[_-]?key|token|secret|password|session(?:_string)?)\s*[=:]\s*)[^\s,;'\"]{6,}"), r"\1***"),
    (re.compile(r"1[A-Za-z0-9_\-]{200,}={0,2}"), "<session***>"),  # StringSession
]


def scrub(text: Any, limit: int = 600) -> str:
    s = str(text)
    for rx, rep in _SECRET_PATTERNS:
        s = rx.sub(rep, s)
    return s[:limit]


# ---------------------------------------------------------------------------
# محدودکننده‌ی نرخ (پنجره‌ی لغزان) — حافظه‌ی کران‌دار
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self, max_keys: int = 2000):
        self._hits: Dict[str, Deque[float]] = {}
        self._max_keys = max_keys
        self._lock = threading.Lock()

    def check(self, key: str, limit: int, window: float, *, now: Optional[float] = None) -> Tuple[bool, int]:
        """(مجاز؟, ثانیه‌ی انتظار). هر فراخوانیِ مجاز یک ضربه ثبت می‌کند."""
        now = time.monotonic() if now is None else now
        with self._lock:
            dq = self._hits.get(key)
            if dq is None:
                if len(self._hits) >= self._max_keys:
                    self._prune(now, window)
                dq = self._hits[key] = deque()
            while dq and now - dq[0] > window:
                dq.popleft()
            if len(dq) >= limit:
                return False, max(1, int(window - (now - dq[0])) + 1)
            dq.append(now)
            return True, 0

    def peek(self, key: str, window: float, *, now: Optional[float] = None) -> int:
        now = time.monotonic() if now is None else now
        with self._lock:
            dq = self._hits.get(key)
            if not dq:
                return 0
            return sum(1 for t in dq if now - t <= window)

    def _prune(self, now: float, window: float) -> None:
        dead = [k for k, dq in self._hits.items() if not dq or now - dq[-1] > window]
        for k in dead[: max(1, len(dead))]:
            self._hits.pop(k, None)
        if len(self._hits) >= self._max_keys:  # هنوز پره: قدیمی‌ترین نیمه را بینداز
            for k in list(self._hits)[: self._max_keys // 2]:
                self._hits.pop(k, None)


# ---------------------------------------------------------------------------
# لاگ حلقه‌ای (برای صفحه‌ی لاگ‌ها و اعلان خطاها)
# ---------------------------------------------------------------------------
class RingLogHandler(logging.Handler):
    def __init__(self, capacity: int = 600):
        super().__init__(level=logging.INFO)
        self.records: Deque[Dict[str, Any]] = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                msg += f" | {type(record.exc_info[1]).__name__}: {record.exc_info[1]}"
            self.records.append({
                "ts": record.created, "level": record.levelname,
                "logger": record.name, "msg": scrub(msg, 500),
            })
        except Exception:
            pass

    def query(self, level: str = "", q: str = "", limit: int = 100) -> List[Dict[str, Any]]:
        order = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
        minlvl = order.get(level.upper(), 0)
        q = q.lower()
        out = [r for r in reversed(self.records)
               if order.get(r["level"], 0) >= minlvl and (not q or q in r["msg"].lower() or q in r["logger"].lower())]
        return out[: max(1, min(limit, 300))]


LOG_BUFFER = RingLogHandler()


def install_log_buffer() -> None:
    root = logging.getLogger()
    if LOG_BUFFER not in root.handlers:
        root.addHandler(LOG_BUFFER)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            pass  # سطح root را دست نمی‌زنیم؛ فقط چیزی که لاگر اصلی بفرسته ثبت می‌شه


# ---------------------------------------------------------------------------
# ممیزی (Audit trail) برای درخواست‌های تغییردهنده
# ---------------------------------------------------------------------------
AUDIT: Deque[Dict[str, Any]] = deque(maxlen=500)
_audit_logger = logging.getLogger("selfbot.miniapp.audit")


def audit(user_id: Optional[int], method: str, path: str, status: int, ms: int) -> None:
    entry = {"ts": time.time(), "user": user_id, "method": method, "path": scrub(path, 200), "status": status, "ms": ms}
    AUDIT.append(entry)
    _audit_logger.info("%s %s -> %s (user=%s, %sms)", method, entry["path"], status, user_id, ms)


# ---------------------------------------------------------------------------
# nonce یک‌بارمصرف برای عملیات حساس (ضدِ replay)
# ---------------------------------------------------------------------------
class NonceStore:
    def __init__(self, ttl: float = 90.0, max_items: int = 500):
        self._ttl, self._max = ttl, max_items
        self._items: Dict[str, Tuple[int, float]] = {}
        self._lock = threading.Lock()

    def issue(self, user_id: int, *, now: Optional[float] = None) -> str:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._gc(now)
            if len(self._items) >= self._max:
                self._items.pop(next(iter(self._items)))
            n = secrets.token_urlsafe(18)
            self._items[n] = (user_id, now + self._ttl)
            return n

    def consume(self, nonce: str, user_id: int, *, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            item = self._items.pop(nonce or "", None)
        return bool(item and item[0] == user_id and item[1] >= now)

    def _gc(self, now: float) -> None:
        for k in [k for k, (_, exp) in self._items.items() if exp < now]:
            self._items.pop(k, None)


NONCES = NonceStore()


# ---------------------------------------------------------------------------
# منابع سیستم (بدون psutil؛ از /proc و stdlib)
# ---------------------------------------------------------------------------
_cpu_prev: Optional[Tuple[float, float]] = None
_sys_cache: Tuple[float, Dict[str, Any]] = (0.0, {})
_START = time.time()


def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _cpu_percent() -> Optional[float]:
    global _cpu_prev
    raw = _read("/proc/stat")
    if not raw:
        return None
    parts = raw.split("\n", 1)[0].split()[1:]
    try:
        vals = [float(x) for x in parts[:8]]
    except ValueError:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals)
    prev, _cpu_prev = _cpu_prev, (idle, total)
    if not prev:
        return None
    didle, dtotal = idle - prev[0], total - prev[1]
    if dtotal <= 0:
        return None
    return round(max(0.0, min(100.0, 100.0 * (1 - didle / dtotal))), 1)


def _meminfo() -> Optional[Dict[str, Any]]:
    raw = _read("/proc/meminfo")
    if not raw:
        return None
    kv = {}
    for line in raw.splitlines():
        k, _, v = line.partition(":")
        m = re.search(r"\d+", v)
        if m:
            kv[k] = int(m.group()) * 1024
    total, avail = kv.get("MemTotal"), kv.get("MemAvailable", kv.get("MemFree"))
    if not total or avail is None:
        return None
    used = total - avail
    return {"total": total, "used": used, "percent": round(100 * used / total, 1)}


def _cgroup_mem() -> Optional[Dict[str, Any]]:
    """داخل کانتینر (Railway) حدِ واقعی حافظه از cgroup می‌آید."""
    for cur, lim in (("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"),
                     ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        c, m = _read(cur), _read(lim)
        if c and m and m.strip().isdigit():
            used, total = int(c.strip()), int(m.strip())
            if 0 < total < 1 << 50:
                return {"total": total, "used": used, "percent": round(100 * used / total, 1)}
    return None


def _rss() -> Optional[int]:
    raw = _read("/proc/self/status")
    if raw:
        m = re.search(r"VmRSS:\s+(\d+)\s*kB", raw)
        if m:
            return int(m.group(1)) * 1024
    return None


def read_system(ttl: float = 2.0) -> Dict[str, Any]:
    """اسنپ‌شاتِ منابع. با کش ۲ ثانیه‌ای تا درخواست‌های پایش، برنامه را سنگین نکنند."""
    global _sys_cache
    now = time.monotonic()
    if now - _sys_cache[0] < ttl and _sys_cache[1]:
        return _sys_cache[1]
    try:
        load = os.getloadavg()
    except (OSError, AttributeError):
        load = None
    try:
        du = shutil.disk_usage("/")
        disk = {"total": du.total, "used": du.used, "percent": round(100 * du.used / du.total, 1)}
    except OSError:
        disk = None
    snap = {
        "uptime_s": int(time.time() - _START),
        "cpu": {"percent": _cpu_percent(), "cores": os.cpu_count(),
                "load": [round(x, 2) for x in load] if load else None},
        "mem": _cgroup_mem() or _meminfo(),
        "disk": disk,
        "process": {"rss": _rss(), "threads": threading.active_count(), "pid": os.getpid()},
        "ts": time.time(),
    }
    _sys_cache = (now, snap)
    return snap
