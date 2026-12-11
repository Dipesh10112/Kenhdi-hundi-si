import asyncio
import base64
import html
import json
import os
import re
from base64 import b64decode
from urllib.parse import urlparse, unquote
import aiohttp
from bs4 import BeautifulSoup
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from logger import LOGGER

AES_KEY = b'638udh3829162018'
AES_IV = b'fedcba9876543210'

REQUEST_SEMAPHORE = asyncio.Semaphore(1)

GENERIC_CONTAINER_NAMES = {
    "lectures",
    "lecture",
    "class pdf",
    "class pdfs",
    "pdf",
    "pdfs",
    "notes",
    "class notes",
    "digital notes",
    "videos",
    "video",
    "content",
    "all",
    "general",
    "mathematics",
    "maths",
    "arithmetic",
    "advance",
    "gk",
    "gs",
    "english",
    "reasoning",
}


class RateLimitError(Exception):
    """Raised immediately when server returns HTTP 429."""
    pass


def decrypt(enc):
    """Decrypts AES-encrypted strings from Appx API."""
    try:
        if not enc or not isinstance(enc, str):
            return ""
        enc_bytes = b64decode(enc.split(':')[0])
        if len(enc_bytes) == 0:
            return ""
        cipher = AES.new(AES_KEY, AES.MODE_CBC, AES_IV)
        plaintext = unpad(cipher.decrypt(enc_bytes), AES.block_size)
        return plaintext.decode('utf-8')
    except Exception:
        return ""


def decode_base64(encoded_str):
    try:
        decoded_bytes = base64.b64decode(encoded_str)
        return decoded_bytes.decode('utf-8')
    except Exception as e:
        return str(e)


def _extract_lecture_number(title: str) -> int:
    """Extract primary lecture/class sequence number (e.g., 'Lecture 3 Part-1' -> 3, '01.' -> 1)."""
    if not title:
        return 999999
    clean = " ".join(str(title).split())
    m_primary = re.search(
        r"\b(?:lecture|lec|class|day|session|ep|episode|video|chapter|ch)\s*[\-\:\#]?\s*0*(\d{1,3})\b",
        clean,
        re.I,
    )
    if m_primary:
        return int(m_primary.group(1))
    m_lead = re.match(r"^0*(\d{1,3})(?:\s*[\.\-\)\:\|]|\s+(?=[A-Za-z]))", clean)
    if m_lead:
        return int(m_lead.group(1))
    m_hash = re.search(r"#0*(\d{1,3})\b", clean)
    if m_hash:
        return int(m_hash.group(1))
    m_secondary = re.search(
        r"\b(?:part|set|test|vocab|sheet|notes|pdf)\s*[\-\:\#]?\s*0*(\d{1,3})\b",
        clean,
        re.I,
    )
    if m_secondary:
        return int(m_secondary.group(1))
    return 999999


def _extract_part_number(title: str) -> int:
    """Extract sub-part number (e.g., 'Lecture 3 Part-1' -> 1, 'Part 2' -> 2, else 0)."""
    if not title:
        return 0
    clean = " ".join(str(title).split())
    m_part = re.search(r"\bpart\s*[\-\:\#]?\s*0*(\d{1,3})\b", clean, re.I)
    if m_part:
        return int(m_part.group(1))
    return 0


def _extract_sort_key(item: dict) -> tuple:
    """Build exact app-like chronological sort key using Lecture + Part -> Timestamp -> Numeric ID."""
    if not isinstance(item, dict):
        return (2, 999999, 0, 0)

    title = str(item.get("Title") or item.get("title") or item.get("topic_name") or item.get("name") or "")
    lec_num = _extract_lecture_number(title)
    part_num = _extract_part_number(title)

    ts = item.get("strtotime")
    ts_val = int(str(ts).strip()) if (ts is not None and str(ts).strip().isdigit()) else 0

    id_val = 0
    for id_key in ("topicid", "conceptid", "subtopicid", "folder_id", "video_id", "id", "_id"):
        raw_id = item.get(id_key)
        if raw_id is not None and str(raw_id).strip().isdigit():
            val = int(str(raw_id).strip())
            if val > 0:
                id_val = val
                break

    if lec_num < 999999:
        return (0, lec_num, part_num, ts_val or id_val)
    if ts_val > 0:
        return (1, ts_val, id_val, 0)
    if id_val > 0:
        return (1, id_val, 0, 0)
    return (2, 999999, 0, 0)


def _parse_sorting_param(item: dict) -> float | None:
    if not isinstance(item, dict):
        return None
    for k in (
        "sortingparam",
        "sorting_param",
        "sort_order",
        "display_order",
        "order",
        "priority",
        "position",
        "sequence",
        "serial_no",
    ):
        raw = item.get(k)
        if raw is None:
            continue
        s = str(raw).strip()
        if not s:
            continue
        try:
            return float(s)
        except ValueError:
            continue
    return None


def _sort_bottom_to_top(records: list) -> list:
    """Orders AppX API lists into exact app sequence (explicit sortingparam -> Lecture -> Timestamp -> ID)."""
    if not isinstance(records, list) or len(records) <= 1:
        return records or []

    sort_params = [_parse_sorting_param(x) for x in records]
    distinct_params = {sp for sp in sort_params if sp is not None}
    if len(distinct_params) > 1:
        return sorted(
            records,
            key=lambda x: (
                0 if _parse_sorting_param(x) is not None else 1,
                _parse_sorting_param(x) if _parse_sorting_param(x) is not None else 999999.0,
                _extract_sort_key(x),
            ),
        )

    keyed = [_extract_sort_key(x) for x in records]
    has_order = any(k[0] in (0, 1) for k in keyed)
    if has_order:
        return sorted(records, key=_extract_sort_key)

    return list(reversed(records))


async def fetch(session, url, headers):
    """Async fetch helper: stops immediately on 429; retries once on transient network/5xx errors."""
    for attempt in range(2):
        async with REQUEST_SEMAPHORE:
            await asyncio.sleep(1.2)
            try:
                async with session.get(url, headers=headers) as response:
                    content = await response.text()
                    if response.status == 429:
                        LOGGER.error(f"Rate limited (429) on {url}. Stopping immediately!")
                        raise RateLimitError("Server returned 429 Too Many Requests (1-hour cooldown active).")
                    if response.status >= 500 and attempt == 0:
                        LOGGER.warning(f"Server {response.status} on {url}, retrying once...")
                    elif response.status != 200:
                        LOGGER.error(f"Error fetching {url}: {response.status} | Response: {content[:200]}")
                        return {}
                    else:
                        try:
                            return json.loads(content)
                        except json.JSONDecodeError:
                            try:
                                soup = BeautifulSoup(content, 'html.parser')
                                return json.loads(str(soup))
                            except Exception:
                                match = re.search(r'\{"status":', content, re.DOTALL)
                                if match:
                                    json_str = content[match.start():]
                                    depth = 0
                                    for idx_c, ch in enumerate(json_str):
                                        if ch == '{':
                                            depth += 1
                                        elif ch == '}':
                                            depth -= 1
                                        if depth == 0:
                                            try:
                                                return json.loads(json_str[: idx_c + 1])
                                            except Exception:
                                                break
                                LOGGER.error(f"JSON Decode Error for {url}. Content: {content[:300]}")
                                return {}
                        except Exception:
                            return {}
            except RateLimitError:
                raise
            except Exception as e:
                if attempt == 0:
                    LOGGER.warning(f"Transient fetch error on {url}, retrying once: {e}")
                else:
                    LOGGER.error(f"Fetch error {url}: {e}")
                    return {}
        await asyncio.sleep(1.5)
    return {}


def _try_decrypt_url(val: str) -> str:
    """Decrypt if encrypted, or return directly if already an http(s) URL."""
    if not val or not isinstance(val, str):
        return ""
    val = val.strip()
    if val.lower() in ("0", "none", "null", "false", "undefined", ""):
        return ""
    if val.startswith("//"):
        return f"https:{val}"
    if val.startswith("http"):
        return val
    dec = decrypt(val)
    if dec:
        dec = dec.strip()
        if dec.startswith("//"):
            return f"https:{dec}"
        if dec.startswith("http"):
            return dec
    return ""


def _resolve_exact_pdf_name(
    item: dict,
    pdf_field: str,
    pdf_url: str,
    fallback_title: str,
    index: int,
    total_pdfs: int = 1,
    is_pdf_only: bool = False,
) -> str:
    """Extract the exact PDF title shown on the AppX/ClassX app without mangling single PDF names."""
    field_specific_keys = {
        "pdf_link": ("pdf_title", "pdf_name", "pdf1_title", "notes_title", "doc_title"),
        "pdf_link2": ("pdf2_title", "pdf_title2", "pdf_name2", "notes_title2", "work_sheet_title"),
        "file_link": ("file_title", "file_name", "doc_title", "pdf_title"),
        "pdfUrl": ("pdfTitle", "pdf_title", "title", "Title"),
        "study_material_link": ("study_material_title", "material_title", "pdf_title", "doc_title"),
        "attach_link": ("attach_title", "attachment_title", "pdf_title", "doc_title"),
        "work_sheet": ("work_sheet_title", "worksheet_title", "pdf_title"),
        "notes_link": ("notes_title", "pdf_title"),
        "class_notes": ("notes_title", "pdf_title"),
    }

    for k in field_specific_keys.get(pdf_field, ()):
        val = item.get(k)
        if isinstance(val, str) and val.strip() and val.strip().lower() not in ("null", "none", "pdf", "notes", "untitled"):
            label = " ".join(val.strip().split())
            if total_pdfs > 1 and index > 1 and f"pdf {index}" not in label.lower() and f"part {index}" not in label.lower():
                return f"{label} (PDF {index})"
            return label

    for k in ("Title", "title", "pdf_title", "pdf_name", "doc_title", "file_title", "topic_name", "name"):
        val = item.get(k)
        if isinstance(val, str) and val.strip() and val.strip().lower() not in ("null", "none", "untitled"):
            base = " ".join(val.strip().split())
            if total_pdfs == 1:
                return base if is_pdf_only else f"{base} (Notes)" if "pdf" not in base.lower() and "notes" not in base.lower() else base
            return f"{base} (PDF {index})"

    try:
        parsed_path = unquote(urlparse(pdf_url).path)
        fname = os.path.splitext(os.path.basename(parsed_path))[0].strip()
        if fname and len(fname) > 2:
            return fname if total_pdfs == 1 else f"{fname} (PDF {index})"
    except Exception:
        pass

    clean_fb = " ".join(str(fallback_title or "Notes").split())
    return clean_fb if total_pdfs == 1 else f"{clean_fb} (PDF {index})"


def _matches_resolution(item_or_url, res_digits: str) -> bool:
    """Check if an API link entry or URL matches the requested resolution (e.g. '720')."""
    if not res_digits:
        return False
    if isinstance(item_or_url, dict):
        for k in ("quality", "resolution", "label", "name", "title", "format"):
            v = str(item_or_url.get(k) or "").lower()
            if re.search(rf"(?<!\d){re.escape(res_digits)}p?(?!\d)", v):
                return True
        raw_u = str(item_or_url.get("path") or item_or_url.get("url") or item_or_url.get("link") or "").lower()
        return bool(re.search(rf"(?:/|_|-){re.escape(res_digits)}p?(?:/|_|\.|$)", raw_u))
    u = str(item_or_url or "").lower()
    return bool(re.search(rf"(?:/|_|-){re.escape(res_digits)}p?(?:/|_|\.|$)", u))


def extract_best_video_url(video_data: dict, preferred_resolution: str = "best") -> str:
    """
    Extract and decrypt all candidate video URLs in priority order:
    1. Active encrypted_links / quality_links (.m3u8 / transcoded streams, matching resolution first, Non-DRM first, then DRM)
    2. Modern HLS/stream fields (hls_url, stream_url, recording_url)
    3. Legacy static fields (download_link, video_url, file_link - e.g. uploadvideo2/*.mp4)
    Returns top 3 distinct URLs joined by '||' for automatic 404 fallback in helper.py.
    """
    if isinstance(video_data, list) and video_data:
        video_data = video_data[0]
    if not isinstance(video_data, dict):
        return ""

    for nested_key in ("video_details", "details", "video_data", "media"):
        if isinstance(video_data.get(nested_key), dict) and video_data[nested_key]:
            video_data = {**video_data, **video_data[nested_key]}

    pref_res = str(preferred_resolution or "best").lower().rstrip("p").strip()
    if not pref_res.isdigit():
        pref_res = ""

    matched_non_drm = []
    matched_drm = []
    active_non_drm = []
    active_drm = []
    legacy_links = []

    for list_key in ("encrypted_links", "download_links", "links", "video_links", "quality_links", "formats", "drm_links"):
        link_list = video_data.get(list_key)
        if isinstance(link_list, list):
            for item in link_list:
                if not isinstance(item, dict):
                    continue
                raw_key = item.get("key") or item.get("drm_key") or item.get("xor_key") or ""
                dec_key = decrypt(raw_key) if raw_key else ""
                if not dec_key and raw_key and isinstance(raw_key, str) and len(raw_key.strip()) >= 8:
                    dec_key = raw_key.strip()

                raw_candidates = [
                    item.get("path")
                    or item.get("url")
                    or item.get("link")
                    or item.get("file")
                    or item.get("videoUrl")
                    or item.get("hlsUrl")
                    or item.get("mpdUrl")
                    or item.get("streamUrl")
                    or item.get("mediaUrl")
                    or item.get("downloadUrl")
                    or item.get("fileUrl")
                    or item.get("src")
                    or "",
                    item.get("backup_url1") or item.get("backupUrl1") or item.get("backup_url") or "",
                    item.get("backup_url2") or item.get("backupUrl2") or "",
                ]
                for raw_path in raw_candidates:
                    dec_path = _try_decrypt_url(raw_path)
                    if not dec_path:
                        continue
                    is_direct_xor_media = dec_path.lower().split("?")[0].endswith((".mp4", ".mkv", ".webm"))
                    full_u = f"{dec_path}*{dec_key}" if (dec_key and is_direct_xor_media) else dec_path
                    is_drm = "/drm/" in dec_path.lower() or "drm-hls" in dec_path.lower()
                    is_res_match = bool(pref_res and (_matches_resolution(item, pref_res) or _matches_resolution(dec_path, pref_res)))
                    if is_drm:
                        (matched_drm if is_res_match else active_drm).append(full_u)
                    else:
                        (matched_non_drm if is_res_match else active_non_drm).append(full_u)

    video_fields = [
        "download_url_higher_version",
        "download_url_lower_version",
        "video_player_url",
        "video_player_lower_url",
        "hls_url",
        "hlsUrl",
        "stream_url",
        "streamUrl",
        "recording_url",
        "play_url",
        "m3u8_url",
        "download_link",
        "download_url",
        "downloadUrl",
        "mp4_url",
        "mpd_url",
        "mpdUrl",
        "videoUrl",
        "video_url",
        "video_link",
        "videoLink",
        "media_url",
        "mediaUrl",
        "file_url",
        "fileUrl",
        "source_url",
        "sourceUrl",
        "embed_url",
        "url",
        "link",
        "file_link",
        "path",
        "src",
    ]
    if str(video_data.get("material_type") or "").upper() == "VIDEO":
        video_fields.extend(["pdf_link", "pdf_link2"])

    for field in video_fields:
        raw_val = video_data.get(field, "")
        if not raw_val or not isinstance(raw_val, str):
            continue
        if "youtu.be" in raw_val or "youtube.com" in raw_val:
            return raw_val.strip()
        dec = _try_decrypt_url(raw_val)
        if dec:
            lower_dec = dec.lower().split("?")[0]
            if not lower_dec.endswith((".pdf", ".jpg", ".png", ".jpeg")):
                is_res_match = bool(pref_res and _matches_resolution(dec, pref_res))
                if "/uploadvideo" in lower_dec:
                    legacy_links.append(dec)
                elif "/drm/" in lower_dec or "drm-hls" in lower_dec:
                    (matched_drm if is_res_match else active_drm).append(dec)
                else:
                    (matched_non_drm if is_res_match else active_non_drm).append(dec)

    ordered = []
    seen = set()
    # Prefer live Akamai mcdn mirrors ahead of transcoded-videos-legacy (often 404 on Edge Cache)
    prioritized_non_drm = sorted(
        matched_non_drm + active_non_drm,
        key=lambda u: 1 if "transcoded-videos-legacy" in u.lower() else 0,
    )
    # Keep top candidates from EACH category so multiple qualities never push out file_link/legacy fallbacks
    candidate_pool = (
        prioritized_non_drm[:12]
        + (matched_drm + active_drm)[:12]
        + legacy_links[:4]
    )
    for u in candidate_pool:
        if u not in seen:
            seen.add(u)
            ordered.append(u)

    return "||".join(ordered) if ordered else ""


def _has_active_non_drm(urls: list[str]) -> bool:
    return any(
        "/uploadvideo" not in u.lower()
        and "/drm/" not in u.lower()
        and "drm-hls" not in u.lower()
        for u in urls
    )


def _extract_cookie_header(video_data: dict) -> str:
    """Extract optional signed CDN cookie (cookie_key=cookie_value) from ClassX video details."""
    if not isinstance(video_data, dict):
        return ""
    ck = str(video_data.get("cookie_key") or "").strip()
    cv = str(video_data.get("cookie_value") or "").strip()
    if not ck or not cv or ck.lower() in ("none", "null", "0") or cv.lower() in ("none", "null", "0"):
        return ""
    if ":" in cv:
        dec_cv = decrypt(cv)
        if dec_cv:
            cv = dec_cv.strip()
    return f"{ck}={cv}"


async def resolve_single_video_url(
    session,
    api_base,
    batch_id,
    video_id,
    headers,
    item_data=None,
    preferred_resolution: str = "best",
    extra_meta: dict | None = None,
) -> str:
    """Fetches full video details from ClassX/AppX video endpoints and merges fallback URLs."""
    collected_urls = []

    def _add_urls(joined_str: str):
        if not joined_str:
            return
        for part in joined_str.split("||"):
            p = part.strip()
            if p and p not in collected_urls:
                collected_urls.append(p)

    if item_data:
        if extra_meta is not None and not extra_meta.get("cookie"):
            c_hdr = _extract_cookie_header(item_data)
            if c_hdr:
                extra_meta["cookie"] = c_hdr
        _add_urls(extract_best_video_url(item_data, preferred_resolution=preferred_resolution))

    # Only short-circuit from item_data if we already have an active non-DRM stream
    if _has_active_non_drm(collected_urls):
        res_str = "||".join(collected_urls[:8])
        LOGGER.info(f"[VideoURL Direct] id={video_id} -> {res_str[:160]}")
        return res_str

    if video_id:
        headers_noauth = {
            k: v for k, v in headers.items() if k.lower() not in ("authorization", "user-id")
        }
        item_ytflag = 1 if (isinstance(item_data, dict) and str(item_data.get("ytFlag", "0")).strip() == "1") else 0
        alt_ytflag = 0 if item_ytflag == 1 else 1
        endpoints = [
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={item_ytflag}&folder_wise_course=1",
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={item_ytflag}&folder_wise_course=0",
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={alt_ytflag}&folder_wise_course=1",
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={alt_ytflag}&folder_wise_course=0",
            f"{api_base}/get/getVideoDetails?course_id={batch_id}&video_id={video_id}",
        ]
        for vid_api in endpoints:
            vid_res = await fetch(session, vid_api, headers)
            if not isinstance(vid_res, dict) or not vid_res.get("data"):
                vid_res = await fetch(session, vid_api, headers_noauth)
            if not isinstance(vid_res, dict):
                continue
            vid_data = vid_res.get("data", {})
            if isinstance(vid_data, list) and vid_data:
                vid_data = vid_data[0]
            if isinstance(vid_data, dict) and vid_data:
                diag_fields = {
                    k: str(vid_data.get(k))[:80]
                    for k in (
                        "enc_type",
                        "hls_stream_type",
                        "uhs_version",
                        "cookie_key",
                        "drm_license_url",
                        "file_link",
                        "video_player_url",
                        "download_url_higher_version",
                        "embed_url",
                    )
                    if vid_data.get(k) not in (None, "", "0", 0, False)
                }
                enc_list = vid_data.get("encrypted_links") if isinstance(vid_data.get("encrypted_links"), list) else []
                enc_summary = []
                for el in enc_list[:6]:
                    if isinstance(el, dict):
                        q_lbl = el.get("quality") or el.get("resolution") or "?"
                        p_dec = _try_decrypt_url(el.get("path") or el.get("url") or "")
                        b1_dec = _try_decrypt_url(el.get("backup_url1") or el.get("backupUrl1") or "")
                        b2_dec = _try_decrypt_url(el.get("backup_url2") or el.get("backupUrl2") or "")
                        enc_summary.append(
                            f"{q_lbl}:{p_dec.split('?')[0][:75]}|b1={b1_dec.split('?')[0][:45]}|b2={b2_dec.split('?')[0][:45]}"
                        )
                LOGGER.info(
                    f"[VideoFieldDiag] id={video_id} enc_links={len(enc_list)} non_empty={diag_fields} items={enc_summary}"
                )
                if extra_meta is not None and not extra_meta.get("cookie"):
                    c_hdr = _extract_cookie_header(vid_data)
                    if c_hdr:
                        extra_meta["cookie"] = c_hdr
                _add_urls(extract_best_video_url(vid_data, preferred_resolution=preferred_resolution))
                if collected_urls:
                    break

        # Try get_mpd_drm_links endpoint if no active non-DRM URL was found yet
        if not _has_active_non_drm(collected_urls):
            drm_endpoints = [
                f"{api_base}/get/get_mpd_drm_links?videoid={video_id}&folder_wise_course=1",
                f"{api_base}/get/get_mpd_drm_links?videoid={video_id}&folder_wise_course=0",
            ]
            for drm_api in drm_endpoints:
                drm_res = await fetch(session, drm_api, headers)
                if not isinstance(drm_res, dict) or not drm_res.get("data"):
                    drm_res = await fetch(session, drm_api, headers_noauth)
                if not isinstance(drm_res, dict):
                    continue
                drm_data = drm_res.get("data")
                if isinstance(drm_data, list) and drm_data:
                    LOGGER.info(f"[MPD/DRM Links Found] id={video_id} count={len(drm_data)}")
                    _add_urls(
                        extract_best_video_url({"drm_links": drm_data}, preferred_resolution=preferred_resolution)
                    )
                    if collected_urls:
                        break
                elif isinstance(drm_data, dict) and drm_data:
                    LOGGER.info(f"[MPD/DRM Dict Found] id={video_id} keys={list(drm_data.keys())[:20]}")
                    _add_urls(extract_best_video_url(drm_data, preferred_resolution=preferred_resolution))
                    if collected_urls:
                        break

    if collected_urls:
        non_drm = sorted(
            [
                u for u in collected_urls
                if "/uploadvideo" not in u.lower() and "/drm/" not in u.lower() and "drm-hls" not in u.lower()
            ],
            key=lambda u: 1 if "transcoded-videos-legacy" in u.lower() else 0,
        )
        drm = [
            u for u in collected_urls
            if "/drm/" in u.lower() or "drm-hls" in u.lower()
        ]
        legacy = [u for u in collected_urls if "/uploadvideo" in u.lower()]
        final_list = (non_drm[:12] + drm[:12] + legacy[:4])
        res_str = "||".join(final_list)
        LOGGER.info(f"[VideoURL Resolved] id={video_id} -> {res_str[:160]}")
        return res_str

    LOGGER.error(f"[VideoURL Failed] No URL found for video_id={video_id}")
    return ""


PDF_FIELD_KEYS = (
    "pdf_link",
    "pdf_link2",
    "file_link",
    "pdfUrl",
    "work_sheet",
    "notes_link",
    "class_notes",
    "pdf_url",
    "ebook_link",
    "doc_link",
    "material_url",
    "study_material_link",
    "attach_link",
    "pdf_summary_link",
    "pdf2_summary_link",
    "lecture_summary_url",
    "pdf_url_2",
    "notes",
    "handout_link",
)

PDF_MATERIAL_TYPES = (
    "PDF",
    "NOTES",
    "DOCUMENT",
    "EBOOK",
    "STUDY_MATERIAL",
    "HANDOUT",
    "SHEET",
    "WORKSHEET",
    "BOOK",
    "DOC",
)


QUIZ_MATERIAL_TYPES = (
    "QUIZ",
    "QUIZ_V2",
    "TEST",
    "TEST_SERIES",
    "ONLINE_TEST",
    "LIVE_QUIZ",
    "LIVE_TEST",
    "MOCK_TEST",
)

QUIZ_JSON_URL_KEYS = (
    "test_questions_url",
    "test_questions_url_2",
    "questions_url",
    "test_question_url",
    "question_json",
    "json_url",
    "quiz_url",
    "file_url",
)


def _extract_quiz_id(item: dict) -> str:
    """Detect if a lecture/folder item has an attached Quiz / Test Series ID."""
    if not isinstance(item, dict):
        return ""

    mtype = str(item.get("material_type") or item.get("contentType") or item.get("type") or "").upper()
    for q_key in (
        "quiz_id",
        "test_id",
        "test_series_id",
        "quizId",
        "testId",
        "test_title_id",
        "quiz_title_id",
        "live_quiz_id",
        "testSeriesId",
        "quiz_master_id",
        "test_series_detail_id",
    ):
        val = item.get(q_key)
        sval = str(val).strip() if val is not None else ""
        if sval and sval.lower() not in ("", "0", "-1", "none", "null", "false", "undefined") and not sval.startswith("-"):
            return sval

    if mtype in QUIZ_MATERIAL_TYPES:
        fallback_id = item.get("id") or item.get("_id")
        sval = str(fallback_id).strip() if fallback_id is not None else ""
        if sval and sval not in ("0", "-1") and not sval.startswith("-"):
            return sval

    return ""


def _extract_questions_list_from_payload(payload) -> list[dict]:
    """Extract question dicts from either a top-level JSON array or nested dict keys."""
    if isinstance(payload, list) and len(payload) > 0:
        return [q for q in payload if isinstance(q, dict)]
    if isinstance(payload, dict):
        for k in ("data", "questions", "question_list"):
            val = payload.get(k)
            if isinstance(val, list) and len(val) > 0:
                return [q for q in val if isinstance(q, dict)]
            if isinstance(val, dict):
                nested = _extract_questions_list_from_payload(val)
                if nested:
                    return nested
    return []


async def _fetch_questions_from_json_url(session, raw_url: str, headers: dict) -> list[dict]:
    """Fetch ClassX external quiz JSON URL (tries with API headers then clean browser headers)."""
    dec_url = _try_decrypt_url(str(raw_url or "").strip())
    if not dec_url:
        return []
    for hdr in (headers, {"User-Agent": "Mozilla/5.0"}):
        res = await fetch(session, dec_url, hdr)
        qlist = _extract_questions_list_from_payload(res)
        if qlist:
            return qlist
    return []


async def fetch_quiz_questions(
    session, api_base: str, batch_id, quiz_id: str, headers: dict, item_data: dict | None = None
) -> list[dict]:
    """Fetch quiz questions & answers from inline fields, test_title_by_id JSON URLs, or ClassX endpoints."""
    if isinstance(item_data, dict):
        inline_q = _extract_questions_list_from_payload(item_data)
        if inline_q:
            return inline_q

        for qurl_key in QUIZ_JSON_URL_KEYS:
            raw_qu = item_data.get(qurl_key)
            if isinstance(raw_qu, str) and raw_qu.strip():
                qlist = await _fetch_questions_from_json_url(session, raw_qu, headers)
                if qlist:
                    return qlist

    headers_noauth = {
        k: v for k, v in (headers or {}).items()
        if k.lower() not in ("authorization", "user-id")
    }
    endpoints = [
        f"{api_base}/get/test_title_by_id?id={quiz_id}",
        f"{api_base}/get/test_question_list?test_id={quiz_id}&course_id={batch_id}",
        f"{api_base}/get/get_test_questions?test_id={quiz_id}&course_id={batch_id}",
        f"{api_base}/get/get_test_question_list?test_id={quiz_id}&course_id={batch_id}",
        f"{api_base}/get/livecoursetestbyid?courseid={batch_id}&testid={quiz_id}",
        f"{api_base}/get/testquestionbytestid?testid={quiz_id}&courseid={batch_id}",
        f"{api_base}/get/test_titlev2?test_id={quiz_id}&course_id={batch_id}",
        f"{api_base}/get/quiz_questions?quiz_id={quiz_id}&course_id={batch_id}",
    ]
    for ep in endpoints:
        res = await fetch(session, ep, headers)
        if not res and headers_noauth:
            res = await fetch(session, ep, headers_noauth)
        qlist = _extract_questions_list_from_payload(res)
        if qlist:
            return qlist

        if isinstance(res, dict):
            data_obj = res.get("data") if isinstance(res.get("data"), dict) else res
            if isinstance(data_obj, dict):
                for qurl_key in QUIZ_JSON_URL_KEYS:
                    raw_qu = data_obj.get(qurl_key)
                    if isinstance(raw_qu, str) and raw_qu.strip():
                        qlist = await _fetch_questions_from_json_url(session, raw_qu, headers)
                        if qlist:
                            return qlist
    return []


def _clean_quiz_html_fragment(raw_val) -> str:
    """Strip inline <style> blocks embedded by ClassX inside question/option/solution HTML."""
    s = str(raw_val or "").strip()
    if not s:
        return ""
    return re.sub(r"<style\b[^>]*>.*?</style>", "", s, flags=re.I | re.S).strip()


def build_quiz_html_content(quiz_title: str, subject_name: str, chapter_name: str, questions: list[dict]) -> str:
    """Builds a clean, self-contained, interactive HTML file for the quiz."""
    safe_title = html.escape(quiz_title)
    safe_sub = html.escape(subject_name)
    safe_chap = html.escape(chapter_name)

    cards_html = []
    for idx, q in enumerate(questions, start=1):
        if not isinstance(q, dict):
            continue
        q_text = _clean_quiz_html_fragment(
            q.get("question")
            or q.get("question_title")
            or q.get("ques")
            or q.get("question_eng")
            or q.get("question_hindi")
            or q.get("title")
            or f"Question {idx}"
        )
        for img_k in ("question_image", "image_link_1", "image_link_2", "image_link_3"):
            img_u = str(q.get(img_k) or "").strip()
            if img_u.startswith(("http://", "https://")):
                q_text += f'<div><img src="{html.escape(img_u, quote=True)}" style="max-width:100%;margin-top:8px;border-radius:8px;" /></div>'

        ans_raw = str(
            q.get("answer")
            or q.get("correct_option")
            or q.get("correct_ans")
            or q.get("correct_answer")
            or q.get("right_option")
            or q.get("ans")
            or ""
        ).strip().upper()
        solution = _clean_quiz_html_fragment(
            q.get("solution")
            or q.get("solution_text")
            or q.get("explanation")
            or q.get("description")
            or "No detailed explanation provided."
        )

        options = []
        raw_opts_list = q.get("options")
        if isinstance(raw_opts_list, list) and raw_opts_list:
            for opt_idx, opt_entry in enumerate(raw_opts_list[:6], start=1):
                if isinstance(opt_entry, dict):
                    opt_val = _clean_quiz_html_fragment(
                        opt_entry.get("text")
                        or opt_entry.get("option")
                        or opt_entry.get("title")
                        or opt_entry.get("value")
                        or ""
                    )
                    opt_is_corr = bool(opt_entry.get("is_correct") or opt_entry.get("correct"))
                else:
                    opt_val = _clean_quiz_html_fragment(opt_entry)
                    opt_is_corr = False
                if opt_val:
                    letter = chr(64 + opt_idx)
                    is_correct = opt_is_corr or (
                        ans_raw == letter
                        or ans_raw == str(opt_idx)
                        or ans_raw == f"OPTION_{opt_idx}"
                    )
                    options.append((letter, opt_val, is_correct))
        else:
            for opt_idx, opt_keys in enumerate(
                [
                    ("option_1", "option1", "opt1", "a", "option_a"),
                    ("option_2", "option2", "opt2", "b", "option_b"),
                    ("option_3", "option3", "opt3", "c", "option_c"),
                    ("option_4", "option4", "opt4", "d", "option_d"),
                    ("option_5", "option5", "opt5", "e", "option_e"),
                ],
                start=1,
            ):
                opt_val = ""
                for k in opt_keys:
                    if q.get(k) not in (None, ""):
                        opt_val = _clean_quiz_html_fragment(q.get(k))
                        break
                opt_img = str(q.get(f"option_image_{opt_idx}") or "").strip()
                if opt_img.startswith(("http://", "https://")):
                    opt_val += f' <img src="{html.escape(opt_img, quote=True)}" style="max-width:220px;vertical-align:middle;" />'
                if opt_val:
                    letter = chr(64 + opt_idx)
                    is_correct = (
                        ans_raw == letter
                        or ans_raw == str(opt_idx)
                        or ans_raw == f"OPTION_{opt_idx}"
                    )
                    options.append((letter, opt_val, is_correct))

        opts_markup = []
        correct_label = ans_raw or "N/A"
        for letter, opt_val, is_corr in options:
            if is_corr:
                correct_label = f"{letter}"
            corr_attr = "true" if is_corr else "false"
            opts_markup.append(
                f'<button class="opt-btn" data-correct="{corr_attr}" onclick="selectOpt(this)">'
                f'<span class="opt-tag">{letter}</span> <span>{opt_val}</span></button>'
            )

        cards_html.append(f"""
        <div class="q-card">
            <div class="q-num">Question {idx} of {len(questions)}</div>
            <div class="q-text">{q_text}</div>
            <div class="opts">{''.join(opts_markup)}</div>
            <button class="ans-toggle" onclick="toggleAns(this)">👁 Show Answer & Explanation</button>
            <div class="ans-box" style="display:none;">
                <div><strong>✅ Correct Answer:</strong> {html.escape(correct_label)}</div>
                <div class="sol-text"><strong>💡 Explanation:</strong> {solution}</div>
            </div>
        </div>
        """)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{safe_title} - Interactive Quiz</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 16px; }}
  .container {{ max-width: 780px; margin: 0 auto; }}
  .header {{ background: linear-gradient(135deg, #1e293b, #334155); padding: 20px; border-radius: 14px; margin-bottom: 20px; border: 1px solid #475569; }}
  .header h1 {{ margin: 0 0 8px 0; font-size: 1.35rem; color: #38bdf8; }}
  .meta {{ font-size: 0.9rem; color: #cbd5e1; }}
  .q-card {{ background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 18px; margin-bottom: 16px; }}
  .q-num {{ font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.05em; color: #94a3b8; margin-bottom: 6px; }}
  .q-text {{ font-size: 1.05rem; line-height: 1.55; margin-bottom: 14px; }}
  .opts {{ display: flex; flex-direction: column; gap: 8px; }}
  .opt-btn {{ display: flex; align-items: flex-start; gap: 10px; text-align: left; background: #0f172a; color: #f1f5f9; border: 1px solid #334155; padding: 11px 14px; border-radius: 8px; cursor: pointer; font-size: 0.96rem; transition: 0.15s; }}
  .opt-btn:hover {{ border-color: #38bdf8; }}
  .opt-tag {{ font-weight: bold; color: #38bdf8; min-width: 22px; }}
  .opt-btn.correct {{ background: #064e3b; border-color: #10b981; color: #ecfdf5; }}
  .opt-btn.wrong {{ background: #7f1d1d; border-color: #ef4444; color: #fef2f2; }}
  .ans-toggle {{ margin-top: 12px; background: #334155; color: #e2e8f0; border: none; padding: 8px 12px; border-radius: 6px; cursor: pointer; font-size: 0.85rem; }}
  .ans-box {{ margin-top: 10px; padding: 12px; background: #0f172a; border-left: 3px solid #10b981; border-radius: 6px; font-size: 0.92rem; line-height: 1.5; }}
  .sol-text {{ margin-top: 6px; color: #cbd5e1; }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>📝 {safe_title}</h1>
    <div class="meta">📚 <strong>Subject:</strong> {safe_sub} &nbsp;|&nbsp; 📂 <strong>Chapter:</strong> {safe_chap} &nbsp;|&nbsp; ❓ <strong>Questions:</strong> {len(questions)}</div>
  </div>
  {''.join(cards_html)}
</div>
<script>
function selectOpt(btn) {{
  const parent = btn.parentElement;
  const all = parent.querySelectorAll('.opt-btn');
  all.forEach(b => {{
    if (b.dataset.correct === 'true') b.classList.add('correct');
  }});
  if (btn.dataset.correct !== 'true') btn.classList.add('wrong');
}}
function toggleAns(btn) {{
  const box = btn.nextElementSibling;
  box.style.display = box.style.display === 'none' ? 'block' : 'none';
}}
</script>
</body>
</html>"""


def _pick_smart_forum_chapter(subject_name: str, chapter_name: str) -> str:
    clean_sub = " ".join(str(subject_name or "General").split()).strip()
    clean_chap = " ".join(str(chapter_name or "").split()).strip()

    if "strategy" in clean_sub.lower():
        return clean_sub
    if not clean_chap or clean_chap.lower() in GENERIC_CONTAINER_NAMES:
        return clean_sub
    return clean_chap


def _normalize_pair_title(title: str, extra_stop_words: set[str] | None = None) -> str:
    """Normalize a lecture/PDF title so matching Video & PDF pair together cleanly."""
    if not title:
        return ""
    s = str(title).lower()
    s = re.sub(r"^0*\d{1,3}\s*[\.\-\)\:\s]+", "", s)
    s = re.sub(r"[\-\_\|\:\.\(\)\[\]/]+", " ", s)
    noise_words = {
        "video", "videos", "lecture", "lectures", "lec", "class", "classes",
        "pdf", "pdfs", "notes", "note", "handwritten", "worksheet", "work",
        "sheet", "solution", "solutions", "sol", "quiz", "test", "part", "hd",
        "live", "recorded", "practice", "ebook",
    }
    if extra_stop_words:
        noise_words = noise_words | extra_stop_words
    tokens = [t for t in s.split() if t and t not in noise_words]
    return " ".join(tokens).strip()


def _interleave_chapter_items(items: list, chapter_name: str = "", subject_name: str = "") -> list:
    """
    Pairs Videos and matching PDFs/Notes/Quizzes (by lecture number + part number OR unique title):
    Lecture 1 Video -> Lecture 1 PDF -> Lecture 2 Video -> Lecture 2 PDF -> ...
    And ensures unpaired PDFs stay in app sequence after Videos without mis-attaching by chapter name.
    """
    if not items:
        return []

    ctx_tokens = {
        tok
        for txt in (chapter_name, subject_name)
        for tok in re.split(r"[^a-z0-9]+", str(txt or "").lower())
        if len(tok) >= 3
    }

    videos = []
    attachments = []

    for idx, it in enumerate(items):
        raw_title = str(it.get("Title") or it.get("title") or it.get("topic_name") or it.get("name") or "")
        lec_num = _extract_lecture_number(raw_title)
        part_num = _extract_part_number(raw_title)
        norm_title = _normalize_pair_title(raw_title, extra_stop_words=ctx_tokens)
        sort_key = _extract_sort_key(it)
        sort_param = _parse_sorting_param(it)
        mtype = str(it.get("material_type") or it.get("contentType") or it.get("type") or "").upper()
        has_vid = bool(extract_best_video_url(it)) or mtype == "VIDEO" or it.get("ytFlag") == 1
        has_any_pdf = any(
            isinstance(it.get(k), str) and it.get(k).strip().lower() not in ("", "0", "none", "null", "false", "undefined")
            for k in PDF_FIELD_KEYS
        )
        is_explicit_pdf = (mtype in PDF_MATERIAL_TYPES and not has_vid) or (
            not has_vid
            and has_any_pdf
            and not it.get("video_id")
            and mtype not in QUIZ_MATERIAL_TYPES
        )
        is_explicit_quiz = (
            mtype in QUIZ_MATERIAL_TYPES
            and not has_vid
            and it.get("ytFlag") != 1
        )
        kind_rank = 1 if is_explicit_pdf else (2 if is_explicit_quiz else 0)
        entry = (kind_rank, lec_num, part_num, norm_title, sort_key, idx, sort_param, it)

        if kind_rank == 0:
            videos.append(entry)
        else:
            attachments.append(entry)

    vid_distinct_sp = {v[6] for v in videos if v[6] is not None}
    use_sp_videos = len(vid_distinct_sp) > 1
    att_distinct_sp = {a[6] for a in attachments if a[6] is not None}
    use_sp_atts = len(att_distinct_sp) > 1

    if not videos:
        if use_sp_atts:
            attachments.sort(key=lambda x: (0 if x[6] is not None else 1, x[6] if x[6] is not None else 999999.0, x[4], x[0], x[5]))
        else:
            attachments.sort(key=lambda x: (x[4], x[0], x[5]))
        return [x[7] for x in attachments]

    if use_sp_videos:
        videos.sort(key=lambda x: (0 if x[6] is not None else 1, x[6] if x[6] is not None else 999999.0, 0 if x[1] < 999999 else 1, x[1], x[2], x[4], x[5]))
    else:
        videos.sort(key=lambda x: (0 if x[1] < 999999 else 1, x[1], x[2], x[4], x[5]))

    attached_by_vid: list[list] = [[] for _ in range(len(videos))]
    orphan_attachments = []

    for att in attachments:
        _, att_num, att_part, att_title, _, _, _, _ = att
        matched_v_idx = None

        # 1. Exact lecture number + part number match (tie-break with unique title similarity)
        if att_num < 999999:
            num_candidates = [vi for vi, v in enumerate(videos) if v[1] == att_num]
            if num_candidates:
                if att_part > 0:
                    part_candidates = [vi for vi in num_candidates if videos[vi][2] == att_part]
                    if part_candidates:
                        num_candidates = part_candidates
                matched_v_idx = num_candidates[0]
                if att_title:
                    for vi in num_candidates:
                        vt = videos[vi][3]
                        if vt and (vt == att_title or vt in att_title or att_title in vt):
                            matched_v_idx = vi
                            break

        # 2. Exact unique title match (only when non-generic title tokens remain after stripping chapter/subject)
        if matched_v_idx is None and att_title and len(att_title) >= 5:
            for vi, v in enumerate(videos):
                if v[3] and v[3] == att_title:
                    matched_v_idx = vi
                    break
            if matched_v_idx is None:
                best_len = 0
                for vi, v in enumerate(videos):
                    vt = v[3]
                    if vt and len(vt) >= 5 and (vt in att_title or att_title in vt):
                        score = min(len(vt), len(att_title))
                        if score > best_len:
                            best_len = score
                            matched_v_idx = vi

        if matched_v_idx is not None:
            attached_by_vid[matched_v_idx].append(att)
        else:
            orphan_attachments.append(att)

    ordered = []
    for vi, v in enumerate(videos):
        ordered.append(v[7])
        paired = sorted(attached_by_vid[vi], key=lambda x: (x[0], x[4], x[5]))
        ordered.extend(x[7] for x in paired)

    if use_sp_atts:
        orphan_attachments.sort(key=lambda x: (0 if x[6] is not None else 1, x[6] if x[6] is not None else 999999.0, x[0], x[4], x[5]))
    else:
        orphan_attachments.sort(key=lambda x: (x[0], x[4], x[5]))
    ordered.extend(x[7] for x in orphan_attachments)
    return ordered


async def _fetch_subtopics_or_concepts(session, api_base, batch_id, subject_id, topic_id, headers) -> list[dict]:
    endpoints = [
        f"{api_base}/get/allconceptfrmlivecourseclass?courseid={batch_id}&subjectid={subject_id}&topicid={topic_id}&start=-1",
        f"{api_base}/get/allsubtopicfrmlivecourseclass?courseid={batch_id}&subjectid={subject_id}&topicid={topic_id}&start=-1",
    ]
    for ep in endpoints:
        res = await fetch(session, ep, headers)
        data = res.get("data", []) if isinstance(res, dict) else []
        if isinstance(data, list) and len(data) > 0:
            return _sort_bottom_to_top(data)
    return []


async def _enqueue_content_items(
    session,
    api_base,
    batch_id,
    headers,
    items: list,
    subject_name: str,
    chapter_trail: str,
    token: str,
    userid,
    queue: asyncio.Queue,
    stats: dict,
    stop_check=None,
    primary_chapter_name: str = "",
    resolution: str = "best",
):
    clean_subject = " ".join(str(subject_name or "General").split())
    clean_chapter_trail = " ".join(str(chapter_trail or clean_subject).split())
    forum_chapter = _pick_smart_forum_chapter(
        clean_subject,
        primary_chapter_name or clean_chapter_trail.split("▸")[0],
    )

    ordered_items = _interleave_chapter_items(
        items,
        chapter_name=forum_chapter,
        subject_name=clean_subject,
    )

    for item in ordered_items:
        if stop_check and stop_check():
            stats["stopped"] = True
            return

        raw_title = (
            item.get("Title")
            or item.get("title")
            or item.get("topic_name")
            or item.get("name")
            or "Untitled"
        )
        title = " ".join(str(raw_title).split())
        item_trail = item.get("_custom_trail") or clean_chapter_trail
        timestamp = item.get("strtotime") or item.get("date_and_time") or ""
        material_type = str(
            item.get("material_type")
            or item.get("contentType")
            or item.get("type")
            or ""
        ).upper()

        valid_pdfs: list[tuple[str, str]] = []
        seen_pdf_urls = set()
        pdf_scan_keys = list(PDF_FIELD_KEYS)
        if material_type in PDF_MATERIAL_TYPES:
            pdf_scan_keys.extend(("download_link", "download_link2", "download_url", "url", "link", "path"))

        for pdf_field in pdf_scan_keys:
            raw_pdf = item.get(pdf_field, "")
            if not raw_pdf or not isinstance(raw_pdf, str):
                continue
            raw_pdf = raw_pdf.strip()
            if raw_pdf.lower() in ("0", "none", "null", "false", "undefined", ""):
                continue

            pdf_url = _try_decrypt_url(raw_pdf)
            if not pdf_url or not pdf_url.startswith("http"):
                continue

            norm_url = pdf_url.strip()
            if norm_url in seen_pdf_urls:
                continue

            lower_url = norm_url.lower().split("?")[0]
            if (
                lower_url.endswith((".m3u8", ".mp4", ".mpd", ".mkv"))
                or "/videos/" in lower_url
                or "vod.teachx.in" in lower_url
                or "transcoded-videos" in lower_url
            ):
                continue

            seen_pdf_urls.add(norm_url)
            valid_pdfs.append((pdf_field, norm_url))

        quiz_id = _extract_quiz_id(item)
        video_id = item.get("id") or item.get("_id") or item.get("video_id")

        # --- 1. VIDEO HANDLING (Always queued BEFORE PDFs) ---
        has_inline_video = bool(extract_best_video_url(item))
        is_explicit_pdf_only = material_type in PDF_MATERIAL_TYPES and not has_inline_video
        is_explicit_quiz_only = (
            material_type in QUIZ_MATERIAL_TYPES
            and not has_inline_video
            and item.get("ytFlag") != 1
        )
        is_video = (
            not is_explicit_pdf_only
            and not is_explicit_quiz_only
            and (
                material_type == "VIDEO"
                or item.get("ytFlag") == 1
                or has_inline_video
                or bool(video_id)
            )
        )

        if is_video and (video_id or has_inline_video):
            if stop_check and stop_check():
                stats["stopped"] = True
                return

            vid_meta: dict = {}
            final_vid_url = await resolve_single_video_url(
                session,
                api_base,
                batch_id,
                video_id,
                headers,
                item_data=item,
                preferred_resolution=resolution,
                extra_meta=vid_meta,
            )
            if final_vid_url:
                stats["scanned"] += 1
                await queue.put({
                    "url": final_vid_url,
                    "name": title,
                    "type": "video",
                    "video_id": video_id,
                    "resolution": resolution,
                    "cookie": vid_meta.get("cookie", ""),
                    "chapterName": forum_chapter,
                    "topicName": item_trail,
                    "subjectName": clean_subject,
                    "timestamp": timestamp,
                    "api_base": api_base,
                    "batch_id": batch_id,
                    "token": token,
                    "userid": userid,
                })

        # --- 2. MULTI-PDF HANDLING (Queued AFTER Video) ---
        total_item_pdfs = len(valid_pdfs)
        for idx, (pdf_field, norm_url) in enumerate(valid_pdfs, start=1):
            stats["scanned"] += 1
            exact_pdf_label = _resolve_exact_pdf_name(
                item,
                pdf_field,
                norm_url,
                title,
                idx,
                total_pdfs=total_item_pdfs,
                is_pdf_only=is_explicit_pdf_only,
            )
            await queue.put({
                "url": norm_url,
                "name": exact_pdf_label,
                "type": "pdf",
                "is_pdf": True,
                "chapterName": forum_chapter,
                "topicName": item_trail,
                "subjectName": clean_subject,
                "timestamp": timestamp,
                "api_base": api_base,
                "batch_id": batch_id,
                "token": token,
                "userid": userid,
            })

        # --- 3. QUIZ / ATTEMPT QUIZ -> INTERACTIVE HTML FILE (Supports standalone & lecture-attached quizzes) ---
        if quiz_id:
            if stop_check and stop_check():
                stats["stopped"] = True
                return

            seen_qids = stats.setdefault("_seen_quiz_ids", set())
            if quiz_id not in seen_qids:
                questions = await fetch_quiz_questions(session, api_base, batch_id, quiz_id, headers, item_data=item)
                if questions:
                    seen_qids.add(quiz_id)
                    quiz_label = f"{title} - Quiz" if "quiz" not in title.lower() else title
                    html_content = build_quiz_html_content(
                        quiz_label, clean_subject, item_trail, questions
                    )
                    virtual_quiz_url = f"{api_base.rstrip('/')}/quiz/{batch_id}/{quiz_id}"
                    stats["scanned"] += 1
                    await queue.put({
                        "url": virtual_quiz_url,
                        "name": quiz_label,
                        "type": "quiz_html",
                        "html_content": html_content,
                        "quiz_id": quiz_id,
                        "question_count": len(questions),
                        "chapterName": forum_chapter,
                        "topicName": item_trail,
                        "subjectName": clean_subject,
                        "timestamp": timestamp,
                        "api_base": api_base,
                        "batch_id": batch_id,
                        "token": token,
                        "userid": userid,
                    })


async def _fetch_folder_entries(session, api_base: str, batch_id, headers: dict, parent_id: str) -> list[dict]:
    """Fetch folder items trying folder_contentsv3 first, then folder_contentsv2 (with parent_id=0 fallback)."""
    pid_candidates = [str(parent_id)]
    if str(parent_id) == "-1":
        pid_candidates.append("0")

    for pid in pid_candidates:
        for ep in (
            f"{api_base}/get/folder_contentsv3?course_id={batch_id}&parent_id={pid}&start=-1",
            f"{api_base}/get/folder_contentsv2?course_id={batch_id}&parent_id={pid}&start=-1",
        ):
            res = await fetch(session, ep, headers)
            entries = res.get("data", []) if isinstance(res, dict) else []
            if isinstance(entries, list) and entries:
                return entries
    return []


async def _collect_folder_items_recursive(
    session,
    api_base: str,
    batch_id,
    headers: dict,
    parent_id: str,
    trail_prefix: str,
    stop_check=None,
) -> list[dict]:
    """Collect all items inside a chapter folder (merging LECTURES & CLASS PDF subfolders for pairing)."""
    if stop_check and stop_check():
        return []

    entries = await _fetch_folder_entries(session, api_base, batch_id, headers, parent_id)
    if not entries:
        return []

    ordered_entries = _sort_bottom_to_top(entries)
    collected = []

    for entry in ordered_entries:
        if not isinstance(entry, dict):
            continue
        mtype = str(entry.get("material_type") or entry.get("type") or "").upper()
        if mtype == "FOLDER" or entry.get("is_folder") in (1, True, "1"):
            fid = str(entry.get("id") or entry.get("folder_id") or entry.get("_id") or "")
            fname = " ".join(str(entry.get("Title") or entry.get("title") or entry.get("name") or "").split())
            if fid:
                next_trail = f"{trail_prefix} ▸ {fname}" if (trail_prefix and fname) else (fname or trail_prefix)
                sub_items = await _collect_folder_items_recursive(
                    session, api_base, batch_id, headers, fid, next_trail, stop_check
                )
                collected.extend(sub_items)
        else:
            if trail_prefix:
                entry["_custom_trail"] = trail_prefix
            collected.append(entry)

    return collected


async def _crawl_folder_tree(
    session,
    api_base: str,
    batch_id,
    headers: dict,
    parent_id: str,
    root_folder_name: str,
    folder_trail: list[str],
    token: str,
    userid,
    queue: asyncio.Queue,
    stats: dict,
    stop_check=None,
    resolution: str = "best",
):
    """Crawls folder-based courses chapter-by-chapter and pairs LECTURES + CLASS PDF in exact app order."""
    if stop_check and stop_check():
        stats["stopped"] = True
        return

    entries = await _fetch_folder_entries(session, api_base, batch_id, headers, parent_id)
    if not entries:
        return

    ordered_entries = _sort_bottom_to_top(entries)

    folders = []
    files = []
    for entry in ordered_entries:
        if not isinstance(entry, dict):
            continue
        mtype = str(entry.get("material_type") or entry.get("type") or "").upper()
        if mtype == "FOLDER" or entry.get("is_folder") in (1, True, "1"):
            folders.append(entry)
        else:
            files.append(entry)

    # Ensure video/lecture folders are processed before PDF-only folders at the same level
    folders.sort(
        key=lambda f: (
            1
            if any(
                w in str(f.get("Title") or f.get("title") or f.get("name") or "").lower()
                for w in ("pdf", "notes", "ebook", "sheet", "worksheet")
            )
            and not any(
                w in str(f.get("Title") or f.get("title") or f.get("name") or "").lower()
                for w in ("video", "lecture", "class")
            )
            else 0
        )
    )

    if files:
        sub_trail = [f for f in folder_trail if f.lower() != root_folder_name.lower()]
        caption_chapter = " ▸ ".join(sub_trail) if sub_trail else root_folder_name
        primary_chap = _pick_smart_forum_chapter(
            root_folder_name,
            sub_trail[0] if sub_trail else root_folder_name,
        )
        await _enqueue_content_items(
            session,
            api_base,
            batch_id,
            headers,
            files,
            root_folder_name,
            caption_chapter,
            token,
            userid,
            queue,
            stats,
            stop_check,
            primary_chapter_name=primary_chap,
            resolution=resolution,
        )

    for folder in folders:
        if stop_check and stop_check():
            stats["stopped"] = True
            return

        fid = str(folder.get("id") or folder.get("folder_id") or folder.get("_id") or "")
        fname = " ".join(
            str(folder.get("Title") or folder.get("title") or folder.get("name") or "Folder").split()
        )
        if not fid:
            continue

        if not root_folder_name:
            await _crawl_folder_tree(
                session,
                api_base,
                batch_id,
                headers,
                fid,
                fname,
                [],
                token,
                userid,
                queue,
                stats,
                stop_check,
                resolution=resolution,
            )
        else:
            primary_chap = _pick_smart_forum_chapter(root_folder_name, fname)
            chapter_items = await _collect_folder_items_recursive(
                session, api_base, batch_id, headers, fid, fname, stop_check
            )
            if chapter_items:
                await _enqueue_content_items(
                    session,
                    api_base,
                    batch_id,
                    headers,
                    chapter_items,
                    root_folder_name,
                    fname,
                    token,
                    userid,
                    queue,
                    stats,
                    stop_check,
                    primary_chapter_name=primary_chap,
                    resolution=resolution,
                )


async def _scan_course_level_quizzes(
    session,
    api_base: str,
    batch_id,
    headers: dict,
    token: str,
    userid,
    queue: asyncio.Queue,
    stats: dict,
    stop_check=None,
):
    """Scan course-level test/quiz endpoints across AppX/ClassX apps and emit HTML quizzes."""
    if stop_check and stop_check():
        return
    test_list_endpoints = [
        f"{api_base}/get/get_live_test?course_id={batch_id}&start=-1",
        f"{api_base}/get/get_live_test?courseid={batch_id}&start=-1",
        f"{api_base}/get/livecoursetest?courseid={batch_id}&start=-1",
        f"{api_base}/get/test_title_list?course_id={batch_id}&start=-1",
        f"{api_base}/get/get_all_test_by_course?course_id={batch_id}&start=-1",
    ]
    seen_qids = stats.setdefault("_seen_quiz_ids", set())
    for ep in test_list_endpoints:
        if stop_check and stop_check():
            return
        res = await fetch(session, ep, headers)
        data = res.get("data", []) if isinstance(res, dict) else []
        if not isinstance(data, list) or not data:
            continue
        for t in _sort_bottom_to_top(data):
            if stop_check and stop_check():
                stats["stopped"] = True
                return
            if not isinstance(t, dict):
                continue
            qid = _extract_quiz_id(t) or str(t.get("id") or t.get("test_id") or t.get("testid") or "").strip()
            if not qid or qid in ("0", "-1") or qid.startswith("-") or qid in seen_qids:
                continue
            questions = await fetch_quiz_questions(session, api_base, batch_id, qid, headers, item_data=t)
            if not questions:
                continue
            seen_qids.add(qid)
            raw_title = t.get("Title") or t.get("title") or t.get("test_title") or t.get("name") or f"Quiz {qid}"
            title = " ".join(str(raw_title).split())
            quiz_label = f"{title} - Quiz" if "quiz" not in title.lower() else title
            html_content = build_quiz_html_content(quiz_label, "Quizzes & Tests", "Tests & Quizzes", questions)
            virtual_quiz_url = f"{api_base.rstrip('/')}/quiz/{batch_id}/{qid}"
            stats["scanned"] += 1
            await queue.put({
                "url": virtual_quiz_url,
                "name": quiz_label,
                "type": "quiz_html",
                "html_content": html_content,
                "quiz_id": qid,
                "question_count": len(questions),
                "chapterName": "Quizzes & Tests",
                "topicName": "Tests & Quizzes",
                "subjectName": "Quizzes & Tests",
                "timestamp": t.get("strtotime") or t.get("date_and_time") or "",
                "api_base": api_base,
                "batch_id": batch_id,
                "token": token,
                "userid": userid,
            })
        break


async def stream_batch_apnaex_logic(
    batch_id, api_base, token, userid, queue: asyncio.Queue, stats: dict, stop_check=None, selected_subjects=None, resolution: str = "best"
):
    headers = {
        "Client-Service": "Appx",
        "source": "website",
        "Auth-Key": "appxapi",
        "Authorization": token,
        "User-ID": str(userid),
        "User-Agent": "okhttp/4.9.1"
    }

    if not api_base.startswith("http"):
        api_base = f"https://{api_base}"

    try:
        async with aiohttp.ClientSession() as session:
            subjects_url = f"{api_base}/get/allsubjectfrmlivecourseclass?courseid={batch_id}&start=-1"
            r1 = await fetch(session, subjects_url, headers)

            subjects = r1.get("data", []) if isinstance(r1, dict) else []
            if not subjects:
                LOGGER.info(f"No standard subjects for batch {batch_id}, trying Content Folder tree...")
                await _crawl_folder_tree(
                    session,
                    api_base,
                    batch_id,
                    headers,
                    "-1",
                    "",
                    [],
                    token,
                    userid,
                    queue,
                    stats,
                    stop_check,
                    resolution=resolution,
                )
                await _scan_course_level_quizzes(
                    session, api_base, batch_id, headers, token, userid, queue, stats, stop_check
                )
                return

            for subject in subjects:
                if stop_check and stop_check():
                    stats["stopped"] = True
                    return

                si = subject.get("subjectid")
                sn = " ".join(str(subject.get("subject_name") or "General").split())
                if selected_subjects and sn.casefold() not in {str(x).casefold() for x in selected_subjects}:
                    continue

                topics_url = f"{api_base}/get/alltopicfrmlivecourseclass?courseid={batch_id}&subjectid={si}&start=-1"
                r2 = await fetch(session, topics_url, headers)
                raw_topics = r2.get("data", []) if isinstance(r2, dict) else []
                topics = _sort_bottom_to_top(raw_topics)

                for topic in topics:
                    if stop_check and stop_check():
                        stats["stopped"] = True
                        return

                    topic_id = topic.get("topicid") or topic.get("id") or topic.get("_id")
                    topic_name = " ".join(str(topic.get("topic_name") or topic.get("name") or "").split())
                    smart_chap = _pick_smart_forum_chapter(sn, topic_name)

                    subtopics = await _fetch_subtopics_or_concepts(
                        session, api_base, batch_id, si, topic_id, headers
                    )

                    if subtopics:
                        LOGGER.info(f"[Subtopics Found] Subject='{sn}' | Chapter='{topic_name}' -> Forum='{smart_chap}'")
                        merged_chapter_items = []
                        for sub in subtopics:
                            if stop_check and stop_check():
                                stats["stopped"] = True
                                return

                            concept_id = (
                                sub.get("conceptid")
                                or sub.get("subtopicid")
                                or sub.get("id")
                                or sub.get("_id")
                                or ""
                            )
                            sub_name = " ".join(
                                str(
                                    sub.get("concept_name")
                                    or sub.get("subtopic_name")
                                    or sub.get("topic_name")
                                    or sub.get("name")
                                    or ""
                                ).split()
                            )
                            parts = [p for p in (topic_name, sub_name) if p and p.lower() != sn.lower()]
                            clean_chapter_trail = " ▸ ".join(parts) if parts else sn

                            url = (
                                f"{api_base}/get/livecourseclassbycoursesubtopconceptapiv3"
                                f"?courseid={batch_id}&subjectid={si}&topicid={topic_id}&conceptid={concept_id}&start=-1"
                            )
                            res = await fetch(session, url, headers)
                            items = res.get("data", []) if isinstance(res, dict) else []
                            for it in items:
                                if isinstance(it, dict):
                                    it["_custom_trail"] = clean_chapter_trail
                                    merged_chapter_items.append(it)

                        if merged_chapter_items:
                            base_trail = topic_name if (topic_name and topic_name.lower() != sn.lower()) else sn
                            await _enqueue_content_items(
                                session, api_base, batch_id, headers, merged_chapter_items,
                                sn, base_trail, token, userid, queue, stats, stop_check,
                                primary_chapter_name=smart_chap,
                                resolution=resolution,
                            )
                        else:
                            subtopics = []

                    if not subtopics:
                        clean_chapter_trail = (
                            topic_name
                            if topic_name and topic_name.lower() != sn.lower()
                            else sn
                        )
                        url = (
                            f"{api_base}/get/livecourseclassbycoursesubtopconceptapiv3"
                            f"?courseid={batch_id}&subjectid={si}&topicid={topic_id}&conceptid=&start=-1"
                        )
                        res = await fetch(session, url, headers)
                        items = res.get("data", []) if isinstance(res, dict) else []
                        if items:
                            await _enqueue_content_items(
                                session, api_base, batch_id, headers, items,
                                sn, clean_chapter_trail, token, userid, queue, stats, stop_check,
                                primary_chapter_name=smart_chap,
                                resolution=resolution,
                            )

            await _scan_course_level_quizzes(
                session, api_base, batch_id, headers, token, userid, queue, stats, stop_check
            )
    except RateLimitError as rle:
        stats["rate_limited"] = str(rle)
        raise
    finally:
        stats["scan_done"] = True
        await queue.put(None)


async def extract_batch_apnaex_logic(batch_id, api_base, token, userid):
    queue = asyncio.Queue(maxsize=500)
    stats = {"scanned": 0, "scan_done": False, "rate_limited": None, "stopped": False}
    await stream_batch_apnaex_logic(batch_id, api_base, token, userid, queue, stats)
    all_data = []
    while not queue.empty():
        item = await queue.get()
        if item is not None:
            all_data.append(item)
    return all_data