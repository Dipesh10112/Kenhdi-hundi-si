"""
modules/forum_topics.py - Telegram Forum Topic Routing, Headers, Thumbnails & Log Group Copy
Handles forum capability detection, smart topic naming, thread creation/caching,
topic header & thumbnail pinning, Log Group batch topic mirroring, and failed alerts.
"""
import asyncio
import html
import os
import time

from pyrogram.errors import FloodWait

from config import Config
from logger import LOGGER
from master.database import db_instance
from modules.appx_master import GENERIC_CONTAINER_NAMES
from modules.captions import _format_scheduled_update_banner
from modules.manager import create_topic
from modules.thumbnails import _download_image_as_jpeg

TOPIC_LOCKS: dict[str, asyncio.Lock] = {}
TOPIC_MEM_CACHE: dict[str, int] = {}
TOPIC_THUMB_LOCKS: dict[str, asyncio.Lock] = {}
TOPIC_THUMB_POSTED: set[str] = set()
TOPIC_HEADER_LOCKS: dict[str, asyncio.Lock] = {}
TOPIC_HEADER_POSTED: set[str] = set()
CHAT_IS_FORUM_CACHE: dict[int, bool] = {}
CHAT_USERNAME_CACHE: dict[int, str] = {}
CHANNEL_LAST_TOPIC: dict[str, str] = {}
TOPIC_LAST_SUBTOPIC: dict[str, str] = {}
TOPIC_THUMB_MSG_IDS: dict[str, int] = {}

_SUBTOPIC_PAIRING_NAMES = {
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


def _extract_inner_subtopic_name(forum_title: str, subject_name: str, topic_name: str) -> str:
    """
    Return the inner sub-topic name when a Subject -> Topic -> Inner Sub-Topic hierarchy exists.
    Strips leading segments matching Subject / Forum Topic leaf and trailing generic pairing containers
    (e.g. 'LECTURES', 'CLASS PDF'). Returns '' when no distinct inner sub-topic exists.
    """
    raw_topic = " ".join(str(topic_name or "").split()).strip()
    if not raw_topic or "▸" not in raw_topic:
        return ""
    parts = [" ".join(p.split()).strip() for p in raw_topic.split("▸") if p.strip()]
    if not parts:
        return ""
    # Strip trailing generic pairing container folders (e.g. LECTURES, CLASS PDF)
    while len(parts) >= 2 and parts[-1].casefold() in _SUBTOPIC_PAIRING_NAMES:
        parts.pop()
    clean_forum = " ".join(str(forum_title or "").split()).strip()
    clean_sub = " ".join(str(subject_name or "").split()).strip()
    skip_cf = {
        clean_forum.casefold(),
        clean_forum.split("▸")[-1].strip().casefold(),
        clean_sub.casefold(),
    } - {""}
    while parts and parts[0].casefold() in skip_cf:
        parts.pop(0)
    if not parts:
        return ""
    inner = " ▸ ".join(parts).strip()
    inner_cf = inner.casefold()
    if inner_cf in ("general", "none", "null", "n/a", "untitled") or inner_cf in GENERIC_CONTAINER_NAMES:
        return ""
    if inner_cf in skip_cf:
        return ""
    return inner[:180]


async def _ensure_inner_subtopic_header(
    bot,
    chat_id,
    course_name: str,
    forum_title: str,
    subject_name: str,
    topic_name: str,
    forum_id: int | None = None,
    course_id="",
    subtopic_thumb: str = "",
    out_msg_id: list[int] | None = None,
) -> bool:
    """
    When Subject -> Topic -> Inner Sub-Topic exists, post the inner sub-topic name card once
    right before uploading that sub-topic's files (inside the Forum Topic or Channel).
    """
    if not chat_id:
        return False
    inner_name = _extract_inner_subtopic_name(forum_title, subject_name, topic_name)
    if not inner_name:
        return False
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return False

    tid = int(forum_id) if (forum_id and int(forum_id) > 1) else None
    cache_key = f"{cid}:{tid}" if tid else f"{cid}:channel:{course_id}"
    norm_inner = inner_name.casefold()
    if TOPIC_LAST_SUBTOPIC.get(cache_key) == norm_inner:
        return False

    lock = TOPIC_HEADER_LOCKS.setdefault(f"sub:{cache_key}", asyncio.Lock())
    async with lock:
        if TOPIC_LAST_SUBTOPIC.get(cache_key) == norm_inner:
            return False
        clean_forum = " ".join(str(forum_title or "General").split()).strip()
        lines = [f"<blockquote><b>📌 {html.escape(inner_name)}</b>"]
        if clean_forum and clean_forum.casefold() != norm_inner:
            lines.append(f"📂 {html.escape(clean_forum)}")
        lines[-1] = lines[-1] + "</blockquote>"
        card_text = "\n".join(lines)

        sent = None
        thumb_candidates = _normalize_topic_thumb_candidates(subtopic_thumb, ())
        if thumb_candidates:
            sent, _ = await _send_photo_with_thumb_fallback(
                bot,
                cid,
                thumb_candidates,
                card_text,
                message_thread_id=tid,
                course_id=course_id,
                log_prefix="Sub-Topic Header",
            )
        if not sent:
            kwargs: dict = {"chat_id": cid, "text": card_text}
            if tid:
                kwargs["message_thread_id"] = tid
            try:
                sent = await bot.send_message(**kwargs)
            except Exception as se:
                LOGGER.warning(f"Could not post sub-topic header for '{inner_name}': {se}")
                return False

        TOPIC_LAST_SUBTOPIC[cache_key] = norm_inner
        if out_msg_id is not None and getattr(sent, "id", None):
            out_msg_id.append(int(sent.id))
        LOGGER.info(f"[Sub-Topic Header Posted] Batch={course_id} | Chat={cid} | Topic={tid or 0} | SubTopic='{inner_name}'")
        return True


async def _get_chat_username(bot, chat_id) -> str:
    """Resolve and cache a chat/channel public @username (empty string if private)."""
    if not chat_id or not bot:
        return ""
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return ""
    if cid in CHAT_USERNAME_CACHE:
        return CHAT_USERNAME_CACHE[cid]
    uname = ""
    try:
        chat_obj = await bot.get_chat(cid)
        uname = str(getattr(chat_obj, "username", "") or "").lstrip("@").strip()
    except Exception:
        uname = ""
    CHAT_USERNAME_CACHE[cid] = uname
    return uname


def _build_telegram_topic_link(
    chat_id,
    first_msg_id: int = 0,
    forum_id: int = 0,
    chat_username: str = "",
) -> str:
    """Build a direct Telegram link to a topic/section's first message (Forum Supergroup & Channel safe)."""
    uname = str(chat_username or "").lstrip("@").strip()
    try:
        fid = int(forum_id) if (forum_id and int(forum_id) > 1) else 0
    except (TypeError, ValueError):
        fid = 0
    try:
        mid = int(first_msg_id) if (first_msg_id and int(first_msg_id) > 0) else 0
    except (TypeError, ValueError):
        mid = 0

    base = ""
    if uname:
        base = f"https://t.me/{uname}"
    else:
        chat_str = str(chat_id or "").strip()
        if chat_str.startswith("-100") and len(chat_str) > 4:
            base = f"https://t.me/c/{chat_str[4:]}"

    if not base:
        return ""
    if fid > 1 and mid > 0:
        return f"{base}/{fid}/{mid}"
    if mid > 0:
        return f"{base}/{mid}"
    if fid > 1:
        return f"{base}/{fid}"
    return ""


def _resolve_forum_topic_title(subject_name: str, topic_name: str, chapter_name: str = "") -> str:
    clean_sub = " ".join(str(subject_name or "").split()).strip()
    clean_chap = " ".join(str(chapter_name or "").split()).strip()
    clean_topic = " ".join(str(topic_name or "").split()).split("▸")[0].strip()

    if "strategy" in clean_sub.lower() and clean_sub:
        return clean_sub[:120]

    for candidate in (clean_chap, clean_topic):
        if (
            candidate
            and candidate.lower() not in ("general", "none", "null", "n/a", "untitled")
            and candidate.lower() not in GENERIC_CONTAINER_NAMES
        ):
            return candidate[:120]

    if clean_sub and clean_sub.lower() not in ("general", "none", "null", "n/a"):
        return clean_sub[:120]
    return "General"


async def _chat_supports_topics(bot, chat_id) -> bool:
    """Return True if target chat is a Telegram Forum Supergroup, False for Channels / non-forum groups."""
    if not chat_id:
        return False
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return False
    if cid in CHAT_IS_FORUM_CACHE:
        return CHAT_IS_FORUM_CACHE[cid]
    try:
        chat = await bot.get_chat(cid)
        is_forum = bool(getattr(chat, "is_forum", False))
        CHAT_IS_FORUM_CACHE[cid] = is_forum
        return is_forum
    except Exception:
        return False


def _normalize_topic_thumb_candidates(thumb, fallback_thumbs=()) -> list[str]:
    """Deduplicate and normalize valid topic thumbnail candidates (strips tgfile:, prefixes // with https:)."""
    candidates: list[str] = []
    seen_cands: set[str] = set()
    raw_list = [thumb]
    if isinstance(fallback_thumbs, (list, tuple)):
        raw_list.extend(fallback_thumbs)
    elif fallback_thumbs:
        raw_list.append(fallback_thumbs)
    for item in raw_list:
        s = str(item or "").strip()
        if s.lower() in {"", "no", "none", "null", "0", "off", "__off__", "without", "auto", "__auto__", "autogen"}:
            continue
        if s.lower().startswith("tgfile:"):
            s = s[7:].strip()
            if not s:
                continue
        elif s.startswith("//"):
            s = f"https:{s}"
        if s not in seen_cands:
            seen_cands.add(s)
            candidates.append(s)
    return candidates


async def _send_photo_with_thumb_fallback(
    bot,
    chat_id: int,
    candidates: list[str],
    caption: str,
    message_thread_id: int | None = None,
    course_id="",
    log_prefix: str = "Topic Thumbnail",
):
    """Send a photo trying each candidate (and local download fallback for http/https). Returns (msg, last_err)."""
    photo_message = None
    last_err = None
    extra_kw = {"message_thread_id": int(message_thread_id)} if (message_thread_id and int(message_thread_id) > 1) else {}
    for clean_thumb in candidates:
        try:
            try:
                photo_message = await bot.send_photo(
                    chat_id=chat_id,
                    photo=clean_thumb,
                    caption=caption,
                    **extra_kw,
                )
            except Exception:
                if clean_thumb.lower().startswith(("http://", "https://")):
                    os.makedirs("downloads", exist_ok=True)
                    local_img = os.path.join("downloads", f"topic_thumb_{int(time.time() * 1000)}.jpg")
                    try:
                        if await _download_image_as_jpeg(clean_thumb, local_img):
                            photo_message = await bot.send_photo(
                                chat_id=chat_id,
                                photo=local_img,
                                caption=caption,
                                **extra_kw,
                            )
                    finally:
                        try:
                            if os.path.exists(local_img):
                                os.remove(local_img)
                        except Exception:
                            pass
                if not photo_message:
                    raise
            if photo_message:
                break
        except Exception as send_error:
            last_err = send_error
            LOGGER.warning(
                f"[{log_prefix} Candidate Failed] Batch={course_id} | Group={chat_id} | Topic={message_thread_id or 0} | {clean_thumb[:70]} -> {send_error}"
            )
    return photo_message, last_err


async def _ensure_topic_header_text(
    bot,
    chat_id,
    course_name: str,
    forum_title: str,
    subject_name: str = "",
    forum_id: int | None = None,
    course_id="",
    scheduled: bool = False,
    scheduled_posted_keys: set[str] | None = None,
    out_msg_id: list[int] | None = None,
    thumb=None,
    fallback_thumbs=(),
) -> None:
    """Post topic header (with inline thumbnail in Channel/non-forum mode, or Today's Classes banner when scheduled=True)."""
    if not chat_id:
        return
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return

    clean_topic = " ".join(str(forum_title or "General").split()).strip()
    clean_batch = " ".join(str(course_name or "Batch").split()).strip()
    clean_sub = " ".join(str(subject_name or "").split()).strip()

    if scheduled:
        target_thread = int(forum_id) if (forum_id and int(forum_id) > 1) else None
        banner_key = f"{cid}:{target_thread}" if target_thread else f"{cid}:channel:{course_id}"
        posted_set = scheduled_posted_keys if scheduled_posted_keys is not None else set()
        if banner_key in posted_set:
            return
        lock = TOPIC_HEADER_LOCKS.setdefault(f"sched:{banner_key}", asyncio.Lock())
        async with lock:
            if banner_key in posted_set:
                return
            kwargs = dict(chat_id=cid, text=_format_scheduled_update_banner())
            if target_thread:
                kwargs["message_thread_id"] = target_thread
            try:
                sent = await bot.send_message(**kwargs)
                posted_set.add(banner_key)
                if out_msg_id is not None and getattr(sent, "id", None):
                    out_msg_id.append(int(sent.id))
            except Exception as he:
                LOGGER.warning(f"Could not post scheduled update banner for '{clean_topic}': {he}")
        return

    if forum_id and int(forum_id) > 1:
        tid = int(forum_id)
        cache_key = f"{cid}:{tid}"
        if cache_key in TOPIC_HEADER_POSTED:
            return
        lock = TOPIC_HEADER_LOCKS.setdefault(cache_key, asyncio.Lock())
        async with lock:
            if cache_key in TOPIC_HEADER_POSTED:
                return
            lines = [
                f"<blockquote><b>📂 {html.escape(clean_topic)}</b>",
                f"📚 {html.escape(clean_batch)}",
            ]
            if clean_sub and clean_sub.lower() not in ("general", clean_topic.lower()):
                lines.append(f"📖 {html.escape(clean_sub)}")
            lines[-1] = lines[-1] + "</blockquote>"
            try:
                sent = await bot.send_message(
                    chat_id=cid,
                    text="\n".join(lines),
                    message_thread_id=tid,
                )
                TOPIC_HEADER_POSTED.add(cache_key)
                if out_msg_id is not None and getattr(sent, "id", None):
                    out_msg_id.append(int(sent.id))
            except Exception as he:
                LOGGER.warning(f"Could not post forum topic header for '{clean_topic}': {he}")
    else:
        channel_key = f"{cid}:{course_id}"
        norm_topic = clean_topic.lower()
        lock = TOPIC_HEADER_LOCKS.setdefault(channel_key, asyncio.Lock())
        async with lock:
            if CHANNEL_LAST_TOPIC.get(channel_key) == norm_topic:
                return
            lines = [
                f"<blockquote><b>📂 {html.escape(clean_topic)}</b>",
                f"📚 {html.escape(clean_batch)}",
            ]
            if clean_sub and clean_sub.lower() not in ("general", clean_topic.lower()):
                lines.append(f"📖 {html.escape(clean_sub)}")
            lines[-1] = lines[-1] + "</blockquote>"
            header_text = "\n".join(lines)
            sent = None
            thumb_candidates = _normalize_topic_thumb_candidates(thumb, fallback_thumbs)
            if thumb_candidates:
                sent, _ = await _send_photo_with_thumb_fallback(
                    bot,
                    cid,
                    thumb_candidates,
                    header_text,
                    message_thread_id=None,
                    course_id=course_id,
                    log_prefix="Inline Topic Header",
                )
            if sent:
                CHANNEL_LAST_TOPIC[channel_key] = norm_topic
                if out_msg_id is not None and getattr(sent, "id", None):
                    out_msg_id.append(int(sent.id))
                return
            try:
                sent = await bot.send_message(chat_id=cid, text=header_text)
                CHANNEL_LAST_TOPIC[channel_key] = norm_topic
                if out_msg_id is not None and getattr(sent, "id", None):
                    out_msg_id.append(int(sent.id))
            except Exception as he:
                LOGGER.warning(f"Could not post channel topic header for '{clean_topic}': {he}")


async def _get_or_create_forum_topic(bot, chat_id, topic_title: str) -> int | None:
    if not chat_id:
        return None
    cid = int(chat_id)
    clean_title = " ".join(str(topic_title or "General").split())[:120]
    cache_key = f"{cid}:{clean_title.lower()}"

    if cache_key in TOPIC_MEM_CACHE:
        return TOPIC_MEM_CACHE[cache_key]

    lock = TOPIC_LOCKS.setdefault(cache_key, asyncio.Lock())
    async with lock:
        if cache_key in TOPIC_MEM_CACHE:
            return TOPIC_MEM_CACHE[cache_key]

        existing_id = await db_instance.get_topic(cid, clean_title)
        if not existing_id:
            existing_id = await db_instance.get_topic(str(cid), clean_title)

        if existing_id and int(existing_id) > 1:
            tid = int(existing_id)
            TOPIC_MEM_CACHE[cache_key] = tid
            TOPIC_THUMB_POSTED.add(f"{cid}:{tid}")
            TOPIC_HEADER_POSTED.add(f"{cid}:{tid}")
            return tid

        for attempt in range(1, 4):
            try:
                created_id = await create_topic(bot, cid, clean_title)
                if created_id and int(created_id) > 1:
                    tid = int(created_id)
                    TOPIC_MEM_CACHE[cache_key] = tid
                    await db_instance.save_topic(cid, clean_title, tid)
                    LOGGER.info(f"[Forum Topic Created] '{clean_title}' -> thread_id={tid}")
                    return tid
            except FloodWait as fw:
                wait_s = int(getattr(fw, "value", 5)) + 1
                LOGGER.warning(f"FloodWait creating topic '{clean_title}', sleeping {wait_s}s...")
                await asyncio.sleep(wait_s)
            except Exception as e:
                LOGGER.error(f"Attempt {attempt} failed creating topic '{clean_title}': {e}")
                await asyncio.sleep(2)

    return None


async def _ensure_topic_thumbnail(
    bot,
    chat_id,
    forum_id,
    thumb,
    course_name,
    course_id,
    out_msg_id: list[int] | None = None,
    fallback_thumbs=(),
) -> bool:
    """Post and pin the topic/batch thumbnail once in every chapter topic (tries fallbacks if primary fails)."""
    candidates: list[str] = []
    seen_cands: set[str] = set()
    raw_list = [thumb]
    if isinstance(fallback_thumbs, (list, tuple)):
        raw_list.extend(fallback_thumbs)
    elif fallback_thumbs:
        raw_list.append(fallback_thumbs)
    for item in raw_list:
        s = str(item or "").strip()
        if s.lower() in {"", "no", "none", "null", "0", "off", "__off__", "without", "auto", "__auto__", "autogen"}:
            continue
        if s.lower().startswith("tgfile:"):
            s = s[7:].strip()
            if not s:
                continue
        elif s.startswith("//"):
            s = f"https:{s}"
        if s not in seen_cands:
            seen_cands.add(s)
            candidates.append(s)

    if not candidates:
        LOGGER.warning(
            f"[Topic Thumbnail Skipped] Batch={course_id} | Topic={forum_id} | No thumbnail configured"
        )
        return False

    try:
        cid = int(chat_id)
        tid = int(forum_id)
    except (TypeError, ValueError):
        LOGGER.error(f"[Topic Thumbnail Failed] Invalid chat/topic ID: {chat_id}/{forum_id}")
        return False

    cache_key = f"{cid}:{tid}"
    if cache_key in TOPIC_THUMB_POSTED:
        return True

    lock = TOPIC_THUMB_LOCKS.setdefault(cache_key, asyncio.Lock())
    async with lock:
        if cache_key in TOPIC_THUMB_POSTED:
            return True
        caption = (
            f"<blockquote><b>📚 {html.escape(str(course_name or 'Batch'))}</b>\n"
            f"🆔 <code>{html.escape(str(course_id))}</code></blockquote>"
        )
        photo_message = None
        last_err = None
        for clean_thumb in candidates:
            try:
                try:
                    photo_message = await bot.send_photo(
                        chat_id=cid,
                        photo=clean_thumb,
                        caption=caption,
                        message_thread_id=tid,
                    )
                except Exception:
                    if clean_thumb.lower().startswith(("http://", "https://")):
                        os.makedirs("downloads", exist_ok=True)
                        local_img = os.path.join("downloads", f"topic_thumb_{int(time.time() * 1000)}.jpg")
                        try:
                            if await _download_image_as_jpeg(clean_thumb, local_img):
                                photo_message = await bot.send_photo(
                                    chat_id=cid,
                                    photo=local_img,
                                    caption=caption,
                                    message_thread_id=tid,
                                )
                        finally:
                            try:
                                if os.path.exists(local_img):
                                    os.remove(local_img)
                            except Exception:
                                pass
                    if not photo_message:
                        raise
                if photo_message:
                    break
            except Exception as send_error:
                last_err = send_error
                LOGGER.warning(
                    f"[Topic Thumbnail Candidate Failed] Batch={course_id} | Group={cid} | Topic={tid} | {clean_thumb[:70]} -> {send_error}"
                )

        if not photo_message:
            LOGGER.error(
                f"[Topic Thumbnail Upload Failed] Batch={course_id} | Group={cid} | Topic={tid} | {last_err}"
            )
            return False

        if getattr(photo_message, "id", None):
            TOPIC_THUMB_MSG_IDS[cache_key] = int(photo_message.id)
            if out_msg_id is not None:
                out_msg_id.append(int(photo_message.id))

        try:
            await photo_message.pin(disable_notification=True)
        except Exception as pin_error:
            LOGGER.error(
                f"[Topic Thumbnail Pin Failed] Batch={course_id} | Topic={tid} | {pin_error}"
            )
            return False

        TOPIC_THUMB_POSTED.add(cache_key)
        LOGGER.info(
            f"[Topic Thumbnail Pinned] Batch={course_id} | Group={cid} | Topic={tid} | Message={photo_message.id}"
        )
        return True


async def _get_or_create_log_batch_topic(bot, course_name: str, course_id) -> int | None:
    """Create or reuse a Batch-Name-wise Forum Topic inside LOG_GROUP_ID."""
    log_chat = getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
    if not log_chat:
        return None
    clean_name = " ".join(str(course_name or "").split()).strip()
    if not clean_name or clean_name.lower() == "unknown":
        topic_title = f"Batch {course_id}"[:120]
    elif str(course_id) in clean_name:
        topic_title = clean_name[:120]
    else:
        topic_title = f"{clean_name[:100]} [{course_id}]"
    return await _get_or_create_forum_topic(bot, log_chat, topic_title)


async def _copy_to_log_group(bot, prog, primary_url: str, log_forum_id: int | None = None, course_id=None):
    """Copy uploaded document/media to LOG_CHANNEL inside the batch's forum topic."""
    log_chat = getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
    if not log_chat:
        await db_instance.save_msg_id(primary_url, prog.id, course_id=course_id)
        return
    try:
        copy_kwargs = {}
        if log_forum_id and int(log_forum_id) > 1:
            copy_kwargs["message_thread_id"] = int(log_forum_id)
        log_msg = await prog.copy(int(log_chat), **copy_kwargs)
        if log_msg:
            await db_instance.save_msg_id(primary_url, log_msg.id, course_id=course_id)
    except Exception:
        if log_forum_id:
            try:
                log_msg = await prog.copy(int(log_chat))
                if log_msg:
                    await db_instance.save_msg_id(primary_url, log_msg.id, course_id=course_id)
            except Exception:
                pass


ERROR_LOG_TOPIC_TITLE = "ERROR LINKS"


async def _get_or_create_error_log_topic(bot) -> int | None:
    """Create or reuse the dedicated 'ERROR LINKS' Forum Topic inside LOG_GROUP_ID / LOG_CHANNEL."""
    log_chat = getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
    if not log_chat:
        return None
    if not await _chat_supports_topics(bot, log_chat):
        return None
    return await _get_or_create_forum_topic(bot, log_chat, ERROR_LOG_TOPIC_TITLE)


async def _notify_failed_file(
    bot,
    course_id,
    name,
    reason="Invalid / Empty URL",
    url_preview="",
    silent_on_reupload: bool = False,
    log_forum_id: int | None = None,
    course_name: str = "",
    subject_name: str = "",
    topic_name: str = "",
):
    if silent_on_reupload:
        LOGGER.info(f"[Reupload Filtered Broken Link] Batch={course_id} | {name} | {reason}")
        return

    safe_name = html.escape(str(name)[:80])
    safe_reason = html.escape(str(reason)[:200])
    raw_primary = str(url_preview).split("||")[0].strip() if url_preview else ""
    clean_primary = raw_primary.split("?", 1)[0] if raw_primary else "N/A"
    safe_url = html.escape(clean_primary[:140])

    meta_lines = [f"🆔 <b>Batch ID:</b> <code>{html.escape(str(course_id))}</code>"]
    if str(course_name or "").strip():
        meta_lines.append(f"📚 <b>Batch:</b> {html.escape(str(course_name).strip()[:70])}")
    if str(subject_name or "").strip():
        meta_lines.append(f"📖 <b>Subject:</b> {html.escape(str(subject_name).strip()[:60])}")
    if str(topic_name or "").strip():
        meta_lines.append(f"📂 <b>Topic:</b> {html.escape(str(topic_name).strip()[:60])}")
    meta_lines.extend(
        [
            f"📄 <b>File:</b> <code>{safe_name}</code>",
            f"❌ <b>Reason:</b> {safe_reason}",
            f"🔗 <b>URL:</b> <code>{safe_url}</code>",
        ]
    )

    alert_text = (
        "<blockquote><b>⚠️ FILE SKIPPED (AFTER AUTO-RETRY)</b></blockquote>\n\n"
        "<blockquote>" + "\n".join(meta_lines) + "</blockquote>"
    )
    LOGGER.warning(f"[Skipped] Batch={course_id} | {name} | {reason} | URL={clean_primary[:95]}")
    try:
        raw_log_chat = getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
        if not raw_log_chat:
            return
        log_chat_id = int(str(raw_log_chat).strip())
        err_topic_id = await _get_or_create_error_log_topic(bot)
        send_kwargs = {}
        if err_topic_id and int(err_topic_id) > 1:
            send_kwargs["message_thread_id"] = int(err_topic_id)
        try:
            await bot.send_message(log_chat_id, alert_text, **send_kwargs)
        except Exception as send_err:
            err_low = str(send_err or "").lower()
            if err_topic_id and any(k in err_low for k in ("thread", "topic", "deleted", "closed")):
                cache_key = f"{log_chat_id}:{ERROR_LOG_TOPIC_TITLE.lower()}"
                TOPIC_MEM_CACHE.pop(cache_key, None)
                try:
                    res = await bot.create_forum_topic(log_chat_id, ERROR_LOG_TOPIC_TITLE)
                    new_tid = int(res.id)
                    TOPIC_MEM_CACHE[cache_key] = new_tid
                    await db_instance.save_topic(log_chat_id, ERROR_LOG_TOPIC_TITLE, new_tid)
                    await bot.send_message(log_chat_id, alert_text, message_thread_id=new_tid)
                    return
                except Exception as re_err:
                    LOGGER.warning(f"[Error Log Topic Recreate Failed] chat={log_chat_id}: {re_err}")
                await bot.send_message(log_chat_id, alert_text)
            elif err_topic_id:
                await bot.send_message(log_chat_id, alert_text)
    except Exception as outer_err:
        LOGGER.warning(f"[Error Log Send Failed] {outer_err}")
