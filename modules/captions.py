"""
modules/captions.py - Telegram Captions, Progress Cards, Banners & Resolution Keyboard
All visual text formatting for Video/PDF/Quiz captions, daily Auto-Upload banners,
live progress cards, and progress bars lives here.
"""
import asyncio
import html
import os
import re
import time
from datetime import datetime

import pytz
from config import Config
from constant import msg
from constant.buttom import KB, KM, get_ui_btn
from logger import LOGGER
from modules.thumbnails import _download_image_as_jpeg

DEV_BRAND = "LEO UPLOADER"
PROGRESS_BTN_TEXT = "📢 Join Channel"
PROGRESS_BTN_URL = ""
PROGRESS_BTN_STYLE: str | None = "primary"
IST = pytz.timezone("Asia/Kolkata")
USER_HANDLE_CACHE: dict[str, tuple[str, str]] = {}


def _make_overall_bar(pct: float, length: int = 12) -> str:
    pct = max(0.0, min(100.0, float(pct)))
    filled = int(round((pct / 100.0) * length))
    return "▰" * filled + "▱" * (length - filled)


def _make_file_bar(pct: float, length: int = 12) -> str:
    pct = max(0.0, min(100.0, float(pct)))
    filled = int(round((pct / 100.0) * length))
    return "█" * filled + "░" * (length - filled)


def _format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}h {m:02d}m {s:02d}s"
    return f"{m:02d}m {s:02d}s"


def get_resolution_selector_keyboard(course_id, prefix: str = "set_res", include_back: bool = True) -> KM:
    cid = str(course_id)
    rows = [
        [
            KB("🎬 Best (Auto)", callback_data=f"{prefix}:best:{cid}", style="success"),
            KB("📺 1080p", callback_data=f"{prefix}:1080:{cid}", style="primary"),
        ],
        [
            KB("📺 720p", callback_data=f"{prefix}:720:{cid}", style="primary"),
            KB("📱 480p", callback_data=f"{prefix}:480:{cid}"),
        ],
        [
            KB("📱 360p", callback_data=f"{prefix}:360:{cid}"),
            KB("📱 240p", callback_data=f"{prefix}:240:{cid}"),
        ],
    ]
    if include_back:
        b_txt, b_st = get_ui_btn("back", "🔙 Back", "primary")
        rows.append([KB(b_txt, callback_data=f"manage_batch:{cid}", style=b_st)])
    return KM(rows)


def get_caption_style_selector_keyboard(course_id, current_style: str = "1", include_back: bool = True) -> KM:
    """Build inline keyboard for picking among configured CAPTION_STYLES."""
    cid = str(course_id)
    cur = str(current_style or "1").strip()
    styles = getattr(msg, "CAPTION_STYLES", {}) or {}
    if cur not in styles:
        cur = "1"
    icons = {"1": "✨", "2": "📜", "3": "🏛", "4": "🪪"}
    rows = []
    pair = []
    for skey, sdata in styles.items():
        sname = str((sdata or {}).get("name") or f"Style {skey}")
        is_active = skey == cur
        mark = "✅ " if is_active else f"{icons.get(skey, '🎨')} "
        pair.append(
            KB(
                f"{mark}{sname}",
                callback_data=f"cap_style:{skey}:{cid}",
                style="success" if is_active else None,
            )
        )
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    if include_back:
        b_txt, b_st = get_ui_btn("back", "🔙 Back", "primary")
        rows.append([KB(b_txt, callback_data=f"manage_batch:{cid}", style=b_st)])
    return KM(rows)


def _format_caption_date(raw_ts, converted_ts: str = "") -> str:
    """Format lecture/file timestamp cleanly as YYYY-MM-DD (or N/A)."""
    from datetime import datetime as _dt, timezone as _tz

    val = str(raw_ts or "").strip()
    if val.isdigit():
        try:
            num = int(val)
            dt = _dt.fromtimestamp(num / 1000 if num > 10**12 else num, tz=_tz.utc)
            return dt.strftime("%Y-%m-%d")
        except Exception:
            pass

    for candidate in (val, str(converted_ts or "").strip()):
        if not candidate or candidate.upper() == "N/A":
            continue
        date_part = candidate.split(" ", 1)[0]
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
            try:
                return _dt.strptime(date_part, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return "N/A"


async def _resolve_user_handle(bot, user_id) -> tuple[str, str]:
    """Resolve (display_handle, profile_url) for embedding inside LEO UPLOADER link."""
    uid_str = str(user_id or "").strip()
    if uid_str and uid_str in USER_HANDLE_CACHE:
        cached = USER_HANDLE_CACHE[uid_str]
        if isinstance(cached, tuple):
            return cached

    handle = ""
    profile_url = ""
    if uid_str and uid_str.lstrip("-").isdigit():
        try:
            user = await bot.get_users(int(uid_str))
            uname = getattr(user, "username", None)
            fname = getattr(user, "first_name", None)
            if uname:
                clean_u = uname.lstrip("@")
                handle = f"@{clean_u}"
                profile_url = f"https://t.me/{clean_u}"
            elif fname:
                handle = str(fname)
                profile_url = f"tg://user?id={int(uid_str)}"
        except Exception:
            pass

    if not profile_url:
        userlink = str(getattr(Config, "USERLINK", "") or "").strip()
        if userlink:
            profile_url = userlink
            slug = userlink.rstrip("/").rsplit("/", 1)[-1].lstrip("@")
            if slug and "t.me" not in slug.lower() and not handle:
                handle = f"@{slug}"

    if not profile_url and uid_str and uid_str.lstrip("-").isdigit():
        profile_url = f"tg://user?id={int(uid_str)}"

    result = (handle, profile_url)
    if uid_str and (handle or profile_url):
        USER_HANDLE_CACHE[uid_str] = result
    return result


def _build_folder_path(subject_name: str, topic_name: str, chapter_name: str = "", forum_title: str = "") -> str:
    """Build full readable app folder hierarchy (e.g. 'Arithmetic ▸ Percentage ▸ Class PDF')."""
    segments: list[str] = []

    def _add_seg(val: str):
        s = " ".join(str(val or "").split()).strip()
        if not s or s.lower() in ("general", "none", "null", "n/a", "untitled"):
            return
        if not segments or segments[-1].casefold() != s.casefold():
            segments.append(s)

    _add_seg(subject_name)
    raw_trail = str(topic_name or "").strip()
    trail_parts = [p.strip() for p in raw_trail.split("▸") if p.strip()]
    if trail_parts:
        for part in trail_parts:
            _add_seg(part)
    else:
        _add_seg(chapter_name or forum_title)

    if not segments:
        return "General"
    return " ▸ ".join(segments)


def _build_item_title_key(name: str, file_type: str = "video") -> str:
    """Normalize (file_type, item_title) for per-topic duplicate & ID-reorder matching."""
    clean_title = " ".join(str(name or "").split()).strip()
    for ext_suffix in (".pdf", ".mp4", ".mkv", ".html"):
        if clean_title.lower().endswith(ext_suffix):
            clean_title = clean_title[: -len(ext_suffix)].rstrip()
            break
    if not clean_title:
        return ""
    ftype = str(file_type or "video").strip().lower()
    return f"{ftype}:{clean_title.casefold()}"


def _normalize_credit_url(raw_url: str) -> str:
    """Normalize a user-supplied link or @username into a clickable http(s)/tg URL."""
    u = str(raw_url or "").strip().strip("()[]<>\"'").rstrip("),.;")
    if not u:
        return ""
    low = u.lower()
    if low.startswith(("http://", "https://", "tg://")):
        return u
    if low.startswith(("t.me/", "telegram.me/")):
        return f"https://{u}"
    if u.startswith("@") and len(u) > 1 and " " not in u:
        return f"https://t.me/{u[1:]}"
    return ""


def extract_credit_from_message(message_obj) -> str:
    """Extract custom credit text + embedded Telegram link from a user message."""
    if not message_obj:
        return "no"

    text_obj = getattr(message_obj, "text", None) or getattr(message_obj, "caption", None)
    raw_plain = str(text_obj or "").strip()
    raw_html = str(getattr(text_obj, "html", "") or "").strip()
    if "<a href=" in raw_html.lower():
        return raw_html

    entities = getattr(message_obj, "entities", None) or getattr(message_obj, "caption_entities", None) or []
    for ent in entities:
        ent_type = str(getattr(ent, "type", "") or "").lower()
        ent_url = str(getattr(ent, "url", "") or "").strip()
        if ent_url and ("text_link" in ent_type or ent_type.endswith("text_link")):
            off = int(getattr(ent, "offset", 0) or 0)
            ln = int(getattr(ent, "length", 0) or 0)
            label = raw_plain[off : off + ln].strip() if ln > 0 else raw_plain
            label = label or raw_plain
            if label:
                return f'<a href="{html.escape(ent_url, quote=True)}">{html.escape(label)}</a>'

    return raw_plain or "no"


def format_credit_display(credit: str, fallback_label: str = "Your Telegram Name") -> str:
    """Render user-friendly HTML preview of the configured credit & optional link."""
    c_name, c_url = _parse_credit_and_link(credit or "")
    if c_name and c_url:
        return f'<a href="{html.escape(c_url, quote=True)}">{html.escape(c_name)}</a>'
    if c_name:
        return html.escape(c_name)
    return html.escape(fallback_label)


def _parse_credit_and_link(credit: str) -> tuple[str, str]:
    """Parse custom credit text into (display_name, optional_url). Returns ('', '') if unset."""
    raw = str(credit or "").strip()
    if not raw or raw.lower() in ("no", "none", "null"):
        return "", ""

    # 1. HTML anchor: <a href="url">name</a>
    m_html = re.search(r'<a\s+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', raw, re.I | re.S)
    if m_html:
        url = _normalize_credit_url(html.unescape(m_html.group(1)))
        name = " ".join(html.unescape(re.sub(r"<[^>]+>", "", m_html.group(2))).split()).strip()
        if name or url:
            return name or url, url

    # 2. Markdown link: [name](url)
    m_md = re.search(r"\[([^\]]+)\]\(([^)]+)\)", raw)
    if m_md:
        name = " ".join(m_md.group(1).split()).strip()
        url = _normalize_credit_url(m_md.group(2))
        if name or url:
            return name or url, url

    # 3. Pipe separated: "Name | https://..." or "Name | @username" (also reversed)
    if "|" in raw:
        left, _, right = raw.partition("|")
        left_s, right_s = left.strip(), right.strip()
        right_url = _normalize_credit_url(right_s)
        left_url = _normalize_credit_url(left_s)
        if right_url:
            name = left_s or (f"@{right_s.lstrip('@')}" if right_s.startswith("@") else right_url.rstrip("/").rsplit("/", 1)[-1])
            return name, right_url
        if left_url and right_s:
            return right_s, left_url
        if left_s:
            return left_s, left_url

    # 4. Inline or standalone URL: "Name https://..." or "https://t.me/..."
    m_url = re.search(r"(https?://\S+|tg://\S+|(?:t\.me|telegram\.me)/\S+)", raw, re.I)
    if m_url:
        url = _normalize_credit_url(m_url.group(1))
        name = (raw[: m_url.start()] + " " + raw[m_url.end() :]).strip(" \t\r\n-|:()[]")
        if not name:
            slug = url.rstrip("/").rsplit("/", 1)[-1]
            name = f"@{slug}" if "t.me/" in url.lower() and slug else (slug or url)
        return name, url

    # 5. Standalone @username
    if raw.startswith("@") and len(raw) > 1 and " " not in raw:
        return raw, _normalize_credit_url(raw)

    # 6. Plain name without link
    return raw, ""


def _format_item_captions(
    style_key: str,
    name: str,
    course_name: str,
    subjectname: str,
    topicname: str,
    ts_str: str,
    credit: str,
    file_seq_id: int = 1,
    question_count: int = 0,
    raw_ts: str = "",
    user_handle: str | tuple[str, str] = "",
    folder_path: str = "",
) -> tuple[str, str, str]:
    """Build the single fixed default caption format for Video, PDF, and Quiz HTML."""
    file_id_str = f"{max(1, int(file_seq_id or 1)):03d}"
    clean_title = " ".join(str(name or "Untitled").split()).strip()
    for ext_suffix in (".pdf", ".mp4", ".mkv", ".html"):
        if clean_title.lower().endswith(ext_suffix):
            clean_title = clean_title[: -len(ext_suffix)].rstrip()
            break

    clean_topic = " ".join(str(topicname or "General").split()).strip()
    clean_sub = " ".join(str(subjectname or "General").split()).strip()
    clean_folder = " ".join(str(folder_path or clean_topic or clean_sub or "General").split()).strip()
    clean_batch = " ".join(str(course_name or "Batch").split()).strip()
    clean_date = _format_caption_date(raw_ts, ts_str)

    if isinstance(user_handle, tuple):
        handle_text, profile_url = user_handle
    else:
        handle_text, profile_url = str(user_handle or ""), ""
        if not profile_url:
            profile_url = str(getattr(Config, "USERLINK", "") or "").strip()

    custom_name, custom_url = _parse_credit_and_link(credit)
    if custom_name:
        safe_uploader = html.escape(custom_name[:60])
        if custom_url:
            safe_custom_url = html.escape(custom_url, quote=True)
            uploader_link = f'<a href="{safe_custom_url}">{safe_uploader}</a>'
        else:
            uploader_link = safe_uploader
        downloaded_by_html = uploader_link
    elif handle_text:
        safe_uploader = html.escape(str(handle_text)[:60])
        if profile_url:
            safe_url = html.escape(profile_url, quote=True)
            uploader_link = f'<a href="{safe_url}">{safe_uploader}</a>'
        else:
            uploader_link = safe_uploader
        downloaded_by_html = uploader_link
    else:
        safe_brand = html.escape(DEV_BRAND)
        safe_uploader = safe_brand
        if profile_url:
            safe_url = html.escape(profile_url, quote=True)
            uploader_link = f'<a href="{safe_url}">{safe_brand}</a>'
            brand_link = f'<a href="{safe_url}">{safe_brand}</a>'
        else:
            uploader_link = safe_brand
            brand_link = safe_brand
        downloaded_by_html = brand_link

    fmt_ctx = {
        "file_id": html.escape(file_id_str),
        "title": html.escape(clean_title[:160]),
        "topic": html.escape(clean_topic[:100]),
        "folder": html.escape(clean_folder[:160]),
        "subject": html.escape(clean_sub[:100]),
        "batch": html.escape(clean_batch[:100]),
        "date": html.escape(clean_date[:40]),
        "uploader": safe_uploader,
        "uploader_link": uploader_link,
        "downloaded_by": downloaded_by_html,
        "quiz_details": f"Interactive HTML Quiz ({int(question_count or 0)} Questions)",
    }

    class _SafeFmtDict(dict):
        def __missing__(self, key):
            return ""

    styles = getattr(msg, "CAPTION_STYLES", {}) or {}
    skey = str(style_key or "1").strip()
    style_entry = styles.get(skey) or styles.get("1") or {}
    if skey == "1" or not style_entry:
        v_tpl = msg.FIXED_VIDEO_CAPTION
        p_tpl = msg.FIXED_PDF_CAPTION
        q_tpl = msg.FIXED_QUIZ_CAPTION
    else:
        v_tpl = style_entry.get("video") or msg.FIXED_VIDEO_CAPTION
        p_tpl = style_entry.get("pdf") or msg.FIXED_PDF_CAPTION
        q_tpl = style_entry.get("quiz") or msg.FIXED_QUIZ_CAPTION

    def _render_bounded(tpl: str, ctx: dict) -> str:
        rendered = tpl.format_map(_SafeFmtDict(ctx))
        if len(re.sub(r"<[^>]+>", "", rendered)) <= 980 and len(rendered) <= 1020:
            return rendered
        # Progressively shrink variable fields so neither HTML nor plain text exceeds Telegram limits
        limits = (
            (70, 90, 60, 55, 55),
            (45, 60, 45, 40, 40),
            (30, 40, 30, 28, 28),
            (18, 25, 20, 18, 18),
        )
        for flim, tlim, blim, tplim, slim in limits:
            trimmed = dict(ctx)
            trimmed["folder"] = html.escape(clean_folder[:flim])
            trimmed["title"] = html.escape(clean_title[:tlim])
            trimmed["batch"] = html.escape(clean_batch[:blim])
            trimmed["topic"] = html.escape(clean_topic[:tplim])
            trimmed["subject"] = html.escape(clean_sub[:slim])
            rendered = tpl.format_map(_SafeFmtDict(trimmed))
            if len(re.sub(r"<[^>]+>", "", rendered)) <= 980 and len(rendered) <= 1020:
                return rendered
        return rendered

    v_cap = _render_bounded(v_tpl, fmt_ctx)
    p_cap = _render_bounded(p_tpl, fmt_ctx)
    q_cap = _render_bounded(q_tpl, fmt_ctx)
    return v_cap, p_cap, q_cap


def _format_scheduled_update_banner() -> str:
    """Build the clean IST date banner posted before newly uploaded scheduled classes."""
    now_ist = datetime.now(IST)
    return (
        "<blockquote><b>📥 TODAY'S CLASSES UPDATED</b>\n"
        f"📅 <i>{now_ist.strftime('%A, %d %B %Y • %I:%M %p')}</i></blockquote>"
    )


def _format_no_classes_today_banner() -> str:
    """Build the daily 'No Classes Today!' General-topic banner matching Telegram quote card layout."""
    now_ist = datetime.now(IST)
    date_str = f"{now_ist.strftime('%A')}, {now_ist.day} {now_ist.strftime('%B %Y • %I:%M %p')}"
    return (
        "<blockquote><b>📢 NO CLASSES TODAY</b></blockquote>\n\n"
        "Take this time to relax or revise earlier topics. 🌱✨\n\n"
        f"<blockquote>📅 <i>{date_str}</i></blockquote>"
    )


def _build_topic_link_lines(topic_links: list[dict]) -> list[str]:
    """Build numbered clickable Telegram HTML lines pointing to each topic/section's first message."""
    lines = []
    for idx, entry in enumerate(topic_links or [], 1):
        tname = html.escape(str(entry.get("topic_name") or "General").strip() or "General")
        turl = str(entry.get("url") or "").strip()
        if turl:
            lines.append(f'{idx}. 📂 <a href="{html.escape(turl, quote=True)}">{tname}</a>')
        else:
            lines.append(f"{idx}. 📂 <b>{tname}</b>")
    return lines


def _format_batch_topics_index_messages(
    course_name: str,
    course_id,
    topic_links: list[dict],
    heading: str = "📂 Batch Topics Index",
) -> list[str]:
    """Format chunked Telegram HTML messages listing all batch topics and links to their first message."""
    link_lines = _build_topic_link_lines(topic_links)
    if not link_lines:
        return []

    safe_course = html.escape(str(course_name or "Batch"))
    safe_cid = html.escape(str(course_id or ""))
    header = (
        f"<blockquote><b>{html.escape(heading)} ({len(link_lines)})</b>\n"
        f"📚 {safe_course} (<code>{safe_cid}</code>)</blockquote>\n\n"
    )
    cont_header = (
        f"<blockquote><b>{html.escape(heading)} (Cont.)</b>\n"
        f"📚 {safe_course} (<code>{safe_cid}</code>)</blockquote>\n\n"
    )

    chunks: list[str] = []
    current = header
    for line in link_lines:
        candidate = f"{current}{line}\n"
        if len(candidate) > 3800 and current not in (header, cont_header):
            chunks.append(current.rstrip())
            current = f"{cont_header}{line}\n"
        else:
            current = candidate
    if current.strip():
        chunks.append(current.rstrip())
    return chunks


def _format_scheduled_classes_summary_banner(
    added_items: list[dict],
    failed_count: int = 0,
    topic_links: list[dict] | None = None,
) -> str:
    """Build the General-topic summary listing newly uploaded files and batch topic first-message links."""
    now_ist = datetime.now(IST)
    date_str = f"{now_ist.strftime('%A')}, {now_ist.day} {now_ist.strftime('%B %Y • %I:%M %p')}"
    lines = []
    for it in added_items[:35]:
        ftype = str(it.get("type") or "video").lower()
        icon = "📄" if ftype == "pdf" else ("📝" if ftype == "quiz_html" else "🎥")
        fname = html.escape(str(it.get("name") or "Untitled"))
        ftopic = html.escape(str(it.get("topic") or "").strip())
        if ftopic and ftopic.lower() != "general":
            lines.append(f"• {icon} <b>{fname}</b> <i>({ftopic})</i>")
        else:
            lines.append(f"• {icon} <b>{fname}</b>")
    if len(added_items) > 35:
        lines.append(f"<i>...and {len(added_items) - 35} more file(s)</i>")
    if failed_count > 0:
        lines.append(f"\n⚠️ <b>Skipped:</b> <code>{failed_count}</code>")
    body = "\n".join(lines)

    topic_block = ""
    if topic_links:
        t_lines = _build_topic_link_lines(topic_links)
        if t_lines:
            candidate_block = (
                "\n\n<blockquote expandable>"
                f"📂 <b>Batch Topics ({len(t_lines)})</b>\n"
                + "\n".join(t_lines)
                + "</blockquote>"
            )
            if len(body) + len(candidate_block) + len(date_str) + 120 <= 3900:
                topic_block = candidate_block

    return (
        f"<blockquote><b>📢 TODAY'S NEW UPDATES ({len(added_items)})</b></blockquote>\n\n"
        f"{body}{topic_block}\n\n"
        f"<blockquote>📅 <i>{date_str}</i></blockquote>"
    )


def get_progress_card_markup() -> KM | None:
    """Return optional admin-configured URL button markup for live progress cards."""
    url = _normalize_credit_url(PROGRESS_BTN_URL)
    label = " ".join(str(PROGRESS_BTN_TEXT or "").split()).strip()[:48]
    if not (url and label):
        return None
    style = PROGRESS_BTN_STYLE if PROGRESS_BTN_STYLE in {"primary", "success", "danger"} else None
    return KM([[KB(label, url=url, style=style)]])


async def send_progress_card(
    bot,
    chat_id,
    text: str,
    photo: str | None = None,
    thread_id: int | None = None,
    media_state: dict | None = None,
    cache_dir: str | None = None,
    reply_markup=None,
):
    """Send a progress/summary card with batch thumbnail photo when available, else plain text."""
    cid = int(chat_id)
    send_kwargs = {}
    if thread_id and int(thread_id) > 1:
        send_kwargs["message_thread_id"] = int(thread_id)
    markup = reply_markup if reply_markup is not None else get_progress_card_markup()
    if markup is not None:
        send_kwargs["reply_markup"] = markup

    clean_photo = str(photo or "").strip()
    if clean_photo.lower() in {"", "no", "none", "null", "off", "__off__", "without", "auto", "__auto__", "autogen"}:
        clean_photo = ""
    elif clean_photo.lower().startswith("tgfile:"):
        clean_photo = clean_photo[7:].strip()

    cached_fid = (media_state or {}).get("photo_file_id")
    candidate = cached_fid or clean_photo

    if candidate:
        try:
            sent = await bot.send_photo(
                chat_id=cid,
                photo=candidate,
                caption=text,
                **send_kwargs,
            )
            if media_state is not None and getattr(sent, "photo", None):
                media_state["photo_file_id"] = sent.photo.file_id
            return sent
        except Exception as pe:
            if not cached_fid and clean_photo.lower().startswith(("http://", "https://")):
                tmp_dir = cache_dir or "downloads"
                os.makedirs(tmp_dir, exist_ok=True)
                local_img = os.path.join(tmp_dir, f"report_thumb_{int(time.time() * 1000)}.jpg")
                try:
                    if await _download_image_as_jpeg(clean_photo, local_img):
                        sent = await bot.send_photo(
                            chat_id=cid,
                            photo=local_img,
                            caption=text,
                            **send_kwargs,
                        )
                        if media_state is not None and getattr(sent, "photo", None):
                            media_state["photo_file_id"] = sent.photo.file_id
                        return sent
                except Exception as lpe:
                    LOGGER.warning(f"Local progress thumbnail upload failed: {lpe}")
                finally:
                    try:
                        if os.path.exists(local_img):
                            os.remove(local_img)
                    except Exception:
                        pass
            LOGGER.warning(f"Progress card send_photo failed, falling back to text: {pe}")

    return await bot.send_message(chat_id=cid, text=text, **send_kwargs)


async def edit_progress_card(msg_obj, text: str, timeout: float = 10.0, reply_markup=None):
    """Update either a photo-based progress card (edit_caption) or a text message (edit_text).

    Capped at 10s by default so a stalled Telegram edit never blocks the running upload.
    """
    if not msg_obj:
        return
    markup = reply_markup if reply_markup is not None else get_progress_card_markup()
    edit_kwargs = {"reply_markup": markup} if markup is not None else {}
    if getattr(msg_obj, "photo", None):
        await asyncio.wait_for(msg_obj.edit_caption(text, **edit_kwargs), timeout=timeout)
    else:
        await asyncio.wait_for(msg_obj.edit_text(text, **edit_kwargs), timeout=timeout)
