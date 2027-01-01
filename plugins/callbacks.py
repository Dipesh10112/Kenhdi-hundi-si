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
import ipaddress
import json
import os
import re
import string
from urllib.parse import urlparse
from pyrogram import Client, filters
from pyrogram.errors import QueryIdInvalid
from config import Config
from constant import msg
from constant.buttom import KB, KM, edit_ui_message, get_contact_button, get_start_menu_keyboard, send_ui_message
from listener import ListenerCancelled, cancel_waiters, has_active_waiters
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
    handle_subject_groups_callback,
)
from modules.shortener import build_verification_prompt, handle_shortener_callback
from modules.tasks import ACTIVE_BATCHES
from modules.ui_editor import handle_ui_callback, send_start_screen

_CACHED_APPS: list[dict] = []
_CUSTOM_API_CHOICES: dict[int, list[dict]] = {}
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_URL_SCAN_RE = re.compile(r"https?://[^\s<>\"'`\]}]+", re.I)
_INVISIBLE_CHARS_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_APPX_BASE_DOMAINS = ("classx.co.in", "appx.co.in", "teachx.in", "akamai.net.in")
_APPX_RESERVED_SUBDOMAINS = {"api", "player", "appx-play", "iframeplayer", "cdn", "static", "appx-content", "appx-static"}
_MAX_API_FILE_BYTES = 512 * 1024


def _appx_base_domain(host: str) -> str | None:
    for base in _APPX_BASE_DOMAINS:
        if host.endswith(f".{base}"):
            return base
    return None


def _clean_raw_input(val: str) -> str:
    return _INVISIBLE_CHARS_RE.sub("", str(val or "")).strip()


def _derive_app_name(api_url: str) -> str:
    host = (urlparse(api_url).hostname or "").lower().strip(".")
    label = host.split(".", 1)[0] if host else "Custom App"
    if label.startswith("www") and len(label) > 4:
        label = label[3:].lstrip("-_")
    if label.endswith("api") and len(label) > 5:
        label = label[:-3].rstrip("-_")
    cleaned = " ".join(re.split(r"[-_]+", label)).strip()
    return (cleaned.title() if cleaned else "Custom App")[:40]


def _validate_custom_api_url(raw_url: str) -> str | None:
    """Validate and normalize a user-supplied AppX API URL while blocking local/internal SSRF targets."""
    val = _clean_raw_input(raw_url).strip("<>\"'`()[]{}")
    if not val or any(ch.isspace() for ch in val):
        return None
    if val.lower().startswith(("javascript:", "data:", "file:", "ftp:", "vbscript:", "mailto:")):
        return None
    if "://" not in val:
        val = f"https://{val}"
    try:
        parsed = urlparse(val)
        port = parsed.port
    except ValueError:
        return None
    except Exception:
        return None

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    if parsed.username or parsed.password:
        return None
    if port not in (None, 80, 443):
        return None

    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        return None
    if host in {"localhost", "metadata.google.internal", "metadata"} or host.endswith(
        (".localhost", ".local", ".internal")
    ):
        return None

    try:
        ip_obj = ipaddress.ip_address(host)
        if not ip_obj.is_global:
            return None
    except ValueError:
        if not _HOST_RE.match(host):
            return None

    if host.startswith("www.") and host.count(".") >= 2:
        host = host[4:]

    base_domain = _appx_base_domain(host)
    if base_domain:
        scheme = "https"
        sub = host[: -(len(base_domain) + 1)]
        if (
            "." not in sub
            and "api" not in sub
            and sub not in _APPX_RESERVED_SUBDOMAINS
            and not sub.startswith(("transcoded-", "appx-"))
        ):
            host = f"{sub}api.{base_domain}"
        path_part = ""
        port_part = ""
    else:
        port_part = f":{port}" if port in (80, 443) and ((scheme == "http" and port != 80) or (scheme == "https" and port != 443)) else ""
        path_part = re.sub(
            r"/(?:get|post|courses|new-courses|test-series|content|login|purchases|free-content)(?:/.*)?$",
            "",
            (parsed.path or "").rstrip("/"),
            flags=re.I,
        )
    return f"{scheme}://{host}{port_part}{path_part}"


def _resolve_custom_api_with_apps(entry: dict, apps: list[dict]) -> dict:
    """Resolve non-API website URLs (e.g. parmaracademy.in) to their exact AppX API from A-Z directory."""
    api = str(entry.get("api") or "")
    name = str(entry.get("name") or "")
    parsed = urlparse(api)
    host = (parsed.hostname or "").lower().rstrip(".")
    base_domain = _appx_base_domain(host)

    # Keep explicit *api.<appx_domain> URLs untouched so we never override a user's chosen API domain.
    if base_domain:
        first = host.split(".", 1)[0]
        if "api" in first:
            for a in apps or []:
                a_api = _validate_custom_api_url(str(a.get("api") or ""))
                if a_api and a_api.lower() == api.lower():
                    return {"name": name or a.get("name") or _derive_app_name(a_api), "api": a_api}
            return entry

    if not apps or not host:
        return entry

    stem = host[4:] if host.startswith("www.") else host
    stem_label = re.sub(r"[^a-z0-9]", "", stem.split(".", 1)[0].lower())
    if len(stem_label) < 4:
        return entry

    matches: dict[str, dict] = {}
    for a in apps:
        a_api = _validate_custom_api_url(str(a.get("api") or ""))
        if not a_api:
            continue
        a_host = (urlparse(a_api).hostname or "").lower()
        a_sub = a_host.split(".", 1)[0]
        if a_sub.endswith("api") and len(a_sub) > 5:
            a_sub = a_sub[:-3]
        a_sub_clean = re.sub(r"[^a-z0-9]", "", a_sub)
        a_name_clean = re.sub(r"[^a-z0-9]", "", str(a.get("name") or "").lower())
        if stem_label in (a_sub_clean, a_name_clean):
            matches[a_api.lower()] = {"name": str(a.get("name") or name or _derive_app_name(a_api)), "api": a_api}

    if len(matches) == 1:
        resolved = next(iter(matches.values()))
        return {"name": resolved["name"], "api": resolved["api"]}
    return entry


def _parse_custom_appx_entries(raw_text: str) -> list[dict]:
    """Parse one or more {name, api} entries from raw text, URL, .txt lines, or .json payload."""
    text = _clean_raw_input(raw_text)
    if not text:
        return []

    name_keys = ("name", "app_name", "appName", "title", "Title", "select", "platform", "coaching", "institute", "app")
    api_keys = ("api", "api_url", "apiUrl", "url", "URL", "base_url", "baseUrl", "link", "domain", "host")
    entries: list[dict] = []

    def _add(name_val: str | None, api_val: str | None):
        norm_api = _validate_custom_api_url(api_val or "")
        if not norm_api:
            return
        clean_name = " ".join(str(name_val or "").split()).strip()[:40] or _derive_app_name(norm_api)
        entries.append({"name": clean_name, "api": norm_api})

    def _walk_json(obj):
        if isinstance(obj, list):
            for item in obj:
                _walk_json(item)
            return
        if isinstance(obj, str):
            _add(None, obj)
            return
        if isinstance(obj, dict):
            found_name = next((str(obj[k]).strip() for k in name_keys if isinstance(obj.get(k), str) and obj[k].strip()), None)
            found_api = next((str(obj[k]).strip() for k in api_keys if isinstance(obj.get(k), str) and obj[k].strip()), None)
            if found_api:
                _add(found_name, found_api)
                return
            for k, v in obj.items():
                if k == "_id":
                    continue
                if isinstance(v, str):
                    _add(str(k).strip(), v)
                elif isinstance(v, (dict, list)):
                    _walk_json(v)

    if text.startswith(("{", "[")):
        try:
            _walk_json(json.loads(text))
        except Exception:
            pass

    if not entries:
        for line in text.splitlines():
            ln = line.strip()
            if not ln or ln.startswith("#"):
                continue
            if "|" in ln:
                left, _, right = ln.partition("|")
                if _validate_custom_api_url(right):
                    _add(left, right)
                    continue
                if _validate_custom_api_url(left):
                    _add(right, left)
                    continue
            m = _URL_SCAN_RE.search(ln)
            if m:
                url_part = m.group(0).rstrip("),.;`'\"]}")
                rest_name = (ln[: m.start()] + " " + ln[m.end() :]).strip(" \t-|:,;`'\"()[]{}")
                _add(rest_name or None, url_part)
                continue
            _add(None, ln)

    dedup: dict[str, dict] = {}
    for item in entries:
        dedup.setdefault(item["api"].lower(), item)
    return list(dedup.values())[:12]


def _get_contact_button() -> KB:
    return get_contact_button()


async def _safe_answer(query, *args, **kwargs):
    """Ignore expired QUERY_ID_INVALID errors when replying to slow callback taps."""
    try:
        return await query.answer(*args, **kwargs)
    except QueryIdInvalid:
        return None
    except Exception as e:
        if "QUERY_ID_INVALID" in str(e).upper():
            return None
        raise


async def _check_cb_auth(query, client=None) -> bool:
    if not query.from_user:
        return False
    uid = query.from_user.id
    if await db_instance.is_user_authorized(uid):
        return True

    cfg = await db_instance.get_shortener_config()
    if cfg.get("enabled"):
        await _safe_answer(query, "🔐 Verification required / expired! Please verify again.", show_alert=True)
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

    await _safe_answer(query, "🚫 Access Denied! Contact Admin for authorization.", show_alert=True)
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

    rows = [[KB("🔗 Use Custom AppX API", callback_data="appx_custom", style="success")]]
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
def _detect_hosting_info() -> tuple[str, str]:
    """Return (platform_label, host_email) for the Admin-only Bot Stats panel."""
    override_platform = str(getattr(Config, "HOST_PLATFORM", "") or os.environ.get("HOST_PLATFORM", "")).strip()
    email = str(getattr(Config, "HOST_EMAIL", "") or os.environ.get("HOST_EMAIL", "")).strip() or "Not Set"
    if override_platform:
        return override_platform, email

    def _env(key: str) -> str:
        return os.environ.get(key, "").strip()

    def _host_label(raw_url: str) -> str:
        if not raw_url:
            return ""
        parsed = urlparse(raw_url if "://" in raw_url else f"https://{raw_url}")
        return (parsed.hostname or "").split(".", 1)[0]

    if _env("RENDER").lower() in {"1", "true", "yes"} or _env("RENDER_SERVICE_ID") or _env("RENDER_EXTERNAL_URL") or _env("RENDER_EXTERNAL_HOSTNAME"):
        detail = (
            _env("RENDER_SERVICE_NAME")
            or _host_label(_env("RENDER_EXTERNAL_URL"))
            or _host_label(_env("RENDER_EXTERNAL_HOSTNAME"))
        )
        return (f"Render ({detail})" if detail else "Render"), email

    if _env("RAILWAY_ENVIRONMENT") or _env("RAILWAY_PROJECT_ID") or _env("RAILWAY_SERVICE_NAME") or _env("RAILWAY_PUBLIC_DOMAIN"):
        detail = (
            _env("RAILWAY_SERVICE_NAME")
            or _host_label(_env("RAILWAY_PUBLIC_DOMAIN"))
            or _env("RAILWAY_ENVIRONMENT")
        )
        return (f"Railway ({detail})" if detail else "Railway"), email

    if _env("KOYEB_APP_NAME") or _env("KOYEB_PUBLIC_DOMAIN") or _env("KOYEB_SERVICE_NAME"):
        detail = _env("KOYEB_APP_NAME") or _env("KOYEB_SERVICE_NAME") or _host_label(_env("KOYEB_PUBLIC_DOMAIN"))
        return (f"Koyeb ({detail})" if detail else "Koyeb"), email

    if _env("FLY_APP_NAME") or _env("FLY_REGION"):
        detail = _env("FLY_APP_NAME") or _env("FLY_REGION")
        return (f"Fly.io ({detail})" if detail else "Fly.io"), email

    if _env("DYNO") or _env("HEROKU_APP_NAME"):
        detail = _env("HEROKU_APP_NAME") or _env("DYNO")
        return (f"Heroku ({detail})" if detail else "Heroku"), email

    if _env("REPL_ID") or _env("REPL_SLUG"):
        detail = _env("REPL_SLUG")
        return (f"Replit ({detail})" if detail else "Replit"), email

    if _env("CODESPACES").lower() in {"1", "true"} or _env("CODESPACE_NAME"):
        detail = _env("CODESPACE_NAME")
        return (f"Codespaces ({detail})" if detail else "Codespaces"), email

    return "VPS / Local", email


@Client.on_callback_query(filters.regex(r"^(home|help|stats|legal|close)$"), group=-1)
async def cb_main_menu(client, query):
    data = query.data
    if data == "close":
        await _safe_answer(query)
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    if not await _check_cb_auth(query, client):
        return

    if data == "stats" and not db_instance.is_admin(query.from_user.id):
        await _safe_answer(query, "🚫 Bot Stats sirf Admin ke liye hai!", show_alert=True)
        return

    await _safe_answer(query)

    if data == "home":
        is_adm = db_instance.is_admin(query.from_user.id)
        await send_start_screen(client, query.message.chat.id, is_admin=is_adm, replace_msg=query.message)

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
        hosted_on, host_email = _detect_hosting_info()

        stats_text = (
            f"<blockquote><b>📊 BOT STATISTICS</b>\n"
            f"<i>LEO MEDIA DOWNLOADER</i></blockquote>\n\n"
            f"<blockquote>📚 <b>Saved Batches:</b> <code>{total_batches}</code>\n"
            f"⚡ <b>Active Streams:</b> <code>{running_count}</code>\n"
            f"📦 <b>Files Uploaded:</b> <code>{total_uploaded}</code>\n"
            f"👥 <b>Authorized Users:</b> <code>{total_users}</code></blockquote>\n\n"
            f"<blockquote>☁️ <b>Hosted On:</b> <code>{html.escape(hosted_on)}</code>\n"
            f"📧 <b>Host Email:</b> <code>{html.escape(host_email)}</code></blockquote>"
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
        parts = data.split(":")
        if len(parts) != 3 or not parts[2].isdigit():
            await query.answer("❌ Invalid selection.", show_alert=True)
            return
        _, letter, page_str = parts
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
        parts = data.split(":", 1)
        if len(parts) != 2 or not parts[1].strip().isdigit():
            await query.answer("❌ Invalid app selection.", show_alert=True)
            return
        idx = int(parts[1].strip())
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

        status_msg = await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>📱 SELECTED PLATFORM</b>\n"
            f"🏷 <b>App:</b> {html.escape(app_name)}\n"
            f"🔗 <b>API:</b> <code>{html.escape(api_url)}</code></blockquote>\n\n"
            f"⏳ <i>Checking saved session...</i>",
        )
        asyncio.create_task(
            add_batch(client, status_msg or query.message, api_url, app_name, owner_user_id=query.from_user.id)
        )


@Client.on_callback_query(filters.regex(r"^appx_custom"), group=-1)
async def cb_custom_appx_api(client, query):
    """Allow users to login directly with their own AppX API URL or uploaded .txt/.json file."""
    if not await _check_cb_auth(query, client):
        return

    data = str(query.data or "")
    chat_id = query.message.chat.id

    if data.startswith("appx_custom_cancel"):
        cancel_waiters(chat_id)
        await query.answer("Cancelled")
        _CUSTOM_API_CHOICES.pop(chat_id, None)
        if data.endswith(":az"):
            apps = await _load_apps()
            if apps:
                await edit_ui_message(
                    client,
                    query.message,
                    f"<blockquote><b>📚 SELECT COACHING PLATFORM (A–Z)</b></blockquote>\n\n"
                    f"📦 <b>Available Apps:</b> <code>{len(apps)}</code>\n"
                    f"👇 <i>Pick the starting letter of your app, or use a custom AppX API:</i>",
                    reply_markup=_build_alphabet_keyboard(apps),
                )
                return
        is_adm = db_instance.is_admin(query.from_user.id)
        await send_start_screen(client, chat_id, is_admin=is_adm, replace_msg=query.message)
        return

    if data.startswith("appx_custom_pick:"):
        idx_str = data.split(":", 1)[1].strip()
        choices = _CUSTOM_API_CHOICES.get(chat_id) or []
        if not idx_str.isdigit() or int(idx_str) >= len(choices):
            await query.answer("❌ Selection expired! Try again.", show_alert=True)
            return
        chosen = choices[int(idx_str)]
        _CUSTOM_API_CHOICES.pop(chat_id, None)
        await query.answer(f"📱 {chosen['name']}")
        status_msg = await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>📱 CUSTOM APPX PLATFORM</b>\n"
            f"🏷 <b>App:</b> {html.escape(chosen['name'])}\n"
            f"🔗 <b>API:</b> <code>{html.escape(chosen['api'])}</code></blockquote>\n\n"
            f"⏳ <i>Checking saved session...</i>",
        )
        asyncio.create_task(
            add_batch(client, status_msg or query.message, chosen["api"], chosen["name"], owner_user_id=query.from_user.id)
        )
        return

    # Entry point: appx_custom
    await query.answer()
    _CUSTOM_API_CHOICES.pop(chat_id, None)
    prompt_kb = KM(
        [
            [KB("📚 Browse A–Z List", callback_data="appx_custom_cancel:az", style="primary")],
            [KB("❌ Cancel", callback_data="appx_custom_cancel", style="danger")],
        ]
    )
    prompt_msg = await edit_ui_message(
        client,
        query.message,
        "<blockquote><b>🔗 DIRECT APPX API LOGIN</b></blockquote>\n\n"
        "Send your <b>AppX / ClassX API URL</b> or upload a <b><code>.txt</code> / <code>.json</code></b> file:\n"
        "<blockquote>• <code>https://yourappapi.classx.co.in</code>\n"
        "• <code>My Coaching | https://yourappapi.classx.co.in</code>\n"
        "• Upload <code>api.txt</code> or <code>appxapi.json</code> <i>(max 512 KB)</i></blockquote>\n\n"
        "⏳ <i>Waiting for input (3m timeout) • Send <code>/cancel</code> to abort</i>",
        reply_markup=prompt_kb,
        disable_web_page_preview=True,
    )

    try:
        inp = await client.listen(chat_id=chat_id, timeout=180)
    except ListenerCancelled:
        return
    except asyncio.TimeoutError:
        await edit_ui_message(
            client,
            prompt_msg,
            "<blockquote><b>⏰ INPUT TIMED OUT</b></blockquote>\n"
            "<i>Tap <b>Try Again</b> or browse the A–Z list.</i>",
            reply_markup=KM(
                [
                    [KB("🔄 Try Again", callback_data="appx_custom", style="success")],
                    [KB("📚 Browse A–Z List", callback_data="appxlist", style="primary")],
                    [KB("🏠 Home", callback_data="home", style="danger")],
                ]
            ),
        )
        return

    raw_text = ""
    dl_path = None
    too_large = False
    bad_ext = False
    try:
        doc = getattr(inp, "document", None)
        if doc:
            fname = str(getattr(doc, "file_name", "") or "").lower()
            fsize = int(getattr(doc, "file_size", 0) or 0)
            if fsize > _MAX_API_FILE_BYTES:
                too_large = True
            elif fname and not fname.endswith((".txt", ".json")):
                bad_ext = True
            else:
                dl_path = await inp.download()
                with open(dl_path, "r", encoding="utf-8", errors="ignore") as f:
                    raw_text = f.read(_MAX_API_FILE_BYTES)
        else:
            raw_text = str(getattr(inp, "text", None) or getattr(inp, "caption", None) or "").strip()
    finally:
        try:
            if dl_path and os.path.exists(dl_path):
                os.remove(dl_path)
        except Exception:
            pass
        try:
            await inp.delete()
        except Exception:
            pass

    if raw_text.lower() in {"/cancel", "cancel"}:
        apps = await _load_apps()
        await edit_ui_message(
            client,
            prompt_msg,
            f"<blockquote><b>📚 SELECT COACHING PLATFORM (A–Z)</b></blockquote>\n\n"
            f"📦 <b>Available Apps:</b> <code>{len(apps)}</code>\n"
            f"👇 <i>Pick the starting letter of your app:</i>",
            reply_markup=_build_alphabet_keyboard(apps),
        )
        return

    retry_kb = KM(
        [
            [KB("🔄 Try Again", callback_data="appx_custom", style="success")],
            [KB("📚 Browse A–Z List", callback_data="appxlist", style="primary")],
            [KB("🏠 Home", callback_data="home", style="danger")],
        ]
    )
    if too_large:
        await edit_ui_message(
            client,
            prompt_msg,
            "<blockquote><b>❌ FILE TOO LARGE</b></blockquote>\n<i>Please upload a <code>.txt</code> or <code>.json</code> file under 512 KB.</i>",
            reply_markup=retry_kb,
        )
        return
    if bad_ext:
        await edit_ui_message(
            client,
            prompt_msg,
            "<blockquote><b>❌ UNSUPPORTED FILE TYPE</b></blockquote>\n<i>Only <code>.txt</code> and <code>.json</code> files are supported, or paste the API URL directly.</i>",
            reply_markup=retry_kb,
        )
        return

    entries = _parse_custom_appx_entries(raw_text)
    if entries:
        known_apps = await _load_apps()
        dedup_resolved: dict[str, dict] = {}
        for item in entries:
            resolved = _resolve_custom_api_with_apps(item, known_apps)
            dedup_resolved.setdefault(resolved["api"].lower(), resolved)
        entries = list(dedup_resolved.values())[:12]
    if not entries:
        await edit_ui_message(
            client,
            prompt_msg,
            "<blockquote><b>❌ INVALID APPX API URL</b></blockquote>\n\n"
            "Could not find a valid public <code>http(s)://</code> AppX API URL.\n"
            "<i>Example: <code>https://yourappapi.classx.co.in</code></i>",
            reply_markup=retry_kb,
            disable_web_page_preview=True,
        )
        return

    if len(entries) == 1:
        chosen = entries[0]
        status_msg = await edit_ui_message(
            client,
            prompt_msg,
            f"<blockquote><b>📱 CUSTOM APPX PLATFORM</b>\n"
            f"🏷 <b>App:</b> {html.escape(chosen['name'])}\n"
            f"🔗 <b>API:</b> <code>{html.escape(chosen['api'])}</code></blockquote>\n\n"
            f"⏳ <i>Checking saved session...</i>",
        )
        asyncio.create_task(
            add_batch(client, status_msg or prompt_msg, chosen["api"], chosen["name"], owner_user_id=query.from_user.id)
        )
        return

    _CUSTOM_API_CHOICES[chat_id] = entries
    rows = [
        [KB(f"📱 {e['name'][:36]}", callback_data=f"appx_custom_pick:{i}", style="primary")]
        for i, e in enumerate(entries[:12])
    ]
    rows.append([KB("🔄 Upload Another", callback_data="appx_custom", style="success")])
    rows.append([KB("📚 Browse A–Z List", callback_data="appxlist"), KB("🏠 Home", callback_data="home", style="danger")])
    await edit_ui_message(
        client,
        prompt_msg,
        f"<blockquote><b>📋 MULTIPLE APPX APIs FOUND ({len(entries)})</b></blockquote>\n\n"
        f"<i>Tap any app below to open login:</i>",
        reply_markup=KM(rows),
    )


# ==========================================
# 3. SAVED BATCHES ROUTERS -> modules/saved_batches.py
# ==========================================
@Client.on_callback_query(
    filters.regex(r"^(show_batch_list(:[0-9]+)?|manage_batch:|batch_action:|confirm_del:|deleted_batches:|restore_batch:)"),
    group=-1,
)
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


@Client.on_callback_query(filters.regex(r"^subj_grp:"), group=-1)
async def cb_subject_groups(client, query):
    if not await _check_cb_auth(query, client):
        return
    await handle_subject_groups_callback(client, query)


@Client.on_callback_query(filters.regex(r"^cap_style:"), group=-1)
async def cb_caption_style(client, query):
    if not await _check_cb_auth(query, client):
        return
    await handle_set_caption_style(client, query)


@Client.on_callback_query(filters.regex(r"^shortener_cb:"), group=-1)
async def cb_shortener_admin(client, query):
    await handle_shortener_callback(client, query)


@Client.on_callback_query(filters.regex(r"^login_cancel$"), group=-1)
async def cb_login_cancel(client, query):
    """Cancel an active login/setup prompt WITHOUT stopping any running batch download."""
    chat_id = query.message.chat.id if (query.message and getattr(query.message, "chat", None)) else None
    if chat_id is None:
        await query.answer("Cancelled")
        return
    if has_active_waiters(chat_id):
        cancel_waiters(chat_id)
        try:
            await query.answer("❌ Login cancelled")
        except Exception:
            pass
    else:
        try:
            await query.answer("No active login prompt")
        except Exception:
            pass
    await edit_ui_message(
        client,
        query.message,
        "<blockquote><b>❌ SETUP CANCELLED</b></blockquote>\n<i>Send /start anytime to begin again.</i>",
    )


@Client.on_callback_query(filters.regex(r"^ui_cb:"), group=-1)
async def cb_ui_editor_admin(client, query):
    await handle_ui_callback(client, query)