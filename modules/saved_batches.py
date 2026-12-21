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
import html
import json

from pyrogram.types import InlineKeyboardButton as KB, InlineKeyboardMarkup as KM

from listener import ListenerCancelled
from master.database import db_instance
from modules.appx_master import fetch_batch_subjects
from modules.captions import extract_credit_from_message, format_credit_display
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

SCHEDULE_PRESETS = ("06:00", "09:00", "12:00", "18:00", "21:00", "23:00")
_BATCH_SUBJECTS_CACHE: dict[tuple[str, str], list[str]] = {}


def back_close_keyboard() -> KM:
    return KM([[KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")]])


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


async def apply_schedule_and_format(
    client, cid, batch_doc: dict, raw_time: str
) -> tuple[bool, str | None, str]:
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


async def prompt_custom_schedule(client, message, uid: int, cid: str):
    """Listen for a custom HH:MM IST schedule input or 'off' in chat."""
    back_markup = KM([[KB("🔙 Back to Auto-Upload", callback_data=f"batch_action:schedule:{cid}")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=120)
    except ListenerCancelled:
        try:
            await message.edit_text("❌ <b>Cancelled!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return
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
    if raw_text.lower() in {"/cancel", "cancel"}:
        await message.edit_text("❌ <b>Cancelled!</b>", reply_markup=back_markup)
        return
    raw_time = "off" if is_schedule_off(raw_text) else raw_text
    b = await find_batch_by_cid(cid)
    if not can_view_batch(uid, b):
        await message.edit_text("❌ <b>Batch not found.</b>", reply_markup=back_close_keyboard())
        return

    _, new_time, reply_text = await apply_schedule_and_format(client, cid, b, raw_time)
    await message.edit_text(
        reply_text,
        reply_markup=get_schedule_selector_keyboard(cid, current_time=new_time, include_back=True),
    )


async def prompt_custom_credit(client, message, uid: int, cid: str):
    """Listen for custom Credit Name (+ optional link) or 'no' for an existing saved batch."""
    back_markup = KM([[KB("🔙 Back to Batch", callback_data=f"manage_batch:{cid}")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=180)
    except ListenerCancelled:
        try:
            await message.edit_text("❌ <b>Cancelled!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return
    except asyncio.TimeoutError:
        try:
            await message.edit_text("⏳ <b>Credit input timed out!</b>", reply_markup=back_markup)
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
        await message.edit_text("❌ <b>Cancelled!</b>", reply_markup=back_markup)
        return

    b = await find_batch_by_cid(cid)
    if not can_view_batch(uid, b):
        await message.edit_text("❌ <b>Batch not found.</b>", reply_markup=back_close_keyboard())
        return

    new_credit = None if raw_credit.lower() in ("", "no", "none", "null") else raw_credit
    await db_instance.update_batch_credit(cid, new_credit)
    disp = format_credit_display(new_credit or "", fallback_label="Your Telegram Name")
    await message.edit_text(
        f"✅ <b>Credit Updated!</b>\n\n"
        f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"🏷 <b>New Credit:</b> {disp}\n\n"
        f"<i>Ab aage upload hone wale sabhi files ke caption mein yahi naam/link aayega.</i>",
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


async def get_or_fetch_batch_subjects(
    uid: int, cid: str, batch_doc: dict, force_refresh: bool = False
) -> list[str]:
    """Load batch topics/subjects from cache or live AppX/ClassX API."""
    cache_key = (str(uid), str(cid))
    if not force_refresh and cache_key in _BATCH_SUBJECTS_CACHE:
        return _BATCH_SUBJECTS_CACHE[cache_key]

    api_base = str(batch_doc.get("api") or "").strip()
    token = str(batch_doc.get("token") or "").replace("Bearer ", "").strip()
    userid = str(batch_doc.get("userid") or extract_userid_from_jwt(token))
    names = await fetch_batch_subjects(api_base, batch_doc.get("course_id", cid), token, userid=userid)
    if names:
        _BATCH_SUBJECTS_CACHE[cache_key] = names
    return names


def build_topics_selector_keyboard(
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


def format_topics_selector_text(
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


async def prompt_custom_subjects(client, message, uid: int, cid: str, subject_names: list[str]):
    """Listen for comma-separated topic numbers/names or 'all' for a saved batch."""
    back_markup = KM([[KB("🔙 Back to Topics", callback_data=f"batch_action:subjects:{cid}")]])
    try:
        user_msg = await client.listen(chat_id=message.chat.id, timeout=120)
    except ListenerCancelled:
        try:
            await message.edit_text("❌ <b>Cancelled!</b>", reply_markup=back_markup)
        except Exception:
            pass
        return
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
    if raw_text.lower() in {"/cancel", "cancel"}:
        await message.edit_text("❌ <b>Cancelled!</b>", reply_markup=back_markup)
        return

    b = await find_batch_by_cid(cid)
    if not can_view_batch(uid, b):
        await message.edit_text("❌ <b>Batch not found.</b>", reply_markup=back_close_keyboard())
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
    text = format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, new_sel)
    await message.edit_text(
        text,
        reply_markup=build_topics_selector_keyboard(cid, subject_names, new_sel, page=0),
    )


# ==========================================
# 3. INLINE CALLBACK HANDLERS
# ==========================================
async def handle_batch_manager(client, query):
    """Handle show_batch_list, manage_batch:<cid>, confirm_del:<cid>, and batch_action:<act>:<cid>."""
    data = query.data
    uid = query.from_user.id
    await query.answer()

    if data == "show_batch_list":
        batches = await db_instance.get_visible_batches(uid, limit=50)
        if not batches:
            await query.message.edit_text(
                "📭 <b>No saved batches found.</b>\nClick <b>Select AppX / ClassX App</b> to add one!",
                reply_markup=back_close_keyboard(),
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
            "<b>📋 Your Saved Batches:</b>\n<i>Select a batch to resume, re-upload, change topics/resolution, stop or delete:</i>",
            reply_markup=KM(rows),
        )
        return

    if data.startswith("manage_batch:"):
        cid = data.split(":", 1)[1]
        b = await find_batch_by_cid(cid)
        if not can_view_batch(uid, b):
            await query.message.edit_text("❌ <b>Batch not found.</b>", reply_markup=back_close_keyboard())
            return

        cname = html.escape(str(b.get("select", "Unknown")))
        gid = b.get("group_id", "N/A")
        status = b.get("status", "idle")
        res_val = str(b.get("resolution") or "best")
        res_label = "Best (Auto)" if res_val == "best" else f"{res_val}p"
        sched_val = str(b.get("time") or "").strip()
        sched_label = f"{sched_val} IST" if sched_val else "Not Set"
        topics_label = html.escape(format_topics_label(b.get("selected_subjects")))
        credit_disp = format_credit_display(b.get("credit") or "", fallback_label="Telegram Name")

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
            f"🏷 <b>Credit:</b> {credit_disp}\n"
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
                    KB("🏷 Credit / Link", callback_data=f"batch_action:credit:{cid}"),
                ],
                [
                    KB("🛑 Stop Batch", callback_data=f"batch_action:stop:{cid}"),
                    KB("🗑️ Delete Batch", callback_data=f"batch_action:delete:{cid}"),
                ],
                [KB("🔙 Back to Batches", callback_data="show_batch_list")],
            ]
        )
        await query.message.edit_text(text, reply_markup=buttons, disable_web_page_preview=True)
        return

    if data.startswith("confirm_del:"):
        cid = data.split(":", 1)[1]
        b = await find_batch_by_cid(cid)
        if not can_view_batch(uid, b):
            await query.message.edit_text("❌ <b>Batch not found.</b>", reply_markup=back_close_keyboard())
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
        b = await find_batch_by_cid(cid)
        if not can_view_batch(uid, b):
            await query.message.edit_text("❌ <b>Batch not found.</b>", reply_markup=back_close_keyboard())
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
            asyncio.create_task(prompt_custom_schedule(client, query.message, uid, cid))
            return

        if action == "subjects":
            await query.message.edit_text(
                f"⏳ <b>Loading topics/subjects for Batch <code>{cid}</code>...</b>"
            )
            subject_names = await get_or_fetch_batch_subjects(uid, cid, b)
            cur_sel = b.get("selected_subjects") or []
            await query.message.edit_text(
                format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, cur_sel),
                reply_markup=build_topics_selector_keyboard(cid, subject_names, cur_sel, page=0),
            )
            return

        if action == "subjects_custom":
            subject_names = await get_or_fetch_batch_subjects(uid, cid, b)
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
            asyncio.create_task(prompt_custom_subjects(client, query.message, uid, cid, subject_names))
            return

        if action == "credit":
            cur_disp = format_credit_display(b.get("credit") or "", fallback_label="Your Telegram Name")
            await query.message.edit_text(
                f"<b>🏷 Edit Credit Name &amp; Link</b>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📌 <b>Current Credit:</b> {cur_disp}\n\n"
                f"Apna naam (aur optional link) bhejein:\n"
                f"• <code>My Name</code> — Sirf naam\n"
                f"• <code>My Name | https://t.me/MyChannel</code> — Naam + Link\n"
                f"• <code>My Name | @MyChannel</code> — Naam + Username link\n"
                f"• Ya Telegram formatting se text par link lagakar bhejein\n\n"
                f"<i><code>no</code> bhejne par aapka Telegram name use hoga (Cancel: /cancel).</i>",
                reply_markup=KM([[KB("🔙 Cancel", callback_data=f"manage_batch:{cid}")]]),
                disable_web_page_preview=True,
            )
            asyncio.create_task(prompt_custom_credit(client, query.message, uid, cid))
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
            await stop_and_cleanup_batch(cid, user_id=uid)
            await query.message.edit_text(
                f"🛑 <b>Batch <code>{cid}</code> Stopped &amp; Removed from Active Queue!</b>",
                reply_markup=back_close_keyboard(),
            )
            return

        if action in ("resume", "reupload"):
            if cid in ACTIVE_BATCHES:
                await query.message.edit_text(f"⚠️ <b>Batch <code>{cid}</code> is already running!</b>")
                return

            api_base = b.get("api", "")
            token = b.get("token", "").replace("Bearer ", "").strip()
            userid = str(b.get("userid") or extract_userid_from_jwt(token))
            force_reup = action == "reupload"

            await query.message.edit_text(
                f"⚡ <b>{'Full Re-Upload' if force_reup else 'Resume'} Started for Batch <code>{cid}</code>!</b>",
                reply_markup=back_close_keyboard(),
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


async def handle_set_resolution(query):
    """Handle set_res:<res>:<cid> inline selection."""
    _, res_val, cid = query.data.split(":", 2)
    b = await find_batch_by_cid(cid)
    if not can_view_batch(query.from_user.id, b):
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
    await query.message.edit_text(
        reply_text,
        reply_markup=get_schedule_selector_keyboard(cid, current_time=new_time, include_back=True),
    )


async def handle_set_subjects(query):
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

    if sub_action == "r":
        await query.answer("🔄 Refreshing topics list...", show_alert=False)
        subject_names = await get_or_fetch_batch_subjects(uid, cid, b, force_refresh=True)
        cur_sel = b.get("selected_subjects") or []
        await query.message.edit_text(
            format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, cur_sel),
            reply_markup=build_topics_selector_keyboard(cid, subject_names, cur_sel, page=0),
        )
        return

    subject_names = await get_or_fetch_batch_subjects(uid, cid, b)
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
            subject_names = await get_or_fetch_batch_subjects(uid, cid, b, force_refresh=True)
    else:
        await query.answer()

    await query.message.edit_text(
        format_topics_selector_text(cid, b.get("select", "Unknown"), subject_names, cur_sel),
        reply_markup=build_topics_selector_keyboard(cid, subject_names, cur_sel, page=safe_page),
    )


# ==========================================
# 4. SAVED BATCH TEXT COMMAND HANDLERS
# ==========================================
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
            "<b>♻️ Re-Upload / Recover Batch Lectures</b>\n",
            "<i>Re-send all lectures (including already uploaded ones) to the same or a new group:</i>\n",
        ]
        for b in batches:
            cid = b.get("course_id", "N/A")
            cname = html.escape(str(b.get("select", "Unknown"))[:35])
            gid = b.get("group_id", "N/A")
            tag = " <i>[User Deleted]</i>" if (db_instance.is_admin(uid) and b.get("user_deleted")) else ""
            lines.append(f"• <code>/reupload {cid}</code> — <b>{cname}</b> (Group: <code>{gid}</code>){tag}")

        lines.append("\n💡 <b>Send to a new group:</b>\n<code>/reupload &lt;batch_id&gt; &lt;new_group_id&gt;</code>")
        lines.append("\n🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>")
        await message.reply_text("\n".join(lines))
        return

    cid = parts[1].strip()
    new_group_id = parts[2].strip() if len(parts) >= 3 else None

    if cid in ACTIVE_BATCHES:
        await message.reply_text(
            f"⚠️ Batch <code>{cid}</code> is currently running!\nUse <code>/stop {cid}</code> first."
        )
        return

    batch_doc = await find_batch_by_cid(cid)
    if not can_view_batch(uid, batch_doc):
        await message.reply_text(f"❌ <b>Batch ID <code>{cid}</code> not found in your saved batches.</b>")
        return

    query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
    if new_group_id and new_group_id.lstrip("-").isdigit():
        await db_instance.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {"$set": {"group_id": int(new_group_id)}},
        )
        target_group = new_group_id
    else:
        target_group = batch_doc.get("group_id", "N/A")

    api_base = batch_doc.get("api", "")
    token = batch_doc.get("token", "").replace("Bearer ", "").strip()
    userid = str(batch_doc.get("userid") or extract_userid_from_jwt(token))

    if not (api_base and token):
        await message.reply_text(f"❌ <b>Missing API or Token for Batch <code>{cid}</code>.</b>")
        return

    course_name = html.escape(str(batch_doc.get("select", "Unknown")))
    await db_instance.save_batch_status(
        batch_doc.get("user_id", message.from_user.id), batch_doc["course_id"], "reuploading"
    )

    await message.reply_text(
        f"♻️ <b>Full Re-Upload Started!</b>\n\n"
        f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📚 <b>Batch:</b> {course_name}\n"
        f"👥 <b>Target Group:</b> <code>{target_group}</code>\n"
        f"⚡ <b>Mode:</b> Instant Log-Cache Forward + Live Fallback\n\n"
        f"🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>"
    )

    asyncio.create_task(
        start_live_stream_batch(
            bot=client,
            course_id=batch_doc["course_id"],
            api_base=api_base,
            token=token,
            userid=userid,
            force_reupload=True,
        )
    )


async def handle_delbatch_command(client, message):
    """Handle /delbatch [batch_id] for saved batches."""
    uid = message.from_user.id
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        batches = await db_instance.get_visible_batches(uid, limit=50)
        lines = [
            "⚠️ <b>Usage:</b> <code>/delbatch &lt;batch_id&gt;</code>\n",
            "<i>Isse batch aapke saved batches se delete ho jayega (Admin ke liye permanent delete hoga).</i>\n",
        ]
        if batches:
            lines.append("<b>📋 Saved Batches:</b>")
            for b in batches:
                cid = b.get("course_id", "N/A")
                cname = html.escape(str(b.get("select", "Unknown"))[:35])
                tag = " <i>[User Deleted]</i>" if (db_instance.is_admin(uid) and b.get("user_deleted")) else ""
                lines.append(f"• <code>/delbatch {cid}</code> — <b>{cname}</b>{tag}")
        return await message.reply_text("\n".join(lines))

    batch_id = parts[1].strip()
    batch_doc = await find_batch_by_cid(batch_id)
    if not can_view_batch(uid, batch_doc):
        return await message.reply_text(f"❌ <b>Batch ID <code>{batch_id}</code> not found in your saved batches.</b>")

    if db_instance.is_admin(uid):
        res = await delete_batch_data(batch_id, bot=client)
        await message.reply_text(
            f"🗑️ <b>Batch Permanently Deleted Everywhere!</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{batch_id}</code>\n"
            f"📦 <b>Batch Configs Removed:</b> <code>{res['batches_deleted']}</code>\n"
            f"📄 <b>Upload History Cleared:</b> <code>{res['files_cleared']}</code>\n"
            f"🪵 <b>Log Cache Cleared:</b> <code>{res.get('msg_logs_cleared', 0)}</code>\n"
            f"🗂 <b>Topic Cache Cleared:</b> <code>{res['topics_cleared']}</code>\n\n"
            f"✅ <i>Ab yeh batch Admin aur sabhi Users ke paas se (DB records) hat gaya hai; Telegram Log Group ke messages/topics safe hain.</i>"
        )
    else:
        request_stop_batch(batch_id)
        cancel_batch_scheduler(batch_id)
        await db_instance.soft_delete_batch_for_user(uid, batch_id)
        await message.reply_text(
            f"🗑️ <b>Batch Deleted!</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{batch_id}</code>\n"
            f"✅ <i>Yeh batch aapke saved batches, reupload aur sabhi user lists se hata diya gaya hai.</i>"
        )


async def handle_autoupload_command(client, message):
    """Handle /autoupload [batch_id] [HH:MM|off] for saved batches."""
    uid = message.from_user.id
    parts = message.text.split(maxsplit=2)

    if len(parts) < 2 or not parts[1].strip():
        batches = await db_instance.get_visible_batches(uid, limit=50)
        if not batches:
            await message.reply_text("📭 <b>No saved batches found in database.</b>")
            return

        lines = [
            "<b>⏰ Daily Auto-Upload Scheduler</b>\n",
            "<i>Pehle se uploaded batches par daily auto-scan & upload set/update karein:</i>\n",
        ]
        for b in batches:
            cid = b.get("course_id", "N/A")
            cname = html.escape(str(b.get("select", "Unknown"))[:32])
            sched_val = str(b.get("time") or "").strip()
            sched_badge = f"⏰ <code>{sched_val} IST</code>" if sched_val else "⚪ <i>Not Set</i>"
            lines.append(f"• <code>{cid}</code> — <b>{cname}</b> ({sched_badge})")

        lines.append(
            "\n💡 <b>Usage:</b>\n"
            "• <code>/autoupload &lt;batch_id&gt; 21:30</code> — Daily IST time set karein\n"
            "• <code>/autoupload &lt;batch_id&gt; off</code> — Auto-upload band karein\n"
            "• <code>/autoupload &lt;batch_id&gt;</code> — Preset buttons kholein"
        )
        await message.reply_text(
            "\n".join(lines),
            reply_markup=KM([[KB("📋 My Batches", callback_data="show_batch_list")]]),
        )
        return

    cid = parts[1].strip()
    batch_doc = await find_batch_by_cid(cid)
    if not can_view_batch(uid, batch_doc):
        await message.reply_text(f"❌ <b>Batch ID <code>{cid}</code> not found in your saved batches.</b>")
        return

    cur_sched = str(batch_doc.get("time") or "").strip() or None
    if len(parts) < 3 or not parts[2].strip():
        cur_label = f"{cur_sched} IST" if cur_sched else "Not Set"
        cname = html.escape(str(batch_doc.get("select", "Unknown")))
        await message.reply_text(
            f"<b>⏰ Set Daily Auto-Upload Schedule</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Name:</b> {cname}\n"
            f"📌 <b>Current Schedule:</b> <code>{cur_label}</code>\n\n"
            f"<i>Neeche se daily IST time select karein, Custom Time bhejein, ya command use karein:</i>\n"
            f"<code>/autoupload {cid} 21:30</code>",
            reply_markup=get_schedule_selector_keyboard(cid, current_time=cur_sched, include_back=True),
        )
        return

    raw_time = parts[2].strip()
    _, new_time, reply_text = await apply_schedule_and_format(client, cid, batch_doc, raw_time)
    await message.reply_text(
        reply_text,
        reply_markup=get_schedule_selector_keyboard(cid, current_time=new_time, include_back=True),
    )
