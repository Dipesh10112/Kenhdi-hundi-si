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
from master.database import db_instance
from modules.appx_master import add_batch
from modules.tasks import (
    start_live_stream_batch,
    ACTIVE_BATCHES,
    request_stop_batch,
    delete_batch_data,
    get_caption_selector_keyboard,
    get_resolution_selector_keyboard,
)

_CACHED_APPS: list[dict] = []


def _get_contact_button() -> KB:
    admin_username = getattr(Config, "ADMIN_USERNAME", "").strip().lstrip("@")
    if admin_username:
        return KB("💬 Contact Admin", url=f"https://t.me/{admin_username}")

    admin_id = getattr(Config, "ADMIN_ID", None) or getattr(Config, "OWNER_ID", None)
    if admin_id and str(admin_id).isdigit():
        return KB("💬 Contact Admin", url=f"tg://user?id={admin_id}")

    return KB("💬 Contact Admin", url="https://t.me/Telegram")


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
            cname = str(b.get("select", "Batch"))[:26]
            tag = " [UserDel]" if (is_adm and b.get("user_deleted")) else ""
            rows.append([KB(f"📚 [{cid}] {cname}{tag}", callback_data=f"manage_batch:{cid}")])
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
        cap_style = b.get("caption_style", "1")
        res_val = str(b.get("resolution") or "best")
        res_label = "Best (Auto)" if res_val == "best" else f"{res_val}p"

        extra_note = ""
        if db_instance.is_admin(uid) and b.get("user_deleted"):
            extra_note = f"\n👤 <b>User Owner:</b> <code>{b.get('user_id')}</code> <i>(Deleted by User)</i>"

        text = (
            f"<b>⚙️ Manage Batch</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Name:</b> {cname}\n"
            f"👥 <b>Group ID:</b> <code>{gid}</code>\n"
            f"🎞 <b>Resolution:</b> {res_label}\n"
            f"🎨 <b>Caption Style:</b> Type {cap_style}\n"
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
                    KB("🎞 Resolution", callback_data=f"batch_action:resolution:{cid}"),
                    KB("🎨 Caption Style", callback_data=f"batch_action:caption:{cid}"),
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
            res = await delete_batch_data(cid)
            await query.message.edit_text(
                f"🗑️ <b>Batch Permanently Deleted Everywhere!</b>\n\n"
                f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
                f"📦 <b>Batch Configs Removed:</b> <code>{res['batches_deleted']}</code>\n"
                f"📄 <b>Upload History Cleared:</b> <code>{res['files_cleared']}</code>\n"
                f"🗂 <b>Topic Cache Cleared:</b> <code>{res['topics_cleared']}</code>",
                reply_markup=KM([[KB("🔙 Back to Batches", callback_data="show_batch_list")], [KB("🏠 Home", callback_data="home")]]),
            )
        else:
            request_stop_batch(cid)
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

        if action == "caption":
            await query.message.edit_text(
                msg.CAPTION_STYLE_PREVIEW,
                reply_markup=get_caption_selector_keyboard(cid),
                disable_web_page_preview=True,
            )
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
@Client.on_callback_query(filters.regex(r"^cap_style:"), group=-1)
async def cb_caption_style(client, query):
    if not await _check_cb_auth(query):
        return

    _, style_num, cid = query.data.split(":", 2)
    query_ids = [cid, int(cid)] if cid.isdigit() else [cid]

    await db_instance.batches.update_many(
        {"course_id": {"$in": query_ids}},
        {"$set": {"caption_style": str(style_num)}},
    )

    styles = getattr(msg, "CAPTION_STYLES", {})
    style_name = styles.get(str(style_num), {}).get("name", f"Type {style_num}")

    await query.answer(f"✅ Caption Style set to Type {style_num}!", show_alert=False)
    await query.message.edit_text(
        f"✅ <b>Caption Style Updated!</b>\n\n"
        f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"🎨 <b>Selected Style:</b> Type {style_num} ({html.escape(style_name)})\n\n"
        f"<i>All upcoming uploads in this batch will automatically use this caption format.</i>\n\n"
        f"🛠 <i>Developer: GUTS MEDIA DOWNLOADER</i>",
        reply_markup=get_caption_selector_keyboard(cid),
    )