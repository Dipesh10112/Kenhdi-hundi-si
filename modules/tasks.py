"""
modules/tasks.py - Single-File Sequential High-Speed Pipeline (Rate-Limit Safe)
Supports:
- Strict 1-by-1 Sequential Execution (preserves exact Video -> PDF order & avoids 429 rate limits)
- Multi-URL Fallback ('||') Validation & Auto-Refresh Support
- Smart Chapter/Subject Forum Routing ('STRATEGY' -> STRATEGY, Chapters -> PERCENTAGE)
- Multi-PDF + Interactive Quiz (.html) Upload Support
- Complete Batch Wipe Helper (/delbatch)
"""
import asyncio
import html
import inspect
import os
import re
import shutil
import time
import uuid
from collections import deque
from datetime import datetime
import aiohttp
from logger import LOGGER
from config import Config
from constant import msg
from master.database import db_instance, canonical_url_key
from master import helper, logdb
from modules.appx_master import (
    _get_shared_appx_session,
    stream_batch_apnaex_logic,
    resolve_single_video_url,
    fetch_batch_thumbnail,
    RateLimitError,
    rate_limit_remaining,
    rate_limit_wait_label,
    rate_limit_cooldown_text,
)

from modules import captions as _captions_mod
from modules.captions import (  # noqa: F401
    DEV_BRAND,
    IST,
    USER_HANDLE_CACHE,
    _build_folder_path,
    _build_item_title_key,
    _format_batch_topics_index_messages,
    _format_caption_date,
    _format_duration,
    _format_item_captions,
    _format_no_classes_today_banner,
    _format_scheduled_classes_summary_banner,
    _format_scheduled_update_banner,
    _make_file_bar,
    _make_overall_bar,
    _resolve_user_handle,
    edit_progress_card,
    get_resolution_selector_keyboard,
    send_progress_card,
)
from modules.auto_thumb import (
    clean_video_thumb_title,
    generate_topic_thumbnail,
    is_auto_thumb_mode,
    split_topic_title_and_badge,
)
from modules.forum_topics import (  # noqa: F401
    CHANNEL_LAST_TOPIC,
    CHAT_IS_FORUM_CACHE,
    TOPIC_HEADER_LOCKS,
    TOPIC_HEADER_POSTED,
    TOPIC_LOCKS,
    TOPIC_MEM_CACHE,
    TOPIC_THUMB_LOCKS,
    TOPIC_THUMB_POSTED,
    _build_telegram_topic_link,
    _chat_supports_topics,
    _copy_to_log_group,
    _ensure_inner_subtopic_header,
    _ensure_topic_header_text,
    _ensure_topic_thumbnail,
    _extract_inner_subtopic_name,
    _get_chat_username,
    _get_or_create_error_log_topic,
    _get_or_create_forum_topic,
    _get_or_create_log_batch_topic,
    _notify_failed_file,
    _resolve_forum_topic_title,
    _sync_group_branding_for_batch,
)
from modules.pdf_downloader import (  # noqa: F401
    ERROR_URL_MARKERS,
    _build_pdf_header_profiles,
    _download_pdf_cloudscraper_sync,
    _download_pdf_with_headers,
    _is_broken_or_error_url,
    _is_signed_url_expired,
    _refresh_pdf_url,
)

DEFAULT_MAX_RETRIES = 2
# Same media URL repeatedly fail hone par itna wait karke fresh URL fetch + retry.
try:
    SAME_URL_RETRY_COOLDOWN = max(5.0, float(os.getenv("SAME_URL_RETRY_COOLDOWN_SEC", "30")))
except (TypeError, ValueError):
    SAME_URL_RETRY_COOLDOWN = 30.0
try:
    MAX_VIDEO_URL_REFRESHES = max(1, int(os.getenv("MAX_VIDEO_URL_REFRESHES", "2")))
except (TypeError, ValueError):
    MAX_VIDEO_URL_REFRESHES = 2
ACTIVE_BATCHES: dict[str, dict] = {}
STOP_FLAGS: dict[str, bool] = {}
GLOBAL_STOP: bool = False  # retained for compatibility; per-batch flags are authoritative

# Global FIFO per-item round-robin media turn queue: prevents 2 heavy video/PDF
# downloads/uploads from overlapping on low-RAM hosts while keeping all batches moving.
_MEDIA_TURN_QUEUE: deque[str] = deque()
_MEDIA_TURN_OWNER: dict[str, str] = {}
_MEDIA_TURN_CONDS: dict[int, asyncio.Condition] = {}


def _get_media_turn_cond() -> asyncio.Condition:
    loop_id = id(asyncio.get_running_loop())
    cond = _MEDIA_TURN_CONDS.get(loop_id)
    if cond is None:
        cond = asyncio.Condition()
        _MEDIA_TURN_CONDS[loop_id] = cond
    return cond


def _format_overlap_wait_notice(your_name: str, your_id, active_name: str) -> str:
    return (
        f"<blockquote><b>⏳ OVERLAP PROTECTION — WAITING TURN</b></blockquote>\n\n"
        f"<blockquote>📚 <b>Aapka Batch:</b> {html.escape(str(your_name)[:65])} (<code>{your_id}</code>)\n"
        f"▶️ <b>Abhi Chal Raha:</b> {html.escape(str(active_name)[:65])}</blockquote>\n\n"
        f"💡 <i>Uska current video/PDF complete hote hi aapka download auto-start ho jayega.</i>"
    )


async def _acquire_media_turn(
    turn_id: str,
    course_name: str,
    stop_check=None,
    on_wait=None,
) -> bool:
    """Wait in strict FIFO order for a single-item download/upload slot. Returns False if stopped."""
    cond = _get_media_turn_cond()
    notified_active = None
    async with cond:
        if turn_id not in _MEDIA_TURN_QUEUE:
            _MEDIA_TURN_QUEUE.append(turn_id)
        _MEDIA_TURN_OWNER[turn_id] = str(course_name or turn_id)
        try:
            while _MEDIA_TURN_QUEUE and _MEDIA_TURN_QUEUE[0] != turn_id:
                if stop_check and stop_check():
                    try:
                        _MEDIA_TURN_QUEUE.remove(turn_id)
                    except ValueError:
                        pass
                    _MEDIA_TURN_OWNER.pop(turn_id, None)
                    cond.notify_all()
                    return False

                active_id = _MEDIA_TURN_QUEUE[0]
                active_name = _MEDIA_TURN_OWNER.get(active_id, "Another batch")
                try:
                    pos = _MEDIA_TURN_QUEUE.index(turn_id) + 1
                except ValueError:
                    pos = len(_MEDIA_TURN_QUEUE)

                if on_wait and active_id != notified_active:
                    notified_active = active_id
                    cond.release()
                    try:
                        await on_wait(active_name, pos)
                    finally:
                        await cond.acquire()
                    continue

                try:
                    await asyncio.wait_for(cond.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
            return bool(_MEDIA_TURN_QUEUE and _MEDIA_TURN_QUEUE[0] == turn_id)
        except BaseException:
            try:
                _MEDIA_TURN_QUEUE.remove(turn_id)
            except ValueError:
                pass
            _MEDIA_TURN_OWNER.pop(turn_id, None)
            cond.notify_all()
            raise


async def _release_media_turn(turn_id: str):
    """Release the active single-item media slot and yield cleanly to the next FIFO waiter."""
    cond = _get_media_turn_cond()
    has_waiters = False
    async with cond:
        try:
            _MEDIA_TURN_QUEUE.remove(turn_id)
        except ValueError:
            pass
        _MEDIA_TURN_OWNER.pop(turn_id, None)
        has_waiters = bool(_MEDIA_TURN_QUEUE)
        cond.notify_all()
    if has_waiters:
        await asyncio.sleep(0.05)


def is_batch_stopped(course_id) -> bool:
    # Do not use a process-wide stop flag: it can accidentally stop newly started batches
    # or be cleared by another batch while an older upload is still running.
    return STOP_FLAGS.get(str(course_id).strip(), False)


async def _record_batch_topic_safe(
    course_id,
    chat_id,
    topic_name: str,
    forum_id: int | None = None,
    first_msg_id: int | None = None,
):
    if hasattr(db_instance, "record_batch_topic_entry"):
        try:
            await db_instance.record_batch_topic_entry(
                course_id,
                chat_id,
                topic_name,
                forum_id=forum_id,
                first_msg_id=first_msg_id,
            )
        except Exception as rec_err:
            LOGGER.warning(f"Could not record batch topic entry '{topic_name}': {rec_err}")


async def _build_topic_links_for_batch(bot, course_id, chat_id) -> list[dict]:
    if not chat_id or not hasattr(db_instance, "get_batch_topic_entries"):
        return []
    try:
        entries = await db_instance.get_batch_topic_entries(course_id, chat_id)
    except Exception as ge:
        LOGGER.warning(f"Could not load batch topic entries: {ge}")
        return []
    if not entries:
        return []
    chat_username = await _get_chat_username(bot, chat_id)
    links = []
    for ent in entries:
        tname = str(ent.get("topic_name") or "General").strip() or "General"
        fid = int(ent.get("forum_id") or 0)
        fmid = int(ent.get("first_msg_id") or 0)
        url = _build_telegram_topic_link(
            chat_id,
            first_msg_id=fmid,
            forum_id=fid,
            chat_username=chat_username,
        )
        links.append(
            {
                "topic_name": tname,
                "url": url,
                "forum_id": fid,
                "first_msg_id": fmid,
            }
        )
    return links


def _cancel_runner_task(entry: dict | None):
    if not isinstance(entry, dict):
        return
    runner = entry.get("runner_task")
    if runner and not runner.done():
        try:
            runner.cancel()
        except Exception:
            pass


def request_stop_batch(course_id=None) -> list[str]:
    """Stop a specific batch ID, or ALL running batches, cancel runner tasks, and release ACTIVE_BATCHES lock."""
    stopped = []
    if course_id:
        key = str(course_id).strip()
        STOP_FLAGS[key] = True
        entry = ACTIVE_BATCHES.pop(key, None)
        _cancel_runner_task(entry)
        stopped.append(key)
        return stopped

    all_keys = set(list(STOP_FLAGS.keys()) + list(ACTIVE_BATCHES.keys()))
    for key in all_keys:
        STOP_FLAGS[key] = True
        entry = ACTIVE_BATCHES.pop(key, None)
        _cancel_runner_task(entry)
        stopped.append(key)
    return stopped


async def stop_and_cleanup_batch(course_id=None, user_id=None, enforce_owner: bool = False) -> list[str]:
    """Stop active batch(es), cancel running tasks/subprocesses, delete live status cards & temp files."""
    if course_id:
        keys = [str(course_id).strip()]
    else:
        keys = list(set(list(STOP_FLAGS.keys()) + list(ACTIVE_BATCHES.keys())))

    if enforce_owner and user_id is not None and not db_instance.is_admin(user_id):
        uid_str = str(user_id)
        allowed_keys = []
        for k in keys:
            ent = ACTIVE_BATCHES.get(k)
            owner_id = ent.get("user_id") if isinstance(ent, dict) else None
            if owner_id is not None and str(owner_id) != "":
                if str(owner_id) == uid_str:
                    allowed_keys.append(k)
            else:
                b_doc = await db_instance.get_batch(k)
                if b_doc and db_instance.is_batch_visible(user_id, b_doc):
                    allowed_keys.append(k)
        keys = allowed_keys
        if not keys:
            return []

    snapshots = []
    for k in keys:
        ent = ACTIVE_BATCHES.get(k)
        if isinstance(ent, dict):
            snapshots.append((k, dict(ent)))

    if enforce_owner and not course_id:
        stopped = []
        for k in keys:
            stopped.extend(request_stop_batch(k))
    else:
        stopped = request_stop_batch(course_id)
    await asyncio.sleep(0)

    for k, ent in snapshots:
        live_state = ent.get("live_state") or {}
        if live_state.get("topic_status_msg"):
            await _safe_delete_message(live_state.get("topic_status_msg"))
            live_state["topic_status_msg"] = None
        ephemeral = ent.get("ephemeral_msgs") or []
        await _cleanup_message_list(ephemeral)
        save_dir = ent.get("save_dir") or os.path.join("downloads", k)
        try:
            if save_dir and os.path.exists(save_dir):
                shutil.rmtree(save_dir, ignore_errors=True)
        except Exception:
            pass
        uid = ent.get("user_id") or user_id or ""
        try:
            await db_instance.save_batch_status(uid, k, "stopped")
        except Exception:
            pass

    if not snapshots and stopped and user_id is not None:
        for k in stopped:
            try:
                await db_instance.save_batch_status(user_id, k, "stopped")
            except Exception:
                pass
    return stopped


async def delete_batch_data(course_id, chat_id=None, bot=None, deleted_by=None) -> dict:
    """Stop batch, wipe DB records, log cache (msg_logs), target topic cache, & temp folder (preserves Telegram Log Group)."""
    cid = str(course_id).strip()
    request_stop_batch(cid)
    from modules.scheduler import cancel_batch_scheduler
    cancel_batch_scheduler(cid)
    res = await db_instance.delete_batch_completely(cid, chat_id=chat_id, deleted_by=deleted_by)

    target_chat = res.get("chat_id")
    if target_chat:
        for k in [k for k in TOPIC_MEM_CACHE if k.startswith(f"{target_chat}:")]:
            TOPIC_MEM_CACHE.pop(k, None)
        for k in [k for k in TOPIC_THUMB_POSTED if k.startswith(f"{target_chat}:")]:
            TOPIC_THUMB_POSTED.discard(k)
        for k in [k for k in TOPIC_HEADER_POSTED if k.startswith(f"{target_chat}:")]:
            TOPIC_HEADER_POSTED.discard(k)
        CHANNEL_LAST_TOPIC.pop(str(target_chat), None)

    save_dir = os.path.join("downloads", cid)
    try:
        if os.path.exists(save_dir):
            shutil.rmtree(save_dir)
    except Exception:
        pass
    return res


async def _safe_delete_message(message_obj):
    if not message_obj:
        return
    try:
        await message_obj.delete()
    except Exception:
        pass


async def _cleanup_message_list(msg_list: list):
    for m in list(msg_list):
        await _safe_delete_message(m)
    msg_list.clear()


async def _maybe_await(val):
    if inspect.isawaitable(val):
        return await val
    return val


def _video_url_sig(url: str) -> str:
    """Normalize a media URL for same-URL failure counting (query tokens ignored)."""
    return str(url or "").split("?", 1)[0].strip().lower()


_PERMANENT_HTTP_FAIL_RE = re.compile(
    r"(?:http(?:\s+error)?|status(?:\s+code)?|server returned)\s*[:=]?\s*(?:401|403|404|410|451)\b"
    r"|(?:401|403)\s+(?:unauthorized|forbidden)\b"
    r"|\b(?:404\s+not\s+found|410\s+gone|451\s+unavailable)\b",
    re.I,
)


def _is_permanent_video_fail_reason(reason: str) -> bool:
    """True when retrying the same dead/unauthorized/DRM URL will only repeat the same failure."""
    low = str(reason or "").lower()
    if not low:
        return False
    if "429" in low or "too many requests" in low or "rate limit" in low:
        return False
    if _PERMANENT_HTTP_FAIL_RE.search(low):
        return True
    return any(
        tok in low
        for tok in (
            "drm protected", "hls key missing", "hls manifest unavailable",
            "only web-player wrapper", "empty video url",
        )
    )


async def _refresh_video_url(url_data: dict) -> str:
    api_base = url_data.get("api_base", "")
    batch_id = url_data.get("batch_id", "")
    video_id = url_data.get("video_id", "")
    token = url_data.get("token", "")
    userid = url_data.get("userid", "")
    if not (api_base and batch_id and video_id):
        return url_data.get("url", "")

    headers = {
        "Client-Service": "Appx",
        "source": "website",
        "Auth-Key": "appxapi",
        "Authorization": token,
        "User-ID": str(userid),
        "User-Agent": "okhttp/4.9.1"
    }
    try:
        vid_meta: dict = {}
        session = await _get_shared_appx_session()
        if True:
            refreshed = await resolve_single_video_url(
                session,
                api_base,
                batch_id,
                video_id,
                headers,
                item_data=url_data.get("_raw_item_data"),
                preferred_resolution=str(url_data.get("resolution") or "best"),
                extra_meta=vid_meta,
            )
            if vid_meta.get("cookie") and not url_data.get("cookie"):
                url_data["cookie"] = vid_meta["cookie"]
            if vid_meta.get("thumbnail") and not url_data.get("thumbnail"):
                url_data["thumbnail"] = vid_meta["thumbnail"]
            if vid_meta.get("video_player_token"):
                url_data["video_player_token"] = vid_meta["video_player_token"]
            if vid_meta.get("hls_key"):
                url_data["hls_key"] = vid_meta["hls_key"]
            return refreshed
    except RateLimitError:
        raise
    except Exception as e:
        LOGGER.error(f"Fresh URL refresh failed for {video_id}: {e}")
        return url_data.get("url", "")


async def process_single_item(
    bot,
    course_id,
    course_name,
    url_data,
    save_dir,
    credit,
    thumb,
    chat_id,
    counters: dict,
    max_retries: int = DEFAULT_MAX_RETRIES,
    progress_cb=None,
    forum_id: int | None = None,
    force_reupload: bool = False,
    log_forum_id: int | None = None,
    use_log_cache: bool = True,
    scheduled: bool = False,
    scheduled_posted_keys: set[str] | None = None,
    batch_thumb: str | None = None,
):
    raw_name = url_data.get("name", "Untitled")
    name = await _maybe_await(helper.sanitize_name(raw_name))
    subjectname = url_data.get("subjectName", "General")
    topicname = url_data.get("topicName", "General")
    chapter_name = url_data.get("chapterName", "")
    timestamp = url_data.get("timestamp", "")
    file_type = url_data.get("type", "video")
    style_key = str(url_data.get("caption_style") or "1")
    resolution = str(url_data.get("resolution") or "best")

    if not log_forum_id:
        log_forum_id = await _get_or_create_log_batch_topic(bot, course_name, course_id)

    forum_title = _resolve_forum_topic_title(subjectname, topicname, chapter_name)
    is_forum_chat = await _chat_supports_topics(bot, chat_id)

    if is_forum_chat:
        if not forum_id or int(forum_id) <= 1:
            forum_id = await _get_or_create_forum_topic(bot, chat_id, forum_title)

        if not forum_id or int(forum_id) <= 1:
            LOGGER.error(f"[Strict Topic Routing] Could not resolve Forum Topic for '{forum_title}' — aborting General dump!")
            counters["failed"] += 1
            await _notify_failed_file(
                bot,
                course_id,
                name,
                reason=f"Could not create Forum Topic '{forum_title}'",
                url_preview=url_data.get("url", ""),
                log_forum_id=log_forum_id,
                course_name=course_name,
                subject_name=subjectname,
                topic_name=forum_title,
            )
            return False

        target_thread_id: int | None = int(forum_id)
        app_topic_thumb = str(url_data.get("topicThumbnail") or "").strip()
        if app_topic_thumb.lower() in {"", "no", "none", "null", "0"}:
            app_topic_thumb = ""
        _thumb_lower = str(thumb or "").strip().lower()
        _is_auto_thumb = is_auto_thumb_mode(thumb)
        gen_title, gen_badge = ("", "")
        if _thumb_lower in {"off", "__off__", "without"}:
            topic_thumb = None
            topic_fallback_thumbs = ()
        elif _is_auto_thumb:
            gen_title, gen_badge = split_topic_title_and_badge(forum_title, subjectname)
            auto_topic_path = await asyncio.to_thread(
                generate_topic_thumbnail,
                gen_title,
                subjectname,
                badge=gen_badge,
                for_video_thumb=False,
            )
            if auto_topic_path:
                topic_thumb = auto_topic_path
                topic_fallback_thumbs = ()
            else:
                topic_thumb = app_topic_thumb or batch_thumb or url_data.get("thumbnail") or None
                topic_fallback_thumbs = tuple(
                    x for x in (batch_thumb, url_data.get("thumbnail")) if x and x != topic_thumb
                )
        elif app_topic_thumb:
            topic_thumb = app_topic_thumb
            topic_fallback_thumbs = tuple(
                x for x in (
                    thumb if _thumb_lower not in {"", "no", "none", "null"} else None,
                    batch_thumb,
                    url_data.get("thumbnail"),
                )
                if x
            )
        elif _thumb_lower not in {"", "no", "none", "null"}:
            topic_thumb = thumb
            topic_fallback_thumbs = tuple(x for x in (batch_thumb, url_data.get("thumbnail")) if x)
        else:
            topic_thumb = batch_thumb or url_data.get("thumbnail") or None
            topic_fallback_thumbs = tuple(x for x in (url_data.get("thumbnail"),) if x and x != topic_thumb)
    else:
        target_thread_id = None
        topic_thumb = None
        topic_fallback_thumbs = ()
        _is_auto_thumb = is_auto_thumb_mode(thumb)
        gen_title, gen_badge = split_topic_title_and_badge(forum_title, subjectname) if _is_auto_thumb else ("", "")
    ts_str = await _maybe_await(helper.convert_timestamp(timestamp)) if timestamp else "N/A"
    display_topic = forum_title if forum_title and forum_title != "General" else topicname
    folder_path = _build_folder_path(subjectname, topicname, chapter_name, forum_title)
    seq_num = counters.get("processed", 0) or (counters.get("video", 0) + counters.get("pdf", 0) + 1)
    title_key = _build_item_title_key(raw_name, file_type)
    owner_uid = (
        url_data.get("user_id")
        or ACTIVE_BATCHES.get(str(course_id).strip(), {}).get("user_id")
        or getattr(Config, "ADMIN_ID", "")
    )
    user_handle = await _resolve_user_handle(bot, owner_uid)
    video_caption, pdf_caption, quiz_caption = _format_item_captions(
        style_key,
        raw_name,
        course_name,
        subjectname,
        display_topic,
        ts_str,
        credit,
        file_seq_id=seq_num,
        question_count=url_data.get("question_count", 0),
        raw_ts=timestamp,
        user_handle=user_handle,
        folder_path=folder_path,
    )

    fail_reason = "Unknown error"
    url_refreshed_once = False
    video_url_refresh_count = 0
    failed_url_counts: dict[str, int] = {}
    same_url_cooldowns_done: dict[str, int] = {}

    for attempt in range(1, max_retries + 2):
        if is_batch_stopped(course_id):
            return False

        url = url_data.get("url", "")
        primary_url = url.split("||")[0].strip() if url else ""

        is_bad, bad_reason = _is_broken_or_error_url(url)
        log_cache_rescued = False
        if is_bad and (use_log_cache or url_data.get("_force_log_forward")):
            cached_log_id = await db_instance.get_msg_id(
                url_data.get("_log_cache_url") or primary_url
            )
            if cached_log_id:
                LOGGER.info(
                    f"[Bad URL Log-Cache Rescue] {name} | forwarding log-group copy instead of failing broken URL"
                )
                is_bad = False
                log_cache_rescued = True
        if is_bad:
            fail_reason = bad_reason
            if attempt <= max_retries:
                backoff_s = 3 * attempt
                if progress_cb:
                    await progress_cb(f"🔄 <b>Invalid URL, Auto-Retrying ({attempt}/{max_retries}) in {backoff_s}s...</b>")
                await asyncio.sleep(backoff_s)
                if file_type == "video" and not url_refreshed_once:
                    url_data["url"] = await _refresh_video_url(url_data)
                    url_refreshed_once = True
                    video_url_refresh_count += 1
                continue
            counters["failed"] += 1
            await _notify_failed_file(
                bot,
                course_id,
                name,
                reason=fail_reason,
                url_preview=str(url),
                silent_on_reupload=force_reupload,
                log_forum_id=log_forum_id,
                course_name=course_name,
                subject_name=subjectname,
                topic_name=display_topic,
            )
            return False

        if (
            not force_reupload
            and not log_cache_rescued
            and not url_data.get("_force_log_forward")
            and await db_instance.is_file_uploaded(course_id, primary_url)
        ):
            return True

        thumb_ids: list[int] = []
        if target_thread_id and not scheduled:
            await _ensure_topic_thumbnail(
                bot,
                chat_id,
                target_thread_id,
                topic_thumb,
                course_name,
                course_id,
                out_msg_id=thumb_ids,
                fallback_thumbs=topic_fallback_thumbs,
            )

        hdr_ids: list[int] = []
        await _ensure_topic_header_text(
            bot,
            chat_id,
            course_name,
            forum_title,
            subject_name=subjectname,
            forum_id=target_thread_id,
            course_id=course_id,
            scheduled=scheduled,
            scheduled_posted_keys=scheduled_posted_keys,
            out_msg_id=hdr_ids,
        )
        _thumb_low_hdr = str(thumb or "").strip().lower()
        _subtopic_thumb_val = ""
        if _thumb_low_hdr in {"off", "__off__", "without"}:
            _subtopic_thumb_val = ""
        elif _is_auto_thumb:
            _inner_sub = _extract_inner_subtopic_name(forum_title, subjectname, topicname)
            if _inner_sub:
                _subtopic_thumb_val = (
                    await asyncio.to_thread(
                        generate_topic_thumbnail,
                        _inner_sub,
                        subjectname,
                        badge=(gen_title or subjectname)[:28],
                        for_video_thumb=False,
                    )
                    or ""
                )
        else:
            _subtopic_thumb_val = str(url_data.get("subtopicThumbnail") or "").strip()
        await _ensure_inner_subtopic_header(
            bot,
            chat_id,
            course_name,
            forum_title,
            subject_name=subjectname,
            topic_name=topicname,
            forum_id=target_thread_id,
            course_id=course_id,
            subtopic_thumb=_subtopic_thumb_val,
            out_msg_id=hdr_ids,
        )
        first_topic_mid = min([int(m) for m in (thumb_ids + hdr_ids) if m and int(m) > 0], default=0)
        if first_topic_mid > 0 or (target_thread_id and int(target_thread_id) > 1):
            await _record_batch_topic_safe(
                course_id,
                chat_id,
                forum_title,
                forum_id=target_thread_id or 0,
                first_msg_id=first_topic_mid,
            )

        success = False
        if use_log_cache or url_data.get("_force_log_forward"):
            log_lookup_url = url_data.get("_log_cache_url") or primary_url
            doc_caption = quiz_caption if file_type == "quiz_html" else pdf_caption
            success = await logdb.check_and_send_from_db(
                bot,
                log_lookup_url,
                int(chat_id),
                video_caption,
                doc_caption,
                counters["pdf"],
                counters["video"],
                target_thread_id,
                is_pdf=(file_type in ("pdf", "quiz_html")),
            )
        if (
            not success
            and file_type == "video"
            and (url_data.get("_force_log_forward") or log_cache_rescued)
            and not url_refreshed_once
        ):
            # Log-group copy is gone/deleted: never fall through with an unsigned/canonical
            # URL that was only kept for cache lookup. Resolve a fresh playable URL first.
            url_data.pop("_force_log_forward", None)
            url_data.pop("_log_cache_url", None)
            refreshed = (await _refresh_video_url(url_data)) or ""
            url_refreshed_once = True
            video_url_refresh_count += 1
            if refreshed and refreshed != url_data.get("url", ""):
                url_data["url"] = refreshed
                url = refreshed
                primary_url = refreshed.split("||")[0].strip()
                LOGGER.info(
                    f"[Log-Cache Miss -> Fresh URL] {name} | log copy unavailable, "
                    f"resolved fresh URL before download"
                )
            else:
                LOGGER.warning(
                    f"[Log-Cache Miss] {name} | log copy unavailable; "
                    f"URL refresh returned no different URL"
                )
        if success:
            copied_mid = getattr(success, "id", None)
            if copied_mid:
                url_data["_uploaded_msg_id"] = int(copied_mid)
            await db_instance.mark_file_uploaded(
                course_id,
                primary_url,
                chat_id,
                forum_id=target_thread_id,
                group_msg_id=copied_mid,
                title_key=title_key,
                file_seq_id=seq_num,
            )
            if file_type in ("pdf", "quiz_html"):
                counters["pdf"] += 1
            else:
                counters["video"] += 1
            await asyncio.sleep(0.8)
            return True

        # 1. VIDEO UPLOAD
        if file_type == "video":
            yt_video_id = await _maybe_await(helper.get_youtube_video_id(primary_url))
            if yt_video_id:
                if is_batch_stopped(course_id):
                    return False
                from constant.buttom import send_ui_message, yt_keyboard
                kb = yt_keyboard(
                    f"https://www.youtube.com/watch?v={yt_video_id}",
                    f"https://www.youtube.com/watch?v={yt_video_id}"
                )
                yt_text = (
                    f"{msg.YT_VIDEO_CAPTION}\n\n"
                    f"<blockquote>📖 <b>Subject:</b> {html.escape(subjectname)}\n"
                    f"📂 <b>Topic:</b> {html.escape(display_topic)}\n"
                    f"📁 <b>Folder:</b> {html.escape(folder_path)}\n"
                    f"📌 <b>Title:</b> <b>{html.escape(name)}</b></blockquote>"
                )
                sent_msg = await send_ui_message(
                    bot,
                    int(chat_id),
                    yt_text,
                    reply_markup=kb,
                    message_thread_id=int(target_thread_id) if (target_thread_id and int(target_thread_id) > 1) else None,
                )
                url_data["_uploaded_msg_id"] = int(sent_msg.id)
                await db_instance.save_msg_id(primary_url, sent_msg.id, course_id=course_id)
                await db_instance.mark_file_uploaded(
                    course_id,
                    primary_url,
                    chat_id,
                    forum_id=target_thread_id,
                    group_msg_id=sent_msg.id,
                    title_key=title_key,
                    file_seq_id=seq_num,
                )
                counters["video"] += 1
                await asyncio.sleep(1.0)
                return True

            if progress_cb:
                retry_tag = f" (Retry {attempt - 1}/{max_retries})" if attempt > 1 else ""
                await progress_cb(f"⬇️ <b>Video{retry_tag}:</b> [{_make_file_bar(0)}] <b>0.0%</b>")

            try:
                dl_err_meta: dict = {}
                filename = await helper.download_video(
                    url,
                    name,
                    save_dir,
                    credit,
                    progress_cb=progress_cb,
                    resolution=resolution,
                    api_base=url_data.get("api_base", ""),
                    cookie=url_data.get("cookie", ""),
                    error_out=dl_err_meta,
                    player_token=url_data.get("video_player_token", ""),
                    player_hls_key=url_data.get("hls_key", ""),
                )
                if is_batch_stopped(course_id):
                    return False
                if filename and os.path.exists(filename) and os.path.getsize(filename) > 0:
                    if progress_cb:
                        await progress_cb(
                            f"⬆️ <b>Uploading:</b> [{_make_file_bar(0)}] <b>0.0%</b> • <code>{helper._format_bytes(os.path.getsize(filename))}</code>"
                        )
                    _thumb_lower = str(thumb or "").strip().lower()
                    _app_vthumb = str(url_data.get("thumbnail") or "").strip()
                    if _app_vthumb.lower() in {"", "no", "none", "null", "0"}:
                        _app_vthumb = ""
                    if _thumb_lower in {"off", "__off__", "without"}:
                        effective_video_thumb = "__OFF__"
                        video_fallback_thumbs = ()
                    elif _is_auto_thumb:
                        _vid_title = clean_video_thumb_title(raw_name or name, credit=credit) or gen_title
                        _vid_badge = (gen_title or subjectname).strip()[:28]
                        if _vid_badge.casefold() in ("general", _vid_title.casefold()):
                            _vid_badge = ""
                        v_auto = await asyncio.to_thread(
                            generate_topic_thumbnail,
                            _vid_title,
                            f"{gen_title} {subjectname}".strip(),
                            badge=_vid_badge,
                            for_video_thumb=True,
                        )
                        if v_auto:
                            effective_video_thumb = f"autothumb:{v_auto}"
                            video_fallback_thumbs = (_app_vthumb,) if _app_vthumb else ()
                        else:
                            effective_video_thumb = _app_vthumb or None
                            video_fallback_thumbs = ()
                    elif _thumb_lower not in {"", "no", "none", "null"}:
                        effective_video_thumb = thumb
                        video_fallback_thumbs = (_app_vthumb,) if _app_vthumb else ()
                    else:
                        # Use ONLY the video's own app thumbnail (never topic/batch thumbnail); else ffmpeg video frame.
                        effective_video_thumb = _app_vthumb or None
                        video_fallback_thumbs = ()
                    if is_batch_stopped(course_id):
                        raise asyncio.CancelledError
                    sent_msg = await helper.send_vid(
                        bot,
                        primary_url,
                        video_caption,
                        filename,
                        name,
                        int(chat_id),
                        target_thread_id,
                        effective_video_thumb,
                        progress_cb=progress_cb,
                        log_forum_id=log_forum_id,
                        course_id=course_id,
                        fallback_thumbs=video_fallback_thumbs,
                    )
                    if sent_msg:
                        url_data["_uploaded_msg_id"] = int(sent_msg.id)
                        await db_instance.mark_file_uploaded(
                            course_id,
                            primary_url,
                            chat_id,
                            forum_id=target_thread_id,
                            group_msg_id=sent_msg.id,
                            title_key=title_key,
                            file_seq_id=seq_num,
                        )
                        counters["video"] += 1
                        return True
                    fail_reason = "Telegram video upload returned None"
                else:
                    detail = str(dl_err_meta.get("error") or "").strip()
                    fail_reason = detail if detail else "download_video returned empty or missing file"
            except RateLimitError:
                raise
            except Exception as ve:
                fail_reason = f"{type(ve).__name__}: {ve}"
                if "429" in fail_reason or "Too Many Requests" in fail_reason:
                    break

            if attempt <= max_retries and not is_batch_stopped(course_id):
                failed_sig = _video_url_sig(primary_url)
                same_url_fails = failed_url_counts.get(failed_sig, 0) + 1
                failed_url_counts[failed_sig] = same_url_fails
                if _is_permanent_video_fail_reason(fail_reason):
                    if video_url_refresh_count < MAX_VIDEO_URL_REFRESHES:
                        old_url_val = str(url_data.get("url", ""))
                        refreshed = (await _refresh_video_url(url_data)) or ""
                        video_url_refresh_count += 1
                        if refreshed and refreshed != old_url_val:
                            url_data["url"] = refreshed
                            url_refreshed_once = True
                            new_sig = _video_url_sig(refreshed.split("||")[0].strip())
                            if new_sig and new_sig != failed_sig:
                                failed_url_counts[new_sig] = 0
                            LOGGER.info(
                                f"[Permanent Fail -> Fresh URL] {name} | {fail_reason[:110]} | "
                                f"refresh#{video_url_refresh_count} got different URL, retrying"
                            )
                            if progress_cb:
                                await progress_cb("🔄 <b>Fresh URL mila — retrying download...</b>")
                            continue
                    LOGGER.warning(
                        f"[Permanent Fail Fast-Skip] {name} | {fail_reason[:130]} | "
                        f"no different URL available (refresh#{video_url_refresh_count}) -> skipping retries"
                    )
                    break
                need_fresh_after_cooldown = (
                    same_url_fails >= 2
                    and same_url_cooldowns_done.get(failed_sig, 0) < 1
                    and video_url_refresh_count < MAX_VIDEO_URL_REFRESHES
                )
                if need_fresh_after_cooldown:
                    same_url_cooldowns_done[failed_sig] = same_url_cooldowns_done.get(failed_sig, 0) + 1
                    wait_s = SAME_URL_RETRY_COOLDOWN
                    LOGGER.warning(
                        f"[Same URL Retry Cooldown] {name} | same URL failed {same_url_fails}x -> "
                        f"waiting {wait_s:.0f}s before refreshing URL"
                    )
                    if progress_cb:
                        await progress_cb(
                            f"⏳ <b>Same URL failed {same_url_fails}x — waiting {int(wait_s)}s, "
                            f"phir fresh URL try karega...</b>"
                        )
                    await asyncio.sleep(wait_s)
                else:
                    backoff_s = 3 * attempt
                    if progress_cb:
                        await progress_cb(f"🔄 <b>Auto-Retrying Video ({attempt}/{max_retries}) in {backoff_s}s...</b>")
                    await asyncio.sleep(backoff_s)

                if video_url_refresh_count < MAX_VIDEO_URL_REFRESHES and not is_batch_stopped(course_id):
                    old_url_val = str(url_data.get("url", ""))
                    refreshed = (await _refresh_video_url(url_data)) or ""
                    if refreshed and refreshed != old_url_val:
                        url_data["url"] = refreshed
                        url_refreshed_once = True
                        video_url_refresh_count += 1
                        new_sig = _video_url_sig(refreshed.split("||")[0].strip())
                        if new_sig and new_sig != failed_sig:
                            failed_url_counts[new_sig] = 0
                        LOGGER.info(
                            f"[URL Refreshed For Retry] {name} | refresh#{video_url_refresh_count} -> new URL ready"
                        )
                    elif refreshed:
                        # API ne wahi URL lautaya; cooldown ke baad phir refresh try hoga.
                        url_refreshed_once = True
                        video_url_refresh_count += 1
                        LOGGER.warning(
                            f"[URL Refresh Same] {name} | API returned same URL after refresh#{video_url_refresh_count}"
                        )
                    else:
                        LOGGER.warning(
                            f"[URL Refresh Empty] {name} | could not fetch a fresh URL; retrying current URL"
                        )
                continue

        # 2. PDF UPLOAD
        elif file_type == "pdf":
            pdf_path = os.path.join(save_dir, f"{name}.pdf")
            if not url_refreshed_once and _is_signed_url_expired(primary_url):
                fresh_pdf = await _refresh_pdf_url(url_data)
                if fresh_pdf:
                    url_data["url"] = fresh_pdf
                    primary_url = fresh_pdf.split("||")[0].strip()
                url_refreshed_once = True
            if progress_cb:
                retry_tag = f" (Retry {attempt - 1}/{max_retries})" if attempt > 1 else ""
                await progress_cb(f"⬇️ <b>PDF{retry_tag}:</b> [{_make_file_bar(0)}] <b>0.0%</b>")
            try:
                ok, err_msg = await _download_pdf_with_headers(primary_url, pdf_path, url_data, progress_cb=progress_cb)
                if is_batch_stopped(course_id):
                    return False
                if ok and os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 0:
                    last_pdf_up = [0.0]

                    async def _pdf_up_progress(cur, tot):
                        # Check every Telegram progress event, not only when editing the status card.
                        if is_batch_stopped(course_id):
                            raise asyncio.CancelledError
                        now = time.time()
                        if progress_cb and (now - last_pdf_up[0] >= 6.0 or cur == tot):
                            last_pdf_up[0] = now
                            pct = (cur / tot * 100) if tot else 0
                            bar = _make_file_bar(pct)
                            await progress_cb(
                                f"⬆️ <b>Uploading PDF:</b> [{bar}] <b>{pct:.1f}%</b> • <code>{helper._format_bytes(cur)}/{helper._format_bytes(tot)}</code>"
                            )

                    pdf_send_kwargs = dict(
                        chat_id=int(chat_id),
                        document=pdf_path,
                        caption=pdf_caption,
                        file_name=f"{name}.pdf",
                        progress=_pdf_up_progress,
                    )
                    if target_thread_id and int(target_thread_id) > 1:
                        pdf_send_kwargs["message_thread_id"] = int(target_thread_id)
                    if is_batch_stopped(course_id):
                        raise asyncio.CancelledError
                    prog = await bot.send_document(**pdf_send_kwargs)
                    await _copy_to_log_group(bot, prog, primary_url, log_forum_id, course_id=course_id)

                    url_data["_uploaded_msg_id"] = int(prog.id)
                    await db_instance.mark_file_uploaded(
                        course_id,
                        primary_url,
                        chat_id,
                        forum_id=target_thread_id,
                        group_msg_id=prog.id,
                        title_key=title_key,
                        file_seq_id=seq_num,
                    )
                    counters["pdf"] += 1
                    await asyncio.sleep(0.8)
                    return True
                else:
                    fail_reason = err_msg or "PDF link invalid or empty file"
            except RateLimitError:
                raise
            except Exception as e:
                fail_reason = f"{type(e).__name__}: {e}"
                LOGGER.error(f"PDF upload error ({name}): {e}")
            finally:
                try:
                    if os.path.exists(pdf_path):
                        os.remove(pdf_path)
                except Exception:
                    pass

            if attempt <= max_retries and not is_batch_stopped(course_id):
                backoff_s = 3 * attempt
                if progress_cb:
                    await progress_cb(f"🔄 <b>Auto-Retrying PDF ({attempt}/{max_retries}) in {backoff_s}s...</b>")
                await asyncio.sleep(backoff_s)
                if not url_refreshed_once:
                    url_data["url"] = await _refresh_pdf_url(url_data)
                    url_refreshed_once = True
                continue

        # 3. QUIZ HTML UPLOAD
        elif file_type == "quiz_html":
            os.makedirs(save_dir, exist_ok=True)
            html_path = os.path.join(save_dir, f"{name}.html")
            html_body = url_data.get("html_content", "")
            if not html_body:
                fail_reason = "Quiz HTML content was empty"
                break

            try:
                with open(html_path, "w", encoding="utf-8") as hf:
                    hf.write(html_body)

                if is_batch_stopped(course_id):
                    raise asyncio.CancelledError
                if progress_cb:
                    await progress_cb(f"⬆️ <b>Uploading Quiz (.html):</b> [{_make_file_bar(0)}] <b>0%</b>")

                async def _quiz_upload_progress(cur, tot):
                    if is_batch_stopped(course_id):
                        raise asyncio.CancelledError
                    if progress_cb:
                        pct = (cur / tot * 100) if tot else 0
                        await progress_cb(
                            f"⬆️ <b>Uploading Quiz (.html):</b> [{_make_file_bar(pct)}] <b>{pct:.1f}%</b>"
                        )

                quiz_send_kwargs = dict(
                    chat_id=int(chat_id),
                    document=html_path,
                    caption=quiz_caption,
                    file_name=f"{name}.html",
                    progress=_quiz_upload_progress,
                )
                if target_thread_id and int(target_thread_id) > 1:
                    quiz_send_kwargs["message_thread_id"] = int(target_thread_id)
                if is_batch_stopped(course_id):
                    raise asyncio.CancelledError
                prog = await bot.send_document(**quiz_send_kwargs)
                await _copy_to_log_group(bot, prog, primary_url, log_forum_id, course_id=course_id)

                url_data["_uploaded_msg_id"] = int(prog.id)
                await db_instance.mark_file_uploaded(
                    course_id,
                    primary_url,
                    chat_id,
                    forum_id=target_thread_id,
                    group_msg_id=prog.id,
                    title_key=title_key,
                    file_seq_id=seq_num,
                )
                counters["pdf"] += 1
                await asyncio.sleep(0.8)
                return True
            except RateLimitError:
                raise
            except Exception as qe:
                fail_reason = f"{type(qe).__name__}: {qe}"
                LOGGER.error(f"Quiz HTML upload error ({name}): {qe}")
            finally:
                try:
                    if os.path.exists(html_path):
                        os.remove(html_path)
                except Exception:
                    pass

            if attempt <= max_retries and not is_batch_stopped(course_id):
                await asyncio.sleep(3 * attempt)
                continue
            break

    if not is_batch_stopped(course_id):
        counters["failed"] += 1
        await _notify_failed_file(
            bot,
            course_id,
            name,
            reason=fail_reason,
            url_preview=url_data.get("url", ""),
            silent_on_reupload=force_reupload,
            log_forum_id=log_forum_id,
            course_name=course_name,
            subject_name=subjectname,
            topic_name=display_topic,
        )
    return False


async def start_live_stream_batch(
    bot,
    course_id,
    api_base,
    token,
    userid,
    status_msg=None,
    force_reupload: bool = False,
    use_log_cache: bool = True,
    scheduled: bool = False,
):
    """
    Main Sequential Live Stream Entrypoint:
    - Processes 1 item at a time in exact app order (Rate-limit safe).
    - Single video uses 16-thread downloader + multi-connection MTProto upload for 20 MB/s+ speed.
    """
    cursor = db_instance.batches.find({"course_id": course_id})
    batches = await cursor.to_list(length=1)
    if not batches:
        cursor = db_instance.batches.find({"course_id": str(course_id)})
        batches = await cursor.to_list(length=1)
    data = batches[0] if batches else {}

    if not data:
        LOGGER.error(f"Batch not found for course_id: {course_id}")
        return

    course_name = data.get("select", "Unknown")
    save_dir = os.path.join("downloads", str(course_id))
    credit = data.get("credit", "")
    thumb = data.get("thumb", None)
    batch_thumb = data.get("batch_thumb", None)
    chat_id = data.get("group_id", "")
    user_id = data.get("user_id", "")
    resolution = str(data.get("resolution") or "best")
    subject_groups_data = data.get("subject_groups") or []
    raw_sel = list(data.get("selected_subjects") or [])
    if raw_sel:
        sel_cf = {" ".join(str(x).split()).strip().casefold() for x in raw_sel if str(x).strip()}
        for mk, (disp, _) in db_instance.normalize_subject_groups_map(subject_groups_data).items():
            if mk not in sel_cf:
                raw_sel.append(disp)
                sel_cf.add(mk)
        selected_subjects = raw_sel
    else:
        selected_subjects = None
    log_forum_id = await _get_or_create_log_batch_topic(bot, course_name, course_id)
    start_time = time.time()

    if not batch_thumb and api_base and token:
        try:
            batch_thumb = await fetch_batch_thumbnail(api_base, course_id, token, userid=str(userid or ""))
        except RateLimitError as rle:
            LOGGER.warning(f"[Pre-scan 429] Thumbnail fetch paused for batch {course_id}: {rle}")
            cooldown_msg = rate_limit_cooldown_text("🛑 RATE LIMIT (429) — PAUSED SAFELY", url_or_host=api_base)
            if status_msg:
                try:
                    await edit_progress_card(status_msg, cooldown_msg)
                except Exception:
                    pass
            return {"rate_limited": str(rle), "stopped": False, "video": 0, "pdf": 0, "failed": 0}
        if batch_thumb:
            await db_instance.update_batch_thumb(course_id, batch_thumb)

    if chat_id:
        await _sync_group_branding_for_batch(
            bot,
            course_id,
            chat_id,
            course_name,
            batch_thumb=batch_thumb,
            custom_thumb=thumb,
            batch_doc=data,
            save_dir=save_dir,
        )

    _thumb_lower = str(thumb or "").strip().lower()
    _has_custom_thumb = _thumb_lower not in {"", "no", "none", "null", "off", "__off__", "without", "auto", "__auto__", "autogen"}
    report_thumb = batch_thumb or (thumb if _has_custom_thumb else None)
    if _thumb_lower in {"off", "__off__", "without"} or is_auto_thumb_mode(thumb):
        topic_thumb = None
    elif _has_custom_thumb:
        topic_thumb = thumb
    else:
        topic_thumb = batch_thumb
    report_media_state: dict = {}
    if status_msg and getattr(status_msg, "photo", None):
        report_media_state["photo_file_id"] = status_msg.photo.file_id

    ephemeral_msgs: list = []
    if status_msg:
        ephemeral_msgs.append(status_msg)

    mode_icon = "♻️" if force_reupload else "⚡"
    mode_label = "FULL RECOVERY" if force_reupload else "LIVE STREAM"
    brand_label = _captions_mod.DEV_BRAND
    if not status_msg and chat_id:
        try:
            status_msg = await send_progress_card(
                bot,
                int(chat_id),
                f"<blockquote><b>{mode_icon} {html.escape(brand_label)} • {mode_label}</b></blockquote>\n\n"
                f"<blockquote>📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
                f"🔍 <b>Status:</b> Scanning lectures &amp; preparing queue...</blockquote>",
                photo=report_thumb,
                media_state=report_media_state,
                cache_dir=save_dir,
            )
            ephemeral_msgs.append(status_msg)
        except Exception as e:
            LOGGER.error(f"Could not send group status message: {e}")

    queue = asyncio.Queue(maxsize=2)
    stats = {
        "scanned": 0,
        "failed": 0,
        "scan_done": False,
        "rate_limited": None,
        "stopped": False,
        "_course_name": str(course_name or ""),
        "_subject_groups": subject_groups_data,
        "_default_chat_id": str(chat_id or "").strip(),
    }
    if not force_reupload:
        try:
            all_up = await db_instance.get_batch_uploaded_files(course_id)
            if all_up:
                fid_to_title: dict[tuple[str, int], str] = {}
                seen_chats = {str(d.get("chat_id") or "").strip() for d in all_up if d.get("chat_id")}
                for c_str in seen_chats:
                    for tent in await db_instance.get_batch_topic_entries(course_id, c_str):
                        tfid = int(tent.get("forum_id") or 0)
                        tname = " ".join(str(tent.get("topic_name") or "").split()).strip().casefold()
                        if tfid > 0 and tname:
                            fid_to_title[(c_str, tfid)] = tname
                url_map: dict[tuple[str, str], str] = {}
                title_map: dict[tuple[str, str, str], str] = {}
                for doc in all_up:
                    c_str = str(doc.get("chat_id") or "").strip()
                    uk = canonical_url_key(str(doc.get("url_key") or "").strip())
                    tk = str(doc.get("title_key") or "").strip()
                    fid = int(doc.get("forum_id") or 0)
                    if not (c_str and uk):
                        continue
                    url_map[(c_str, uk)] = uk
                    if tk.startswith("video:"):
                        tname_low = fid_to_title.get((c_str, fid), "")
                        if tname_low:
                            title_map[(c_str, tname_low, tk)] = uk
                if url_map or title_map:
                    stats["_uploaded_video_map"] = {"url": url_map, "title": title_map}
                    LOGGER.info(
                        f"[Scan Cache] Preloaded {len(url_map)} URL(s), {len(title_map)} topic-scoped "
                        f"video title key(s) for batch {course_id}"
                    )
        except Exception as cache_err:
            LOGGER.warning(f"[Scan Cache] Could not preload uploaded_files for {course_id}: {cache_err}")
    counters = {"video": 0, "pdf": 0, "failed": 0, "processed": 0}
    live_state = {
        "subject": "🔍 Scanning...",
        "topic": "⚙️ Initializing...",
        "title": "⏳ Initializing...",
        "action": "⏳ Waiting for queue...",
        "active_topic_id": None,
        "active_topic_key": None,
        "topic_status_msg": None,
    }
    last_render_ts = [0.0]

    batch_key = str(course_id).strip()
    STOP_FLAGS[batch_key] = False
    scheduled_posted_keys: set[str] = set()
    scheduled_added_items: list[dict] = []
    scheduled_added_by_chat: dict[str, list[dict]] = {}
    touched_chat_ids: list[str] = [str(chat_id)] if chat_id else []
    if chat_id and str(chat_id).lstrip("-").isdigit():
        CHANNEL_LAST_TOPIC.pop(f"{int(chat_id)}:{course_id}", None)
    for _, sg_gid in db_instance.normalize_subject_groups_map(data.get("subject_groups")).values():
        if str(sg_gid).lstrip("-").isdigit():
            CHANNEL_LAST_TOPIC.pop(f"{int(sg_gid)}:{course_id}", None)
    ACTIVE_BATCHES[batch_key] = {
        "name": course_name,
        "chat_id": chat_id,
        "user_id": user_id,
        "ephemeral_msgs": ephemeral_msgs,
        "live_state": live_state,
        "save_dir": save_dir,
        "runner_task": None,
    }

    def _build_progress_text() -> str:
        total_scanned = max(stats["scanned"], counters["processed"])
        overall_pct = (counters["processed"] / total_scanned * 100) if total_scanned > 0 else 0.0
        overall_bar = _make_overall_bar(overall_pct)
        elapsed_str = _format_duration(time.time() - start_time)
        scan_state = "✅ Completed" if stats["scan_done"] else f"🔍 Scanning ({stats['scanned']})"
        header_icon = "♻️" if force_reupload else "⚡"
        header_label = "FULL RECOVERY" if force_reupload else "LIVE STREAM"

        brand_label = _captions_mod.DEV_BRAND
        return (
            f"<b>{header_icon} {html.escape(brand_label)} • {header_label}</b>\n"
            f"📚 {html.escape(str(course_name)[:65])} (<code>{course_id}</code>)\n\n"
            f"📊 [{overall_bar}] <b>{overall_pct:.1f}%</b> (<code>{counters['processed']}/{total_scanned}</code>)\n"
            f"⏱️ <code>{elapsed_str}</code> • 📡 {scan_state}\n\n"
            f"<blockquote>"
            f"📖 <b>Subject:</b> {html.escape(str(live_state['subject'])[:60])}\n"
            f"📂 <b>Topic:</b> {html.escape(str(live_state['topic'])[:60])}\n"
            f"📌 <b>File:</b> <code>{html.escape(str(live_state['title']))}</code>\n"
            f"{live_state['action']}"
            f"</blockquote>\n\n"
            f"🎥 <code>{counters['video']}</code>  •  📄 <code>{counters['pdf']}</code>  •  ❌ <code>{counters['failed'] + int(stats.get('failed') or 0)}</code>"
        )

    async def render_status_card(force: bool = False):
        if stats.get("rate_limited") or is_batch_stopped(batch_key):
            return
        now = time.time()
        if not force and (now - last_render_ts[0] < 8.0):
            return
        last_render_ts[0] = now
        card_text = _build_progress_text()
        t_msg = live_state.get("topic_status_msg")

        # Edit only 1 active card per tick during streaming to halve Telegram EditMessage calls.
        if t_msg and not force:
            try:
                await edit_progress_card(t_msg, card_text)
            except Exception:
                pass
            return

        if status_msg:
            try:
                await edit_progress_card(status_msg, card_text)
            except Exception:
                pass

        if t_msg:
            try:
                await edit_progress_card(t_msg, card_text)
            except Exception:
                pass

    async def update_live_action(action_html: str):
        # Telegram upload progress callbacks continue firing while MTProto is sending.
        # Raising CancelledError here aborts the in-flight send instead of letting it finish.
        if is_batch_stopped(batch_key):
            raise asyncio.CancelledError
        live_state["action"] = action_html
        await render_status_card(force=False)

    async def producer():
        try:
            await stream_batch_apnaex_logic(
                course_id,
                api_base,
                token,
                userid,
                queue,
                stats,
                stop_check=lambda: is_batch_stopped(batch_key) or bool(stats.get("rate_limited")),
                selected_subjects=selected_subjects,
                resolution=resolution,
                subject_groups=subject_groups_data,
                bot=bot,
            )
        except RateLimitError as rle:
            stats["rate_limited"] = str(rle)
            err_card = (
                f"<blockquote><b>🛑 RATE LIMIT (429) — PAUSED SAFELY</b></blockquote>\n\n"
                f"<blockquote>📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
                f"⚠️ <b>Reason:</b> {html.escape(str(rle))}\n"
                f"⏳ <b>Retry in:</b> <code>{html.escape(rate_limit_wait_label(url_or_host=api_base))}</code>\n"
                f"✅ <b>Saved:</b> <code>{counters['video']}</code> Videos • <code>{counters['pdf']}</code> PDFs/Quizzes</blockquote>\n\n"
                f"💡 <i>Cooldown ke baad tap <b>▶️ Resume</b> in My Batches.</i>"
            )
            for target_msg in (status_msg, live_state.get("topic_status_msg")):
                if target_msg:
                    try:
                        await edit_progress_card(target_msg, err_card)
                    except Exception:
                        pass
        except Exception as e:
            LOGGER.error(f"Producer stream error: {type(e).__name__}: {e}")
            stats["failed"] = int(stats.get("failed", 0) or 0) + 1
            try:
                await _notify_failed_file(
                    bot,
                    course_id,
                    "Batch scan/producer",
                    reason=f"{type(e).__name__}: {e}",
                    url_preview="",
                    log_forum_id=log_forum_id,
                    course_name=course_name,
                )
            except Exception as alert_err:
                LOGGER.warning(f"Producer fail alert error: {alert_err}")
            await queue.put(None)

    async def _repost_bottom_card(old_msg, text: str, thread_id: int | None = None, target_chat_id=None):
        if old_msg:
            await _safe_delete_message(old_msg)
            if old_msg in ephemeral_msgs:
                ephemeral_msgs.remove(old_msg)
        new_msg = await send_progress_card(
            bot,
            int(target_chat_id or chat_id),
            text,
            photo=report_thumb,
            thread_id=thread_id,
            media_state=report_media_state,
            cache_dir=save_dir,
        )
        ephemeral_msgs.append(new_msg)
        last_render_ts[0] = time.time()
        return new_msg

    def _is_msg_already_gone_err(err_obj) -> bool:
        eu = str(err_obj or "").upper()
        return any(tok in eu for tok in ("MESSAGE_ID_INVALID", "MESSAGE_NOT_FOUND", "NOT FOUND"))

    async def _delete_stale_topic_docs(
        docs: list[dict], target_chat_id=None, unmark_on_failure: bool = False
    ) -> tuple[str, bool]:
        """Delete stale/duplicate Telegram topic messages and only unmark DB records when deleted (or missing)."""
        if not docs:
            return "", True
        mids_by_chat: dict[str, list[int]] = {}
        seen_mids: set[tuple[str, int]] = set()
        first_url_key = ""
        fallback_cid = str(target_chat_id or chat_id)
        for d in docs:
            if not first_url_key and d.get("url_key"):
                first_url_key = str(d["url_key"])
            gmid_raw = d.get("group_msg_id")
            if gmid_raw and str(gmid_raw).isdigit() and int(gmid_raw) > 0:
                gmid = int(gmid_raw)
                d_cid = str(d.get("chat_id") or fallback_cid)
                if (d_cid, gmid) not in seen_mids:
                    seen_mids.add((d_cid, gmid))
                    mids_by_chat.setdefault(d_cid, []).append(gmid)

        failed_mids: set[tuple[str, int]] = set()
        all_deleted = True
        for d_cid, del_mids in mids_by_chat.items():
            for idx in range(0, len(del_mids), 100):
                chunk = del_mids[idx : idx + 100]
                try:
                    await bot.delete_messages(int(d_cid), chunk)
                except Exception as de:
                    if not _is_msg_already_gone_err(de):
                        all_deleted = False
                        for m in chunk:
                            failed_mids.add((d_cid, m))
                    LOGGER.warning(f"Could not delete duplicate/stale messages {chunk} in {d_cid}: {de}")

        doc_ids = []
        for d in docs:
            if "_id" not in d:
                continue
            gmid_raw = d.get("group_msg_id")
            d_cid = str(d.get("chat_id") or fallback_cid)
            if not unmark_on_failure and gmid_raw and str(gmid_raw).isdigit() and (d_cid, int(gmid_raw)) in failed_mids:
                continue
            doc_ids.append(d["_id"])
        if doc_ids:
            await db_instance.unmark_uploaded_files_by_ids(doc_ids)
        return first_url_key, all_deleted

    async def _sync_existing_caption_id(
        item_doc: dict,
        existing_doc: dict,
        seq_num: int,
        title_key: str,
        forum_title: str,
        item_credit: str | None = None,
        target_chat_id=None,
    ) -> bool:
        """Edit an existing message's ID caption in-place when its sequence ID shifted (no delete/copy)."""
        ex_gmid = int(existing_doc.get("group_msg_id") or 0)
        ex_seq = int(existing_doc.get("file_seq_id") or 0)
        if ex_gmid <= 0 or ex_seq <= 0 or ex_seq == seq_num:
            return True
        clean_u = str(item_doc.get("url", "")).split("||")[0].split("?")[0].strip().lower()
        if "youtu.be" in clean_u or "youtube.com" in clean_u:
            return True

        subj = item_doc.get("subjectName", "General")
        topc = item_doc.get("topicName", "General")
        chap = item_doc.get("chapterName", "")
        raw_ts = item_doc.get("timestamp", "")
        ts_str = await _maybe_await(helper.convert_timestamp(raw_ts)) if raw_ts else "N/A"
        display_topic = forum_title if forum_title and forum_title != "General" else topc
        folder_path = _build_folder_path(subj, topc, chap, forum_title)
        owner_uid = (
            item_doc.get("user_id")
            or ACTIVE_BATCHES.get(str(course_id).strip(), {}).get("user_id")
            or getattr(Config, "ADMIN_ID", "")
        )
        user_handle = await _resolve_user_handle(bot, owner_uid)
        use_credit = credit if item_credit is None else item_credit
        v_cap, p_cap, q_cap = _format_item_captions(
            str(item_doc.get("caption_style") or "1"),
            item_doc.get("name", "Untitled"),
            course_name,
            subj,
            display_topic,
            ts_str,
            use_credit,
            file_seq_id=seq_num,
            question_count=item_doc.get("question_count", 0),
            raw_ts=raw_ts,
            user_handle=user_handle,
            folder_path=folder_path,
        )
        ftype = str(item_doc.get("type") or "video").lower()
        new_cap = q_cap if ftype == "quiz_html" else (p_cap if ftype == "pdf" else v_cap)
        try:
            await bot.edit_message_caption(chat_id=int(target_chat_id or chat_id), message_id=ex_gmid, caption=new_cap)
        except Exception as ee:
            err_up = str(ee).upper()
            if "MESSAGE_NOT_MODIFIED" not in err_up:
                LOGGER.warning(f"In-place ID caption edit failed (msg={ex_gmid}): {ee}")
                if "MESSAGE_ID_INVALID" in err_up or "MESSAGE_NOT_FOUND" in err_up or "NOT FOUND" in err_up:
                    return False
                return True
        if "_id" in existing_doc:
            await db_instance.update_uploaded_file_seq(existing_doc["_id"], seq_num, title_key=title_key)
        LOGGER.info(f"[ID-Wise Caption Updated] Batch={course_id} | msg={ex_gmid} | {ex_seq:03d} -> {seq_num:03d}")
        return True

    async def _auto_cleanup_batch_duplicates() -> int:
        """Scan tracked uploaded_files for duplicates in the same (chat_id, forum_id, title_key/url_key) and auto-delete extras."""
        if force_reupload:
            return 0
        try:
            all_docs = await db_instance.get_batch_uploaded_files(course_id)
        except Exception as de:
            LOGGER.warning(f"[Auto-Dedup Scan] Skipped for batch {course_id}: {de}")
            return 0
        if not isinstance(all_docs, list) or len(all_docs) < 2:
            return 0

        groups: dict[tuple, list[dict]] = {}
        for d in all_docs:
            if not isinstance(d, dict):
                continue
            d_chat = str(d.get("chat_id") or "").strip()
            if not d_chat:
                continue
            d_fid = int(d.get("forum_id") or 0)
            d_tkey = str(d.get("title_key") or "").strip()
            d_ukey = str(d.get("url_key") or "").strip()
            if d_tkey:
                gkey = ("t", d_chat, d_fid, d_tkey)
            elif d_ukey:
                gkey = ("u", d_chat, d_fid, d_ukey)
            else:
                continue
            groups.setdefault(gkey, []).append(d)

        removed = 0
        for g_docs in groups.values():
            if len(g_docs) < 2:
                continue
            g_docs.sort(
                key=lambda x: (
                    0 if str(x.get("group_msg_id") or "").isdigit() and int(x.get("group_msg_id") or 0) > 0 else 1,
                    int(x.get("group_msg_id") or 0) if str(x.get("group_msg_id") or "").isdigit() else 0,
                )
            )
            keep = g_docs[0]
            keep_mid = int(keep.get("group_msg_id") or 0) if str(keep.get("group_msg_id") or "").isdigit() else 0
            db_only_ids = []
            tg_extras = []
            for ex in g_docs[1:]:
                ex_mid = int(ex.get("group_msg_id") or 0) if str(ex.get("group_msg_id") or "").isdigit() else 0
                if keep_mid > 0 and ex_mid == keep_mid:
                    if "_id" in ex:
                        db_only_ids.append(ex["_id"])
                else:
                    tg_extras.append(ex)
            if db_only_ids:
                await db_instance.unmark_uploaded_files_by_ids(db_only_ids)
                removed += len(db_only_ids)
            if tg_extras:
                _, del_ok = await _delete_stale_topic_docs(tg_extras, target_chat_id=keep.get("chat_id") or chat_id)
                if del_ok:
                    removed += len(tg_extras)
        if removed:
            LOGGER.info(f"[Auto-Dedup Scan] Batch={course_id} | Removed {removed} duplicate copy(s)")
        return removed

    async def _drain_queue_after_pause():
        """Drain queued items after a pause so the producer can never block on queue.put()."""
        drained_guard = 0
        while drained_guard < 200:
            drained_guard += 1
            try:
                drained = await asyncio.wait_for(queue.get(), timeout=0.75)
            except asyncio.TimeoutError:
                if stats.get("scan_done") and queue.empty():
                    break
                continue
            try:
                if drained is None:
                    break
            finally:
                queue.task_done()

    async def consumer():
        nonlocal status_msg
        await _auto_cleanup_batch_duplicates()
        last_overlap_notice_ts = [0.0]
        overlap_notice_msg = [None]
        topic_last_kept_msg_id: dict[tuple[str, int], int] = {}
        reordered_url_keys: set[str] = set()
        reordered_title_map: dict[tuple[str, int, str], str] = {}
        seen_topic_title_keys: set[tuple[str, int, str]] = set()
        while True:
            item = await queue.get()
            if item is None or is_batch_stopped(batch_key):
                if is_batch_stopped(batch_key):
                    stats["stopped"] = True
                queue.task_done()
                break
            if stats.get("rate_limited"):
                queue.task_done()
                await _drain_queue_after_pause()
                break

            latest_doc = await db_instance.get_batch(course_id) or data
            item["caption_style"] = str(latest_doc.get("caption_style") or "1")
            item["resolution"] = str(latest_doc.get("resolution") or resolution or "best")
            item_credit = latest_doc.get("credit") if "credit" in latest_doc else credit

            subj = item.get("subjectName", "General")
            topc = item.get("topicName", "General")
            chap = item.get("chapterName", "")
            clean_sub_t = " ".join(str(subj or "").split()).strip()
            clean_topc = " ".join(str(topc or "").split()).strip()
            clean_chap = " ".join(str(chap or "").split()).strip()
            topc_root = str(topc or "").split("▸")[0].strip()
            item_name_clean = " ".join(str(item.get("name") or "").split()).strip()
            path_priority = []
            if clean_sub_t:
                for nested_tail in (clean_topc, topc_root, clean_chap, item_name_clean):
                    if nested_tail and nested_tail.casefold() != clean_sub_t.casefold():
                        cand_path = f"{clean_sub_t} ▸ {nested_tail}"
                        if cand_path not in path_priority:
                            path_priority.append(cand_path)
            path_priority_tup = tuple(path_priority)
            # Avoid letting a bare nested leaf (e.g. 'ENGLISH' inside 'Assignment Of All Chapters')
            # get hijacked by a top-level 'English' group rule.
            is_disambiguated_nested = "▸" in clean_chap or (
                bool(clean_topc) and "▸" in clean_topc and clean_sub_t.casefold() != topc_root.casefold()
            )
            route_fallbacks = (clean_chap,) if is_disambiguated_nested else (chap, topc_root)
            raw_item_chat = db_instance.resolve_subject_group(
                latest_doc.get("subject_groups"),
                subj,
                chat_id,
                fallback_names=route_fallbacks,
                priority_names=path_priority_tup,
            )
            item_chat_id = (
                int(str(raw_item_chat).strip())
                if str(raw_item_chat or "").strip().lstrip("-").isdigit()
                else chat_id
            )
            item_chat_str = str(item_chat_id)
            if item_chat_str != str(chat_id):
                LOGGER.info(
                    f"[Subject Group Route] Batch={course_id} | Subject='{subj}' | Chapter='{chap}' -> Chat={item_chat_str}"
                )
            if item_chat_str not in touched_chat_ids:
                touched_chat_ids.append(item_chat_str)

            forum_title = _resolve_forum_topic_title(subj, topc, chap)
            is_forum_chat = await _chat_supports_topics(bot, item_chat_id)
            forum_id = await _get_or_create_forum_topic(bot, item_chat_id, forum_title) if is_forum_chat else None

            topic_scope_id = int(forum_id) if (forum_id and int(forum_id) > 1) else 0
            topic_scope_key = (item_chat_str, topic_scope_id)
            clean_url_key = canonical_url_key(item.get("url", ""))
            item_title_key = _build_item_title_key(item.get("name", ""), item.get("type", "video"))
            next_seq_num = counters["processed"] + 1
            title_pair = (item_chat_str, topic_scope_id, item_title_key)
            first_seen_title = bool(item_title_key and title_pair not in seen_topic_title_keys)
            if item_title_key:
                seen_topic_title_keys.add(title_pair)

            existing_up = None
            item_force_reupload = force_reupload
            is_reordered_item = bool(
                (clean_url_key and clean_url_key in reordered_url_keys)
                or (item_title_key and title_pair in reordered_title_map)
            )
            if is_reordered_item:
                item["_force_log_forward"] = True
                if clean_url_key and clean_url_key in reordered_url_keys:
                    reordered_url_keys.discard(clean_url_key)
                else:
                    old_log_u = reordered_title_map.get(title_pair, "")
                    if old_log_u:
                        item["_log_cache_url"] = old_log_u
                reordered_title_map.pop(title_pair, None)
            else:
                if clean_url_key:
                    existing_up = await db_instance.get_uploaded_file(course_id, clean_url_key)

                # If item was previously uploaded to a DIFFERENT group (subject routed elsewhere), forward it into new target without deleting old copy
                if (
                    existing_up is not None
                    and str(existing_up.get("chat_id") or "")
                    and str(existing_up.get("chat_id")) != item_chat_str
                ):
                    item["_force_log_forward"] = True
                    item_force_reupload = True
                    existing_up = None

                # A scan-cache URL lookup is chat-wide, but uploads are topic-scoped. If the
                # cached URL belongs to another topic (same title reused in a new chapter),
                # do not skip it: clear it so the fresh URL is resolved and uploaded here.
                if (
                    existing_up is not None
                    and item.get("_needs_url_resolve")
                    and int(existing_up.get("forum_id") or 0) != topic_scope_id
                ):
                    cached_log_url = str(existing_up.get("url_key") or clean_url_key or "")
                    cached_log_msg = (
                        await db_instance.get_msg_id(cached_log_url) if cached_log_url else None
                    )
                    if cached_log_msg:
                        item["_force_log_forward"] = True
                        item["_log_cache_url"] = cached_log_url
                        item.pop("_needs_url_resolve", None)
                        LOGGER.info(
                            f"[Scan Cache Topic Mismatch] Batch={course_id} | Chat={item_chat_id} | "
                            f"cached_topic={int(existing_up.get('forum_id') or 0)} current_topic={topic_scope_id} "
                            f"— log copy found, forwarding into current topic instead of re-downloading"
                        )
                    else:
                        LOGGER.info(
                            f"[Scan Cache Topic Mismatch] Batch={course_id} | Chat={item_chat_id} | "
                            f"cached_topic={int(existing_up.get('forum_id') or 0)} current_topic={topic_scope_id} "
                            f"— resolving fresh URL instead of skipping"
                        )
                    existing_up = None

                # Look for duplicates / same file in the same topic (by title_key or URL)
                title_matches = []
                if first_seen_title:
                    title_matches = await db_instance.find_uploaded_files_by_title(
                        course_id, item_chat_id, topic_scope_id, item_title_key
                    )

                same_topic_docs = []
                seen_doc_keys = set()
                for cand_doc in list(title_matches) + ([existing_up] if existing_up else []):
                    if not isinstance(cand_doc, dict):
                        continue
                    c_chat = str(cand_doc.get("chat_id") or item_chat_str)
                    c_fid = int(cand_doc.get("forum_id") or 0)
                    if c_chat != item_chat_str or c_fid != topic_scope_id:
                        continue
                    dk = cand_doc.get("_id") or (cand_doc.get("url_key"), cand_doc.get("group_msg_id"))
                    if dk not in seen_doc_keys:
                        seen_doc_keys.add(dk)
                        same_topic_docs.append(cand_doc)
                same_topic_docs.sort(key=lambda d: int(d.get("group_msg_id") or 0))

                if force_reupload:
                    if same_topic_docs:
                        await _delete_stale_topic_docs(
                            same_topic_docs, target_chat_id=item_chat_id, unmark_on_failure=True
                        )
                        LOGGER.info(
                            f"[Reupload Dedup] Batch={course_id} | Chat={item_chat_id} | Topic={topic_scope_id} | Removed {len(same_topic_docs)} old msg(s) for '{item.get('name', '')[:40]}'"
                        )
                    existing_up = None
                elif existing_up is None and same_topic_docs:
                    # Same file found in topic under a different URL -> delete old & replace ONLY if Telegram delete succeeded
                    _, del_ok = await _delete_stale_topic_docs(same_topic_docs, target_chat_id=item_chat_id)
                    if del_ok:
                        LOGGER.info(
                            f"[Topic Duplicate Replace] Batch={course_id} | Chat={item_chat_id} | Topic={topic_scope_id} | Replaced {len(same_topic_docs)} stale copy(s) for '{item.get('name', '')[:40]}'"
                        )
                    else:
                        existing_up = same_topic_docs[-1]
                        LOGGER.warning(
                            f"[Duplicate Skip] Batch={course_id} | Chat={item_chat_id} | Topic={topic_scope_id} | Delete forbidden/failed — keeping existing copy for '{item.get('name', '')[:40]}'"
                        )
                elif existing_up is not None:
                    ex_gmid = int(existing_up.get("group_msg_id") or 0)
                    ex_fid = int(existing_up.get("forum_id") or 0)
                    last_kept = topic_last_kept_msg_id.get(topic_scope_key, 0)
                    out_of_order = bool(ex_fid == topic_scope_id and ex_gmid > 0 and last_kept > 0 and ex_gmid < last_kept)
                    if out_of_order:
                        old_u, del_ok = await _delete_stale_topic_docs(same_topic_docs or [existing_up], target_chat_id=item_chat_id)
                        if del_ok:
                            item["_force_log_forward"] = True
                            if old_u:
                                item["_log_cache_url"] = old_u
                            LOGGER.info(
                                f"[Resume Sequence Fix] Batch={course_id} | Chat={item_chat_id} | Topic={topic_scope_id} | Deleted out-of-order msg(s) (gmid={ex_gmid} < {last_kept}) for '{item.get('name', '')[:40]}'"
                            )
                            existing_up = None
                        else:
                            LOGGER.warning(
                                f"[Duplicate Skip] Batch={course_id} | Chat={item_chat_id} | Topic={topic_scope_id} | Cannot delete out-of-order msg={ex_gmid} — skipping re-upload to prevent duplicate"
                            )
                    else:
                        if len(same_topic_docs) > 1:
                            ex_id = existing_up.get("_id")
                            ex_mid = int(existing_up.get("group_msg_id") or 0) if str(existing_up.get("group_msg_id") or "").isdigit() else 0
                            extras = [d for d in same_topic_docs if d.get("_id") != ex_id]
                            if not extras:
                                extras = same_topic_docs[:-1]
                            db_only_dup_ids = [
                                d["_id"] for d in extras
                                if "_id" in d and ex_mid > 0 and str(d.get("group_msg_id") or "").isdigit() and int(d.get("group_msg_id") or 0) == ex_mid
                            ]
                            tg_dup_extras = [
                                d for d in extras
                                if not (ex_mid > 0 and str(d.get("group_msg_id") or "").isdigit() and int(d.get("group_msg_id") or 0) == ex_mid)
                            ]
                            if db_only_dup_ids:
                                await db_instance.unmark_uploaded_files_by_ids(db_only_dup_ids)
                            if tg_dup_extras:
                                _, ex_del_ok = await _delete_stale_topic_docs(tg_dup_extras, target_chat_id=item_chat_id)
                                if ex_del_ok:
                                    LOGGER.info(
                                        f"[Resume Dedup] Batch={course_id} | Chat={item_chat_id} | Topic={topic_scope_id} | Deleted {len(tg_dup_extras)} duplicate copy(s) for '{item.get('name', '')[:40]}'"
                                    )
                        synced = await _sync_existing_caption_id(
                            item, existing_up, next_seq_num, item_title_key, forum_title,
                            item_credit=item_credit, target_chat_id=item_chat_id,
                        )
                        if not synced:
                            old_u, del_ok = await _delete_stale_topic_docs([existing_up], target_chat_id=item_chat_id)
                            if del_ok:
                                item["_force_log_forward"] = True
                                if old_u:
                                    item["_log_cache_url"] = old_u
                                existing_up = None

            already_done = bool(not item_force_reupload and not is_reordered_item and existing_up)

            if forum_id and not already_done and topic_scope_key != live_state.get("active_topic_key"):
                old_t_msg = live_state.get("topic_status_msg")
                live_state["active_topic_id"] = forum_id
                live_state["active_topic_key"] = topic_scope_key
                live_state["topic_status_msg"] = None
                try:
                    live_state["topic_status_msg"] = await _repost_bottom_card(
                        old_t_msg, _build_progress_text(), thread_id=int(forum_id), target_chat_id=item_chat_id
                    )
                except Exception as te:
                    LOGGER.warning(f"Could not post progress msg in topic {forum_id} ({item_chat_id}): {te}")

            counters["processed"] += 1
            live_state["subject"] = subj
            live_state["topic"] = topc
            live_state["title"] = item.get("name", "Untitled")[:50]
            live_state["action"] = (
                "⏭️ Already uploaded, checking next..."
                if already_done
                else "🔍 Checking cache / preparing..."
            )
            await render_status_card(force=False)

            prev_uploaded_total = counters["video"] + counters["pdf"]
            if existing_up:
                ex_gmid = int(existing_up.get("group_msg_id") or 0)
                ex_fid = int(existing_up.get("forum_id") or 0)
                if ex_gmid > 0 and ex_fid == topic_scope_id:
                    topic_last_kept_msg_id[topic_scope_key] = max(
                        topic_last_kept_msg_id.get(topic_scope_key, 0), ex_gmid
                    )
                await _record_batch_topic_safe(
                    course_id,
                    item_chat_id,
                    forum_title,
                    forum_id=topic_scope_id,
                    first_msg_id=ex_gmid if (ex_gmid > 0 and ex_fid == topic_scope_id) else 0,
                )

            rate_limit_hit = None
            turn_id = ""
            turn_acquired = False
            turn_aborted = False
            try:
                if not already_done:
                    turn_id = f"{batch_key}:{uuid.uuid4().hex[:6]}"

                    async def _on_media_wait(active_name: str, pos: int):
                        live_state["action"] = (
                            f"⏳ <b>Waiting turn (#{pos}):</b> "
                            f"<i>{html.escape(str(active_name)[:40])}</i> running..."
                        )
                        await render_status_card(force=False)
                        now_w = time.time()
                        if now_w - last_overlap_notice_ts[0] >= 600.0:
                            last_overlap_notice_ts[0] = now_w
                            try:
                                send_kw = {}
                                if forum_id and int(forum_id) > 1:
                                    send_kw["message_thread_id"] = int(forum_id)
                                nm = await bot.send_message(
                                    int(item_chat_id),
                                    _format_overlap_wait_notice(course_name, course_id, active_name),
                                    **send_kw,
                                )
                                overlap_notice_msg[0] = nm
                                ephemeral_msgs.append(nm)
                            except Exception as nw_err:
                                LOGGER.warning(f"[Overlap Notice] Could not send wait notice: {nw_err}")

                    turn_acquired = await _acquire_media_turn(
                        turn_id,
                        course_name,
                        stop_check=lambda: is_batch_stopped(batch_key) or bool(stats.get("rate_limited")),
                        on_wait=_on_media_wait,
                    )
                    if not turn_acquired:
                        if is_batch_stopped(batch_key):
                            stats["stopped"] = True
                        turn_aborted = True
                    else:
                        if overlap_notice_msg[0] is not None:
                            old_nm = overlap_notice_msg[0]
                            overlap_notice_msg[0] = None
                            await _safe_delete_message(old_nm)
                            if old_nm in ephemeral_msgs:
                                ephemeral_msgs.remove(old_nm)

                        if item.get("_needs_url_resolve"):
                            live_state["action"] = "🔄 Resolving stream URL..."
                            resolved_u = await _refresh_video_url(item)
                            if resolved_u:
                                item["url"] = resolved_u
                                item.pop("_needs_url_resolve", None)
                        await process_single_item(
                            bot=bot,
                            course_id=course_id,
                            course_name=course_name,
                            url_data=item,
                            save_dir=save_dir,
                            credit=item_credit,
                            thumb=thumb,
                            chat_id=item_chat_id,
                            counters=counters,
                            max_retries=DEFAULT_MAX_RETRIES,
                            progress_cb=update_live_action,
                            forum_id=forum_id,
                            force_reupload=item_force_reupload,
                            log_forum_id=log_forum_id,
                            use_log_cache=use_log_cache,
                            scheduled=scheduled,
                            scheduled_posted_keys=scheduled_posted_keys,
                            batch_thumb=batch_thumb,
                        )
            except RateLimitError as rle:
                rate_limit_hit = rle
                stats["rate_limited"] = str(rle)
                LOGGER.warning(f"[Consumer 429] Batch={course_id} paused: {rle}")
            except Exception as e:
                LOGGER.error(f"Consumer item error: {type(e).__name__}: {e}")
                counters["failed"] += 1
                try:
                    await _notify_failed_file(
                        bot,
                        course_id,
                        item.get("name", "Untitled"),
                        reason=f"Consumer error: {type(e).__name__}: {e}",
                        url_preview=item.get("url", ""),
                        log_forum_id=log_forum_id,
                        course_name=course_name,
                        subject_name=item.get("subjectName", ""),
                        topic_name=item.get("topicName", ""),
                    )
                except Exception as alert_err:
                    LOGGER.warning(f"Consumer fail alert error: {alert_err}")
            finally:
                if turn_acquired and turn_id:
                    await _release_media_turn(turn_id)
                queue.task_done()

            if turn_aborted:
                await _drain_queue_after_pause()
                break

            if rate_limit_hit is not None:
                await _drain_queue_after_pause()
                pause_card = (
                    f"<blockquote><b>🛑 RATE LIMIT (429) — PAUSED SAFELY</b></blockquote>\n\n"
                    f"<blockquote>📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
                    f"⚠️ <b>Reason:</b> {html.escape(str(rate_limit_hit))}\n"
                    f"⏳ <b>Retry in:</b> <code>{html.escape(rate_limit_wait_label(url_or_host=api_base))}</code>\n"
                    f"✅ <b>Saved:</b> <code>{counters['video']}</code> Videos • <code>{counters['pdf']}</code> PDFs/Quizzes</blockquote>\n\n"
                    f"💡 <i>Cooldown khatam hone ke baad My Batches se <b>▶️ Resume</b> karein.</i>"
                )
                for target_msg in (status_msg, live_state.get("topic_status_msg")):
                    if target_msg:
                        try:
                            await edit_progress_card(target_msg, pause_card)
                        except Exception:
                            pass
                break

            if is_batch_stopped(batch_key):
                stats["stopped"] = True
                break

            uploaded_now = (counters["video"] + counters["pdf"]) > prev_uploaded_total
            if uploaded_now and not stats.get("rate_limited") and not is_batch_stopped(batch_key):
                if scheduled and not is_reordered_item:
                    added_entry = {
                        "name": item.get("name", "Untitled"),
                        "type": item.get("type", "video"),
                        "topic": forum_title or topc,
                    }
                    scheduled_added_items.append(added_entry)
                    scheduled_added_by_chat.setdefault(item_chat_str, []).append(added_entry)
                new_mid = int(item.get("_uploaded_msg_id") or 0)
                await _record_batch_topic_safe(
                    course_id,
                    item_chat_id,
                    forum_title,
                    forum_id=topic_scope_id,
                    first_msg_id=new_mid,
                )
                has_log_group = bool(
                    getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
                )
                if not item_force_reupload and new_mid > 0 and has_log_group:
                    after_mid = topic_last_kept_msg_id.get(topic_scope_key, 0)
                    later_docs = await db_instance.get_topic_files_after_msg(
                        course_id, item_chat_id, topic_scope_id, after_msg_id=after_mid, before_msg_id=new_mid
                    )
                    if later_docs:
                        _, reorder_del_ok = await _delete_stale_topic_docs(later_docs, target_chat_id=item_chat_id)
                        if reorder_del_ok:
                            for d in later_docs:
                                if d.get("url_key"):
                                    reordered_url_keys.add(d["url_key"])
                                if d.get("title_key") and d.get("url_key"):
                                    reordered_title_map[(item_chat_str, topic_scope_id, d["title_key"])] = d["url_key"]
                            LOGGER.info(
                                f"[Topic Sequence Reorder] Batch={course_id} | Chat={item_chat_id} | Topic={topic_scope_id} | "
                                f"Deleted & queued {len(later_docs)} item(s) for log-forward after msg {new_mid}"
                            )
                        else:
                            LOGGER.warning(
                                f"[Topic Sequence Reorder Skipped] Batch={course_id} | Chat={item_chat_id} | Topic={topic_scope_id} | "
                                f"Delete forbidden/failed — skipping re-forward to prevent duplicates"
                            )
                if new_mid > 0:
                    topic_last_kept_msg_id[topic_scope_key] = max(
                        topic_last_kept_msg_id.get(topic_scope_key, 0), new_mid
                    )

                live_state["action"] = "✅ Uploaded! Moving to next item..."
                bottom_text = _build_progress_text()
                if forum_id:
                    old_t_msg = live_state.get("topic_status_msg")
                    live_state["topic_status_msg"] = None
                    try:
                        live_state["topic_status_msg"] = await _repost_bottom_card(
                            old_t_msg, bottom_text, thread_id=int(forum_id), target_chat_id=item_chat_id
                        )
                    except Exception as te:
                        LOGGER.warning(f"Could not move progress card to bottom in topic {forum_id}: {te}")
                elif status_msg and chat_id and item_chat_str == str(chat_id):
                    old_s_msg = status_msg
                    status_msg = None
                    try:
                        status_msg = await _repost_bottom_card(old_s_msg, bottom_text, target_chat_id=chat_id)
                    except Exception as se:
                        LOGGER.warning(f"Could not move progress card to bottom in chat {chat_id}: {se}")

            await db_instance.save_batch_status(
                user_id,
                course_id,
                f"Live: {counters['processed']}/{stats['scanned']} | PDFs: {counters['pdf']} | Videos: {counters['video']}"
            )

    runner_task = asyncio.gather(producer(), consumer())
    if batch_key in ACTIVE_BATCHES:
        ACTIVE_BATCHES[batch_key]["runner_task"] = runner_task
    user_stop_requested = False
    try:
        await runner_task
    except asyncio.CancelledError:
        stats["stopped"] = True
        user_stop_requested = True
    finally:
        user_stop_requested = user_stop_requested or is_batch_stopped(batch_key)
        STOP_FLAGS.pop(batch_key, None)
        ACTIVE_BATCHES.pop(batch_key, None)

    paused_by_rate_limit = bool(stats.get("rate_limited")) and not user_stop_requested
    if not paused_by_rate_limit:
        await _safe_delete_message(live_state.get("topic_status_msg"))
        live_state["topic_status_msg"] = None
        await _cleanup_message_list(ephemeral_msgs)

    if paused_by_rate_limit:
        # Keep the pause card visible; status stays resumable from My Batches.
        pass
    elif user_stop_requested:
        await db_instance.save_batch_status(user_id, course_id, "stopped")
    elif not stats["rate_limited"]:
        total_failed = counters["failed"] + int(stats.get("failed") or 0)
        final_status = "partial_failed" if (total_failed > 0 and not force_reupload) else "completed"
        await db_instance.save_batch_status(user_id, course_id, final_status)
        topic_links = await _build_topic_links_for_batch(bot, course_id, chat_id) if chat_id else []
        if not scheduled:
            try:
                class _SafePosFmt:
                    @staticmethod
                    def format(tpl: str, *args):
                        count = len(__import__("re").findall(r"(?<!\{)\{\}(?!\})", tpl))
                        if count > len(args):
                            args = args + ("",) * (count - len(args))
                        return tpl.format(*args)
                summary_msg = _SafePosFmt.format(
                    msg.LAST_BATCH_COMPLETED,
                    html.escape(str(course_id)),
                    html.escape(str(course_name)),
                    counters["pdf"],
                    counters["video"],
                )
                if total_failed > 0 and not force_reupload:
                    summary_msg += f"\n\n⚠️ <b>Skipped (after auto-retry):</b> <code>{total_failed}</code>"
                await send_progress_card(
                    bot,
                    int(chat_id),
                    summary_msg,
                    photo=report_thumb,
                    media_state=report_media_state,
                    cache_dir=save_dir,
                )
            except Exception:
                pass
            if topic_links and chat_id:
                for idx_chunk in _format_batch_topics_index_messages(course_name, course_id, topic_links):
                    try:
                        await bot.send_message(
                            int(chat_id),
                            idx_chunk,
                            disable_web_page_preview=True,
                        )
                    except Exception as idx_err:
                        LOGGER.warning(f"Could not post batch topics index: {idx_err}")
            for extra_cid in touched_chat_ids:
                if extra_cid == str(chat_id):
                    continue
                extra_links = await _build_topic_links_for_batch(bot, course_id, extra_cid)
                for idx_chunk in _format_batch_topics_index_messages(course_name, course_id, extra_links):
                    try:
                        await bot.send_message(
                            int(extra_cid),
                            idx_chunk,
                            disable_web_page_preview=True,
                        )
                    except Exception as idx_err:
                        LOGGER.warning(f"Could not post batch topics index to {extra_cid}: {idx_err}")
        elif chat_id:
            if scheduled_added_items:
                for target_cid_str, group_items in scheduled_added_by_chat.items():
                    try:
                        target_links = await _build_topic_links_for_batch(bot, course_id, target_cid_str)
                        summary_text = _format_scheduled_classes_summary_banner(
                            group_items,
                            failed_count=total_failed if target_cid_str == str(chat_id) else 0,
                            topic_links=target_links,
                        )
                        await bot.send_message(
                            int(target_cid_str),
                            summary_text,
                            disable_web_page_preview=True,
                        )
                        if target_links and "Batch Topics (" not in summary_text:
                            for idx_chunk in _format_batch_topics_index_messages(course_name, course_id, target_links):
                                await bot.send_message(
                                    int(target_cid_str),
                                    idx_chunk,
                                    disable_web_page_preview=True,
                                )
                    except Exception as sum_err:
                        LOGGER.warning(f"Could not post scheduled summary banner to {target_cid_str}: {sum_err}")
            elif total_failed > 0:
                try:
                    await bot.send_message(
                        int(chat_id),
                        f"<blockquote><b>⚠️ SCHEDULED SYNC FINISHED WITH SKIPS</b></blockquote>\n\n"
                        f"<blockquote>📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
                        f"🎥 <b>Videos:</b> <code>{counters['video']}</code> • 📄 <b>PDFs:</b> <code>{counters['pdf']}</code> • ❌ <b>Skipped:</b> <code>{total_failed}</code></blockquote>",
                    )
                except Exception:
                    pass
            elif counters["video"] == 0 and counters["pdf"] == 0:
                try:
                    await bot.send_message(int(chat_id), _format_no_classes_today_banner())
                except Exception as nb_err:
                    LOGGER.warning(f"Could not post No Classes Today banner: {nb_err}")

    try:
        if os.path.exists(save_dir):
            shutil.rmtree(save_dir)
    except Exception:
        pass

    return {
        "rate_limited": stats.get("rate_limited"),
        "stopped": bool(stats.get("stopped")),
        "video": counters["video"],
        "pdf": counters["pdf"],
        "failed": counters["failed"] + int(stats.get("failed") or 0),
    }


async def _delayed_delete(message_obj, delay_sec: int = 30):
    await asyncio.sleep(delay_sec)
    await _safe_delete_message(message_obj)


async def process_batch_upload(bot, course_id, all_data, status_msg=None):
    cursor = db_instance.batches.find({"course_id": course_id})
    batches = await cursor.to_list(length=1)
    if not batches:
        cursor = db_instance.batches.find({"course_id": str(course_id)})
        batches = await cursor.to_list(length=1)
    data = batches[0] if batches else {}
    if not data:
        return

    course_name = data.get("select", "Unknown")
    save_dir = os.path.join("downloads", str(course_id))
    credit = data.get("credit", "")
    thumb = data.get("thumb", None)
    batch_thumb = data.get("batch_thumb", None)
    chat_id = data.get("group_id", "")
    counters = {"video": 0, "pdf": 0, "failed": 0, "processed": 0}

    batch_key = str(course_id).strip()
    STOP_FLAGS[batch_key] = False
    scheduled_posted_keys: set[str] = set()
    scheduled_added_items: list[dict] = []
    if chat_id and str(chat_id).lstrip("-").isdigit():
        CHANNEL_LAST_TOPIC.pop(f"{int(chat_id)}:{course_id}", None)
    ACTIVE_BATCHES[batch_key] = {
        "name": course_name,
        "chat_id": chat_id,
        "user_id": data.get("user_id", ""),
    }

    if chat_id:
        await _sync_group_branding_for_batch(
            bot,
            course_id,
            chat_id,
            course_name,
            batch_thumb=batch_thumb,
            custom_thumb=thumb,
            batch_doc=data,
            save_dir=save_dir,
        )

    rate_limit_hit = None
    last_overlap_notice_ts = [0.0]
    try:
        for item in all_data:
            if is_batch_stopped(batch_key):
                break
            counters["processed"] += 1
            item["caption_style"] = str(data.get("caption_style") or "1")
            turn_id = f"{batch_key}:{uuid.uuid4().hex[:6]}"
            turn_acquired = False
            try:
                async def _on_legacy_wait(active_name: str, _pos: int):
                    now_w = time.time()
                    if chat_id and (now_w - last_overlap_notice_ts[0] >= 600.0):
                        last_overlap_notice_ts[0] = now_w
                        try:
                            await bot.send_message(
                                int(chat_id),
                                _format_overlap_wait_notice(course_name, course_id, active_name),
                            )
                        except Exception:
                            pass

                turn_acquired = await _acquire_media_turn(
                    turn_id,
                    course_name,
                    stop_check=lambda: is_batch_stopped(batch_key),
                    on_wait=_on_legacy_wait,
                )
                if not turn_acquired:
                    break
                await process_single_item(
                    bot,
                    course_id,
                    course_name,
                    item,
                    save_dir,
                    credit,
                    thumb,
                    chat_id,
                    counters,
                    max_retries=DEFAULT_MAX_RETRIES,
                    batch_thumb=batch_thumb,
                )
            except RateLimitError as rle:
                rate_limit_hit = rle
                LOGGER.warning(f"[Batch Upload 429] course={course_id} paused: {rle}")
                break
            except asyncio.CancelledError:
                raise
            except Exception as pe:
                LOGGER.error(f"[Batch Upload Item Error] course={course_id}: {pe}")
            finally:
                if turn_acquired:
                    await _release_media_turn(turn_id)
    finally:
        STOP_FLAGS.pop(batch_key, None)
        ACTIVE_BATCHES.pop(batch_key, None)

    if rate_limit_hit is not None:
        cooldown_msg = rate_limit_cooldown_text(
            "🛑 RATE LIMIT (429) — PAUSED SAFELY", url_or_host=data.get("api", "")
        )
        for target_msg in (status_msg,):
            if target_msg:
                try:
                    await edit_progress_card(target_msg, cooldown_msg)
                except Exception:
                    pass
        try:
            if chat_id:
                await bot.send_message(
                    int(chat_id),
                    f"{cooldown_msg}\n\n"
                    f"<blockquote>📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
                    f"✅ <b>Saved:</b> <code>{counters['video']}</code> Videos • <code>{counters['pdf']}</code> PDFs/Quizzes</blockquote>",
                )
        except Exception:
            pass
