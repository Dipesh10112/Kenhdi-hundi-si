"""
modules/forum_topics.py - Telegram Forum Topic Routing, Headers, Thumbnails & Log Group Copy
Handles forum capability detection, smart topic naming, thread creation/caching,
topic header & thumbnail pinning, Log Group batch topic mirroring, and failed alerts.
"""
import asyncio
import html
import os
import shutil
import time
import uuid

from PIL import Image, ImageEnhance, ImageFilter
from pyrogram.errors import ChatAdminRequired, ChatNotModified, FloodWait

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


_EMPTY_THUMB_TOKENS = {"", "no", "none", "null", "0", "off", "__off__", "without", "auto", "__auto__", "autogen"}


def _prepare_chat_photo_jpeg(src_path: str, dest_path: str) -> bool:
    """Normalize a batch thumbnail into a square-safe high-res RGB JPEG for Telegram group/channel photos."""
    try:
        if not src_path or not os.path.exists(src_path) or os.path.getsize(src_path) <= 0:
            return False
        with Image.open(src_path) as raw_im:
            rgb = raw_im.convert("RGB")
        w, h = rgb.size
        if w <= 0 or h <= 0:
            return False

        ratio = w / float(h)
        if 0.8 <= ratio <= 1.25:
            out_img = rgb
            if max(w, h) > 1024:
                out_img = out_img.copy()
                out_img.thumbnail((1024, 1024), Image.LANCZOS)
            elif min(w, h) < 256:
                scale = 256.0 / float(min(w, h))
                out_img = out_img.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.LANCZOS)
        else:
            canvas_size = 1024
            bg_scale = max(canvas_size / float(w), canvas_size / float(h))
            bg_w = max(canvas_size, int(round(w * bg_scale)))
            bg_h = max(canvas_size, int(round(h * bg_scale)))
            bg = rgb.resize((bg_w, bg_h), Image.LANCZOS)
            left = max(0, (bg_w - canvas_size) // 2)
            top = max(0, (bg_h - canvas_size) // 2)
            bg = bg.crop((left, top, left + canvas_size, top + canvas_size))
            bg = bg.filter(ImageFilter.GaussianBlur(radius=28))
            bg = ImageEnhance.Brightness(bg).enhance(0.55)

            fg = rgb.copy()
            fg.thumbnail((canvas_size, canvas_size), Image.LANCZOS)
            fw, fh = fg.size
            bg.paste(fg, ((canvas_size - fw) // 2, (canvas_size - fh) // 2))
            out_img = bg

        out_img.save(dest_path, format="JPEG", quality=92, optimize=True)
        return os.path.exists(dest_path) and os.path.getsize(dest_path) > 0
    except Exception as e:
        LOGGER.warning(f"[Group Branding] Photo prepare failed: {e}")
        return False


def _is_log_group_chat(target_cid: int) -> bool:
    for attr in ("LOG_GROUP_ID", "LOG_CHANNEL"):
        raw = str(getattr(Config, attr, "") or "").strip()
        if raw.lstrip("-").isdigit() and int(raw) == target_cid:
            return True
    return False


async def _sync_group_branding_for_batch(
    bot,
    course_id,
    chat_id,
    course_name: str,
    batch_thumb: str | None = None,
    custom_thumb: str | None = None,
    batch_doc: dict | None = None,
    save_dir: str | None = None,
) -> dict:
    """Rename target group/channel to batch name and apply batch thumbnail as its profile photo (idempotent)."""
    result = {"title_updated": False, "photo_updated": False, "skipped": False}
    raw_chat = str(chat_id or "").strip()
    if not raw_chat.lstrip("-").isdigit():
        result["skipped"] = True
        return result
    target_cid = int(raw_chat)
    if target_cid >= 0 or _is_log_group_chat(target_cid):
        result["skipped"] = True
        return result

    safe_title = " ".join(str(course_name or "").split()).strip()[:128]
    if not safe_title or safe_title.lower() == "unknown":
        safe_title = ""

    chat_obj = None
    try:
        chat_obj = await bot.get_chat(target_cid)
    except FloodWait as fw:
        if getattr(fw, "value", 999) <= 10:
            await asyncio.sleep(fw.value)
            try:
                chat_obj = await bot.get_chat(target_cid)
            except Exception as ge2:
                LOGGER.warning(f"[Group Branding] get_chat retry failed ({target_cid}): {ge2}")
        else:
            LOGGER.warning(f"[Group Branding] FloodWait on get_chat ({target_cid}): {fw.value}s")
    except Exception as ge:
        LOGGER.warning(f"[Group Branding] get_chat failed ({target_cid}): {ge}")

    # 1) Rename group/channel to batch name if different
    current_title = " ".join(str(getattr(chat_obj, "title", "") or "").split()).strip()
    applied_title = current_title
    if safe_title and current_title != safe_title:
        try:
            await bot.set_chat_title(target_cid, safe_title)
            result["title_updated"] = True
            applied_title = safe_title
            LOGGER.info(f"[Group Branding] Renamed chat {target_cid} -> '{safe_title}'")
        except ChatNotModified:
            applied_title = safe_title
        except ChatAdminRequired:
            LOGGER.warning(f"[Group Branding] Missing can_change_info permission to rename chat {target_cid}")
        except FloodWait as fw:
            LOGGER.warning(f"[Group Branding] FloodWait renaming chat {target_cid}: {fw.value}s")
        except Exception as te:
            LOGGER.warning(f"[Group Branding] Could not rename chat {target_cid}: {te}")

    # 2) Build thumbnail candidate list (batch_thumb -> custom_thumb -> auto_thumb fallback)
    candidates: list[tuple[str, str]] = []
    seen_vals: set[str] = set()
    for src in (batch_thumb, custom_thumb):
        s = str(src or "").strip()
        if not s or s.lower() in _EMPTY_THUMB_TOKENS:
            continue
        if s.startswith("//"):
            s = f"https:{s}"
        if s not in seen_vals:
            seen_vals.add(s)
            candidates.append((s, f"{target_cid}|{s}"))

    thumb_disabled = str(custom_thumb or "").strip().lower() in {"off", "__off__", "without"}
    if not candidates and safe_title and not thumb_disabled:
        from modules.auto_thumb import generate_topic_thumbnail, is_auto_thumb_mode

        if is_auto_thumb_mode(custom_thumb):
            auto_dir = os.path.join(save_dir or os.path.join("downloads", str(course_id)), "auto_thumbs")
            gen_path = await asyncio.to_thread(
                generate_topic_thumbnail,
                safe_title,
                subject_name=safe_title,
                out_dir=auto_dir,
            )
            if gen_path and os.path.exists(gen_path):
                candidates.append((gen_path, f"{target_cid}|auto:{safe_title}"))

    prev_branding = (batch_doc or {}).get("chat_branding") or {}
    if not isinstance(prev_branding, dict):
        prev_branding = {}
    prev_sig = str(prev_branding.get("photo_sig") or "").strip()
    prev_cid = str(prev_branding.get("chat_id") or "").strip()
    has_existing_photo = getattr(chat_obj, "photo", None) is not None if chat_obj is not None else False

    final_photo_sig = prev_sig if prev_cid == str(target_cid) else ""
    if candidates:
        first_sig = candidates[0][1]
        if prev_cid == str(target_cid) and prev_sig == first_sig and has_existing_photo:
            LOGGER.info(f"[Group Branding] Photo already up to date for chat {target_cid}")
        else:
            work_dir = save_dir or os.path.join("downloads", str(course_id))
            os.makedirs(work_dir, exist_ok=True)
            tag = uuid.uuid4().hex[:8]
            raw_path = os.path.join(work_dir, f".chat_photo_raw_{tag}.jpg")
            prep_path = os.path.join(work_dir, f".chat_photo_prep_{tag}.jpg")
            try:
                photo_blocked = False
                for src, sig in candidates:
                    try:
                        if os.path.exists(raw_path):
                            os.remove(raw_path)
                        if os.path.exists(prep_path):
                            os.remove(prep_path)
                    except Exception:
                        pass

                    got_file = False
                    if src.lower().startswith("autothumb:"):
                        lp = src[10:].strip()
                        if lp and os.path.exists(lp) and os.path.getsize(lp) > 0:
                            shutil.copyfile(lp, raw_path)
                            got_file = True
                    elif src.startswith("tgfile:"):
                        fid = src[7:].strip()
                        if fid:
                            dl = await bot.download_media(fid, file_name=os.path.abspath(raw_path))
                            if dl and os.path.exists(dl) and os.path.getsize(dl) > 0:
                                if os.path.abspath(dl) != os.path.abspath(raw_path):
                                    shutil.move(dl, raw_path)
                                got_file = True
                    elif src.lower().startswith(("http://", "https://")):
                        got_file = await _download_image_as_jpeg(src, raw_path)
                    elif os.path.exists(src) and os.path.getsize(src) > 0:
                        shutil.copyfile(src, raw_path)
                        got_file = True

                    if not got_file:
                        continue

                    ok_prep = await asyncio.to_thread(_prepare_chat_photo_jpeg, raw_path, prep_path)
                    if not ok_prep:
                        continue

                    try:
                        await bot.set_chat_photo(target_cid, photo=prep_path)
                        result["photo_updated"] = True
                        final_photo_sig = sig
                        LOGGER.info(f"[Group Branding] Updated profile photo for chat {target_cid} (batch={course_id})")
                        break
                    except ChatAdminRequired:
                        photo_blocked = True
                        LOGGER.warning(f"[Group Branding] Missing can_change_info permission to set photo on chat {target_cid}")
                        break
                    except FloodWait as fw:
                        photo_blocked = True
                        LOGGER.warning(f"[Group Branding] FloodWait setting photo on chat {target_cid}: {fw.value}s")
                        break
                    except Exception as pe:
                        LOGGER.warning(f"[Group Branding] set_chat_photo failed ({target_cid}): {pe}")

                if not result["photo_updated"] and not photo_blocked and not thumb_disabled and safe_title:
                    auto_sig = f"{target_cid}|auto:{safe_title}"
                    if not any(s == auto_sig for _, s in candidates) and not (
                        prev_cid == str(target_cid) and prev_sig == auto_sig and has_existing_photo
                    ):
                        from modules.auto_thumb import generate_topic_thumbnail

                        auto_dir = os.path.join(work_dir, "auto_thumbs")
                        gen_path = await asyncio.to_thread(
                            generate_topic_thumbnail,
                            safe_title,
                            subject_name=safe_title,
                            out_dir=auto_dir,
                        )
                        if gen_path and os.path.exists(gen_path):
                            shutil.copyfile(gen_path, raw_path)
                            if await asyncio.to_thread(_prepare_chat_photo_jpeg, raw_path, prep_path):
                                try:
                                    await bot.set_chat_photo(target_cid, photo=prep_path)
                                    result["photo_updated"] = True
                                    final_photo_sig = auto_sig
                                    LOGGER.info(f"[Group Branding] Fallback auto-thumb applied for chat {target_cid} (batch={course_id})")
                                except Exception as afe:
                                    LOGGER.warning(f"[Group Branding] Auto-thumb fallback failed ({target_cid}): {afe}")
            finally:
                for tmp_p in (raw_path, prep_path):
                    try:
                        if os.path.exists(tmp_p):
                            os.remove(tmp_p)
                    except Exception:
                        pass

    if result["title_updated"] or result["photo_updated"]:
        try:
            await db_instance.update_batch_chat_branding(
                course_id, str(target_cid), applied_title, final_photo_sig
            )
        except Exception as dbe:
            LOGGER.warning(f"[Group Branding] Could not persist branding state ({course_id}): {dbe}")

    return result
