"""
modules/tg_dedup.py - Telegram-Side Duplicate Media Scanner & Auto-Deleter
Uses Pyrogram Bot API get_messages() ID-range chunking (since bots cannot call get_chat_history)
to detect and delete duplicate Video / PDF / Quiz HTML / Audio uploads across topics & channels.
"""
import asyncio
import html
import re
import time
from urllib.parse import urlparse

from logger import LOGGER
from master.database import db_instance
from modules.captions import _build_item_title_key

GET_CHUNK_SIZE = 200
DELETE_CHUNK_SIZE = 100
DEFAULT_MAX_SCAN_SPAN = 5000
HARD_MAX_SCAN_SPAN = 10000
CHUNK_SLEEP_SEC = 0.35

_CAPTION_TOPIC_RE = re.compile(r"^\s*(?:📂\s*)?Topic(?:\s+Name)?\s*:\s*(.+)$", re.I | re.M)
_CAPTION_SUBJECT_RE = re.compile(r"^\s*(?:📖\s*)?Subject(?:\s+Name)?\s*:\s*(.+)$", re.I | re.M)
_CAPTION_TITLE_LINE_RE = re.compile(r"^\s*(?:📌\s*)?Title\s*:\s*(.+)$", re.I | re.M)
_CAPTION_TITLE_TAIL_RE = re.compile(
    r"\s*\[(?:\d{4}-\d{2}-\d{2}|N/A)\]\s*\[[^\]]*\]\.(?:mp4|mkv|pdf|html)\s*$",
    re.I,
)
_MODERN_HEADER_RE = re.compile(r"(?:LECTURE|NOTES|QUIZ)\s*#\d+", re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(raw: str) -> str:
    return html.unescape(_HTML_TAG_RE.sub("", str(raw or "")))


def _norm_ws(val: str) -> str:
    return " ".join(str(val or "").split()).strip()


def _is_msg_already_gone_err(err_obj) -> bool:
    eu = str(err_obj or "").upper()
    return any(tok in eu for tok in ("MESSAGE_ID_INVALID", "MESSAGE_NOT_FOUND", "NOT FOUND"))


def _get_flood_wait_seconds(err_obj) -> int:
    name = type(err_obj).__name__
    if "FloodWait" in name or "FLOOD_WAIT" in str(err_obj).upper():
        for attr in ("value", "x"):
            val = getattr(err_obj, attr, None)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)
        m = re.search(r"(\d+)\s*(?:second|sec|s\b)", str(err_obj), re.I)
        if m:
            return int(m.group(1))
        return 5
    return 0


def parse_msg_id_or_link(raw_val: str | int | None) -> int | None:
    """Parse a positive Telegram message ID from a number or t.me/.../<id> link."""
    if raw_val is None:
        return None
    s = str(raw_val).strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if val > 0 else None
    if "t.me/" in s.lower() or "telegram.me/" in s.lower():
        if "://" not in s:
            s = f"https://{s}"
        try:
            parsed = urlparse(s)
            segs = [p for p in (parsed.path or "").split("/") if p]
            if segs and segs[-1].isdigit():
                val = int(segs[-1])
                return val if val > 0 else None
        except Exception:
            return None
    return None


def _get_message_topic_id(msg_obj) -> int:
    """Resolve Telegram forum topic ID (0 for General / non-forum chats)."""
    for attr in ("message_thread_id", "reply_to_top_message_id"):
        raw = getattr(msg_obj, attr, None)
        if raw is not None and str(raw).isdigit():
            tid = int(raw)
            if tid > 1:
                return tid
    return 0


def _detect_media_kind_and_uid(msg_obj) -> tuple[str, str]:
    """Return (media_kind, file_unique_id) for Video / PDF / Quiz HTML / Document / Audio only."""
    video = getattr(msg_obj, "video", None)
    if video is not None:
        return "video", str(getattr(video, "file_unique_id", "") or "").strip()

    doc = getattr(msg_obj, "document", None)
    if doc is not None:
        fname = str(getattr(doc, "file_name", "") or "").lower().strip()
        mime = str(getattr(doc, "mime_type", "") or "").lower().strip()
        if fname.endswith(".html") or "text/html" in mime:
            kind = "quiz_html"
        elif fname.endswith(".pdf") or "application/pdf" in mime:
            kind = "pdf"
        else:
            kind = "document"
        return kind, str(getattr(doc, "file_unique_id", "") or "").strip()

    audio = getattr(msg_obj, "audio", None)
    if audio is not None:
        return "audio", str(getattr(audio, "file_unique_id", "") or "").strip()

    return "", ""


def extract_caption_metadata(caption: str) -> tuple[str, str, str]:
    """Extract (title, topic, subject) from Caption Styles 1-4 (returns empty strings if non-matching)."""
    plain = _strip_html(caption or "").strip()
    if not plain:
        return "", "", ""

    m_topic = _CAPTION_TOPIC_RE.search(plain)
    topic_val = _norm_ws(m_topic.group(1)) if m_topic else ""

    m_subj = _CAPTION_SUBJECT_RE.search(plain)
    subj_val = _norm_ws(m_subj.group(1)) if m_subj else ""

    # Styles 1, 2, 3: "📌 Title: ({topic}) {title} [{date}] [{uploader_link}].ext"
    m_title = _CAPTION_TITLE_LINE_RE.search(plain)
    if m_title:
        raw_line = _norm_ws(m_title.group(1))
        stripped = _CAPTION_TITLE_TAIL_RE.sub("", raw_line).strip()
        if topic_val:
            prefix = f"({topic_val}) "
            if stripped.casefold().startswith(prefix.casefold()):
                stripped = stripped[len(prefix) :].strip()
        return stripped, topic_val, subj_val

    # Style 4 (Modern Card): header "🎬 LECTURE #001 • 2026-12-23" followed by bold title line
    lines = [ln.strip() for ln in plain.splitlines()]
    hdr_idx = -1
    for i, ln in enumerate(lines):
        if _MODERN_HEADER_RE.search(ln):
            hdr_idx = i
            break
    if hdr_idx >= 0:
        for ln in lines[hdr_idx + 1 :]:
            if ln:
                return _norm_ws(ln), topic_val, subj_val

    return "", topic_val, subj_val


def extract_media_dedup_keys(msg_obj) -> tuple[int, list[tuple]]:
    """
    Build duplicate-detection keys scoped per forum topic (or per subject/topic in flat channels).
    Returns (topic_id, keys). Ignores service, empty, text-only, and photo messages.
    """
    if msg_obj is None:
        return 0, []
    if getattr(msg_obj, "empty", False) or getattr(msg_obj, "service", None):
        return 0, []

    media_kind, fuid = _detect_media_kind_and_uid(msg_obj)
    if not media_kind:
        return 0, []

    topic_id = _get_message_topic_id(msg_obj)
    caption = str(getattr(msg_obj, "caption", None) or "")
    cap_title, cap_topic, cap_subj = extract_caption_metadata(caption)
    topic_cf = cap_topic.casefold()
    subj_cf = cap_subj.casefold()
    # Flat channels (topic_id==0) mix chapters in one stream, so scope by caption subject/topic when known.
    flat_scope = (subj_cf, topic_cf) if (topic_id == 0 and (subj_cf or topic_cf)) else ()

    keys: list[tuple] = []
    if fuid:
        keys.append(("fuid", media_kind, fuid, flat_scope))

    if cap_title:
        title_key = _build_item_title_key(cap_title, media_kind)
        if title_key:
            keys.append(("cap", media_kind, title_key, flat_scope))

    return topic_id, keys


async def _find_db_min_msg_id(chat_id: str | int, course_id=None) -> int | None:
    """Find earliest known Telegram msg_id / forum_id for chat_id (and optional course_id) from MongoDB."""
    chat_str = str(chat_id).strip()
    candidates: list[int] = []

    if course_id is not None and hasattr(db_instance, "get_batch_topic_entries"):
        try:
            entries = await db_instance.get_batch_topic_entries(course_id, chat_str)
            for ent in entries or []:
                for fld in ("first_msg_id", "forum_id"):
                    raw = ent.get(fld)
                    if raw and str(raw).isdigit() and int(raw) > 1:
                        candidates.append(int(raw))
        except Exception as e:
            LOGGER.warning(f"[TG Dedup] Could not inspect batch_topics for {course_id}/{chat_str}: {e}")

    if course_id is not None and hasattr(db_instance, "get_batch_uploaded_files"):
        try:
            up_docs = await db_instance.get_batch_uploaded_files(course_id)
            for d in up_docs or []:
                if not isinstance(d, dict):
                    continue
                if str(d.get("chat_id") or "").strip() != chat_str:
                    continue
                gmid = d.get("group_msg_id")
                if gmid and str(gmid).isdigit() and int(gmid) > 0:
                    candidates.append(int(gmid))
        except Exception as e:
            LOGGER.warning(f"[TG Dedup] Could not inspect uploaded_files for {course_id}/{chat_str}: {e}")

    if not candidates and hasattr(db_instance, "uploaded_files"):
        try:
            cur = db_instance.uploaded_files.find(
                {"chat_id": chat_str, "group_msg_id": {"$gt": 0}},
                {"group_msg_id": 1},
            ).sort("group_msg_id", 1)
            docs = await cur.to_list(length=1)
            if docs and str(docs[0].get("group_msg_id") or "").isdigit():
                val = int(docs[0]["group_msg_id"])
                if val > 0:
                    candidates.append(val)
        except Exception:
            pass

    return min(candidates) if candidates else None


async def resolve_scan_bounds(
    bot,
    chat_id: str | int,
    course_id=None,
    start_id: int | None = None,
    end_id: int | None = None,
    max_span: int = DEFAULT_MAX_SCAN_SPAN,
) -> tuple[int | None, int | None, bool, str]:
    """
    Determine (start_id, end_id, was_capped, error_msg).
    If end_id is omitted, sends and immediately deletes a silent probe message to get the latest ID.
    """
    cid = int(str(chat_id).strip())
    eff_end = int(end_id) if (end_id and int(end_id) > 0) else None
    if eff_end is None:
        probe = None
        try:
            probe = await bot.send_message(
                cid,
                ".",
                disable_notification=True,
            )
            pid = getattr(probe, "id", None)
            if pid and int(pid) > 0:
                eff_end = int(pid)
        except Exception as pe:
            return None, None, False, f"Latest msg ID detect nahi hua ({pe}). End message ID ya link pass karein."
        finally:
            if probe is not None:
                try:
                    await probe.delete()
                except Exception:
                    pass

    if not eff_end or eff_end <= 0:
        return None, None, False, "Valid end message ID nahi mila."

    explicit_range = bool(start_id and int(start_id) > 0 and end_id and int(end_id) > 0)
    eff_max = HARD_MAX_SCAN_SPAN if explicit_range else max(1, min(int(max_span), HARD_MAX_SCAN_SPAN))

    eff_start = int(start_id) if (start_id and int(start_id) > 0) else await _find_db_min_msg_id(cid, course_id=course_id)
    if eff_start is None or eff_start <= 0:
        eff_start = max(1, eff_end - eff_max + 1)

    if eff_start > eff_end:
        eff_start, eff_end = eff_end, eff_start

    was_capped = False
    if (eff_end - eff_start + 1) > eff_max:
        eff_start = eff_end - eff_max + 1
        was_capped = True

    return eff_start, eff_end, was_capped, ""


async def _fetch_messages_chunk(bot, chat_id: int, ids: list[int]) -> list:
    for attempt in range(3):
        try:
            res = await bot.get_messages(chat_id, ids)
            if res is None:
                return []
            return list(res) if isinstance(res, (list, tuple)) else [res]
        except Exception as e:
            wait_s = _get_flood_wait_seconds(e)
            if wait_s > 0 and attempt < 2:
                LOGGER.warning(f"[TG Dedup] FloodWait {wait_s}s on get_messages({chat_id})")
                await asyncio.sleep(wait_s + 1)
                continue
            raise
    return []


async def _delete_messages_chunk(bot, chat_id: int, ids: list[int]) -> tuple[list[int], list[int], str]:
    """Delete up to 100 messages; returns (deleted_or_gone_ids, failed_ids, last_error)."""
    if not ids:
        return [], [], ""
    for attempt in range(3):
        try:
            await bot.delete_messages(chat_id, ids)
            return list(ids), [], ""
        except Exception as e:
            wait_s = _get_flood_wait_seconds(e)
            if wait_s > 0 and attempt < 2:
                LOGGER.warning(f"[TG Dedup] FloodWait {wait_s}s on delete_messages({chat_id})")
                await asyncio.sleep(wait_s + 1)
                continue
            if _is_msg_already_gone_err(e):
                return list(ids), [], ""
            LOGGER.warning(f"[TG Dedup] delete_messages failed in {chat_id} ({len(ids)} msgs): {e}")
            return [], list(ids), str(e)
    return [], list(ids), "Max FloodWait retries exceeded"


async def scan_and_delete_telegram_duplicates(
    bot,
    chat_id: str | int,
    course_id=None,
    start_id: int | None = None,
    end_id: int | None = None,
    dry_run: bool = False,
    progress_cb=None,
    max_span: int = DEFAULT_MAX_SCAN_SPAN,
    stop_check=None,
) -> dict:
    """
    Scan Telegram messages in [start_id .. end_id] for chat_id, keep earliest copy of each duplicate
    media item per topic (or per subject/topic in flat channels), and delete extra copies.
    """
    cid = int(str(chat_id).strip())
    eff_start, eff_end, was_capped, err_msg = await resolve_scan_bounds(
        bot, cid, course_id=course_id, start_id=start_id, end_id=end_id, max_span=max_span
    )
    if err_msg or eff_start is None or eff_end is None:
        return {
            "ok": False,
            "chat_id": str(cid),
            "error": err_msg or "Invalid scan range",
            "scanned": 0,
            "media_seen": 0,
            "dups_found": 0,
            "deleted": 0,
            "delete_failed": 0,
            "db_unmarked": 0,
            "start_id": 0,
            "end_id": 0,
            "capped": False,
            "stopped": False,
            "by_topic": {},
        }

    total_ids = eff_end - eff_start + 1
    seen_anchor: dict[tuple[int, tuple], int] = {}
    dup_ids: list[int] = []
    dup_id_set: set[int] = set()
    by_topic: dict[int, int] = {}
    scanned = 0
    media_seen = 0
    stopped = False
    last_cb_ts = 0.0

    for pos in range(eff_start, eff_end + 1, GET_CHUNK_SIZE):
        if stop_check and stop_check():
            stopped = True
            break

        chunk_end = min(pos + GET_CHUNK_SIZE - 1, eff_end)
        id_batch = list(range(pos, chunk_end + 1))
        msgs = await _fetch_messages_chunk(bot, cid, id_batch)
        # Ensure ascending msg.id order so the earliest copy is always kept.
        msgs.sort(key=lambda m: int(getattr(m, "id", 0) or 0))

        for m in msgs:
            mid = int(getattr(m, "id", 0) or 0)
            if mid <= 0:
                continue
            topic_id, keys = extract_media_dedup_keys(m)
            if not keys:
                continue
            media_seen += 1

            anchor_mid: int | None = None
            for k in keys:
                scoped = (topic_id, k)
                if scoped in seen_anchor:
                    anchor_mid = seen_anchor[scoped]
                    break

            if anchor_mid is not None and anchor_mid != mid:
                if mid not in dup_id_set:
                    dup_id_set.add(mid)
                    dup_ids.append(mid)
                    by_topic[topic_id] = by_topic.get(topic_id, 0) + 1
                # Bind any new keys on the duplicate to the earliest kept anchor so later copies match too.
                for k in keys:
                    seen_anchor.setdefault((topic_id, k), anchor_mid)
            else:
                for k in keys:
                    seen_anchor.setdefault((topic_id, k), mid)

        scanned += len(id_batch)
        now = time.time()
        if progress_cb and (now - last_cb_ts >= 3.0 or chunk_end >= eff_end):
            last_cb_ts = now
            try:
                await progress_cb(scanned, total_ids, media_seen, len(dup_ids))
            except Exception:
                pass

        if chunk_end < eff_end:
            await asyncio.sleep(CHUNK_SLEEP_SEC)

    deleted_ids: list[int] = []
    failed_ids: list[int] = []
    last_del_err = ""
    if dup_ids and not dry_run and not stopped:
        for i in range(0, len(dup_ids), DELETE_CHUNK_SIZE):
            if stop_check and stop_check():
                stopped = True
                break
            chunk = dup_ids[i : i + DELETE_CHUNK_SIZE]
            d_ok, d_fail, d_err = await _delete_messages_chunk(bot, cid, chunk)
            deleted_ids.extend(d_ok)
            failed_ids.extend(d_fail)
            if d_err:
                last_del_err = d_err
            if i + DELETE_CHUNK_SIZE < len(dup_ids):
                await asyncio.sleep(CHUNK_SLEEP_SEC)

    db_unmarked = 0
    if deleted_ids and hasattr(db_instance, "unmark_uploaded_files_by_msg_ids"):
        try:
            db_unmarked = await db_instance.unmark_uploaded_files_by_msg_ids(cid, deleted_ids)
        except Exception as ue:
            LOGGER.warning(f"[TG Dedup] Could not unmark deleted msg IDs in DB for {cid}: {ue}")

    LOGGER.info(
        f"[TG Dedup] Chat={cid} | Range={eff_start}..{eff_end} | Scanned={scanned} | "
        f"Media={media_seen} | Dups={len(dup_ids)} | Deleted={len(deleted_ids)} | "
        f"Failed={len(failed_ids)} | DryRun={dry_run}"
    )

    return {
        "ok": True,
        "chat_id": str(cid),
        "error": last_del_err,
        "scanned": scanned,
        "total_ids": total_ids,
        "media_seen": media_seen,
        "dups_found": len(dup_ids),
        "dup_ids": dup_ids,
        "deleted": len(deleted_ids),
        "delete_failed": len(failed_ids),
        "db_unmarked": db_unmarked,
        "start_id": eff_start,
        "end_id": eff_end,
        "capped": was_capped,
        "stopped": stopped,
        "dry_run": dry_run,
        "by_topic": by_topic,
    }


def collect_batch_target_chats(batch_doc: dict | None) -> list[str]:
    """Return unique target chat IDs for a batch (default group_id + custom subject_groups)."""
    if not isinstance(batch_doc, dict):
        return []
    chats: list[str] = []
    def_gid = str(batch_doc.get("group_id") or "").strip()
    if def_gid and def_gid.lstrip("-").isdigit():
        chats.append(def_gid)
    for _, sg_gid in db_instance.normalize_subject_groups_map(batch_doc.get("subject_groups")).values():
        sg_s = str(sg_gid or "").strip()
        if sg_s and sg_s.lstrip("-").isdigit() and sg_s not in chats:
            chats.append(sg_s)
    return chats


def format_dedup_report(results: list[dict], title: str = "TELEGRAM DUPLICATE SCAN REPORT") -> str:
    """Format multi-chat scan/cleanup results into a concise Telegram HTML summary card."""
    lines = [f"<blockquote><b>🧹 {html.escape(title)}</b></blockquote>\n"]
    any_capped = False
    any_failed = False

    for res in results:
        cid = html.escape(str(res.get("chat_id") or "N/A"))
        if not res.get("ok"):
            lines.append(f"<blockquote>💬 <b>Chat:</b> <code>{cid}</code>\n❌ <b>Error:</b> {html.escape(str(res.get('error') or 'Failed'))}</blockquote>")
            continue

        rng = f"{res.get('start_id', 0)} → {res.get('end_id', 0)}"
        mode_tag = " <i>(Preview)</i>" if res.get("dry_run") else ""
        stopped_tag = " <i>(Stopped)</i>" if res.get("stopped") else ""
        block = (
            f"<blockquote>💬 <b>Chat:</b> <code>{cid}</code>{mode_tag}{stopped_tag}\n"
            f"🔎 <b>Range:</b> <code>{rng}</code> ({res.get('scanned', 0)} IDs)\n"
            f"📦 <b>Media Scanned:</b> <code>{res.get('media_seen', 0)}</code>\n"
            f"♻️ <b>Duplicates Found:</b> <code>{res.get('dups_found', 0)}</code>\n"
        )
        if not res.get("dry_run"):
            block += f"🗑 <b>Deleted:</b> <code>{res.get('deleted', 0)}</code>"
            if res.get("delete_failed", 0):
                any_failed = True
                block += f" • ⚠️ <b>Failed:</b> <code>{res.get('delete_failed', 0)}</code>"
            if res.get("db_unmarked", 0):
                block += f"\n🗂 <b>DB Synced:</b> <code>{res.get('db_unmarked', 0)}</code> row(s) removed"
        block += "</blockquote>"
        lines.append(block)
        if res.get("capped"):
            any_capped = True

    if any_failed:
        lines.append(
            "\n⚠️ <i>Kuch messages delete nahi ho sake — check karein bot ke paas <b>Delete Messages</b> admin right hai ya nahi.</i>"
        )
    if any_capped:
        lines.append(
            "\n💡 <i>Range large tha, isliye latest messages scan kiye gaye. Purane scan ke liye:</i>\n"
            "<code>/cleandups &lt;id&gt; &lt;start_msg_id&gt; &lt;end_msg_id&gt;</code>"
        )
    return "\n".join(lines)
