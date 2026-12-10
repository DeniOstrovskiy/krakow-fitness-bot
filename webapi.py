"""Бэкенд Telegram Mini App: страница /app и JSON-методы /api/*.

Доступ только у владельца бота: каждый запрос подписан Telegram (initData, HMAC от токена бота),
а id пользователя внутри подписи должен совпасть с ALLOWED_USER_ID. Вся логика записи общая с ботом.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web

import booker
import pg
import schedule
import store

PAGE = Path(__file__).with_name("webapp.html")
DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
CACHE_TTL = 45          # расписание клуба кэшируется на столько секунд (сбрасывается после записи/отмены)
INIT_MAX_AGE = 24 * 3600
MAX_ITEMS = int(os.getenv("WEBAPP_MAX_ITEMS", "80"))
_cache: dict = {}
_cache_lock = threading.Lock()


# ------------------------------------------------------------------ доступ

def owner_id() -> int:
    try:
        return int(os.getenv("ALLOWED_USER_ID", "0"))
    except ValueError:
        return 0


def verify_init_data(init_data: str, bot_token: str, max_age: int = INIT_MAX_AGE, now: float | None = None):
    """Проверяет подпись Telegram и возвращает id пользователя (или None)."""
    if not init_data or not bot_token:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    got = pairs.pop("hash", None)
    if not got:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), got):
        return None
    try:
        if (now or time.time()) - int(pairs.get("auth_date", "0")) > max_age:
            return None
        return int(json.loads(pairs["user"])["id"])
    except (KeyError, ValueError, TypeError):
        return None


# ------------------------------------------------------------------ данные

def _fmt_day(d) -> str:
    return f"{DAYS[d.weekday()]} {d:%d.%m}"


def _opens(start) -> str:
    o = start - timedelta(hours=booker.OPEN_BEFORE_HOURS)
    return f"{_fmt_day(o)} в {o:%H:%M}"


def invalidate() -> None:
    with _cache_lock:
        _cache.clear()


def _club_slots(slug: str, today):
    with _cache_lock:
        hit = _cache.get(slug)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return hit[1]
    url = f"https://zdrofit.pl/kluby-fitness/{slug}/grafik-zajec"
    slots = schedule._fetch_pg_slots(url, today).slots
    with _cache_lock:
        _cache[slug] = (time.time(), slots)
    return slots


def search(q: str, mode: str, club: str, slugs: list[str]) -> dict:
    q = (q or "").strip()
    if len(q) < 2:
        return {"items": []}
    now = booker.now_local()
    end = now + timedelta(days=int(os.getenv("SEARCH_DAYS", "7")))
    targets = [club] if club else list(slugs)
    if club and club not in slugs:
        raise ValueError("неизвестный клуб")
    if pg.enabled():  # с токеном расписание показывает ваши записи и лист ожидания
        try:
            pg.login()
        except Exception:  # noqa: BLE001
            logging.warning("webapp: вход в PerfectGym не удался, показываю расписание без личных статусов")
    results, errors = [], 0
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {s: ex.submit(_club_slots, s, now.date()) for s in targets}
        for s, f in futs.items():
            try:
                results += f.result(timeout=40)
            except Exception:  # noqa: BLE001
                logging.exception("webapp: расписание клуба %s", s)
                errors += 1
    if errors == len(targets):
        raise RuntimeError("расписание недоступно")
    slots = [s for s in results if s.pg_id and now <= s.start <= end]
    slots = (schedule.filter_slots_by_trainer if mode == "trainer" else schedule.filter_slots_by_name)(slots, q)
    slots.sort(key=lambda s: (s.start, s.club_slug or ""))
    st = store.load()
    booked = {b.get("pg_id") for b in st.get("booked") or []}
    waiting = {w.get("pg_id") for w in st.get("waitlist") or []}
    queued = {t.get("pg_id") for t in st.get("targets") or []}
    items = []
    for s in slots[:MAX_ITEMS]:
        state = s.status or "unknown"
        if s.pg_id in booked:
            state = "booked"
        elif s.pg_id in waiting:
            state = "waiting"
        elif s.pg_id in queued and state in ("early", "full", "waitlist"):
            state = "queued"
        free = (s.capacity_total - s.capacity_used) if s.capacity_total is not None and s.capacity_used is not None else None
        items.append({"pg_id": s.pg_id, "club_slug": s.club_slug, "club": booker.club_title(s.club_slug or ""),
                      "day": _fmt_day(s.start), "time": f"{s.start:%H:%M}", "dur": s.dur, "name": s.name,
                      "trainer": s.trainer or "", "state": state, "free": free, "total": s.capacity_total,
                      "opens": _opens(s.start) if state in ("early", "queued") else None})
    return {"items": items, "partial": bool(errors)}


def _row(x: dict) -> dict:
    start = datetime.fromisoformat(x["start"])
    lines = booker.norm_label(x.get("label") or "").split("\n")
    name, _, trainer = (lines[2] if len(lines) > 2 else x.get("label") or "").partition(" - ")
    return {"pg_id": x.get("pg_id"), "id": x.get("id"), "club": booker.club_title(x.get("club") or "") or (lines[0] if lines else ""),
            "when": f"{_fmt_day(start)} · {start:%H:%M}", "name": name, "trainer": trainer}


def mine() -> dict:
    st = store.load()
    now_iso = booker.now_local().isoformat()

    def future(key):
        return sorted((x for x in st.get(key) or [] if x.get("start", "") > now_iso), key=lambda x: x["start"])

    queue = []
    for t in future("targets"):
        r = _row(t)
        r["note"] = "запись откроется " + _opens(datetime.fromisoformat(t["start"]))
        queue.append(r)
    return {"booked": [_row(x) for x in future("booked")], "waitlist": [_row(x) for x in future("waitlist")], "queue": queue}


def book(club: str, pg_id: int) -> dict:
    text = booker.book_now(club, f"pg{int(pg_id)}")
    invalidate()
    return {"text": text, "ok": text.startswith(("✅", "🟡", "⏳", "Вы уже"))}


def leave(pg_id: int) -> dict:
    pg_id = int(pg_id)
    pg.login()
    ok, msg, _ = pg.cancel(pg_id)
    if ok:
        def rm(st):
            st["waitlist"] = [w for w in st.get("waitlist") or [] if w.get("pg_id") != pg_id]
        store.update(rm)
        invalidate()
    return {"ok": ok, "text": "Вы вышли из листа ожидания" if ok else f"⚠️ Не удалось выйти из листа\n{msg}"}


def unqueue(item_id: str) -> dict:
    def rm(st):
        st["targets"] = [t for t in st.get("targets") or [] if t.get("id") != item_id]
    store.update(rm)
    invalidate()
    return {"ok": True, "text": "Автозапись отменена"}


def handle(name: str, body: dict, slugs: list[str]) -> dict:
    if name == "search":
        return search(body.get("q", ""), body.get("mode", "name"), body.get("club", ""), slugs)
    if name == "mine":
        return mine()
    if name == "book":
        return book(str(body.get("club", "")), body["pg_id"])
    if name == "leave":
        return leave(body["pg_id"])
    if name == "unqueue":
        return unqueue(str(body["id"]))
    raise KeyError(name)


# ------------------------------------------------------------------ HTTP

def routes(bot_token: str, slugs: list[str]) -> list:
    async def page(_: web.Request) -> web.StreamResponse:
        if not PAGE.exists():
            return web.Response(status=404, text="webapp.html не найден")
        return web.FileResponse(PAGE, headers={"Cache-Control": "no-cache"})

    async def api(request: web.Request) -> web.Response:
        owner = owner_id()
        uid = verify_init_data(request.headers.get("X-Init-Data", ""), bot_token)
        if not owner or uid != owner:
            return web.json_response({"error": "forbidden"}, status=401)
        name = request.match_info["name"]
        try:
            body = await request.json() if request.can_read_body else {}
            data = await asyncio.wait_for(asyncio.to_thread(handle, name, body or {}, slugs), 60)
        except KeyError:
            return web.json_response({"error": "unknown method"}, status=404)
        except Exception as e:  # noqa: BLE001
            logging.exception("webapp api %s", name)
            return web.json_response({"error": str(e) or e.__class__.__name__}, status=500)
        return web.json_response(data)

    return [web.get("/app", page), web.post("/api/{name}", api)]
