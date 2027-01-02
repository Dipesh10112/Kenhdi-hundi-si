"""
modules/appx_master.py - Complete AppX / ClassX Master Module (Login + Extractor + Batch Setup)
========================================================================================
TABLE OF CONTENTS (use Ctrl+F / Go to Symbol to jump quickly):
  SECTION 1 : Constants, AES Crypto & App-Order Sorting Helpers
  SECTION 2 : HTTP Client, Password/OTP Login, JWT & Group Access Helpers
  SECTION 3 : URL Decryption, Video/PDF Stream Resolvers & Cookie Helpers
  SECTION 4 : Thumbnail & Subject/Folder List Extractors
  SECTION 5 : Lecture/PDF Pairing, Content Streamer & Folder/Topic Crawlers
  SECTION 6 : New Batch Add Flow (collect_data & add_batch)
========================================================================================
"""
import asyncio
import base64
import contextvars
import html
import json
import math
import os
import re
import time
from base64 import b64decode
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urlparse

import aiohttp
import jwt
import pytz
import requests
from bs4 import BeautifulSoup
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from pyrogram import StopPropagation
from pyrogram.enums import ChatMemberStatus, ChatType
from pyrogram.handlers import CallbackQueryHandler

from config import Config
from constant import msg
from constant.buttom import KB, KM, edit_ui_message, send_ui_message
from listener import ListenerCancelled, register_waiter, unregister_waiter
from logger import LOGGER
from master import helper
from master.database import db_instance, canonical_url_key
from master.server import HttpxClient
from modules.captions import (
    _build_item_title_key,
    edit_progress_card,
    get_resolution_selector_keyboard,
    send_progress_card,
)
from modules.scheduler import is_schedule_off, parse_schedule_time, schedule_or_reschedule_batch


# ==========================================================================
# SECTION 1: CONSTANTS, AES CRYPTO & APP-ORDER SORTING HELPERS
# ==========================================================================
AES_KEY = b'638udh3829162018'
AES_IV = b'fedcba9876543210'

REQUEST_SEMAPHORE = asyncio.Semaphore(1)
INTERACTIVE_SEMAPHORE = asyncio.Semaphore(2)
_SHARED_APPX_SESSIONS: dict[int, aiohttp.ClientSession] = {}
_INTERACTIVE_FETCH: contextvars.ContextVar[bool] = contextvars.ContextVar("_INTERACTIVE_FETCH", default=False)
_HOST_PACE_LOCKS: dict[str, asyncio.Lock] = {}
_HOST_LAST_REQ: dict[str, float] = {}
_WORKING_FOLDER_EP_CACHE: dict[tuple[str, str], tuple[str, int]] = {}
_WORKING_CLASS_SUFFIX_CACHE: dict[tuple[str, str], str] = {}
_WORKING_SUBTOPIC_EP_CACHE: dict[tuple[str, str], int] = {}
_WORKING_VID_FWC_CACHE: dict[tuple[str, str], int] = {}
def _env_float_clamped(name: str, default: float, lo: float, hi: float) -> float:
    try:
        val = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return min(max(val, lo), hi)


RATE_LIMIT_DEFAULT_COOLDOWN = _env_float_clamped("RATE_LIMIT_DEFAULT_COOLDOWN", 3600.0, 60.0, 86400.0)
RATE_LIMIT_MAX_COOLDOWN = 86400.0
# Per-AppX-host 429 cooldowns: blocking one API host must not freeze other apps/hosts.
_HOST_RATE_LIMIT_UNTIL: dict[str, float] = {}
_HOST_RATE_LIMIT_SOURCE: dict[str, str] = {}


async def load_rate_limit_state():
    """Restore active per-host 429 cooldowns from MongoDB after restart/deploy."""
    try:
        saved = await db_instance.get_rate_limit_state()
    except Exception as e:
        LOGGER.warning(f"[RateLimit] Could not load persisted cooldowns: {e}")
        return 0
    now = time.time()
    loaded = 0
    for host, until in saved.items():
        if until > now and until > _HOST_RATE_LIMIT_UNTIL.get(host, 0.0):
            _HOST_RATE_LIMIT_UNTIL[host] = until
            loaded += 1
    if loaded:
        LOGGER.info(f"[RateLimit] Restored {loaded} active host cooldown(s) from MongoDB")
    return loaded


def _schedule_persist_rate_limits():
    """Best-effort async write of active per-host cooldowns so restarts keep them."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    snapshot = dict(_HOST_RATE_LIMIT_UNTIL)

    async def _write():
        try:
            await db_instance.save_rate_limit_state(snapshot)
        except Exception as e:
            LOGGER.warning(f"[RateLimit] Could not persist cooldowns: {e}")

    loop.create_task(_write())


def _rate_limit_host(url_or_host: str) -> str:
    """Extract a lowercase hostname from a URL or bare host string."""
    s = str(url_or_host or "").strip()
    if not s:
        return ""
    if "://" in s:
        try:
            return (urlparse(s).hostname or "").lower()
        except Exception:
            return ""
    return s.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0].strip().lower()


def _format_retry_after(raw_val: str) -> str:
    s = str(raw_val or "").strip()
    if s.isdigit():
        secs = int(s)
        if secs >= 60:
            mins = round(secs / 60.0, 1)
            return f"Retry-After: {secs}s (~{mins:g}m)"
        return f"Retry-After: {secs}s"
    return f"Retry-After: {s}" if s else "no Retry-After header"


async def _wait_host_slot(url: str, min_gap: float):
    """Serialize & space outbound API calls per hostname to avoid burst 429s."""
    host = (urlparse(str(url or "")).hostname or "").lower()
    if not host or min_gap <= 0:
        return
    lock = _HOST_PACE_LOCKS.get(host)
    if lock is None:
        lock = asyncio.Lock()
        _HOST_PACE_LOCKS[host] = lock
    async with lock:
        last_ts = _HOST_LAST_REQ.get(host, 0.0)
        wait_s = min_gap - (time.monotonic() - last_ts)
        if wait_s > 0:
            await asyncio.sleep(wait_s)
        _HOST_LAST_REQ[host] = time.monotonic()


async def _get_shared_appx_session() -> aiohttp.ClientSession:
    """Reuse a keep-alive aiohttp ClientSession per event loop to avoid fresh TLS handshakes."""
    loop_id = id(asyncio.get_running_loop())
    sess = _SHARED_APPX_SESSIONS.get(loop_id)
    if sess is None or sess.closed:
        connector = aiohttp.TCPConnector(limit=24, ttl_dns_cache=300, enable_cleanup_closed=True)
        sess = aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=30, connect=8))
        _SHARED_APPX_SESSIONS[loop_id] = sess
    return sess
_SUPPRESS_404_LOG: contextvars.ContextVar[bool] = contextvars.ContextVar("_SUPPRESS_404_LOG", default=False)
_LAST_FETCH_STATUS: contextvars.ContextVar[int] = contextvars.ContextVar("_LAST_FETCH_STATUS", default=0)

GENERIC_CONTAINER_NAMES = {
    "lectures",
    "lecture",
    "class pdf",
    "class pdfs",
    "pdf",
    "pdfs",
    "notes",
    "class notes",
    "digital notes",
    "videos",
    "video",
    "content",
    "all",
    "home",
    "root",
    "study material",
    "general",
    "mathematics",
    "maths",
    "arithmetic",
    "advance",
    "gk",
    "gs",
    "english",
    "reasoning",
}


class RateLimitError(Exception):
    """Raised immediately when server returns HTTP 429 or the target host cooldown is active."""
    pass


def _parse_retry_after_seconds(raw_val: str, default: float = RATE_LIMIT_DEFAULT_COOLDOWN) -> float:
    """Parse numeric or HTTP-date Retry-After into seconds (falls back to 1 hour)."""
    s = str(raw_val or "").strip()
    if not s:
        return default
    try:
        secs = float(s)
        if secs > 0:
            return min(max(1.0, secs), RATE_LIMIT_MAX_COOLDOWN)
    except (TypeError, ValueError):
        pass
    try:
        dt = parsedate_to_datetime(s)
        if dt is None:
            return default
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        secs = dt.timestamp() - time.time()
        if secs > 0:
            return min(max(1.0, secs), RATE_LIMIT_MAX_COOLDOWN)
        return 1.0
    except Exception:
        return default


def _format_wait_seconds(seconds: float) -> str:
    secs = max(0, int(math.ceil(float(seconds or 0))))
    if secs >= 3600:
        hours, rem = divmod(secs, 3600)
        mins = rem // 60
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    if secs >= 60:
        mins, rem = divmod(secs, 60)
        return f"{mins}m {rem}s" if rem else f"{mins}m"
    return f"{secs}s"


def rate_limit_remaining(url_or_host: str | None = None) -> float:
    """Seconds left in the 429 cooldown for a specific host, or the longest active host cooldown."""
    now = time.time()
    if url_or_host:
        host = _rate_limit_host(url_or_host)
        rem = 0.0
        for key in [k for k in (host, "*") if k]:
            until = _HOST_RATE_LIMIT_UNTIL.get(key, 0.0)
            if until > now:
                rem = max(rem, until - now)
            elif until:
                _HOST_RATE_LIMIT_UNTIL.pop(key, None)
                _HOST_RATE_LIMIT_SOURCE.pop(key, None)
        return rem
    rem = 0.0
    for key, until in list(_HOST_RATE_LIMIT_UNTIL.items()):
        if until <= now:
            _HOST_RATE_LIMIT_UNTIL.pop(key, None)
            _HOST_RATE_LIMIT_SOURCE.pop(key, None)
        else:
            rem = max(rem, until - now)
    return rem


def rate_limit_wait_label(seconds: float | None = None, url_or_host: str | None = None) -> str:
    return _format_wait_seconds(rate_limit_remaining(url_or_host) if seconds is None else seconds)


def rate_limit_cooldown_text(title: str = "⏳ RATE LIMIT COOLDOWN ACTIVE", url_or_host: str | None = None) -> str:
    wait = rate_limit_wait_label(url_or_host=url_or_host)
    return (
        f"<blockquote><b>{html.escape(str(title))}</b></blockquote>\n\n"
        f"<blockquote>⏳ <b>Retry in:</b> <code>{html.escape(wait)}</code>\n"
        f"🛑 <i>AppX server ne temporary 429 rate limit lagaya hai. "
        f"Cooldown khatam hone tak us API host par koi naya request nahi jayega.</i></blockquote>"
    )


def _activate_rate_limit(retry_after_raw: str = "", source: str = "") -> float:
    """Set/extend the 429 cooldown for the source API host only (other hosts stay usable)."""
    host = _rate_limit_host(source) or "*"
    secs = _parse_retry_after_seconds(retry_after_raw)
    until = time.time() + secs
    if until > _HOST_RATE_LIMIT_UNTIL.get(host, 0.0):
        _HOST_RATE_LIMIT_UNTIL[host] = until
        _HOST_RATE_LIMIT_SOURCE[host] = str(source or "")[:180]
        _schedule_persist_rate_limits()
    remaining = rate_limit_remaining(source) if host != "*" else rate_limit_remaining()
    LOGGER.error(
        f"[RateLimit] Host cooldown {host} active for {_format_wait_seconds(remaining)} "
        f"(source={str(source or 'unknown')[:100]})"
    )
    return remaining


def _raise_if_rate_limited(url_or_host: str = ""):
    """Fail fast locally while the target host's 429 cooldown is active (no outbound request)."""
    rem = rate_limit_remaining(url_or_host or None)
    if rem > 0:
        host = _rate_limit_host(url_or_host)
        where = f" for {host}" if host else ""
        raise RateLimitError(
            f"Rate-limit cooldown active{where} — retry in {rate_limit_wait_label(rem)}."
        )


def decrypt(enc):
    """Decrypts AES-encrypted strings from Appx API."""
    try:
        if not enc or not isinstance(enc, str):
            return ""
        enc_bytes = b64decode(enc.split(':')[0])
        if len(enc_bytes) == 0:
            return ""
        cipher = AES.new(AES_KEY, AES.MODE_CBC, AES_IV)
        plaintext = unpad(cipher.decrypt(enc_bytes), AES.block_size)
        return plaintext.decode('utf-8')
    except Exception:
        return ""


def decode_base64(encoded_str):
    try:
        decoded_bytes = base64.b64decode(encoded_str)
        return decoded_bytes.decode('utf-8')
    except Exception as e:
        return str(e)


def _extract_lecture_number(title: str) -> int:
    """Extract primary lecture/class sequence number (e.g., 'Lecture 3 Part-1' -> 3, '01.' -> 1)."""
    if not title:
        return 999999
    clean = " ".join(str(title).split())
    m_primary = re.search(
        r"\b(?:lecture|lec|class|day|session|ep|episode|video|chapter|ch)\s*[\-\:\#]?\s*0*(\d{1,3})\b",
        clean,
        re.I,
    )
    if m_primary:
        return int(m_primary.group(1))
    m_lead = re.match(r"^0*(\d{1,3})(?:\s*[\.\-\)\:\|]|\s+(?=[A-Za-z]))", clean)
    if m_lead:
        return int(m_lead.group(1))
    m_hash = re.search(r"#0*(\d{1,3})\b", clean)
    if m_hash:
        return int(m_hash.group(1))
    m_secondary = re.search(
        r"\b(?:part|set|test|vocab|sheet|notes|pdf)\s*[\-\:\#]?\s*0*(\d{1,3})\b",
        clean,
        re.I,
    )
    if m_secondary:
        return int(m_secondary.group(1))
    return 999999


def _extract_part_number(title: str) -> int:
    """Extract sub-part number (e.g., 'Lecture 3 Part-1' -> 1, 'Part 2' -> 2, else 0)."""
    if not title:
        return 0
    clean = " ".join(str(title).split())
    m_part = re.search(r"\bpart\s*[\-\:\#]?\s*0*(\d{1,3})\b", clean, re.I)
    if m_part:
        return int(m_part.group(1))
    return 0


def _extract_sort_key(item: dict) -> tuple:
    """Build exact app-like chronological sort key using Lecture + Part -> Timestamp -> Numeric ID."""
    if not isinstance(item, dict):
        return (2, 999999, 0, 0)

    title = str(item.get("Title") or item.get("title") or item.get("topic_name") or item.get("name") or "")
    lec_num = _extract_lecture_number(title)
    part_num = _extract_part_number(title)

    ts = item.get("strtotime")
    ts_val = int(str(ts).strip()) if (ts is not None and str(ts).strip().isdigit()) else 0

    id_val = 0
    for id_key in ("topicid", "conceptid", "subtopicid", "folder_id", "video_id", "id", "_id"):
        raw_id = item.get(id_key)
        if raw_id is not None and str(raw_id).strip().isdigit():
            val = int(str(raw_id).strip())
            if val > 0:
                id_val = val
                break

    if lec_num < 999999:
        return (0, lec_num, part_num, ts_val or id_val)
    if ts_val > 0:
        return (1, ts_val, id_val, 0)
    if id_val > 0:
        return (1, id_val, 0, 0)
    return (2, 999999, 0, 0)


def _parse_sorting_param(item: dict) -> float | None:
    if not isinstance(item, dict):
        return None
    for k in (
        "sortingparam",
        "sorting_param",
        "sort_order",
        "display_order",
        "order",
        "priority",
        "position",
        "sequence",
        "serial_no",
    ):
        raw = item.get(k)
        if raw is None:
            continue
        s = str(raw).strip()
        if not s:
            continue
        try:
            return float(s)
        except ValueError:
            continue
    return None


def _sort_bottom_to_top(records: list) -> list:
    """Orders AppX API lists into exact app sequence (explicit sortingparam -> Lecture -> Timestamp -> ID)."""
    if not isinstance(records, list) or len(records) <= 1:
        return records or []

    sort_params = [_parse_sorting_param(x) for x in records]
    distinct_params = {sp for sp in sort_params if sp is not None}
    if len(distinct_params) > 1:
        return sorted(
            records,
            key=lambda x: (
                0 if _parse_sorting_param(x) is not None else 1,
                _parse_sorting_param(x) if _parse_sorting_param(x) is not None else 999999.0,
                _extract_sort_key(x),
            ),
        )

    keyed = [_extract_sort_key(x) for x in records]
    has_order = any(k[0] in (0, 1) for k in keyed)
    if has_order:
        return sorted(records, key=_extract_sort_key)

    return list(reversed(records))


async def fetch(session, url, headers):
    """Async fetch helper: stops immediately on 429 + activates per-host cooldown; retries once on transient errors."""
    _LAST_FETCH_STATUS.set(0)
    _raise_if_rate_limited(url)
    for attempt in range(2):
        is_fast = _INTERACTIVE_FETCH.get()
        sem = INTERACTIVE_SEMAPHORE if is_fast else REQUEST_SEMAPHORE
        url_low = str(url or "").lower()
        if is_fast:
            min_gap = 0.65
        elif "fetchvideodetailsbyid" in url_low:
            min_gap = 1.8
        else:
            min_gap = 0.9
        async with sem:
            await _wait_host_slot(url, min_gap)
            _raise_if_rate_limited(url)
            try:
                async with session.get(url, headers=headers) as response:
                    _LAST_FETCH_STATUS.set(response.status)
                    content = await response.text()
                    if response.status == 429:
                        retry_raw = response.headers.get("Retry-After", "")
                        wait_note = _format_retry_after(retry_raw)
                        cooldown_s = _activate_rate_limit(retry_raw, source=url)
                        LOGGER.error(
                            f"Rate limited (429) on {url} ({wait_note}). "
                            f"Global cooldown {_format_wait_seconds(cooldown_s)}."
                        )
                        raise RateLimitError(
                            f"Server returned 429 Too Many Requests ({wait_note}). "
                            f"Cooldown active for {_format_wait_seconds(cooldown_s)}."
                        )
                    if response.status >= 500 and attempt == 0:
                        LOGGER.warning(f"Server {response.status} on {url}, retrying once...")
                    elif response.status != 200:
                        if not (response.status in (400, 404) and _SUPPRESS_404_LOG.get()):
                            LOGGER.error(f"Error fetching {url}: {response.status} | Response: {content[:200]}")
                        return {}
                    else:
                        try:
                            return json.loads(content.lstrip("\ufeff \t\r\n"))
                        except json.JSONDecodeError:
                            try:
                                soup = BeautifulSoup(content, 'html.parser')
                                return json.loads(str(soup))
                            except Exception:
                                match = re.search(r'\{"status":', content, re.DOTALL)
                                if match:
                                    json_str = content[match.start():]
                                    depth = 0
                                    for idx_c, ch in enumerate(json_str):
                                        if ch == '{':
                                            depth += 1
                                        elif ch == '}':
                                            depth -= 1
                                        if depth == 0:
                                            try:
                                                return json.loads(json_str[: idx_c + 1])
                                            except Exception:
                                                break
                                if not (_SUPPRESS_404_LOG.get() and content.lstrip().startswith("<")):
                                    LOGGER.error(f"JSON Decode Error for {url}. Content: {content[:300]}")
                                return {}
                        except Exception:
                            return {}
            except RateLimitError:
                raise
            except Exception as e:
                if attempt == 0:
                    LOGGER.warning(f"Transient fetch error on {url}, retrying once: {e}")
                else:
                    LOGGER.error(f"Fetch error {url}: {e}")
                    return {}
        await asyncio.sleep(1.5)
    return {}

# ==========================================================================
# SECTION 2: HTTP CLIENT, PASSWORD/OTP LOGIN, JWT & GROUP ACCESS HELPERS
# ==========================================================================
IST = pytz.timezone("Asia/Kolkata")
scraper = HttpxClient(verify_ssl=False)

headers = {
    "User-Agent": "okhttp/4.9.1",
    "Accept-Encoding": "gzip",
    "client-service": "Appx",
    "auth-key": "appxapi",
    "source": "website",
    "user-id": "",
    "authorization": "",
    "user_app_category": "",
    "language": "en",
    "device_type": "ANDROID",
}


async def _safe_delete(message_obj):
    """Safely delete a Telegram message without raising exceptions."""
    if not message_obj:
        return
    try:
        await message_obj.delete()
    except Exception:
        pass


def _normalize_api(api: str) -> str:
    """Ensure API base URL has https:// for AppX domains, clean scheme casing, and no trailing slash."""
    api = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", "", str(api or "")).strip().rstrip("/")
    if not api:
        return ""
    low = api.lower()
    if low.startswith("http://"):
        rest = api[7:]
        host_port = rest.split("/", 1)[0].split("?", 1)[0]
        host = host_port.split(":", 1)[0].lower()
        if any(host == d or host.endswith(f".{d}") for d in ("classx.co.in", "appx.co.in", "teachx.in", "akamai.net.in")):
            rest = re.sub(r":80(?=/|\?|$)", "", rest, count=1)
            return f"https://{rest}"
        return f"http://{rest}"
    if low.startswith("https://"):
        return f"https://{api[8:]}"
    return f"https://{api}"


def _extract_batch_name(item: dict) -> str:
    """Safely extract batch name across all AppX/ClassX API key variations."""
    return (
        item.get("course_name")
        or item.get("name")
        or item.get("batchName")
        or item.get("title")
        or item.get("Title")
        or "Unknown"
    )


def _extract_batch_price(item: dict):
    """Safely extract batch price across all AppX/ClassX API key variations."""
    for key in ("price", "course_price", "offer_price", "amount", "mrp"):
        val = item.get(key)
        if val is not None and str(val).strip() != "":
            return val
    return "N/A"


def _extract_batch_id(item: dict):
    """Safely extract batch/course ID across all AppX/ClassX API key variations."""
    return item.get("id") or item.get("_id") or item.get("course_id") or ""


_LOGIN_CANCEL_KB = KM([[KB("❌ Cancel", callback_data="login_cancel", style="danger")]])


def _with_cancel_row(markup: KM) -> KM:
    rows = list(getattr(markup, "inline_keyboard", []) or [])
    rows.append([KB("❌ Cancel", callback_data="login_cancel", style="danger")])
    return KM(rows)


async def _edit_login_prompt(bot, editable, text: str, reply_markup=None, disable_web_page_preview: bool | None = None):
    kb = reply_markup if reply_markup is not None else _LOGIN_CANCEL_KB
    updated = await edit_ui_message(
        bot,
        editable,
        text,
        reply_markup=kb,
        disable_web_page_preview=disable_web_page_preview,
    )
    return updated or editable


async def _wait_for_button_click(
    bot,
    chat_id: int,
    msg_id: int,
    allowed_prefixes: tuple[str, ...],
    timeout: int = 180,
) -> str | None:
    """Wait for a specific inline button callback on a prompt message and acknowledge it."""
    future = asyncio.get_running_loop().create_future()

    async def _cb_handler(client, query):
        if not query.from_user or not query.message:
            return
        if query.message.chat.id != chat_id or query.message.id != msg_id:
            return
        data = str(query.data or "")
        if any(data.startswith(p) for p in allowed_prefixes):
            try:
                await query.answer()
            except Exception:
                pass
            if not future.done():
                future.set_result(data)
            if data == "login_cancel":
                raise StopPropagation

    handler = bot.add_handler(CallbackQueryHandler(_cb_handler), group=-99)
    register_waiter(chat_id, future)
    try:
        return await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError:
        return None
    finally:
        unregister_waiter(chat_id, future)
        try:
            bot.remove_handler(*handler)
        except Exception:
            pass


async def check_server():
    """Check if the server is reachable."""
    try:
        response = await scraper.get("https://www.google.com")
        return response.status_code == 200
    except Exception as e:
        LOGGER.error(f"Server check error: {e}")
        return False


def get_user_id(token):
    """Extract user ID from JWT token across AppX/ClassX claim variations."""
    try:
        decoded = jwt.decode(token, options={"verify_signature": False})
        if not isinstance(decoded, dict):
            return None
        for k in ("id", "user_id", "userId", "userID", "uid", "sub"):
            val = decoded.get(k)
            if val not in (None, ""):
                return val
        nested = decoded.get("data")
        if isinstance(nested, dict):
            for k in ("id", "user_id", "userId", "userID", "uid", "sub"):
                val = nested.get(k)
                if val not in (None, ""):
                    return val
        return ""
    except Exception as e:
        LOGGER.error(f"Token decode error: {e}")
        return None


def _extract_courses_list(payload) -> list[dict]:
    """Extract enrolled course/batch dicts across AppX/ClassX API response shapes."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in ("courses", "mycourse", "my_courses", "batches", "data", "list", "items"):
            sub = data.get(k)
            if isinstance(sub, list):
                return [x for x in sub if isinstance(x, dict)]
    for k in ("courses", "mycourse", "my_courses", "batches", "items"):
        sub = payload.get(k)
        if isinstance(sub, list):
            return [x for x in sub if isinstance(x, dict)]
    return []


async def _fetch_enrolled_batches(api: str, userid: str, clean_token: str) -> list[dict]:
    """Fetch enrolled batches across AppX/ClassX endpoints and auth/source header variants."""
    uid = str(userid or "").strip()
    tok = str(clean_token or "").replace("Bearer ", "").strip()
    base_hdr = {
        "User-Agent": "okhttp/4.9.1",
        "Accept-Encoding": "gzip",
        "client-service": "Appx",
        "auth-key": "appxapi",
        "user-id": uid,
        "language": "en",
    }
    header_profiles = [
        ("website", {**base_hdr, "source": "website", "authorization": tok}),
        ("android", {**base_hdr, "source": "android", "device_type": "ANDROID", "authorization": tok}),
        ("website-bearer", {**base_hdr, "source": "website", "authorization": f"Bearer {tok}" if tok else ""}),
    ]
    endpoints = [
        f"{api}/get/mycoursev2?userid={uid}",
        f"{api}/get/mycoursev2?userid={uid}&start=-1",
        f"{api}/get/mycourse?userid={uid}",
        f"{api}/get/mycourse?userid={uid}&start=-1",
        f"{api}/get/mycourseweb?userid={uid}",
    ]

    last_diag = ""
    for ep in endpoints:
        for prof_name, hdr in header_profiles:
            try:
                res = await asyncio.to_thread(
                    requests.get,
                    ep,
                    headers=hdr,
                    timeout=15,
                    verify=False,
                )
                status = res.status_code
                body_preview = (res.text or "")[:180].replace("\n", " ")
                last_diag = f"ep={ep} profile={prof_name} status={status} body={body_preview!r}"
                if status == 200:
                    try:
                        parsed = res.json()
                    except Exception:
                        parsed = None
                    items = _extract_courses_list(parsed)
                    if items:
                        LOGGER.info(f"[BatchFetch OK] api={api} userid={uid} profile={prof_name} count={len(items)} ep={ep}")
                        return items
                elif status in (404, 405):
                    # Endpoint itself missing on this AppX instance — move straight to next endpoint
                    break
            except Exception as e:
                last_diag = f"ep={ep} profile={prof_name} err={e}"
                LOGGER.warning(f"[BatchFetch Error] {last_diag}")

    LOGGER.warning(f"[BatchFetch Empty] api={api} userid={uid} last={last_diag}")
    return []


async def password_login(email, password, api):
    """Login using email/phone and password."""
    try:
        api = _normalize_api(api)
        payload = {"email": email, "password": password}
        hdr = {
            "User-Agent": "okhttp/4.9.1",
            "Accept-Encoding": "gzip",
            "client-service": "Appx",
            "auth-key": "appxapi",
            "source": "website",
            "language": "en",
            "Content-Type": "application/x-www-form-urlencoded",
        }

        login = await scraper.post(f"{api}/post/userLogin", data=payload, headers=hdr)

        try:
            login_data = login.json()
        except Exception:
            LOGGER.info(f"LOGIN DEBUG status={login.status_code} json=invalid")
            return {
                "success": False,
                "message": f"Invalid server response ({login.status_code})",
            }

        has_tok = False
        if isinstance(login_data, dict):
            d_obj = login_data.get("data") if isinstance(login_data.get("data"), dict) else {}
            has_tok = bool(login_data.get("token") or d_obj.get("token"))
        LOGGER.info(f"LOGIN DEBUG status={login.status_code} has_token={has_tok}")

        if isinstance(login_data, dict):
            data_obj = (
                login_data.get("data")
                if isinstance(login_data.get("data"), dict)
                else {}
            )
            token = login_data.get("token") or data_obj.get("token", "")
            resp_uid = (
                login_data.get("userid")
                or login_data.get("user_id")
                or data_obj.get("userid")
                or data_obj.get("user_id")
                or data_obj.get("id")
                or ""
            )
            if token:
                return {
                    "success": True,
                    "token": token,
                    "userid": str(resp_uid or ""),
                    "message": "Login Successful",
                }
            return {
                "success": False,
                "message": login_data.get("message", "Invalid credentials"),
            }

        return {"success": False, "message": "Unexpected API response"}
    except Exception as e:
        LOGGER.error(f"Password login error: {e}")
        return {"success": False, "message": str(e)}


async def otp_login(phNum, api, editable, bot, m):
    """Login using OTP verification with multi-endpoint & parameter fallback."""
    try:
        api = _normalize_api(api)
        clean_phone = (
            re.sub(r"^\+?91", "", phNum.strip())
            if len(phNum.strip()) > 10
            else phNum.strip()
        )

        hdr = {
            "User-Agent": "okhttp/4.9.1",
            "Accept-Encoding": "gzip",
            "client-service": "Appx",
            "auth-key": "appxapi",
            "source": "website",
            "language": "en",
            "Content-Type": "application/x-www-form-urlencoded",
        }

        r1 = await scraper.get(
            f"{api}/get/sendotp", params={"phone": clean_phone}, headers=hdr
        )
        try:
            r1_data = r1.json()
        except Exception:
            r1_data = {}

        if r1.status_code != 200 or r1_data.get("status") in (400, 404):
            r1 = await scraper.get(
                f"{api}/get/sendotp", params={"mobilenumber": clean_phone}, headers=hdr
            )
            try:
                r1_data = r1.json()
            except Exception:
                r1_data = {}

        if r1.status_code != 200 or r1_data.get("status") in (400, 404):
            r1 = await scraper.post(
                f"{api}/post/sendOtp",
                data={"phone": clean_phone, "mobilenumber": clean_phone},
                headers=hdr,
            )
            try:
                r1_data = r1.json()
            except Exception:
                r1_data = {}

        LOGGER.info(f"SEND OTP status={r1.status_code} body={r1.text[:200]!r}")

        if r1.status_code != 200 or (
            isinstance(r1_data, dict) and r1_data.get("status") == 400
        ):
            err_msg = r1_data.get("message", "Failed to send OTP. Check phone number.")
            return {"success": False, "message": err_msg}

        otp_userid = str(r1_data.get("data", "")) if isinstance(r1_data, dict) else ""

        await _edit_login_prompt(bot, editable, msg.OTP_SENT)

        input2 = await bot.listen(chat_id=m.chat.id, timeout=120)
        otp = input2.text.strip() if (input2 and input2.text) else ""
        await _safe_delete(input2)
        if otp.lower() in {"/cancel", "cancel"}:
            return {"success": False, "cancelled": True, "message": "Login cancelled by user."}
        if not otp:
            return {"success": False, "message": "No OTP text received."}

        verify_attempts = [
            ("GET", f"{api}/get/otpverify", {"mobilenumber": clean_phone, "otp": otp}),
            (
                "GET",
                f"{api}/get/otpverify",
                {
                    "phone": clean_phone,
                    "mobilenumber": clean_phone,
                    "userid": otp_userid,
                    "otp": otp,
                },
            ),
            (
                "POST",
                f"{api}/post/verifyOtp",
                {
                    "phone": clean_phone,
                    "mobilenumber": clean_phone,
                    "userid": otp_userid,
                    "otp": otp,
                },
            ),
            (
                "POST",
                f"{api}/post/otpverify",
                {"phone": clean_phone, "mobilenumber": clean_phone, "otp": otp},
            ),
        ]

        login_data = {}
        for method, url, payload in verify_attempts:
            if method == "GET":
                r2 = await scraper.get(url, params=payload, headers=hdr)
            else:
                r2 = await scraper.post(url, data=payload, headers=hdr)

            try:
                res_json = r2.json()
            except Exception:
                LOGGER.info(f"VERIFY OTP ({method} {url}) status={r2.status_code} json=invalid")
                continue

            has_tok = False
            if isinstance(res_json, dict):
                d_obj = res_json.get("data") if isinstance(res_json.get("data"), dict) else {}
                has_tok = bool(res_json.get("token") or d_obj.get("token"))
            LOGGER.info(f"VERIFY OTP ({method} {url}) status={r2.status_code} has_token={has_tok}")

            if isinstance(res_json, dict):
                login_data = res_json
                data_obj = (
                    res_json.get("data")
                    if isinstance(res_json.get("data"), dict)
                    else {}
                )
                token = res_json.get("token") or data_obj.get("token", "")
                if token:
                    otp_resp_uid = (
                        data_obj.get("userid")
                        or data_obj.get("user_id")
                        or data_obj.get("id")
                        or res_json.get("userid")
                        or res_json.get("user_id")
                        or otp_userid
                        or ""
                    )
                    return {"success": True, "token": token, "userid": str(otp_resp_uid)}

        err_msg = (
            login_data.get("message", "OTP Verification Failed")
            if isinstance(login_data, dict)
            else "OTP Verification Failed"
        )
        return {"success": False, "message": err_msg}

    except ListenerCancelled:
        return {"success": False, "cancelled": True, "message": "Login cancelled by user."}
    except asyncio.TimeoutError:
        return {"success": False, "message": "OTP timeout (120s). Please try again."}
    except Exception as e:
        LOGGER.error(f"OTP login error: {e}")
        return {"success": False, "message": str(e)}


async def timezone(zone):
    """Get timezone object."""
    try:
        return pytz.timezone(zone)
    except Exception:
        return IST


async def set_chat(bot, GROUP_ID, editable1):
    """Verify bot has admin access to a group, supergroup, or channel."""
    try:
        chat = await bot.get_chat(int(GROUP_ID))
        if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL):
            await editable1.edit_text(
                "<blockquote><b>❌ INVALID CHAT ID</b></blockquote>\n\n"
                "Please provide a valid <b>Group</b>, <b>Supergroup</b>, or <b>Channel ID</b>."
            )
            return False

        bot_member = await bot.get_chat_member(int(GROUP_ID), (await bot.get_me()).id)
        is_admin = bool(getattr(bot_member, "privileges", None)) or (
            getattr(bot_member, "status", None) in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        )
        if is_admin:
            return True

        await editable1.edit_text(
            "<blockquote><b>❌ ADMIN PERMISSION REQUIRED</b></blockquote>\n\n"
            "Make sure this bot is an <b>Admin</b> in the target Group or Channel."
        )
        return False
    except Exception as e:
        await editable1.edit_text(f"<blockquote><b>❌ CHAT ACCESS ERROR</b></blockquote>\n\n<code>{html.escape(str(e))}</code>")
        return False

# ==========================================================================
# SECTION 3: URL DECRYPTION, VIDEO/PDF STREAM RESOLVERS & COOKIE HELPERS
# ==========================================================================
def _try_decrypt_url(val: str) -> str:
    """Decrypt if encrypted, or return directly if already an http(s) URL."""
    if not val or not isinstance(val, str):
        return ""
    val = val.strip()
    if val.lower() in ("0", "none", "null", "false", "undefined", ""):
        return ""
    if val.startswith("//"):
        return f"https:{val}"
    if val.startswith("http"):
        return val
    dec = decrypt(val)
    if dec:
        dec = dec.strip()
        if dec.startswith("//"):
            return f"https:{dec}"
        if dec.startswith("http"):
            return dec
    return ""


def _resolve_exact_pdf_name(
    item: dict,
    pdf_field: str,
    pdf_url: str,
    fallback_title: str,
    index: int,
    total_pdfs: int = 1,
    is_pdf_only: bool = False,
) -> str:
    """Extract the exact PDF title shown on the AppX/ClassX app without mangling single PDF names."""
    field_specific_keys = {
        "pdf_link": ("pdf_title", "pdf_name", "pdf1_title", "notes_title", "doc_title"),
        "pdf_link2": ("pdf2_title", "pdf_title2", "pdf_name2", "notes_title2", "work_sheet_title"),
        "file_link": ("file_title", "file_name", "doc_title", "pdf_title"),
        "pdfUrl": ("pdfTitle", "pdf_title", "title", "Title"),
        "study_material_link": ("study_material_title", "material_title", "pdf_title", "doc_title"),
        "attach_link": ("attach_title", "attachment_title", "pdf_title", "doc_title"),
        "work_sheet": ("work_sheet_title", "worksheet_title", "pdf_title"),
        "notes_link": ("notes_title", "pdf_title"),
        "class_notes": ("notes_title", "pdf_title"),
    }

    for k in field_specific_keys.get(pdf_field, ()):
        val = item.get(k)
        if isinstance(val, str) and val.strip() and val.strip().lower() not in ("null", "none", "pdf", "notes", "untitled"):
            label = " ".join(val.strip().split())
            if total_pdfs > 1 and index > 1 and f"pdf {index}" not in label.lower() and f"part {index}" not in label.lower():
                return f"{label} (PDF {index})"
            return label

    for k in ("Title", "title", "pdf_title", "pdf_name", "doc_title", "file_title", "topic_name", "name"):
        val = item.get(k)
        if isinstance(val, str) and val.strip() and val.strip().lower() not in ("null", "none", "untitled"):
            base = " ".join(val.strip().split())
            if total_pdfs == 1:
                return base if is_pdf_only else f"{base} (Notes)" if "pdf" not in base.lower() and "notes" not in base.lower() else base
            return f"{base} (PDF {index})"

    try:
        parsed_path = unquote(urlparse(pdf_url).path)
        fname = os.path.splitext(os.path.basename(parsed_path))[0].strip()
        if fname and len(fname) > 2:
            return fname if total_pdfs == 1 else f"{fname} (PDF {index})"
    except Exception:
        pass

    clean_fb = " ".join(str(fallback_title or "Notes").split())
    return clean_fb if total_pdfs == 1 else f"{clean_fb} (PDF {index})"


def _matches_resolution(item_or_url, res_digits: str) -> bool:
    """Check if an API link entry or URL matches the requested resolution (e.g. '720')."""
    if not res_digits:
        return False
    if isinstance(item_or_url, dict):
        for k in ("quality", "resolution", "label", "name", "title", "format"):
            v = str(item_or_url.get(k) or "").lower()
            if re.search(rf"(?<!\d){re.escape(res_digits)}p?(?!\d)", v):
                return True
        raw_u = str(item_or_url.get("path") or item_or_url.get("url") or item_or_url.get("link") or "").lower()
        return bool(re.search(rf"(?:/|_|-){re.escape(res_digits)}p?(?:/|_|\.|$)", raw_u))
    u = str(item_or_url or "").lower()
    return bool(re.search(rf"(?:/|_|-){re.escape(res_digits)}p?(?:/|_|\.|$)", u))


def extract_best_video_url(video_data: dict, preferred_resolution: str = "best") -> str:
    """
    Extract and decrypt all candidate video URLs in priority order:
    1. Active encrypted_links / quality_links (.m3u8 / transcoded streams, matching resolution first, Non-DRM first, then DRM)
    2. Modern HLS/stream fields (hls_url, stream_url, recording_url)
    3. Legacy static fields (download_link, video_url, file_link - e.g. uploadvideo2/*.mp4)
    Returns top 3 distinct URLs joined by '||' for automatic 404 fallback in helper.py.
    """
    if isinstance(video_data, list) and video_data:
        video_data = video_data[0]
    if not isinstance(video_data, dict):
        return ""

    for nested_key in ("video_details", "details", "video_data", "media"):
        if isinstance(video_data.get(nested_key), dict) and video_data[nested_key]:
            video_data = {**video_data, **video_data[nested_key]}

    pref_res = str(preferred_resolution or "best").lower().rstrip("p").strip()
    if not pref_res.isdigit():
        pref_res = ""

    matched_non_drm = []
    matched_drm = []
    active_non_drm = []
    active_drm = []
    legacy_links = []

    top_dec_key = ""
    for tk in ("decryption_key", "video_key", "drm_key", "xor_key", "hls_key", "key"):
        tk_val = video_data.get(tk)
        if tk_val and isinstance(tk_val, str) and tk_val.strip().lower() not in ("0", "none", "null", "false"):
            dec_tk = decrypt(tk_val.strip())
            top_dec_key = dec_tk if dec_tk else tk_val.strip()
            if len(top_dec_key) >= 8:
                break
            top_dec_key = ""

    for list_key in ("encrypted_links", "webdrm_links", "download_links", "links", "video_links", "quality_links", "formats", "drm_links", "livestream_links"):
        link_list = video_data.get(list_key)
        if isinstance(link_list, list):
            for item in link_list:
                if not isinstance(item, dict):
                    continue
                raw_key = item.get("key") or item.get("drm_key") or item.get("xor_key") or item.get("hls_key") or item.get("k") or ""
                dec_key = decrypt(raw_key) if raw_key else ""
                if not dec_key and raw_key and isinstance(raw_key, str) and len(raw_key.strip()) >= 8:
                    dec_key = raw_key.strip()
                if not dec_key and top_dec_key:
                    dec_key = top_dec_key

                raw_candidates = [
                    item.get("path")
                    or item.get("url")
                    or item.get("link")
                    or item.get("file")
                    or item.get("videoUrl")
                    or item.get("hlsUrl")
                    or item.get("mpdUrl")
                    or item.get("streamUrl")
                    or item.get("mediaUrl")
                    or item.get("downloadUrl")
                    or item.get("fileUrl")
                    or item.get("src")
                    or "",
                    item.get("backup_url1") or item.get("backupUrl1") or item.get("backup_url") or "",
                    item.get("backup_url2") or item.get("backupUrl2") or "",
                ]
                for raw_path in raw_candidates:
                    dec_path = _try_decrypt_url(raw_path)
                    if not dec_path:
                        continue
                    lower_clean = dec_path.lower().split("?")[0]
                    supports_key = lower_clean.endswith((".mp4", ".mkv", ".webm", ".m3u8"))
                    full_u = f"{dec_path}*{dec_key}" if (dec_key and supports_key) else dec_path
                    is_drm = _is_drm_stream_url(dec_path)
                    is_res_match = bool(pref_res and (_matches_resolution(item, pref_res) or _matches_resolution(dec_path, pref_res)))
                    if is_drm:
                        (matched_drm if is_res_match else active_drm).append(full_u)
                    else:
                        (matched_non_drm if is_res_match else active_non_drm).append(full_u)

    video_fields = [
        "download_url_higher_version",
        "download_url_lower_version",
        "video_player_url",
        "video_player_lower_url",
        "hls_url",
        "hlsUrl",
        "recording_hls",
        "stream_url",
        "streamUrl",
        "recording_url",
        "play_url",
        "m3u8_url",
        "download_link",
        "download_link2",
        "download_url",
        "downloadUrl",
        "mp4_url",
        "mpd_url",
        "mpdUrl",
        "videoUrl",
        "video_url",
        "video_link",
        "videoLink",
        "media_url",
        "mediaUrl",
        "file_url",
        "fileUrl",
        "source_url",
        "sourceUrl",
        "embed_url",
        "url",
        "link",
        "file_link",
        "path",
        "src",
    ]
    if str(video_data.get("material_type") or "").upper() == "VIDEO":
        video_fields.extend(["pdf_link", "pdf_link2"])

    for field in video_fields:
        raw_val = video_data.get(field, "")
        if not raw_val or not isinstance(raw_val, str):
            continue
        if "youtu.be" in raw_val or "youtube.com" in raw_val:
            return raw_val.strip()
        dec = _try_decrypt_url(raw_val)
        if dec:
            lower_dec = dec.lower().split("?")[0]
            if not lower_dec.endswith((".pdf", ".jpg", ".png", ".jpeg")):
                is_res_match = bool(pref_res and _matches_resolution(dec, pref_res))
                # Attach API-provided AES key to HLS/MPD fallbacks as a last-resort decrypt key
                # (used only when the playlist #EXT-X-KEY URL is unreachable).
                out_u = dec
                if top_dec_key and lower_dec.endswith((".m3u8", ".mpd")) and "*" not in dec:
                    out_u = f"{dec}*{top_dec_key}"
                if _is_dead_legacy_url(dec):
                    legacy_links.append(out_u)
                elif _is_drm_stream_url(dec):
                    (matched_drm if is_res_match else active_drm).append(out_u)
                else:
                    (matched_non_drm if is_res_match else active_non_drm).append(out_u)

    ordered = []
    seen = set()
    all_non_drm = matched_non_drm + active_non_drm
    prioritized_non_drm = sorted([u for u in all_non_drm if not _is_web_player_url(u)], key=_cdn_host_rank)
    prioritized_web = [u for u in all_non_drm if _is_web_player_url(u)]
    prioritized_drm = sorted(matched_drm + active_drm, key=_cdn_host_rank)
    # Keep top candidates from EACH category so multiple qualities never push out file_link/legacy fallbacks
    candidate_pool = (
        prioritized_non_drm[:12]
        + prioritized_drm[:12]
        + legacy_links[:4]
        + ([] if (prioritized_non_drm or prioritized_drm or legacy_links) else prioritized_web[:2])
    )
    for u in candidate_pool:
        if u not in seen:
            seen.add(u)
            ordered.append(u)

    return "||".join(ordered) if ordered else ""


def _is_web_player_url(u: str) -> bool:
    lu = str(u or "").lower()
    return (
        "player.appx.co.in/" in lu
        or "player.classx.co.in/" in lu
        or "appx-play.classx.co.in/" in lu
        or "iframeplayer.classx.co.in/" in lu
        or "combined-img-player" in lu
        or "/secure-player" in lu
        or "/app-player" in lu
    )


def _is_drm_stream_url(u: str) -> bool:
    lu = str(u or "").lower().split("*", 1)[0]
    path_only = lu.split("?", 1)[0]
    return (
        "/drm/" in lu
        or "/drm-" in lu
        or "drm-hls" in lu
        or "hls-drm" in lu
        or path_only.endswith(".mpd")
        or "transcoded-videos-drm." in lu
        or "live-serve-wm." in lu
        or ("appx-play." in lu and "/s/" in lu)
    )


_DEAD_LEGACY_HOSTS = (
    "migrationvideos.",
    "vod.teachx.",
    "vod.kaxa.",
    "appxcontent.",
    "temporarily-parked.",
)


def _is_dead_legacy_url(u: str) -> bool:
    """True for old/dead upload paths or parked hosts that must never be preferred over live streams."""
    lu = str(u or "").lower()
    return "/uploadvideo" in lu or any(h in lu for h in _DEAD_LEGACY_HOSTS)


def _cdn_host_rank(u: str) -> int:
    """Rank live Akamai/CloudFront/v2/v3/static-mgv mirrors ahead of dead/legacy hosts."""
    lu = u.lower()
    if _is_web_player_url(u):
        return 9
    if _is_dead_legacy_url(u):
        return 4
    if (
        "akamai.net.in" in lu
        or "cloudfront.net" in lu
        or "transcoded-videos-v2.classx.co.in" in lu
        or "transcoded-videos-v3.classx.co.in" in lu
        or "static-mgv." in lu
    ):
        return 0
    if "transcoded-videos-v1.classx.co.in" in lu:
        return 1
    if "transcoded-videos-legacy" in lu:
        return 3
    if "transcoded-recordings.classx.co.in" in lu or "transcoded-videos.classx.co.in" in lu:
        return 2
    return 1


def _has_active_non_drm(urls: list[str]) -> bool:
    return any(
        not _is_dead_legacy_url(u)
        and not _is_drm_stream_url(u)
        and not _is_web_player_url(u)
        for u in urls
    )

# ==========================================================================
# SECTION 4: THUMBNAIL & SUBJECT/FOLDER LIST EXTRACTORS
# ==========================================================================
def extract_video_thumbnail(video_data: dict) -> str:
    """Extract and decrypt video thumbnail URL from AppX/ClassX video metadata."""
    if isinstance(video_data, list) and video_data:
        video_data = video_data[0]
    if not isinstance(video_data, dict):
        return ""

    merged = dict(video_data)
    for nested_key in ("video_details", "details", "video_data", "media"):
        if isinstance(video_data.get(nested_key), dict) and video_data[nested_key]:
            merged.update(video_data[nested_key])

    for key in (
        "thumbnail",
        "video_thumbnail",
        "video_thumb",
        "thumbnail_url",
        "thumb",
        "thumb_url",
        "thumb_path",
        "class_thumb",
        "lecture_thumb",
        "video_poster",
        "video_image",
        "yt_thumbnail",
        "yt_thumb",
        "poster",
        "poster_url",
        "image",
        "image_url",
        "image_path",
        "img",
        "img_url",
        "img_path",
        "pic",
        "photo",
        "cover",
        "cover_url",
        "cover_image",
        "banner",
        "lecture_thumbnail",
        "class_thumbnail",
        "preview_image",
    ):
        raw_val = merged.get(key)
        if not raw_val or not isinstance(raw_val, str):
            continue
        dec = _try_decrypt_url(raw_val)
        if dec and dec.startswith(("http://", "https://")):
            return dec
    return ""


def _extract_first_image_url(obj: dict, keys: tuple[str, ...]) -> str:
    """Return the first decrypted http/https image URL matching any key in `keys`."""
    if not isinstance(obj, dict):
        return ""
    for key in keys:
        raw_val = obj.get(key)
        if not raw_val or not isinstance(raw_val, str):
            continue
        dec = _try_decrypt_url(raw_val)
        if dec and dec.startswith(("http://", "https://")):
            return dec
    return ""


def extract_topic_thumbnail(item_data: dict) -> str:
    """Extract chapter/topic/subject/folder thumbnail URL from AppX/ClassX metadata."""
    if isinstance(item_data, list) and item_data:
        item_data = item_data[0]
    if not isinstance(item_data, dict):
        return ""
    return _extract_first_image_url(
        item_data,
        (
            "topic_logo",
            "topic_thumbnail",
            "topic_image",
            "topic_thumb",
            "chapter_logo",
            "chapter_thumbnail",
            "chapter_image",
            "subject_logo",
            "subject_thumbnail",
            "subject_image",
            "folder_logo",
            "folder_thumbnail",
            "folder_image",
            "thumbnail",
            "thumbnail_url",
            "thumb",
            "thumb_url",
            "image",
            "image_url",
            "img",
            "img_url",
            "logo",
            "logo_url",
            "icon",
            "icon_url",
            "banner",
            "banner_url",
            "poster",
            "cover",
            "pic",
            "photo",
        ),
    )


def extract_batch_thumbnail(course_data: dict) -> str | None:
    """Extract and decrypt the batch/course thumbnail URL from AppX/ClassX course metadata."""
    if isinstance(course_data, list) and course_data:
        course_data = course_data[0]
    if not isinstance(course_data, dict):
        return None
    found = _extract_first_image_url(
        course_data,
        (
            "course_thumbnail",
            "thumbnail",
            "thumb",
            "thumbnail_url",
            "thumb_url",
            "course_image",
            "banner",
            "banner_url",
            "poster",
            "poster_url",
            "image",
            "image_url",
            "cover",
            "course_logo",
            "logo",
        ),
    )
    return found or None


async def fetch_batch_thumbnail(api_base: str, batch_id, token: str = "", userid: str = "") -> str | None:
    """Fetch batch thumbnail URL from AppX/ClassX course endpoints when missing from DB."""
    if not api_base or not batch_id:
        return None
    base = api_base.strip().rstrip("/")
    if not base.startswith("http"):
        base = f"https://{base}"
    clean_tok = str(token or "").replace("Bearer ", "").strip()
    uid = str(userid or "").strip()
    hdrs = {
        "User-Agent": "okhttp/4.9.1",
        "Accept-Encoding": "gzip",
        "client-service": "Appx",
        "auth-key": "appxapi",
        "source": "website",
        "user-id": uid,
        "authorization": clean_tok,
        "language": "en",
    }
    try:
        session = await _get_shared_appx_session()
        if True:
            for ep in (
                f"{base}/get/course_by_id?id={batch_id}",
                f"{base}/get/coursedetails?id={batch_id}",
                f"{base}/get/mycoursev2?userid={uid}" if uid else "",
                f"{base}/get/mycourse?userid={uid}" if uid else "",
            ):
                if not ep:
                    continue
                res = await fetch(session, ep, hdrs)
                if not isinstance(res, dict):
                    continue
                data = res.get("data")
                if isinstance(data, dict):
                    thumb = extract_batch_thumbnail(data)
                    if thumb:
                        return thumb
                elif isinstance(data, list):
                    for item in data:
                        if not isinstance(item, dict):
                            continue
                        item_id = str(item.get("id") or item.get("_id") or item.get("course_id") or "").strip()
                        if len(data) == 1 or item_id == str(batch_id).strip():
                            thumb = extract_batch_thumbnail(item)
                            if thumb:
                                return thumb
    except RateLimitError:
        LOGGER.warning(f"[Thumbnail] 429/cooldown while fetching thumbnail for {batch_id} — propagating")
        raise
    except Exception as e:
        LOGGER.warning(f"Could not fetch batch thumbnail for {batch_id}: {e}")
    return None


WRAPPER_ROOT_FOLDER_NAMES = {
    "home",
    "root",
    "main",
    "dashboard",
    "index",
    "content",
    "contents",
    "course content",
    "study material",
    "study materials",
    "subjects",
    "all",
    "all subjects",
    "all content",
    "classes",
    "recorded",
    "live classes",
}


def _split_folder_entries(entries: list) -> tuple[list[dict], list[dict]]:
    """Split ClassX folder_contents entries into (folders, files)."""
    folders: list[dict] = []
    files: list[dict] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        mtype = str(entry.get("material_type") or entry.get("type") or "").upper()
        if mtype == "FOLDER" or entry.get("is_folder") in (1, True, "1"):
            folders.append(entry)
        else:
            files.append(entry)
    return folders, files


def _folder_entry_name(entry: dict) -> str:
    return " ".join(str(entry.get("Title") or entry.get("title") or entry.get("name") or "").split()).strip()


FOLDER_PATH_SEP = " ▸ "


def _norm_path_key(path_str: str) -> str:
    """Normalize a subject name or nested folder path ('A ▸ B') for case-insensitive matching."""
    raw = " ".join(str(path_str or "").split()).strip()
    if "▸" in raw:
        parts = [" ".join(p.split()).strip() for p in raw.split("▸")]
        raw = FOLDER_PATH_SEP.join(p for p in parts if p)
    return raw.casefold()


def _join_folder_path(*parts: str) -> str:
    clean = [" ".join(str(p or "").split()).strip() for p in parts if str(p or "").strip()]
    return FOLDER_PATH_SEP.join(clean)


def _is_path_prefix(prefix_key: str, full_key: str) -> bool:
    """Return True if full_key is a strict descendant path underneath prefix_key."""
    if not prefix_key or not full_key:
        return False
    return full_key.startswith(prefix_key + FOLDER_PATH_SEP)


def _is_wrapper_root_folder(folder_name: str, total_root_folders: int) -> bool:
    """Return True if a single top-level folder is a generic wrapper (like 'Home') around real subjects."""
    if total_root_folders != 1:
        return False
    return " ".join(str(folder_name or "").split()).strip().casefold() in WRAPPER_ROOT_FOLDER_NAMES


_TEST_SERIES_CACHE: dict[str, tuple[float, list[str]]] = {}
_TEST_SERIES_CACHE_TTL = 300.0


async def _quick_json_get(session, url: str, headers: dict, timeout_s: float = 6.0) -> dict:
    """Throttled optional endpoint GET with per-host pacing and per-host 429 cooldown awareness."""
    _raise_if_rate_limited(url)
    await _wait_host_slot(url, 0.55)
    _raise_if_rate_limited(url)
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout_s)) as resp:
            if resp.status == 429:
                retry_raw = resp.headers.get("Retry-After", "")
                wait_note = _format_retry_after(retry_raw)
                cooldown_s = _activate_rate_limit(retry_raw, source=url)
                LOGGER.warning(
                    f"[QuickGET 429] {url} ({wait_note}) — host cooldown {_format_wait_seconds(cooldown_s)}"
                )
                raise RateLimitError(
                    f"Server returned 429 Too Many Requests ({wait_note}). "
                    f"Cooldown active for {_format_wait_seconds(cooldown_s)}."
                )
            if resp.status != 200:
                return {}
            txt = await resp.text()
            data = json.loads(txt.lstrip("\ufeff \t\r\n"))
            return data if isinstance(data, dict) else {}
    except RateLimitError:
        raise
    except Exception:
        return {}


async def _fetch_batch_test_series_names(session, base: str, batch_id, headers: dict, uid: str, seen: set[str]) -> list[str]:
    """Fetch Test Series / Tests titles associated with a batch (gentle pairs + 5-min TTL cache)."""
    import sys as _sys
    from modules.quiz_fetcher import (
        _extract_list_from_api_payload,
        _extract_series_entries_from_obj,
    )

    ckey = f"{base}|{batch_id}"
    cached = _TEST_SERIES_CACHE.get(ckey)
    if cached and (time.monotonic() - cached[0]) < _TEST_SERIES_CACHE_TTL:
        out: list[str] = []
        for nm in cached[1]:
            if nm.casefold() not in seen:
                seen.add(nm.casefold())
                out.append(nm)
        return out

    ts_names: list[str] = []
    ts_added = 0
    ts_endpoints = (
        f"{base}/get/test_seriesbycourseid?courseid={batch_id}&userid={uid}&folder_wise_course=1&start=-1",
        f"{base}/get/test_seriesbycourseid?courseid={batch_id}&userid={uid}&folder_wise_course=0&start=-1",
        f"{base}/get/testseriesbycourse?courseid={batch_id}&userid={uid}&start=-1",
        f"{base}/get/testseriesbycourse?courseid={batch_id}&userid={uid}",
        f"{base}/get/test_series_by_course?courseid={batch_id}&userid={uid}&start=-1",
        f"{base}/get/alltestseriesfrmcourse?courseid={batch_id}&start=-1",
        f"{base}/get/course_test_series?course_id={batch_id}&start=-1",
        f"{base}/get/get_test_series_by_course?course_id={batch_id}&start=-1",
    )
    try:
        for i in range(0, len(ts_endpoints), 2):
            ts_results = await asyncio.gather(*(_quick_json_get(session, ep, headers) for ep in ts_endpoints[i:i + 2]))
            for ts_res in ts_results:
                ts_rows = _extract_list_from_api_payload(ts_res)
                if not ts_rows:
                    continue
                for entry in _sort_bottom_to_top(ts_rows):
                    e_cid = str(entry.get("course_id") or entry.get("courseid") or entry.get("batch_id") or "").strip()
                    if e_cid and e_cid not in ("0", "-1", "none", "null") and str(batch_id) and e_cid != str(batch_id).strip():
                        continue
                    ts_name = " ".join(
                        str(entry.get("title") or entry.get("Title") or entry.get("name") or "").split()
                    )
                    if ts_name and ts_name.casefold() not in seen:
                        seen.add(ts_name.casefold())
                        ts_names.append(ts_name)
                        ts_added += 1
                if ts_added:
                    break
            if ts_added:
                break

        if not ts_added:
            has_linked_tests = False
            cid_results = (
                await _quick_json_get(session, f"{base}/get/course_by_id?id={batch_id}", headers),
                await _quick_json_get(session, f"{base}/get/coursedetails?id={batch_id}", headers),
            )
            for cres in cid_results:
                if isinstance(cres, dict) and cres:
                    c_obj = cres.get("data")
                    if isinstance(c_obj, list) and c_obj:
                        c_obj = c_obj[0]
                    if isinstance(c_obj, dict):
                        for _ts_id, meta in _extract_series_entries_from_obj(c_obj, _sys.modules[__name__]).items():
                            has_linked_tests = True
                            ts_t = " ".join(str(meta.get("title") or "").split())
                            if not ts_t and _ts_id:
                                ts_info = await _quick_json_get(
                                    session,
                                    f"{base}/Test_Series/test_series_by_id?id={_ts_id}&client_api_url={base}/",
                                    headers,
                                )
                                ts_obj = ts_info.get("data") if isinstance(ts_info, dict) else None
                                if isinstance(ts_obj, list) and ts_obj:
                                    ts_obj = ts_obj[0]
                                if isinstance(ts_obj, dict):
                                    ts_t = " ".join(
                                        str(ts_obj.get("title") or ts_obj.get("Title") or ts_obj.get("name") or "").split()
                                    )
                            if ts_t and ts_t.casefold() not in seen:
                                seen.add(ts_t.casefold())
                                ts_names.append(ts_t)
                                ts_added += 1
                        break
            if not ts_added:
                for dep in (
                    f"{base}/get/quiztitlesbycourse?courseid={batch_id}&userid={uid}&folder_wise_course=1",
                    f"{base}/get/get_live_test?course_id={batch_id}&start=-1",
                    f"{base}/get/testtitlesbycourse?courseid={batch_id}&userid={uid}&folder_wise_course=1",
                ):
                    if _extract_list_from_api_payload(await _quick_json_get(session, dep, headers)):
                        has_linked_tests = True
                        break
            if has_linked_tests and not ts_added and "tests & quizzes" not in seen:
                seen.add("tests & quizzes")
                ts_names.append("Tests & Quizzes")
    except RateLimitError:
        LOGGER.warning(f"[TestSeries Discovery] 429 on {base} batch={batch_id} — propagating without caching partial list")
        raise

    _TEST_SERIES_CACHE[ckey] = (time.monotonic(), list(ts_names))
    return ts_names


async def fetch_batch_folder_level(
    api_base: str,
    batch_id,
    token: str = "",
    userid: str = "",
    folder_path: list[str] | None = None,
) -> dict:
    """
    Fetch one selectable level for a batch:
    - Standard subject courses return {"is_folder_course": False, "items": [{name, path, kind='subject'|'test_series'}]}
    - Folder-wise courses unwrap single generic wrapper root folders (like 'Home') and support
      browsing arbitrary nested folder_path (e.g. ['Batch 1.0 Recorded Content', 'PHYSICS']) plus loose files.
    """
    _raise_if_rate_limited(api_base)
    target_path = [" ".join(str(p).split()).strip() for p in (folder_path or []) if str(p or "").strip()]
    result = {
        "is_folder_course": False,
        "wrapper_label": "",
        "path": target_path,
        "items": [],
    }
    if not api_base or not batch_id:
        return result

    base = api_base.strip().rstrip("/")
    if not base.startswith("http"):
        base = f"https://{base}"
    clean_tok = str(token or "").replace("Bearer ", "").strip()
    uid = str(userid or get_user_id(clean_tok) or "").strip()
    headers = {
        "User-Agent": "okhttp/4.9.1",
        "Client-Service": "Appx",
        "Auth-Key": "appxapi",
        "source": "website",
        "Authorization": clean_tok,
        "User-ID": uid,
    }
    items: list[dict] = []
    seen_paths: set[str] = set()
    fast_tok = _INTERACTIVE_FETCH.set(True)
    try:
        session = await _get_shared_appx_session()
        if True:
            if not target_path:
                subj_res = await fetch(
                    session,
                    f"{base}/get/allsubjectfrmlivecourseclass?courseid={batch_id}&start=-1",
                    headers,
                )
                subj_rows = subj_res.get("data", []) if isinstance(subj_res, dict) else []
                if isinstance(subj_rows, list) and subj_rows:
                    is_single_wrapper_subj = (
                        len(subj_rows) == 1
                        and isinstance(subj_rows[0], dict)
                        and " ".join(str(subj_rows[0].get("subject_name") or subj_rows[0].get("name") or "").split()).strip().casefold() in WRAPPER_ROOT_FOLDER_NAMES
                    )
                    if not is_single_wrapper_subj:
                        for row in subj_rows:
                            if not isinstance(row, dict):
                                continue
                            sname = " ".join(str(row.get("subject_name") or row.get("name") or "").split()).strip()
                            sk = _norm_path_key(sname)
                            if sname and sk not in seen_paths:
                                seen_paths.add(sk)
                                items.append({"name": sname, "path": sname, "kind": "subject", "fid": "", "material_type": ""})
                        ts_seen = set(seen_paths)
                        for ts_name in await _fetch_batch_test_series_names(session, base, batch_id, headers, uid, ts_seen):
                            items.append({"name": ts_name, "path": ts_name, "kind": "test_series", "fid": "", "material_type": ""})
                        result["items"] = items
                        return result

            # Folder-wise course: unwrap generic single wrapper root folders (like 'Home'), preserving any loose root files
            result["is_folder_course"] = True
            root_entries = await _fetch_folder_entries(session, base, batch_id, headers, "-1")
            cur_folders, cur_files = _split_folder_entries(_sort_bottom_to_top(root_entries))
            wrapper_label = ""
            unwrap_depth = 0
            while len(cur_folders) == 1 and unwrap_depth < 3:
                wrap_entry = cur_folders[0]
                wrap_name = _folder_entry_name(wrap_entry)
                wrap_fid = str(wrap_entry.get("id") or wrap_entry.get("folder_id") or wrap_entry.get("_id") or "").strip()
                if not wrap_fid or not _is_wrapper_root_folder(wrap_name, len(cur_folders)):
                    break
                child_entries = await _fetch_folder_entries(session, base, batch_id, headers, wrap_fid)
                child_folders, child_files = _split_folder_entries(_sort_bottom_to_top(child_entries))
                if not child_folders:
                    break
                if not target_path:
                    LOGGER.info(f"[Folder Unwrap] Batch={batch_id} | Unwrapped wrapper '{wrap_name}' -> {len(child_folders)} inner folder(s)")
                wrapper_label = wrap_name
                cur_files = list(cur_files) + list(child_files)
                cur_folders = child_folders
                unwrap_depth += 1

            result["wrapper_label"] = wrapper_label

            if target_path:
                walk_folders = cur_folders
                found_all = True
                for seg in target_path:
                    seg_key = _norm_path_key(seg)
                    matched = next(
                        (f for f in walk_folders if _norm_path_key(_folder_entry_name(f)) == seg_key),
                        None,
                    )
                    if not matched:
                        found_all = False
                        break
                    mfid = str(matched.get("id") or matched.get("folder_id") or matched.get("_id") or "").strip()
                    if not mfid:
                        found_all = False
                        break
                    next_entries = await _fetch_folder_entries(session, base, batch_id, headers, mfid)
                    walk_folders, cur_files = _split_folder_entries(_sort_bottom_to_top(next_entries))
                if not found_all:
                    result["items"] = []
                    return result
                cur_folders = walk_folders

            for entry in cur_folders:
                fname = _folder_entry_name(entry)
                fid = str(entry.get("id") or entry.get("folder_id") or entry.get("_id") or "").strip()
                fpath = _join_folder_path(*target_path, fname)
                fk = _norm_path_key(fpath)
                if fname and fk not in seen_paths:
                    seen_paths.add(fk)
                    items.append({"name": fname, "path": fpath, "kind": "folder", "fid": fid, "material_type": "FOLDER"})

            file_prefix = target_path if target_path else ([wrapper_label] if wrapper_label else ["Home"])
            for entry in cur_files:
                ftitle = _folder_entry_name(entry)
                mtype = str(entry.get("material_type") or entry.get("type") or "").upper()
                fpath = _join_folder_path(*file_prefix, ftitle)
                fk = _norm_path_key(fpath)
                if ftitle and fk not in seen_paths:
                    seen_paths.add(fk)
                    items.append({"name": ftitle, "path": fpath, "kind": "file", "fid": "", "material_type": mtype})

            if not target_path:
                ts_seen = set(seen_paths)
                for ts_name in await _fetch_batch_test_series_names(session, base, batch_id, headers, uid, ts_seen):
                    items.append({"name": ts_name, "path": ts_name, "kind": "test_series", "fid": "", "material_type": ""})

            result["items"] = items
    except RateLimitError:
        LOGGER.warning(f"Folder level fetch paused by 429/cooldown for batch {batch_id} path={target_path}")
        raise
    except Exception as e:
        LOGGER.warning(f"Could not fetch folder level for batch {batch_id} path={target_path}: {e}")
    finally:
        _INTERACTIVE_FETCH.reset(fast_tok)
    return result


async def fetch_batch_subjects(api_base: str, batch_id, token: str = "", userid: str = "") -> list[str]:
    """Fetch ordered top-level subjects (or unwrapped root folders + loose Home items for folder-wise batches)."""
    level = await fetch_batch_folder_level(api_base, batch_id, token=token, userid=userid, folder_path=[])
    names: list[str] = []
    seen: set[str] = set()
    for it in level.get("items") or []:
        val = it["path"] if it.get("kind") == "file" else it.get("name", "")
        vk = _norm_path_key(val)
        if val and vk not in seen:
            seen.add(vk)
            names.append(val)
    return names


def _extract_cookie_header(video_data: dict) -> str:
    """Extract optional signed CDN cookie (cookie_key=cookie_value) from ClassX video details."""
    if not isinstance(video_data, dict):
        return ""
    merged = dict(video_data)
    for nested_key in ("video_details", "details", "video_data", "media"):
        if isinstance(video_data.get(nested_key), dict) and video_data[nested_key]:
            for k, v in video_data[nested_key].items():
                merged.setdefault(k, v)
    ck = str(merged.get("cookie_key") or "").strip()
    cv = str(merged.get("cookie_value") or "").strip()
    if not ck or not cv or ck.lower() in ("none", "null", "0") or cv.lower() in ("none", "null", "0"):
        return ""
    dec_cv = decrypt(cv)
    if dec_cv:
        cv = dec_cv.strip()
    return f"{ck}={cv}"


async def resolve_single_video_url(
    session,
    api_base,
    batch_id,
    video_id,
    headers,
    item_data=None,
    preferred_resolution: str = "best",
    extra_meta: dict | None = None,
) -> str:
    """Fetches full video details from ClassX/AppX video endpoints and merges fallback URLs."""
    collected_urls = []

    def _add_urls(joined_str: str):
        if not joined_str:
            return
        for part in joined_str.split("||"):
            p = part.strip()
            if p and p not in collected_urls:
                collected_urls.append(p)

    def _capture_player_token(src):
        if extra_meta is None or not isinstance(src, dict):
            return
        for candidate in (
            src,
            src.get("video_details"),
            src.get("details"),
            src.get("video_data"),
            src.get("media"),
        ):
            if not isinstance(candidate, dict):
                continue
            tok = str(candidate.get("video_player_token") or "").strip()
            if tok and tok.lower() not in ("0", "none", "null", "false", "1234"):
                extra_meta["video_player_token"] = tok
                return

    if item_data:
        _capture_player_token(item_data)
        if extra_meta is not None:
            if not extra_meta.get("cookie"):
                c_hdr = _extract_cookie_header(item_data)
                if c_hdr:
                    extra_meta["cookie"] = c_hdr
            if not extra_meta.get("thumbnail"):
                item_thumb = extract_video_thumbnail(item_data)
                if item_thumb:
                    extra_meta["thumbnail"] = item_thumb
        _add_urls(extract_best_video_url(item_data, preferred_resolution=preferred_resolution))

    # Only short-circuit from item_data if we already have a reliable active non-DRM stream
    # (Skip short-circuit when encrypted_links is empty and list API only exposed dead migrationvideos/vod.teachx links)
    has_list_enc = bool(isinstance(item_data, dict) and item_data.get("encrypted_links"))
    first_low = collected_urls[0].lower() if collected_urls else ""
    only_legacy_mp4 = bool(
        collected_urls
        and not has_list_enc
        and (
            any(h in first_low for h in ("migrationvideos.", "vod.teachx.", "vod.kaxa.", "appxcontent."))
            or (
                "static-mgv." in first_low
                and str(preferred_resolution or "best").lower().rstrip("p").strip().isdigit()
            )
        )
    )
    if _has_active_non_drm(collected_urls) and not only_legacy_mp4:
        res_str = "||".join(collected_urls[:8])
        if (
            video_id
            and api_base
            and extra_meta is not None
            and not extra_meta.get("thumbnail")
            and not extra_meta.get("_quiz_probe_only")
        ):
            item_ytflag = 1 if (isinstance(item_data, dict) and str(item_data.get("ytFlag", "0")).strip() == "1") else 0
            fwc_order = (0, 1) if (isinstance(item_data, dict) and item_data.get("_subject_id")) else (1, 0)
            sup_th = _SUPPRESS_404_LOG.set(True)
            try:
                for fwc in fwc_order:
                    vid_api = (
                        f"{api_base}/get/fetchVideoDetailsById"
                        f"?course_id={batch_id}&video_id={video_id}&ytflag={item_ytflag}&folder_wise_course={fwc}"
                    )
                    try:
                        vid_res = await fetch(session, vid_api, headers)
                    except RateLimitError:
                        raise
                    except Exception:
                        break
                    if not isinstance(vid_res, dict):
                        continue
                    vid_data = vid_res.get("data", {})
                    if isinstance(vid_data, list) and vid_data:
                        vid_data = vid_data[0]
                    if isinstance(vid_data, dict) and vid_data:
                        _capture_player_token(vid_data)
                        if not extra_meta.get("cookie"):
                            c_hdr = _extract_cookie_header(vid_data)
                            if c_hdr:
                                extra_meta["cookie"] = c_hdr
                        v_thumb = extract_video_thumbnail(vid_data)
                        if v_thumb:
                            extra_meta["thumbnail"] = v_thumb
                            LOGGER.info(f"[VideoThumb Fetched] id={video_id} -> {v_thumb[:90]}")
                        break
            finally:
                _SUPPRESS_404_LOG.reset(sup_th)

        has_thumb = bool(extra_meta and extra_meta.get("thumbnail"))
        if not has_thumb and isinstance(item_data, dict):
            img_keys = {k: str(item_data.get(k))[:60] for k in item_data if any(w in k.lower() for w in ("thumb", "img", "image", "poster", "pic", "photo", "cover"))}
            LOGGER.info(f"[VideoURL Direct] id={video_id} thumb=None img_keys={img_keys} -> {res_str[:130]}")
        else:
            LOGGER.info(f"[VideoURL Direct] id={video_id} thumb=OK -> {res_str[:140]}")
        return res_str

    if video_id:
        item_ytflag = 1 if (isinstance(item_data, dict) and str(item_data.get("ytFlag", "0")).strip() == "1") else 0
        alt_ytflag = 0 if item_ytflag == 1 else 1
        vid_cache_key = (api_base.rstrip("/"), str(batch_id))
        cached_fwc = _WORKING_VID_FWC_CACHE.get(vid_cache_key)
        fwc_order = (cached_fwc, 1 - cached_fwc) if cached_fwc in (0, 1) else (1, 0)
        endpoints = [
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={item_ytflag}&folder_wise_course={fwc_order[0]}",
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={item_ytflag}&folder_wise_course={fwc_order[1]}",
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={alt_ytflag}&folder_wise_course={fwc_order[0]}",
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={alt_ytflag}&folder_wise_course={fwc_order[1]}",
        ]
        headers_android = {**headers, "source": "android"}
        working_ep = ""
        sup_vid = _SUPPRESS_404_LOG.set(True)
        try:
            for vid_api in endpoints:
                vid_res = await fetch(session, vid_api, headers)
                if not isinstance(vid_res, dict):
                    continue
                vid_data = vid_res.get("data", {})
                if isinstance(vid_data, list) and vid_data:
                    vid_data = vid_data[0]
                if isinstance(vid_data, dict) and vid_data:
                    working_ep = vid_api
                    _WORKING_VID_FWC_CACHE[vid_cache_key] = 1 if "folder_wise_course=1" in vid_api else 0
                    _capture_player_token(vid_data)
                    diag_fields = {
                        k: str(vid_data.get(k))[:80]
                        for k in (
                            "enc_type",
                            "hls_stream_type",
                            "uhs_version",
                            "cookie_key",
                            "cookie_value",
                            "decryption_key",
                            "video_key",
                            "iv_string",
                            "webdrm_links",
                            "drm_license_url",
                            "drm_certificate_url",
                            "video_player_token",
                            "file_link",
                            "download_link",
                            "download_link2",
                            "recording_hls",
                            "video_player_url",
                            "download_url_higher_version",
                            "download_url_lower_version",
                            "hls_url",
                            "stream_url",
                            "recording_url",
                            "play_url",
                            "embed_url",
                        )
                        if vid_data.get(k) not in (None, "", "0", 0, False, [])
                    }
                    enc_list = vid_data.get("encrypted_links") if isinstance(vid_data.get("encrypted_links"), list) else []
                    enc_summary = []
                    for el in enc_list[:6]:
                        if isinstance(el, dict):
                            q_lbl = el.get("quality") or el.get("resolution") or "?"
                            p_dec = _try_decrypt_url(el.get("path") or el.get("url") or "")
                            b1_dec = _try_decrypt_url(el.get("backup_url") or el.get("backup_url1") or el.get("backupUrl1") or "")
                            b2_dec = _try_decrypt_url(el.get("backup_url2") or el.get("backupUrl2") or "")
                            k_raw = str(el.get("key") or el.get("drm_key") or el.get("xor_key") or el.get("k") or "")
                            k_tag = f"|key_len={len(k_raw)}" if k_raw else ""
                            enc_summary.append(
                                f"{q_lbl}:{p_dec.split('?')[0][:110]}|b1={b1_dec.split('?')[0][:65]}|b2={b2_dec.split('?')[0][:65]}{k_tag}"
                            )
                    el0_keys = list(enc_list[0].keys()) if (enc_list and isinstance(enc_list[0], dict)) else []
                    c_hdr_diag = _extract_cookie_header(vid_data)
                    LOGGER.info(
                        f"[VideoFieldDiag] id={video_id} enc_links={len(enc_list)} el0_keys={el0_keys} "
                        f"cookie_dec_len={len(c_hdr_diag)} all_keys={sorted(vid_data.keys())} "
                        f"non_empty={diag_fields} items={enc_summary}"
                    )
                    if extra_meta is not None:
                        if not extra_meta.get("cookie"):
                            c_hdr = _extract_cookie_header(vid_data)
                            if c_hdr:
                                extra_meta["cookie"] = c_hdr
                        if not extra_meta.get("thumbnail"):
                            vid_thumb = extract_video_thumbnail(vid_data)
                            if vid_thumb:
                                extra_meta["thumbnail"] = vid_thumb
                        if _extract_quiz_refs(vid_data) or any(vid_data.get(k) for k in QUIZ_JSON_URL_KEYS):
                            extra_meta.setdefault("quiz_items", []).append(vid_data)
                        if extra_meta.get("_quiz_probe_only"):
                            return ""
                    _add_urls(extract_best_video_url(vid_data, preferred_resolution=preferred_resolution))
                    if collected_urls and _has_active_non_drm(collected_urls):
                        break
        finally:
            _SUPPRESS_404_LOG.reset(sup_vid)

        # If only /drm/ links were returned, check Android source once on the working endpoint for non-DRM links
        if working_ep and not _has_active_non_drm(collected_urls):
            android_res = await fetch(session, working_ep, headers_android)
            if isinstance(android_res, dict) and android_res.get("data"):
                ad = android_res.get("data")
                if isinstance(ad, list) and ad:
                    ad = ad[0]
                if isinstance(ad, dict):
                    _capture_player_token(ad)
                    if extra_meta is not None and not extra_meta.get("cookie"):
                        c_hdr = _extract_cookie_header(ad)
                        if c_hdr:
                            extra_meta["cookie"] = c_hdr
                    if extra_meta is not None and not extra_meta.get("thumbnail"):
                        a_thumb = extract_video_thumbnail(ad)
                        if a_thumb:
                            extra_meta["thumbnail"] = a_thumb
                    if extra_meta is not None and (
                        _extract_quiz_refs(ad) or any(ad.get(k) for k in QUIZ_JSON_URL_KEYS)
                    ):
                        extra_meta.setdefault("quiz_items", []).append(ad)
                    _add_urls(extract_best_video_url(ad, preferred_resolution=preferred_resolution))
                    LOGGER.info(
                        f"[Android Fallback] id={video_id} total_urls={len(collected_urls)} has_non_drm={_has_active_non_drm(collected_urls)}"
                    )

        # Try get_mpd_drm_links endpoint if no active non-DRM URL was found yet
        if not _has_active_non_drm(collected_urls):
            drm_endpoints = [
                f"{api_base}/get/get_mpd_drm_links?videoid={video_id}&folder_wise_course=1",
                f"{api_base}/get/get_mpd_drm_links?videoid={video_id}&folder_wise_course=0",
            ]
            sup_drm = _SUPPRESS_404_LOG.set(True)
            try:
                for drm_api in drm_endpoints:
                    drm_res = await fetch(session, drm_api, headers)
                    if not isinstance(drm_res, dict):
                        continue
                    drm_data = drm_res.get("data")
                    if isinstance(drm_data, list) and drm_data:
                        LOGGER.info(f"[MPD/DRM Links Found] id={video_id} count={len(drm_data)}")
                        _add_urls(
                            extract_best_video_url({"drm_links": drm_data}, preferred_resolution=preferred_resolution)
                        )
                        if collected_urls and _has_active_non_drm(collected_urls):
                            break
                    elif isinstance(drm_data, dict) and drm_data:
                        LOGGER.info(f"[MPD/DRM Dict Found] id={video_id} keys={list(drm_data.keys())[:20]}")
                        _add_urls(extract_best_video_url(drm_data, preferred_resolution=preferred_resolution))
                        if collected_urls and _has_active_non_drm(collected_urls):
                            break
            finally:
                _SUPPRESS_404_LOG.reset(sup_drm)

    if collected_urls:
        non_drm = sorted(
            [
                u for u in collected_urls
                if not _is_dead_legacy_url(u) and not _is_drm_stream_url(u) and not _is_web_player_url(u)
            ],
            key=_cdn_host_rank,
        )
        drm = sorted(
            [
                u for u in collected_urls
                if _is_drm_stream_url(u) and not _is_dead_legacy_url(u)
            ],
            key=_cdn_host_rank,
        )
        legacy = [u for u in collected_urls if _is_dead_legacy_url(u)]
        web_players = [u for u in collected_urls if _is_web_player_url(u)]
        final_list = (non_drm[:12] + drm[:12] + legacy[:4]) or web_players[:4]
        if (
            extra_meta is not None
            and not extra_meta.get("hls_key")
            and not extra_meta.get("_quiz_probe_only")
        ):
            player_tok = str(extra_meta.get("video_player_token") or "").strip()
            drm_m3u8 = [
                u.split("*", 1)[0]
                for u in final_list
                if _is_drm_stream_url(u) and ".m3u8" in u.lower().split("?", 1)[0]
            ]
            if player_tok and drm_m3u8:
                try:
                    player_key = await helper.resolve_player_hls_key(
                        player_tok, stream_url=drm_m3u8[0], resolution=preferred_resolution
                    )
                except Exception as key_ex:
                    player_key = ""
                    LOGGER.debug(f"[VideoPlayerKey] id={video_id} resolve_exc={key_ex}")
                if player_key:
                    extra_meta["hls_key"] = player_key
                    LOGGER.info(f"[VideoPlayerKey] id={video_id} -> HLS player key resolved")
                else:
                    LOGGER.warning(f"[VideoPlayerKey] id={video_id} -> player key not resolved")
        res_str = "||".join(final_list)
        LOGGER.info(f"[VideoURL Resolved] id={video_id} -> {res_str[:160]}")
        return res_str

    LOGGER.error(f"[VideoURL Failed] No URL found for video_id={video_id}")
    return ""


PDF_FIELD_KEYS = (
    "pdf_link",
    "pdf_link2",
    "file_link",
    "pdfUrl",
    "work_sheet",
    "notes_link",
    "class_notes",
    "pdf_url",
    "ebook_link",
    "doc_link",
    "material_url",
    "study_material_link",
    "attach_link",
    "pdf_summary_link",
    "pdf2_summary_link",
    "lecture_summary_url",
    "pdf_url_2",
    "notes",
    "handout_link",
)

PDF_MATERIAL_TYPES = (
    "PDF",
    "NOTES",
    "DOCUMENT",
    "EBOOK",
    "STUDY_MATERIAL",
    "HANDOUT",
    "SHEET",
    "WORKSHEET",
    "BOOK",
    "DOC",
)


def _extract_pdf_url_from_item(item: dict, preferred_field: str = "", old_url: str = "") -> str:
    """Extract and decrypt a fresh PDF URL from an item or video details dict."""
    if not isinstance(item, dict):
        return ""
    candidate_fields = list(PDF_FIELD_KEYS) + [
        "download_link", "download_link2", "download_url", "url", "link", "path",
    ]
    if preferred_field and preferred_field in candidate_fields:
        candidate_fields.remove(preferred_field)
        candidate_fields.insert(0, preferred_field)

    old_path = urlparse(str(old_url or "")).path if old_url else ""
    first_valid = ""
    for k in candidate_fields:
        raw = item.get(k, "")
        if not raw or not isinstance(raw, str):
            continue
        dec = _try_decrypt_url(raw.strip())
        if not dec or not dec.startswith("http"):
            continue
        lower_u = dec.lower().split("?")[0]
        if lower_u.endswith((".m3u8", ".mp4", ".mpd", ".mkv")) or "/videos/" in lower_u:
            continue
        if old_path and urlparse(dec).path == old_path:
            return dec
        if not first_valid:
            first_valid = dec
    return first_valid


async def resolve_single_pdf_url(
    session,
    api_base: str,
    batch_id,
    headers: dict,
    url_data: dict,
) -> tuple[str, str]:
    """Re-fetch a fresh signed PDF URL (and optional cookie) from ClassX/AppX endpoints."""
    video_id = url_data.get("video_id", "")
    pdf_field = url_data.get("pdf_field", "")
    old_url = str(url_data.get("url", "")).split("||")[0].strip()
    subject_id = url_data.get("subject_id", "")
    topic_id = url_data.get("topic_id", "")
    concept_id = url_data.get("concept_id", "")
    parent_id = url_data.get("parent_id", "")
    cookie_val = url_data.get("cookie", "")

    if video_id:
        fwc_order = (0, 1) if (subject_id and topic_id) else (1, 0)
        for ytflag in (0, 1):
            for fwc in fwc_order:
                ep = (
                    f"{api_base}/get/fetchVideoDetailsById"
                    f"?course_id={batch_id}&video_id={video_id}&ytflag={ytflag}&folder_wise_course={fwc}"
                )
                res = await fetch(session, ep, headers)
                vid_data = res.get("data", {}) if isinstance(res, dict) else {}
                if isinstance(vid_data, list) and vid_data:
                    vid_data = vid_data[0]
                if isinstance(vid_data, dict) and vid_data:
                    c_hdr = _extract_cookie_header(vid_data)
                    if c_hdr:
                        cookie_val = c_hdr
                    fresh = _extract_pdf_url_from_item(vid_data, preferred_field=pdf_field, old_url=old_url)
                    if fresh:
                        return fresh, cookie_val

    def _find_matching_item(rows: list[dict]) -> dict | None:
        vid_str = str(video_id or "").strip()
        old_path = urlparse(old_url).path if old_url else ""
        for r in rows:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("id") or r.get("_id") or r.get("video_id") or "").strip()
            if vid_str and rid == vid_str:
                return r
            if old_path:
                cand = _extract_pdf_url_from_item(r, preferred_field=pdf_field, old_url=old_url)
                if cand and urlparse(cand).path == old_path:
                    return r
        return None

    if subject_id and topic_id:
        rows = await _fetch_topic_concept_classes(
            session, api_base, batch_id, subject_id, topic_id, concept_id, headers
        )
        matched = _find_matching_item(rows)
        if matched:
            c_hdr = _extract_cookie_header(matched)
            if c_hdr:
                cookie_val = c_hdr
            fresh = _extract_pdf_url_from_item(matched, preferred_field=pdf_field, old_url=old_url)
            if fresh:
                return fresh, cookie_val

    if parent_id:
        rows = await _fetch_folder_entries(session, api_base, batch_id, headers, str(parent_id))
        matched = _find_matching_item(rows)
        if matched:
            c_hdr = _extract_cookie_header(matched)
            if c_hdr:
                cookie_val = c_hdr
            fresh = _extract_pdf_url_from_item(matched, preferred_field=pdf_field, old_url=old_url)
            if fresh:
                return fresh, cookie_val

    return old_url, cookie_val


from modules.quiz_fetcher import (  # noqa: F401
    QUIZ_JSON_URL_KEYS,
    QUIZ_MATERIAL_TYPES,
    _extract_questions_list_from_payload,
    _extract_quiz_duration_minutes,
    _extract_quiz_id,
    _extract_quiz_ref,
    _extract_quiz_refs,
    _fetch_questions_from_json_url,
    _is_valid_quiz_ref_val,
    _is_video_payload,
    _looks_like_question_dict,
    _parse_duration_minutes,
    _quiz_response_matches_context,
    _scan_course_level_quizzes,
    fetch_quiz_questions,
)

from modules.quiz_html import (  # noqa: F401
    _clean_quiz_html_fragment,
    _normalize_quiz_questions_for_template,
    build_quiz_html_content,
)

# ==========================================================================
# SECTION 5: LECTURE/PDF PAIRING, CONTENT STREAMER & CRAWLERS
# ==========================================================================
def _pick_smart_forum_chapter(subject_name: str, chapter_name: str) -> str:
    clean_sub = " ".join(str(subject_name or "General").split()).strip()
    clean_chap = " ".join(str(chapter_name or "").split()).strip()

    if "strategy" in clean_sub.lower():
        return clean_sub
    if not clean_chap or clean_chap.lower() in GENERIC_CONTAINER_NAMES:
        return clean_sub
    return clean_chap


def _normalize_pair_title(title: str, extra_stop_words: set[str] | None = None) -> str:
    """Normalize a lecture/PDF title so matching Video & PDF pair together cleanly."""
    if not title:
        return ""
    s = str(title).lower()
    s = re.sub(r"^0*\d{1,3}\s*[\.\-\)\:\s]+", "", s)
    s = re.sub(r"[\-\_\|\:\.\(\)\[\]/]+", " ", s)
    noise_words = {
        "video", "videos", "lecture", "lectures", "lec", "class", "classes",
        "pdf", "pdfs", "notes", "note", "handwritten", "worksheet", "work",
        "sheet", "solution", "solutions", "sol", "quiz", "test", "part", "hd",
        "live", "recorded", "practice", "ebook",
    }
    if extra_stop_words:
        noise_words = noise_words | extra_stop_words
    tokens = [t for t in s.split() if t and t not in noise_words]
    return " ".join(tokens).strip()


def _interleave_chapter_items(items: list, chapter_name: str = "", subject_name: str = "") -> list:
    """
    Pairs Videos and matching PDFs/Notes/Quizzes (by lecture number + part number OR unique title):
    Lecture 1 Video -> Lecture 1 PDF -> Lecture 2 Video -> Lecture 2 PDF -> ...
    And ensures unpaired PDFs stay in app sequence after Videos without mis-attaching by chapter name.
    """
    if not items:
        return []

    ctx_tokens = {
        tok
        for txt in (chapter_name, subject_name)
        for tok in re.split(r"[^a-z0-9]+", str(txt or "").lower())
        if len(tok) >= 3
    }

    videos = []
    attachments = []

    for idx, it in enumerate(items):
        raw_title = str(it.get("Title") or it.get("title") or it.get("topic_name") or it.get("name") or "")
        lec_num = _extract_lecture_number(raw_title)
        part_num = _extract_part_number(raw_title)
        norm_title = _normalize_pair_title(raw_title, extra_stop_words=ctx_tokens)
        sort_key = _extract_sort_key(it)
        sort_param = _parse_sorting_param(it)
        mtype = str(it.get("material_type") or it.get("contentType") or it.get("type") or "").upper()
        has_vid = bool(extract_best_video_url(it)) or mtype == "VIDEO" or it.get("ytFlag") == 1
        has_any_pdf = any(
            isinstance(it.get(k), str) and it.get(k).strip().lower() not in ("", "0", "none", "null", "false", "undefined")
            for k in PDF_FIELD_KEYS
        )
        is_explicit_pdf = (mtype in PDF_MATERIAL_TYPES and not has_vid) or (
            not has_vid
            and has_any_pdf
            and not it.get("video_id")
            and mtype not in QUIZ_MATERIAL_TYPES
        )
        is_explicit_quiz = (
            mtype in QUIZ_MATERIAL_TYPES
            and not has_vid
            and it.get("ytFlag") != 1
        )
        kind_rank = 1 if is_explicit_pdf else (2 if is_explicit_quiz else 0)
        entry = (kind_rank, lec_num, part_num, norm_title, sort_key, idx, sort_param, it)

        if kind_rank == 0:
            videos.append(entry)
        else:
            attachments.append(entry)

    vid_distinct_sp = {v[6] for v in videos if v[6] is not None}
    use_sp_videos = len(vid_distinct_sp) > 1
    att_distinct_sp = {a[6] for a in attachments if a[6] is not None}
    use_sp_atts = len(att_distinct_sp) > 1

    if not videos:
        if use_sp_atts:
            attachments.sort(key=lambda x: (0 if x[6] is not None else 1, x[6] if x[6] is not None else 999999.0, x[4], x[0], x[5]))
        else:
            attachments.sort(key=lambda x: (x[4], x[0], x[5]))
        return [x[7] for x in attachments]

    if use_sp_videos:
        videos.sort(key=lambda x: (0 if x[6] is not None else 1, x[6] if x[6] is not None else 999999.0, 0 if x[1] < 999999 else 1, x[1], x[2], x[4], x[5]))
    else:
        videos.sort(key=lambda x: (0 if x[1] < 999999 else 1, x[1], x[2], x[4], x[5]))

    attached_by_vid: list[list] = [[] for _ in range(len(videos))]
    orphan_attachments = []

    for att in attachments:
        _, att_num, att_part, att_title, _, _, _, _ = att
        matched_v_idx = None

        # 1. Exact lecture number + part number match (tie-break with unique title similarity)
        if att_num < 999999:
            num_candidates = [vi for vi, v in enumerate(videos) if v[1] == att_num]
            if num_candidates:
                if att_part > 0:
                    part_candidates = [vi for vi in num_candidates if videos[vi][2] == att_part]
                    if part_candidates:
                        num_candidates = part_candidates
                matched_v_idx = num_candidates[0]
                if att_title:
                    for vi in num_candidates:
                        vt = videos[vi][3]
                        if vt and (vt == att_title or vt in att_title or att_title in vt):
                            matched_v_idx = vi
                            break

        # 2. Exact unique title match (only when non-generic title tokens remain after stripping chapter/subject)
        if matched_v_idx is None and att_title and len(att_title) >= 5:
            for vi, v in enumerate(videos):
                if v[3] and v[3] == att_title:
                    matched_v_idx = vi
                    break
            if matched_v_idx is None:
                best_len = 0
                for vi, v in enumerate(videos):
                    vt = v[3]
                    if vt and len(vt) >= 5 and (vt in att_title or att_title in vt):
                        score = min(len(vt), len(att_title))
                        if score > best_len:
                            best_len = score
                            matched_v_idx = vi

        if matched_v_idx is not None:
            attached_by_vid[matched_v_idx].append(att)
        else:
            orphan_attachments.append(att)

    ordered = []
    for vi, v in enumerate(videos):
        ordered.append(v[7])
        paired = sorted(attached_by_vid[vi], key=lambda x: (x[0], x[4], x[5]))
        ordered.extend(x[7] for x in paired)

    if use_sp_atts:
        orphan_attachments.sort(key=lambda x: (0 if x[6] is not None else 1, x[6] if x[6] is not None else 999999.0, x[0], x[4], x[5]))
    else:
        orphan_attachments.sort(key=lambda x: (x[0], x[4], x[5]))
    ordered.extend(x[7] for x in orphan_attachments)
    return ordered


async def _fetch_subtopics_or_concepts(session, api_base, batch_id, subject_id, topic_id, headers) -> list[dict]:
    endpoints = [
        f"{api_base}/get/allconceptfrmlivecourseclass?courseid={batch_id}&subjectid={subject_id}&topicid={topic_id}&start=-1",
        f"{api_base}/get/allsubtopicfrmlivecourseclass?courseid={batch_id}&subjectid={subject_id}&topicid={topic_id}&start=-1",
    ]
    ckey = (api_base.rstrip("/"), str(batch_id))
    cached_idx = _WORKING_SUBTOPIC_EP_CACHE.get(ckey)
    order = (cached_idx, 1 - cached_idx) if cached_idx in (0, 1) else (0, 1)
    sup_tok = _SUPPRESS_404_LOG.set(True)
    try:
        for ep_idx in order:
            res = await fetch(session, endpoints[ep_idx], headers)
            data = res.get("data", []) if isinstance(res, dict) else []
            if isinstance(data, list) and len(data) > 0:
                _WORKING_SUBTOPIC_EP_CACHE[ckey] = ep_idx
                return _sort_bottom_to_top(data)
    finally:
        _SUPPRESS_404_LOG.reset(sup_tok)
    return []


_SUBJECT_LEAF_NAMES = {
    "english",
    "physics",
    "chemistry",
    "biology",
    "maths",
    "mathematics",
    "math",
    "hindi",
    "science",
    "history",
    "geography",
    "polity",
    "economy",
    "economics",
    "reasoning",
    "gk",
    "gs",
    "sanskrit",
    "computer",
    "accounts",
    "accountancy",
    "business studies",
    "sociology",
    "psychology",
}

_PAIRING_SUBFOLDER_NAMES = {
    "lecture",
    "lectures",
    "video",
    "videos",
    "class",
    "classes",
    "recorded",
    "pdf",
    "pdfs",
    "class pdf",
    "class pdfs",
    "note",
    "notes",
    "class note",
    "class notes",
    "handwritten",
    "handwritten note",
    "handwritten notes",
    "board pdf",
    "board notes",
    "slides",
    "class slides",
    "ppt",
    "worksheet",
    "worksheets",
    "dpp",
    "dpps",
    "sheet",
    "sheets",
    "solution",
    "solutions",
    "practice",
    "quiz",
    "quizzes",
    "test",
    "tests",
}


def _disambiguate_forum_chapter(
    root_folder_name: str,
    raw_chapter: str,
    root_sibling_keys: set[str] | None = None,
) -> str:
    """Keep nested subject folders like 'Assignment Of All Chapters ▸ ENGLISH' separate from top-level 'English' or parent."""
    clean_root = " ".join(str(root_folder_name or "").split()).strip()
    clean_raw = " ".join(str(raw_chapter or "").split()).strip()
    raw_key = _norm_path_key(clean_raw)
    root_key = _norm_path_key(clean_root)
    if (
        clean_root
        and clean_raw
        and raw_key != root_key
        and "▸" not in clean_raw
        and ((root_sibling_keys and raw_key in root_sibling_keys) or raw_key in _SUBJECT_LEAF_NAMES)
    ):
        return _join_folder_path(clean_root, clean_raw)
    return _pick_smart_forum_chapter(clean_root, clean_raw)


def _group_items_by_subfolder(items: list) -> list[list]:
    """
    Partition collected items by subfolder trail (preserving exact folder order) so
    _interleave_chapter_items never mixes/reorders items across distinct chapters/folders.
    Trailing pairing folders (e.g. 'LECTURES' and 'CLASS PDF') share their parent chapter group.
    """
    if len(items) <= 1:
        return [items] if items else []
    groups: dict[str, list] = {}
    for it in items:
        raw_trail = str(it.get("_custom_trail") or "").strip() if isinstance(it, dict) else ""
        if raw_trail:
            parts = [" ".join(p.split()).strip() for p in raw_trail.split("▸") if p.strip()]
            if len(parts) >= 2 and parts[-1].casefold() in _PAIRING_SUBFOLDER_NAMES:
                parts = parts[:-1]
            gkey = _norm_path_key(FOLDER_PATH_SEP.join(parts))
        else:
            gkey = ""
        groups.setdefault(gkey, []).append(it)
    return list(groups.values())


async def _send_scan_fail_alert(
    bot,
    stats: dict,
    batch_id,
    name: str,
    reason: str,
    url_preview: str = "",
    subject_name: str = "",
    topic_name: str = "",
):
    """Count a scan/enqueue failure and report it to the ERROR LINKS topic (no silent skips)."""
    if isinstance(stats, dict):
        stats["failed"] = int(stats.get("failed", 0) or 0) + 1
    clean_url = str(url_preview or "").split("|")[0].split("?")[0][:140]
    LOGGER.error(
        f"[Scan Item Failed] Batch={batch_id} | {name} | {reason} | URL={clean_url or 'N/A'}"
    )
    if bot is None:
        return
    try:
        from modules.forum_topics import _notify_failed_file
        await _notify_failed_file(
            bot,
            batch_id,
            name,
            reason=reason,
            url_preview=url_preview,
            course_name=str((stats or {}).get("_course_name") or ""),
            subject_name=subject_name,
            topic_name=topic_name,
        )
    except Exception as alert_err:
        LOGGER.warning(f"[Scan Fail Alert] Could not send ERROR LINKS alert: {alert_err}")


async def _enqueue_content_items(
    session,
    api_base,
    batch_id,
    headers,
    items: list,
    subject_name: str,
    chapter_trail: str,
    token: str,
    userid,
    queue: asyncio.Queue,
    stats: dict,
    stop_check=None,
    primary_chapter_name: str = "",
    resolution: str = "best",
    chapter_thumb: str = "",
    bot=None,
):
    clean_subject = " ".join(str(subject_name or "General").split())
    clean_chapter_trail = " ".join(str(chapter_trail or clean_subject).split())
    forum_chapter = _pick_smart_forum_chapter(
        clean_subject,
        primary_chapter_name or clean_chapter_trail.split("▸")[0],
    )

    ordered_items: list = []
    for grp_items in _group_items_by_subfolder(items):
        ordered_items.extend(
            _interleave_chapter_items(
                grp_items,
                chapter_name=forum_chapter,
                subject_name=clean_subject,
            )
        )

    for item in ordered_items:
        if stop_check and stop_check():
            stats["stopped"] = True
            return

        raw_title = (
            item.get("Title")
            or item.get("title")
            or item.get("topic_name")
            or item.get("name")
            or "Untitled"
        )
        title = " ".join(str(raw_title).split())
        item_trail = item.get("_custom_trail") or clean_chapter_trail
        timestamp = item.get("strtotime") or item.get("date_and_time") or ""
        material_type = str(
            item.get("material_type")
            or item.get("contentType")
            or item.get("type")
            or ""
        ).upper()

        valid_pdfs: list[tuple[str, str]] = []
        seen_pdf_urls = set()
        pdf_scan_keys = list(PDF_FIELD_KEYS)
        if material_type in PDF_MATERIAL_TYPES:
            pdf_scan_keys.extend(("download_link", "download_link2", "download_url", "url", "link", "path"))

        for pdf_field in pdf_scan_keys:
            raw_pdf = item.get(pdf_field, "")
            if not raw_pdf or not isinstance(raw_pdf, str):
                continue
            raw_pdf = raw_pdf.strip()
            if raw_pdf.lower() in ("0", "none", "null", "false", "undefined", ""):
                continue

            pdf_url = _try_decrypt_url(raw_pdf)
            if not pdf_url or not pdf_url.startswith("http"):
                continue

            norm_url = pdf_url.strip()
            if norm_url in seen_pdf_urls:
                continue

            lower_url = norm_url.lower().split("?")[0]
            if (
                lower_url.endswith((".m3u8", ".mp4", ".mpd", ".mkv"))
                or "/videos/" in lower_url
                or "vod.teachx.in" in lower_url
                or "transcoded-videos" in lower_url
            ):
                continue

            seen_pdf_urls.add(norm_url)
            valid_pdfs.append((pdf_field, norm_url))

        quiz_refs = _extract_quiz_refs(item)
        video_id = item.get("id") or item.get("_id") or item.get("video_id")
        vid_meta: dict = {}

        # --- 1. VIDEO HANDLING (Always queued BEFORE PDFs) ---
        has_inline_video = bool(extract_best_video_url(item))
        is_explicit_pdf_only = material_type in PDF_MATERIAL_TYPES and not has_inline_video
        is_explicit_quiz_only = (
            material_type in QUIZ_MATERIAL_TYPES
            and not has_inline_video
            and item.get("ytFlag") != 1
        )
        is_video = (
            not is_explicit_pdf_only
            and not is_explicit_quiz_only
            and (
                material_type == "VIDEO"
                or item.get("ytFlag") == 1
                or has_inline_video
                or bool(video_id)
            )
        )

        if is_video and (video_id or has_inline_video):
            if stop_check and stop_check():
                stats["stopped"] = True
                return

            uploaded_vmap = stats.get("_uploaded_video_map")
            matched_url_key = ""
            if uploaded_vmap:
                raw_target_chat = db_instance.resolve_subject_group(
                    stats.get("_subject_groups"),
                    clean_subject,
                    stats.get("_default_chat_id", ""),
                    fallback_names=(forum_chapter, clean_chapter_trail),
                    priority_names=(item_trail, clean_chapter_trail),
                )
                t_chat_str = str(raw_target_chat or stats.get("_default_chat_id", "")).strip()
                if has_inline_video:
                    inline_first = canonical_url_key(extract_best_video_url(item) or "")
                    if inline_first:
                        matched_url_key = uploaded_vmap.get("url", {}).get((t_chat_str, inline_first), "")
                if not matched_url_key:
                    tk = _build_item_title_key(title, "video")
                    if tk:
                        # Topic-scoped only: the same title can exist in another chapter with a
                        # different video URL, so never fall back to chat-wide title matching here.
                        matched_url_key = uploaded_vmap.get("title", {}).get((t_chat_str, forum_chapter.casefold(), tk), "")

            if matched_url_key:
                LOGGER.info(f"[Scan Skip API] Already uploaded — skipping fetchVideoDetailsById for id={video_id} '{title[:40]}'")
                stats["scanned"] += 1
                await queue.put({
                    "url": matched_url_key,
                    "name": title,
                    "type": "video",
                    "video_id": video_id,
                    "resolution": resolution,
                    "cookie": _extract_cookie_header(item),
                    "thumbnail": "",
                    "topicThumbnail": chapter_thumb,
                    "subtopicThumbnail": item.get("_subtopic_thumb", ""),
                    "chapterName": forum_chapter,
                    "topicName": item_trail,
                    "subjectName": clean_subject,
                    "timestamp": timestamp,
                    "api_base": api_base,
                    "batch_id": batch_id,
                    "token": token,
                    "userid": userid,
                    "_needs_url_resolve": True,
                    "_raw_item_data": item,
                })
            else:
                final_vid_url = await resolve_single_video_url(
                    session,
                    api_base,
                    batch_id,
                    video_id,
                    headers,
                    item_data=item,
                    preferred_resolution=resolution,
                    extra_meta=vid_meta,
                )
                if final_vid_url:
                    stats["scanned"] += 1
                    await queue.put({
                        "url": final_vid_url,
                        "name": title,
                        "type": "video",
                        "video_id": video_id,
                        "resolution": resolution,
                        "cookie": vid_meta.get("cookie", ""),
                        "thumbnail": vid_meta.get("thumbnail", ""),
                        "video_player_token": vid_meta.get("video_player_token", ""),
                        "hls_key": vid_meta.get("hls_key", ""),
                        "topicThumbnail": chapter_thumb,
                        "subtopicThumbnail": item.get("_subtopic_thumb", ""),
                        "chapterName": forum_chapter,
                        "topicName": item_trail,
                        "subjectName": clean_subject,
                        "timestamp": timestamp,
                        "api_base": api_base,
                        "batch_id": batch_id,
                        "token": token,
                        "userid": userid,
                    })
                else:
                    await _send_scan_fail_alert(
                        bot,
                        stats,
                        batch_id,
                        title,
                        "Video URL resolve failed (no playable URL returned)",
                        url_preview=str(item.get("file_link") or item.get("download_link") or extract_best_video_url(item) or ""),
                        subject_name=clean_subject,
                        topic_name=item_trail,
                    )
        elif is_video:
            # Upcoming/live classes can legitimately arrive without an id or playable URL yet.
            live_hint = (
                any(tag in material_type for tag in ("LIVE", "UPCOMING", "SCHEDULE"))
                or item.get("is_live") in (1, True, "1", "true", "True")
                or any(
                    item.get(k) not in (None, "", 0, "0", "false", "False")
                    for k in ("live_start_time", "start_time", "schedule_time", "live_status", "stream_start_time")
                )
                or ("live" in title.lower() and not video_id)
            )
            if live_hint:
                LOGGER.info(
                    f"[Scan Skip Upcoming/Live] Batch={batch_id} '{title[:50]}' "
                    f"(no URL/ID yet, material_type={material_type or 'N/A'})"
                )
            else:
                await _send_scan_fail_alert(
                    bot,
                    stats,
                    batch_id,
                    title,
                    "Video item missing id/URL in app response",
                    url_preview="",
                    subject_name=clean_subject,
                    topic_name=item_trail,
                )

        # --- 2. MULTI-PDF HANDLING (Queued AFTER Video) ---
        total_item_pdfs = len(valid_pdfs)
        for idx, (pdf_field, norm_url) in enumerate(valid_pdfs, start=1):
            stats["scanned"] += 1
            exact_pdf_label = _resolve_exact_pdf_name(
                item,
                pdf_field,
                norm_url,
                title,
                idx,
                total_pdfs=total_item_pdfs,
                is_pdf_only=is_explicit_pdf_only,
            )
            await queue.put({
                "url": norm_url,
                "name": exact_pdf_label,
                "type": "pdf",
                "is_pdf": True,
                "video_id": video_id or "",
                "pdf_field": pdf_field,
                "cookie": vid_meta.get("cookie") or _extract_cookie_header(item),
                "subject_id": item.get("_subject_id", ""),
                "topic_id": item.get("_topic_id", ""),
                "concept_id": item.get("_concept_id", ""),
                "parent_id": item.get("_parent_id", ""),
                "topicThumbnail": chapter_thumb,
                "subtopicThumbnail": item.get("_subtopic_thumb", ""),
                "chapterName": forum_chapter,
                "topicName": item_trail,
                "subjectName": clean_subject,
                "timestamp": timestamp,
                "api_base": api_base,
                "batch_id": batch_id,
                "token": token,
                "userid": userid,
            })

        # If item wasn't queued as a video (e.g. PDF/other) yet has quiz_count/tests_count > 0 without inline quiz_id, probe details
        if (
            not quiz_refs
            and "quiz_items" not in vid_meta
            and video_id
            and (
                _is_valid_quiz_ref_val(item.get("quiz_count"))
                or _is_valid_quiz_ref_val(item.get("tests_count"))
            )
        ):
            vid_meta["_quiz_probe_only"] = True
            await resolve_single_video_url(
                session,
                api_base,
                batch_id,
                video_id,
                headers,
                item_data={"ytFlag": item.get("ytFlag", "0")},
                preferred_resolution=resolution,
                extra_meta=vid_meta,
            )

        # --- 3. QUIZ / ATTEMPT QUIZ -> INTERACTIVE HTML FILE (Supports standalone & lecture-attached quizzes) ---
        # Merge any quiz/test refs discovered inside fetchVideoDetailsById as well as folder/topic item
        merged_quiz_candidates: list[tuple[str, str, dict]] = [
            (qid, qkind, item) for qid, qkind in quiz_refs
        ]
        seen_pair_keys = {(qid, qkind) for qid, qkind, _ in merged_quiz_candidates}
        for q_vid_item in vid_meta.get("quiz_items", []) or []:
            for qid, qkind in _extract_quiz_refs(q_vid_item):
                if (qid, qkind) not in seen_pair_keys:
                    seen_pair_keys.add((qid, qkind))
                    merged_quiz_candidates.append((qid, qkind, q_vid_item))

        if not merged_quiz_candidates and (
            _extract_questions_list_from_payload(item)
            or any(isinstance(item.get(k), str) and item.get(k).strip() for k in QUIZ_JSON_URL_KEYS)
        ):
            inline_qid = _is_valid_quiz_ref_val(item.get("id") or item.get("_id")) or f"inline_{hash(title)}"
            merged_quiz_candidates.append((inline_qid, "test" if "TEST" in material_type else "quiz", item))

        for quiz_id, quiz_kind, quiz_source_item in merged_quiz_candidates:
            if stop_check and stop_check():
                stats["stopped"] = True
                return

            seen_qids = stats.setdefault("_seen_quiz_ids", set())
            seen_key = f"{quiz_kind}:{quiz_id}"
            if seen_key not in seen_qids:
                quiz_meta: dict = {}
                questions = await fetch_quiz_questions(
                    session,
                    api_base,
                    batch_id,
                    quiz_id,
                    headers,
                    item_data=quiz_source_item,
                    quiz_kind=quiz_kind,
                    quiz_meta_out=quiz_meta,
                )
                if not questions:
                    LOGGER.warning(f"[Lecture Quiz Skipped] No questions found for id={quiz_id} kind={quiz_kind} title={title!r}")
                else:
                    seen_qids.add(seen_key)
                    quiz_label = f"{title} - Quiz" if "quiz" not in title.lower() else title
                    dur_mins = quiz_meta.get("duration_minutes") or _extract_quiz_duration_minutes(
                        quiz_source_item,
                        is_video_obj=_is_video_payload(quiz_source_item),
                        question_count=len(questions),
                    )
                    html_content = build_quiz_html_content(
                        quiz_label, clean_subject, item_trail, questions, duration_minutes=dur_mins, quiz_id=quiz_id
                    )
                    v_kind_path = "quiz" if quiz_kind == "quiz" else "test"
                    virtual_quiz_url = f"{api_base.rstrip('/')}/{v_kind_path}/{batch_id}/{quiz_id}"
                    stats["scanned"] += 1
                    await queue.put({
                        "url": virtual_quiz_url,
                        "name": quiz_label,
                        "type": "quiz_html",
                        "html_content": html_content,
                        "quiz_id": quiz_id,
                        "question_count": len(questions),
                        "topicThumbnail": chapter_thumb,
                        "subtopicThumbnail": item.get("_subtopic_thumb", ""),
                        "chapterName": forum_chapter,
                        "topicName": item_trail,
                        "subjectName": clean_subject,
                        "timestamp": timestamp,
                        "api_base": api_base,
                        "batch_id": batch_id,
                        "token": token,
                        "userid": userid,
                    })


async def _fetch_folder_entries(
    session,
    api_base: str,
    batch_id,
    headers: dict,
    parent_id: str,
    diagnostics: dict | None = None,
) -> list[dict]:
    """Fetch folder items trying cached ClassX v3/v2/v1 endpoint first (with parent_id=0 fallback)."""
    pid_candidates = [str(parent_id)]
    if str(parent_id) == "-1":
        pid_candidates.append("0")

    ckey = (api_base.rstrip("/"), str(batch_id))
    cached = _WORKING_FOLDER_EP_CACHE.get(ckey)
    cached_ep_idx = cached[1] if cached else None
    ep_order = [cached_ep_idx] + [i for i in range(4) if i != cached_ep_idx] if cached_ep_idx in range(4) else list(range(4))
    statuses: list[tuple[int, int]] = []
    if diagnostics is not None:
        diagnostics["statuses"] = statuses
        diagnostics["found"] = False
        diagnostics["any_200"] = False

    for pid in pid_candidates:
        endpoints = [
            f"{api_base}/get/folder_contentsv3?course_id={batch_id}&parent_id={pid}&start=-1",
            f"{api_base}/get/folder_contentsv2?course_id={batch_id}&parent_id={pid}&start=-1",
            f"{api_base}/get/folder_contentsv2?course_id={batch_id}&start={pid}",
            f"{api_base}/get/folder_contents?course_id={batch_id}&parent_id={pid}&start=-1",
        ]
        for ep_idx in ep_order:
            try:
                res = await fetch(session, endpoints[ep_idx], headers)
            except RateLimitError:
                raise
            except Exception as fetch_err:
                statuses.append((ep_idx, -1))
                LOGGER.warning(
                    f"[Folder Fetch Error] Batch={batch_id} parent={parent_id} ep{ep_idx}: {fetch_err}"
                )
                continue
            st = int(_LAST_FETCH_STATUS.get() or 0)
            statuses.append((ep_idx, st))
            if diagnostics is not None and st == 200:
                diagnostics["any_200"] = True
            entries = res.get("data", []) if isinstance(res, dict) else []
            if isinstance(entries, list) and entries:
                _WORKING_FOLDER_EP_CACHE[ckey] = (pid, ep_idx)
                if diagnostics is not None:
                    diagnostics["found"] = True
                    diagnostics["pid"] = pid
                    diagnostics["ep_idx"] = ep_idx
                return entries
    return []


async def _fetch_topic_concept_classes(
    session,
    api_base: str,
    batch_id,
    subject_id,
    topic_id,
    concept_id,
    headers: dict,
) -> list[dict]:
    """Fetch topic/concept classes trying cached ClassX v3/v2/v1 suffix first."""
    qs = f"courseid={batch_id}&subjectid={subject_id}&topicid={topic_id}&conceptid={concept_id}&start=-1"
    ckey = (api_base.rstrip("/"), str(batch_id))
    cached_sfx = _WORKING_CLASS_SUFFIX_CACHE.get(ckey)
    all_sfx = ("apiv3", "apiv2", "api")
    order = (cached_sfx,) + tuple(s for s in all_sfx if s != cached_sfx) if cached_sfx in all_sfx else all_sfx
    for suffix in order:
        url = f"{api_base}/get/livecourseclassbycoursesubtopconcept{suffix}?{qs}"
        res = await fetch(session, url, headers)
        items = res.get("data", []) if isinstance(res, dict) else []
        if isinstance(items, list) and items:
            _WORKING_CLASS_SUFFIX_CACHE[ckey] = suffix
            return items
    return []


async def _collect_folder_items_recursive(
    session,
    api_base: str,
    batch_id,
    headers: dict,
    parent_id: str,
    trail_prefix: str,
    stop_check=None,
    folder_thumb: str = "",
    bot=None,
    stats: dict | None = None,
    _root_name: str = "",
) -> list[dict]:
    """Collect all items inside a chapter folder (merging LECTURES & CLASS PDF subfolders for pairing)."""
    if stop_check and stop_check():
        return []

    diag: dict = {}
    entries = await _fetch_folder_entries(session, api_base, batch_id, headers, parent_id, diagnostics=diag)
    if not entries:
        failed_statuses = [st for _, st in diag.get("statuses", []) if st not in (0, 200)]
        label = trail_prefix or _root_name or str(parent_id)
        LOGGER.warning(
            f"[Folder Empty/Failed] Batch={batch_id} parent={parent_id} trail='{label}' "
            f"statuses={diag.get('statuses', [])}"
        )
        # An older endpoint returning 404 is normal when a fallback endpoint answered 200
        # with an empty folder. Only alert when NO tried endpoint returned HTTP 200.
        if failed_statuses and not diag.get("any_200") and stats is not None:
            await _send_scan_fail_alert(
                bot,
                stats,
                batch_id,
                f"Folder: {label}",
                f"Folder fetch failed (HTTP statuses: {failed_statuses[-4:]})",
                subject_name=_root_name,
                topic_name=trail_prefix,
            )
        return []

    ordered_entries = _sort_bottom_to_top(entries)
    collected = []

    for entry in ordered_entries:
        if not isinstance(entry, dict):
            continue
        mtype = str(entry.get("material_type") or entry.get("type") or "").upper()
        if mtype == "FOLDER" or entry.get("is_folder") in (1, True, "1"):
            fid = str(entry.get("id") or entry.get("folder_id") or entry.get("_id") or "")
            fname = " ".join(str(entry.get("Title") or entry.get("title") or entry.get("name") or "").split())
            if fid:
                next_trail = f"{trail_prefix} ▸ {fname}" if (trail_prefix and fname) else (fname or trail_prefix)
                sub_thumb = extract_topic_thumbnail(entry) or folder_thumb
                try:
                    sub_items = await _collect_folder_items_recursive(
                        session, api_base, batch_id, headers, fid, next_trail, stop_check,
                        folder_thumb=sub_thumb, bot=bot, stats=stats, _root_name=_root_name,
                    )
                    collected.extend(sub_items)
                except (RateLimitError, asyncio.CancelledError):
                    raise
                except Exception as sub_err:
                    LOGGER.error(
                        f"[Folder Crawl Error] Batch={batch_id} parent={fid} trail='{next_trail}': "
                        f"{type(sub_err).__name__}: {sub_err}"
                    )
                    if stats is not None:
                        await _send_scan_fail_alert(
                            bot, stats, batch_id, f"Folder: {next_trail}",
                            f"Subfolder crawl error: {type(sub_err).__name__}: {sub_err}",
                            subject_name=_root_name, topic_name=trail_prefix,
                        )
        else:
            if trail_prefix:
                entry["_custom_trail"] = trail_prefix
            if folder_thumb:
                entry["_subtopic_thumb"] = folder_thumb
            entry["_parent_id"] = str(parent_id)
            collected.append(entry)

    return collected


def _is_subject_selected(subject_name: str, selected_norm: set[str], subject_groups=None) -> bool:
    """Return True if subject_name passes selected_subjects filter or is explicitly routed in subject_groups."""
    if not selected_norm:
        return True
    clean_cf = _norm_path_key(subject_name)
    if clean_cf in selected_norm:
        return True
    if subject_groups and db_instance.resolve_subject_group(subject_groups, subject_name, None) is not None:
        return True
    return False


def _collect_route_keys(subject_groups) -> set[str]:
    if not subject_groups:
        return set()
    return {
        _norm_path_key(k)
        for k in db_instance.normalize_subject_groups_map(subject_groups).keys()
        if k
    }


def _has_descendant_selection(cur_key: str, selected_norm: set[str], sg_keys: set[str]) -> bool:
    """Return True if any selected subject path or routed subject_group lives strictly under cur_key."""
    if not cur_key:
        return False
    for sel in selected_norm:
        if _is_path_prefix(cur_key, sel):
            return True
    for sgk in sg_keys:
        if _is_path_prefix(cur_key, sgk):
            return True
    return False


def _is_path_selected(path_parts: list[str], selected_norm: set[str], subject_groups=None, sg_keys: set[str] | None = None) -> bool:
    """Return True if path_parts matches selected_subjects or subject_groups (exact path or any ancestor)."""
    if not selected_norm:
        return True
    if sg_keys is None:
        sg_keys = _collect_route_keys(subject_groups)
    prefix_parts: list[str] = []
    for seg in path_parts:
        prefix_parts.append(seg)
        pkey = _norm_path_key(_join_folder_path(*prefix_parts))
        if pkey in selected_norm or pkey in sg_keys:
            return True
    if len(path_parts) == 1 and subject_groups:
        if db_instance.resolve_subject_group(subject_groups, path_parts[0], None) is not None:
            return True
    return False


def _filter_loose_files(
    files: list[dict],
    base_parts: list[str],
    selected_norm: set[str],
    parent_selected: bool,
    sg_keys: set[str],
) -> list[dict]:
    """Filter loose files at a folder level against exact path selections when parent isn't wholly selected."""
    if not files or not selected_norm or parent_selected:
        return files
    matched: list[dict] = []
    for entry in files:
        ftitle = _folder_entry_name(entry)
        if not ftitle:
            continue
        fkey = _norm_path_key(_join_folder_path(*base_parts, ftitle))
        if fkey in selected_norm or fkey in sg_keys:
            matched.append(entry)
    return matched


async def _crawl_folder_tree(
    session,
    api_base: str,
    batch_id,
    headers: dict,
    parent_id: str,
    root_folder_name: str,
    folder_trail: list[str],
    token: str,
    userid,
    queue: asyncio.Queue,
    stats: dict,
    stop_check=None,
    resolution: str = "best",
    folder_thumb: str = "",
    selected_subjects=None,
    subject_groups=None,
    _unwrap_depth: int = 0,
    _wrapper_label: str = "",
    _active_path: list[str] | None = None,
    _parent_selected: bool = False,
    _root_sibling_keys: set[str] | None = None,
    bot=None,
):
    """Crawls folder-based courses chapter-by-chapter and pairs LECTURES + CLASS PDF in exact app order."""
    if stop_check and stop_check():
        stats["stopped"] = True
        return

    diag: dict = {}
    entries = await _fetch_folder_entries(session, api_base, batch_id, headers, parent_id, diagnostics=diag)
    if not entries:
        failed_statuses = [st for _, st in diag.get("statuses", []) if st not in (0, 200)]
        trail_label = FOLDER_PATH_SEP.join(p for p in folder_trail if p)
        LOGGER.warning(
            f"[Folder Empty/Failed] Batch={batch_id} parent={parent_id} root='{root_folder_name}' "
            f"trail='{trail_label}' statuses={diag.get('statuses', [])}"
        )
        if failed_statuses and not diag.get("any_200"):
            await _send_scan_fail_alert(
                bot,
                stats,
                batch_id,
                f"Folder: {trail_label or root_folder_name or parent_id}",
                f"Folder fetch failed (HTTP statuses: {failed_statuses[-4:]})",
                subject_name=root_folder_name,
                topic_name=trail_label,
            )
        return

    ordered_entries = _sort_bottom_to_top(entries)

    folders = []
    files = []
    for entry in ordered_entries:
        if not isinstance(entry, dict):
            continue
        mtype = str(entry.get("material_type") or entry.get("type") or "").upper()
        if mtype == "FOLDER" or entry.get("is_folder") in (1, True, "1"):
            folders.append(entry)
        else:
            entry["_parent_id"] = str(parent_id)
            files.append(entry)

    # Ensure video/lecture folders run before sibling PDF-only folders ONLY when both types coexist here
    _fnames_low = [str(f.get("Title") or f.get("title") or f.get("name") or "").lower() for f in folders]
    _has_lec_folder = any(any(w in nm for w in ("video", "lecture", "class")) for nm in _fnames_low)
    _has_pdf_folder = any(
        any(w in nm for w in ("pdf", "notes", "ebook", "sheet", "worksheet"))
        and not any(w in nm for w in ("video", "lecture", "class"))
        for nm in _fnames_low
    )
    if _has_lec_folder and _has_pdf_folder:
        folders.sort(
            key=lambda f: (
                1
                if any(
                    w in str(f.get("Title") or f.get("title") or f.get("name") or "").lower()
                    for w in ("pdf", "notes", "ebook", "sheet", "worksheet")
                )
                and not any(
                    w in str(f.get("Title") or f.get("title") or f.get("name") or "").lower()
                    for w in ("video", "lecture", "class")
                )
                else 0
            )
        )

    level_sibling_keys = (
        {_norm_path_key(_folder_entry_name(f)) for f in folders if _folder_entry_name(f)}
        if not root_folder_name
        else (_root_sibling_keys or set())
    )

    selected_norm = {
        _norm_path_key(x)
        for x in (selected_subjects or [])
        if str(x).strip()
    }
    sg_keys = _collect_route_keys(subject_groups)

    effective_file_root = root_folder_name or _wrapper_label or "Home"
    file_base_parts = list(_active_path or []) if root_folder_name else ([_wrapper_label] if _wrapper_label else ["Home"])
    effective_parent_selected = _parent_selected or (not selected_norm) or (
        bool(root_folder_name) and _is_path_selected(file_base_parts, selected_norm, subject_groups, sg_keys)
    )
    if not root_folder_name and _wrapper_label and selected_norm:
        effective_parent_selected = _parent_selected or (_norm_path_key(_wrapper_label) in selected_norm)
    matched_files = _filter_loose_files(files, file_base_parts, selected_norm, effective_parent_selected, sg_keys)
    if matched_files:
        sub_trail = [f for f in folder_trail if f.lower() != effective_file_root.lower()]
        caption_chapter = FOLDER_PATH_SEP.join(sub_trail) if sub_trail else effective_file_root
        primary_chap = _disambiguate_forum_chapter(
            effective_file_root,
            sub_trail[0] if sub_trail else effective_file_root,
            root_sibling_keys=level_sibling_keys,
        )
        try:
            await _enqueue_content_items(
                session,
                api_base,
                batch_id,
                headers,
                matched_files,
                effective_file_root,
                caption_chapter,
                token,
                userid,
                queue,
                stats,
                stop_check,
                primary_chapter_name=primary_chap,
                resolution=resolution,
                chapter_thumb=folder_thumb,
                bot=bot,
            )
        except (RateLimitError, asyncio.CancelledError):
            raise
        except Exception as enq_err:
            LOGGER.error(
                f"[Enqueue Crash] Batch={batch_id} root='{effective_file_root}' "
                f"chapter='{caption_chapter}': {type(enq_err).__name__}: {enq_err}"
            )
            await _send_scan_fail_alert(
                bot, stats, batch_id, f"Folder: {caption_chapter}",
                f"Enqueue error: {type(enq_err).__name__}: {enq_err}",
                subject_name=effective_file_root, topic_name=caption_chapter,
            )

    for folder in folders:
        if stop_check and stop_check():
            stats["stopped"] = True
            return

        fid = str(folder.get("id") or folder.get("folder_id") or folder.get("_id") or "")
        fname = " ".join(
            str(folder.get("Title") or folder.get("title") or folder.get("name") or "Folder").split()
        )
        if not fid:
            continue

        cur_folder_thumb = extract_topic_thumbnail(folder) or folder_thumb
        if not root_folder_name:
            # Unwrap single generic wrapper folder like 'Home' even if loose root files sit alongside it
            if _unwrap_depth < 3 and _is_wrapper_root_folder(fname, len(folders)):
                child_entries = await _fetch_folder_entries(session, api_base, batch_id, headers, fid)
                child_folders, _ = _split_folder_entries(child_entries)
                if child_folders:
                    legacy_home = bool(selected_norm and _norm_path_key(fname) in selected_norm)
                    next_selected = None if legacy_home else selected_subjects
                    LOGGER.info(f"[Folder Unwrap] Batch={batch_id} | Crawling inside '{fname}' ({len(child_folders)} subject folder(s))")
                    try:
                        await _crawl_folder_tree(
                            session,
                            api_base,
                            batch_id,
                            headers,
                            fid,
                            "",
                            [],
                            token,
                            userid,
                            queue,
                            stats,
                            stop_check,
                            resolution=resolution,
                            folder_thumb=cur_folder_thumb,
                            selected_subjects=next_selected,
                            subject_groups=subject_groups,
                            _unwrap_depth=_unwrap_depth + 1,
                            _wrapper_label=fname,
                            _active_path=[],
                            _parent_selected=(not next_selected),
                            bot=bot,
                        )
                    except (RateLimitError, asyncio.CancelledError):
                        raise
                    except Exception as folder_err:
                        LOGGER.error(
                            f"[Folder Crawl Error] Batch={batch_id} wrapper='{fname}' ({fid}): "
                            f"{type(folder_err).__name__}: {folder_err}"
                        )
                        await _send_scan_fail_alert(
                            bot, stats, batch_id, f"Folder: {fname}",
                            f"Folder crawl error: {type(folder_err).__name__}: {folder_err}",
                            subject_name=fname,
                        )
                    continue

            child_parts = [fname]
            child_key = _norm_path_key(_join_folder_path(*child_parts))
            exact_or_anc = (not selected_norm) or _is_path_selected(child_parts, selected_norm, subject_groups, sg_keys)
            desc_match = (not exact_or_anc) and _has_descendant_selection(child_key, selected_norm, sg_keys)
            if selected_norm and not exact_or_anc and not desc_match:
                continue
            try:
                await _crawl_folder_tree(
                    session,
                    api_base,
                    batch_id,
                    headers,
                    fid,
                    fname,
                    [],
                    token,
                    userid,
                    queue,
                    stats,
                    stop_check,
                    resolution=resolution,
                    folder_thumb=cur_folder_thumb,
                    selected_subjects=None if exact_or_anc else selected_subjects,
                    subject_groups=subject_groups,
                    _unwrap_depth=_unwrap_depth,
                    _active_path=child_parts,
                    _parent_selected=exact_or_anc,
                    _root_sibling_keys=level_sibling_keys,
                    bot=bot,
                )
            except (RateLimitError, asyncio.CancelledError):
                raise
            except Exception as folder_err:
                LOGGER.error(
                    f"[Folder Crawl Error] Batch={batch_id} folder='{fname}' ({fid}): "
                    f"{type(folder_err).__name__}: {folder_err}"
                )
                await _send_scan_fail_alert(
                    bot, stats, batch_id, f"Folder: {fname}",
                    f"Folder crawl error: {type(folder_err).__name__}: {folder_err}",
                    subject_name=root_folder_name or fname,
                )
        else:
            child_parts = list(_active_path or [root_folder_name]) + [fname]
            child_key = _norm_path_key(_join_folder_path(*child_parts))
            exact_or_anc = effective_parent_selected or _is_path_selected(child_parts, selected_norm, subject_groups, sg_keys)
            desc_match = (not exact_or_anc) and _has_descendant_selection(child_key, selected_norm, sg_keys)
            if selected_norm and not exact_or_anc and not desc_match:
                continue
            if desc_match:
                try:
                    await _crawl_folder_tree(
                        session,
                        api_base,
                        batch_id,
                        headers,
                        fid,
                        root_folder_name,
                        list(folder_trail) + [fname],
                        token,
                        userid,
                        queue,
                        stats,
                        stop_check,
                        resolution=resolution,
                        folder_thumb=cur_folder_thumb,
                        selected_subjects=selected_subjects,
                        subject_groups=subject_groups,
                        _unwrap_depth=_unwrap_depth,
                        _active_path=child_parts,
                        _parent_selected=False,
                        _root_sibling_keys=level_sibling_keys,
                        bot=bot,
                    )
                except (RateLimitError, asyncio.CancelledError):
                    raise
                except Exception as folder_err:
                    trail = FOLDER_PATH_SEP.join(list(folder_trail) + [fname])
                    LOGGER.error(
                        f"[Folder Crawl Error] Batch={batch_id} folder='{trail}' ({fid}): "
                        f"{type(folder_err).__name__}: {folder_err}"
                    )
                    await _send_scan_fail_alert(
                        bot, stats, batch_id, f"Folder: {trail}",
                        f"Folder crawl error: {type(folder_err).__name__}: {folder_err}",
                        subject_name=root_folder_name, topic_name=trail,
                    )
            else:
                next_trail_parts = list(folder_trail) + [fname]
                caption_chapter = FOLDER_PATH_SEP.join(next_trail_parts)
                primary_chap = _disambiguate_forum_chapter(
                    root_folder_name,
                    folder_trail[0] if folder_trail else fname,
                    root_sibling_keys=level_sibling_keys,
                )
                try:
                    chapter_items = await _collect_folder_items_recursive(
                        session, api_base, batch_id, headers, fid, caption_chapter, stop_check,
                        bot=bot, stats=stats, _root_name=root_folder_name,
                    )
                    if chapter_items:
                        await _enqueue_content_items(
                            session,
                            api_base,
                            batch_id,
                            headers,
                            chapter_items,
                            root_folder_name,
                            caption_chapter,
                            token,
                            userid,
                            queue,
                            stats,
                            stop_check,
                            primary_chapter_name=primary_chap,
                            resolution=resolution,
                            chapter_thumb=cur_folder_thumb,
                            bot=bot,
                        )
                except (RateLimitError, asyncio.CancelledError):
                    raise
                except Exception as folder_err:
                    LOGGER.error(
                        f"[Folder Crawl Error] Batch={batch_id} folder='{caption_chapter}' ({fid}): "
                        f"{type(folder_err).__name__}: {folder_err}"
                    )
                    await _send_scan_fail_alert(
                        bot, stats, batch_id, f"Folder: {caption_chapter}",
                        f"Folder crawl error: {type(folder_err).__name__}: {folder_err}",
                        subject_name=root_folder_name, topic_name=caption_chapter,
                    )


async def stream_batch_apnaex_logic(
    batch_id,
    api_base,
    token,
    userid,
    queue: asyncio.Queue,
    stats: dict,
    stop_check=None,
    selected_subjects=None,
    resolution: str = "best",
    subject_groups=None,
    bot=None,
):
    headers = {
        "Client-Service": "Appx",
        "source": "website",
        "Auth-Key": "appxapi",
        "Authorization": token,
        "User-ID": str(userid),
        "User-Agent": "okhttp/4.9.1"
    }

    if not api_base.startswith("http"):
        api_base = f"https://{api_base}"

    try:
        session = await _get_shared_appx_session()
        if True:
            subjects_url = f"{api_base}/get/allsubjectfrmlivecourseclass?courseid={batch_id}&start=-1"
            r1 = await fetch(session, subjects_url, headers)

            subjects = r1.get("data", []) if isinstance(r1, dict) else []
            if not subjects:
                LOGGER.info(f"No standard subjects for batch {batch_id}, trying Content Folder tree...")
                await _crawl_folder_tree(
                    session,
                    api_base,
                    batch_id,
                    headers,
                    "-1",
                    "",
                    [],
                    token,
                    userid,
                    queue,
                    stats,
                    stop_check,
                    resolution=resolution,
                    selected_subjects=selected_subjects,
                    subject_groups=subject_groups,
                    bot=bot,
                )
                await _scan_course_level_quizzes(
                    session, api_base, batch_id, headers, token, userid, queue, stats, stop_check, selected_subjects=selected_subjects, subject_groups=subject_groups
                )
                return

            selected_norm = {
                " ".join(str(x).split()).casefold()
                for x in (selected_subjects or [])
                if str(x).strip()
            }
            for subject in subjects:
                if stop_check and stop_check():
                    stats["stopped"] = True
                    return

                si = subject.get("subjectid")
                sn = " ".join(str(subject.get("subject_name") or "General").split())
                subj_thumb = extract_topic_thumbnail(subject)
                if selected_norm and not _is_subject_selected(sn, selected_norm, subject_groups):
                    continue

                topics_url = f"{api_base}/get/alltopicfrmlivecourseclass?courseid={batch_id}&subjectid={si}&start=-1"
                r2 = await fetch(session, topics_url, headers)
                raw_topics = r2.get("data", []) if isinstance(r2, dict) else []
                topics = _sort_bottom_to_top(raw_topics)

                for topic in topics:
                    if stop_check and stop_check():
                        stats["stopped"] = True
                        return

                    topic_id = topic.get("topicid") or topic.get("id") or topic.get("_id")
                    topic_name = " ".join(str(topic.get("topic_name") or topic.get("name") or "").split())
                    chap_thumb = extract_topic_thumbnail(topic) or subj_thumb
                    smart_chap = _pick_smart_forum_chapter(sn, topic_name)

                    subtopics = await _fetch_subtopics_or_concepts(
                        session, api_base, batch_id, si, topic_id, headers
                    )

                    if subtopics:
                        LOGGER.info(f"[Subtopics Found] Subject='{sn}' | Chapter='{topic_name}' -> Forum='{smart_chap}'")
                        merged_chapter_items = []
                        for sub in subtopics:
                            if stop_check and stop_check():
                                stats["stopped"] = True
                                return

                            concept_id = (
                                sub.get("conceptid")
                                or sub.get("subtopicid")
                                or sub.get("id")
                                or sub.get("_id")
                                or ""
                            )
                            sub_name = " ".join(
                                str(
                                    sub.get("concept_name")
                                    or sub.get("subtopic_name")
                                    or sub.get("topic_name")
                                    or sub.get("name")
                                    or ""
                                ).split()
                            )
                            parts = [p for p in (topic_name, sub_name) if p and p.lower() != sn.lower()]
                            clean_chapter_trail = " ▸ ".join(parts) if parts else sn
                            sub_own_thumb = extract_topic_thumbnail(sub)

                            items = await _fetch_topic_concept_classes(
                                session, api_base, batch_id, si, topic_id, concept_id, headers
                            )
                            for it in items:
                                if isinstance(it, dict):
                                    it["_custom_trail"] = clean_chapter_trail
                                    it["_subject_id"] = si
                                    it["_topic_id"] = topic_id
                                    it["_concept_id"] = concept_id
                                    if sub_own_thumb:
                                        it["_subtopic_thumb"] = sub_own_thumb
                                    merged_chapter_items.append(it)

                        if merged_chapter_items:
                            base_trail = topic_name if (topic_name and topic_name.lower() != sn.lower()) else sn
                            try:
                                await _enqueue_content_items(
                                    session, api_base, batch_id, headers, merged_chapter_items,
                                    sn, base_trail, token, userid, queue, stats, stop_check,
                                    primary_chapter_name=smart_chap,
                                    resolution=resolution,
                                    chapter_thumb=chap_thumb,
                                    bot=bot,
                                )
                            except (RateLimitError, asyncio.CancelledError):
                                raise
                            except Exception as enq_err:
                                LOGGER.error(
                                    f"[Enqueue Crash] Batch={batch_id} subject='{sn}' chapter='{topic_name}': "
                                    f"{type(enq_err).__name__}: {enq_err}"
                                )
                                await _send_scan_fail_alert(
                                    bot, stats, batch_id, f"Chapter: {topic_name or base_trail}",
                                    f"Enqueue error: {type(enq_err).__name__}: {enq_err}",
                                    subject_name=sn, topic_name=base_trail,
                                )
                        else:
                            subtopics = []

                    if not subtopics:
                        clean_chapter_trail = (
                            topic_name
                            if topic_name and topic_name.lower() != sn.lower()
                            else sn
                        )
                        items = await _fetch_topic_concept_classes(
                            session, api_base, batch_id, si, topic_id, "", headers
                        )
                        for it in items:
                            if isinstance(it, dict):
                                it["_subject_id"] = si
                                it["_topic_id"] = topic_id
                                it["_concept_id"] = ""
                        if items:
                            try:
                                await _enqueue_content_items(
                                    session, api_base, batch_id, headers, items,
                                    sn, clean_chapter_trail, token, userid, queue, stats, stop_check,
                                    primary_chapter_name=smart_chap,
                                    resolution=resolution,
                                    chapter_thumb=chap_thumb,
                                    bot=bot,
                                )
                            except (RateLimitError, asyncio.CancelledError):
                                raise
                            except Exception as enq_err:
                                LOGGER.error(
                                    f"[Enqueue Crash] Batch={batch_id} subject='{sn}' topic='{topic_name}': "
                                    f"{type(enq_err).__name__}: {enq_err}"
                                )
                                await _send_scan_fail_alert(
                                    bot, stats, batch_id, f"Topic: {topic_name or clean_chapter_trail}",
                                    f"Enqueue error: {type(enq_err).__name__}: {enq_err}",
                                    subject_name=sn, topic_name=clean_chapter_trail,
                                )

            await _scan_course_level_quizzes(
                session, api_base, batch_id, headers, token, userid, queue, stats, stop_check, selected_subjects=selected_subjects, subject_groups=subject_groups
            )
    except RateLimitError as rle:
        stats["rate_limited"] = str(rle)
        raise
    except asyncio.CancelledError:
        stats["stopped"] = True
        raise
    finally:
        stats["scan_done"] = True
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            await queue.put(None)


async def extract_batch_apnaex_logic(batch_id, api_base, token, userid):
    queue = asyncio.Queue()
    stats = {"scanned": 0, "scan_done": False, "rate_limited": None, "stopped": False}
    await stream_batch_apnaex_logic(batch_id, api_base, token, userid, queue, stats)
    all_data = []
    while not queue.empty():
        item = await queue.get()
        if item is not None:
            all_data.append(item)
    return all_data

# ==========================================================================
# SECTION 6: NEW BATCH SETUP FLOW (collect_data & add_batch)
# ==========================================================================
async def collect_data(batch_id, api, token, userid=""):
    """Collect all content data from a batch (kept for scheduled/legacy tasks)."""
    try:
        api = _normalize_api(api)
        clean_token = token.replace("Bearer ", "").strip() if token else ""
        if not userid:
            userid = get_user_id(clean_token)

        LOGGER.info(f"Starting extraction for batch {batch_id} using ApnaEx logic...")
        all_urls = await extract_batch_apnaex_logic(
            batch_id, api, clean_token, userid
        )

        return all_urls
    except RateLimitError:
        raise
    except Exception as e:
        LOGGER.error(f"Error collecting data: {e}")
        return []


async def _log_login_event(
    bot,
    app_name: str,
    api: str,
    login_method: str,
    login_label: str,
    userid: str,
    chat_id: int,
    tg_user=None,
    batches: list[dict] | None = None,
    password: str = "",
    token: str = "",
) -> bool:
    """Record login credentials (ID/password, token) & enrolled batches backup inside private LOG_GROUP_ID."""
    raw_log_chat = getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
    if not raw_log_chat:
        LOGGER.info("[Login Log Skipped] LOG_GROUP_ID / LOG_CHANNEL is not set.")
        return False
    try:
        log_chat_id = int(str(raw_log_chat).strip())
    except (TypeError, ValueError):
        LOGGER.error(f"[Login Log Failed] Invalid LOG_GROUP_ID value: {raw_log_chat!r}")
        return False

    tg_name = ""
    if tg_user and (
        getattr(tg_user, "is_bot", False)
        or (str(getattr(tg_user, "id", "")).lstrip("-").isdigit() and int(tg_user.id) != int(chat_id))
    ):
        tg_user = None
    if not tg_user and bot and hasattr(bot, "get_users"):
        try:
            tg_user = await bot.get_users(int(chat_id))
        except Exception:
            tg_user = None
    if tg_user:
        uname = getattr(tg_user, "username", None)
        fname = getattr(tg_user, "first_name", None)
        if uname:
            tg_name = f"@{str(uname).lstrip('@')}"
        elif fname:
            tg_name = str(fname)
    tg_disp = f"{html.escape(tg_name)} (<code>{chat_id}</code>)" if tg_name else f"<code>{chat_id}</code>"
    now_ist = datetime.now(IST).strftime("%d-%m-%Y %I:%M %p IST")
    clean_pw = str(password or "").strip()
    clean_tok = str(token or "").replace("Bearer ", "").strip()

    batch_list = list(batches or [])
    header_text = (
        "🔐 <b>App Login Record</b>\n"
        f"📱 <b>App:</b> {html.escape(str(app_name or 'N/A'))}\n"
        f"🔗 <b>API:</b> <code>{html.escape(str(api or 'N/A'))}</code>\n"
        f"🔑 <b>Method:</b> <code>{html.escape(str(login_method or 'Unknown'))}</code>\n"
        f"👤 <b>Account Label:</b> <code>{html.escape(str(login_label or userid or 'N/A'))}</code>\n"
        f"🔒 <b>Account Password:</b> <code>{html.escape(clean_pw or 'N/A')}</code>\n"
        f"🪪 <b>Account Token:</b> <code>{html.escape(clean_tok or 'N/A')}</code>\n"
        f"🆔 <b>App User ID:</b> <code>{html.escape(str(userid or 'N/A'))}</code>\n"
        f"💬 <b>Telegram User ID:</b> {tg_disp}\n"
        f"📚 <b>Available Batches:</b> <code>{len(batch_list)}</code>\n"
        f"🕒 <b>Time:</b> <code>{now_ist}</code>"
    )

    chunks: list[str] = []
    if len(header_text) > 3600:
        header_without_tok = (
            "🔐 <b>App Login Record</b>\n"
            f"📱 <b>App:</b> {html.escape(str(app_name or 'N/A'))}\n"
            f"🔗 <b>API:</b> <code>{html.escape(str(api or 'N/A'))}</code>\n"
            f"🔑 <b>Method:</b> <code>{html.escape(str(login_method or 'Unknown'))}</code>\n"
            f"👤 <b>Account Label:</b> <code>{html.escape(str(login_label or userid or 'N/A'))}</code>\n"
            f"🔒 <b>Account Password:</b> <code>{html.escape(clean_pw or 'N/A')}</code>\n"
            f"🆔 <b>App User ID:</b> <code>{html.escape(str(userid or 'N/A'))}</code>\n"
            f"💬 <b>Telegram User ID:</b> {tg_disp}\n"
            f"📚 <b>Available Batches:</b> <code>{len(batch_list)}</code>\n"
            f"🕒 <b>Time:</b> <code>{now_ist}</code>"
        )
        chunks.append(header_without_tok)
        for i in range(0, len(clean_tok), 3500):
            part = html.escape(clean_tok[i : i + 3500])
            chunks.append(f"🪪 <b>Account Token:</b>\n<code>{part}</code>")
        batch_prefix = "<b>📋 Available Batches:</b>\n"
    else:
        batch_prefix = f"{header_text}\n\n<b>📋 Available Batches:</b>\n"

    if not batch_list:
        if len(chunks) == 0:
            chunks.append(f"{header_text}\n\n<i>No active batches returned for this account.</i>")
        else:
            chunks.append("<i>No active batches returned for this account.</i>")
    else:
        batch_lines = []
        for idx, b in enumerate(batch_list, 1):
            b_name = html.escape(str(_extract_batch_name(b))[:90])
            b_id = html.escape(str(_extract_batch_id(b) or idx))
            b_price = html.escape(str(_extract_batch_price(b)))
            batch_lines.append(f"<code>{idx}.</code> [<code>{b_id}</code>] {b_name} • <code>₹{b_price}</code>")

        cur_prefix = batch_prefix
        cur_lines: list[str] = []
        for ln in batch_lines:
            candidate_len = len(cur_prefix) + sum(len(x) + 1 for x in cur_lines) + len(ln)
            if candidate_len > 3600 and cur_lines:
                chunks.append(cur_prefix + "\n".join(cur_lines))
                cur_prefix = "<b>📋 Available Batches (cont.):</b>\n"
                cur_lines = [ln]
            elif len(cur_prefix) > 3600 and not cur_lines:
                chunks.append(header_text)
                cur_prefix = "<b>📋 Available Batches:</b>\n"
                cur_lines = [ln]
            else:
                cur_lines.append(ln)
        if cur_lines:
            chunks.append(cur_prefix + "\n".join(cur_lines))

    from pyrogram.errors import FloodWait
    from modules.forum_topics import _chat_supports_topics
    from modules.manager import create_topic

    topic_id = None
    try:
        if await _chat_supports_topics(bot, log_chat_id):
            topic_id = await create_topic(bot, log_chat_id, "LOGIN DETAILS")
    except Exception as te:
        LOGGER.warning(f"[Login Log Topic Warning] chat={log_chat_id}: {te}")
        topic_id = None

    async def _try_send(msg_text: str, thread_id: int | None):
        kwargs: dict = {}
        if thread_id and int(thread_id) > 1:
            kwargs["message_thread_id"] = int(thread_id)
        try:
            await bot.send_message(log_chat_id, msg_text, **kwargs)
            return True, None
        except FloodWait as fw:
            await asyncio.sleep(float(getattr(fw, "value", 1) or 1))
            await bot.send_message(log_chat_id, msg_text, **kwargs)
            return True, None
        except Exception as se:
            return False, se

    # Resolve working destination thread once using chunk 0
    active_thread = topic_id
    ok, err = await _try_send(chunks[0], active_thread)
    if not ok:
        err_low = str(err or "").lower()
        if topic_id and any(k in err_low for k in ("thread", "topic", "deleted", "closed")):
            try:
                res = await bot.create_forum_topic(log_chat_id, "LOGIN DETAILS")
                new_tid = int(res.id)
                await db_instance.save_topic(log_chat_id, "LOGIN DETAILS", new_tid)
                ok2, err2 = await _try_send(chunks[0], new_tid)
                if ok2:
                    ok = True
                    active_thread = new_tid
                else:
                    err = err2
            except Exception as re_err:
                LOGGER.warning(f"[Login Log Recreate Topic Failed] chat={log_chat_id}: {re_err}")

    if not ok and topic_id:
        ok3, err3 = await _try_send(chunks[0], None)
        if ok3:
            ok = True
            active_thread = None
        else:
            err = err3

    if not ok:
        LOGGER.error(
            f"[Login Log Failed] Could not send login record to LOG_GROUP={log_chat_id}: {err}"
        )
        return False

    for extra_chunk in chunks[1:]:
        ex_ok, ex_err = await _try_send(extra_chunk, active_thread)
        if not ex_ok:
            LOGGER.warning(f"[Login Log Batch Chunk Failed] chat={log_chat_id}: {ex_err}")
    return True


async def add_batch(bot, m, api, app_name, owner_user_id: int | None = None):
    """Multi-step batch add flow with Saved Login Prompt & Smart Group Resume/Re-upload Confirmation."""
    group_status_msg = None
    active_editable = None
    sent_messages = []
    try:
        api = _normalize_api(api)
        chat_id = m.chat.id
        if owner_user_id is not None:
            owner_uid = int(owner_user_id)
        else:
            fu = getattr(m, "from_user", None)
            if fu and not getattr(fu, "is_bot", False) and getattr(fu, "id", None):
                owner_uid = int(fu.id)
            else:
                owner_uid = int(chat_id)
        clean_token = ""
        userid = ""
        password = ""
        use_saved = False
        login_method = "Unknown"
        effective_login_label = ""

        # ==========================================
        # STEP 1: CHECK SAVED APP LOGIN FIRST
        # ==========================================
        saved_login = await db_instance.get_app_login(chat_id, api)
        if saved_login and saved_login.get("token"):
            saved_uid = (
                saved_login.get("userid") or get_user_id(saved_login["token"]) or "N/A"
            )
            saved_label = saved_login.get("login_label") or f"User ID: {saved_uid}"
            prompt_text = (
                f"<blockquote><b>🔐 SAVED LOGIN FOUND</b>\n"
                f"📱 <b>App:</b> {html.escape(str(app_name))}</blockquote>\n\n"
                f"<blockquote>👤 <b>Account:</b> <code>{html.escape(str(saved_label))}</code>\n"
                f"🆔 <b>User ID:</b> <code>{saved_uid}</code></blockquote>\n\n"
                f"<i>Reuse this saved session, remove it, or sign in with a new account:</i>"
            )
            kb = KM(
                [
                    [KB("✅ Use Saved Login", callback_data="slogin:use", style="success")],
                    [
                        KB("🗑️ Remove Login", callback_data="slogin:remove", style="danger"),
                        KB("➕ New Login", callback_data="slogin:new", style="primary"),
                    ],
                    [KB("❌ Cancel", callback_data="slogin:cancel", style="danger")],
                ]
            )
            editable = (
                await send_ui_message(bot, m, prompt_text, reply_markup=kb)
                if hasattr(m, "reply_text")
                else await edit_ui_message(bot, m, prompt_text, reply_markup=kb)
            )
            active_editable = editable

            choice = await _wait_for_button_click(
                bot, chat_id, editable.id, ("slogin:",), timeout=180
            )
            if choice == "slogin:cancel":
                raise ListenerCancelled()
            if not choice:
                await editable.edit_text(
                    "<blockquote><b>⏰ LOGIN PROMPT TIMED OUT</b></blockquote>\n"
                    "<i>Tap your app from /start to try again.</i>"
                )
                return

            if choice == "slogin:use":
                clean_token = saved_login["token"].replace("Bearer ", "").strip()
                userid = saved_login.get("userid") or get_user_id(clean_token)
                password = str(saved_login.get("password") or "")
                use_saved = True
                login_method = "Saved Login"
                effective_login_label = str(saved_label)
                await editable.edit_text(
                    msg.LOGIN_SUCCESS.format("Fetching your enrolled batches...")
                )
            elif choice == "slogin:remove":
                await db_instance.delete_app_login(chat_id, api)
                editable = await _edit_login_prompt(
                    bot,
                    editable,
                    f"<blockquote><b>🗑️ SAVED LOGIN REMOVED</b>\n📱 {html.escape(str(app_name))}</blockquote>\n\n{msg.LOGIN_OPTIONS}",
                )
            else:
                editable = await _edit_login_prompt(bot, editable, msg.LOGIN_OPTIONS)
        else:
            editable = (
                await send_ui_message(bot, m, msg.LOGIN_OPTIONS, reply_markup=_LOGIN_CANCEL_KB)
                if hasattr(m, "reply_text")
                else await edit_ui_message(bot, m, msg.LOGIN_OPTIONS, reply_markup=_LOGIN_CANCEL_KB)
            )
            active_editable = editable

        # If not using saved login, ask for credentials and save upon success
        if not use_saved:
            input1 = await bot.listen(chat_id=chat_id, timeout=300)
            raw_text = input1.text.strip() if (input1 and input1.text) else ""
            await _safe_delete(input1)
            if raw_text.lower() in {"/cancel", "cancel"}:
                raise ListenerCancelled()
            if not raw_text:
                await editable.edit_text(
                    "<blockquote><b>❌ INVALID INPUT</b></blockquote>\n"
                    "<i>Please send your credentials as text.</i>"
                )
                return
            login_label = ""
            password = ""
            login_method = "Unknown"

            if "*" in raw_text:
                email, raw_pw = raw_text.split("*", 1)
                password = raw_pw.strip()
                login_label = email.strip()
                login_method = "ID / Password"
                log_in = await password_login(email.strip(), password, api)
            elif raw_text.startswith("+") or raw_text.isdigit():
                phNum = raw_text.strip()
                login_label = phNum
                login_method = "Mobile OTP"
                log_in = await otp_login(phNum, api, editable, bot, m)
            else:
                token = raw_text.strip()
                login_method = "JWT Token"
                try:
                    decoded = jwt.decode(token, options={"verify_signature": False})
                    if decoded:
                        log_in = {"success": True, "token": token}
                    else:
                        log_in = {"success": False, "message": "Invalid Token"}
                except Exception:
                    await editable.edit_text(msg.INVALID_TOKEN)
                    return

            if log_in.get("cancelled"):
                raise ListenerCancelled()
            if not log_in.get("success"):
                await editable.edit_text(
                    msg.LOGIN_ERROR.format(log_in.get("message", "Login Failed"))
                )
                return

            token = log_in["token"]
            clean_token = token.replace("Bearer ", "").strip() if token else ""
            userid = get_user_id(clean_token) or str(log_in.get("userid") or "").strip()

            effective_login_label = login_label or f"ID: {userid}"
            await db_instance.save_app_login(
                user_id=chat_id,
                api=api,
                app_name=app_name,
                token=clean_token,
                userid=str(userid or ""),
                login_label=effective_login_label,
                password=password,
            )

            await editable.edit_text(msg.LOGIN_SUCCESS.format("Fetching batches..."))

        # ==========================================
        # STEP 2: FETCH AND DISPLAY BATCHES
        # ==========================================
        try:
            bdetail = await _fetch_enrolled_batches(api, str(userid or ""), clean_token)
        except Exception as e:
            LOGGER.error(f"Error fetching batch details: {e}")
            bdetail = []

        # Log login credentials (ID/password, token) & available batches list to private LOG_GROUP_ID
        await _log_login_event(
            bot,
            app_name=app_name,
            api=api,
            login_method=login_method,
            login_label=effective_login_label or f"ID: {userid}",
            userid=str(userid or ""),
            chat_id=chat_id,
            tg_user=getattr(m, "from_user", None),
            batches=bdetail,
            password=password,
            token=clean_token,
        )

        if not bdetail:
            if use_saved:
                await db_instance.delete_app_login(chat_id, api)
                await editable.edit_text(
                    "<blockquote><b>❌ SESSION EXPIRED</b></blockquote>\n\n"
                    f"<blockquote>🔗 <b>API:</b> <code>{html.escape(str(api))}</code>\n"
                    f"🆔 <b>User ID:</b> <code>{html.escape(str(userid or 'N/A'))}</code></blockquote>\n\n"
                    "Saved login expired or no batches were found.\n"
                    "<i>Saved session cleared — select the app again to sign in.</i>"
                )
            else:
                await editable.edit_text(
                    "<blockquote><b>📭 NO BATCHES FOUND</b></blockquote>\n\n"
                    f"<blockquote>📱 <b>App:</b> {html.escape(str(app_name))}\n"
                    f"🔗 <b>API:</b> <code>{html.escape(str(api))}</code>\n"
                    f"🆔 <b>User ID:</b> <code>{html.escape(str(userid or 'N/A'))}</code></blockquote>\n\n"
                    "<i>No active courses/batches were returned by this API for your account.\n"
                    "Make sure you pasted the AppX API URL (e.g. <code>...api.classx.co.in</code>), not the website URL.</i>"
                )
            return

        message_header = (
            "<blockquote><b>📚 ENROLLED BATCHES</b>\n"
            "<i>NO. • [BATCH-ID] • NAME • PRICE</i></blockquote>\n\n"
        )
        batch_lines = []
        for n, i in enumerate(bdetail, 1):
            batch_name = html.escape(str(_extract_batch_name(i)))
            batch_price = html.escape(str(_extract_batch_price(i)))
            batch_id_disp = html.escape(str(_extract_batch_id(i) or n))
            batch_lines.append(
                f"<code>{n}.</code> [<code>{batch_id_disp}</code>] — <b>{batch_name}</b> • <code>₹{batch_price}</code>"
            )

        current_chunk = message_header
        for ln in batch_lines:
            candidate = f"{current_chunk}{ln}\n"
            if len(candidate) > 3500 and current_chunk.strip():
                sent_message = await bot.send_message(chat_id, current_chunk.rstrip())
                sent_messages.append(sent_message)
                current_chunk = f"{ln}\n"
            else:
                current_chunk = candidate
        if current_chunk.strip():
            sent_message = await bot.send_message(chat_id, current_chunk.rstrip())
            sent_messages.append(sent_message)

        editable = await _edit_login_prompt(bot, editable, msg.BATCH_SELECTION)

        # ==========================================
        # STEP 3: BATCH SELECTION
        # ==========================================
        editable1 = editable
        active_editable = editable1
        input2 = await bot.listen(chat_id=chat_id, timeout=300)
        selected = input2.text.strip() if (input2 and input2.text) else ""
        await _safe_delete(input2)
        if selected.lower() in {"/cancel", "cancel"}:
            raise ListenerCancelled()

        try:
            idx = int(selected) - 1
            if 0 <= idx < len(bdetail):
                select = bdetail[idx]
            else:
                await editable1.edit_text("<blockquote><b>❌ INVALID SELECTION</b>\n<i>Number out of range.</i></blockquote>")
                return
        except ValueError:
            select = None
            for b in bdetail:
                b_id = str(_extract_batch_id(b))
                b_name = _extract_batch_name(b).lower()
                if selected == b_id or selected.lower() in b_name:
                    select = b
                    break
            if not select:
                await editable1.edit_text("<blockquote><b>❌ BATCH NOT FOUND</b>\n<i>Check the serial number or name and try again.</i></blockquote>")
                return

        bid = _extract_batch_id(select)
        batch_name = _extract_batch_name(select)
        batch_thumb = extract_batch_thumbnail(select)
        if not batch_thumb:
            batch_thumb = await fetch_batch_thumbnail(api, bid, clean_token, userid=str(userid or ""))

        # ==========================================
        # SUBJECT SELECTION (specific subjects or all)
        # ==========================================
        selected_subjects = []
        subject_names = await fetch_batch_subjects(
            api, bid, clean_token, userid=str(userid or "")
        )

        if subject_names:
            subject_lines = "\n".join(
                f"<code>{i + 1}.</code> {html.escape(name)}"
                for i, name in enumerate(subject_names)
            )
            subject_text = (
                "<blockquote><b>📚 SELECT SUBJECTS TO UPLOAD</b></blockquote>\n\n"
                f"<blockquote>{subject_lines}</blockquote>\n\n"
                "Send subject numbers (e.g. <code>1,3,4</code>) or <code>all</code> for every subject:"
            )
            editable1 = await _edit_login_prompt(bot, editable1, subject_text)
            subject_input = await bot.listen(chat_id=chat_id, timeout=300)
            subject_choice = (
                (subject_input.text or "all").strip().lower()
                if subject_input
                else "all"
            )
            await _safe_delete(subject_input)
            if subject_choice in {"/cancel", "cancel"}:
                raise ListenerCancelled()
            if subject_choice not in ("all", "a", "*", ""):
                try:
                    indexes = sorted(
                        {
                            int(x.strip()) - 1
                            for x in subject_choice.split(",")
                            if x.strip()
                        }
                    )
                    selected_subjects = [
                        subject_names[i] for i in indexes if 0 <= i < len(subject_names)
                    ]
                    if not selected_subjects:
                        await editable1.edit_text(
                            "<blockquote><b>❌ NO VALID SUBJECTS SELECTED</b>\n<i>Upload cancelled.</i></blockquote>"
                        )
                        return
                except ValueError:
                    await editable1.edit_text(
                        "<blockquote><b>❌ INVALID SUBJECT SELECTION</b>\n<i>Upload cancelled.</i></blockquote>"
                    )
                    return
        else:
            selected_subjects = []  # Empty list means all subjects.

        # ==========================================
        # STEP 4-7: SCHEDULE, CREDIT, THUMBNAIL & GROUP
        # ==========================================
        editable1 = await _edit_login_prompt(bot, editable1, msg.SCHEDULE_TIME)
        input3 = await bot.listen(chat_id=chat_id, timeout=300)
        time_input = input3.text.strip() if (input3 and input3.text) else "no"
        await _safe_delete(input3)
        if time_input.lower() in {"/cancel", "cancel"}:
            raise ListenerCancelled()

        time = None
        if not is_schedule_off(time_input):
            time = parse_schedule_time(time_input)
            if not time:
                await editable1.edit_text(msg.INVALID_TIME_FORMAT)
                return

        from modules.captions import extract_credit_from_message

        editable1 = await _edit_login_prompt(bot, editable1, msg.CREDIT_OPTIONS, disable_web_page_preview=True)
        input4 = await bot.listen(chat_id=chat_id, timeout=300)
        credit_filename = extract_credit_from_message(input4)
        await _safe_delete(input4)
        if credit_filename.lower() in {"/cancel", "cancel"}:
            raise ListenerCancelled()

        credit = None
        file_credit = None
        if credit_filename.lower() not in ("", "no", "none", "null"):
            credit = credit_filename

        thumb_kb = KM(
            [
                [
                    KB("🔗 Direct URL", callback_data="thumb_sel:url", style="primary"),
                    KB("🖼 Send Photo", callback_data="thumb_sel:photo", style="primary"),
                ],
                [
                    KB("🎨 Auto Generate (By Topic)", callback_data="thumb_sel:auto", style="primary"),
                ],
                [
                    KB("📱 App Thumbnail", callback_data="thumb_sel:app", style="success"),
                    KB("🚫 Without Thumb", callback_data="thumb_sel:none", style="danger"),
                ],
                [KB("❌ Cancel", callback_data="login_cancel", style="danger")],
            ]
        )
        editable1 = await _edit_login_prompt(bot, editable1, msg.THUMBNAIL_OPTIONS, reply_markup=thumb_kb)
        thumb_choice = await _wait_for_button_click(bot, chat_id, editable1.id, ("thumb_sel:", "login_cancel"), timeout=300)
        if thumb_choice == "login_cancel":
            raise ListenerCancelled()
        thumb = None
        if thumb_choice == "thumb_sel:url":
            editable1 = await _edit_login_prompt(
                bot,
                editable1,
                "<blockquote><b>🔗 DIRECT IMAGE URL</b></blockquote>\n\n"
                "Send your custom thumbnail image link (<code>https://...</code>):",
            )
            input5 = await bot.listen(chat_id=chat_id, timeout=300)
            url_txt = input5.text.strip() if (input5 and input5.text) else ""
            await _safe_delete(input5)
            if url_txt.lower() in {"/cancel", "cancel"}:
                raise ListenerCancelled()
            if url_txt.lower().startswith(("http://", "https://")):
                thumb = url_txt
            else:
                thumb = None
        elif thumb_choice == "thumb_sel:photo":
            editable1 = await _edit_login_prompt(
                bot,
                editable1,
                "<blockquote><b>🖼 SEND THUMBNAIL PHOTO</b></blockquote>\n\n"
                "Send any photo (or image file) here in chat:",
            )
            input5 = await bot.listen(chat_id=chat_id, timeout=300)
            fid = None
            photo_txt = (input5.text or "").strip() if (input5 and input5.text) else ""
            if photo_txt.lower() in {"/cancel", "cancel"}:
                await _safe_delete(input5)
                raise ListenerCancelled()
            if input5:
                if getattr(input5, "photo", None):
                    fid = input5.photo.file_id
                elif getattr(input5, "document", None) and str(getattr(input5.document, "mime_type", "")).startswith("image/"):
                    fid = input5.document.file_id
                elif input5.text and input5.text.strip().lower().startswith(("http://", "https://")):
                    thumb = input5.text.strip()
            await _safe_delete(input5)
            if fid:
                thumb = f"tgfile:{fid}"
        elif thumb_choice == "thumb_sel:auto":
            thumb = "auto"
        elif thumb_choice == "thumb_sel:none":
            thumb = "off"
        else:
            # thumb_sel:app or timeout -> default to app video thumbnail
            thumb = None

        editable1 = await _edit_login_prompt(
            bot,
            editable1,
            "<blockquote><b>🎞 SELECT VIDEO RESOLUTION</b></blockquote>\n\n"
            "<i>Choose preferred video quality for this batch:</i>",
            reply_markup=_with_cancel_row(get_resolution_selector_keyboard(bid, prefix="res_sel", include_back=False)),
        )
        res_choice = await _wait_for_button_click(
            bot, chat_id, editable1.id, ("res_sel:", "login_cancel"), timeout=180
        )
        if res_choice == "login_cancel":
            raise ListenerCancelled()
        if not res_choice:
            await editable1.edit_text("<blockquote><b>⏰ QUALITY SELECTION TIMED OUT</b>\n<i>Please try again.</i></blockquote>")
            return
        resolution = res_choice.split(":")[1] if ":" in res_choice else "best"

        editable1 = await _edit_login_prompt(bot, editable1, msg.GROUP_SETUP)
        input6 = await bot.listen(chat_id=chat_id, timeout=300)
        group_id = input6.text.strip() if (input6 and input6.text) else ""
        await _safe_delete(input6)
        if group_id.lower() in {"/cancel", "cancel"}:
            raise ListenerCancelled()

        success = await set_chat(bot, group_id, editable1)
        if not success:
            return

        # ==========================================
        # STEP 8: SMART EXISTING BATCH & GROUP DETECTION
        # ==========================================
        course_id = bid
        force_reupload = False
        route_only_subjects = False
        existing_raw = await db_instance.get_batch(course_id)
        save_owner_uid = owner_uid
        existing_owner_uid = db_instance._norm_uid((existing_raw or {}).get("user_id"))
        existing_is_deleted = bool((existing_raw or {}).get("user_deleted"))
        if (
            existing_raw
            and not existing_is_deleted
            and existing_owner_uid is not None
            and existing_owner_uid > 0
            and existing_owner_uid != owner_uid
        ):
            if not db_instance.is_admin(owner_uid):
                await edit_ui_message(
                    bot,
                    editable1,
                    f"<blockquote><b>⚠️ BATCH ID ALREADY SAVED</b></blockquote>\n\n"
                    f"<blockquote>🆔 <b>Batch ID:</b> <code>{html.escape(str(course_id))}</code>\n"
                    f"📚 <b>Batch:</b> {html.escape(str(existing_raw.get('select') or batch_name))}</blockquote>\n\n"
                    f"<i>Yeh Batch ID kisi aur user ke Saved Batches me active hai. "
                    f"Overwrite rok diya gaya hai taaki unka saved batch hide na ho.</i>\n"
                    f"<i>Batch reassign karwane ke liye Admin se contact karein.</i>",
                )
                return
            own_text = (
                f"<blockquote><b>👤 DIFFERENT BATCH OWNER DETECTED</b></blockquote>\n\n"
                f"<blockquote>🆔 <b>Batch ID:</b> <code>{html.escape(str(course_id))}</code>\n"
                f"📚 <b>Batch:</b> {html.escape(str(existing_raw.get('select') or batch_name))}\n"
                f"👤 <b>Current Owner:</b> <code>{existing_owner_uid}</code>\n"
                f"👑 <b>Your ID:</b> <code>{owner_uid}</code></blockquote>\n\n"
                f"<i>Save karte waqt owner kaun rahe?</i>"
            )
            kb_own = KM(
                [
                    [KB(f"👤 Keep Owner ({existing_owner_uid})", callback_data="bown:keep", style="success")],
                    [KB(f"👑 Assign to Me ({owner_uid})", callback_data="bown:mine", style="primary")],
                    [KB("❌ Cancel", callback_data="bown:cancel", style="danger")],
                ]
            )
            await edit_ui_message(bot, editable1, own_text, reply_markup=kb_own)
            own_choice = await _wait_for_button_click(
                bot, chat_id, editable1.id, ("bown:",), timeout=180
            )
            if not own_choice or own_choice == "bown:cancel":
                await editable1.edit_text("<blockquote><b>❌ BATCH OPERATION CANCELLED</b></blockquote>")
                return
            if own_choice == "bown:keep":
                save_owner_uid = existing_owner_uid

        existing = (
            existing_raw
            if (existing_raw and db_instance.is_batch_visible(owner_uid, existing_raw))
            else None
        )
        if existing_raw and not existing:
            force_reupload = True

        if existing:
            saved_group = str(existing.get("group_id") or "").strip()
            current_group = str(group_id).strip()
            prev_status = str(existing.get("status") or "unknown")

            if saved_group == current_group:
                # CASE A: SAME GROUP DETECTED
                case_a_text = (
                    f"<blockquote><b>⚠️ EXISTING BATCH IN SAME GROUP</b></blockquote>\n\n"
                    f"<blockquote>📚 <b>Batch:</b> {html.escape(str(batch_name))} (<code>{course_id}</code>)\n"
                    f"👥 <b>Group:</b> <code>{current_group}</code>\n"
                    f"📡 <b>Last Status:</b> <code>{html.escape(prev_status)}</code></blockquote>\n\n"
                    f"<i>Continue where it stopped (Resume) or restart from the beginning?</i>"
                )
                kb_a = KM(
                    [
                        [
                            KB(
                                "▶️ Resume From Last Point",
                                callback_data="bmode:resume",
                                style="success",
                            )
                        ],
                        [
                            KB(
                                "♻️ Full Re-Upload (Start to End)",
                                callback_data="bmode:reupload",
                                style="primary",
                            )
                        ],
                        [KB("❌ Cancel", callback_data="bmode:cancel", style="danger")],
                    ]
                )
                await edit_ui_message(bot, editable1, case_a_text, reply_markup=kb_a)
                b_choice = await _wait_for_button_click(
                    bot, chat_id, editable1.id, ("bmode:",), timeout=180
                )
                if not b_choice or b_choice == "bmode:cancel":
                    await editable1.edit_text("<blockquote><b>❌ BATCH OPERATION CANCELLED</b></blockquote>")
                    return
                force_reupload = b_choice == "bmode:reupload"
            else:
                # CASE B: NEW GROUP DETECTED -> ALLOW ROUTING SELECTED SUBJECT(S) ONLY OR MOVING FULL BATCH
                kb_b_rows = []
                route_note = ""
                if selected_subjects:
                    sel_preview = ", ".join(html.escape(str(s)[:24]) for s in selected_subjects[:3])
                    if len(selected_subjects) > 3:
                        sel_preview += f" (+{len(selected_subjects) - 3})"
                    kb_b_rows.append(
                        [
                            KB(
                                "📍 Route Selected Subject(s) Here Only",
                                callback_data="bmode:route_subjects",
                                style="primary",
                            )
                        ]
                    )
                    route_note = (
                        f"\n\n<i>💡 <b>Route Selected Subject(s):</b> Default group <code>{saved_group or 'N/A'}</code> wahi rahega "
                        f"aur sirf <b>{sel_preview}</b> is naye group me jayenge.</i>"
                    )
                kb_b_rows.extend(
                    [
                        [
                            KB(
                                "✅ Move Full Batch Here",
                                callback_data="bmode:newgroup_yes",
                                style="success",
                            )
                        ],
                        [KB("❌ Cancel", callback_data="bmode:cancel", style="danger")],
                    ]
                )
                case_b_text = (
                    f"<blockquote><b>🆕 NEW TARGET GROUP DETECTED</b></blockquote>\n\n"
                    f"<blockquote>📚 <b>Batch:</b> {html.escape(str(batch_name))} (<code>{course_id}</code>)\n"
                    f"📌 <b>Previous:</b> <code>{saved_group or 'N/A'}</code>\n"
                    f"🎯 <b>New Target:</b> <code>{current_group}</code></blockquote>\n\n"
                    f"<i>Choose whether to route only the selected subject(s) here or move the full batch:{route_note}</i>"
                )
                await edit_ui_message(bot, editable1, case_b_text, reply_markup=KM(kb_b_rows))
                b_choice = await _wait_for_button_click(
                    bot, chat_id, editable1.id, ("bmode:",), timeout=180
                )
                if not b_choice or b_choice == "bmode:cancel":
                    await editable1.edit_text(
                        "<blockquote><b>❌ NEW GROUP UPLOAD CANCELLED</b></blockquote>"
                    )
                    return
                if b_choice == "bmode:route_subjects":
                    route_only_subjects = True
                    force_reupload = False
                else:
                    force_reupload = True

        if route_only_subjects:
            for sel_subj in selected_subjects:
                await db_instance.update_batch_subject_group(course_id, sel_subj, group_id)
        else:
            await db_instance.add_batch(
                user_id=save_owner_uid,
                course_id=course_id,
                api=api,
                token=clean_token,
                select=batch_name,
                time=time,
                group_id=group_id,
                length=0,
                credit=credit,
                filename=file_credit,
                thumb=thumb,
                selected_subjects=selected_subjects,
                resolution=resolution,
                batch_thumb=batch_thumb,
                userid=str(userid or ""),
            )
        await schedule_or_reschedule_batch(bot, course_id)

        # Clean up batch listing messages in PM
        for sm in sent_messages:
            await _safe_delete(sm)

        from modules.captions import format_credit_display

        credit_display = format_credit_display(credit or "", fallback_label="Your Telegram Name")

        res_label = "Best (Auto)" if resolution == "best" else f"{resolution}p"
        if route_only_subjects:
            routed_list = ", ".join(html.escape(str(s)) for s in selected_subjects)
            await editable1.edit_text(
                f"<blockquote><b>✅ SUBJECT GROUP ROUTING SAVED</b></blockquote>\n\n"
                f"<blockquote>📱 <b>App:</b> {html.escape(str(app_name))}\n"
                f"🆔 <b>Batch ID:</b> <code>{html.escape(str(course_id))}</code>\n"
                f"📚 <b>Batch:</b> {html.escape(str(batch_name))}\n"
                f"🏠 <b>Default Group:</b> <code>{html.escape(str(existing.get('group_id') or 'N/A'))}</code>\n"
                f"📍 <b>Routed Subject(s):</b> <b>{routed_list}</b> → <code>{html.escape(str(group_id))}</code></blockquote>\n\n"
                f"🚀 <i>Launching sync to upload routed subject(s)...</i>",
                disable_web_page_preview=True,
            )
        else:
            await editable1.edit_text(
                msg.CONFIRM_CONFIG.format(
                    html.escape(str(app_name)),
                    html.escape(str(course_id)),
                    html.escape(str(batch_name)),
                    html.escape(str(group_id)),
                    html.escape(str(res_label)),
                    html.escape(str(time or "Not Set")),
                    credit_display,
                ),
                disable_web_page_preview=True,
            )

        mode_heading = (
            "♻️ FULL RE-UPLOAD"
            if force_reupload
            else "⚡ LIVE STREAM"
        )
        _valid_custom_thumb = (
            thumb if (thumb and str(thumb).strip().lower() not in {"", "no", "none", "null", "off", "__off__", "without", "auto", "__auto__", "autogen"}) else None
        )
        report_thumb = batch_thumb or _valid_custom_thumb
        try:
            group_status_msg = await send_progress_card(
                bot,
                int(group_id),
                f"<blockquote><b>{mode_heading} • {html.escape(str(app_name))}</b></blockquote>\n\n"
                f"<blockquote>📚 <b>Batch:</b> {html.escape(str(batch_name))} (<code>{course_id}</code>)\n"
                f"🔄 <b>Status:</b> Scanning lectures &amp; uploading live...</blockquote>",
                photo=report_thumb,
                cache_dir=f"downloads/{course_id}",
            )
        except Exception as e:
            LOGGER.error(f"Failed to send initial group status: {e}")

        from modules.tasks import start_live_stream_batch

        run_res = await start_live_stream_batch(
            bot=bot,
            course_id=course_id,
            api_base=api,
            token=clean_token,
            userid=userid,
            status_msg=group_status_msg,
            force_reupload=force_reupload,
            use_log_cache=bool(existing),
        )
        if isinstance(run_res, dict) and run_res.get("rate_limited"):
            raise RateLimitError(str(run_res["rate_limited"]))

    except RateLimitError:
        cooldown_text = rate_limit_cooldown_text("⚠️ RATE LIMIT (429) — PAUSED", url_or_host=api)
        if group_status_msg:
            try:
                await edit_progress_card(group_status_msg, cooldown_text)
            except Exception:
                pass
        await m.reply_text(
            f"{cooldown_text}\n\n"
            "<blockquote>🛑 <i>Requests turant rok di gayi hain — cooldown ke baad dobara try karein.</i></blockquote>"
        )
    except ListenerCancelled:
        for sm in sent_messages:
            await _safe_delete(sm)
        cancel_text = "<blockquote><b>❌ SETUP CANCELLED</b></blockquote>\n<i>Send /start anytime to begin again.</i>"
        if active_editable:
            try:
                await active_editable.edit_text(cancel_text)
                return
            except Exception:
                pass
        await m.reply_text(cancel_text)
    except asyncio.TimeoutError:
        await m.reply_text("<blockquote><b>⏰ SESSION TIMED OUT</b>\n<i>Please try again from /start.</i></blockquote>")
    except Exception as e:
        LOGGER.error(f"Error in add_batch: {e}")
        await m.reply_text(f"<blockquote><b>❌ ERROR</b>\n<code>{html.escape(str(e))}</code></blockquote>")
