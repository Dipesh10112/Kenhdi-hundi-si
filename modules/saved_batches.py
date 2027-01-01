"""
modules/saved_batches.py - All Saved Batches Features in One Module
Includes:
- Saved Batches list & Manage Batch dashboard
- Resume Remaining, Full Re-Upload (/reupload), Stop Batch
- Delete Batch (Admin permanent DB+cache wipe / User soft-delete, /delbatch)
- Resolution selector
- Daily IST Auto-Upload schedule presets & custom time input (/autoupload)
- Live Topics / Subjects toggle selector & manual input
"""
import asyncio
import base64
import hashlib
import html
import json
import re
from functools import wraps
from pyrogram.errors import QueryIdInvalid

from constant import msg
from constant.buttom import KB, KM, edit_ui_message, get_ui_btn, send_ui_message
from listener import ListenerCancelled
from logger import LOGGER
from master.database import db_instance
from modules.appx_master import (
    RateLimitError,
    _is_path_prefix,
    _join_folder_path,
    _norm_path_key,
    fetch_batch_folder_level,
    fetch_batch_subjects,
    rate_limit_cooldown_text,
    rate_limit_remaining,
)
from modules.captions import (
    _format_item_captions,
    extract_credit_from_message,
    format_credit_display,
    get_caption_style_selector_keyboard,
)
from modules.manager import set_chat
from modules.scheduler import (
    cancel_batch_scheduler,
    get_next_run_time,
    is_schedule_off,
    update_batch_schedule,
)
from modules.tasks import (
    ACTIVE_BATCHES,
    delete_batch_data,
    get_resolution_selector_keyboard,
    request_stop_batch,
    start_live_stream_batch,
    stop_and_cleanup_batch,
)
from modules.tg_dedup import (
    collect_batch_target_chats,
    format_dedup_report,
    parse_msg_id_or_link,
    scan_and_delete_telegram_duplicates,
)

SCHEDULE_PRESETS = ("06:00", "09:00", "12:00", "18:00", "21:00", "23:00")
_BATCH_SUBJECTS_CACHE: dict[tuple[str, str], list[str]] = {}
_BATCH_FOLDER_LEVEL_CACHE: dict[tuple[str, str, tuple[str, ...]], dict] = {}
_BATCH_BROWSE_PATH: dict[tuple[str, str, str], list[str]] = {}


def back_close_keyboard() -> KM:
    h_txt, h_st = get_ui_btn("home", "🏠 Home", "primary")
    c_txt, c_st = get_ui_btn("close", "❌ Close", "danger")
    return KM([[KB(h_txt, callback_data="home", style=h_st), KB(c_txt, callback_data="close", style=c_st)]])


async def _safe_cb_answer(query, *args, **kwargs):
    """Ignore expired QUERY_ID_INVALID errors when answering slow callback taps."""
    try:
        return await query.answer(*args, **kwargs)
    except QueryIdInvalid:
        return None
    except Exception as e:
        if "QUERY_ID_INVALID" in str(e).upper():
            return None
        return None


def _fmt_utc_short(raw_iso: str | None) -> str:
    s = str(raw_iso or "").strip()
    return s[:19].replace("T", " ") + "Z" if len(s) >= 19 else (s or "N/A")


async def render_deleted_batches_view(page: int = 0) -> tuple[str, KM]:
    """Build Admin-only Deleted Batches & Audit Logs view with Restore buttons."""
    page = max(0, int(page or 0))
    soft_batches = await db_instance.get_deleted_batches(limit=50)
    logs = await db_instance.get_delete_logs(limit=20)

    page_size = 8
    total_soft = len(soft_batches)
    total_pages = max(1, (total_soft + page_size - 1) // page_size)
    page = min(page, total_pages - 1)
    chunk = soft_batches[page * page_size : (page + 1) * page_size]

    lines = [
        f"<blockquote><b>🗑️ DELETED BATCHES &amp; AUDIT LOGS</b></blockquote>\n",
        f"<i>Soft-deleted batches restore kiye ja sakte hain; permanent/historical deletes neeche audit log me hain.</i>\n",
    ]
    rows = []
    if chunk:
        lines.append(f"<b>♻️ Soft-Deleted Batches ({total_soft})</b>")
        for b in chunk:
            cid = str(b.get("course_id") or "N/A")
            cname = html.escape(str(b.get("select") or "Unknown")[:28])
            owner = b.get("user_id", "N/A")
            del_by = ", ".join(str(x) for x in (b.get("deleted_by_users") or [])) or str(owner)
            ts = _fmt_utc_short(b.get("updated_at"))
            lines.append(
                f"• <code>{html.escape(cid)}</code> — <b>{cname}</b>\n"
                f"  <i>Owner:</i> <code>{html.escape(str(owner))}</code> | "
                f"<i>Del By:</i> <code>{html.escape(del_by)}</code> | <code>{ts}</code>"
            )
            rows.append([KB(f"♻️ Restore [{cid}] {str(b.get('select') or 'Batch')[:20]}", callback_data=f"restore_batch:{cid}", style="success")])
    else:
        lines.append("<b>♻️ Soft-Deleted Batches:</b> <i>None</i>")

    if logs:
        lines.append(f"\n<b>🪵 Recent Delete Logs ({len(logs)})</b>")
        for lg in logs[:10]:
            cid = html.escape(str(lg.get("course_id") or "N/A"))
            bname = html.escape(str(lg.get("batch_name") or "Unknown")[:24])
            d_by = html.escape(str(lg.get("deleted_by") if lg.get("deleted_by") is not None else "N/A"))
            d_own = html.escape(str(lg.get("owner_user_id") if lg.get("owner_user_id") is not None else "N/A"))
            d_type = "Perm" if lg.get("delete_type") == "permanent_admin" else "Soft"
            ts = _fmt_utc_short(lg.get("deleted_at"))
            lines.append(
                f"• <code>[{d_type}] {cid}</code> {bname} — by <code>{d_by}</code> (own <code>{d_own}</code>) • <code>{ts}</code>"
            )
    else:
        lines.append("\n<b>🪵 Recent Delete Logs:</b> <i>Abhi tak koi delete log nahi hai.</i>")

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(KB("⬅️ Prev", callback_data=f"deleted_batches:{page - 1}"))
        nav.append(KB(f"{page + 1}/{total_pages}", callback_data=f"deleted_batches:{page}"))
        if page + 1 < total_pages:
            nav.append(KB("Next ➡️", callback_data=f"deleted_batches:{page + 1}"))
        rows.append(nav)

    rows.append([KB("🔄 Refresh", callback_data=f"deleted_batches:{page}", style="primary"), KB("📋 My Batches", callback_data="show_batch_list", style="success")])
    rows.append([KB("🏠 Home", callback_data="home", style="primary"), KB("❌ Close", callback_data="close", style="danger")])
    text = "\n".join(lines)
    if len(text) > 3950:
        text = text[:3940] + "\n…"
    return text, KM(rows)


def _extract_host_from_rl_error(err, fallback_host: str = "") -> str:
    txt = str(err or "")
    m_url = re.search(r"https?://([^\s/:?#]+)", txt)
    if m_url:
        return m_url.group(1).lower()
    m_for = re.search(r"cooldown active for ([A-Za-z0-9.\-]+)", txt, re.IGNORECASE)
    if m_for and "." in m_for.group(1):
        return m_for.group(1).lower()
    return str(fallback_host or "").strip()


async def _show_cooldown_on_callback(
    client, query, title: str = "⏳ RATE LIMIT COOLDOWN ACTIVE", url_or_host: str | None = None
):
    text = rate_limit_cooldown_text(title, url_or_host=url_or_host)
    try:
        await query.answer("⏳ Rate limit cooldown active — please wait", show_alert=True)
    except Exception:
        pass
    msg_obj = getattr(query, "message", None)
    if msg_obj:
        try:
            await edit_ui_message(client or getattr(query, "_client", None), msg_obj, text)
        except Exception:
            pass


def _rate_limit_callback_safe(func):
    @wraps(func)
    async def wrapper(client, query, *args, **kwargs):
        try:
            return await func(client, query, *args, **kwargs)
        except RateLimitError as rle:
            LOGGER.warning(f"[SavedBatches 429] {func.__name__}: {rle}")
            await _show_cooldown_on_callback(client, query, url_or_host=_extract_host_from_rl_error(rle))
    return wrapper


def _rate_limit_subjects_safe(func):
    @wraps(func)
    async def wrapper(query, client=None, *args, **kwargs):
        try:
            return await func(query, client=client, *args, **kwargs)
        except RateLimitError as rle:
            LOGGER.warning(f"[SavedBatches 429] {func.__name__}: {rle}")
            await _show_cooldown_on_callback(
                client or getattr(query, "_client", None),
                query,
                url_or_host=_extract_host_from_rl_error(rle),
            )
    return wrapper


def _rate_limit_message_safe(func):
    @wraps(func)
    async def wrapper(client, message, *args, **kwargs):
        try:
            return await func(client, message, *args, **kwargs)
        except RateLimitError as rle:
            LOGGER.warning(f"[SavedBatches 429] {func.__name__}: {rle}")
            try:
                await message.reply_text(
                    rate_limit_cooldown_text(
                        "⏳ RATE LIMIT COOLDOWN ACTIVE",
                        url_or_host=_extract_host_from_rl_error(rle),
                    )
                )
            except Exception:
                pass
    return wrapper


async def _run_batch_task_safe(
    coro, client=None, message=None, prefer_edit: bool = False, url_or_host: str = ""
):
    """Run a background batch/prompt task and surface 429 cooldown failures in UI."""
    try:
        result = await coro
        if isinstance(result, dict) and result.get("rate_limited"):
            raise RateLimitError(str(result["rate_limited"]))
        return result
    except RateLimitError as rle:
        LOGGER.warning(f"[SavedBatches 429] Background task paused: {rle}")
        target_host = _extract_host_from_rl_error(rle, fallback_host=url_or_host)
        text = rate_limit_cooldown_text("⏳ RATE LIMIT COOLDOWN ACTIVE", url_or_host=target_host)
        if message is not None:
            try:
                if prefer_edit and client is not None:
                    await edit_ui_message(client, message, text)
                elif hasattr(message, "reply_text"):
                    await message.reply_text(text)
                else:
                    await edit_ui_message(client, message, text)
            except Exception:
                try:
                    if hasattr(message, "reply_text"):
                        await message.reply_text(text)
                    elif client is not None:
                        await edit_ui_message(client, message, text)
                except Exception:
                    pass


def can_view_batch(user_id: int, batch_doc: dict | None) -> bool:
    return db_instance.is_batch_visible(user_id, batch_doc)


def extract_userid_from_jwt(token: str) -> str:
    try:
        parts = token.replace("Bearer ", "").strip().split(".")
        if len(parts) >= 2:
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8", errors="ignore"))
            for key in ("id", "user_id", "userid", "sub"):
                if data.get(key):
                    return str(data[key])
    except Exception:
        pass
    return ""


async def find_batch_by_cid(cid: str) -> dict | None:
    query_ids = [cid, int(cid)] if str(cid).isdigit() else [cid]
    return await db_instance.batches.find_one({"course_id": {"$in": query_ids}})


# ==========================================
# 1. SCHEDULE HELPERS & KEYBOARDS
# ==========================================
def get_schedule_selector_keyboard(
    cid, current_time: str | None = None, include_back: bool = True
) -> KM:
    """Build inline keyboard with preset IST auto-upload times, custom input & turn-off option."""
    cur = str(current_time or "").strip() or None
    rows = []
    for i in range(0, len(SCHEDULE_PRESETS), 3):
        row = []
        for t in SCHEDULE_PRESETS[i : i + 3]:
            is_cur = cur == t
            icon = "✅" if is_cur else "⏰"
            row.append(
                KB(
                    f"{icon} {t}",
                    callback_data=f"set_sched:{t.replace(':', '')}:{cid}",
                    style="success" if is_cur else None,
                )
            )
        rows.append(row)

    rows.append([KB("⌨️ Custom Time (HH:MM)", callback_data=f"batch_action:schedule_custom:{cid}", style="primary")])
    if cur:
        rows.append([KB("🔕 Turn Off Auto-Upload", callback_data=f"set_sched:off:{cid}", style="danger")])
    if include_back:
        rows.append([KB("🔙 Back to Manage Batch", callback_data=f"manage_batch:{cid}", style="primary")])
    else:
        rows.append([KB("🏠 Home", callback_data="home", style="primary"), KB("❌ Close", callback_data="close", style="danger")])
    return KM(rows)


async def apply_schedule_and_format(
    client, cid, batch_doc: dict, raw_time: str
) -> tuple[bool, str | None, str]:
    """Validate/save schedule, reschedule live task, and return (valid, normalized_time, html_message)."""
    ok, normalized, active = await update_batch_schedule(client, batch_doc["course_id"], raw_time)
    if not ok:
        return (
            False,
            batch_doc.get("time") or None,
            "<blockquote><b>❌ INVALID TIME FORMAT</b></blockquote>\n\n"
            "Send 24-hour <b>IST</b> time (<code>HH:MM</code>, e.g. <code>21:30</code>) or send <code>off</code> to disable.",
        )

    cname = html.escape(str(batch_doc.get("select", "Unknown")))
    if normalized is None:
        return (
            True,
            None,
            f"<blockquote><b>🔕 DAILY AUTO-UPLOAD DISABLED</b></blockquote>\n\n"
            f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Batch:</b> {cname}</blockquote>\n\n"
            f"<i>Daily automatic scans have been turned off for this batch.</i>",
        )

    next_run = await get_next_run_time(normalized)
    next_str = next_run.strftime("%d-%m-%Y %H:%M IST") if next_run else f"{normalized} IST"
    if active:
        return (
            True,
            normalized,
            f"<blockquote><b>✅ DAILY AUTO-UPLOAD ACTIVE</b></blockquote>\n\n"
            f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Batch:</b> {cname}\n"
            f"⏰ <b>Daily Time:</b> <code>{normalized} IST</code>\n"
            f"📅 <b>Next Run:</b> <code>{next_str}</code></blockquote>\n\n"
            f"<i>New lectures, PDFs, and quizzes will sync automatically every day.</i>",
        )

    return (
        True,
        normalized,
        f"<blockquote><b>⚠️ SCHEDULE SAVED (INACTIVE)</b></blockquote>\n\n"
        f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📚 <b>Batch:</b> {cname}\n"
        f"⏰ <b>Saved Time:</b> <code>{normalized} IST</code></blockquote>\n\n"
        f"<i>Valid API, Token, and Target Group ID are required to run the scheduler.</i>",
    )


async def prompt_custom_schedule(client, message, uid: int, cid: str):
    """Listen for a custom HH:MM IST schedule input or 'off' in chat."""
    back_markup = KM([[KB("🔙 Back to Auto-Upload", callback_data=f"batch_action:schedule:{cid}", style="primary")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=120)
    except ListenerCancelled:
        try:
            await edit_ui_message(client, message, "❌ <b>Cancelled!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return
    except asyncio.TimeoutError:
        try:
            await edit_ui_message(
                client,
                message,
                "⏳ <b>Time Input Timed Out!</b>\n\n<i>Dobara try karne ke liye neeche button dabaye.</i>",
                reply_markup=back_markup,
            )
        except Exception:
            pass
        return
    except Exception:
        return

    raw_text = (user_msg.text or "").strip() if user_msg else ""
    try:
        await user_msg.delete()
    except Exception:
        pass
    if raw_text.lower() in {"/cancel", "cancel"}:
        await edit_ui_message(client, message, "❌ <b>Cancelled!</b>", reply_markup=back_markup)
        return
    raw_time = "off" if is_schedule_off(raw_text) else raw_text
    b = await find_batch_by_cid(cid)
    if not can_view_batch(uid, b):
        await edit_ui_message(client, message, "❌ <b>Batch not found.</b>", reply_markup=back_close_keyboard())
        return

    _, new_time, reply_text = await apply_schedule_and_format(client, cid, b, raw_time)
    await edit_ui_message(
        client,
        message,
        reply_text,
        reply_markup=get_schedule_selector_keyboard(cid, current_time=new_time, include_back=True),
    )


async def prompt_custom_credit(client, message, uid: int, cid: str):
    """Listen for custom Credit Name (+ optional link) or 'no' for an existing saved batch."""
    back_markup = KM([[KB("🔙 Back to Batch", callback_data=f"manage_batch:{cid}", style="primary")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=180)
    except ListenerCancelled:
        try:
            await edit_ui_message(client, message, "❌ <b>Cancelled!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return
    except asyncio.TimeoutError:
        try:
            await edit_ui_message(client, message, "⏳ <b>Credit input timed out!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return
    except Exception:
        return

    raw_credit = extract_credit_from_message(user_msg)
    try:
        await user_msg.delete()
    except Exception:
        pass
    if raw_credit.lower() in {"/cancel", "cancel"}:
        await edit_ui_message(client, message, "❌ <b>Cancelled!</b>", reply_markup=back_markup)
        return

    b = await find_batch_by_cid(cid)
    if not can_view_batch(uid, b):
        await edit_ui_message(client, message, "❌ <b>Batch not found.</b>", reply_markup=back_close_keyboard())
        return

    new_credit = None if raw_credit.lower() in ("", "no", "none", "null") else raw_credit
    await db_instance.update_batch_credit(cid, new_credit)
    disp = format_credit_display(new_credit or "", fallback_label="Your Telegram Name")
    await edit_ui_message(
        client,
        message,
        f"<blockquote><b>✅ CREDIT UPDATED</b></blockquote>\n\n"
        f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"🏷 <b>New Credit:</b> {disp}</blockquote>\n\n"
        f"<i>Upcoming file captions in this batch will show this credit.</i>",
        reply_markup=back_markup,
        disable_web_page_preview=True,
    )


# ==========================================
# 2. TOPICS / SUBJECTS SELECTOR HELPERS
# ==========================================
def format_topics_label(selected_subjects) -> str:
    """Format saved selected_subjects list into a concise summary string."""
    items = [" ".join(str(x).split()) for x in (selected_subjects or []) if str(x).strip()]
    if not items:
        return "All Topics"
    if len(items) <= 2:
        return ", ".join(items)
    return f"{', '.join(items[:2])} (+{len(items) - 2} more)"


def _clear_batch_folder_cache(uid: int | str, cid: str):
    prefix = (str(uid), str(cid))
    _BATCH_SUBJECTS_CACHE.pop(prefix, None)
    for k in [ck for ck in _BATCH_FOLDER_LEVEL_CACHE if ck[0] == prefix[0] and ck[1] == prefix[1]]:
        _BATCH_FOLDER_LEVEL_CACHE.pop(k, None)


def _get_browse_path(uid: int | str, cid: str, mode: str) -> list[str]:
    return list(_BATCH_BROWSE_PATH.get((str(uid), str(cid), mode), []))


def _set_browse_path(uid: int | str, cid: str, mode: str, path: list[str] | None):
    key = (str(uid), str(cid), mode)
    clean = [" ".join(str(p).split()).strip() for p in (path or []) if str(p or "").strip()]
    if clean:
        _BATCH_BROWSE_PATH[key] = clean
    else:
        _BATCH_BROWSE_PATH.pop(key, None)


def _strings_to_level(names: list[str]) -> dict:
    items = []
    for n in names or []:
        clean = " ".join(str(n).split()).strip()
        if clean:
            kind = "file" if "▸" in clean else "subject"
            disp = clean.split("▸")[-1].strip() if kind == "file" else clean
            items.append({"name": disp, "path": clean, "kind": kind, "fid": "", "material_type": ""})
    return {"is_folder_course": False, "wrapper_label": "", "path": [], "items": items}


def _level_to_items(level: dict | None, subject_names: list[str] | None) -> list[dict]:
    if isinstance(level, dict) and level.get("items"):
        return list(level["items"])
    return _strings_to_level(list(subject_names or [])).get("items", [])


def _folder_item_icon(item: dict) -> str:
    kind = item.get("kind", "subject")
    if kind == "folder":
        return "📁"
    if kind == "file":
        mt = str(item.get("material_type") or "").upper()
        return "🎬" if "VIDEO" in mt else "📄"
    if kind == "test_series":
        return "📝"
    return ""


def _path_selection_state(item_path: str, selected_keys: set[str], kind: str) -> str:
    """Return 'exact', 'ancestor', 'partial', or 'none' for item_path against selected_keys."""
    ik = _norm_path_key(item_path)
    if not ik or not selected_keys:
        return "none"
    if ik in selected_keys:
        return "exact"
    parts = [p.strip() for p in item_path.split("▸") if p.strip()]
    if len(parts) > 1:
        acc: list[str] = []
        for seg in parts[:-1]:
            acc.append(seg)
            if _norm_path_key(_join_folder_path(*acc)) in selected_keys:
                return "ancestor"
    if kind == "folder" and any(_is_path_prefix(ik, sk) for sk in selected_keys):
        return "partial"
    return "none"


def _has_child_key(item_path: str, key_set: set[str], kind: str) -> bool:
    if kind != "folder" or not key_set:
        return False
    ik = _norm_path_key(item_path)
    return any(_is_path_prefix(ik, k) for k in key_set)


def _toggle_path_selection(cur_sel: list[str], target_path: str, kind: str = "folder") -> tuple[list[str], str, bool]:
    """Toggle target_path in cur_sel with ancestor/partial handling. Returns (new_list, toast, blocked)."""
    clean_sel = [" ".join(str(x).split()).strip() for x in (cur_sel or []) if str(x).strip()]
    sel_keys = {_norm_path_key(x) for x in clean_sel}
    target_clean = " ".join(str(target_path or "").split()).strip()
    target_key = _norm_path_key(target_clean)
    disp = target_clean.split("▸")[-1].strip() if "▸" in target_clean else target_clean
    state = _path_selection_state(target_clean, sel_keys, kind)
    if state == "ancestor":
        return clean_sel, "ℹ️ Parent folder selected — pehle parent off karein", True
    if state == "exact":
        new_sel = [s for s in clean_sel if _norm_path_key(s) != target_key]
        msg_txt = f"➖ Removed: {disp[:30]}" if new_sel else "🌐 All Topics active"
        return new_sel, msg_txt, False
    # Add target_path and drop redundant narrower child picks beneath it
    new_sel = [s for s in clean_sel if not _is_path_prefix(target_key, _norm_path_key(s))]
    if _norm_path_key(target_clean) not in {_norm_path_key(s) for s in new_sel}:
        new_sel.append(target_clean)
    return new_sel, f"✅ Added: {disp[:32]}", False


async def get_or_fetch_batch_subjects(
    uid: int, cid: str, batch_doc: dict, force_refresh: bool = False
) -> list[str]:
    """Load batch topics/subjects from cache or live AppX/ClassX API."""
    cache_key = (str(uid), str(cid))
    if force_refresh:
        _clear_batch_folder_cache(uid, cid)
    if not force_refresh and cache_key in _BATCH_SUBJECTS_CACHE:
        return _BATCH_SUBJECTS_CACHE[cache_key]

    api_base = str(batch_doc.get("api") or "").strip()
    token = str(batch_doc.get("token") or "").replace("Bearer ", "").strip()
    userid = str(batch_doc.get("userid") or extract_userid_from_jwt(token))
    names = await fetch_batch_subjects(api_base, batch_doc.get("course_id", cid), token, userid=userid)
    if names:
        _BATCH_SUBJECTS_CACHE[cache_key] = names
    return names


async def get_or_fetch_batch_folder_level(
    uid: int,
    cid: str,
    batch_doc: dict,
    folder_path: list[str] | None = None,
    force_refresh: bool = False,
) -> dict:
    """Load one selectable folder/subject level (with Home unwrap & lazy drill-down caching)."""
    path_tup = tuple(" ".join(str(p).split()).strip() for p in (folder_path or []) if str(p or "").strip())
    cache_key = (str(uid), str(cid), path_tup)
    if force_refresh:
        _clear_batch_folder_cache(uid, cid)
    if not force_refresh and cache_key in _BATCH_FOLDER_LEVEL_CACHE:
        return _BATCH_FOLDER_LEVEL_CACHE[cache_key]

    api_base = str(batch_doc.get("api") or "").strip()
    token = str(batch_doc.get("token") or "").replace("Bearer ", "").strip()
    userid = str(batch_doc.get("userid") or extract_userid_from_jwt(token))
    level = await fetch_batch_folder_level(
        api_base, batch_doc.get("course_id", cid), token, userid=userid, folder_path=list(path_tup)
    )
    if level.get("items"):
        _BATCH_FOLDER_LEVEL_CACHE[cache_key] = level
        if not path_tup:
            root_names = [
                it["path"] if it.get("kind") == "file" else it.get("name", "")
                for it in level["items"]
                if it.get("name") or it.get("path")
            ]
            if root_names:
                _BATCH_SUBJECTS_CACHE[(str(uid), str(cid))] = root_names
        return level

    # Fallback when root subject loader / mock provides flat subject names
    if not path_tup:
        names = await get_or_fetch_batch_subjects(uid, cid, batch_doc, force_refresh=force_refresh)
        if names:
            return _strings_to_level(names)
    return level


def _format_loc_line(folder_path: list[str] | None, wrapper_label: str = "", is_folder_course: bool = False) -> str:
    if not is_folder_course and not folder_path:
        return ""
    loc = _join_folder_path(wrapper_label or "Home", *(folder_path or []))
    return f"\n📂 <b>Folder:</b> <code>{html.escape(loc)}</code>"


def build_topics_selector_keyboard(
    cid,
    subject_names: list[str],
    selected_subjects: list[str] | None,
    page: int = 0,
    level_items: list[dict] | None = None,
    folder_path: list[str] | None = None,
    is_folder_course: bool = False,
) -> KM:
    """Build inline tap-to-toggle + folder drill-down keyboard for saved batch topic/subject selection."""
    selected_keys = {
        _norm_path_key(x)
        for x in (selected_subjects or [])
        if str(x).strip()
    }
    all_active = not selected_keys
    cur_items = level_items if level_items is not None else _strings_to_level(subject_names).get("items", [])
    cur_path = list(folder_path or [])
    rows = []

    if cur_path:
        cur_full = _join_folder_path(*cur_path)
        w_state = _path_selection_state(cur_full, selected_keys, "folder")
        w_icon = "✅" if w_state in ("exact", "ancestor") else ("◐" if w_state == "partial" else "⬜")
        rows.append(
            [
                KB("⬆️ Back", callback_data=f"set_subj:b:{cid}", style="primary"),
                KB(f"{w_icon} Whole Folder", callback_data=f"set_subj:w:{cid}", style="success" if w_state in ("exact", "ancestor") else None),
            ]
        )

    rows.append(
        [
            KB(
                "🌐 All Topics ✅" if all_active else "🌐 Select All Topics",
                callback_data=f"set_subj:all:{cid}",
                style="success" if all_active else "primary",
            )
        ]
    )

    page_size = 8
    total = len(cur_items)
    total_pages = max(1, (total + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * page_size
    end = min(start + page_size, total)

    for idx in range(start, end):
        it = cur_items[idx]
        kind = it.get("kind", "subject")
        iname = it.get("name", "")
        ipath = it.get("path", iname)
        state = _path_selection_state(ipath, selected_keys, kind)
        icon = "✅" if state in ("exact", "ancestor") else ("◐" if state == "partial" else "⬜")
        btn_style = "success" if state in ("exact", "ancestor") else ("primary" if state == "partial" else None)
        if kind == "folder":
            rows.append(
                [
                    KB(f"{icon} {iname[:36]}", callback_data=f"set_subj:t:{idx}:{safe_page}:{cid}", style=btn_style),
                    KB("📂 Open", callback_data=f"set_subj:o:{idx}:{cid}"),
                ]
            )
        elif kind == "file":
            fic = _folder_item_icon(it)
            rows.append(
                [KB(f"{icon} {fic} {iname[:43]}", callback_data=f"set_subj:t:{idx}:{safe_page}:{cid}", style=btn_style)]
            )
        else:
            fic = _folder_item_icon(it)
            prefix = f"{fic} " if fic else ""
            rows.append(
                [KB(f"{icon} {prefix}{iname[:45]}", callback_data=f"set_subj:t:{idx}:{safe_page}:{cid}", style=btn_style)]
            )

    if total_pages > 1:
        nav_row = []
        if safe_page > 0:
            nav_row.append(KB("⬅️ Prev", callback_data=f"set_subj:p:{safe_page - 1}:{cid}", style="primary"))
        nav_row.append(KB(f"📄 {safe_page + 1}/{total_pages}", callback_data="noop_subj"))
        if safe_page < total_pages - 1:
            nav_row.append(KB("Next ➡️", callback_data=f"set_subj:p:{safe_page + 1}:{cid}", style="primary"))
        rows.append(nav_row)

    rows.append(
        [
            KB("🔄 Refresh List", callback_data=f"set_subj:r:{cid}", style="primary"),
            KB("⌨️ Manual Input", callback_data=f"batch_action:subjects_custom:{cid}"),
        ]
    )
    rows.append([KB("🔙 Back to Manage Batch", callback_data=f"manage_batch:{cid}", style="primary")])
    return KM(rows)


# ==========================================
# 2B. PER-SUBJECT TARGET GROUP ROUTING
# ==========================================
_ACTIVE_SUBJ_GRP_PROMPTS: dict[int, asyncio.Task] = {}


def _subj_route_hash(route_key: str) -> str:
    """Short stable callback-safe ID for a normalized subject/folder route key."""
    return hashlib.sha1(str(route_key or "").encode("utf-8")).hexdigest()[:8]


def _cancel_subj_grp_prompt(chat_id: int):
    """Cancel any active Subject Group input prompt in chat_id silently."""
    task = _ACTIVE_SUBJ_GRP_PROMPTS.pop(int(chat_id), None)
    if task and not task.done():
        task.cancel()


def _track_subj_grp_prompt(chat_id: int, coro, client=None, message=None) -> asyncio.Task:
    """Start a tracked Subject Group prompt, cancelling any prior one in chat_id."""
    cid_key = int(chat_id)
    _cancel_subj_grp_prompt(cid_key)

    async def _runner():
        try:
            await coro
        except RateLimitError as rle:
            LOGGER.warning(f"[SavedBatches 429] Subject group prompt paused: {rle}")
            text = rate_limit_cooldown_text(
                "⏳ RATE LIMIT COOLDOWN ACTIVE",
                url_or_host=_extract_host_from_rl_error(rle),
            )
            if message is not None:
                try:
                    await edit_ui_message(client, message, text)
                except Exception:
                    pass
            elif client is not None:
                try:
                    await client.send_message(cid_key, text)
                except Exception:
                    pass

    task = asyncio.create_task(_runner())
    _ACTIVE_SUBJ_GRP_PROMPTS[cid_key] = task

    def _cleanup(done_task: asyncio.Task):
        if _ACTIVE_SUBJ_GRP_PROMPTS.get(cid_key) is done_task:
            _ACTIVE_SUBJ_GRP_PROMPTS.pop(cid_key, None)

    task.add_done_callback(_cleanup)
    return task


def format_subject_groups_label(raw_groups) -> str:
    mapped = db_instance.normalize_subject_groups_map(raw_groups)
    if not mapped:
        return "Default Group"
    if len(mapped) == 1:
        disp, gid = next(iter(mapped.values()))
        return f"{disp[:18]} -> {gid}"
    return f"{len(mapped)} Custom"


def build_delete_subject_groups_keyboard(cid, raw_groups) -> KM:
    """Build inline list with one-tap delete buttons for all mapped subject groups."""
    mapped = db_instance.normalize_subject_groups_map(raw_groups)
    rows = []
    for key, (disp, gid) in mapped.items():
        rh = _subj_route_hash(key)
        gid_tail = str(gid)[-6:]
        label = f"🗑️ {disp[:28]} → {gid_tail}"
        rows.append([KB(label, callback_data=f"subj_grp:d:{rh}:{cid}", style="danger")])
    if len(mapped) > 1:
        rows.append([KB(f"🗑️ Clear All ({len(mapped)})", callback_data=f"subj_grp:c:{cid}", style="danger")])
    rows.append([KB("🔙 Back to Subject Groups", callback_data=f"batch_action:subj_groups:{cid}", style="primary")])
    return KM(rows)


def format_delete_subject_groups_text(cid, batch_name: str, default_gid, raw_groups) -> str:
    """Format header text for the delete subject-group mappings menu."""
    mapped = db_instance.normalize_subject_groups_map(raw_groups)
    cname = html.escape(str(batch_name or "Unknown"))
    if mapped:
        lines = "\n".join(
            f"• <b>{html.escape(disp[:34])}</b> → <code>{html.escape(gid)}</code>"
            for disp, gid in list(mapped.values())[:15]
        )
        more = f"\n<i>+{len(mapped) - 15} more...</i>" if len(mapped) > 15 else ""
        body = f"{lines}{more}"
        hint = "<i>Jis subject ka custom group hatana hai uske <b>🗑️</b> button par tap karein (wo wapas default group me jayega):</i>"
    else:
        body = "<i>Koi custom subject group set nahi hai.</i>"
        hint = ""
    return (
        f"<blockquote><b>🗑️ DELETE SUBJECT GROUP</b></blockquote>\n\n"
        f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📚 <b>Batch:</b> {cname}\n"
        f"🏠 <b>Default Group:</b> <code>{html.escape(str(default_gid or 'N/A'))}</code></blockquote>\n\n"
        f"<blockquote>{body}</blockquote>"
        + (f"\n\n{hint}" if hint else "")
    )


def build_subject_groups_keyboard(
    cid,
    subject_names: list[str],
    raw_groups,
    page: int = 0,
    level_items: list[dict] | None = None,
    folder_path: list[str] | None = None,
) -> KM:
    """Build inline selector (with folder drill-down) to map subjects/nested folders to custom Telegram groups."""
    mapped = db_instance.normalize_subject_groups_map(raw_groups)
    mapped_keys = set(mapped.keys())
    cur_items = level_items if level_items is not None else _strings_to_level(subject_names).get("items", [])
    cur_path = list(folder_path or [])
    rows = []

    if cur_path:
        rows.append(
            [
                KB("⬆️ Back", callback_data=f"subj_grp:b:{cid}", style="primary"),
                KB("📍 Map This Folder", callback_data=f"subj_grp:w:{cid}"),
            ]
        )

    page_size = 8
    total = len(cur_items)
    total_pages = max(1, (total + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * page_size
    end = min(start + page_size, total)

    for idx in range(start, end):
        it = cur_items[idx]
        kind = it.get("kind", "subject")
        iname = it.get("name", "")
        ipath = it.get("path", iname)
        custom_entry = mapped.get(_norm_path_key(ipath))
        has_child_map = _has_child_key(ipath, mapped_keys, kind)
        icon = "📍" if custom_entry else ("◐" if has_child_map else (_folder_item_icon(it) or "📂"))
        suffix = f" ({custom_entry[1][-6:]})" if custom_entry else (" •" if has_child_map else "")
        max_name = max(10, (32 if kind == "folder" else 42) - len(suffix))
        btn_style = "success" if custom_entry else ("primary" if has_child_map else None)
        if kind == "folder":
            rows.append(
                [
                    KB(f"{icon} {iname[:max_name]}{suffix}", callback_data=f"subj_grp:s:{idx}:{safe_page}:{cid}", style=btn_style),
                    KB("📂 Open", callback_data=f"subj_grp:o:{idx}:{cid}"),
                ]
            )
        else:
            rows.append(
                [KB(f"{icon} {iname[:max_name]}{suffix}", callback_data=f"subj_grp:s:{idx}:{safe_page}:{cid}", style=btn_style)]
            )

    if total_pages > 1:
        nav_row = []
        if safe_page > 0:
            nav_row.append(KB("⬅️ Prev", callback_data=f"subj_grp:p:{safe_page - 1}:{cid}", style="primary"))
        nav_row.append(KB(f"📄 {safe_page + 1}/{total_pages}", callback_data="noop_subj"))
        if safe_page < total_pages - 1:
            nav_row.append(KB("Next ➡️", callback_data=f"subj_grp:p:{safe_page + 1}:{cid}", style="primary"))
        rows.append(nav_row)

    if mapped:
        rows.append(
            [KB(f"🗑️ Delete Group ({len(mapped)})", callback_data=f"subj_grp:m:{cid}", style="danger")]
        )

    rows.append(
        [
            KB("🔄 Refresh List", callback_data=f"subj_grp:r:{cid}", style="primary"),
            KB("⌨️ Manual Map", callback_data=f"batch_action:subj_grp_manual:{cid}"),
        ]
    )
    rows.append([KB("🔙 Back to Manage Batch", callback_data=f"manage_batch:{cid}", style="primary")])
    return KM(rows)


def format_subject_groups_text(
    cid,
    batch_name: str,
    default_gid,
    subject_names: list[str],
    raw_groups,
    folder_path: list[str] | None = None,
    wrapper_label: str = "",
    is_folder_course: bool = False,
) -> str:
    """Format header & active mapping overview for per-subject group routing."""
    mapped = db_instance.normalize_subject_groups_map(raw_groups)
    cname = html.escape(str(batch_name or "Unknown"))
    if mapped:
        lines = "\n".join(
            f"• <b>{html.escape(disp[:34])}</b> → <code>{html.escape(gid)}</code>"
            for disp, gid in list(mapped.values())[:10]
        )
        more = f"\n<i>+{len(mapped) - 10} more...</i>" if len(mapped) > 10 else ""
        map_block = f"{lines}{more}"
    else:
        map_block = "<i>Abhi koi custom subject group set nahi hai (sab default group me jayenge).</i>"

    loc_line = _format_loc_line(folder_path, wrapper_label, is_folder_course)
    hint = (
        "<i>Subject/folder par tap karke alag Group/Channel ID set karein — folder ke andar jaane ke liye <b>📂 Open</b> dabayein:</i>"
        if (subject_names or is_folder_course)
        else "⚠️ <i>Live subjects load nahi hue — <b>Manual Map</b> use karein ya <b>Refresh List</b> dabayein.</i>"
    )
    return (
        f"<blockquote><b>📍 SUBJECT-WISE GROUP ROUTING</b></blockquote>\n\n"
        f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📚 <b>Batch:</b> {cname}\n"
        f"🏠 <b>Default Group:</b> <code>{html.escape(str(default_gid or 'N/A'))}</code>{loc_line}</blockquote>\n\n"
        f"<blockquote>{map_block}</blockquote>\n\n"
        f"{hint}"
    )


async def prompt_subject_group_id(
    client, message, uid: int, cid: str, subject_name: str, default_gid
):
    """Listen for a custom target group_id (or 'default'/'off') for one subject."""
    back_markup = KM([[KB("🔙 Back to Subject Groups", callback_data=f"batch_action:subj_groups:{cid}", style="primary")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=120)
    except ListenerCancelled:
        try:
            await edit_ui_message(client, message, "❌ <b>Cancelled!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return
    except asyncio.TimeoutError:
        try:
            await edit_ui_message(client, message, "⏰ <b>Timed out!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return

    raw_val = (user_msg.text or "").strip() if user_msg else ""
    try:
        await user_msg.delete()
    except Exception:
        pass

    if raw_val.lower() in {"/cancel", "cancel"}:
        b = await find_batch_by_cid(cid)
        if b:
            snames = await get_or_fetch_batch_subjects(uid, cid, b)
            await edit_ui_message(
                client,
                message,
                format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), snames, b.get("subject_groups")),
                reply_markup=build_subject_groups_keyboard(cid, snames, b.get("subject_groups"), page=0),
            )
        return

    if raw_val.lower() in {"off", "none", "null", "default", "reset", "remove", "clear"}:
        updated = await db_instance.update_batch_subject_group(cid, subject_name, None)
        b = await find_batch_by_cid(cid)
        snames = await get_or_fetch_batch_subjects(uid, cid, b) if b else []
        await edit_ui_message(
            client,
            message,
            f"<blockquote><b>🏠 SUBJECT RESET TO DEFAULT GROUP</b>\n"
            f"📖 <b>Subject:</b> {html.escape(subject_name)}\n"
            f"👥 <b>Target:</b> <code>{html.escape(str(default_gid or 'N/A'))}</code></blockquote>",
            reply_markup=build_subject_groups_keyboard(cid, snames, updated, page=0),
        )
        return

    if not raw_val.lstrip("-").isdigit():
        await edit_ui_message(
            client,
            message,
            "<blockquote><b>❌ INVALID GROUP ID</b></blockquote>\n\n"
            "Valid numeric Group/Channel ID bhejein (jaise <code>-1001234567890</code>) ya <code>default</code> bhejein.",
            reply_markup=back_markup,
        )
        return

    ok = await set_chat(client, raw_val, message)
    if not ok:
        return

    updated = await db_instance.update_batch_subject_group(cid, subject_name, raw_val)
    b = await find_batch_by_cid(cid)
    snames = await get_or_fetch_batch_subjects(uid, cid, b) if b else []
    active_topics = html.escape(format_topics_label((b or {}).get("selected_subjects")))
    kb_rows = [[KB("▶️ Upload / Resume Now", callback_data=f"batch_action:resume:{cid}", style="success")]]
    kb_rows.extend(build_subject_groups_keyboard(cid, snames, updated, page=0).inline_keyboard)
    await edit_ui_message(
        client,
        message,
        f"<blockquote><b>✅ SUBJECT GROUP UPDATED</b></blockquote>\n\n"
        f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📖 <b>Subject:</b> {html.escape(subject_name)}\n"
        f"📍 <b>Target Group:</b> <code>{html.escape(raw_val)}</code>\n"
        f"🗂 <b>Active Topics:</b> <code>{active_topics}</code></blockquote>\n\n"
        f"<i>Start karne ke liye neeche <b>▶️ Upload / Resume Now</b> dabayein (ya Auto-Upload ka wait karein).</i>",
        reply_markup=KM(kb_rows),
    )


async def prompt_manual_subject_group(client, message, uid: int, cid: str, default_gid):
    """Listen for 'Subject Name | -1001234567890' or 'Subject Name | default'."""
    back_markup = KM([[KB("🔙 Back to Subject Groups", callback_data=f"batch_action:subj_groups:{cid}", style="primary")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=120)
    except ListenerCancelled:
        try:
            await edit_ui_message(client, message, "❌ <b>Cancelled!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return
    except asyncio.TimeoutError:
        try:
            await edit_ui_message(client, message, "⏰ <b>Timed out!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return

    raw_val = (user_msg.text or "").strip() if user_msg else ""
    try:
        await user_msg.delete()
    except Exception:
        pass

    if raw_val.lower() in {"/cancel", "cancel"}:
        b = await find_batch_by_cid(cid)
        if b:
            snames = await get_or_fetch_batch_subjects(uid, cid, b)
            await edit_ui_message(
                client,
                message,
                format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), snames, b.get("subject_groups")),
                reply_markup=build_subject_groups_keyboard(cid, snames, b.get("subject_groups"), page=0),
            )
        return

    if "|" not in raw_val:
        await edit_ui_message(
            client,
            message,
            "<blockquote><b>❌ INVALID FORMAT</b></blockquote>\n\n"
            "Format: <code>Subject Name | -1001234567890</code>\n"
            "Reset karne ke liye: <code>Subject Name | default</code>",
            reply_markup=back_markup,
        )
        return

    subj_part, gid_part = (x.strip() for x in raw_val.split("|", 1))
    if not subj_part:
        await edit_ui_message(
            client,
            message,
            "<blockquote><b>❌ SUBJECT NAME EMPTY</b></blockquote>",
            reply_markup=back_markup,
        )
        return

    if gid_part.lower() in {"off", "none", "null", "default", "reset", "remove", "clear"}:
        updated = await db_instance.update_batch_subject_group(cid, subj_part, None)
        b = await find_batch_by_cid(cid)
        snames = await get_or_fetch_batch_subjects(uid, cid, b) if b else []
        await edit_ui_message(
            client,
            message,
            f"<blockquote><b>🏠 SUBJECT RESET TO DEFAULT</b>\n"
            f"📖 <b>Subject:</b> {html.escape(subj_part)}\n"
            f"👥 <b>Target:</b> <code>{html.escape(str(default_gid or 'N/A'))}</code></blockquote>",
            reply_markup=build_subject_groups_keyboard(cid, snames, updated, page=0),
        )
        return

    if not gid_part.lstrip("-").isdigit():
        await edit_ui_message(
            client,
            message,
            "<blockquote><b>❌ INVALID GROUP ID</b></blockquote>\n\n"
            "Valid numeric Group/Channel ID bhejein (jaise <code>-1001234567890</code>).",
            reply_markup=back_markup,
        )
        return

    ok = await set_chat(client, gid_part, message)
    if not ok:
        return

    updated = await db_instance.update_batch_subject_group(cid, subj_part, gid_part)
    b = await find_batch_by_cid(cid)
    snames = await get_or_fetch_batch_subjects(uid, cid, b) if b else []
    active_topics = html.escape(format_topics_label((b or {}).get("selected_subjects")))
    kb_rows = [[KB("▶️ Upload / Resume Now", callback_data=f"batch_action:resume:{cid}", style="success")]]
    kb_rows.extend(build_subject_groups_keyboard(cid, snames, updated, page=0).inline_keyboard)
    await edit_ui_message(
        client,
        message,
        f"<blockquote><b>✅ SUBJECT GROUP SAVED</b></blockquote>\n\n"
        f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📖 <b>Subject:</b> {html.escape(subj_part)}\n"
        f"📍 <b>Target Group:</b> <code>{html.escape(gid_part)}</code>\n"
        f"🗂 <b>Active Topics:</b> <code>{active_topics}</code></blockquote>\n\n"
        f"<i>Start karne ke liye neeche <b>▶️ Upload / Resume Now</b> dabayein (ya Auto-Upload ka wait karein).</i>",
        reply_markup=KM(kb_rows),
    )


@_rate_limit_callback_safe
async def handle_subject_groups_callback(client, query):
    """Handle subj_grp:* inline callbacks (select, paginate, refresh)."""
    parts = str(query.data or "").split(":")
    sub_action = parts[1] if len(parts) > 1 else ""
    cid = parts[-1]
    uid = query.from_user.id

    b = await find_batch_by_cid(cid)
    if not can_view_batch(uid, b):
        await query.answer("❌ Batch not found.", show_alert=True)
        return

    cur_path = _get_browse_path(uid, cid, "grp")
    if sub_action in {"m", "d", "c"}:
        _cancel_subj_grp_prompt(query.message.chat.id)
        mapped = db_instance.normalize_subject_groups_map(b.get("subject_groups"))
        if sub_action == "m":
            if not mapped:
                await query.answer("ℹ️ Koi custom subject group set nahi hai.", show_alert=True)
                return
            await query.answer()
            await edit_ui_message(
                client,
                query.message,
                format_delete_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), b.get("subject_groups")),
                reply_markup=build_delete_subject_groups_keyboard(cid, b.get("subject_groups")),
            )
            return

        if sub_action == "d" and len(parts) >= 4:
            target_hash = parts[2]
            matched_entry = next(
                ((k, disp, gid) for k, (disp, gid) in mapped.items() if _subj_route_hash(k) == target_hash),
                None,
            )
            if not matched_entry:
                await query.answer("⚠️ Mapping already removed.", show_alert=False)
                updated = b.get("subject_groups") or []
            else:
                _, disp, _ = matched_entry
                updated = await db_instance.update_batch_subject_group(cid, disp, None)
                await query.answer(f"🗑️ Removed: {disp[:30]}", show_alert=False)
            rem_mapped = db_instance.normalize_subject_groups_map(updated)
            if rem_mapped:
                await edit_ui_message(
                    client,
                    query.message,
                    format_delete_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), updated),
                    reply_markup=build_delete_subject_groups_keyboard(cid, updated),
                )
            else:
                level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path)
                cur_items = level.get("items") or []
                subject_names = [it["path"] for it in cur_items]
                await edit_ui_message(
                    client,
                    query.message,
                    format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), subject_names, updated, folder_path=cur_path, wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
                    reply_markup=build_subject_groups_keyboard(cid, subject_names, updated, page=0, level_items=cur_items, folder_path=cur_path),
                )
            return

        if sub_action == "c":
            updated = await db_instance.clear_batch_subject_groups(cid)
            await query.answer("🗑️ Saare custom subject groups delete ho gaye.", show_alert=False)
            level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path)
            cur_items = level.get("items") or []
            subject_names = [it["path"] for it in cur_items]
            await edit_ui_message(
                client,
                query.message,
                format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), subject_names, updated, folder_path=cur_path, wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
                reply_markup=build_subject_groups_keyboard(cid, subject_names, updated, page=0, level_items=cur_items, folder_path=cur_path),
            )
            return

    if sub_action == "r":
        _cancel_subj_grp_prompt(query.message.chat.id)
        await query.answer("🔄 Refreshing subjects...", show_alert=False)
        level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path, force_refresh=True)
        if cur_path and not level.get("items"):
            cur_path = []
            _set_browse_path(uid, cid, "grp", [])
            level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=[], force_refresh=False)
        cur_items = level.get("items") or []
        subject_names = [it["path"] for it in cur_items]
        await edit_ui_message(
            client,
            query.message,
            format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), subject_names, b.get("subject_groups"), folder_path=cur_path, wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
            reply_markup=build_subject_groups_keyboard(cid, subject_names, b.get("subject_groups"), page=0, level_items=cur_items, folder_path=cur_path),
        )
        return

    level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path)
    cur_items = level.get("items") or []
    subject_names = [it["path"] for it in cur_items]

    if sub_action == "b":
        _cancel_subj_grp_prompt(query.message.chat.id)
        if cur_path:
            cur_path.pop()
            _set_browse_path(uid, cid, "grp", cur_path)
        await query.answer()
        level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path)
        cur_items = level.get("items") or []
        subject_names = [it["path"] for it in cur_items]
        await edit_ui_message(
            client,
            query.message,
            format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), subject_names, b.get("subject_groups"), folder_path=cur_path, wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
            reply_markup=build_subject_groups_keyboard(cid, subject_names, b.get("subject_groups"), page=0, level_items=cur_items, folder_path=cur_path),
        )
        return

    if sub_action == "o" and len(parts) >= 4 and parts[2].isdigit():
        idx = int(parts[2])
        if 0 <= idx < len(cur_items) and cur_items[idx].get("kind") == "folder":
            next_path = cur_path + [cur_items[idx]["name"]]
            next_level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=next_path)
            if not (next_level.get("items") or []):
                await query.answer("📭 Khali folder", show_alert=False)
                return
            _set_browse_path(uid, cid, "grp", next_path)
            await query.answer()
            n_items = next_level["items"]
            n_names = [it["path"] for it in n_items]
            await edit_ui_message(
                client,
                query.message,
                format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), n_names, b.get("subject_groups"), folder_path=next_path, wrapper_label=next_level.get("wrapper_label", ""), is_folder_course=bool(next_level.get("is_folder_course"))),
                reply_markup=build_subject_groups_keyboard(cid, n_names, b.get("subject_groups"), page=0, level_items=n_items, folder_path=next_path),
            )
            return
        await query.answer("⚠️ Folder unavailable", show_alert=False)
        return

    if sub_action == "p" and len(parts) >= 4 and parts[2].isdigit():
        safe_page = int(parts[2])
        await query.answer()
        await edit_ui_message(
            client,
            query.message,
            format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), subject_names, b.get("subject_groups"), folder_path=cur_path, wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
            reply_markup=build_subject_groups_keyboard(cid, subject_names, b.get("subject_groups"), page=safe_page, level_items=cur_items, folder_path=cur_path),
        )
        return

    if sub_action == "w" and cur_path:
        target_subject = _join_folder_path(*cur_path)
        target_key = _norm_path_key(target_subject)
        mapped = db_instance.normalize_subject_groups_map(b.get("subject_groups"))
        cur_entry = mapped.get(target_key)
        cur_gid_label = cur_entry[1] if cur_entry else f"Default ({b.get('group_id', 'N/A')})"
        prompt_rows = []
        if cur_entry:
            prompt_rows.append([KB("🗑️ Delete This Group", callback_data=f"subj_grp:d:{_subj_route_hash(target_key)}:{cid}", style="danger")])
        prompt_rows.append([KB("🔙 Cancel", callback_data=f"batch_action:subj_groups:{cid}", style="danger")])
        await query.answer()
        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>📍 SET GROUP FOR SUBJECT / FOLDER</b></blockquote>\n\n"
            f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📖 <b>Target:</b> {html.escape(target_subject)}\n"
            f"📌 <b>Current:</b> <code>{html.escape(str(cur_gid_label))}</code></blockquote>\n\n"
            f"Naya Group/Channel ID bhejein (e.g. <code>-1001234567890</code> — bot ko admin banayein pehle).\n"
            f"Default batch group par wapas karne ke liye <code>default</code> bhejein <i>(120s timeout, <code>/cancel</code> to abort)</i>:",
            reply_markup=KM(prompt_rows),
        )
        _track_subj_grp_prompt(query.message.chat.id, prompt_subject_group_id(client, query.message, uid, cid, target_subject, b.get("group_id")), client=client, message=query.message)
        return

    if sub_action == "s" and len(parts) >= 5 and parts[2].isdigit():
        idx = int(parts[2])
        if 0 <= idx < len(cur_items):
            target_subject = cur_items[idx]["path"]
            target_key = _norm_path_key(target_subject)
            mapped = db_instance.normalize_subject_groups_map(b.get("subject_groups"))
            cur_entry = mapped.get(target_key)
            cur_gid_label = cur_entry[1] if cur_entry else f"Default ({b.get('group_id', 'N/A')})"
            prompt_rows = []
            if cur_entry:
                prompt_rows.append([KB("🗑️ Delete This Group", callback_data=f"subj_grp:d:{_subj_route_hash(target_key)}:{cid}", style="danger")])
            prompt_rows.append([KB("🔙 Cancel", callback_data=f"batch_action:subj_groups:{cid}", style="danger")])
            await query.answer()
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>📍 SET GROUP FOR SUBJECT</b></blockquote>\n\n"
                f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📖 <b>Subject:</b> {html.escape(target_subject)}\n"
                f"📌 <b>Current:</b> <code>{html.escape(str(cur_gid_label))}</code></blockquote>\n\n"
                f"Naya Group/Channel ID bhejein (e.g. <code>-1001234567890</code> — bot ko admin banayein pehle).\n"
                f"Default batch group par wapas karne ke liye <code>default</code> bhejein <i>(120s timeout, <code>/cancel</code> to abort)</i>:",
                reply_markup=KM(prompt_rows),
            )
            _track_subj_grp_prompt(query.message.chat.id, prompt_subject_group_id(client, query.message, uid, cid, target_subject, b.get("group_id")), client=client, message=query.message)
            return
        await query.answer("⚠️ List outdated — refreshing...", show_alert=False)
        level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path, force_refresh=True)
        cur_items = level.get("items") or []
        subject_names = [it["path"] for it in cur_items]
        await edit_ui_message(
            client,
            query.message,
            format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), subject_names, b.get("subject_groups"), folder_path=cur_path, wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
            reply_markup=build_subject_groups_keyboard(cid, subject_names, b.get("subject_groups"), page=0, level_items=cur_items, folder_path=cur_path),
        )
        return

    await query.answer()


def format_topics_selector_text(
    cid,
    batch_name: str,
    subject_names: list[str],
    selected_subjects: list[str] | None,
    folder_path: list[str] | None = None,
    wrapper_label: str = "",
    is_folder_course: bool = False,
) -> str:
    """Format header and status text for the saved batch topic/subject selector."""
    clean_sel = [" ".join(str(x).split()) for x in (selected_subjects or []) if str(x).strip()]
    cname = html.escape(str(batch_name or "Unknown"))
    if not clean_sel:
        status_line = "🌐 <b>All Topics</b> <i>(sabhi topics/subjects extract honge)</i>"
    else:
        joined = ", ".join(f"<code>{html.escape(s)}</code>" for s in clean_sel[:8])
        more = f" <i>+{len(clean_sel) - 8} more</i>" if len(clean_sel) > 8 else ""
        status_line = f"✅ <b>{len(clean_sel)} Selected:</b> {joined}{more}"

    loc_line = _format_loc_line(folder_path, wrapper_label, is_folder_course)
    if not subject_names and not is_folder_course:
        return (
            f"<blockquote><b>📚 BATCH TOPICS &amp; SUBJECTS</b></blockquote>\n\n"
            f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Batch:</b> {cname}\n"
            f"📌 <b>Active:</b> {status_line}{loc_line}</blockquote>\n\n"
            f"⚠️ <i>Could not fetch live topics right now. Try <b>Refresh List</b>, <b>Manual Input</b>, or <b>All Topics</b>.</i>"
        )

    return (
        f"<blockquote><b>📚 BATCH TOPICS &amp; SUBJECTS</b></blockquote>\n\n"
        f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📚 <b>Batch:</b> {cname}\n"
        f"📌 <b>Active:</b> {status_line}{loc_line}</blockquote>\n\n"
        f"<i>Tap items to toggle — folder ke andar ke sub-folders choose karne ke liye <b>📂 Open</b> dabayein:</i>"
    )


async def prompt_custom_subjects(client, message, uid: int, cid: str, subject_names: list[str]):
    """Listen for comma-separated topic numbers/names or 'all' for a saved batch."""
    back_markup = KM([[KB("🔙 Back to Topics", callback_data=f"batch_action:subjects:{cid}", style="primary")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=120)
    except ListenerCancelled:
        try:
            await edit_ui_message(client, message, "❌ <b>Cancelled!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return
    except asyncio.TimeoutError:
        try:
            await edit_ui_message(
                client,
                message,
                "⏳ <b>Topic Input Timed Out!</b>\n\n<i>Dobara try karne ke liye neeche button dabaye.</i>",
                reply_markup=back_markup,
            )
        except Exception:
            pass
        return
    except Exception:
        return

    raw_text = (user_msg.text or "").strip() if user_msg else ""
    try:
        await user_msg.delete()
    except Exception:
        pass
    if raw_text.lower() in {"/cancel", "cancel"}:
        await edit_ui_message(client, message, "❌ <b>Cancelled!</b>", reply_markup=back_markup)
        return

    b = await find_batch_by_cid(cid)
    if not can_view_batch(uid, b):
        await edit_ui_message(client, message, "❌ <b>Batch not found.</b>", reply_markup=back_close_keyboard())
        return

    low = raw_text.lower()
    new_sel: list[str] = []
    if low not in ("all", "a", "*"):
        tokens = [t.strip() for t in raw_text.split(",") if t.strip()]
        if not tokens:
            await edit_ui_message(client, message, "❌ <b>Empty selection.</b>", reply_markup=back_markup)
            return
        if subject_names and all(t.isdigit() for t in tokens):
            for t in tokens:
                idx = int(t) - 1
                if 0 <= idx < len(subject_names) and subject_names[idx] not in new_sel:
                    new_sel.append(subject_names[idx])
        else:
            by_cf = {s.casefold(): s for s in subject_names}
            for t in tokens:
                new_sel.append(by_cf.get(t.casefold(), t))
        if not new_sel:
            await edit_ui_message(client, message, "❌ <b>No valid topics matched.</b>", reply_markup=back_markup)
            return

    await db_instance.update_batch_subjects(cid, new_sel)
    text = format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, new_sel)
    await edit_ui_message(
        client,
        message,
        text,
        reply_markup=build_topics_selector_keyboard(cid, subject_names, new_sel, page=0),
    )


# ==========================================
# 3. INLINE CALLBACK HANDLERS
# ==========================================
@_rate_limit_callback_safe
async def handle_batch_manager(client, query):
    """Handle show_batch_list[:page], manage_batch:<cid>, confirm_del:<cid>, batch_action:<act>:<cid>, deleted_batches:<page>, restore_batch:<cid>."""
    data = query.data
    uid = query.from_user.id

    if data == "show_batch_list" or data.startswith("show_batch_list:"):
        await _safe_cb_answer(query)
        page = 0
        if ":" in data:
            raw_p = data.split(":", 1)[1].strip()
            page = int(raw_p) if raw_p.isdigit() else 0

        batches = await db_instance.get_visible_batches(uid, limit=200)
        is_adm = db_instance.is_admin(uid)
        if not batches:
            kb_rows = []
            if is_adm:
                kb_rows.append([KB("🗑️ Deleted Batches & Logs", callback_data="deleted_batches:0", style="danger")])
            h_txt, h_st = get_ui_btn("home", "🏠 Home", "primary")
            c_txt, c_st = get_ui_btn("close", "❌ Close", "danger")
            kb_rows.append([KB(h_txt, callback_data="home", style=h_st), KB(c_txt, callback_data="close", style=c_st)])
            await edit_ui_message(
                client,
                query.message,
                "<blockquote><b>📭 NO SAVED BATCHES</b></blockquote>\n\n"
                "<i>Tap <b>Select AppX / ClassX App</b> on the home menu to add your first batch.</i>",
                reply_markup=KM(kb_rows),
            )
            return

        page_size = 20
        total_pages = max(1, (len(batches) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        chunk = batches[page * page_size : (page + 1) * page_size]

        rows = []
        for b in chunk:
            cid = b.get("course_id")
            cname = str(b.get("select", "Batch"))[:24]
            sched_tag = " ⏰" if b.get("time") else ""
            tag = " [Del]" if (is_adm and b.get("user_deleted")) else ""
            rows.append([KB(f"📚 [{cid}] {cname}{sched_tag}{tag}", callback_data=f"manage_batch:{cid}")])
        if total_pages > 1:
            nav = []
            if page > 0:
                nav.append(KB("⬅️ Prev", callback_data=f"show_batch_list:{page - 1}"))
            nav.append(KB(f"📄 {page + 1}/{total_pages}", callback_data=f"show_batch_list:{page}"))
            if page + 1 < total_pages:
                nav.append(KB("Next ➡️", callback_data=f"show_batch_list:{page + 1}"))
            rows.append(nav)
        if is_adm:
            rows.append([KB("🗑️ Deleted Batches & Logs", callback_data="deleted_batches:0", style="danger")])
        rows.append([KB("🏠 Home", callback_data="home", style="primary"), KB("❌ Close", callback_data="close", style="danger")])

        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>📋 SAVED BATCHES ({len(batches)})</b></blockquote>\n\n"
            f"<i>Select a batch below to resume, re-upload, edit settings, or stop:</i>",
            reply_markup=KM(rows),
        )
        return

    if data.startswith("deleted_batches:"):
        if not db_instance.is_admin(uid):
            await _safe_cb_answer(query, "🚫 Admin only!", show_alert=True)
            return
        await _safe_cb_answer(query)
        raw_p = data.split(":", 1)[1].strip()
        page = int(raw_p) if raw_p.isdigit() else 0
        text, markup = await render_deleted_batches_view(page=page)
        await edit_ui_message(client, query.message, text, reply_markup=markup)
        return

    if data.startswith("restore_batch:"):
        if not db_instance.is_admin(uid):
            await _safe_cb_answer(query, "🚫 Admin only!", show_alert=True)
            return
        cid = data.split(":", 1)[1].strip()
        restored = await db_instance.restore_deleted_batch(cid)
        if not restored:
            await _safe_cb_answer(query, "❌ Batch DB me nahi mila (shayad permanently delete ho chuka hai).", show_alert=True)
            return
        try:
            from modules.scheduler import schedule_or_reschedule_batch
            if str(restored.get("time") or "").strip():
                await schedule_or_reschedule_batch(client, cid)
        except Exception as e:
            LOGGER.warning(f"Restore reschedule warning for batch {cid}: {e}")
        await _safe_cb_answer(query, f"✅ Batch {cid} restored!", show_alert=False)
        text, markup = await render_deleted_batches_view(page=0)
        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>✅ BATCH {html.escape(str(cid))} RESTORED</b></blockquote>\n\n{text}",
            reply_markup=markup,
        )
        return

    await _safe_cb_answer(query)

    if data.startswith("manage_batch:"):
        cid = data.split(":", 1)[1]
        b = await find_batch_by_cid(cid)
        if not can_view_batch(uid, b):
            await edit_ui_message(client, query.message, "<blockquote><b>❌ BATCH NOT FOUND</b></blockquote>", reply_markup=back_close_keyboard())
            return

        cname = html.escape(str(b.get("select", "Unknown")))
        gid = b.get("group_id", "N/A")
        status = html.escape(str(b.get("status", "idle")))
        res_val = str(b.get("resolution") or "best")
        res_label = "Best (Auto)" if res_val == "best" else f"{res_val}p"
        sched_val = str(b.get("time") or "").strip()
        sched_label = f"{sched_val} IST" if sched_val else "Not Set"
        topics_label = html.escape(format_topics_label(b.get("selected_subjects")))
        subj_groups_label = html.escape(format_subject_groups_label(b.get("subject_groups")))
        credit_disp = format_credit_display(b.get("credit") or "", fallback_label="Telegram Name")
        cap_key = str(b.get("caption_style") or "1").strip()
        cap_styles = getattr(msg, "CAPTION_STYLES", {}) or {}
        cap_name = html.escape(str((cap_styles.get(cap_key) or cap_styles.get("1") or {}).get("name") or "Classic Hybrid"))

        extra_note = ""
        if db_instance.is_admin(uid) and b.get("user_deleted"):
            extra_note = f"\n👤 <b>Owner:</b> <code>{b.get('user_id')}</code> <i>(Deleted by user)</i>"

        text = (
            f"<blockquote><b>⚙️ MANAGE BATCH</b></blockquote>\n\n"
            f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Batch:</b> {cname}\n"
            f"👥 <b>Target:</b> <code>{gid}</code>\n"
            f"🎞 <b>Quality:</b> <code>{res_label}</code>\n"
            f"🎨 <b>Caption:</b> <code>{cap_name}</code>\n"
            f"⏰ <b>Auto-Upload:</b> <code>{sched_label}</code>\n"
            f"🗂 <b>Topics:</b> <code>{topics_label}</code>\n"
            f"📍 <b>Subj Groups:</b> <code>{subj_groups_label}</code>\n"
            f"🏷 <b>Credit:</b> {credit_disp}\n"
            f"📡 <b>Status:</b> <code>{status}</code>"
            f"{extra_note}</blockquote>"
        )
        res_txt, res_st = get_ui_btn("resume", "▶️ Resume", "success")
        reu_txt, reu_st = get_ui_btn("reupload", "♻️ Full Re-Upload", "primary")
        stp_txt, stp_st = get_ui_btn("stop", "🛑 Stop", "danger")
        del_txt, del_st = get_ui_btn("delete", "🗑️ Delete", "danger")
        buttons = KM(
            [
                [
                    KB(res_txt, callback_data=f"batch_action:resume:{cid}", style=res_st),
                    KB(reu_txt, callback_data=f"batch_action:reupload:{cid}", style=reu_st),
                ],
                [
                    KB("🎞️ Quality", callback_data=f"batch_action:resolution:{cid}"),
                    KB("🎨 Caption Style", callback_data=f"batch_action:capstyle:{cid}"),
                ],
                [
                    KB("⏰ Auto-Upload", callback_data=f"batch_action:schedule:{cid}"),
                    KB("📚 Topics", callback_data=f"batch_action:subjects:{cid}"),
                ],
                [
                    KB("🏷 Credit / Link", callback_data=f"batch_action:credit:{cid}"),
                    KB("📍 Subject Groups", callback_data=f"batch_action:subj_groups:{cid}"),
                ],
                [
                    KB("🧹 Scan & Clean Dups", callback_data=f"batch_action:cleandups:{cid}"),
                ],
                [
                    KB(stp_txt, callback_data=f"batch_action:stop:{cid}", style=stp_st),
                    KB(del_txt, callback_data=f"batch_action:delete:{cid}", style=del_st),
                ],
                [KB("🔙 Back to Batches", callback_data="show_batch_list", style="primary")],
            ]
        )
        await edit_ui_message(client, query.message, text, reply_markup=buttons, disable_web_page_preview=True)
        return

    if data.startswith("confirm_del:"):
        cid = data.split(":", 1)[1]
        b = await find_batch_by_cid(cid)
        if not can_view_batch(uid, b):
            await edit_ui_message(client, query.message, "<blockquote><b>❌ BATCH NOT FOUND</b></blockquote>", reply_markup=back_close_keyboard())
            return

        if db_instance.is_admin(uid):
            res = await delete_batch_data(cid, bot=client, deleted_by=uid)
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>🗑️ BATCH PERMANENTLY DELETED</b></blockquote>\n\n"
                f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📦 <b>Configs Removed:</b> <code>{res['batches_deleted']}</code>\n"
                f"📄 <b>Upload History:</b> <code>{res['files_cleared']}</code>\n"
                f"🪵 <b>Log Cache:</b> <code>{res.get('msg_logs_cleared', 0)}</code>\n"
                f"🗂 <b>Topic Cache:</b> <code>{res['topics_cleared']}</code></blockquote>",
                reply_markup=KM([[KB("🔙 Back to Batches", callback_data="show_batch_list", style="primary")], [KB("🏠 Home", callback_data="home", style="primary")]]),
            )
        else:
            request_stop_batch(cid)
            cancel_batch_scheduler(cid)
            await db_instance.soft_delete_batch_for_user(uid, cid)
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>🗑️ SAVED BATCH REMOVED</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"<i>This batch has been removed from your saved list and schedules.</i>",
                reply_markup=KM([[KB("🔙 Back to Batches", callback_data="show_batch_list", style="primary")], [KB("🏠 Home", callback_data="home", style="primary")]]),
            )
        return

    if data.startswith("batch_action:"):
        _, action, cid = data.split(":", 2)
        b = await find_batch_by_cid(cid)
        if not can_view_batch(uid, b):
            await edit_ui_message(client, query.message, "<blockquote><b>❌ BATCH NOT FOUND</b></blockquote>", reply_markup=back_close_keyboard())
            return

        if action == "resolution":
            cur_res = str(b.get("resolution") or "best")
            cur_label = "Best (Auto)" if cur_res == "best" else f"{cur_res}p"
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>🎞 VIDEO QUALITY</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📌 <b>Current:</b> <code>{cur_label}</code>\n\n"
                f"<i>Select preferred quality for upcoming videos:</i>",
                reply_markup=get_resolution_selector_keyboard(cid, prefix="set_res", include_back=True),
            )
            return

        if action == "capstyle":
            cur_style = str(b.get("caption_style") or "1").strip()
            styles = getattr(msg, "CAPTION_STYLES", {}) or {}
            if cur_style not in styles:
                cur_style = "1"
            cur_name = html.escape(str((styles.get(cur_style) or {}).get("name") or "Classic Hybrid"))
            sample_v, _, _ = _format_item_captions(
                cur_style,
                "Lecture 01 - Number System Basics",
                b.get("select", "Foundation Batch"),
                "Mathematics",
                "Number System",
                "2026-12-23",
                b.get("credit") or "",
                file_seq_id=1,
                raw_ts="2026-12-23",
                folder_path="Mathematics ▸ Number System",
            )
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>🎨 CAPTION STYLE SELECTOR</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code> • 📌 <b>Active:</b> <code>{cur_name}</code>\n\n"
                f"<b>Live Preview:</b>\n{sample_v}",
                reply_markup=get_caption_style_selector_keyboard(cid, current_style=cur_style, include_back=True),
                disable_web_page_preview=True,
            )
            return

        if action == "schedule":
            cur_sched = str(b.get("time") or "").strip() or None
            cur_label = f"{cur_sched} IST" if cur_sched else "Not Set"
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>⏰ DAILY AUTO-UPLOAD SCHEDULE</b></blockquote>\n\n"
                f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📚 <b>Batch:</b> {html.escape(str(b.get('select', 'Unknown')))}\n"
                f"📌 <b>Current:</b> <code>{cur_label}</code></blockquote>\n\n"
                f"<i>Choose an IST preset or enter a custom time to auto-sync new classes daily:</i>",
                reply_markup=get_schedule_selector_keyboard(cid, current_time=cur_sched, include_back=True),
            )
            return

        if action == "schedule_custom":
            cur_sched = str(b.get("time") or "").strip() or None
            cur_label = f"{cur_sched} IST" if cur_sched else "Not Set"
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>⌨️ CUSTOM DAILY SCHEDULE (IST)</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code> • 📌 <b>Current:</b> <code>{cur_label}</code>\n\n"
                f"Send 24-hour <code>HH:MM</code> (e.g. <code>21:30</code>) or <code>off</code> to disable <i>(120s timeout)</i>:",
                reply_markup=KM([[KB("🔙 Cancel", callback_data=f"batch_action:schedule:{cid}", style="danger")]]),
            )
            asyncio.create_task(prompt_custom_schedule(client, query.message, uid, cid))
            return

        if action == "subjects":
            _set_browse_path(uid, cid, "subj", [])
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>⏳ LOADING TOPICS...</b></blockquote>\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>",
            )
            level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=[], force_refresh=False)
            cur_items = level.get("items") or []
            subject_names = [it["path"] for it in cur_items]
            cur_sel = b.get("selected_subjects") or []
            await edit_ui_message(
                client,
                query.message,
                format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, cur_sel, folder_path=[], wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
                reply_markup=build_topics_selector_keyboard(cid, subject_names, cur_sel, page=0, level_items=cur_items, folder_path=[], is_folder_course=bool(level.get("is_folder_course"))),
            )
            return

        if action == "subjects_custom":
            subject_names = await get_or_fetch_batch_subjects(uid, cid, b, force_refresh=False)
            numbered = (
                "\n".join(f"<code>{i + 1}.</code> {html.escape(s[:65])}" for i, s in enumerate(subject_names[:60]))
                if subject_names
                else "<i>(Live list unavailable — send exact topic names separated by commas)</i>"
            )
            more_note = f"\n<i>(+{len(subject_names) - 60} more — use Tap-to-Toggle list or type exact names)</i>" if len(subject_names) > 60 else ""
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>⌨️ CUSTOM TOPIC SELECTION</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n\n"
                f"<blockquote>{numbered}</blockquote>{more_note}\n\n"
                f"Send numbers (e.g. <code>1,3</code>), comma-separated names, or <code>all</code> <i>(120s timeout)</i>:",
                reply_markup=KM([[KB("🔙 Cancel", callback_data=f"batch_action:subjects:{cid}", style="danger")]]),
            )
            asyncio.create_task(
                _run_batch_task_safe(
                    prompt_custom_subjects(client, query.message, uid, cid, subject_names),
                    client=client,
                    message=query.message,
                    prefer_edit=True,
                )
            )
            return

        if action == "subj_groups":
            _cancel_subj_grp_prompt(query.message.chat.id)
            _set_browse_path(uid, cid, "grp", [])
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>⏳ LOADING SUBJECTS...</b></blockquote>\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>",
            )
            level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=[], force_refresh=False)
            cur_items = level.get("items") or []
            subject_names = [it["path"] for it in cur_items]
            await edit_ui_message(
                client,
                query.message,
                format_subject_groups_text(cid, b.get("select", "Unknown"), b.get("group_id"), subject_names, b.get("subject_groups"), folder_path=[], wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
                reply_markup=build_subject_groups_keyboard(cid, subject_names, b.get("subject_groups"), page=0, level_items=cur_items, folder_path=[]),
            )
            return

        if action == "subj_grp_manual":
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>⌨️ MANUAL SUBJECT GROUP MAP</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"🏠 <b>Default Group:</b> <code>{html.escape(str(b.get('group_id', 'N/A')))}</code>\n\n"
                f"<blockquote>• <code>Maths | -1001234567890</code> — Set custom group\n"
                f"• <code>Maths | default</code> — Reset to default group</blockquote>\n\n"
                f"<i>Bot ko target group me pehle Admin banayein (120s timeout, <code>/cancel</code> to abort).</i>",
                reply_markup=KM([[KB("🔙 Cancel", callback_data=f"batch_action:subj_groups:{cid}", style="danger")]]),
            )
            _track_subj_grp_prompt(query.message.chat.id, prompt_manual_subject_group(client, query.message, uid, cid, b.get("group_id")), client=client, message=query.message)
            return

        if action == "credit":
            cur_disp = format_credit_display(b.get("credit") or "", fallback_label="Your Telegram Name")
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>🏷 EDIT CAPTION CREDIT</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📌 <b>Current:</b> {cur_disp}\n\n"
                f"<blockquote>• <code>My Name</code> — Plain name\n"
                f"• <code>My Name | https://t.me/Channel</code> — Name + Link\n"
                f"• <code>My Name | @Channel</code> — Name + Username\n"
                f"• Or send hyperlinked text directly</blockquote>\n\n"
                f"<i>Send <code>no</code> to use your Telegram name, or <code>/cancel</code> to abort.</i>",
                reply_markup=KM([[KB("🔙 Cancel", callback_data=f"manage_batch:{cid}", style="danger")]]),
                disable_web_page_preview=True,
            )
            asyncio.create_task(prompt_custom_credit(client, query.message, uid, cid))
            return

        if action == "delete":
            cname = html.escape(str(b.get("select", "Unknown")))
            if db_instance.is_admin(uid):
                warn_txt = (
                    f"<blockquote><b>⚠️ CONFIRM PERMANENT DELETE (ADMIN)</b></blockquote>\n\n"
                    f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                    f"📚 <b>Batch:</b> {cname}</blockquote>\n\n"
                    f"<i>This will permanently wipe configs, upload history, log cache, and topic mappings.</i>"
                )
            else:
                warn_txt = (
                    f"<blockquote><b>⚠️ CONFIRM DELETE BATCH</b></blockquote>\n\n"
                    f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                    f"📚 <b>Batch:</b> {cname}</blockquote>\n\n"
                    f"<i>Remove this batch from your saved list and active schedules?</i>"
                )
            await edit_ui_message(
                client,
                query.message,
                warn_txt,
                reply_markup=KM(
                    [
                        [KB("🗑️ Yes, Delete", callback_data=f"confirm_del:{cid}", style="danger")],
                        [KB("🔙 Cancel", callback_data=f"manage_batch:{cid}", style="primary")],
                    ]
                ),
            )
            return

        if action == "stop":
            await stop_and_cleanup_batch(cid, user_id=uid)
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>🛑 BATCH STOPPED</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"<i>Active download &amp; progress cards removed from queue.</i>",
                reply_markup=back_close_keyboard(),
            )
            return

        if action == "cleandups":
            target_chats = collect_batch_target_chats(b)
            if not target_chats:
                await edit_ui_message(
                    client,
                    query.message,
                    f"<blockquote><b>❌ NO TARGET GROUP</b></blockquote>\n\n"
                    f"Batch <code>{cid}</code> me koi valid Target Group ID configured nahi hai.",
                    reply_markup=KM([[KB("🔙 Back to Manage Batch", callback_data=f"manage_batch:{cid}", style="primary")]]),
                )
                return
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>🧹 SCANNING TELEGRAM FOR DUPLICATES...</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"💬 <b>Target Chats:</b> <code>{len(target_chats)}</code>\n"
                f"<i>Please wait — duplicate media scan chal raha hai...</i>",
            )
            asyncio.create_task(_run_batch_cleandups_ui(client, query.message, cid, target_chats))
            return

        if action in ("resume", "reupload"):
            if cid in ACTIVE_BATCHES:
                await edit_ui_message(
                    client,
                    query.message,
                    f"<blockquote><b>⚠️ ALREADY RUNNING</b>\nBatch <code>{cid}</code> is currently active.</blockquote>",
                )
                return
            api_base = b.get("api", "")
            if rate_limit_remaining(api_base) > 0:
                await edit_ui_message(
                    client,
                    query.message,
                    rate_limit_cooldown_text("⏳ RATE LIMIT COOLDOWN ACTIVE", url_or_host=api_base),
                    reply_markup=back_close_keyboard(),
                )
                return
            token = b.get("token", "").replace("Bearer ", "").strip()
            userid = str(b.get("userid") or extract_userid_from_jwt(token))
            force_reup = action == "reupload"

            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>{'♻️ FULL RE-UPLOAD' if force_reup else '▶️ RESUME'} STARTED</b></blockquote>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"<i>Live progress will appear in your target group shortly.</i>",
                reply_markup=back_close_keyboard(),
            )
            asyncio.create_task(
                _run_batch_task_safe(
                    start_live_stream_batch(
                        bot=client,
                        course_id=b["course_id"],
                        api_base=api_base,
                        token=token,
                        userid=userid,
                        force_reupload=force_reup,
                    ),
                    client=client,
                    message=query.message,
                    prefer_edit=True,
                    url_or_host=api_base,
                )
            )


async def handle_set_resolution(query, client=None):
    """Handle set_res:<res>:<cid> inline selection."""
    _, res_val, cid = query.data.split(":", 2)
    b = await find_batch_by_cid(cid)
    if not can_view_batch(query.from_user.id, b):
        await query.answer("❌ Batch not found.", show_alert=True)
        return

    await db_instance.update_batch_resolution(cid, res_val)
    res_label = "Best (Auto)" if res_val == "best" else f"{res_val}p"
    await query.answer(f"✅ Resolution set to {res_label}!", show_alert=False)
    bot_cli = client or getattr(query, "_client", None)
    await edit_ui_message(
        bot_cli,
        query.message,
        f"<blockquote><b>✅ QUALITY UPDATED</b></blockquote>\n\n"
        f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"🎞 <b>Resolution:</b> <code>{res_label}</code></blockquote>\n\n"
        f"<i>All upcoming videos in this batch will download at this quality.</i>",
        reply_markup=get_resolution_selector_keyboard(cid, prefix="set_res", include_back=True),
    )


async def handle_set_caption_style(client, query):
    """Handle cap_style:<style_key>:<cid> inline selection."""
    parts = query.data.split(":", 2)
    if len(parts) != 3:
        await query.answer("❌ Invalid selection.", show_alert=True)
        return
    _, style_key, cid = parts
    b = await find_batch_by_cid(cid)
    if not can_view_batch(query.from_user.id, b):
        await query.answer("❌ Batch not found.", show_alert=True)
        return

    styles = getattr(msg, "CAPTION_STYLES", {}) or {}
    if style_key not in styles:
        style_key = "1"
    style_name = str((styles.get(style_key) or {}).get("name") or f"Style {style_key}")
    await db_instance.update_batch_caption_style(cid, style_key)
    await query.answer(f"🎨 Caption Style: {style_name}", show_alert=False)

    sample_v, _, _ = _format_item_captions(
        style_key,
        "Lecture 01 - Number System Basics",
        b.get("select", "Foundation Batch"),
        "Mathematics",
        "Number System",
        "2026-12-23",
        b.get("credit") or "",
        file_seq_id=1,
        raw_ts="2026-12-23",
        folder_path="Mathematics ▸ Number System",
    )
    await edit_ui_message(
        client,
        query.message,
        f"<blockquote><b>✅ CAPTION STYLE UPDATED</b></blockquote>\n\n"
        f"🆔 <b>Batch ID:</b> <code>{cid}</code> • 🎨 <b>Active:</b> <code>{html.escape(style_name)}</code>\n\n"
        f"<b>Live Preview:</b>\n{sample_v}",
        reply_markup=get_caption_style_selector_keyboard(cid, current_style=style_key, include_back=True),
        disable_web_page_preview=True,
    )


async def handle_set_schedule(client, query):
    """Handle set_sched:<time|off>:<cid> inline selection."""
    _, raw_t, cid = query.data.split(":", 2)
    b = await find_batch_by_cid(cid)
    if not can_view_batch(query.from_user.id, b):
        await query.answer("❌ Batch not found.", show_alert=True)
        return

    if raw_t == "off":
        time_arg = "off"
    elif len(raw_t) == 4 and raw_t.isdigit():
        time_arg = f"{raw_t[:2]}:{raw_t[2:]}"
    else:
        time_arg = raw_t

    ok, new_time, reply_text = await apply_schedule_and_format(client, cid, b, time_arg)
    toast = "🔕 Auto-Upload disabled" if new_time is None else f"⏰ Set to {new_time} IST"
    if not ok:
        toast = "❌ Invalid time format"
    await query.answer(toast, show_alert=False)
    await edit_ui_message(
        client,
        query.message,
        reply_text,
        reply_markup=get_schedule_selector_keyboard(cid, current_time=new_time, include_back=True),
    )


@_rate_limit_subjects_safe
async def handle_set_subjects(query, client=None):
    """Handle set_subj:* inline toggles, pagination, reset & live refresh."""
    if query.data == "noop_subj":
        await query.answer()
        return

    parts = query.data.split(":")
    sub_action = parts[1] if len(parts) > 1 else ""
    cid = parts[-1]
    uid = query.from_user.id

    b = await find_batch_by_cid(cid)
    if not can_view_batch(uid, b):
        await query.answer("❌ Batch not found.", show_alert=True)
        return

    bot_cli = client or getattr(query, "_client", None)
    cur_path = _get_browse_path(uid, cid, "subj")
    if sub_action == "r":
        await query.answer("🔄 Refreshing topics list...", show_alert=False)
        level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path, force_refresh=True)
        if cur_path and not level.get("items"):
            cur_path = []
            _set_browse_path(uid, cid, "subj", [])
            level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=[], force_refresh=False)
        cur_items = level.get("items") or []
        subject_names = [it["path"] for it in cur_items]
        cur_sel = b.get("selected_subjects") or []
        await edit_ui_message(
            bot_cli,
            query.message,
            format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, cur_sel, folder_path=cur_path, wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
            reply_markup=build_topics_selector_keyboard(cid, subject_names, cur_sel, page=0, level_items=cur_items, folder_path=cur_path, is_folder_course=bool(level.get("is_folder_course"))),
        )
        return

    level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path)
    cur_items = level.get("items") or []
    subject_names = [it["path"] for it in cur_items]
    cur_sel = [" ".join(str(x).split()) for x in (b.get("selected_subjects") or []) if str(x).strip()]
    safe_page = 0

    if sub_action == "b":
        _cancel_subj_grp_prompt(query.message.chat.id)
        if cur_path:
            cur_path.pop()
            _set_browse_path(uid, cid, "subj", cur_path)
        level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path)
        cur_items = level.get("items") or []
        subject_names = [it["path"] for it in cur_items]
        await query.answer()
    elif sub_action == "o" and len(parts) >= 4 and parts[2].isdigit():
        idx = int(parts[2])
        if 0 <= idx < len(cur_items) and cur_items[idx].get("kind") == "folder":
            next_path = cur_path + [cur_items[idx]["name"]]
            next_level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=next_path)
            if not (next_level.get("items") or []):
                await query.answer("📭 Khali folder", show_alert=False)
                return
            cur_path = next_path
            _set_browse_path(uid, cid, "subj", cur_path)
            level = next_level
            cur_items = level.get("items") or []
            subject_names = [it["path"] for it in cur_items]
            await query.answer()
        else:
            await query.answer("⚠️ Folder unavailable", show_alert=False)
            return
    elif sub_action == "all":
        cur_sel = []
        await db_instance.update_batch_subjects(cid, cur_sel)
        await query.answer("🌐 All Topics selected!", show_alert=False)
    elif sub_action == "p" and len(parts) >= 4 and parts[2].isdigit():
        safe_page = int(parts[2])
        await query.answer()
    elif sub_action == "w" and cur_path:
        target_path = _join_folder_path(*cur_path)
        cur_sel, toast, blocked = _toggle_path_selection(cur_sel, target_path, kind="folder")
        if not blocked:
            await db_instance.update_batch_subjects(cid, cur_sel)
        await query.answer(toast, show_alert=blocked)
    elif sub_action == "t" and len(parts) >= 5 and parts[2].isdigit():
        idx = int(parts[2])
        safe_page = int(parts[3]) if parts[3].isdigit() else 0
        if 0 <= idx < len(cur_items):
            it = cur_items[idx]
            cur_sel, toast, blocked = _toggle_path_selection(cur_sel, it["path"], kind=it.get("kind", "subject"))
            if not blocked:
                await db_instance.update_batch_subjects(cid, cur_sel)
            await query.answer(toast, show_alert=blocked)
        else:
            await query.answer("⚠️ List outdated — refreshing...", show_alert=False)
            level = await get_or_fetch_batch_folder_level(uid, cid, b, folder_path=cur_path, force_refresh=True)
            cur_items = level.get("items") or []
            subject_names = [it["path"] for it in cur_items]
    else:
        await query.answer()

    await edit_ui_message(
        bot_cli,
        query.message,
        format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, cur_sel, folder_path=cur_path, wrapper_label=level.get("wrapper_label", ""), is_folder_course=bool(level.get("is_folder_course"))),
        reply_markup=build_topics_selector_keyboard(cid, subject_names, cur_sel, page=safe_page, level_items=cur_items, folder_path=cur_path, is_folder_course=bool(level.get("is_folder_course"))),
    )


# ==========================================
# 4. SAVED BATCH TEXT COMMAND HANDLERS
# ==========================================
async def _run_batch_cleandups_ui(client, status_msg, cid: str, target_chats: list[str], dry_run: bool = False):
    """Run Telegram duplicate scan/cleanup across target_chats and update status_msg live."""
    results = []
    for idx, tcid in enumerate(target_chats, 1):
        async def _prog(scanned: int, total: int, media_seen: int, dups_found: int, _idx=idx, _tcid=tcid):
            await edit_ui_message(
                client,
                status_msg,
                f"<blockquote><b>🧹 SCANNING TELEGRAM ({_idx}/{len(target_chats)})</b></blockquote>\n\n"
                f"<blockquote>💬 <b>Chat:</b> <code>{html.escape(_tcid)}</code>\n"
                f"🔎 <b>Progress:</b> <code>{scanned}/{total}</code> IDs\n"
                f"📦 <b>Media:</b> <code>{media_seen}</code> • ♻️ <b>Duplicates:</b> <code>{dups_found}</code></blockquote>",
            )

        res = await scan_and_delete_telegram_duplicates(
            client,
            tcid,
            course_id=cid,
            dry_run=dry_run,
            progress_cb=_prog,
        )
        results.append(res)

    await edit_ui_message(
        client,
        status_msg,
        format_dedup_report(results, title=f"BATCH {cid} DUPLICATE SCAN"),
        reply_markup=KM(
            [
                [KB("🔙 Back to Manage Batch", callback_data=f"manage_batch:{cid}", style="primary")],
                [KB("🏠 Home", callback_data="home", style="primary"), KB("❌ Close", callback_data="close", style="danger")],
            ]
        ),
    )


async def handle_cleandups_command(client, message):
    """Handle /cleandups [batch_id|chat_id] [start_id|link] [end_id|link] [preview]."""
    uid = message.from_user.id
    raw_parts = (message.text or "").split()[1:]
    dry_run = False
    parts = []
    for p in raw_parts:
        if p.strip().lower() in ("preview", "dry", "dryrun", "scan"):
            dry_run = True
        else:
            parts.append(p.strip())

    if not parts:
        batches = await db_instance.get_visible_batches(uid, limit=50)
        lines = [
            "<blockquote><b>🧹 TELEGRAM DUPLICATE SCANNER &amp; CLEANER</b></blockquote>\n",
            "<i>Telegram group/channel me already uploaded duplicate Videos, PDFs, Quizzes &amp; Audio scan karke delete karein:</i>\n",
            "<blockquote>• <code>/cleandups &lt;batch_id&gt;</code> — Auto-scan &amp; delete\n"
            "• <code>/cleandups &lt;batch_id&gt; preview</code> — Sirf check karein (delete nahi)\n"
            "• <code>/cleandups &lt;batch_id&gt; &lt;start_id|link&gt; [end_id|link]</code> — Exact range\n"
            "• <code>/cleandups &lt;chat_id&gt; [start_id|link] [end_id|link]</code> — Direct group/channel</blockquote>",
        ]
        if batches:
            lines.append("\n<b>📋 Your Batches</b>")
            for b in batches[:15]:
                bcid = b.get("course_id", "N/A")
                bname = html.escape(str(b.get("select", "Unknown"))[:32])
                lines.append(f"• <code>/cleandups {bcid}</code> — <b>{bname}</b>")
        await message.reply_text("\n".join(lines), disable_web_page_preview=True)
        return

    target = parts[0]
    start_id = parse_msg_id_or_link(parts[1]) if len(parts) >= 2 else None
    end_id = parse_msg_id_or_link(parts[2]) if len(parts) >= 3 else None
    if len(parts) >= 2 and start_id is None:
        await message.reply_text(
            f"<blockquote><b>❌ INVALID START ID / LINK</b>\n<code>{html.escape(parts[1])}</code> valid message ID ya <code>t.me/.../&lt;id&gt;</code> link nahi hai.</blockquote>"
        )
        return
    if len(parts) >= 3 and end_id is None:
        await message.reply_text(
            f"<blockquote><b>❌ INVALID END ID / LINK</b>\n<code>{html.escape(parts[2])}</code> valid message ID ya <code>t.me/.../&lt;id&gt;</code> link nahi hai.</blockquote>"
        )
        return

    b = await find_batch_by_cid(target)
    if b and can_view_batch(uid, b):
        target_chats = collect_batch_target_chats(b)
        if not target_chats:
            await message.reply_text(f"<blockquote><b>❌ NO TARGET GROUP</b>\nBatch <code>{html.escape(target)}</code> me valid Group ID nahi hai.</blockquote>")
            return
        if start_id or end_id:
            target_chats = target_chats[:1]
        status_msg = await message.reply_text(
            f"<blockquote><b>🧹 SCANNING TELEGRAM FOR DUPLICATES...</b></blockquote>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{html.escape(str(b['course_id']))}</code>\n"
            f"💬 <b>Target Chats:</b> <code>{len(target_chats)}</code> • "
            f"<b>Mode:</b> <code>{'Preview' if dry_run else 'Scan & Delete'}</code>"
        )
        results = []
        for idx, tcid in enumerate(target_chats, 1):
            async def _prog(scanned: int, total: int, media_seen: int, dups_found: int, _idx=idx, _tcid=tcid):
                await edit_ui_message(
                    client,
                    status_msg,
                    f"<blockquote><b>🧹 SCANNING TELEGRAM ({_idx}/{len(target_chats)})</b></blockquote>\n\n"
                    f"<blockquote>💬 <b>Chat:</b> <code>{html.escape(_tcid)}</code>\n"
                    f"🔎 <b>Progress:</b> <code>{scanned}/{total}</code> IDs\n"
                    f"📦 <b>Media:</b> <code>{media_seen}</code> • ♻️ <b>Duplicates:</b> <code>{dups_found}</code></blockquote>",
                )

            res = await scan_and_delete_telegram_duplicates(
                client,
                tcid,
                course_id=b["course_id"],
                start_id=start_id,
                end_id=end_id,
                dry_run=dry_run,
                progress_cb=_prog,
            )
            results.append(res)
        await edit_ui_message(
            client,
            status_msg,
            format_dedup_report(results, title=f"BATCH {b['course_id']} DUPLICATE SCAN"),
        )
        return

    # Direct numeric chat_id scan (Admin or owner of a visible batch pointing to that chat)
    if target.lstrip("-").isdigit():
        allowed = db_instance.is_admin(uid)
        matched_course_id = None
        if not allowed:
            for vb in await db_instance.get_visible_batches(uid, limit=200):
                if target in collect_batch_target_chats(vb):
                    allowed = True
                    matched_course_id = vb.get("course_id")
                    break
        if not allowed:
            await message.reply_text("<blockquote><b>🚫 ACCESS DENIED</b>\nAap sirf apne saved batches ke groups ya Admin chats scan kar sakte hain.</blockquote>")
            return
        status_msg = await message.reply_text(
            f"<blockquote><b>🧹 SCANNING CHAT FOR DUPLICATES...</b></blockquote>\n\n"
            f"💬 <b>Chat:</b> <code>{html.escape(target)}</code> • "
            f"<b>Mode:</b> <code>{'Preview' if dry_run else 'Scan & Delete'}</code>"
        )

        async def _chat_prog(scanned: int, total: int, media_seen: int, dups_found: int):
            await edit_ui_message(
                client,
                status_msg,
                f"<blockquote><b>🧹 SCANNING CHAT</b></blockquote>\n\n"
                f"<blockquote>💬 <b>Chat:</b> <code>{html.escape(target)}</code>\n"
                f"🔎 <b>Progress:</b> <code>{scanned}/{total}</code> IDs\n"
                f"📦 <b>Media:</b> <code>{media_seen}</code> • ♻️ <b>Duplicates:</b> <code>{dups_found}</code></blockquote>",
            )

        res = await scan_and_delete_telegram_duplicates(
            client,
            target,
            course_id=matched_course_id,
            start_id=start_id,
            end_id=end_id,
            dry_run=dry_run,
            progress_cb=_chat_prog,
        )
        await edit_ui_message(client, status_msg, format_dedup_report([res]))
        return

    await message.reply_text(
        f"<blockquote><b>❌ BATCH NOT FOUND</b>\nID <code>{html.escape(target)}</code> nahi mila. Usage dekhne ke liye <code>/cleandups</code> bhejein.</blockquote>"
    )


@_rate_limit_message_safe
async def handle_reupload_command(client, message):
    """Handle /reupload [batch_id] [new_group_id] for saved batches."""
    uid = message.from_user.id
    parts = message.text.split()
    if len(parts) < 2:
        batches = await db_instance.get_visible_batches(uid, limit=50)
        if not batches:
            await message.reply_text("📭 <b>No saved batches found in database.</b>")
            return

        lines = [
            "<blockquote><b>♻️ RE-UPLOAD &amp; RECOVERY</b></blockquote>\n",
            "<i>Re-send saved batches to the same group or forward to a new one:</i>\n",
        ]
        for b in batches:
            cid = b.get("course_id", "N/A")
            cname = html.escape(str(b.get("select", "Unknown"))[:35])
            gid = b.get("group_id", "N/A")
            tag = " <i>[Deleted]</i>" if (db_instance.is_admin(uid) and b.get("user_deleted")) else ""
            lines.append(f"• <code>/reupload {cid}</code> — <b>{cname}</b> (<code>{gid}</code>){tag}")

        lines.append("\n<blockquote>💡 <b>Forward to a new group:</b>\n<code>/reupload &lt;batch_id&gt; &lt;new_group_id&gt;</code></blockquote>")
        await message.reply_text("\n".join(lines))
        return

    cid = parts[1].strip()
    new_group_id = parts[2].strip() if len(parts) >= 3 else None

    if cid in ACTIVE_BATCHES:
        await message.reply_text(
            f"<blockquote><b>⚠️ BATCH CURRENTLY ACTIVE</b></blockquote>\n\n"
            f"Batch <code>{cid}</code> is already running. Run <code>/stop {cid}</code> first."
        )
        return

    batch_doc = await find_batch_by_cid(cid)
    if not can_view_batch(uid, batch_doc):
        await message.reply_text(f"<blockquote><b>❌ BATCH NOT FOUND</b>\nID <code>{cid}</code> is not in your saved batches.</blockquote>")
        return
    if rate_limit_remaining(batch_doc.get("api", "")) > 0:
        await message.reply_text(
            rate_limit_cooldown_text("⏳ RATE LIMIT COOLDOWN ACTIVE", url_or_host=batch_doc.get("api", ""))
        )
        return

    query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
    if new_group_id and new_group_id.lstrip("-").isdigit():
        update_filter = {"course_id": {"$in": query_ids}}
        if batch_doc.get("user_id") is not None and not db_instance.is_admin(uid):
            update_filter["user_id"] = batch_doc["user_id"]
        await db_instance.batches.update_many(
            update_filter,
            {"$set": {"group_id": int(new_group_id)}},
        )
        target_group = new_group_id
    else:
        target_group = batch_doc.get("group_id", "N/A")

    api_base = batch_doc.get("api", "")
    token = batch_doc.get("token", "").replace("Bearer ", "").strip()
    userid = str(batch_doc.get("userid") or extract_userid_from_jwt(token))

    if not (api_base and token):
        await message.reply_text(f"<blockquote><b>❌ MISSING CREDENTIALS</b>\nMissing API or Token for Batch <code>{cid}</code>.</blockquote>")
        return

    course_name = html.escape(str(batch_doc.get("select", "Unknown")))
    await db_instance.save_batch_status(
        batch_doc.get("user_id", message.from_user.id), batch_doc["course_id"], "reuploading"
    )

    await message.reply_text(
        f"<blockquote><b>♻️ FULL RE-UPLOAD STARTED</b></blockquote>\n\n"
        f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📚 <b>Batch:</b> {course_name}\n"
        f"👥 <b>Target:</b> <code>{target_group}</code>\n"
        f"⚡ <b>Mode:</b> Log-Cache Forward + Live Fallback</blockquote>"
    )

    asyncio.create_task(
        _run_batch_task_safe(
            start_live_stream_batch(
                bot=client,
                course_id=batch_doc["course_id"],
                api_base=api_base,
                token=token,
                userid=userid,
                force_reupload=True,
            ),
            client=client,
            message=message,
            url_or_host=api_base,
        )
    )


async def handle_delbatch_command(client, message):
    """Handle /delbatch [batch_id] for saved batches."""
    uid = message.from_user.id
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        batches = await db_instance.get_visible_batches(uid, limit=50)
        lines = [
            "<blockquote><b>🗑️ DELETE SAVED BATCH</b></blockquote>\n",
            "<b>Usage:</b> <code>/delbatch &lt;batch_id&gt;</code>\n",
        ]
        if batches:
            lines.append("<b>📋 Your Batches</b>")
            for b in batches:
                cid = b.get("course_id", "N/A")
                cname = html.escape(str(b.get("select", "Unknown"))[:35])
                tag = " <i>[Deleted]</i>" if (db_instance.is_admin(uid) and b.get("user_deleted")) else ""
                lines.append(f"• <code>/delbatch {cid}</code> — <b>{cname}</b>{tag}")
        return await message.reply_text("\n".join(lines))

    batch_id = parts[1].strip()
    batch_doc = await find_batch_by_cid(batch_id)
    if not can_view_batch(uid, batch_doc):
        return await message.reply_text(f"<blockquote><b>❌ BATCH NOT FOUND</b>\nID <code>{batch_id}</code> is not in your saved batches.</blockquote>")

    if db_instance.is_admin(uid):
        res = await delete_batch_data(batch_id, bot=client, deleted_by=uid)
        await message.reply_text(
            f"<blockquote><b>🗑️ BATCH PERMANENTLY DELETED</b></blockquote>\n\n"
            f"<blockquote>🆔 <b>Batch ID:</b> <code>{batch_id}</code>\n"
            f"📦 <b>Configs Removed:</b> <code>{res['batches_deleted']}</code>\n"
            f"📄 <b>Upload History:</b> <code>{res['files_cleared']}</code>\n"
            f"🪵 <b>Log Cache:</b> <code>{res.get('msg_logs_cleared', 0)}</code>\n"
            f"🗂 <b>Topic Cache:</b> <code>{res['topics_cleared']}</code></blockquote>\n\n"
            f"✅ <i>All database records removed (Telegram Log Group media preserved).</i>"
        )
    else:
        request_stop_batch(batch_id)
        cancel_batch_scheduler(batch_id)
        await db_instance.soft_delete_batch_for_user(uid, batch_id)
        await message.reply_text(
            f"<blockquote><b>🗑️ SAVED BATCH REMOVED</b></blockquote>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{batch_id}</code>\n"
            f"<i>Removed from your saved batches, schedules, and re-upload lists.</i>"
        )


async def handle_autoupload_command(client, message):
    """Handle /autoupload [batch_id] [HH:MM|off] for saved batches."""
    uid = message.from_user.id
    parts = message.text.split(maxsplit=2)

    if len(parts) < 2 or not parts[1].strip():
        batches = await db_instance.get_visible_batches(uid, limit=50)
        if not batches:
            await message.reply_text("<blockquote><b>📭 NO SAVED BATCHES</b>\n<i>No saved batches found in database.</i></blockquote>")
            return

        lines = [
            "<blockquote><b>⏰ DAILY AUTO-UPLOAD SCHEDULER</b></blockquote>\n",
            "<i>Configure daily IST auto-sync on any saved batch:</i>\n",
        ]
        for b in batches:
            cid = b.get("course_id", "N/A")
            cname = html.escape(str(b.get("select", "Unknown"))[:32])
            sched_val = str(b.get("time") or "").strip()
            sched_badge = f"⏰ <code>{sched_val} IST</code>" if sched_val else "⚪ <i>Off</i>"
            lines.append(f"• <code>{cid}</code> — <b>{cname}</b> ({sched_badge})")

        lines.append(
            "\n<blockquote>💡 <b>Commands</b>\n"
            "• <code>/autoupload &lt;batch_id&gt; 21:30</code> — Set daily time\n"
            "• <code>/autoupload &lt;batch_id&gt; off</code> — Turn off\n"
            "• <code>/autoupload &lt;batch_id&gt;</code> — Open time buttons</blockquote>"
        )
        await send_ui_message(
            client,
            message,
            "\n".join(lines),
            reply_markup=KM([[KB("📋 My Batches", callback_data="show_batch_list", style="success")]]),
        )
        return

    cid = parts[1].strip()
    batch_doc = await find_batch_by_cid(cid)
    if not can_view_batch(uid, batch_doc):
        await message.reply_text(f"<blockquote><b>❌ BATCH NOT FOUND</b>\nID <code>{cid}</code> is not in your saved batches.</blockquote>")
        return

    cur_sched = str(batch_doc.get("time") or "").strip() or None
    if len(parts) < 3 or not parts[2].strip():
        cur_label = f"{cur_sched} IST" if cur_sched else "Not Set"
        cname = html.escape(str(batch_doc.get("select", "Unknown")))
        await send_ui_message(
            client,
            message,
            f"<blockquote><b>⏰ DAILY AUTO-UPLOAD</b></blockquote>\n\n"
            f"<blockquote>🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Batch:</b> {cname}\n"
            f"📌 <b>Current:</b> <code>{cur_label}</code></blockquote>\n\n"
            f"<i>Pick an IST preset below or run:</i> <code>/autoupload {cid} 21:30</code>",
            reply_markup=get_schedule_selector_keyboard(cid, current_time=cur_sched, include_back=True),
        )
        return

    raw_time = parts[2].strip()
    _, new_time, reply_text = await apply_schedule_and_format(client, cid, batch_doc, raw_time)
    await send_ui_message(
        client,
        message,
        reply_text,
        reply_markup=get_schedule_selector_keyboard(cid, current_time=new_time, include_back=True),
    )


async def handle_deleted_batches_command(client, message):
    """Admin-only /deleted command showing soft-deleted batches (with Restore) & delete_logs audit trail."""
    if not message.from_user or not db_instance.is_admin(message.from_user.id):
        await message.reply_text("<blockquote><b>🚫 ADMIN ONLY</b></blockquote>\n<i>Yeh command sirf Admin ke liye hai.</i>")
        return
    text, markup = await render_deleted_batches_view(page=0)
    await send_ui_message(client, message, text, reply_markup=markup)
