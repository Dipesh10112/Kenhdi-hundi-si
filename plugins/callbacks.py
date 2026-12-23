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
from config import Config
from constant import msg
from constant.buttom import KB, KM, edit_ui_message, get_contact_button, get_start_menu_keyboard, send_ui_message
from master.database import db_instance
from modules.appx_master import add_batch
from modules.saved_batches import (
    apply_schedule_and_format,
    back_close_keyboard as _back_close_keyboard,
    get_schedule_selector_keyboard,
    handle_batch_manager,
    handle_set_caption_style,
    handle_set_resolution,
    handle_set_schedule,
    handle_set_subjects,
)
from modules.shortener import build_verification_prompt, handle_shortener_callback
from modules.tasks import ACTIVE_BATCHES
from modules.ui_editor import handle_ui_callback

_CACHED_APPS: list[dict] = []


def _get_contact_button() -> KB:
    return get_contact_button()


async def _check_cb_auth(query, client=None) -> bool:
    if not query.from_user:
        return False
    uid = query.from_user.id
    if await db_instance.is_user_authorized(uid):
        return True

    cfg = await db_instance.get_shortener_config()
    if cfg.get("enabled"):
        await query.answer("🔐 Verification required / expired! Please verify again.", show_alert=True)
        uname = query.from_user.first_name or "User"
        bot_cli = client or getattr(query, "_client", None)
        prompt_text, prompt_kb = await build_verification_prompt(
            bot_cli,
            uid,
            user_name=uname,
            extra_notice="⌛ <b>Access Expired or Unverified</b>\n<i>Bot use karne ke liye dubara verify karein:</i>",
        )
        try:
            await edit_ui_message(
                bot_cli,
                query.message,
                prompt_text,
                reply_markup=prompt_kb,
                disable_web_page_preview=True,
            )
            return False
        except Exception:
            try:
                await send_ui_message(
                    bot_cli,
                    query.message,
                    prompt_text,
                    reply_markup=prompt_kb,
                    disable_web_page_preview=True,
                )
            except Exception:
                pass
        return False

    await query.answer("🚫 Access Denied! Contact Admin for authorization.", show_alert=True)
    try:
        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>🚫 ACCESS DENIED</b></blockquote>\n\n"
            f"Your User ID (<code>{uid}</code>) is not authorized to use <b>LEO MEDIA DOWNLOADER</b>.",
            reply_markup=KM([[_get_contact_button()]]),
        )
    except Exception:
        pass
    return False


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

    try:
        from upload_appxapis import load_repo_appxapis
        apps.extend(load_repo_appxapis())
    except Exception as e:
        print(f"Repo appxapis.json fallback error: {e}")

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

    rows.append([KB("🔄 Refresh Apps", callback_data="appxlist:refresh", style="success")])
    rows.append([KB("🏠 Home", callback_data="home", style="primary"), KB("❌ Close", callback_data="close", style="danger")])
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

    if not await _check_cb_auth(query, client):
        return

    if data == "stats" and not db_instance.is_admin(query.from_user.id):
        await query.answer("🚫 Bot Stats sirf Admin ke liye hai!", show_alert=True)
        return

    await query.answer()

    if data == "home":
        is_adm = db_instance.is_admin(query.from_user.id)
        await edit_ui_message(
            client,
            query.message,
            msg.START_MSG,
            reply_markup=get_start_menu_keyboard(is_admin=is_adm),
            disable_web_page_preview=True,
        )

    elif data == "help":
        await edit_ui_message(client, query.message, msg.HELP_MSG, reply_markup=_back_close_keyboard(), disable_web_page_preview=True)

    elif data == "legal":
        await edit_ui_message(client, query.message, msg.LEGAL_DISCLAIMER, reply_markup=_back_close_keyboard(), disable_web_page_preview=True)

    elif data == "stats":
        visible_batches = await db_instance.get_visible_batches(query.from_user.id, limit=500)
        total_batches = len(visible_batches)
        total_uploaded = await db_instance.uploaded_files.count_documents({})
        total_users = await db_instance.authorized_users.count_documents({})
        running_count = len(ACTIVE_BATCHES)

        stats_text = (
            f"<blockquote><b>📊 BOT STATISTICS</b>\n"
            f"<i>LEO MEDIA DOWNLOADER</i></blockquote>\n\n"
            f"<blockquote>📚 <b>Saved Batches:</b> <code>{total_batches}</code>\n"
            f"⚡ <b>Active Streams:</b> <code>{running_count}</code>\n"
            f"📦 <b>Files Uploaded:</b> <code>{total_uploaded}</code>\n"
            f"👥 <b>Authorized Users:</b> <code>{total_users}</code></blockquote>"
        )
        await edit_ui_message(client, query.message, stats_text, reply_markup=_back_close_keyboard())


# ==========================================
# 2. A-Z LETTER-WISE APPX / CLASSX SELECTOR
# ==========================================
@Client.on_callback_query(filters.regex(r"^(appxlist|cb_appxlist|alpha_action|page_action|appx_action)"), group=-1)
async def cb_appx_router(client, query):
    if not await _check_cb_auth(query, client):
        return

    data = query.data
    await query.answer()

    if data.startswith(("appxlist", "cb_appxlist")):
        force = data.endswith(":refresh")
        apps = await _load_apps(force=force)
        if not apps:
            await edit_ui_message(
                client,
                query.message,
                "<blockquote><b>⚠️ NO APPS FOUND</b></blockquote>\n\n"
                "No AppX / ClassX apps were found in MongoDB.\n"
                "<i>Make sure your apps collection is synced.</i>",
                reply_markup=_back_close_keyboard(),
            )
            return

        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>📚 SELECT COACHING PLATFORM (A–Z)</b></blockquote>\n\n"
            f"📦 <b>Available Apps:</b> <code>{len(apps)}</code>\n"
            f"👇 <i>Pick the starting letter of your app:</i>",
            reply_markup=_build_alphabet_keyboard(apps),
        )
        return

    if data.startswith(("alpha_action:", "page_action:")):
        _, letter, page_str = data.split(":")
        page = int(page_str)
        apps = await _load_apps()
        filtered = [a for a in apps if str(a.get("name", "")).upper().startswith(letter.upper())]

        if not filtered:
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>📭 NO APPS UNDER '{letter}'</b></blockquote>\n\n"
                f"<i>Try selecting another letter below.</i>",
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
            nav.append(KB("⬅️ Prev", callback_data=f"page_action:{letter}:{page - 1}", style="primary"))
        if page + 1 < total_pages:
            nav.append(KB("Next ➡️", callback_data=f"page_action:{letter}:{page + 1}", style="primary"))
        if nav:
            rows.append(nav)

        rows.append([KB("🔙 A–Z Menu", callback_data="appxlist", style="primary"), KB("❌ Close", callback_data="close", style="danger")])

        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>🔤 PLATFORMS STARTING WITH '{letter}'</b></blockquote>\n"
            f"📄 <b>Page:</b> <code>{page + 1}/{total_pages}</code> • 📦 <b>Apps:</b> <code>{len(filtered)}</code>\n\n"
            f"👇 <i>Tap your app to login &amp; browse batches:</i>",
            reply_markup=KM(rows),
        )
        return

    if data.startswith("appx_action:"):
        idx = int(data.split(":")[1])
        apps = await _load_apps()
        if idx < 0 or idx >= len(apps):
            await query.message.edit_text(
                "<blockquote><b>❌ SELECTION EXPIRED</b></blockquote>\n"
                "<i>Please tap /start and choose your app again.</i>"
            )
            return

        chosen = apps[idx]
        app_name = chosen["name"]
        api_url = chosen["api"]

        await query.message.edit_text(
            f"<blockquote><b>📱 SELECTED PLATFORM</b>\n"
            f"🏷 <b>App:</b> {html.escape(app_name)}\n"
            f"🔗 <b>API:</b> <code>{html.escape(api_url)}</code></blockquote>\n\n"
            f"⏳ <i>Checking saved session...</i>"
        )
        asyncio.create_task(add_batch(client, query.message, api_url, app_name))


# ==========================================
# 3. SAVED BATCHES ROUTERS -> modules/saved_batches.py
# ==========================================
@Client.on_callback_query(filters.regex(r"^(show_batch_list|manage_batch:|batch_action:|confirm_del:)"), group=-1)
async def cb_batch_manager(client, query):
    if not await _check_cb_auth(query, client):
        return
    await handle_batch_manager(client, query)


@Client.on_callback_query(filters.regex(r"^set_res:"), group=-1)
async def cb_set_resolution(client, query):
    if not await _check_cb_auth(query, client):
        return
    await handle_set_resolution(query, client=client)


@Client.on_callback_query(filters.regex(r"^set_sched:"), group=-1)
async def cb_set_schedule(client, query):
    if not await _check_cb_auth(query, client):
        return
    await handle_set_schedule(client, query)


@Client.on_callback_query(filters.regex(r"^(set_subj:|noop_subj$)"), group=-1)
async def cb_set_subjects(client, query):
    if not await _check_cb_auth(query, client):
        return
    await handle_set_subjects(query, client=client)


@Client.on_callback_query(filters.regex(r"^cap_style:"), group=-1)
async def cb_caption_style(client, query):
    if not await _check_cb_auth(query, client):
        return
    await handle_set_caption_style(client, query)


@Client.on_callback_query(filters.regex(r"^shortener_cb:"), group=-1)
async def cb_shortener_admin(client, query):
    await handle_shortener_callback(client, query)


@Client.on_callback_query(filters.regex(r"^ui_cb:"), group=-1)
async def cb_ui_editor_admin(client, query):
    await handle_ui_callback(client, query)