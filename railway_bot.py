from urllib.parse import unquote, urlparse
import asyncio
import aiohttp
import random
from playwright.async_api import async_playwright
import aiosqlite
import logging
import os
import time
from datetime import datetime, timedelta
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice, WebAppInfo
import json
from collections import deque
import re
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext

# ---- Configuration ----
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip() or None
ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or 0)
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot.db")
PORT = int(os.getenv("PORT", 8080))
PROXY_URL = os.getenv("PROXY_URL", "").strip() or None
TRAVELPAYOUTS_TOKEN = os.getenv("TRAVELPAYOUTS_TOKEN", "").strip() or None
AIRLABS_API_KEY = os.getenv("AIRLABS_API_KEY", "").strip() or None
_airlabs_routes_cache: dict = {}  # {(from_iata, to_iata): (timestamp, list)}

def get_playwright_proxy():
    if not PROXY_URL:
        return None
    u = urlparse(PROXY_URL)
    cfg = {"server": f"{u.scheme}://{u.hostname}:{u.port}" if u.port else f"{u.scheme}://{u.hostname}"}
    if u.username:
        cfg["username"] = unquote(u.username)
    if u.password:
        cfg["password"] = unquote(u.password)
    return cfg

if not BOT_TOKEN:
    print("❌ ERROR: BOT_TOKEN topilmadi! Railway Variables bo'limini tekshiring.")
    exit(1)

async def send_error_to_admin(msg):
    """Xatoliklarni adminga yuborish"""
    try:
        await bot.send_message(ADMIN_ID, f"⚠️ *BOT XATOLIGI:*\n\n{msg}", parse_mode="Markdown")
    except:
        logging.error(f"Admin xabar yuborishda xato: {msg}")

# Cookie cache & API rate-limit protection
_cookie_cache = {"cookie": "", "xsrf": "", "updated": None, "ua": ""}
_last_api_error = ""
_cookie_lock = asyncio.Lock()
_api_rate_lock = asyncio.Lock()
_last_api_req_ts = 0.0
_rate_limit_until = 0.0
_rate_limit_strikes = 0   # ketma-ket 429 lar soni (exponential backoff uchun)
_user_req_pending = 0     # navbatda turgan foydalanuvchi qidiruvlari (ular checkerdan oldin o'tadi)
_trains_cache: dict = {}  # {(from_code, to_code, date): (timestamp, data)}
_flights_cache: dict = {} # {(from_iata, to_iata, month): (timestamp, data)}
_flight_details_cache: dict = {} # {(from_iata, to_iata, date): (timestamp, list)}
_meridian_cache = {"ts": 0.0, "data": []}
TRAINS_CACHE_TTL = 20     # 20 soniya kesh (bir xil yo'nalishga qayta so'rov yubormaslik uchun)
FLIGHTS_CACHE_TTL = 300   # 5 daqiqa aviabilet keshi
API_MIN_INTERVAL = 1.5    # So'rovlar orasida kamida 1.5 soniya kutish (foydalanuvchi qidiruvi)
CHECKER_MIN_INTERVAL = 4.0  # Fon checker so'rovlari orasida kamida 4 soniya (limitga urilmaslik uchun)

# ---- So'rov byudjeti (eticket saytiga minutiga nechta so'rov) ----
# Bot o'zi moslashadi: 429 kelsa byudjet 2 barobar kamayadi, 10 daqiqa muammosiz
# ishlasa 1 taga oshadi. Shu yo'l bilan saytning haqiqiy chegarasidan pastda qoladi.
BUDGET_START = float(os.getenv("API_BUDGET_START", "10"))   # minutiga so'rov (boshlang'ich)
BUDGET_MIN = float(os.getenv("API_BUDGET_MIN", "3"))
BUDGET_MAX = float(os.getenv("API_BUDGET_MAX", "20"))
BUDGET_RAISE_AFTER = 600   # shuncha soniya 429 bo'lmasa byudjet +1
_api_budget = BUDGET_START
_budget_changed_ts = time.time()
_api_req_times: deque = deque()   # oxirgi 60 soniyadagi haqiqiy so'rovlar vaqti
STALE_CACHE_MAX_AGE = 300   # 429 bo'lganda foydalanuvchiga 5 daqiqagacha eski natijani ko'rsatamiz
COOKIE_TTL = 1500         # 25 daqiqa

# O'zbekiston ichki aeroportlari (IATA kodlari)
DOMESTIC_AIRPORTS = {
    "TAS": "Toshkent",
    "SKD": "Samarqand",
    "BHK": "Buxoro",
    "UGC": "Urganch",
    "NCU": "Nukus",
    "FEG": "Farg'ona",
    "NMA": "Namangan",
    "AZN": "Andijon",
    "TMJ": "Termiz",
    "KSQ": "Qarshi",
    "NVI": "Navoiy",
}

# To'lov jarayonidagi session'lar (xotirada, bazaga saqlanmaydi)
# { user_id: { 'page': playwright_page, 'browser': browser, 'sub_id': int } }
_payment_sessions: dict = {}

# Barcha stansiyalar
STATIONS = {
    "Toshkent": "2900000", "Samarqand": "2900700", "Buxoro": "2900800",
    "Navoiy": "2900930", "Namangan": "2900940", "Andijon": "2900680",
    "Qoqon": "2900880", "Qarshi": "2900750", "Termiz": "2900255",
    "Xiva": "2900172", "Urgench": "2900790", "Jizzax": "2900720",
    "Nukus": "2900970",
}

# Persistent HTTP session (har API chaqiriqda yangi ulanish ochilmaydi)
_http_session: aiohttp.ClientSession | None = None

async def get_http_session() -> aiohttp.ClientSession:
    global _http_session
    if _http_session is None or _http_session.closed:
        connector = aiohttp.TCPConnector(force_close=bool(PROXY_URL), enable_cleanup_closed=True)
        _http_session = aiohttp.ClientSession(connector=connector)
    return _http_session

# webapp.html ni xotirada saqlash (diskdan har safar o'qilmaydi)
_webapp_cache: str | None = None

def get_webapp_html() -> str:
    global _webapp_cache
    if _webapp_cache is None:
        with open("webapp.html", "r", encoding="utf-8") as f:
            _webapp_cache = f.read()
    return _webapp_cache

async def cookie_refresher():
    """Orqa fonda cookielarni har 20 minutda yangilab turish"""
    while True:
        ok = False
        try:
            ok = await refresh_cookie()
            if ok:
                logging.info("Fon rejimida cookie yangilandi")
        except Exception as e:
            logging.error(f"Fon rejimida cookie yangilashda xato: {e}")
        # Agar muvaffaqiyatli bo'lsa 20 daqiqa, xato bo'lsa 2 daqiqadan keyin qayta urinish
        await asyncio.sleep(1200 if ok else 120)

_cookie_fail_streak = 0

async def _notify_cookie_error(msg: str):
    """Faqat ketma-ket 2 marta muvaffaqiyatsiz bo'lsa adminga xabar yuborish (qisqa tungi uzilishlarda spam qilmaslik uchun)"""
    global _cookie_fail_streak
    _cookie_fail_streak += 1
    if _cookie_fail_streak >= 2:
        await send_error_to_admin(msg)

async def _refresh_cookie_http() -> bool:
    """Tezkor aiohttp orqali XSRF-TOKEN olish (Playwright fallback'dan oldin/keyin)"""
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    headers = {
        "User-Agent": ua,
        "Accept-Language": "uz-UZ,uz;q=0.9,ru;q=0.8,en;q=0.7",
        "Accept": "application/json, text/plain, */*",
    }
    for attempt in range(1, 3):
        try:
            session = await get_http_session()
            async with session.get(
                "https://eticket.uzrailpass.uz/api/v1/csrf-token",
                headers=headers,
                proxy=PROXY_URL,
                timeout=aiohttp.ClientTimeout(total=25),
            ) as r:
                if r.status == 200:
                    cookie_str = "; ".join([f"{k}={v.value}" for k, v in r.cookies.items()])
                    xsrf = unquote(r.cookies.get("XSRF-TOKEN").value) if "XSRF-TOKEN" in r.cookies else ""
                    if cookie_str and xsrf:
                        global _cookie_fail_streak
                        _cookie_cache["cookie"] = cookie_str
                        _cookie_cache["xsrf"] = xsrf
                        _cookie_cache["ua"] = ua
                        _cookie_cache["updated"] = datetime.now()
                        _cookie_fail_streak = 0
                        logging.info("Cookie tezkor aiohttp orqali muvaffaqiyatli yangilandi")
                        return True
                logging.warning(f"aiohttp cookie status (urinish {attempt}): HTTP {r.status}")
        except Exception as e:
            logging.warning(f"aiohttp cookie xato (urinish {attempt}): {e}")
        if attempt == 1:
            await asyncio.sleep(2)
    return False

async def refresh_cookie():
    """Playwright orqali XSRF-TOKEN va __Host-tass-flow cookielarini olish"""
    global _cookie_fail_streak
    async with _cookie_lock:
        last_status = None
        for attempt in range(1, 4):
            browser = None
            try:
                logging.info(f"Cookie yangilash urinishi: {attempt}")
                async with async_playwright() as p:
                    launch_kwargs = {
                        "headless": True,
                        "args": [
                            "--no-sandbox",
                            "--disable-dev-shm-usage",
                            "--disable-setuid-sandbox",
                            "--disable-blink-features=AutomationControlled", # Anti-bot bypass
                            "--no-first-run",
                        ]
                    }
                    pw_proxy = get_playwright_proxy()
                    if pw_proxy:
                        launch_kwargs["proxy"] = pw_proxy
                    browser = await p.chromium.launch(**launch_kwargs)

                    # Turli xil User-Agentlar
                    user_agents = [
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                    ]
                    chosen_ua = random.choice(user_agents)

                    context = await browser.new_context(
                        user_agent=chosen_ua,
                        viewport={'width': 1280, 'height': 720}
                    )
                    page = await context.new_page()

                    # Sarlavhalarni qo'shish
                    await page.set_extra_http_headers({
                        "Accept-Language": "uz-UZ,uz;q=0.9,ru;q=0.8,en;q=0.7",
                        "Upgrade-Insecure-Requests": "1"
                    })

                    try:
                        response = await page.goto(
                            "https://eticket.uzrailpass.uz/uz/pages/trains-page",
                            wait_until="domcontentloaded",
                            timeout=45000
                        )
                        last_status = response.status if response else None

                        if last_status == 403:
                            logging.warning(f"Urinish {attempt}: 403 Forbidden. IP bloklangan bo'lishi mumkin.")
                            if attempt == 3:
                                await _notify_cookie_error("Playwright: 403 Forbidden (Blok). IP manzilingiz Railway tomonidan bloklangan.")
                            await browser.close()
                            await asyncio.sleep(random.uniform(5, 10))
                            continue

                        if last_status and last_status >= 500:
                            logging.warning(f"Urinish {attempt}: Railway serveri HTTP {last_status} qaytardi (vaqtinchalik nosozlik).")
                            await browser.close()
                            if attempt == 3:
                                await _notify_cookie_error(
                                    f"eticket.uzrailpass.uz vaqtincha ishlamayapti (HTTP {last_status}). "
                                    f"Sayt tiklanganda cookie avtomatik yangilanadi."
                                )
                            else:
                                await asyncio.sleep(attempt * 5)
                            continue

                    except Exception as e:
                        logging.error(f"Urinish {attempt} goto xato: {e}")
                        await browser.close()
                        if attempt == 3:
                            await _notify_cookie_error(f"eticket.uzrailpass.uz ga ulanishda xato (timeout/tarmoq): {e}")
                        else:
                            await asyncio.sleep(attempt * 3)
                        continue

                    # Kuting, toki XSRF-TOKEN va __Host-tass-flow cookielari paydo bo'lguncha (max 15 soniya)
                    cookie_str = ""
                    xsrf = ""
                    has_tass = False
                    for _ in range(15):
                        cookies = await context.cookies("https://eticket.uzrailpass.uz")
                        cookie_str = "; ".join([f"{c['name']}={c['value']}" for c in cookies])
                        xsrf = unquote(next((c["value"] for c in cookies if c["name"].upper() == "XSRF-TOKEN"), ""))
                        has_tass = any(c["name"] == "__Host-tass-flow" for c in cookies)
                        if xsrf and has_tass:
                            break
                        await asyncio.sleep(1)

                    await browser.close()

                    if cookie_str and xsrf:
                        _cookie_cache["cookie"] = cookie_str
                        _cookie_cache["xsrf"] = xsrf
                        _cookie_cache["ua"] = chosen_ua
                        _cookie_cache["updated"] = datetime.now()
                        _cookie_fail_streak = 0
                        logging.info(f"Cookie muvaffaqiyatli yangilandi (Urinish {attempt}, tass_flow={has_tass})")
                        return True
                    else:
                        logging.warning(f"Urinish {attempt}: Cookie yoki XSRF topilmadi (HTTP {last_status}).")
                        if attempt == 3:
                            await _notify_cookie_error(
                                f"Cookie yoki XSRF token olinmadi (HTTP {last_status}). "
                                f"Sayt vaqtincha nosoz yoki strukturasi o'zgargan bo'lishi mumkin."
                            )
                        await asyncio.sleep(attempt * 3)

            except Exception as e:
                logging.error(f"Playwright fatal error (Urinish {attempt}): {e}")
                if browser:
                    try: await browser.close()
                    except: pass
                await asyncio.sleep(3)

        return False

async def get_cookie(force=False):
    if (not force and _cookie_cache["cookie"] and _cookie_cache["updated"] and
        (datetime.now() - _cookie_cache["updated"]).total_seconds() < COOKIE_TTL):
        return _cookie_cache["cookie"], _cookie_cache["xsrf"]
    await refresh_cookie()
    return _cookie_cache["cookie"], _cookie_cache["xsrf"]


RATE_STATE_PATH = os.path.join(os.path.dirname(DB_PATH) or ".", "rate_state.json")


def _save_rate_state():
    """429 holatini diskka yozamiz — restart/deploydan keyin ham bot sayt aytgan vaqtni kutadi."""
    try:
        with open(RATE_STATE_PATH, "w") as f:
            json.dump({"until": _rate_limit_until, "strikes": _rate_limit_strikes, "budget": _api_budget}, f)
    except Exception as e:
        logging.warning(f"rate_state saqlanmadi: {e}")


def _load_rate_state():
    global _rate_limit_until, _rate_limit_strikes, _api_budget
    try:
        with open(RATE_STATE_PATH) as f:
            st = json.load(f)
        _rate_limit_until = float(st.get("until", 0))
        _rate_limit_strikes = int(st.get("strikes", 0))
        _api_budget = max(BUDGET_MIN, min(BUDGET_MAX, float(st.get("budget", BUDGET_START))))
        left = int(_rate_limit_until - time.time())
        if left > 0:
            logging.warning(f"Restartdan oldingi 429 blok davom etmoqda: yana {left}s so'rov yuborilmaydi")
        logging.info(f"rate_state yuklandi: byudjet {_api_budget:.0f}/min")
    except FileNotFoundError:
        pass
    except Exception as e:
        logging.warning(f"rate_state o'qilmadi: {e}")


def _budget_wait_seconds():
    """Fon checker byudjetdan oshmasligi uchun necha soniya kutishi kerak."""
    now = time.time()
    while _api_req_times and now - _api_req_times[0] > 60:
        _api_req_times.popleft()
    wait = 0.0
    # 1) minutlik limit
    if len(_api_req_times) >= int(_api_budget):
        wait = _api_req_times[0] + 60 - now
    # 2) so'rovlarni minut bo'ylab tekis taqsimlash
    gap = max(60.0 / _api_budget, CHECKER_MIN_INTERVAL)
    wait = max(wait, gap - (now - _last_api_req_ts))
    return max(wait, 0.0)


def _budget_on_success():
    global _api_budget, _budget_changed_ts
    if _api_budget < BUDGET_MAX and time.time() - _budget_changed_ts > BUDGET_RAISE_AFTER:
        _api_budget = min(BUDGET_MAX, _api_budget + 1)
        _budget_changed_ts = time.time()
        _save_rate_state()
        logging.info(f"API byudjet oshirildi: {_api_budget:.0f} so'rov/min")


def _budget_on_429():
    global _api_budget, _budget_changed_ts
    _api_budget = max(BUDGET_MIN, _api_budget / 2)
    _budget_changed_ts = time.time()
    logging.warning(f"API byudjet kamaytirildi: {_api_budget:.1f} so'rov/min")


def _wait_text(seconds):
    seconds = int(seconds)
    if seconds >= 90:
        return f"{(seconds + 59) // 60} daqiqadan"
    return f"{seconds} soniyadan"


def _stale_trains(cache_key):
    """429 paytida foydalanuvchiga ko'rsatish uchun eski (lekin juda eski bo'lmagan) natija."""
    cached = _trains_cache.get(cache_key)
    if cached and (time.time() - cached[0]) < STALE_CACHE_MAX_AGE:
        return cached[1]
    return None


async def check_trains(from_code, to_code, date, _retry=0, background=False, allow_stale=False):
    """background=True — fon checker (sekinroq, foydalanuvchi qidiruvlariga yo'l beradi).
    allow_stale=True — limit (429) bo'lsa eski keshdan javob qaytarish mumkin."""
    global _user_req_pending
    if background or _retry > 0:
        return await _check_trains_impl(from_code, to_code, date, _retry, background, allow_stale)
    _user_req_pending += 1
    try:
        return await _check_trains_impl(from_code, to_code, date, _retry, background, allow_stale)
    finally:
        _user_req_pending -= 1


async def _check_trains_impl(from_code, to_code, date, _retry=0, background=False, allow_stale=False):
    global _last_api_error, _last_api_req_ts, _rate_limit_until, _rate_limit_strikes
    _last_api_error = ""
    cache_key = (str(from_code), str(to_code), str(date))

    # 1. Keshni tekshirish (20 soniya ichida olingan bo'lsa qayta so'rov yubormaymiz)
    cached = _trains_cache.get(cache_key)
    if cached and (time.time() - cached[0]) < TRAINS_CACHE_TTL:
        return cached[1]

    # 2. 429 cooldown tekshiruvi — limit tiklanguncha serverni bezovta qilmaymiz
    now_ts = time.time()
    if now_ts < _rate_limit_until:
        wait_left = int(_rate_limit_until - now_ts) + 1
        if allow_stale:
            stale = _stale_trains(cache_key)
            if stale is not None:
                logging.info(f"check_trains: 429 cooldown — eski kesh qaytarildi {cache_key}")
                return stale
        _last_api_error = f"Railway sayti hozir band. {_wait_text(wait_left)} keyin qayta urinib ko'ring."
        logging.warning(f"check_trains: 429 cooldown faol ({wait_left}s qoldi)")
        return None

    # Fon checker: avval byudjetni kutadi, foydalanuvchi qidiruvlarini oldinga o'tkazadi
    if background:
        for _ in range(600):
            w = _budget_wait_seconds()
            if w <= 0 and _user_req_pending <= 0:
                break
            if time.time() < _rate_limit_until:
                break
            await asyncio.sleep(min(max(w, 0.25), 2.0))
        # Kutish paytida boshqa so'rov shu yo'nalishni olib kelgan bo'lishi mumkin
        cached = _trains_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < TRAINS_CACHE_TTL:
            return cached[1]

    url = "https://eticket.uzrailpass.uz/api/v3/handbook/trains/list"
    cookie, xsrf = await get_cookie()
    if not cookie or not xsrf:
        _last_api_error = "Cookie/XSRF olinmadi"
        logging.warning("check_trains: cookie yoki xsrf bo'sh")
        return None

    ua = _cookie_cache.get("ua") or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "uz-UZ,uz;q=0.9,ru;q=0.8,en;q=0.7",
        "Content-Type": "application/json",
        "Cookie": cookie,
        "X-Xsrf-Token": xsrf,
        "Device-Type": "BROWSER",
        "Origin": "https://eticket.uzrailpass.uz",
        "Referer": "https://eticket.uzrailpass.uz/uz/pages/trains-page",
        "User-Agent": ua,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    payload = {"directions": {"forward": {"date": date, "depStationCode": from_code, "arvStationCode": to_code}}}

    status = None
    body_preview = ""
    retry_after_hdr = None
    try:
        async with _api_rate_lock:
            # Lock olgandan keyin yana keshni tekshiramiz (parallel so'rovlar bitta so'rovdan foydalanadi)
            cached = _trains_cache.get(cache_key)
            if cached and (time.time() - cached[0]) < TRAINS_CACHE_TTL:
                return cached[1]
            if time.time() < _rate_limit_until:
                wait_left = int(_rate_limit_until - time.time()) + 1
                if allow_stale:
                    stale = _stale_trains(cache_key)
                    if stale is not None:
                        return stale
                _last_api_error = f"Railway sayti hozir band. {_wait_text(wait_left)} keyin qayta urinib ko'ring."
                return None

            # So'rovlar orasida minimal pauza (byudjet yuqorida, lockdan oldin kutilgan)
            elapsed = time.time() - _last_api_req_ts
            if elapsed < API_MIN_INTERVAL:
                await asyncio.sleep(API_MIN_INTERVAL - elapsed)
            _last_api_req_ts = time.time()
            _api_req_times.append(_last_api_req_ts)

            session = await get_http_session()
            async with session.post(url, json=payload, headers=headers, proxy=PROXY_URL, timeout=aiohttp.ClientTimeout(total=30)) as r:
                status = r.status
                if status == 200:
                    data = await r.json(content_type=None)
                    if _rate_limit_strikes:
                        _rate_limit_strikes = 0
                        _save_rate_state()
                    _budget_on_success()
                    if len(_trains_cache) > 200:
                        cutoff = time.time() - STALE_CACHE_MAX_AGE
                        for k in [k for k, v in _trains_cache.items() if v[0] < cutoff]:
                            _trains_cache.pop(k, None)
                        if len(_trains_cache) > 400:
                            _trains_cache.clear()
                    _trains_cache[cache_key] = (time.time(), data)
                    return data
                retry_after_hdr = r.headers.get("Retry-After")
                body_preview = (await r.text())[:200]
    except (aiohttp.ServerDisconnectedError, aiohttp.ClientConnectionError) as e:
        if _retry < 2:
            logging.warning(f"check_trains ulanish uzildi (retry {_retry+1}): {e}")
            await asyncio.sleep(0.5)
            return await _check_trains_impl(from_code, to_code, date, _retry+1, background, allow_stale)
        _last_api_error = f"Ulanish xatosi: {type(e).__name__}"
        logging.error(f"check_trains xato: {e}")
        return None
    except Exception as e:
        _last_api_error = f"Ulanish xatosi: {type(e).__name__}"
        logging.error(f"check_trains xato: {e}")
        return None

    if status == 429:
        _rate_limit_strikes += 1
        _budget_on_429()
        if retry_after_hdr and retry_after_hdr.strip().isdigit():
            # Sayt aytgan vaqtni to'liq hurmat qilamiz — erta urinish blokni uzaytiradi
            cooldown = max(15, min(int(retry_after_hdr.strip()), 3600))
        else:
            # Retry-After yo'q bo'lsa: 45 -> 90 -> 180 -> 300 (max)
            cooldown = min(45 * (2 ** (_rate_limit_strikes - 1)), 300)
        _rate_limit_until = time.time() + cooldown
        _save_rate_state()
        logging.warning(f"API: HTTP 429 Too Many Requests — {cooldown}s pauza (strike {_rate_limit_strikes}). Retry-After={retry_after_hdr} | Body: {body_preview}")
        if allow_stale:
            stale = _stale_trains(cache_key)
            if stale is not None:
                return stale
        _last_api_error = f"Railway sayti hozir band. {_wait_text(cooldown)} keyin qayta urinib ko'ring."
    elif status in (401, 403, 419) and _retry < 2:
        logging.warning(f"API: HTTP {status} (retry {_retry+1}) — cookie yangilanmoqda. Body: {body_preview}")
        await get_cookie(force=True)
        return await _check_trains_impl(from_code, to_code, date, _retry+1, background, allow_stale)
    elif status in (502, 503, 504) and _retry < 1:
        logging.warning(f"API: HTTP {status} (vaqtinchalik nosozlik) — qayta urinilmoqda...")
        await asyncio.sleep(2)
        return await _check_trains_impl(from_code, to_code, date, _retry+1, background, allow_stale)
    else:
        _last_api_error = f"API xatosi (HTTP {status})"
        logging.warning(f"API status xatosi: HTTP {status} | Body: {body_preview}")
    return None

def parse_trains(data):
    try: return data.get("data", data).get("directions", {}).get("forward", {}).get("trains", [])
    except: return []

def get_car_price(car):
    # API'ning turli versiyalarida narx har xil joyda keladi
    # 1. To'g'ridan-to'g'ri 'price'
    price = car.get("price", 0)
    
    # 2. 'tariff' obyekti ichida (eng ko'p uchraydigan holat)
    if not price and isinstance(car.get("tariff"), (dict, int, float)):
        t = car.get("tariff")
        if isinstance(t, dict):
            # 'price' yoki 'tariff' kaliti ostida bo'lishi mumkin
            price = t.get("price") or t.get("tariff") or 0
        else:
            price = t
            
    # 3. 'tariffs' ro'yxati ichida
    if not price:
        tariffs = car.get("tariffs", [])
        if tariffs and isinstance(tariffs, list):
            price = tariffs[0].get("price") or tariffs[0].get("tariff") or 0
            
    # 4. 'categories' ichida
    if not price:
        cats = car.get("categories", [])
        if cats and isinstance(cats, list):
            price = cats[0].get("price") or cats[0].get("tariff") or 0

    return int(price) if price else 0

def get_seat_details(car):
    # O'rinlarni seatDetail dan olish
    sd = car.get("seatDetail", {})
    details = []
    if sd.get("down", 0) > 0: details.append({"name": "lower", "count": sd["down"]})
    if sd.get("up", 0) > 0: details.append({"name": "upper", "count": sd["up"]})
    if sd.get("lateralDn", 0) > 0: details.append({"name": "side_lower", "count": sd["lateralDn"]})
    if sd.get("lateralUp", 0) > 0: details.append({"name": "side_upper", "count": sd["lateralUp"]})
    return details

def format_pt_name(name):
    names = {
        "lower": "Pastki",
        "upper": "Tepadagi",
        "side_lower": "Yon pastki",
        "side_upper": "Yon tepa",
        "sitting": "O'tirish"
    }
    return names.get(name.lower(), name.capitalize())

# ---- Database ----
async def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir)
    async with aiosqlite.connect(DB_PATH, timeout=20) as conn:
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT,
            coins INTEGER DEFAULT 0,
            is_premium INTEGER DEFAULT 0, premium_until TEXT)""")
        # Eski bazalarga full_name qo'shish
        try: await conn.execute("ALTER TABLE users ADD COLUMN full_name TEXT");
        except: pass
        await conn.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, from_st TEXT, to_st TEXT,
            from_code TEXT, to_code TEXT, date TEXT, 
            train_num TEXT,
            check_interval INTEGER DEFAULT 300,
            preferred_seats TEXT DEFAULT '[]',
            max_price INTEGER DEFAULT 0,
            last_checked INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1)""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS support_chat (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            sender TEXT,
            message TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS flight_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            from_iata TEXT,
            to_iata TEXT,
            depart_date TEXT,
            target_price INTEGER,
            is_active INTEGER DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )""")
        # Eski bazalarni yangilash (agar train_num bo'lmasa)
        try: await conn.execute("ALTER TABLE subscriptions ADD COLUMN train_num TEXT");
        except: pass
        await conn.execute("""CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            train_num TEXT,
            train_brand TEXT,
            from_st TEXT,
            to_st TEXT,
            date TEXT,
            passenger_name TEXT,
            passenger_passport TEXT,
            passenger_birth TEXT,
            status TEXT DEFAULT 'pending',
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )""")
        # Profil ustunlari
        try: await conn.execute("ALTER TABLE users ADD COLUMN p_name TEXT")
        except: pass
        try: await conn.execute("ALTER TABLE users ADD COLUMN p_passport TEXT")
        except: pass
        try: await conn.execute("ALTER TABLE users ADD COLUMN p_birth TEXT")
        except: pass
        # Auto-book ustuni
        try: await conn.execute("ALTER TABLE subscriptions ADD COLUMN auto_book INTEGER DEFAULT 0")
        except: pass
        # Login/Parol ustunlari
        try: await conn.execute("ALTER TABLE users ADD COLUMN r_login TEXT")
        except: pass
        try: await conn.execute("ALTER TABLE users ADD COLUMN r_password TEXT")
        except: pass
        try: await conn.execute("ALTER TABLE users ADD COLUMN is_blocked INTEGER DEFAULT 0")
        except: pass
        # Metadata ustunlari
        try: await conn.execute("ALTER TABLE subscriptions ADD COLUMN dep_time TEXT")
        except: pass
        try: await conn.execute("ALTER TABLE subscriptions ADD COLUMN arr_time TEXT")
        except: pass
        try: await conn.execute("ALTER TABLE subscriptions ADD COLUMN duration TEXT")
        except: pass
        try: await conn.execute("ALTER TABLE subscriptions ADD COLUMN brand TEXT")
        except: pass
        await conn.commit()

async def db(query, params=(), fetch=False):
    async with aiosqlite.connect(DB_PATH, timeout=20) as conn:
        cursor = await conn.execute(query, params)
        result = await cursor.fetchall() if fetch else None
        await conn.commit()
        return result

async def is_user_premium(user_id: int):
    """Foydalanuvchining Premium holatini tekshirish (Admin uchun doim bepul va cheksiz)"""
    uid = int(user_id)
    if ADMIN_ID and uid == ADMIN_ID:
        return True, "unlimited"
    user = await db("SELECT premium_until FROM users WHERE user_id=?", (uid,), fetch=True)
    premium_until = user[0][0] if user else None
    if premium_until:
        try:
            if datetime.fromisoformat(premium_until) > datetime.now():
                return True, premium_until[:10]
        except:
            pass
    return False, (premium_until[:10] if premium_until else None)

# ---- Bot ----
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

@dp.message(F.reply_to_message & (F.from_user.id == ADMIN_ID))
async def admin_reply_handler(message: types.Message):
    orig = message.reply_to_message.text or message.reply_to_message.caption
    if not orig or "🆔 ID:" not in orig: return
    
    try:
        # ID ni xabardan ajratib olish
        target_uid = int(orig.split("🆔 ID:")[1].split("\n")[0].strip())
        reply_text = message.text
        
        # Bazaga saqlash
        await db("INSERT INTO support_chat (user_id, sender, message) VALUES (?, 'admin', ?)", (target_uid, reply_text))
        
        # Foydalanuvchiga bot orqali yuborish
        user_msg = f"🎧 <b>Support xabari:</b>\n\n{reply_text}"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Chatni ochish", web_app=WebAppInfo(url=f"{WEBAPP_URL}#support"))]
        ])
        await bot.send_message(target_uid, user_msg, parse_mode="HTML", reply_markup=kb)
        await message.answer(f"✅ Xabar yuborildi (ID: {target_uid})")
    except Exception as e:
        await message.answer(f"❌ Xatolik: {e}")

@dp.message(Command("start"))
async def cmd_start(msg: types.Message):
    await db("INSERT INTO users (user_id, username, full_name) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, full_name=excluded.full_name", 
             (msg.from_user.id, msg.from_user.username, msg.from_user.full_name))
    user = await db("SELECT coins FROM users WHERE user_id=?", (msg.from_user.id,), fetch=True)
    coins = user[0][0] if user else 0
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚂 WebApp orqali kuzatish", web_app=WebAppInfo(url=WEBAPP_URL))],
        [InlineKeyboardButton(text="📋 Kuzatuvlarim", callback_data="my_subs"), InlineKeyboardButton(text="💰 Tangalar", callback_data="buy_coins")]
    ])
    await msg.answer(f"🚂 *Railway Bilet Kuzatuvchi*\n\n💰 Balansingiz: *{coins}* ⭐\n\nLimit: 2 ta bepul kuzatuv. Qo'shimcha kuzatuv uchun 1 ta ⭐ (Yulduz) kerak.", parse_mode="Markdown", reply_markup=kb)

@dp.callback_query(F.data == "buy_coins")
@dp.message(Command("stars"))
async def cmd_buy_coins(event):
    if isinstance(event, types.CallbackQuery):
        try: await event.answer()
        except: pass
    msg = event if isinstance(event, types.Message) else event.message
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ 1 ta Yulduz", callback_data="pay|1|1")],
        [InlineKeyboardButton(text="⭐ 5 ta Yulduz", callback_data="pay|5|5")],
        [InlineKeyboardButton(text="⭐ 10 ta Yulduz", callback_data="pay|10|10")]
    ])
    await msg.answer("⭐ *Yulduzlar sotib olish*\n\n2 tadan ko'p kuzatuv qo'shish uchun Yulduzlar kerak bo'ladi.", parse_mode="Markdown", reply_markup=kb)

@dp.callback_query(F.data.startswith("pay|"))
async def process_pay(cb: types.CallbackQuery):
    try: await cb.answer()
    except: pass
    _, count, price = cb.data.split("|")
    await cb.message.answer_invoice(
        title=f"{count} ta Yulduz",
        description=f"Railway bot uchun {count} ta kuzatuv yulduzi",
        payload=f"coins_{count}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="Stars", amount=int(price))]
    )

@dp.pre_checkout_query()
async def pre_checkout_handler(query: types.PreCheckoutQuery):
    await query.answer(ok=True)

@dp.message(F.successful_payment)
async def success_payment_handler(msg: types.Message):
    days = int(msg.successful_payment.invoice_payload.split("_")[1])
    amount = msg.successful_payment.total_amount
    
    # Premium muddatni hisoblash
    user = await db("SELECT premium_until FROM users WHERE user_id=?", (msg.from_user.id,), fetch=True)
    current_until = None
    if user and user[0][0]:
        try:
            current_until = datetime.fromisoformat(user[0][0])
        except: pass
    
    start_date = current_until if (current_until and current_until > datetime.now()) else datetime.now()
    new_until = (start_date + timedelta(days=days)).isoformat()
    
    await db("UPDATE users SET premium_until = ? WHERE user_id = ?", (new_until, msg.from_user.id))
    
    await msg.answer(f"✅ Tabriklaymiz! Premium obunangiz {days} kunga uzaytirildi.\n📅 Muddat: {new_until[:10]}")
    
    admin_msg = (f"💰 *Yangi to'lov (Premium)!*\n\n"
                 f"👤 Kimdan: {msg.from_user.full_name} (@{msg.from_user.username})\n"
                 f"⭐ Miqdori: {amount} yulduz\n"
                 f"📅 Yangi muddat: {new_until[:10]}")
    await send_error_to_admin(admin_msg)

@dp.message(F.text & ~F.text.startswith('/'))
async def handle_payment_text(msg: types.Message):
    """Karta raqami yoki OTP kodni ushlab olish (to'lov jarayoni)"""
    uid = msg.from_user.id
    session = _payment_sessions.get(uid)
    if not session:
        return

    page = session['page']
    step = session['step']
    text = msg.text.strip()

    if step == 'card':
        parts = text.split()
        if len(parts) < 2:
            await msg.answer("❌ Format: <code>XXXXXXXXXXXXXXXX MM/YY</code>", parse_mode="HTML")
            return
        card_num = parts[0].replace("-", "").replace(" ", "")
        card_exp = parts[1]
        if not card_num.isdigit() or len(card_num) < 16:
            await msg.answer("❌ Karta raqami 16 ta raqam bo'lishi kerak.")
            return

        await msg.answer("⏳ Karta ma'lumotlari kiritilmoqda...")
        try:
            await page.evaluate(f"""
                () => {{
                    for (const inp of document.querySelectorAll('input')) {{
                        const p = inp.placeholder || '';
                        if (p.includes('____') || p.includes('Karta') || p.includes('card') || inp.maxLength >= 16) {{
                            inp.focus(); inp.value = '{card_num}';
                            inp.dispatchEvent(new Event('input', {{bubbles:true}}));
                            inp.dispatchEvent(new Event('change', {{bubbles:true}}));
                            return true;
                        }}
                    }}
                }}
            """)
            await page.wait_for_timeout(800)

            exp_val = card_exp if '/' in card_exp else f"{card_exp[:2]}/{card_exp[2:]}"
            await page.evaluate(f"""
                () => {{
                    for (const inp of document.querySelectorAll('input')) {{
                        const p = inp.placeholder || '';
                        if (p.includes('__/__') || p.includes('MM') || p.includes('muddat') || p.includes('Muddat')) {{
                            inp.focus(); inp.value = '{exp_val}';
                            inp.dispatchEvent(new Event('input', {{bubbles:true}}));
                            inp.dispatchEvent(new Event('change', {{bubbles:true}}));
                            return true;
                        }}
                    }}
                }}
            """)
            await page.wait_for_timeout(800)

            await page.evaluate("""
                () => {
                    for (const btn of document.querySelectorAll('button')) {
                        const t = btn.textContent.trim();
                        if (t.includes("To'lov") || t.includes("Tasdiqlash") || t.includes("To'la") || t.includes("Confirm")) {
                            btn.click(); return;
                        }
                    }
                    const sub = document.querySelector('button[type="submit"]');
                    if (sub) sub.click();
                }
            """)
            await page.wait_for_timeout(3000)
            session['step'] = 'otp'
            await msg.answer("📱 <b>SMS kod yuborildi!</b>\nTelefonga kelgan kodni yuboring:", parse_mode="HTML")
        except Exception as e:
            await msg.answer(f"❌ Xato: {str(e)[:100]}")
            try: await session['browser'].close()
            except: pass
            _payment_sessions.pop(uid, None)

    elif step == 'otp':
        otp = text.replace(" ", "")
        if not otp.isdigit():
            await msg.answer("❌ Faqat raqamlardan iborat kod yuboring.")
            return
        await msg.answer("⏳ Kod kiritilmoqda, to'lov yakunlanmoqda...")
        try:
            otp_len = len(otp)
            await page.evaluate(f"""
                () => {{
                    const inputs = [...document.querySelectorAll('input')];
                    for (const inp of inputs) {{
                        const p = inp.placeholder || '';
                        if (p.includes('_ _') || p.includes('kod') || inp.maxLength === 6 || inp.maxLength === 4) {{
                            inp.focus(); inp.value = '{otp}';
                            inp.dispatchEvent(new Event('input', {{bubbles:true}}));
                            inp.dispatchEvent(new Event('change', {{bubbles:true}}));
                            return 'single';
                        }}
                    }}
                    const singles = inputs.filter(i => i.maxLength === 1);
                    if (singles.length >= {otp_len}) {{
                        for (let i = 0; i < {otp_len}; i++) {{
                            singles[i].focus(); singles[i].value = '{otp}'[i];
                            singles[i].dispatchEvent(new Event('input', {{bubbles:true}}));
                        }}
                        return 'multi';
                    }}
                }}
            """)
            await page.wait_for_timeout(1500)

            await page.evaluate("""
                () => {
                    for (const btn of document.querySelectorAll('button')) {
                        const t = btn.textContent.trim();
                        if (t.includes("Tasdiqlash") || t.includes("Confirm") || t.includes("To'lash") || t.includes("OK") || t.includes("Davom")) {
                            btn.click(); return;
                        }
                    }
                    const sub = document.querySelector('button[type="submit"]');
                    if (sub) sub.click();
                }
            """)
            await page.wait_for_timeout(6000)

            current_url = page.url
            ticket_info = await page.evaluate("""
                () => {
                    const body = document.body.innerText;
                    const m = body.match(/\b\d{8,14}\b/);
                    return { ticket: m ? m[0] : null };
                }
            """)

            pdf_sent = False
            try:
                pdf_url = await page.evaluate("""
                    () => {
                        for (const a of document.querySelectorAll('a')) {
                            if (a.href.includes('.pdf') || a.href.includes('download') ||
                                a.textContent.includes('PDF') || a.textContent.includes('Yuklab')) {
                                return a.href;
                            }
                        }
                        return null;
                    }
                """)
                if pdf_url:
                    cookies = await page.context.cookies()
                    cookie_str = "; ".join([f"{c['name']}={c['value']}" for c in cookies])
                    async with aiohttp.ClientSession() as http:
                        async with http.get(pdf_url, headers={"Cookie": cookie_str}) as resp:
                            if resp.status == 200:
                                pdf_bytes = await resp.read()
                                from io import BytesIO
                                await bot.send_document(
                                    uid,
                                    types.BufferedInputFile(pdf_bytes, filename="chipta.pdf"),
                                    caption="🎟️ <b>Elektron chiptangiz tayyor!</b>",
                                    parse_mode="HTML"
                                )
                                pdf_sent = True
            except Exception as pdf_err:
                logging.error(f"PDF error: {pdf_err}")

            ticket_num = ticket_info.get('ticket', '')
            await msg.answer(
                f"✅ <b>To'lov muvaffaqiyatli yakunlandi!</b>\n\n"
                + (f"🎟️ Chipta: <code>{ticket_num}</code>\n" if ticket_num else "")
                + (f"📄 PDF chipta yuborildi.\n" if pdf_sent else f"🔗 <a href='{current_url}'>Chipta sahifasi</a>\n")
                + "\n✈️ Yaxshi yo'l!",
                parse_mode="HTML"
            )
            sub_id = session.get('sub_id')
            if sub_id:
                await db("UPDATE subscriptions SET is_active=0 WHERE id=?", (sub_id,))
        except Exception as e:
            await msg.answer(f"❌ OTP xato: {str(e)[:150]}")
        finally:
            try: await session['browser'].close()
            except: pass
            _payment_sessions.pop(uid, None)


@dp.message(Command("users"))
async def cmd_admin_users(msg: types.Message):
    logging.info(f"Admin command call: /users from {msg.from_user.id}")
    if msg.from_user.id != ADMIN_ID:
        return await msg.answer("❌ Siz admin emassiz.")
    
    users = await db("""
        SELECT u.user_id, u.username, u.premium_until, 
        (SELECT COUNT(*) FROM subscriptions s WHERE s.user_id = u.user_id AND s.is_active = 1) as sub_count,
        u.full_name, IFNULL(u.is_blocked, 0) as is_blocked
        FROM users u
    """, fetch=True)
    if not users:
        return await msg.answer("Foydalanuvchilar topilmadi.")
    
    total = len(users)
    blocked_users = [u for u in users if u[5] == 1]
    active_users = [u for u in users if u[5] == 0]
    blocked_count = len(blocked_users)
    
    text = f"<b>👥 Jami foydalanuvchilar:</b> {total}\n"
    text += f"<b>🚫 Botni bloklaganlar:</b> {blocked_count}\n"
    text += f"<b>✅ Faol foydalanuvchilar:</b> {total - blocked_count}\n\n"
    
    text += "<b>📋 Oxirgi faol foydalanuvchilar (top 50):</b>\n"
    for u_id, u_username, p_until, sub_count, u_full_name, is_blocked in active_users[:50]:
        status = "Oddiy"
        if p_until:
            try:
                if datetime.fromisoformat(p_until) > datetime.now():
                    status = f"✅ Premium ({p_until[:10]})"
                else:
                    status = f"❌ Muddati o'tgan ({p_until[:10]})"
            except: pass
        
        name = u_full_name if u_full_name else "Foydalanuvchi"
        name = name.replace("<", "&lt;").replace(">", "&gt;")
        user_link = f" @{u_username}" if u_username else ""
        text += f"👤 {name}{user_link} (<code>{u_id}</code>) — {status} | 🔔 {sub_count} ta\n"

    if blocked_users:
        text += f"\n<b>🚫 Bloklaganlar:</b>\n"
        for u_id, u_username, p_until, sub_count, u_full_name, is_blocked in blocked_users:
            name = u_full_name if u_full_name else "Foydalanuvchi"
            user_link = f" @{u_username}" if u_username else ""
            text += f"❌ {name}{user_link} (<code>{u_id}</code>)\n"
    
    if len(active_users) > 50:
        text += f"\n... va yana {len(active_users)-50} ta faol foydalanuvchi."
        
    await msg.answer(text, parse_mode="HTML")

@dp.my_chat_member()
async def on_my_chat_member(update: types.ChatMemberUpdated):
    user_id = update.from_user.id
    if update.new_chat_member.status in ["kicked", "left"]:
        await db("UPDATE users SET is_blocked = 1 WHERE user_id = ?", (user_id,))
    elif update.new_chat_member.status in ["member", "administrator"]:
        await db("UPDATE users SET is_blocked = 0 WHERE user_id = ?", (user_id,))


@dp.message(Command("send"))
async def cmd_broadcast(msg: types.Message):
    """Barcha foydalanuvchilarga xabar yuborish (Faqat Admin)"""
    if msg.from_user.id != ADMIN_ID:
        return
    
    # Buyruqdan keyingi matnni olish: /send Matn...
    text = msg.text.replace("/send", "", 1).strip()
    if not text:
        return await msg.answer("❌ Xabar matnini yozing. Masalan: `/send Salom barchaga!`", parse_mode="Markdown")
    
    users = await db("SELECT user_id, full_name, username FROM users", fetch=True)
    if not users:
        return await msg.answer("Foydalanuvchilar topilmadi.")
    
    count = 0
    errors = 0
    blocked_list = []
    status_msg = await msg.answer(f"⏳ Xabar yuborilmoqda... (Jami: {len(users)})")
    
    for u_id, u_full_name, u_username in users:
        try:
            await bot.send_message(u_id, text, parse_mode="HTML")
            count += 1
            if count % 20 == 0:
                await asyncio.sleep(0.5)
        except Exception as e:
            errors += 1
            name = u_full_name if u_full_name else "Foydalanuvchi"
            user_info = f"{name} (<code>{u_id}</code>)"
            if u_username: user_info += f" @{u_username}"
            blocked_list.append(user_info)
            
            logging.error(f"Broadcast error for {u_id}: {e}")
            # Har qanday "forbidden" yoki "blocked" xatosi bo'lsa DB ni yangilaymiz
            err_str = str(e).lower()
            if "forbidden" in err_str or "block" in err_str or "not found" in err_str or "deactivated" in err_str:
                await db("UPDATE users SET is_blocked = 1 WHERE user_id = ?", (u_id,))
            
    result_text = f"✅ <b>Xabar yuborildi!</b>\n\n"
    result_text += f"🚀 Muvaffaqiyatli: {count}\n"
    result_text += f"❌ Xatolik (bloklaganlar): {errors}\n\n"
    
    if blocked_list:
        result_text += "<b>🚫 Bloklaganlar ro'yxati:</b>\n"
        result_text += "\n".join(blocked_list[:30]) # Maksimal 30 tasini ko'rsatamiz xabar sig'ishi uchun
        if len(blocked_list) > 30:
            result_text += f"\n... va yana {len(blocked_list)-30} ta."
            
    await status_msg.edit_text(result_text, parse_mode="HTML")

@dp.callback_query(F.data == "my_subs")
async def cb_my_subs(cb: types.CallbackQuery):
    try: await cb.answer()
    except: pass
    subs = await db("SELECT id,from_st,to_st,date FROM subscriptions WHERE user_id=? AND is_active=1", (cb.from_user.id,), fetch=True)
    if not subs:
        await cb.message.answer("📭 Kuzatuvlar yo'q.")
        return
    text = "📋 *Mening kuzatuvlarim:*\n\n"
    buttons = []
    for s in subs:
        text += f"🚂 {s[1]} → {s[2]} | {s[3]}\n"
        buttons.append([
            InlineKeyboardButton(text=f"⏱ Vaqt: {s[1]}→{s[2]}", callback_data=f"edit_int|{s[0]}"),
            InlineKeyboardButton(text=f"❌ O'chirish", callback_data=f"del|{s[0]}")
        ])
    await cb.message.answer(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

@dp.callback_query(F.data.startswith("edit_int|"))
async def cb_edit_int_menu(cb: types.CallbackQuery):
    try: await cb.answer()
    except: pass
    sid = cb.data.split("|")[1]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="15 soniya ⭐", callback_data=f"set_int|{sid}|15")],
        [InlineKeyboardButton(text="30 soniya ⭐", callback_data=f"set_int|{sid}|30")],
        [InlineKeyboardButton(text="60 soniya", callback_data=f"set_int|{sid}|60")],
        [InlineKeyboardButton(text="⬅️ Orqaga", callback_data="my_subs")]
    ])
    await cb.message.edit_text("⏱ Yangi tekshirish intervalini tanlang:", reply_markup=kb)

@dp.callback_query(F.data.startswith("set_int|"))
async def cb_set_int(cb: types.CallbackQuery):
    try: await cb.answer()
    except: pass
    _, sid, interval = cb.data.split("|")
    interval = int(interval)
    
    # Premium tekshiruvi
    if interval < 60:
        is_premium, _ = await is_user_premium(cb.from_user.id)
        if not is_premium:
            return await cb.message.answer("❌ 15s va 30s intervallar faqat Premium userlar uchun. Obunani bot boshida sotib olishingiz mumkin.")

    await db("UPDATE subscriptions SET check_interval=? WHERE id=?", (interval, int(sid)))
    await cb.message.edit_text(f"✅ Kuzatuv vaqti {interval} soniyaga o'zgartirildi.")

@dp.callback_query(F.data.startswith("del|"))
async def del_sub(cb: types.CallbackQuery):
    try: await cb.answer()
    except: pass
    await db("UPDATE subscriptions SET is_active=0 WHERE id=?", (int(cb.data.split("|")[1]),))
    await cb.message.edit_text("✅ Kuzatuv o'chirildi.")

# ---- Checker Logic ----
_NOT_FETCHED = object()

async def process_subscription(sub, now, result=_NOT_FETCHED):
    sid, uid, f_st, t_st, f_code, t_code, s_date, s_interval, s_prefs, s_max_p, s_train_num, s_auto_book = sub
    logging.info(f"Checking sub {sid} for user {uid} ({f_st}->{t_st}, {s_date}, reys: {s_train_num})")
    
    # API so'rovi (checker bir xil yo'nalish uchun bitta so'rov yuborib, natijani beradi)
    if result is _NOT_FETCHED:
        result = await check_trains(f_code, t_code, s_date, background=True)
    await db("UPDATE subscriptions SET last_checked=? WHERE id=?", (now, sid))
    
    if not result:
        logging.warning(f"Sub {sid}: API dan javob kelmadi")
        return
        
    trains = parse_trains(result)
    logging.info(f"Sub {sid}: API dan {len(trains)} ta poyezd keldi")
    
    if s_train_num:
        if s_train_num == "JM_DUMMY":
            trains = [t for t in trains if "jaloliddin" in str(t.get("brand", "")).lower() or "manguberdi" in str(t.get("brand", "")).lower() or "156" in str(t.get("number", "")) or "155" in str(t.get("number", ""))]
        else:
            trains = [t for t in trains if str(t.get("number")).strip() == str(s_train_num).strip()]
        logging.info(f"Sub {sid}: Filtrlashdan so'ng {len(trains)} ta poyezd qoldi")
    
    prefs = json.loads(s_prefs)
    found_text = ""
    for t in trains:
        match_cars = []
        total_train_seats = 0
        for c in t.get("cars", []):
            seats = c.get("freeSeats", 0)
            if seats <= 0: continue
            price = get_car_price(c)
            if s_max_p > 0 and price > s_max_p: continue
            
            p_types = c.get("placeTypes", [])
            if not p_types: p_types = get_seat_details(c)
                
            if not p_types:
                match_cars.append(f"    {c.get('type','?')}: {seats} joy | {price:,} so'm")
                total_train_seats += seats
            else:
                for pt in p_types:
                    pt_name = pt.get("name", "").lower()
                    pt_count = pt.get("count", 0)
                    if pt_count > 0:
                        if not prefs or pt_name in prefs or (pt_name == "sitting" and c.get("type") == "O'tirish"):
                            match_cars.append(f"    {format_pt_name(pt_name)}: {pt_count} joy | {price:,} so'm")
                            total_train_seats += pt_count
        
        if match_cars:
            num = t.get('number', '?')
            brand = t.get('brand', 'Poyezd')
            dep_time = t.get('departureDate', '')
            arr_time = t.get('arrivalDate', '')
            duration = t.get('timeOnWay', '')
            
            found_text += f"✅ <b>{brand} (№{num})</b>\n"
            found_text += f"📊 Bo'sh joylar: {total_train_seats} ta\n"
            found_text += "\n".join(match_cars) + "\n"
            found_text += f"🕒 {dep_time} ➔ {arr_time} ({duration})\n\n"

    if found_text:
        logging.info(f"Sub {sid}: Joy topildi! Xabar yuborilmoqda...")
        msg = (
            f"🔔 <b>DIQQAT: BO'SH JOY TOPILDI!</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📍 <b>Yo'nalish:</b> {f_st} ➔ {t_st}\n"
            f"📅 <b>Sana:</b> {s_date}\n\n"
            f"{found_text}"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🎫 <b>Sotib olish:</b> https://eticket.uzrailpass.uz"
        )
        try: 
            await bot.send_message(uid, msg, parse_mode="HTML")
            if s_auto_book:
                await bot.send_message(uid, "⚡️ <b>Avtomatik olish boshlandi...</b>\nIltimos, kuting.", parse_mode="HTML")
                asyncio.create_task(run_auto_booking(sid))
        except Exception as e: 
            logging.error(f"Xabar yuborishda xato: {e}")
            if "block" in str(e).lower() or "forbidden" in str(e).lower() or "not found" in str(e).lower():
                await db("UPDATE users SET is_blocked = 1 WHERE user_id = ?", (uid,))
                await db("UPDATE subscriptions SET is_active=0 WHERE id=?", (sid,))
    else:
        logging.info(f"Sub {sid}: Bo'sh joy topilmadi")

def _norm_date(d):
    if d and '-' not in d and '.' in d:  # DD.MM.YYYY -> YYYY-MM-DD
        p = d.split('.')
        return f"{p[2]}-{p[1]}-{p[0]}"
    return d or ""


async def checker():
    """Fon tekshiruv: bir xil yo'nalish+sana bo'lgan kuzatuvlar uchun BITTA so'rov,
    so'rovlar byudjet ichida, Premium va yaqin sanalar navbatda birinchi."""
    await asyncio.sleep(10)
    while True:
        try:
            if time.time() < _rate_limit_until:
                await asyncio.sleep(5)
                continue

            now = int(time.time())
            subs = await db("SELECT id, user_id, from_st, to_st, from_code, to_code, date, check_interval, preferred_seats, max_price, train_num, auto_book FROM subscriptions WHERE is_active=1 AND (last_checked + check_interval) <= ?", (now,), fetch=True)

            if subs:
                today = datetime.now().strftime("%Y-%m-%d")
                groups = {}
                premium_cache = {}
                for sub in subs:
                    sub_date = _norm_date(sub[6])
                    if sub_date < today:
                        await db("UPDATE subscriptions SET is_active=0 WHERE id=?", (sub[0],))
                        continue
                    uid = sub[1]
                    if uid not in premium_cache:
                        try:
                            premium_cache[uid] = (await is_user_premium(uid))[0]
                        except Exception:
                            premium_cache[uid] = False
                    key = (str(sub[4]), str(sub[5]), str(sub[6]))
                    g = groups.setdefault(key, {"subs": [], "premium": False, "date": sub_date})
                    g["subs"].append(sub)
                    g["premium"] = g["premium"] or premium_cache[uid]

                # Navbat: Premium birinchi, keyin eng yaqin sana
                order = sorted(groups.items(), key=lambda kv: (not kv[1]["premium"], kv[1]["date"]))
                if order:
                    logging.info(f"Checker: {sum(len(g['subs']) for _, g in order)} ta kuzatuv -> {len(order)} ta so'rov (byudjet {_api_budget:.0f}/min)")

                for (f_code, t_code, s_date), g in order:
                    if time.time() < _rate_limit_until:
                        break
                    result = await check_trains(f_code, t_code, s_date, background=True)
                    if result is None and time.time() < _rate_limit_until:
                        # 429 — bu guruhni keyingi safar tekshiramiz (last_checked yangilanmaydi)
                        break
                    for sub in g["subs"]:
                        try:
                            await process_subscription(sub, now, result=result)
                        except Exception as e:
                            logging.error(f"Sub {sub[0]} qayta ishlashda xato: {e}")

        except Exception as e:
            logging.error(f"Checker error: {e}")
        await asyncio.sleep(5)


# ---- Web Server ----
async def handle_webapp(request):
    return web.Response(text=get_webapp_html(), content_type="text/html")

async def handle_trains_api(request):
    try:
        body = await request.json()
        f_code = body.get("from")
        t_code = body.get("to")
        t_date = body.get("date")
        
        result = await check_trains(f_code, t_code, t_date, allow_stale=True)
        if result is None:
            return web.json_response({"trains": [], "error": _last_api_error or "Railway serveri javob bermadi"})
        trains = parse_trains(result)
        
        # Jaloliddin Manguberdi poyezdini qo'shish (agar yo'q bo'lsa)
        jm_found = any("jaloliddin" in str(t.get("brand", "")).lower() or "manguberdi" in str(t.get("brand", "")).lower() or "156" in str(t.get("number", "")) or "155" in str(t.get("number", "")) for t in trains)
        if not jm_found:
            # Toshkent: 2900000, Urgench: 2900790, Xiva: 2900172
            if f_code == "2900000" and t_code in ["2900790", "2900172"]:
                trains.append({
                    "brand": "Jaloliddin Manguberdi",
                    "number": "JM_DUMMY",
                    "departureDate": f"{t_date} 07:00",
                    "arrivalDate": f"{t_date} 14:00",
                    "timeOnWay": "7 soat",
                    "cars": []
                })
            elif f_code in ["2900790", "2900172"] and t_code == "2900000":
                trains.append({
                    "brand": "Jaloliddin Manguberdi",
                    "number": "JM_DUMMY",
                    "departureDate": f"{t_date} 07:20",
                    "arrivalDate": f"{t_date} 14:51",
                    "timeOnWay": "7 soat",
                    "cars": []
                })
        
        # WebApp uchun narxlarni oldindan hisoblab chiqish
        for t in trains:
            for c in t.get("cars", []):
                c["price"] = get_car_price(c)
                
        return web.json_response({"trains": trains})
    except Exception as e:
        logging.exception(f"handle_trains_api xato: {e}")
        return web.json_response({"trains": [], "error": str(e)})

async def handle_get_subs(request):
    uid = int(request.query.get("user_id"))
    is_premium, premium_until = await is_user_premium(uid)

    subs = await db("SELECT id,from_st,to_st,from_code,to_code,date,check_interval,preferred_seats,max_price,auto_book,train_num,dep_time,arr_time,duration,brand FROM subscriptions WHERE user_id=? AND is_active=1", (uid,), fetch=True)
    res = []
    for s in (subs or []):
        prefs = json.loads(s[7])
        # Tarjima qilingan prefs
        uz_prefs = [format_pt_name(p) for p in prefs]
        res.append({
            "id":s[0],"from_st":s[1],"to_st":s[2],"from_code":s[3],"to_code":s[4],
            "date":s[5],"interval":s[6],"prefs":uz_prefs,"max_price":s[8],
            "auto_book": bool(s[9]),
            "train_num": s[10], "dep_time": s[11], "arr_time": s[12], "duration": s[13], "brand": s[14]
        })
    return web.json_response({"subs": res, "is_premium": is_premium, "premium_until": premium_until})

async def handle_add_sub(request):
    try:
        b = await request.json()
        uid = int(b['user_id'])
        
        # Premium statusni tekshirish
        is_premium, _ = await is_user_premium(uid)

        # Oddiy userlar uchun cheklovlar
        if not is_premium:
            active_subs = await db("SELECT COUNT(*) FROM subscriptions WHERE user_id=? AND is_active=1", (uid,), fetch=True)
            if active_subs and active_subs[0][0] >= 2:
                return web.json_response({"ok": False, "error": "Limitga yetdingiz (2 ta). Ko'proq kuzatuv uchun Premium obuna bo'ling."})
            
            # Intervalni 60s ga majburlash
            interval = int(b.get('interval', 300))
            if interval < 60:
                return web.json_response({"ok": False, "error": "Tezkor intervallar (15s, 30s) faqat Premium userlar uchun."})

        f_name = next((k for k, v in STATIONS.items() if v == b['from']), b['from'])
        t_name = next((k for k, v in STATIONS.items() if v == b['to']), b['to'])
        if f_name == t_name:
            return web.json_response({"ok": False, "error": "Qayerdan va Qayerga bir xil bo'lishi mumkin emas."})
        
        await db("""INSERT INTO subscriptions 
            (user_id, from_st, to_st, from_code, to_code, date, train_num, check_interval, preferred_seats, auto_book, dep_time, arr_time, duration, brand) 
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            uid, f_name, t_name, b['from'], b['to'], b['date'], b.get('train_num'), b.get('interval', 60), json.dumps(b.get('prefs', [])), 1 if b.get('auto_book') else 0,
            b.get('dep_time'), b.get('arr_time'), b.get('duration'), b.get('brand')
        ))
        
        # Yangi ID ni olish va darhol tekshiruvni boshlash
        last_id = await db("SELECT last_insert_rowid()", fetch=True)
        if last_id:
            new_sub = await db("SELECT id, user_id, from_st, to_st, from_code, to_code, date, check_interval, preferred_seats, max_price, train_num, auto_book FROM subscriptions WHERE id=?", (last_id[0][0],), fetch=True)
            if new_sub:
                asyncio.create_task(process_subscription(new_sub[0], int(time.time())))

        return web.json_response({"ok": True})
    except Exception as e: return web.json_response({"ok": False, "error": str(e)})

async def handle_del_sub(request):
    b = await request.json()
    await db("UPDATE subscriptions SET is_active=0 WHERE id=?", (int(b.get("id")),))
    return web.json_response({"ok": True})

async def handle_update_sub(request):
    try:
        b = await request.json()
        sid = int(b.get("id"))
        interval = int(b.get("interval"))
        
        # Premium tekshiruvi (agar interval 60dan kichik bo'lsa)
        if interval < 60:
            uid = await db("SELECT user_id FROM subscriptions WHERE id=?", (sid,), fetch=True)
            if uid:
                is_premium, _ = await is_user_premium(uid[0][0])
                if not is_premium:
                    return web.json_response({"ok": False, "error": "Premium obuna talab qilinadi."})
        
        await db("UPDATE subscriptions SET check_interval=? WHERE id=?", (interval, sid))
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})

async def handle_create_invoice(request):
    try:
        b = await request.json()
        days = int(b.get("days", 1))
        price = 1 if days == 1 else (5 if days == 5 else 10)
        
        link = await bot.create_invoice_link(
            title=f"{days} kunlik Premium",
            description=f"Railway bot uchun {days} kunlik premium obuna",
            payload=f"coins_{days}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Stars", amount=price)]
        )
        return web.json_response({"ok": True, "link": link})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})

async def handle_support_api(request):
    try:
        body = await request.json()
        uid = body.get("user_id")
        name = body.get("user_name")
        username = body.get("username", "")
        msg = body.get("message")
        
        # Bazaga saqlash
        await db("INSERT INTO support_chat (user_id, sender, message) VALUES (?, 'user', ?)", (uid, msg))
        
        admin_msg = f"🎧 <b>Yangi Support xabari!</b>\n\n" \
                    f"👤 <b>Kimdan:</b> {name} (@{username})\n" \
                    f"🆔 <b>ID:</b> <code>{uid}</code>\n\n" \
                    f"📝 <b>Xabar:</b>\n{msg}\n\n" \
                    f"<i>Javob berish uchun ushbu xabarga 'Reply' qiling.</i>"
        
        try:
            await bot.send_message(ADMIN_ID, admin_msg, parse_mode="HTML")
            return web.json_response({"ok": True})
        except Exception as e:
            return web.json_response({"ok": False, "error": "Admin xabar qabul qila olmadi"})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})

async def handle_get_chat_api(request):
    try:
        uid = request.query.get("user_id")
        rows = await db("SELECT sender, message, timestamp FROM support_chat WHERE user_id=? ORDER BY id ASC", (uid,), fetch=True)
        msgs = [{"sender": r[0], "text": r[1], "time": r[2]} for r in rows]
        return web.json_response({"ok": True, "messages": msgs})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})

async def handle_book_api(request):
    try:
        b = await request.json()
        uid = b.get("user_id")
        await db("""INSERT INTO bookings 
            (user_id, train_num, train_brand, from_st, to_st, date, passenger_name, passenger_passport, passenger_birth) 
            VALUES (?,?,?,?,?,?,?,?,?)""", (
            uid, b.get('train_num'), b.get('train_brand'), b.get('from_st'), b.get('to_st'), 
            b.get('date'), b.get('p_name'), b.get('p_passport'), b.get('p_birth')
        ))
        admin_msg = f"🛒 <b>Yangi Chipta Buyurtmasi!</b>\n\n" \
                    f"👤 <b>User:</b> {b.get('user_name')} (ID: {uid})\n" \
                    f"🚂 <b>Poyezd:</b> {b.get('train_brand')} (№{b.get('train_num')})\n" \
                    f"📍 <b>Yo'nalish:</b> {b.get('from_st')} → {b.get('to_st')}\n" \
                    f"📅 <b>Sana:</b> {b.get('date')}\n\n" \
                    f"👤 <b>Yo'lovchi:</b> {b.get('p_name')}\n" \
                    f"🆔 <b>Pasport:</b> {b.get('p_passport')}\n" \
                    f"🎂 <b>Tug'ilgan sana:</b> {b.get('p_birth')}"
        await bot.send_message(ADMIN_ID, admin_msg, parse_mode="HTML")
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})

async def verify_railway_login(login, password):
    """Railway saytiga email orqali login/parol tekshirish"""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        page = await context.new_page()
        try:
            logging.info(f"Email login check started for: {login}")

            # 1. Sahifani ochish
            await page.goto(
                "https://eticket.uzrailpass.uz/uz/auth/login",
                timeout=60000,
                wait_until="domcontentloaded"
            )
            # Angular render uchun kutamiz
            await page.wait_for_timeout(3000)
            logging.info("Page loaded, waiting for Angular render")

            # 2. POCHTA tabini JavaScript orqali bosish (eng ishonchli usul)
            clicked = await page.evaluate("""
                () => {
                    const allDivs = document.querySelectorAll('div');
                    for (const div of allDivs) {
                        if (div.textContent.trim() === 'POCHTA' && div.children.length === 0) {
                            div.click();
                            return true;
                        }
                    }
                    // Agar topilmasa, barcha span/label ni ham tekshiramiz
                    const allEls = document.querySelectorAll('span, label, li, a');
                    for (const el of allEls) {
                        if (el.textContent.trim() === 'POCHTA') {
                            el.click();
                            return true;
                        }
                    }
                    return false;
                }
            """)
            logging.info(f"POCHTA tab click result: {clicked}")
            await page.wait_for_timeout(1500)

            # 3. Email inputini topish (bir nechta usul bilan)
            email_input = None
            for selector in [
                "input[placeholder='Elektron pochta manzilini kiriting']",
                "input[placeholder*='pochta']",
                "input[placeholder*='email']",
                "input[placeholder*='Email']",
                "input[type='email']",
            ]:
                try:
                    el = await page.query_selector(selector)
                    if el and await el.is_visible():
                        email_input = el
                        logging.info(f"Found email input with: {selector}")
                        break
                except:
                    continue

            if not email_input:
                return False, "Email kiritish maydoni topilmadi. Sayt o'zgargan bo'lishi mumkin."

            await email_input.fill(login)
            logging.info("Email filled")

            # 4. Parol inputini topish
            pass_input = None
            for selector in [
                "input[placeholder='Parolni kiriting']",
                "input[placeholder*='Parol']",
                "input[type='password']",
            ]:
                try:
                    el = await page.query_selector(selector)
                    if el and await el.is_visible():
                        pass_input = el
                        logging.info(f"Found password input with: {selector}")
                        break
                except:
                    continue

            if not pass_input:
                return False, "Parol kiritish maydoni topilmadi."

            await pass_input.fill(password)
            logging.info("Password filled")

            # 5. Kirish tugmasini bosish
            await page.wait_for_timeout(500)
            btn_clicked = await page.evaluate("""
                () => {
                    const btns = document.querySelectorAll('button');
                    for (const btn of btns) {
                        if (btn.textContent.trim().includes('KIRISH') || 
                            btn.textContent.trim().includes('Kirish') ||
                            btn.type === 'submit') {
                            btn.click();
                            return btn.textContent.trim();
                        }
                    }
                    return null;
                }
            """)
            logging.info(f"Login button clicked: {btn_clicked}")

            # 6. Natijani tekshirish
            try:
                await page.wait_for_url(
                    lambda url: "login" not in url,
                    timeout=20000
                )
                logging.info(f"Login SUCCESS. Redirect to: {page.url}")
                return True, None
            except:
                # Xatolik xabarini qidirish
                err_text = await page.evaluate("""
                    () => {
                        const selectors = [
                            '.alert-danger', '.invalid-feedback', 
                            '.text-danger', '.error-message',
                            '[class*="error"]', '[class*="alert"]'
                        ];
                        for (const sel of selectors) {
                            const el = document.querySelector(sel);
                            if (el && el.textContent.trim()) {
                                return el.textContent.trim();
                            }
                        }
                        return null;
                    }
                """)
                current_url = page.url
                logging.error(f"Login failed. URL: {current_url}, Error: {err_text}")
                if err_text:
                    return False, err_text
                return False, "Login yoki parol noto'g'ri."

        except Exception as e:
            logging.error(f"Login exception [{type(e).__name__}]: {e}")
            return False, f"Xato [{type(e).__name__}]: {str(e)[:100]}"
        finally:
            await browser.close()

async def handle_profile_api(request):
    uid = request.query.get("user_id")
    if request.method == "GET":
        user = await db("SELECT p_name, p_passport, p_birth, r_login, r_password FROM users WHERE user_id=?", (int(uid),), fetch=True)
        if user:
            return web.json_response({"ok": True, "p_name": user[0][0], "p_passport": user[0][1], "p_birth": user[0][2], "r_login": user[0][3], "r_password": user[0][4]})
        return web.json_response({"ok": False})
    else:
        b = await request.json()
        login = b.get('login', '').strip()
        password = b.get('password', '').strip()
        
        # Qat'iy avtorizatsiya
        if login and password:
            ok, err = await verify_railway_login(login, password)
            if not ok:
                return web.json_response({"ok": False, "error": err})
        
        await db("""INSERT INTO users (user_id, p_name, p_passport, p_birth, r_login, r_password) 
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET 
                    p_name=excluded.p_name, p_passport=excluded.p_passport, 
                    p_birth=excluded.p_birth, r_login=excluded.r_login, 
                    r_password=excluded.r_password""", 
                 (int(uid), b.get('name'), b.get('passport'), b.get('birth'), login, password))
        return web.json_response({"ok": True})

async def handle_logout_api(request):
    uid = request.query.get("user_id")
    await db("UPDATE users SET r_login=NULL, r_password=NULL WHERE user_id=?", (int(uid),))
    return web.json_response({"ok": True})

async def run_auto_booking(sub_id, passenger_data=None):
    """Orqa fonda Playwright orqali to'liq avtomatik chipta olish jarayoni"""
    logging.info(f"Auto-booking started for sub: {sub_id}")
    
    sub_rows = await db(
        "SELECT user_id, from_code, to_code, date, train_num, preferred_seats FROM subscriptions WHERE id=?",
        (sub_id,), fetch=True
    )
    if not sub_rows: return
    uid, f_code, t_code, date, t_num, prefs_json = sub_rows[0]
    
    user_rows = await db(
        "SELECT p_name, p_passport, p_birth, r_login, r_password FROM users WHERE user_id=?",
        (uid,), fetch=True
    )
    if not user_rows or not user_rows[0][3]:
        await bot.send_message(uid, "❌ <b>Xato:</b> Profilingizda eticket login/parol yo'q!\nWebApp → Profil bo'limiga kiring.", parse_mode="HTML")
        return
    
    p_name, p_pass, p_birth, r_login, r_pass = user_rows[0]
    if passenger_data:
        p_name = passenger_data.get('name', p_name)
        p_pass = passenger_data.get('passport', p_pass)
        p_birth = passenger_data.get('birth', p_birth)

    name_parts = (p_name or '').split()
    familiya = name_parts[0] if len(name_parts) > 0 else ''
    ism = name_parts[1] if len(name_parts) > 1 else ''
    passport_series = (p_pass or '')[:2].upper()
    passport_number = (p_pass or '')[2:]
    birth_formatted = p_birth or ''
    if birth_formatted and '-' in birth_formatted:
        parts = birth_formatted.split('-')
        if len(parts) == 3:
            birth_formatted = f"{parts[2]}/{parts[1]}/{parts[0]}"

    await bot.send_message(uid, "🔄 <b>Avtomatik chipta olish boshlanmoqda...</b>", parse_mode="HTML")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        page = await context.new_page()
        try:
            # ── 1. LOGIN ─────────────────────────────────────────────────
            await bot.send_message(uid, "1️⃣ Saytga kirilmoqda...")
            await page.goto("https://eticket.uzrailpass.uz/uz/auth/login", timeout=60000, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            
            await page.evaluate("""
                () => {
                    for (const el of document.querySelectorAll('div, span, li')) {
                        if (el.textContent.trim() === 'POCHTA') { el.click(); return; }
                    }
                }
            """)
            await page.wait_for_timeout(1500)
            
            for sel in ["input[placeholder='Elektron pochta manzilini kiriting']", "input[placeholder*='pochta']", "input[type='email']"]:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    await el.fill(r_login); break
            
            for sel in ["input[placeholder='Parolni kiriting']", "input[type='password']"]:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    await el.fill(r_pass); break
            
            await page.evaluate("""
                () => {
                    for (const btn of document.querySelectorAll('button')) {
                        if (btn.textContent.includes('KIRISH') || btn.type === 'submit') { btn.click(); return; }
                    }
                }
            """)
            try:
                await page.wait_for_url(lambda url: "login" not in url, timeout=20000)
            except:
                await bot.send_message(uid, "❌ <b>Login xato!</b> Profilingizdagi login/parolni tekshiring.", parse_mode="HTML")
                return

            # ── 2. POYEZD QIDIRISH ───────────────────────────────────────
            await bot.send_message(uid, "2️⃣ Poyezd qidirilmoqda...")
            search_date = date
            if '-' in date:
                p = date.split('-')
                search_date = f"{p[2]}.{p[1]}.{p[0]}"
            url = f"https://eticket.uzrailpass.uz/uz/pages/trains-page?date={search_date}&from={f_code}&to={t_code}"
            await page.goto(url, timeout=60000, wait_until="domcontentloaded")
            
            try:
                await page.wait_for_selector('app-train-item, .train-card', timeout=15000)
            except:
                pass
            await page.wait_for_timeout(2000)
            
            train_items = await page.query_selector_all('app-train-item, li.train-item, .train-card, [class*="train-item"]')
            clicked_train = False
            
            import re
            match = re.search(r'\d+', t_num)
            t_num_digits = match.group() if match else t_num
            t_num_clean = t_num.lstrip('0')
            
            for item in train_items:
                text = await item.inner_text()
                
                # Agar element o'ta qisqa matnga ega bo'lsa (masalan faqat raqamning o'zi bo'lgan child element), skip
                # Lekin biz buni button bilan tekshiramiz.
                btn = await item.query_selector('.btn-primary, button, a.btn, [class*="btn-primary"]')
                if not btn:
                    continue # Tugmasi yo'q element poyezd kartochkasi emas
                
                # Matn tekshiruvi: aniq raqam, nolsiz raqam, yoki faqat sonlar
                if t_num in text or (t_num_clean and t_num_clean in text) or (t_num_digits and t_num_digits in text):
                    await btn.click()
                    clicked_train = True
                    break
            
            if not clicked_train:
                await page.screenshot(path="train_error.png")
                from aiogram.types import FSInputFile
                await bot.send_photo(uid, FSInputFile("train_error.png"), caption=f"❌ <b>Xato:</b> {t_num} poyezdni tanlab bo'lmadi. Sahifa holati:")
                
                # Qoshimcha debug ma'lumot
                train_items = await page.query_selector_all('*')
                all_text = await page.evaluate("() => document.body.innerText")
                with open("error_text.txt", "w", encoding="utf-8") as f:
                    f.write(all_text)
                await bot.send_document(uid, FSInputFile("error_text.txt"), caption="Sahifa matni")
                
                return
            await page.wait_for_timeout(3000)

            # ── 3. VAGON TANLASH ─────────────────────────────────────────
            await bot.send_message(uid, "3️⃣ Vagon va o'rindiq tanlanmoqda...")
            vagon_clicked = await page.evaluate("""
                () => {
                    const sels = ['app-car-item', '.car-item', '[class*="wagon"]:not(.disabled)', '[class*="car"]:not(.disabled)', '.wagon-item:not(.disabled)'];
                    for (const s of sels) {
                        const els = document.querySelectorAll(s);
                        for (const el of els) {
                            if (el.textContent.trim() && !el.classList.contains('disabled')) { 
                                el.click(); 
                                return true; 
                            }
                        }
                    }
                    return false;
                }
            """)
            if not vagon_clicked:
                await bot.send_message(uid, "❌ <b>Xato:</b> Bo'sh vagon topilmadi.")
                return
            await page.wait_for_timeout(3000)
            
            # O'rindiq tanlash
            safe_prefs = prefs_json if prefs_json else "[]"
            seat_clicked = await page.evaluate(f"""
                () => {{
                    const prefs = {safe_prefs};
                    const sels = ['.seat-available', '.place-item:not(.occupied)', '.seat-item:not(.busy)', '[class*="seat"]:not([class*="occupied"]):not([class*="sold"])', '[class*="place"]:not([class*="busy"]):not([class*="occupied"])'];
                    
                    let allSeats = [];
                    for (const s of sels) {{
                        const els = document.querySelectorAll(s);
                        if (els.length > 0) {{
                            allSeats = Array.from(els);
                            break;
                        }}
                    }}

                    if (allSeats.length === 0) return false;

                    for (const el of allSeats) {{
                        const text = el.textContent.trim();
                        const numMatch = text.match(/[0-9]+/);
                        if (numMatch) {{
                            const num = parseInt(numMatch[0]);
                            const isLower = (num % 2 !== 0); // Toq - pastki
                            const isUpper = (num % 2 === 0); // Juft - tepadagi

                            let match = false;
                            if (!prefs || prefs.length === 0) match = true;
                            else if (prefs.includes('lower') && isLower) match = true;
                            else if (prefs.includes('upper') && isUpper) match = true;
                            else if (prefs.includes('sitting')) match = true;

                            if (match) {{
                                el.click();
                                return true;
                            }}
                        }} else {{
                            // Raqam yo'q bo'lsa
                            if (!prefs || prefs.length === 0 || prefs.includes('sitting')) {{
                                el.click();
                                return true;
                            }}
                        }}
                    }}
                    return false; // Talab qilingan o'rindiq turi topilmadi
                }}
            """)
            if not seat_clicked:
                await bot.send_message(uid, "❌ <b>Xato:</b> Siz xohlagan turdagi bo'sh o'rindiq (pastki/tepa) topilmadi.")
                return
            await page.wait_for_timeout(1000)
            
            # Davom etish
            await page.evaluate("""
                () => {
                    for (const btn of document.querySelectorAll('button')) {
                        const t = btn.textContent.toLowerCase();
                        if (t.includes('davom') || t.includes('continue') || t.includes('keyingi')) { btn.click(); return; }
                    }
                }
            """)
            await page.wait_for_timeout(3000)

            # ── 4. YO'LOVCHI MA'LUMOTLARI ─────────────────────────────────
            if "passenger" not in page.url and "yo'lovchi" not in page.url.lower():
                # Agar hali ham o'sha sahifada bo'lsak, yana bir bor Davom etishni bosamiz
                await page.evaluate("""
                    () => {
                        const btn = document.querySelector('button.next-btn, button[class*="next"]');
                        if (btn) btn.click();
                    }
                """)
                await page.wait_for_timeout(2000)

            await bot.send_message(uid, "4️⃣ Yo'lovchi ma'lumotlari to'ldirilmoqda...")
            
            async def fill_field(selectors, value):
                for sel in selectors:
                    try:
                        el = await page.query_selector(sel)
                        if el and await el.is_visible():
                            await el.fill(value)
                            return True
                    except: continue
                return False

            await fill_field(["input[placeholder='Familiya']", "input[placeholder*='Familiya']", "input[formcontrolname='lastName']"], familiya)
            await fill_field(["input[placeholder='Ism']", "input[placeholder*='Ism']", "input[formcontrolname='firstName']"], ism)
            await fill_field(["input[placeholder='KK/OO/YYYY']", "input[placeholder*='sana']", "input[formcontrolname='birthday']"], birth_formatted)
            
            # Jins tanlash
            await page.evaluate("""
                () => {
                    const radios = document.querySelectorAll('input[type="radio"]');
                    for (const r of radios) {
                        const lbl = document.querySelector(`label[for="${r.id}"]`);
                        if (lbl && (lbl.textContent.includes('Erkak') || lbl.textContent.includes('Male'))) { r.click(); return; }
                    }
                    if (radios.length > 0) radios[0].click();
                }
            """)
            
            await fill_field(["input[placeholder*='__']", "input[placeholder*='seriya']", "input[placeholder*='hujjat']", "input[placeholder*='Pasport']", "input[formcontrolname='documentNumber']"], f"{passport_series}{passport_number}")
            await page.wait_for_timeout(500)

            # Davom etish
            await page.evaluate("""
                () => {
                    for (const btn of document.querySelectorAll('button')) {
                        const t = btn.textContent.toLowerCase();
                        if (t.includes('davom') || t.includes('continue') || t.includes('rasmiylashtirish')) { btn.click(); return; }
                    }
                }
            """)
            await page.wait_for_timeout(4000)

            # ── 5. TASDIQLASH ────────────────────────────────────────────
            await bot.send_message(uid, "5️⃣ Buyurtma tasdiqlanmoqda...")
            
            # Oferta checkbox
            await page.evaluate("""
                () => {
                    for (const cb of document.querySelectorAll('input[type="checkbox"]')) {
                        if (!cb.checked) cb.click();
                    }
                }
            """)
            await page.wait_for_timeout(500)
            
            await page.evaluate("""
                () => {
                    for (const btn of document.querySelectorAll('button')) {
                        const t = btn.textContent.trim();
                        if (t.includes('Tasdiqlash') || t.includes('Confirm') || t.includes("To'lov") || t.includes("O'tish")) { btn.click(); return; }
                    }
                }
            """)
            await page.wait_for_timeout(6000)

            # ── 6. TO'LOV SAHIFASI — KARTA SO'RASH ───────────────────────
            final_url = page.url
            logging.info(f"Payment URL: {final_url}")

            if "payment" not in final_url and "to-lov" not in final_url and "pay" not in final_url and "checkout" not in final_url:
                await bot.send_message(
                    uid,
                    f"❌ <b>To'lov sahifasiga o'ta olmadim.</b>\n\n"
                    f"Ehtimol, joy allaqachon band qilingan yoki xatolik yuz berdi.\n"
                    f"Sahifa: {final_url}",
                    parse_mode="HTML"
                )
            else:
                # Browser session ni _payment_sessions ga saqlab qo'yamiz
                # (browser hali yopilmaydi — finally da ham yopmaymiz)
                _payment_sessions[uid] = {
                    'page': page,
                    'browser': browser,
                    'context': context,
                    'sub_id': sub_id,
                    'step': 'card'
                }
                # Botdan karta ma'lumotlarini so'raymiz
                await bot.send_message(
                    uid,
                    "💳 <b>To'lov sahifasiga yetib keldik!</b>\n\n"
                    "Karta raqami va amal qilish muddatini yuboring:\n"
                    "<code>XXXXXXXXXXXXXXXX MM/YY</code>\n\n"
                    "<i>Misol: 8600123456789012 08/26</i>",
                    parse_mode="HTML"
                )
                return  # browser yopilmaydi, finally o'tkazib yuboriladi
                
        except Exception as e:
            logging.error(f"Auto-booking error [{type(e).__name__}]: {e}")
            await bot.send_message(uid, f"❌ <b>Xato:</b>\n<code>{type(e).__name__}: {str(e)[:150]}</code>", parse_mode="HTML")
        finally:
            # Agar _payment_sessions da bo'lsa — browser ni YOPMAYMIZ
            if uid not in _payment_sessions:
                await browser.close()

async def handle_autobook_api(request):
    """WebApp dan kelgan bron so'rovini qayta ishlash"""
    try:
        b = await request.json()
        sub_id = b.get('sub_id')
        passenger = b.get('passenger', {})
        if not sub_id:
            return web.json_response({"ok": False, "error": "sub_id kerak"})
        asyncio.create_task(run_auto_booking(sub_id, passenger))
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


async def handle_flights_api(request):
    """O'zbekiston ichki aviareyslari 2 oylik kalendar narxlari (har bir kunda aniq reys bilan)"""
    try:
        body = await request.json()
        f_iata = str(body.get("from", "")).upper().strip()
        t_iata = str(body.get("to", "")).upper().strip()

        if f_iata not in DOMESTIC_AIRPORTS or t_iata not in DOMESTIC_AIRPORTS:
            return web.json_response({"flights": [], "error": "Faqat O'zbekiston ichki aeroportlari qo'llab-quvvatlanadi."})
        if f_iata == t_iata:
            return web.json_response({"flights": [], "error": "Qayerdan va Qayerga bir xil bo'lishi mumkin emas."})

        today = datetime.now().date()
        m1_dt = today.replace(day=1)
        m2_dt = (m1_dt + timedelta(days=32)).replace(day=1)
        m1_ym = m1_dt.strftime("%Y-%m")
        m2_ym = m2_dt.strftime("%Y-%m")
        today_str = today.strftime("%Y-%m-%d")

        cache_key = (f_iata, t_iata, m1_ym, bool(TRAVELPAYOUTS_TOKEN))
        cached = _flights_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < FLIGHTS_CACHE_TTL:
            return web.json_response(cached[1])

        session = await get_http_session()
        by_date = {}

        if TRAVELPAYOUTS_TOKEN:
            # Travelpayouts v3 (market=uz) — faqat aniq aviakompaniya, reys raqami va vaqti bor kunlar
            async def _fetch_month(ym):
                params = {
                    "origin": f_iata,
                    "destination": t_iata,
                    "departure_at": ym,
                    "direct": "true",
                    "one_way": "true",
                    "currency": "uzs",
                    "market": "uz",
                    "limit": "100",
                    "sorting": "price",
                    "token": TRAVELPAYOUTS_TOKEN,
                }
                async with session.get(
                    "https://api.travelpayouts.com/aviasales/v3/prices_for_dates",
                    params=params,
                    headers={"Accept": "application/json", "X-Access-Token": TRAVELPAYOUTS_TOKEN},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as r:
                    if r.status == 200:
                        return await r.json(content_type=None)
                    return {}

            res1, res2 = await asyncio.gather(_fetch_month(m1_ym), _fetch_month(m2_ym))
            for raw in (res1, res2):
                for it in (raw.get("data") or []):
                    dep_at = str(it.get("departure_at") or "")
                    dep = dep_at[:10]
                    price = int(it.get("price") or 0)
                    if not dep or price <= 0 or dep < today_str:
                        continue
                    ddmm = f"{dep[8:10]}{dep[5:7]}"
                    link = str(it.get("link") or "")
                    buy_url = f"https://www.aviasales.uz{link}" if link.startswith("/") else f"https://www.aviasales.uz/search/{f_iata}{ddmm}{t_iata}1"
                    if dep not in by_date or price < by_date[dep]["price"]:
                        by_date[dep] = {
                            "depart_date": dep,
                            "price": price,
                            "changes": int(it.get("transfers") or 0),
                            "buy_url": buy_url,
                        }
        else:
            # Token bo'lmasa eski ochiq price_matrix fallback
            m1_str = m1_dt.strftime("%Y-%m-01")
            m2_str = m2_dt.strftime("%Y-%m-01")
            url = (
                f"https://explore-api.aviasales.ru/api/v1/price_matrix.json"
                f"?origin={f_iata}&destination={t_iata}"
                f"&depart_months[]={m1_str}&depart_months[]={m2_str}"
                f"&currency=uzs&one_way=true&market=uz"
            )
            async with session.get(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status != 200:
                    return web.json_response({"flights": [], "error": f"Aviabilet serveri javob bermadi (HTTP {r.status})"})
                raw = await r.json(content_type=None)
            if isinstance(raw, list):
                for it in raw:
                    dep = it.get("depart_date")
                    price = int(it.get("value") or 0)
                    if not dep or price <= 0 or dep < today_str:
                        continue
                    ddmm = f"{dep[8:10]}{dep[5:7]}"
                    by_date[dep] = {
                        "depart_date": dep,
                        "price": price,
                        "changes": int(it.get("number_of_changes") or 0),
                        "buy_url": f"https://www.aviasales.uz/search/{f_iata}{ddmm}{t_iata}1",
                    }

        items = sorted(by_date.values(), key=lambda x: x["depart_date"])
        if items:
            min_price = min(x["price"] for x in items)
            cheap_threshold = min_price * 1.15
            for x in items:
                x["is_cheap"] = (x["price"] <= cheap_threshold)

        resp_data = {
            "flights": items,
            "months": [m1_ym, m2_ym],
            "today": today_str,
            "from_code": f_iata,
            "to_code": t_iata,
            "from_name": DOMESTIC_AIRPORTS[f_iata],
            "to_name": DOMESTIC_AIRPORTS[t_iata],
        }
        if len(_flights_cache) > 200:
            _flights_cache.clear()
        _flights_cache[cache_key] = (time.time(), resp_data)
        return web.json_response(resp_data)
    except Exception as e:
        logging.exception(f"handle_flights_api xato: {e}")
        return web.json_response({"flights": [], "error": "Aviabilet qidirishda xatolik yuz berdi."})

async def fetch_silk_avia_day(f_iata: str, t_iata: str, iso_date: str) -> list:
    """Silk Avia (pss.silk-avia.com) dan aniq kun reyslarini (uchish/qo'nish vaqti, reys raqami, narx) olish"""
    cache_key = (f_iata, t_iata, iso_date)
    cached = _flight_details_cache.get(cache_key)
    if cached and (time.time() - cached[0]) < FLIGHTS_CACHE_TTL:
        return cached[1]

    flights = []
    try:
        y, m, d = iso_date.split("-")
        dep_dot = f"{d}.{m}.{y}"
        url = (
            f"https://pss.silk-avia.com/ibe/availability"
            f"?tripType=ONE_WAY&depPort={f_iata}&arrPort={t_iata}"
            f"&departureDate={dep_dot}&adult=1&child=0&infant=0&lang=EN&currency=UZS"
        )
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }
        session = await get_http_session()
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status == 200:
                h = await r.text()
                parts = h.split('<div class="js-journey"')[1:]
                for p in parts:
                    chunk = p[:12000]
                    fn = re.search(r'class="flight-no"[^>]*>\s*([^<\s]+)', chunk)
                    dur = re.search(r'class="flight-duration"[^>]*>\s*([^<]+)', chunk)
                    times = re.findall(r'class="time"[^>]*>\s*(\d{2}:\d{2})', chunk)
                    price_m = re.search(r'class="currency-best-offer"[^>]*>\s*([\d\s\xa0]+)\s*UZS', chunk)
                    if not price_m:
                        price_m = re.search(r'class="price-text-single-line[^"]*"[^>]*>\s*([\d\s\xa0]+)\s*UZS', chunk)
                    if fn and len(times) >= 2:
                        price = int(re.sub(r"\D", "", price_m.group(1))) if price_m else 0
                        flights.append({
                            "airline": "Silk Avia",
                            "flight_no": fn.group(1).strip(),
                            "dep_time": times[0],
                            "arr_time": times[1],
                            "duration": dur.group(1).strip() if dur else "",
                            "price": price,
                            "buy_url": url,
                        })
        flights.sort(key=lambda x: x["dep_time"])
    except Exception as e:
        logging.warning(f"fetch_silk_avia_day xato ({f_iata}->{t_iata} {iso_date}): {e}")

    if len(_flight_details_cache) > 200:
        _flight_details_cache.clear()
    _flight_details_cache[cache_key] = (time.time(), flights)
    return flights

async def get_centrum_meridian() -> list:
    """Centrum Air reys jadvali (qo'nish vaqtini topish uchun, 10 daqiqa kesh)"""
    if _meridian_cache["data"] and (time.time() - _meridian_cache["ts"]) < 600:
        return _meridian_cache["data"]
    try:
        session = await get_http_session()
        async with session.get(
            "https://centrum-air.com/api/meridian",
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=12),
        ) as r:
            if r.status == 200:
                data = await r.json(content_type=None)
                if isinstance(data, list):
                    _meridian_cache["data"] = data
                    _meridian_cache["ts"] = time.time()
                    return data
    except Exception as e:
        logging.warning(f"get_centrum_meridian xato: {e}")
    return _meridian_cache["data"]

# Ichki reyslarning o'rtacha parvoz davomiyligi (daqiqada, qo'nish vaqtini hisoblash uchun)
DOMESTIC_FLIGHT_MINS = {
    frozenset(("TAS", "SKD")): 55,
    frozenset(("TAS", "BHK")): 75,
    frozenset(("TAS", "UGC")): 95,
    frozenset(("TAS", "NCU")): 105,
    frozenset(("TAS", "FEG")): 50,
    frozenset(("TAS", "NMA")): 50,
    frozenset(("TAS", "AZN")): 55,
    frozenset(("TAS", "TMJ")): 80,
    frozenset(("TAS", "KSQ")): 65,
    frozenset(("TAS", "NVI")): 65,
    frozenset(("SKD", "BHK")): 45,
    frozenset(("SKD", "UGC")): 75,
    frozenset(("BHK", "UGC")): 55,
}

def _calc_arr_and_dur(dep_time: str, f_iata: str, t_iata: str):
    if not dep_time or ":" not in dep_time:
        return "", ""
    mins = DOMESTIC_FLIGHT_MINS.get(frozenset((f_iata, t_iata)), 70)
    try:
        h, m = map(int, dep_time.split(":")[:2])
        total = (h * 60 + m + mins) % (24 * 60)
        arr = f"{total // 60:02d}:{total % 60:02d}"
        dur = f"{mins // 60}h {mins % 60}m" if mins >= 60 and mins % 60 else (f"{mins // 60}h" if mins >= 60 else f"{mins}m")
        return arr, dur
    except Exception:
        return "", ""

async def fetch_centrum_air_day(f_iata: str, t_iata: str, iso_date: str) -> list:
    """Centrum Air (centrum-air.com/api/lowest-price) dan aniq kun reysini olish"""
    flights = []
    try:
        y, m, d = iso_date.split("-")
        dt_obj = datetime.strptime(iso_date, "%Y-%m-%d").date()
        d_slash = f"{d}/{m}/{y}"
        d_from = (dt_obj - timedelta(days=1)).strftime("%d/%m/%Y")
        d_to = (dt_obj + timedelta(days=1)).strftime("%d/%m/%Y")
        ddmm = f"{d}{m}"
        payload = {
            "origin": f_iata,
            "destination": t_iata,
            "outboundDateFrom": d_from,
            "outboundDateTo": d_to,
            "currency": "UZS",
            "journeyType": "OW",
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        session = await get_http_session()
        async with session.post(
            "https://centrum-air.com/api/lowest-price",
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=12),
        ) as r:
            if r.status != 200:
                return []
            data = await r.json(content_type=None)

        if not data or not data.get("success"):
            return []

        price = int(data.get("totalPrice") or 0)
        meridian = await get_centrum_meridian()

        for fl in data.get("flights") or []:
            dep_raw = str(fl.get("departureDate") or "")
            # Faqat so'ralgan kunga mos reysni olamiz ("DD/MM/YYYY HH:MM")
            if d_slash not in dep_raw:
                continue
            dep_time = dep_raw.split(" ")[1][:5] if " " in dep_raw else ""
            fn_raw = str(fl.get("flightNo") or "").strip()
            fn_digits = re.sub(r"\D", "", fn_raw).lstrip("0")

            # Meridian jadvalidan qo'nish vaqtini qidiramiz; topilmasa standart parvoz vaqtidan hisoblaymiz
            arr_time = ""
            duration = ""
            for mf in meridian:
                if mf.get("departure") == f_iata and mf.get("arrival") == t_iata:
                    mf_num = re.sub(r"\D", "", str(mf.get("flight") or "")).lstrip("0")
                    if fn_digits and mf_num == fn_digits:
                        legs = mf.get("legs") or []
                        if legs:
                            arr_local = str(legs[-1].get("arrival_plan_local") or "")
                            if " " in arr_local:
                                arr_time = arr_local.split(" ")[1][:5]
                                break

            if not arr_time and dep_time:
                arr_time, duration = _calc_arr_and_dur(dep_time, f_iata, t_iata)
            elif dep_time and arr_time:
                try:
                    dh, dm = map(int, dep_time.split(":"))
                    ah, am = map(int, arr_time.split(":"))
                    diff = (ah * 60 + am - (dh * 60 + dm)) % (24 * 60)
                    if diff > 0:
                        duration = f"{diff // 60}h {diff % 60}m" if diff >= 60 and diff % 60 else (f"{diff // 60}h" if diff >= 60 else f"{diff}m")
                except Exception:
                    pass

            flights.append({
                "airline": "Centrum Air",
                "flight_no": fn_raw or "C6",
                "dep_time": dep_time,
                "arr_time": arr_time,
                "duration": duration,
                "price": price,
                "buy_url": f"https://www.aviasales.uz/search/{f_iata}{ddmm}{t_iata}1",
            })
    except Exception as e:
        logging.warning(f"fetch_centrum_air_day xato ({f_iata}->{t_iata} {iso_date}): {e}")
    return flights

AIRLINE_NAMES = {
    "HY": "Uzbekistan Airways",
    "UH": "Silk Avia",
    "C6": "Centrum Air",
    "HH": "Qanot Sharq",
    "7Q": "Fly Khiva",
}

def _parse_travelpayouts_offers(raw: dict, f_iata: str, t_iata: str, iso_date: str) -> list:
    """Travelpayouts /aviasales/v3/prices_for_dates javobini yagona formatga o'tkazish"""
    y, m, d = iso_date.split("-")
    ddmm = f"{d}{m}"
    by_flight = {}

    for item in raw.get("data") or []:
        dep_at = str(item.get("departure_at") or "")
        if not dep_at.startswith(iso_date):
            continue
        carrier = str(item.get("airline") or "").upper()
        num = str(item.get("flight_number") or "").strip()
        dep_time = dep_at[11:16] if len(dep_at) >= 16 else ""
        dur_mins = int(item.get("duration_to") or item.get("duration") or 0)

        arr_time = ""
        dur_str = ""
        if dep_time and ":" in dep_time:
            if dur_mins > 0:
                try:
                    dh, dm = map(int, dep_time.split(":"))
                    tot = (dh * 60 + dm + dur_mins) % (24 * 60)
                    arr_time = f"{tot // 60:02d}:{tot % 60:02d}"
                    dur_str = f"{dur_mins // 60}h {dur_mins % 60}m" if dur_mins >= 60 and dur_mins % 60 else (f"{dur_mins // 60}h" if dur_mins >= 60 else f"{dur_mins}m")
                except Exception:
                    pass
            else:
                arr_time, dur_str = _calc_arr_and_dur(dep_time, f_iata, t_iata)

        price_uzs = int(item.get("price") or 0)
        airline_name = AIRLINE_NAMES.get(carrier, carrier or "Aviakompaniya")
        flight_no = f"{carrier}-{num}" if carrier and num else (carrier or num)
        link = str(item.get("link") or "")
        buy_url = f"https://www.aviasales.uz{link}" if link.startswith("/") else f"https://www.aviasales.uz/search/{f_iata}{ddmm}{t_iata}1"

        key = (carrier, num, dep_time)
        if key not in by_flight or (price_uzs > 0 and (by_flight[key]["price"] == 0 or price_uzs < by_flight[key]["price"])):
            by_flight[key] = {
                "airline": airline_name,
                "carrier": carrier,
                "flight_no": flight_no,
                "dep_time": dep_time,
                "arr_time": arr_time,
                "duration": dur_str,
                "price": price_uzs,
                "buy_url": buy_url,
            }
    return list(by_flight.values())

async def fetch_travelpayouts_day(f_iata: str, t_iata: str, iso_date: str) -> list:
    """Travelpayouts (Aviasales Data API v3) orqali Uzbekistan Airways (HY) va boshqa ichki reyslarni olish"""
    if not TRAVELPAYOUTS_TOKEN:
        return []
    try:
        params = {
            "origin": f_iata,
            "destination": t_iata,
            "departure_at": iso_date,
            "direct": "true",
            "one_way": "true",
            "currency": "uzs",
            "market": "uz",
            "limit": "30",
            "sorting": "price",
            "token": TRAVELPAYOUTS_TOKEN,
        }
        session = await get_http_session()
        async with session.get(
            "https://api.travelpayouts.com/aviasales/v3/prices_for_dates",
            params=params,
            headers={"Accept": "application/json", "X-Access-Token": TRAVELPAYOUTS_TOKEN},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as r:
            if r.status == 200:
                raw = await r.json(content_type=None)
                return _parse_travelpayouts_offers(raw, f_iata, t_iata, iso_date)
            logging.warning(f"Travelpayouts HTTP {r.status}: {(await r.text())[:180]}")
    except Exception as e:
        logging.warning(f"fetch_travelpayouts_day xato ({f_iata}->{t_iata} {iso_date}): {e}")
    return []

WEEKDAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

def _parse_airlabs_routes_for_date(routes: list, iso_date: str) -> list:
    """AirLabs /v9/routes haftalik jadvalidan berilgan sanaga mos Uzbekistan Airways (HY) reyslarini ajratish"""
    try:
        dow_key = WEEKDAY_KEYS[datetime.strptime(iso_date, "%Y-%m-%d").weekday()]
    except Exception:
        return []
    out = []
    for r in routes or []:
        days = [str(d).lower() for d in (r.get("days") or [])]
        if days and dow_key not in days:
            continue
        carrier = str(r.get("airline_iata") or "HY").upper()
        fn = str(r.get("flight_iata") or f"{carrier}-{r.get('flight_number', '')}").strip()
        dep_time = str(r.get("dep_time") or "")[:5]
        arr_time = str(r.get("arr_time") or "")[:5]
        dur_mins = int(r.get("duration") or 0)
        dur_str = (
            f"{dur_mins // 60}h {dur_mins % 60}m"
            if dur_mins >= 60 and dur_mins % 60
            else (f"{dur_mins // 60}h" if dur_mins >= 60 else (f"{dur_mins}m" if dur_mins > 0 else ""))
        )
        if dep_time:
            out.append({
                "airline": AIRLINE_NAMES.get(carrier, "Uzbekistan Airways"),
                "carrier": carrier,
                "flight_no": fn,
                "dep_time": dep_time,
                "arr_time": arr_time,
                "duration": dur_str,
                "price": 0,  # Jadval bo'yicha (narx saytda tekshiriladi)
                "buy_url": "https://booking.uzairways.com/uz/",
            })
    return out

async def fetch_airlabs_hy_day(f_iata: str, t_iata: str, iso_date: str) -> list:
    """AirLabs API v9 (/routes) orqali Uzbekistan Airways (HY) haftalik jadvalini olish (24 soat kesh)"""
    if not AIRLABS_API_KEY:
        return []
    cache_key = (f_iata, t_iata)
    cached = _airlabs_routes_cache.get(cache_key)
    if cached and (time.time() - cached[0]) < 86400:
        return _parse_airlabs_routes_for_date(cached[1], iso_date)
    try:
        params = {
            "api_key": AIRLABS_API_KEY,
            "dep_iata": f_iata,
            "arr_iata": t_iata,
            "airline_iata": "HY",
        }
        session = await get_http_session()
        async with session.get(
            "https://airlabs.co/api/v9/routes",
            params=params,
            headers={"Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=12),
        ) as r:
            if r.status == 200:
                raw = await r.json(content_type=None)
                routes = raw.get("response") if isinstance(raw, dict) else []
                if isinstance(routes, list):
                    _airlabs_routes_cache[cache_key] = (time.time(), routes)
                    return _parse_airlabs_routes_for_date(routes, iso_date)
            else:
                logging.warning(f"AirLabs HTTP {r.status}: {(await r.text())[:160]}")
    except Exception as e:
        logging.warning(f"fetch_airlabs_hy_day xato ({f_iata}->{t_iata}): {e}")
    return []

async def handle_flight_details_api(request):
    """Tanlangan kun uchun batafsil reyslar (Silk Avia + Centrum Air + Travelpayouts + AirLabs HY jadvali)"""
    try:
        b = await request.json()
        f_iata = str(b.get("from", "")).upper().strip()
        t_iata = str(b.get("to", "")).upper().strip()
        dep = str(b.get("date", "")).strip()
        if f_iata not in DOMESTIC_AIRPORTS or t_iata not in DOMESTIC_AIRPORTS or not dep:
            return web.json_response({"flights": []})

        cache_key = ("all", f_iata, t_iata, dep)
        cached = _flight_details_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < FLIGHTS_CACHE_TTL:
            return web.json_response({"flights": cached[1]})

        silk_list, centrum_list, tp_list, hy_sched_list = await asyncio.gather(
            fetch_silk_avia_day(f_iata, t_iata, dep),
            fetch_centrum_air_day(f_iata, t_iata, dep),
            fetch_travelpayouts_day(f_iata, t_iata, dep),
            fetch_airlabs_hy_day(f_iata, t_iata, dep),
        )

        # Dublikatlarni (bir xil aviakompaniya + uchish vaqti) birlashtirib, eng arzon narxni olamiz
        merged = {}
        for item in silk_list + centrum_list + tp_list + hy_sched_list:
            carrier = item.get("carrier") or (
                "UH" if item.get("airline") == "Silk Avia"
                else ("C6" if item.get("airline") == "Centrum Air" else item.get("airline", ""))
            )
            key = (carrier, item.get("dep_time") or "")
            if key not in merged:
                merged[key] = dict(item, carrier=carrier)
            else:
                cur = merged[key]
                # Eng arzon narx va unga mos buy_url ni olamiz
                if item.get("price", 0) > 0 and (cur.get("price", 0) == 0 or item["price"] < cur["price"]):
                    cur["price"] = item["price"]
                    if item.get("buy_url"):
                        cur["buy_url"] = item["buy_url"]
                # Agar qo'nish vaqti yoki davomiyligi yo'q bo'lsa to'ldiramiz
                if not cur.get("arr_time") and item.get("arr_time"):
                    cur["arr_time"] = item["arr_time"]
                if not cur.get("duration") and item.get("duration"):
                    cur["duration"] = item["duration"]

        flights = sorted(merged.values(), key=lambda x: x.get("dep_time") or "99:99")
        if len(_flight_details_cache) > 200:
            _flight_details_cache.clear()
        _flight_details_cache[cache_key] = (time.time(), flights)
        return web.json_response({"flights": flights})
    except Exception as e:
        logging.exception(f"handle_flight_details_api xato: {e}")
        return web.json_response({"flights": []})

async def handle_flight_alert_api(request):
    """Aviabilet narxi tushganda xabar berish kuzatuvini saqlash"""
    try:
        b = await request.json()
        uid = int(b.get("user_id") or 0)
        f_iata = str(b.get("from", "")).upper().strip()
        t_iata = str(b.get("to", "")).upper().strip()
        dep = str(b.get("date", "")).strip()
        price = int(b.get("price") or 0)
        if not uid or f_iata not in DOMESTIC_AIRPORTS or t_iata not in DOMESTIC_AIRPORTS or not dep:
            return web.json_response({"ok": False, "error": "Ma'lumotlar to'liq emas"})
        existing = await db(
            "SELECT id FROM flight_alerts WHERE user_id=? AND from_iata=? AND to_iata=? AND depart_date=? AND is_active=1",
            (uid, f_iata, t_iata, dep),
            fetch=True,
        )
        if existing:
            return web.json_response({"ok": True, "already": True})
        await db(
            "INSERT INTO flight_alerts (user_id, from_iata, to_iata, depart_date, target_price) VALUES (?,?,?,?,?)",
            (uid, f_iata, t_iata, dep, price),
        )
        return web.json_response({"ok": True})
    except Exception as e:
        logging.exception(f"handle_flight_alert_api xato: {e}")
        return web.json_response({"ok": False, "error": str(e)})

async def start_webserver():
    app = web.Application()
    app.router.add_get("/", handle_webapp)
    app.router.add_post("/api/trains", handle_trains_api)
    app.router.add_post("/api/flights", handle_flights_api)
    app.router.add_post("/api/flight_details", handle_flight_details_api)
    app.router.add_post("/api/flight_alerts", handle_flight_alert_api)
    app.router.add_get("/api/subs", handle_get_subs)
    app.router.add_post("/api/subs", handle_add_sub)
    app.router.add_post("/api/subs/delete", handle_del_sub)
    app.router.add_post("/api/subs/update", handle_update_sub)
    app.router.add_post("/api/create_invoice", handle_create_invoice)
    app.router.add_post("/api/support", handle_support_api)
    app.router.add_get("/api/support/messages", handle_get_chat_api)
    app.router.add_post("/api/book", handle_book_api)
    app.router.add_get("/api/profile", handle_profile_api)
    app.router.add_post("/api/profile", handle_profile_api)
    app.router.add_get("/api/logout", handle_logout_api)
    app.router.add_post("/api/autobook", handle_autobook_api)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    logging.info(f"Web server {PORT} portda ishga tushdi")

async def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S"
    )
    await init_db()
    await start_webserver()
    _load_rate_state()
    asyncio.create_task(cookie_refresher())
    asyncio.create_task(checker())
    await send_error_to_admin("🚀 *Bot ishga tushdi!*")
    try:
        await dp.start_polling(bot)
    finally:
        if _http_session and not _http_session.closed:
            await _http_session.close()

if __name__ == "__main__":
    asyncio.run(main())
