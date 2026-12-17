"""
plugins/callbacks.py - Complete Inline Button Callbacks
Includes:
- Direct APPX_API.appx_api Reader + Multi-DB Fallback -> A-Z Letter-Wise Selector -> add_batch()
- Authorization checks on every button click
- Batch management, Live Caption Style switcher (Type 1/2/3), Resume, Reupload & Stop
"""
import asyncio
import base64
import html
import json
import string
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup as KM, InlineKeyboardButton as KB
from config import Config
from constant import msg
from constant.buttom import get_contact_button
from master.database import db_instance
from modules.apnaex_extractor import fetch_batch_subjects
from modules.appx_master import add_batch
from modules.tasks import (
    start_live_stream_batch,
    ACTIVE_BATCHES,
    request_stop_batch,
    delete_batch_data,
    get_resolution_selector_keyboard,
)
from modules.scheduler import update_batch_schedule, get_next_run_time, is_schedule_off

_CACHED_APPS: list[dict] = []
_BATCH_SUBJECTS_CACHE: dict[tuple[str, str], list[str]] = {}


def _get_contact_button() -> KB:
    return get_contact_button()


async def _check_cb_auth(query) -> bool:
    if not query.from_user:
        return False
    if await db_instance.is_user_authorized(query.from_user.id):
        return True

    await query.answer("🚫 Access Denied! Contact Admin for authorization.", show_alert=True)
    try:
        await query.message.edit_text(
            f"🚫 <b>Access Denied!</b>\n\n"
            f"Your User ID (<code>{query.from_user.id}</code>) is not authorized to use <b>GUTS MEDIA DOWNLOADER</b>.",
            reply_markup=KM([[_get_contact_button()]]),
        )
    except Exception:
        pass
    return False


def _back_close_keyboard() -> KM:
    return KM([[KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")]])


SCHEDULE_PRESETS = ("06:00", "09:00", "12:00", "18:00", "21:00", "23:00")


def get_schedule_selector_keyboard(
    cid, current_time: str | None = None, include_back: bool = True
) -> KM:
    """Build inline keyboard with preset IST auto-upload times, custom input & turn-off option."""
    cur = str(current_time or "").strip() or None
    rows = []
    for i in range(0, len(SCHEDULE_PRESETS), 3):
        row = []
        for t in SCHEDULE_PRESETS[i : i + 3]:
            icon = "✅" if cur == t else "⏰"
            row.append(KB(f"{icon} {t}", callback_data=f"set_sched:{t.replace(':', '')}:{cid}"))
        rows.append(row)

    rows.append([KB("⌨️ Custom Time (HH:MM)", callback_data=f"batch_action:schedule_custom:{cid}")])
    if cur:
        rows.append([KB("🔕 Turn Off Auto-Upload", callback_data=f"set_sched:off:{cid}")])
    if include_back:
        rows.append([KB("🔙 Back to Manage Batch", callback_data=f"manage_batch:{cid}")])
    else:
        rows.append([KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")])
    return KM(rows)


async def apply_schedule_and_format(client, cid, batch_doc: dict, raw_time: str) -> tuple[bool, str | None, str]:
    """Validate/save schedule, reschedule live task, and return (valid, normalized_time, html_message)."""
    ok, normalized, active = await update_batch_schedule(client, batch_doc["course_id"], raw_time)
    if not ok:
        return (
            False,
            batch_doc.get("time") or None,
            "❌ <b>Invalid Time Format!</b>\n\n"
            "24-hour IST format mein bhejein (<code>HH:MM</code>, e.g. <code>21:30</code>) ya band karne ke liye <code>off</code> likhein.",
        )

    cname = html.escape(str(batch_doc.get("select", "Unknown")))
    if normalized is None:
        return (
            True,
            None,
            f"🔕 <b>Daily Auto-Upload Disabled!</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Name:</b> {cname}\n"
            f"<i>Ab is batch ke liye daily automatic scan nahi chalega.</i>",
        )

    next_run = await get_next_run_time(normalized)
    next_str = next_run.strftime("%d-%m-%Y %H:%M IST") if next_run else f"{normalized} IST"
    if active:
        return (
            True,
            normalized,
            f"✅ <b>Daily Auto-Upload Set!</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Name:</b> {cname}\n"
            f"⏰ <b>Daily Time:</b> <code>{normalized} IST</code>\n"
            f"📅 <b>Next Scan & Upload:</b> <code>{next_str}</code>\n\n"
            f"<i>Rozana isi time par yeh batch scan hoga aur sirf naye lectures/PDFs/quizzes upload honge.</i>",
        )

    return (
        True,
        normalized,
        f"⚠️ <b>Schedule Time Saved (<code>{normalized} IST</code>), Par Active Nahi Ho Saka!</b>\n\n"
        f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📚 <b>Name:</b> {cname}\n"
        f"<i>Scheduler start karne ke liye batch ka API, Token aur Target Group ID valid hona zaroori hai.</i>",
    )


async def _prompt_custom_schedule(client, message, uid: int, cid: str):
    """Listen for a custom HH:MM IST schedule input or 'off' in chat."""
    back_markup = KM([[KB("🔙 Back to Auto-Upload", callback_data=f"batch_action:schedule:{cid}")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=120)
    except asyncio.TimeoutError:
        try:
            await message.edit_text(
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

    if is_schedule_off(raw_text):
        raw_time = "off"
    else:
        raw_time = raw_text

    query_ids = [cid, int(cid)] if str(cid).isdigit() else [cid]
    b = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
    if not _can_view_batch(uid, b):
        await message.edit_text("❌ <b>Batch not found.</b>", reply_markup=_back_close_keyboard())
        return

    _, new_time, reply_text = await apply_schedule_and_format(client, cid, b, raw_time)
    await message.edit_text(
        reply_text,
        reply_markup=get_schedule_selector_keyboard(cid, current_time=new_time, include_back=True),
    )


def _format_topics_label(selected_subjects) -> str:
    """Format saved selected_subjects list into a concise summary string."""
    items = [" ".join(str(x).split()) for x in (selected_subjects or []) if str(x).strip()]
    if not items:
        return "All Topics"
    if len(items) <= 2:
        return ", ".join(items)
    return f"{', '.join(items[:2])} (+{len(items) - 2} more)"


async def _get_or_fetch_batch_subjects(
    uid: int, cid: str, batch_doc: dict, force_refresh: bool = False
) -> list[str]:
    """Load batch topics/subjects from cache or live AppX/ClassX API."""
    cache_key = (str(uid), str(cid))
    if not force_refresh and cache_key in _BATCH_SUBJECTS_CACHE:
        return _BATCH_SUBJECTS_CACHE[cache_key]

    api_base = str(batch_doc.get("api") or "").strip()
    token = str(batch_doc.get("token") or "").replace("Bearer ", "").strip()
    userid = str(batch_doc.get("userid") or _extract_userid_from_jwt(token))
    names = await fetch_batch_subjects(api_base, batch_doc.get("course_id", cid), token, userid=userid)
    if names:
        _BATCH_SUBJECTS_CACHE[cache_key] = names
    return names


def _build_topics_selector_keyboard(
    cid, subject_names: list[str], selected_subjects: list[str] | None, page: int = 0
) -> KM:
    """Build inline tap-to-toggle keyboard for saved batch topic/subject selection."""
    selected_cf = {
        " ".join(str(x).split()).casefold()
        for x in (selected_subjects or [])
        if str(x).strip()
    }
    all_active = not selected_cf
    rows = [
        [
            KB(
                "🌐 All Topics ✅" if all_active else "🌐 Select All Topics",
                callback_data=f"set_subj:all:{cid}",
            )
        ]
    ]

    page_size = 8
    total = len(subject_names)
    total_pages = max(1, (total + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * page_size
    end = min(start + page_size, total)

    for idx in range(start, end):
        sname = subject_names[idx]
        icon = "✅" if sname.casefold() in selected_cf else "⬜"
        rows.append(
            [KB(f"{icon} {sname[:48]}", callback_data=f"set_subj:t:{idx}:{safe_page}:{cid}")]
        )

    if total_pages > 1:
        nav_row = []
        if safe_page > 0:
            nav_row.append(KB("⬅️ Prev", callback_data=f"set_subj:p:{safe_page - 1}:{cid}"))
        nav_row.append(KB(f"📄 {safe_page + 1}/{total_pages}", callback_data="noop_subj"))
        if safe_page < total_pages - 1:
            nav_row.append(KB("Next ➡️", callback_data=f"set_subj:p:{safe_page + 1}:{cid}"))
        rows.append(nav_row)

    rows.append(
        [
            KB("🔄 Refresh List", callback_data=f"set_subj:r:{cid}"),
            KB("⌨️ Manual Input", callback_data=f"batch_action:subjects_custom:{cid}"),
        ]
    )
    rows.append([KB("🔙 Back to Manage Batch", callback_data=f"manage_batch:{cid}")])
    return KM(rows)


def _format_topics_selector_text(
    cid, batch_name: str, subject_names: list[str], selected_subjects: list[str] | None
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

    if not subject_names:
        return (
            f"<b>📚 Select Batch Topics / Subjects</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Name:</b> {cname}\n"
            f"📌 <b>Current:</b> {status_line}\n\n"
            f"⚠️ <i>Live topics list fetch nahi ho saki (token expired ya network error). "
            f"Aap <b>Refresh List</b> dabaye ya <b>Manual Input</b> / <b>All Topics</b> use karein.</i>"
        )

    return (
        f"<b>📚 Select Batch Topics / Subjects</b>\n\n"
        f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📚 <b>Name:</b> {cname}\n"
        f"📌 <b>Current:</b> {status_line}\n\n"
        f"<i>Niche kisi bhi topic par tap karke select/unselect karein — yeh Resume aur Auto-Upload dono par turant apply hoga:</i>"
    )


async def _prompt_custom_subjects(client, message, uid: int, cid: str, subject_names: list[str]):
    """Listen for comma-separated topic numbers/names or 'all' for a saved batch."""
    back_markup = KM([[KB("🔙 Back to Topics", callback_data=f"batch_action:subjects:{cid}")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=120)
    except asyncio.TimeoutError:
        try:
            await message.edit_text(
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

    query_ids = [cid, int(cid)] if str(cid).isdigit() else [cid]
    b = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
    if not _can_view_batch(uid, b):
        await message.edit_text("❌ <b>Batch not found.</b>", reply_markup=_back_close_keyboard())
        return

    low = raw_text.lower()
    new_sel: list[str] = []
    if low not in ("all", "a", "*"):
        tokens = [t.strip() for t in raw_text.split(",") if t.strip()]
        if not tokens:
            await message.edit_text("❌ <b>Empty selection.</b>", reply_markup=back_markup)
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
            await message.edit_text("❌ <b>No valid topics matched.</b>", reply_markup=back_markup)
            return

    await db_instance.update_batch_subjects(cid, new_sel)
    text = _format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, new_sel)
    await message.edit_text(
        text,
        reply_markup=_build_topics_selector_keyboard(cid, subject_names, new_sel, page=0),
    )


def _extract_userid_from_jwt(token: str) -> str:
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


async def _load_apps(force: bool = False) -> list[dict]:
    global _CACHED_APPS
    if _CACHED_APPS and not force:
        return _CACHED_APPS

    apps = []
    name_keys = ("name", "app_name", "appName", "title", "Title", "select", "platform", "coaching", "institute", "app")
    api_keys = ("api", "api_url", "apiUrl", "url", "URL", "base_url", "baseUrl", "link", "domain", "host")

    def _extract_from_doc(d: dict):
        if not isinstance(d, dict):
            return
        found_name = None
        found_api = None
        for nk in name_keys:
            if d.get(nk) and isinstance(d[nk], str):
                found_name = d[nk].strip()
                break
        for ak in api_keys:
            if d.get(ak) and isinstance(d[ak], str):
                found_api = d[ak].strip()
                break

        if found_name and found_api:
            apps.append({"name": found_name, "api": found_api})
            return

        for k, v in d.items():
            if k == "_id":
                continue
            if isinstance(v, str) and ("." in v or "http" in v.lower()):
                apps.append({"name": str(k).strip(), "api": v.strip()})
            elif isinstance(v, dict):
                _extract_from_doc(v)
            elif isinstance(v, list):
                for item in v:
                    if isinstance(item, dict):
                        _extract_from_doc(item)

    try:
        appx_docs = await db_instance.client["APPX_API"]["appx_api"].find({}).to_list(length=10000)
        for d in appx_docs:
            _extract_from_doc(d)
    except Exception as e:
        print(f"Error reading APPX_API.appx_api: {e}")

    if not apps:
        skip_dbs = {"admin", "local", "config"}
        skip_cols = {"batches", "topics", "uploaded_files", "msg_logs", "authorized_users", "app_logins", "system.indexes"}
        try:
            all_dbs = await db_instance.client.list_database_names()
            for dn in all_dbs:
                if dn in skip_dbs:
                    continue
                target_db = db_instance.client[dn]
                cols = await target_db.list_collection_names()
                for col in cols:
                    if col in skip_cols:
                        continue
                    docs = await target_db[col].find({}).to_list(length=10000)
                    for d in docs:
                        _extract_from_doc(d)
                    if apps:
                        break
                if apps:
                    break
        except Exception as e:
            print(f"Fallback DB scan error: {e}")

    unique = {}
    for a in apps:
        if a.get("name") and a.get("api"):
            unique[a["name"].lower()] = a
    _CACHED_APPS = sorted(unique.values(), key=lambda x: x["name"].lower())
    return _CACHED_APPS


def _build_alphabet_keyboard(apps: list[dict]) -> KM:
    available_letters = {
        str(a.get("name", ""))[0].upper()
        for a in apps
        if str(a.get("name", "")).strip() and str(a.get("name", ""))[0].upper() in string.ascii_uppercase
    }
    letters = sorted(available_letters) if available_letters else list(string.ascii_uppercase)

    rows = []
    row = []
    for ch in letters:
        row.append(KB(f"🔤 {ch}", callback_data=f"alpha_action:{ch}:0"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    rows.append([KB("🔄 Refresh Apps", callback_data="appxlist:refresh")])
    rows.append([KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")])
    return KM(rows)


# ==========================================
# 1. HOME, HELP, STATS, LEGAL, CLOSE
# ==========================================
@Client.on_callback_query(filters.regex(r"^(home|help|stats|legal|close)$"), group=-1)
async def cb_main_menu(client, query):
    data = query.data
    if data == "close":
        await query.answer()
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    if not await _check_cb_auth(query):
        return

    await query.answer()

    if data == "home":
        buttons = KM(
            [
                [KB("📚 Select AppX / ClassX App", callback_data="appxlist")],
                [
                    KB("📋 My Batches", callback_data="show_batch_list"),
                    KB("❓ Help & Commands", callback_data="help"),
                ],
                [
                    KB("📊 Bot Stats", callback_data="stats"),
                    KB("⚖️ Legal Disclaimer", callback_data="legal"),
                ],
            ]
        )
        await query.message.edit_text(msg.START_MSG, reply_markup=buttons, disable_web_page_preview=True)

    elif data == "help":
        await query.message.edit_text(msg.HELP_MSG, reply_markup=_back_close_keyboard(), disable_web_page_preview=True)

    elif data == "legal":
        await query.message.edit_text(msg.LEGAL_DISCLAIMER, reply_markup=_back_close_keyboard(), disable_web_page_preview=True)

    elif data == "stats":
        visible_batches = await db_instance.get_visible_batches(query.from_user.id, limit=500)
        total_batches = len(visible_batches)
        total_uploaded = await db_instance.uploaded_files.count_documents({})
        total_users = await db_instance.authorized_users.count_documents({})
        running_count = len(ACTIVE_BATCHES)

        stats_text = (
            f"<b>📊 GUTS MEDIA DOWNLOADER — STATS</b>\n\n"
            f"📚 <b>Saved Batches:</b> <code>{total_batches}</code>\n"
            f"⚡ <b>Active Live Streams:</b> <code>{running_count}</code>\n"
            f"📦 <b>Total Files Uploaded:</b> <code>{total_uploaded}</code>\n"
            f"👥 <b>Authorized Users:</b> <code>{total_users}</code>\n\n"
            f"🛠 <i>Developer: GUTS MEDIA DOWNLOADER</i>"
        )
        await query.message.edit_text(stats_text, reply_markup=_back_close_keyboard())


# ==========================================
# 2. A-Z LETTER-WISE APPX / CLASSX SELECTOR
# ==========================================
@Client.on_callback_query(filters.regex(r"^(appxlist|cb_appxlist|alpha_action|page_action|appx_action)"), group=-1)
async def cb_appx_router(client, query):
    if not await _check_cb_auth(query):
        return

    data = query.data
    await query.answer()

    if data.startswith(("appxlist", "cb_appxlist")):
        force = data.endswith(":refresh")
        apps = await _load_apps(force=force)
        if not apps:
            await query.message.edit_text(
                "<b>⚠️ No AppX / ClassX Apps found in MongoDB!</b>\n\n"
                "Make sure your apps collection is imported in MongoDB.",
                reply_markup=_back_close_keyboard(),
            )
            return

        await query.message.edit_text(
            f"<b>📚 Select AppX / ClassX App (A–Z)</b>\n\n"
            f"📦 <b>Total Available Apps:</b> <code>{len(apps)}</code>\n"
            f"👇 <i>Choose the first letter of your coaching app:</i>",
            reply_markup=_build_alphabet_keyboard(apps),
        )
        return

    if data.startswith(("alpha_action:", "page_action:")):
        _, letter, page_str = data.split(":")
        page = int(page_str)
        apps = await _load_apps()
        filtered = [a for a in apps if str(a.get("name", "")).upper().startswith(letter.upper())]

        if not filtered:
            await query.message.edit_text(
                f"<b>📭 No apps found starting with '{letter}'.</b>",
                reply_markup=_build_alphabet_keyboard(apps),
            )
            return

        per_page = 10
        total_pages = max(1, (len(filtered) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = filtered[page * per_page : (page + 1) * per_page]

        rows = []
        for app in chunk:
            global_idx = apps.index(app)
            app_label = str(app.get("name", "App"))[:38]
            rows.append([KB(f"📱 {app_label}", callback_data=f"appx_action:{global_idx}")])

        nav = []
        if page > 0:
            nav.append(KB("⬅️ Prev", callback_data=f"page_action:{letter}:{page - 1}"))
        if page + 1 < total_pages:
            nav.append(KB("Next ➡️", callback_data=f"page_action:{letter}:{page + 1}"))
        if nav:
            rows.append(nav)

        rows.append([KB("🔙 Back to A–Z", callback_data="appxlist"), KB("❌ Close", callback_data="close")])

        await query.message.edit_text(
            f"<b>🔤 Apps Starting with '{letter}'</b> (Page {page + 1}/{total_pages})\n\n"
            f"👇 <i>Tap your app to login & select batch:</i>",
            reply_markup=KM(rows),
        )
        return

    if data.startswith("appx_action:"):
        idx = int(data.split(":")[1])
        apps = await _load_apps()
        if idx < 0 or idx >= len(apps):
            await query.message.edit_text("❌ <b>App selection expired. Please try again.</b>")
            return

        chosen = apps[idx]
        app_name = chosen["name"]
        api_url = chosen["api"]

        await query.message.edit_text(
            f"📱 <b>Selected App:</b> {html.escape(app_name)}\n"
            f"🔗 <b>API:</b> <code>{html.escape(api_url)}</code>\n\n"
            f"⏳ <i>Checking saved session...</i>"
        )
        asyncio.create_task(add_batch(client, query.message, api_url, app_name))


# ==========================================
# 3. BATCH LIST & MANAGE BATCH
# ==========================================
def _can_view_batch(user_id: int, b: dict | None) -> bool:
    return db_instance.is_batch_visible(user_id, b)


@Client.on_callback_query(filters.regex(r"^(show_batch_list|manage_batch:|batch_action:|confirm_del:)"), group=-1)
async def cb_batch_manager(client, query):
    if not await _check_cb_auth(query):
        return

    data = query.data
    uid = query.from_user.id
    await query.answer()

    if data == "show_batch_list":
        batches = await db_instance.get_visible_batches(uid, limit=50)
        if not batches:
            await query.message.edit_text(
                "📭 <b>No saved batches found.</b>\nClick <b>Select AppX / ClassX App</b> to add one!",
                reply_markup=_back_close_keyboard(),
            )
            return

        is_adm = db_instance.is_admin(uid)
        rows = []
        for b in batches:
            cid = b.get("course_id")
            cname = str(b.get("select", "Batch"))[:24]
            sched_tag = " ⏰" if b.get("time") else ""
            tag = " [UserDel]" if (is_adm and b.get("user_deleted")) else ""
            rows.append([KB(f"📚 [{cid}] {cname}{sched_tag}{tag}", callback_data=f"manage_batch:{cid}")])
        rows.append([KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")])

        await query.message.edit_text(
            "<b>📋 Your Saved Batches:</b>\n<i>Select a batch to resume, re-upload, change resolution, stop or delete:</i>",
            reply_markup=KM(rows),
        )
        return

    if data.startswith("manage_batch:"):
        cid = data.split(":", 1)[1]
        query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
        b = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
        if not _can_view_batch(uid, b):
            await query.message.edit_text("❌ <b>Batch not found.</b>", reply_markup=_back_close_keyboard())
            return

        cname = html.escape(str(b.get("select", "Unknown")))
        gid = b.get("group_id", "N/A")
        status = b.get("status", "idle")
        res_val = str(b.get("resolution") or "best")
        res_label = "Best (Auto)" if res_val == "best" else f"{res_val}p"
        sched_val = str(b.get("time") or "").strip()
        sched_label = f"{sched_val} IST" if sched_val else "Not Set"
        topics_label = html.escape(_format_topics_label(b.get("selected_subjects")))

        extra_note = ""
        if db_instance.is_admin(uid) and b.get("user_deleted"):
            extra_note = f"\n👤 <b>User Owner:</b> <code>{b.get('user_id')}</code> <i>(Deleted by User)</i>"

        text = (
            f"<b>⚙️ Manage Batch</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Name:</b> {cname}\n"
            f"👥 <b>Group ID:</b> <code>{gid}</code>\n"
            f"🎞 <b>Resolution:</b> {res_label}\n"
            f"⏰ <b>Auto-Upload:</b> <code>{sched_label}</code>\n"
            f"🗂 <b>Topics:</b> <code>{topics_label}</code>\n"
            f"📡 <b>Status:</b> <code>{status}</code>"
            f"{extra_note}"
        )
        buttons = KM(
            [
                [
                    KB("▶️ Resume Remaining", callback_data=f"batch_action:resume:{cid}"),
                    KB("♻️ Full Re-Upload", callback_data=f"batch_action:reupload:{cid}"),
                ],
                [
                    KB("🎞️ Resolution", callback_data=f"batch_action:resolution:{cid}"),
                    KB("⏰ Auto-Upload", callback_data=f"batch_action:schedule:{cid}"),
                ],
                [
                    KB("📚 Topics / Subjects", callback_data=f"batch_action:subjects:{cid}"),
                ],
                [
                    KB("🛑 Stop Batch", callback_data=f"batch_action:stop:{cid}"),
                    KB("🗑️ Delete Batch", callback_data=f"batch_action:delete:{cid}"),
                ],
                [KB("🔙 Back to Batches", callback_data="show_batch_list")],
            ]
        )
        await query.message.edit_text(text, reply_markup=buttons)
        return

    if data.startswith("confirm_del:"):
        cid = data.split(":", 1)[1]
        query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
        b = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
        if not _can_view_batch(uid, b):
            await query.message.edit_text("❌ <b>Batch not found.</b>", reply_markup=_back_close_keyboard())
            return

        if db_instance.is_admin(uid):
            res = await delete_batch_data(cid, bot=client)
            await query.message.edit_text(
                f"🗑️ <b>Batch Permanently Deleted Everywhere!</b>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📦 <b>Batch Configs Removed:</b> <code>{res['batches_deleted']}</code>\n"
                f"📄 <b>Upload History Cleared:</b> <code>{res['files_cleared']}</code>\n"
                f"🪵 <b>Log Cache Cleared:</b> <code>{res.get('msg_logs_cleared', 0)}</code>\n"
                f"🗂 <b>Topic Cache Cleared:</b> <code>{res['topics_cleared']}</code>",
                reply_markup=KM([[KB("🔙 Back to Batches", callback_data="show_batch_list")], [KB("🏠 Home", callback_data="home")]]),
            )
        else:
            request_stop_batch(cid)
            from modules.scheduler import cancel_batch_scheduler
            cancel_batch_scheduler(cid)
            await db_instance.soft_delete_batch_for_user(uid, cid)
            await query.message.edit_text(
                f"🗑️ <b>Saved Batch Deleted!</b>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"<i>Yeh batch ab aapke saved batches, reupload aur list se hata diya gaya hai.</i>",
                reply_markup=KM([[KB("🔙 Back to Batches", callback_data="show_batch_list")], [KB("🏠 Home", callback_data="home")]]),
            )
        return

    if data.startswith("batch_action:"):
        _, action, cid = data.split(":", 2)
        query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
        b = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
        if not _can_view_batch(uid, b):
            await query.message.edit_text("❌ <b>Batch not found.</b>", reply_markup=_back_close_keyboard())
            return

        if action == "resolution":
            cur_res = str(b.get("resolution") or "best")
            cur_label = "Best (Auto)" if cur_res == "best" else f"{cur_res}p"
            await query.message.edit_text(
                f"<b>🎞 Change Video Resolution</b>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📌 <b>Current:</b> <code>{cur_label}</code>\n\n"
                f"<i>Select a resolution below (applies to upcoming videos immediately):</i>",
                reply_markup=get_resolution_selector_keyboard(cid, prefix="set_res", include_back=True),
            )
            return

        if action == "schedule":
            cur_sched = str(b.get("time") or "").strip() or None
            cur_label = f"{cur_sched} IST" if cur_sched else "Not Set"
            await query.message.edit_text(
                f"<b>⏰ Daily Auto-Upload Schedule</b>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📚 <b>Name:</b> {html.escape(str(b.get('select', 'Unknown')))}\n"
                f"📌 <b>Current Schedule:</b> <code>{cur_label}</code>\n\n"
                f"<i>Koi ek daily IST time chunein ya Custom Time par tap karein — usi time par naye lectures, PDFs & quizzes scan hokar automatically upload ho jayenge:</i>",
                reply_markup=get_schedule_selector_keyboard(cid, current_time=cur_sched, include_back=True),
            )
            return

        if action == "schedule_custom":
            cur_sched = str(b.get("time") or "").strip() or None
            cur_label = f"{cur_sched} IST" if cur_sched else "Not Set"
            await query.message.edit_text(
                f"<b>⌨️ Enter Custom Daily Auto-Upload Time (IST)</b>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📌 <b>Current:</b> <code>{cur_label}</code>\n\n"
                f"Send daily check time in 24-hour <code>HH:MM</code> format (e.g. <code>21:30</code> or <code>07:15</code>),\n"
                f"ya band karne ke liye <code>off</code> bhejein <i>(120s timeout)</i>:",
                reply_markup=KM([[KB("🔙 Cancel", callback_data=f"batch_action:schedule:{cid}")]]),
            )
            asyncio.create_task(_prompt_custom_schedule(client, query.message, uid, cid))
            return

        if action == "subjects":
            await query.message.edit_text(
                f"⏳ <b>Loading topics/subjects for Batch <code>{cid}</code>...</b>"
            )
            subject_names = await _get_or_fetch_batch_subjects(uid, cid, b)
            cur_sel = b.get("selected_subjects") or []
            await query.message.edit_text(
                _format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, cur_sel),
                reply_markup=_build_topics_selector_keyboard(cid, subject_names, cur_sel, page=0),
            )
            return

        if action == "subjects_custom":
            subject_names = await _get_or_fetch_batch_subjects(uid, cid, b)
            numbered = (
                "\n".join(f"<code>{i + 1}.</code> {html.escape(s)}" for i, s in enumerate(subject_names[:40]))
                if subject_names
                else "<i>(Live list unavailable — exact topic names comma se separate karke bhejein)</i>"
            )
            await query.message.edit_text(
                f"<b>⌨️ Custom Topics / Subjects Selection</b>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n\n"
                f"{numbered}\n\n"
                f"Numbers (e.g. <code>1,3</code>), exact names comma se separate karke bhejein, ya sab select karne ke liye <code>all</code> bhejein <i>(120s timeout)</i>:",
                reply_markup=KM([[KB("🔙 Cancel", callback_data=f"batch_action:subjects:{cid}")]]),
            )
            asyncio.create_task(_prompt_custom_subjects(client, query.message, uid, cid, subject_names))
            return

        if action == "delete":
            cname = html.escape(str(b.get("select", "Unknown")))
            if db_instance.is_admin(uid):
                warn_txt = (
                    f"⚠️ <b>Permanent Delete Confirmation (Admin)</b>\n\n"
                    f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                    f"📚 <b>Name:</b> {cname}\n\n"
                    f"<i>Isse yeh batch sab jagah se (Admin, User, Upload History & Topic Cache) permanently delete ho jayega!</i>"
                )
            else:
                warn_txt = (
                    f"⚠️ <b>Delete Batch Confirmation</b>\n\n"
                    f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                    f"📚 <b>Name:</b> {cname}\n\n"
                    f"<i>Kya aap is batch ko apne saved batches se delete karna chahte hain?</i>"
                )
            await query.message.edit_text(
                warn_txt,
                reply_markup=KM(
                    [
                        [KB("🗑️ Yes, Delete Batch", callback_data=f"confirm_del:{cid}")],
                        [KB("🔙 Cancel", callback_data=f"manage_batch:{cid}")],
                    ]
                ),
            )
            return

        if action == "stop":
            request_stop_batch(cid)
            await query.message.edit_text(
                f"🛑 <b>Stop signal sent for Batch <code>{cid}</code>!</b>",
                reply_markup=_back_close_keyboard(),
            )
            return

        if action in ("resume", "reupload"):
            if cid in ACTIVE_BATCHES:
                await query.message.edit_text(f"⚠️ <b>Batch <code>{cid}</code> is already running!</b>")
                return

            api_base = b.get("api", "")
            token = b.get("token", "").replace("Bearer ", "").strip()
            userid = str(b.get("userid") or _extract_userid_from_jwt(token))
            force_reup = action == "reupload"

            await query.message.edit_text(
                f"⚡ <b>{'Full Re-Upload' if force_reup else 'Resume'} Started for Batch <code>{cid}</code>!</b>",
                reply_markup=_back_close_keyboard(),
            )
            asyncio.create_task(
                start_live_stream_batch(
                    bot=client,
                    course_id=b["course_id"],
                    api_base=api_base,
                    token=token,
                    userid=userid,
                    force_reupload=force_reup,
                )
            )


# ==========================================
# 4. RESOLUTION & CAPTION STYLE SELECTORS
# ==========================================
@Client.on_callback_query(filters.regex(r"^set_res:"), group=-1)
async def cb_set_resolution(client, query):
    if not await _check_cb_auth(query):
        return

    _, res_val, cid = query.data.split(":", 2)
    query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
    b = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
    if not _can_view_batch(query.from_user.id, b):
        await query.answer("❌ Batch not found.", show_alert=True)
        return

    await db_instance.update_batch_resolution(cid, res_val)
    res_label = "Best (Auto)" if res_val == "best" else f"{res_val}p"
    await query.answer(f"✅ Resolution set to {res_label}!", show_alert=False)
    await query.message.edit_text(
        f"✅ <b>Video Resolution Updated!</b>\n\n"
        f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"🎞 <b>Selected Resolution:</b> <code>{res_label}</code>\n\n"
        f"<i>All upcoming videos in this batch will use this resolution.</i>",
        reply_markup=get_resolution_selector_keyboard(cid, prefix="set_res", include_back=True),
    )
@Client.on_callback_query(filters.regex(r"^set_sched:"), group=-1)
async def cb_set_schedule(client, query):
    if not await _check_cb_auth(query):
        return

    _, raw_t, cid = query.data.split(":", 2)
    query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
    b = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
    if not _can_view_batch(query.from_user.id, b):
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
    await query.message.edit_text(
        reply_text,
        reply_markup=get_schedule_selector_keyboard(cid, current_time=new_time, include_back=True),
    )


@Client.on_callback_query(filters.regex(r"^(set_subj:|noop_subj$)"), group=-1)
async def cb_set_subjects(client, query):
    if not await _check_cb_auth(query):
        return
    if query.data == "noop_subj":
        await query.answer()
        return

    parts = query.data.split(":")
    sub_action = parts[1] if len(parts) > 1 else ""
    cid = parts[-1]
    uid = query.from_user.id

    query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
    b = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
    if not _can_view_batch(uid, b):
        await query.answer("❌ Batch not found.", show_alert=True)
        return

    if sub_action == "r":
        await query.answer("🔄 Refreshing topics list...", show_alert=False)
        subject_names = await _get_or_fetch_batch_subjects(uid, cid, b, force_refresh=True)
        cur_sel = b.get("selected_subjects") or []
        await query.message.edit_text(
            _format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, cur_sel),
            reply_markup=_build_topics_selector_keyboard(cid, subject_names, cur_sel, page=0),
        )
        return

    subject_names = await _get_or_fetch_batch_subjects(uid, cid, b)
    cur_sel = [" ".join(str(x).split()) for x in (b.get("selected_subjects") or []) if str(x).strip()]
    safe_page = 0

    if sub_action == "all":
        cur_sel = []
        await db_instance.update_batch_subjects(cid, cur_sel)
        await query.answer("🌐 All Topics selected!", show_alert=False)
    elif sub_action == "p" and len(parts) >= 4 and parts[2].isdigit():
        safe_page = int(parts[2])
        await query.answer()
    elif sub_action == "t" and len(parts) >= 5 and parts[2].isdigit():
        idx = int(parts[2])
        safe_page = int(parts[3]) if parts[3].isdigit() else 0
        if 0 <= idx < len(subject_names):
            target_name = subject_names[idx]
            target_cf = target_name.casefold()
            existing_cfs = [s.casefold() for s in cur_sel]
            if target_cf in existing_cfs:
                cur_sel = [s for s in cur_sel if s.casefold() != target_cf]
                toast = f"➖ Removed: {target_name[:30]}" if cur_sel else "🌐 All Topics active"
            else:
                cur_sel.append(target_name)
                toast = f"✅ Added: {target_name[:32]}"
            await db_instance.update_batch_subjects(cid, cur_sel)
            await query.answer(toast, show_alert=False)
        else:
            await query.answer("⚠️ List outdated — refreshing...", show_alert=False)
            subject_names = await _get_or_fetch_batch_subjects(uid, cid, b, force_refresh=True)
    else:
        await query.answer()

    await query.message.edit_text(
        _format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, cur_sel),
        reply_markup=_build_topics_selector_keyboard(cid, subject_names, cur_sel, page=safe_page),
    )


@Client.on_callback_query(filters.regex(r"^cap_style:"), group=-1)
async def cb_caption_style(client, query):
    await query.answer("✅ Fixed default caption format is active.", show_alert=False)