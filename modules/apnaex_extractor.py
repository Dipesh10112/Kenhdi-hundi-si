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
    prioritized_non_drm = sorted(matched_non_drm + active_non_drm, key=_cdn_host_rank)
    prioritized_drm = sorted(matched_drm + active_drm, key=_cdn_host_rank)
    # Keep top candidates from EACH category so multiple qualities never push out file_link/legacy fallbacks
    candidate_pool = (
        prioritized_non_drm[:12]
        + prioritized_drm[:12]
        + legacy_links[:4]
    )
    for u in candidate_pool:
        if u not in seen:
            seen.add(u)
            ordered.append(u)

    return "||".join(ordered) if ordered else ""


def _cdn_host_rank(u: str) -> int:
    """Rank live Akamai/CloudFront/v2/v3 mirrors ahead of v1, transcoded Edge-Cache, and legacy hosts."""
    lu = u.lower()
    if (
        "akamai.net.in" in lu
        or "cloudfront.net" in lu
        or "transcoded-videos-v2.classx.co.in" in lu
        or "transcoded-videos-v3.classx.co.in" in lu
    ):
        return 0
    if "transcoded-videos-v1.classx.co.in" in lu:
        return 1
    if "transcoded-videos-legacy" in lu:
        return 3
    if "transcoded-recordings.classx.co.in" in lu or "transcoded-videos.classx.co.in" in lu:
        return 2
    return 1


def _has_active_non_drm(urls: list[str]) -> bool:
    return any(
        "/uploadvideo" not in u.lower()
        and "/drm/" not in u.lower()
        and "drm-hls" not in u.lower()
        for u in urls
    )


def extract_video_thumbnail(video_data: dict) -> str:
    """Extract and decrypt video thumbnail URL from AppX/ClassX video metadata."""
    if isinstance(video_data, list) and video_data:
        video_data = video_data[0]
    if not isinstance(video_data, dict):
        return ""

    merged = dict(video_data)
    for nested_key in ("video_details", "details", "video_data", "media"):
        if isinstance(video_data.get(nested_key), dict) and video_data[nested_key]:
            merged.update(video_data[nested_key])

    for key in (
        "thumbnail",
        "video_thumbnail",
        "video_thumb",
        "thumbnail_url",
        "thumb",
        "thumb_url",
        "yt_thumbnail",
        "yt_thumb",
        "poster",
        "poster_url",
        "image",
        "image_url",
        "img",
        "img_url",
        "pic",
        "photo",
        "cover",
        "cover_image",
        "banner",
        "lecture_thumbnail",
        "class_thumbnail",
        "preview_image",
    ):
        raw_val = merged.get(key)
        if not raw_val or not isinstance(raw_val, str):
            continue
        dec = _try_decrypt_url(raw_val)
        if dec and dec.startswith(("http://", "https://")):
            return dec
    return ""


def _extract_first_image_url(obj: dict, keys: tuple[str, ...]) -> str:
    """Return the first decrypted http/https image URL matching any key in `keys`."""
    if not isinstance(obj, dict):
        return ""
    for key in keys:
        raw_val = obj.get(key)
        if not raw_val or not isinstance(raw_val, str):
            continue
        dec = _try_decrypt_url(raw_val)
        if dec and dec.startswith(("http://", "https://")):
            return dec
    return ""


def extract_topic_thumbnail(item_data: dict) -> str:
    """Extract chapter/topic/subject/folder thumbnail URL from AppX/ClassX metadata."""
    if isinstance(item_data, list) and item_data:
        item_data = item_data[0]
    if not isinstance(item_data, dict):
        return ""
    return _extract_first_image_url(
        item_data,
        (
            "topic_logo",
            "topic_thumbnail",
            "topic_image",
            "topic_thumb",
            "chapter_logo",
            "chapter_thumbnail",
            "chapter_image",
            "subject_logo",
            "subject_thumbnail",
            "subject_image",
            "folder_logo",
            "folder_thumbnail",
            "folder_image",
            "thumbnail",
            "thumbnail_url",
            "thumb",
            "thumb_url",
            "image",
            "image_url",
            "img",
            "img_url",
            "logo",
            "logo_url",
            "icon",
            "icon_url",
            "banner",
            "banner_url",
            "poster",
            "cover",
            "pic",
            "photo",
        ),
    )


def extract_batch_thumbnail(course_data: dict) -> str | None:
    """Extract and decrypt the batch/course thumbnail URL from AppX/ClassX course metadata."""
    if isinstance(course_data, list) and course_data:
        course_data = course_data[0]
    if not isinstance(course_data, dict):
        return None
    found = _extract_first_image_url(
        course_data,
        (
            "course_thumbnail",
            "thumbnail",
            "thumb",
            "thumbnail_url",
            "thumb_url",
            "course_image",
            "banner",
            "banner_url",
            "poster",
            "poster_url",
            "image",
            "image_url",
            "cover",
            "course_logo",
            "logo",
        ),
    )
    return found or None


async def fetch_batch_thumbnail(api_base: str, batch_id, token: str = "", userid: str = "") -> str | None:
    """Fetch batch thumbnail URL from AppX/ClassX course endpoints when missing from DB."""
    if not api_base or not batch_id:
        return None
    base = api_base.strip().rstrip("/")
    if not base.startswith("http"):
        base = f"https://{base}"
    clean_tok = str(token or "").replace("Bearer ", "").strip()
    uid = str(userid or "").strip()
    hdrs = {
        "User-Agent": "okhttp/4.9.1",
        "Accept-Encoding": "gzip",
        "client-service": "Appx",
        "auth-key": "appxapi",
        "source": "website",
        "user-id": uid,
        "authorization": clean_tok,
        "language": "en",
    }
    try:
        async with aiohttp.ClientSession() as session:
            for ep in (
                f"{base}/get/course_by_id?id={batch_id}",
                f"{base}/get/coursedetails?id={batch_id}",
                f"{base}/get/mycoursev2?userid={uid}" if uid else "",
                f"{base}/get/mycourse?userid={uid}" if uid else "",
            ):
                if not ep:
                    continue
                res = await fetch(session, ep, hdrs)
                if not isinstance(res, dict):
                    continue
                data = res.get("data")
                if isinstance(data, dict):
                    thumb = extract_batch_thumbnail(data)
                    if thumb:
                        return thumb
                elif isinstance(data, list):
                    for item in data:
                        if not isinstance(item, dict):
                            continue
                        item_id = str(item.get("id") or item.get("_id") or item.get("course_id") or "").strip()
                        if len(data) == 1 or item_id == str(batch_id).strip():
                            thumb = extract_batch_thumbnail(item)
                            if thumb:
                                return thumb
    except Exception as e:
        LOGGER.warning(f"Could not fetch batch thumbnail for {batch_id}: {e}")
    return None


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
        if extra_meta is not None:
            if not extra_meta.get("cookie"):
                c_hdr = _extract_cookie_header(item_data)
                if c_hdr:
                    extra_meta["cookie"] = c_hdr
            if not extra_meta.get("thumbnail"):
                item_thumb = extract_video_thumbnail(item_data)
                if item_thumb:
                    extra_meta["thumbnail"] = item_thumb
        _add_urls(extract_best_video_url(item_data, preferred_resolution=preferred_resolution))

    # Only short-circuit from item_data if we already have an active non-DRM stream
    if _has_active_non_drm(collected_urls):
        res_str = "||".join(collected_urls[:8])
        has_thumb = bool(extra_meta and extra_meta.get("thumbnail"))
        if not has_thumb and isinstance(item_data, dict):
            img_keys = {k: str(item_data.get(k))[:60] for k in item_data if any(w in k.lower() for w in ("thumb", "img", "image", "poster", "pic", "photo", "cover"))}
            LOGGER.info(f"[VideoURL Direct] id={video_id} thumb=None img_keys={img_keys} -> {res_str[:130]}")
        else:
            LOGGER.info(f"[VideoURL Direct] id={video_id} thumb=OK -> {res_str[:140]}")
        return res_str

    if video_id:
        item_ytflag = 1 if (isinstance(item_data, dict) and str(item_data.get("ytFlag", "0")).strip() == "1") else 0
        alt_ytflag = 0 if item_ytflag == 1 else 1
        endpoints = [
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={item_ytflag}&folder_wise_course=1",
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={item_ytflag}&folder_wise_course=0",
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={alt_ytflag}&folder_wise_course=1",
            f"{api_base}/get/fetchVideoDetailsById?course_id={batch_id}&video_id={video_id}&ytflag={alt_ytflag}&folder_wise_course=0",
        ]
        headers_android = {**headers, "source": "android"}
        working_ep = ""
        for vid_api in endpoints:
            vid_res = await fetch(session, vid_api, headers)
            if not isinstance(vid_res, dict):
                continue
            vid_data = vid_res.get("data", {})
            if isinstance(vid_data, list) and vid_data:
                vid_data = vid_data[0]
            if isinstance(vid_data, dict) and vid_data:
                working_ep = vid_api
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
                        "download_url_lower_version",
                        "hls_url",
                        "stream_url",
                        "recording_url",
                        "play_url",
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
                if extra_meta is not None:
                    if not extra_meta.get("cookie"):
                        c_hdr = _extract_cookie_header(vid_data)
                        if c_hdr:
                            extra_meta["cookie"] = c_hdr
                    if not extra_meta.get("thumbnail"):
                        vid_thumb = extract_video_thumbnail(vid_data)
                        if vid_thumb:
                            extra_meta["thumbnail"] = vid_thumb
                    if _extract_quiz_refs(vid_data) or any(vid_data.get(k) for k in QUIZ_JSON_URL_KEYS):
                        extra_meta.setdefault("quiz_items", []).append(vid_data)
                _add_urls(extract_best_video_url(vid_data, preferred_resolution=preferred_resolution))
                if collected_urls:
                    break

        # If only /drm/ links were returned, check Android source once on the working endpoint for non-DRM links
        if working_ep and not _has_active_non_drm(collected_urls):
            android_res = await fetch(session, working_ep, headers_android)
            if isinstance(android_res, dict) and android_res.get("data"):
                ad = android_res.get("data")
                if isinstance(ad, list) and ad:
                    ad = ad[0]
                if isinstance(ad, dict):
                    _add_urls(extract_best_video_url(ad, preferred_resolution=preferred_resolution))

        # Try get_mpd_drm_links endpoint if no active non-DRM URL was found yet
        if not _has_active_non_drm(collected_urls):
            drm_endpoints = [
                f"{api_base}/get/get_mpd_drm_links?videoid={video_id}&folder_wise_course=1",
                f"{api_base}/get/get_mpd_drm_links?videoid={video_id}&folder_wise_course=0",
            ]
            for drm_api in drm_endpoints:
                drm_res = await fetch(session, drm_api, headers)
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
            key=_cdn_host_rank,
        )
        drm = sorted(
            [
                u for u in collected_urls
                if "/drm/" in u.lower() or "drm-hls" in u.lower()
            ],
            key=_cdn_host_rank,
        )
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


def _extract_pdf_url_from_item(item: dict, preferred_field: str = "", old_url: str = "") -> str:
    """Extract and decrypt a fresh PDF URL from an item or video details dict."""
    if not isinstance(item, dict):
        return ""
    candidate_fields = list(PDF_FIELD_KEYS) + [
        "download_link", "download_link2", "download_url", "url", "link", "path",
    ]
    if preferred_field and preferred_field in candidate_fields:
        candidate_fields.remove(preferred_field)
        candidate_fields.insert(0, preferred_field)

    old_path = urlparse(str(old_url or "")).path if old_url else ""
    first_valid = ""
    for k in candidate_fields:
        raw = item.get(k, "")
        if not raw or not isinstance(raw, str):
            continue
        dec = _try_decrypt_url(raw.strip())
        if not dec or not dec.startswith("http"):
            continue
        lower_u = dec.lower().split("?")[0]
        if lower_u.endswith((".m3u8", ".mp4", ".mpd", ".mkv")) or "/videos/" in lower_u:
            continue
        if old_path and urlparse(dec).path == old_path:
            return dec
        if not first_valid:
            first_valid = dec
    return first_valid


async def resolve_single_pdf_url(
    session,
    api_base: str,
    batch_id,
    headers: dict,
    url_data: dict,
) -> tuple[str, str]:
    """Re-fetch a fresh signed PDF URL (and optional cookie) from ClassX/AppX endpoints."""
    video_id = url_data.get("video_id", "")
    pdf_field = url_data.get("pdf_field", "")
    old_url = str(url_data.get("url", "")).split("||")[0].strip()
    subject_id = url_data.get("subject_id", "")
    topic_id = url_data.get("topic_id", "")
    concept_id = url_data.get("concept_id", "")
    parent_id = url_data.get("parent_id", "")
    cookie_val = url_data.get("cookie", "")

    if video_id:
        fwc_order = (0, 1) if (subject_id and topic_id) else (1, 0)
        for ytflag in (0, 1):
            for fwc in fwc_order:
                ep = (
                    f"{api_base}/get/fetchVideoDetailsById"
                    f"?course_id={batch_id}&video_id={video_id}&ytflag={ytflag}&folder_wise_course={fwc}"
                )
                res = await fetch(session, ep, headers)
                vid_data = res.get("data", {}) if isinstance(res, dict) else {}
                if isinstance(vid_data, list) and vid_data:
                    vid_data = vid_data[0]
                if isinstance(vid_data, dict) and vid_data:
                    c_hdr = _extract_cookie_header(vid_data)
                    if c_hdr:
                        cookie_val = c_hdr
                    fresh = _extract_pdf_url_from_item(vid_data, preferred_field=pdf_field, old_url=old_url)
                    if fresh:
                        return fresh, cookie_val

    def _find_matching_item(rows: list[dict]) -> dict | None:
        vid_str = str(video_id or "").strip()
        old_path = urlparse(old_url).path if old_url else ""
        for r in rows:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("id") or r.get("_id") or r.get("video_id") or "").strip()
            if vid_str and rid == vid_str:
                return r
            if old_path:
                cand = _extract_pdf_url_from_item(r, preferred_field=pdf_field, old_url=old_url)
                if cand and urlparse(cand).path == old_path:
                    return r
        return None

    if subject_id and topic_id:
        rows = await _fetch_topic_concept_classes(
            session, api_base, batch_id, subject_id, topic_id, concept_id, headers
        )
        matched = _find_matching_item(rows)
        if matched:
            c_hdr = _extract_cookie_header(matched)
            if c_hdr:
                cookie_val = c_hdr
            fresh = _extract_pdf_url_from_item(matched, preferred_field=pdf_field, old_url=old_url)
            if fresh:
                return fresh, cookie_val

    if parent_id:
        rows = await _fetch_folder_entries(session, api_base, batch_id, headers, str(parent_id))
        matched = _find_matching_item(rows)
        if matched:
            c_hdr = _extract_cookie_header(matched)
            if c_hdr:
                cookie_val = c_hdr
            fresh = _extract_pdf_url_from_item(matched, preferred_field=pdf_field, old_url=old_url)
            if fresh:
                return fresh, cookie_val

    return old_url, cookie_val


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
    "quiz_questions_url",
    "quiz_question_url",
    "questions_url",
    "test_question_url",
    "question_url",
    "question_json",
    "questions_json",
    "quiz_json",
    "json_url",
    "quiz_url",
    "file_url",
)


def _is_valid_quiz_ref_val(val) -> str:
    sval = str(val).strip() if val is not None else ""
    if sval and sval.lower() not in ("", "0", "-1", "none", "null", "false", "undefined") and not sval.startswith("-"):
        return sval
    return ""


def _extract_quiz_refs(item: dict) -> list[tuple[str, str]]:
    """Extract all attached Quiz / Test IDs as ordered, deduplicated (id, kind) tuples."""
    if not isinstance(item, dict):
        return []

    mtype = str(item.get("material_type") or item.get("contentType") or item.get("type") or "").upper()
    quiz_keys = (
        "quiz_id",
        "quizId",
        "quiz_title_id",
        "live_quiz_id",
        "quiz_master_id",
    )
    test_keys = (
        "test_title_id",
        "test_id",
        "testId",
        "test_series_id",
        "testSeriesId",
        "test_series_detail_id",
    )

    refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for kind, keys in (("quiz", quiz_keys), ("test", test_keys)):
        for k in keys:
            sval = _is_valid_quiz_ref_val(item.get(k))
            if sval and (sval, kind) not in seen:
                seen.add((sval, kind))
                refs.append((sval, kind))

    if not refs and mtype in QUIZ_MATERIAL_TYPES:
        sval = _is_valid_quiz_ref_val(item.get("id") or item.get("_id"))
        if sval:
            kind = "test" if "TEST" in mtype else "quiz"
            refs.append((sval, kind))

    return refs


def _extract_quiz_ref(item: dict) -> tuple[str, str]:
    """Detect if a lecture/folder item has an attached Quiz or Test ID and return first (id, kind)."""
    refs = _extract_quiz_refs(item)
    return refs[0] if refs else ("", "")


def _extract_quiz_id(item: dict) -> str:
    """Detect if a lecture/folder item has an attached Quiz / Test Series ID."""
    return _extract_quiz_ref(item)[0]


def _looks_like_question_dict(q: dict) -> bool:
    """Return True if a dict looks like an actual quiz/test question rather than test metadata."""
    if not isinstance(q, dict):
        return False
    question_keys = (
        "question", "question_title", "ques", "question_eng", "question_hindi",
        "option_1", "option1", "opt1", "options", "option_a", "a",
        "question_image", "image_link_1",
    )
    return any(q.get(k) not in (None, "", []) for k in question_keys)


def _extract_questions_list_from_payload(payload) -> list[dict]:
    """Extract question dicts from either a top-level JSON array or nested dict keys."""
    if isinstance(payload, list) and len(payload) > 0:
        qs = [q for q in payload if _looks_like_question_dict(q)]
        if qs:
            return qs
    if isinstance(payload, dict):
        for k in ("data", "questions", "question_list", "questions_list", "quiz_questions", "test_questions", "items"):
            val = payload.get(k)
            if isinstance(val, list) and len(val) > 0:
                qs = [q for q in val if _looks_like_question_dict(q)]
                if qs:
                    return qs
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


def _quiz_response_matches_context(
    res_obj, batch_id, expected_title: str = "", strict_title_check: bool = False
) -> bool:
    """Guard against ClassX ID collisions (e.g., quiz_id colliding with a GK test in test_title_by_id)."""
    if not isinstance(res_obj, dict):
        return True
    data_obj = res_obj.get("data") if isinstance(res_obj.get("data"), dict) else res_obj
    if not isinstance(data_obj, dict):
        return True

    resp_cid = str(
        data_obj.get("course_id") or data_obj.get("courseid") or data_obj.get("batch_id") or ""
    ).strip()
    if resp_cid and resp_cid not in ("0", "-1", "none", "null") and batch_id:
        if resp_cid != str(batch_id).strip():
            return False

    if strict_title_check and expected_title:
        resp_title = str(
            data_obj.get("title") or data_obj.get("Title") or data_obj.get("test_title") or data_obj.get("quiz_title") or ""
        ).strip()
        if resp_title:
            exp_tokens = {w for w in re.findall(r"[a-z0-9]{3,}", expected_title.lower()) if w not in {"quiz", "test", "lecture", "class", "part", "maths", "math"}}
            resp_tokens = {w for w in re.findall(r"[a-z0-9]{3,}", resp_title.lower()) if w not in {"quiz", "test", "lecture", "class", "part"}}
            if exp_tokens and resp_tokens and not (exp_tokens & resp_tokens):
                return False
    return True


async def fetch_quiz_questions(
    session,
    api_base: str,
    batch_id,
    quiz_id: str,
    headers: dict,
    item_data: dict | None = None,
    quiz_kind: str = "auto",
) -> list[dict]:
    """Fetch quiz questions & answers from inline fields, quiz endpoints, or course-scoped test endpoints."""
    expected_title = ""
    if isinstance(item_data, dict):
        expected_title = str(
            item_data.get("Title") or item_data.get("title") or item_data.get("test_title") or item_data.get("name") or ""
        ).strip()
        inline_q = _extract_questions_list_from_payload(item_data)
        if inline_q:
            return inline_q

        for qurl_key in QUIZ_JSON_URL_KEYS:
            raw_qu = item_data.get(qurl_key)
            if isinstance(raw_qu, str) and raw_qu.strip():
                qlist = await _fetch_questions_from_json_url(session, raw_qu, headers)
                if qlist:
                    return qlist

    if quiz_kind not in ("quiz", "test"):
        quiz_kind = _extract_quiz_ref(item_data)[1] if isinstance(item_data, dict) else "quiz"
        if not quiz_kind:
            quiz_kind = "quiz"

    headers_noauth = {
        k: v for k, v in (headers or {}).items()
        if k.lower() not in ("authorization", "user-id")
    }

    uid = str((headers or {}).get("User-ID") or (headers or {}).get("User-Id") or "").strip()
    quiz_endpoints = [
        (f"{api_base}/get/quizquestion?start=-1&quizid={quiz_id}", False),
        (f"{api_base}/get/quizquestion?start=0&quizid={quiz_id}", False),
        (f"{api_base}/get/quiztitlebyid?quiz_title_id={quiz_id}" + (f"&userid={uid}" if uid else ""), False),
        (f"{api_base}/get/quiz_title_by_id?id={quiz_id}", False),
        (f"{api_base}/get/quiz_title_by_id?quiz_id={quiz_id}", False),
        (f"{api_base}/get/get_quiz_title_by_id?id={quiz_id}", False),
        (f"{api_base}/get/get_quiz_by_id?id={quiz_id}", False),
        (f"{api_base}/get/quiz_by_id?id={quiz_id}", False),
        (f"{api_base}/get/quiz_titlev2?quiz_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/quizquestionbyquizid?quizid={quiz_id}&courseid={batch_id}", False),
        (f"{api_base}/get/quizquestionbyquizid?quiz_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/get_quiz_questions_by_quiz_id?quiz_id={quiz_id}", False),
        (f"{api_base}/get/quiz_questions?quiz_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/quiz_questions?quiz_id={quiz_id}", False),
        (f"{api_base}/get/get_quiz_questions?quiz_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/get_quiz_questions?quiz_id={quiz_id}", False),
        (f"{api_base}/get/quiz_question_list?quiz_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/get_quiz_question_list?quiz_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/test_question_list?quiz_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/get_test_questions?quiz_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/livecoursequizbyid?courseid={batch_id}&quizid={quiz_id}", False),
        (f"{api_base}/get/livequizbyid?course_id={batch_id}&quiz_id={quiz_id}", False),
    ]
    ts_id_ctx = _is_valid_quiz_ref_val(
        (item_data or {}).get("test_series_id") or (item_data or {}).get("testseries_id")
    ) if isinstance(item_data, dict) else ""
    test_endpoints = [
        (f"{api_base}/get/test_title_by_id?id={quiz_id}" + (f"&userid={uid}" if uid else ""), quiz_kind == "quiz"),
        (f"{api_base}/get/test_question_list?test_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/get_test_questions?test_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/get_test_question_list?test_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/livecoursetestbyid?courseid={batch_id}&testid={quiz_id}", False),
        (f"{api_base}/get/testquestionbytestid?testid={quiz_id}&courseid={batch_id}", False),
        (f"{api_base}/get/test_titlev2?test_id={quiz_id}&course_id={batch_id}" + (f"&userid={uid}" if uid else ""), False),
        (f"{api_base}/get/test_titlev2?id={quiz_id}" + (f"&userid={uid}" if uid else ""), False),
        (f"{api_base}/get/testquestion?start=-1&testid={quiz_id}", False),
        (f"{api_base}/get/test_question?start=-1&testid={quiz_id}", False),
        (f"{api_base}/get/testquestionv2?testid={quiz_id}&courseid={batch_id}", False),
        (f"{api_base}/get/test_questionv2?test_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/get_test_by_id?id={quiz_id}" + (f"&userid={uid}" if uid else ""), False),
        (f"{api_base}/get/test_question_list?test_id={quiz_id}", False),
        (f"{api_base}/get/get_test_questions?test_id={quiz_id}", False),
        (f"{api_base}/get/test_questions?test_id={quiz_id}", False),
        (f"{api_base}/get/get_test_title_by_id?id={quiz_id}", quiz_kind == "quiz"),
    ]
    if ts_id_ctx:
        test_endpoints.insert(0, (f"{api_base}/get/test_titlev2?testseriesid={ts_id_ctx}&id={quiz_id}&userid={uid}", False))

    ordered_endpoints = (quiz_endpoints + test_endpoints) if quiz_kind == "quiz" else (test_endpoints + quiz_endpoints)

    for ep, strict_ctx in ordered_endpoints:
        res = await fetch(session, ep, headers)
        if not res and headers_noauth:
            res = await fetch(session, ep, headers_noauth)
        if strict_ctx and not _quiz_response_matches_context(
            res, batch_id, expected_title=expected_title, strict_title_check=True
        ):
            LOGGER.warning(f"[Quiz Context Mismatch Skipped] id={quiz_id} ep={ep} expected={expected_title!r}")
            continue

        qlist = _extract_questions_list_from_payload(res)
        if qlist:
            return qlist

        if isinstance(res, dict):
            raw_data = res.get("data")
            candidate_objs = []
            if isinstance(raw_data, dict):
                candidate_objs.append(raw_data)
            elif isinstance(raw_data, list):
                candidate_objs.extend([x for x in raw_data if isinstance(x, dict)])
            candidate_objs.append(res)

            for data_obj in candidate_objs:
                for qurl_key in QUIZ_JSON_URL_KEYS:
                    raw_qu = data_obj.get(qurl_key)
                    if isinstance(raw_qu, str) and raw_qu.strip():
                        qlist = await _fetch_questions_from_json_url(session, raw_qu, headers)
                        if qlist:
                            return qlist
    return []


def _clean_quiz_html_fragment(raw_val) -> str:
    """Strip inline <style> and wrapper <body> tags embedded by ClassX inside question/option/solution HTML."""
    s = str(raw_val or "").strip()
    if not s:
        return ""
    s = re.sub(r"<style\b[^>]*>.*?</style>", "", s, flags=re.I | re.S)
    s = re.sub(r"</?body\b[^>]*>", "", s, flags=re.I)
    return s.strip()


def _normalize_quiz_questions_for_template(
    questions: list[dict], subject_name: str = "", quiz_id: str = ""
) -> list[dict]:
    """Normalize AppX/ClassX question payloads into the exact schema expected by the CBT/Quiz web template."""
    normalized = []
    clean_subject = "" if subject_name.strip().lower() in ("", "quizzes & tests", "general") else subject_name.strip()

    for idx, q in enumerate(questions, start=1):
        if not isinstance(q, dict):
            continue

        q_html = _clean_quiz_html_fragment(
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
                q_html += f'<div><img src="{html.escape(img_u, quote=True)}" style="max-width:100%;margin-top:8px;border-radius:8px;" /></div>'

        ans_raw = str(
            q.get("answer")
            or q.get("correct_option")
            or q.get("correct_ans")
            or q.get("correct_answer")
            or q.get("right_option")
            or q.get("ans")
            or ""
        ).strip().upper()

        item_out: dict = {
            "id": str(q.get("id") or q.get("question_id") or idx),
            "quiz_id": str(q.get("quiz_id") or q.get("test_id") or quiz_id or ""),
            "question": q_html,
            "solution_text": _clean_quiz_html_fragment(
                q.get("solution_text")
                or q.get("solution")
                or q.get("explanation")
                or q.get("description")
                or ""
            ),
            "solution_image_1": str(q.get("solution_image_1") or q.get("solution_image") or "").strip(),
            "solution_image_2": str(q.get("solution_image_2") or "").strip(),
            "correct_score": str(q.get("positive_marks") or q.get("correct_score") or "1"),
            "negative_score": str(q.get("negative_marks") or q.get("negative_score") or "0"),
        }

        q_subj = str(q.get("subject") or q.get("subject_name") or clean_subject or "").strip()
        if q_subj:
            item_out["subject"] = q_subj
        if q.get("topic"):
            item_out["topic"] = str(q.get("topic")).strip()
        if q.get("section_id"):
            item_out["section_id"] = str(q.get("section_id")).strip()
        if q.get("section_name"):
            item_out["section_name"] = str(q.get("section_name")).strip()

        resolved_ans_num = ""
        raw_opts_list = q.get("options")
        if isinstance(raw_opts_list, list) and raw_opts_list:
            for opt_idx, opt_entry in enumerate(raw_opts_list[:10], start=1):
                if isinstance(opt_entry, dict):
                    opt_val = _clean_quiz_html_fragment(
                        opt_entry.get("text")
                        or opt_entry.get("option")
                        or opt_entry.get("title")
                        or opt_entry.get("value")
                        or ""
                    )
                    opt_img = str(opt_entry.get("image") or opt_entry.get("option_image") or "").strip()
                    if opt_entry.get("is_correct") or opt_entry.get("correct"):
                        resolved_ans_num = str(opt_idx)
                else:
                    opt_val = _clean_quiz_html_fragment(opt_entry)
                    opt_img = ""
                item_out[f"option_{opt_idx}"] = opt_val
                if opt_img.startswith(("http://", "https://")):
                    item_out[f"option_image_{opt_idx}"] = opt_img
        else:
            key_groups = [
                ("option_1", "option1", "opt1", "a", "option_a"),
                ("option_2", "option2", "opt2", "b", "option_b"),
                ("option_3", "option3", "opt3", "c", "option_c"),
                ("option_4", "option4", "opt4", "d", "option_d"),
                ("option_5", "option5", "opt5", "e", "option_e"),
                ("option_6", "option6", "opt6", "f", "option_f"),
                ("option_7", "option7", "opt7", "g", "option_g"),
                ("option_8", "option8", "opt8", "h", "option_h"),
            ]
            for opt_idx, opt_keys in enumerate(key_groups, start=1):
                opt_val = ""
                for k in opt_keys:
                    if q.get(k) not in (None, ""):
                        opt_val = _clean_quiz_html_fragment(q.get(k))
                        break
                opt_img = str(q.get(f"option_image_{opt_idx}") or "").strip()
                if opt_val or opt_img.startswith(("http://", "https://")):
                    item_out[f"option_{opt_idx}"] = opt_val
                    if opt_img.startswith(("http://", "https://")):
                        item_out[f"option_image_{opt_idx}"] = opt_img

        if not resolved_ans_num and ans_raw:
            if ans_raw.isdigit():
                resolved_ans_num = ans_raw
            elif ans_raw.startswith("OPTION_"):
                tail = ans_raw.split("OPTION_", 1)[1].strip()
                resolved_ans_num = tail if tail.isdigit() else (str(ord(tail[0]) - 64) if len(tail) == 1 and "A" <= tail <= "J" else "1")
            elif len(ans_raw) == 1 and "A" <= ans_raw <= "J":
                resolved_ans_num = str(ord(ans_raw) - 64)
        item_out["answer"] = resolved_ans_num or "1"
        normalized.append(item_out)

    return normalized


def build_quiz_html_content(
    quiz_title: str,
    subject_name: str,
    chapter_name: str,
    questions: list[dict],
    duration_minutes: int | None = None,
    quiz_id: str = "",
) -> str:
    """Builds a self-contained website-style CBT Test & Quiz HTML file matching the attached template."""
    safe_title = html.escape(quiz_title)
    normalized_qs = _normalize_quiz_questions_for_template(questions, subject_name=subject_name, quiz_id=quiz_id)
    total_seconds = (int(duration_minutes) * 60) if (duration_minutes and int(duration_minutes) > 0) else max(300, len(normalized_qs) * 60)
    test_data_json = json.dumps(normalized_qs, ensure_ascii=False).replace("</", "<\\/")

    template = """<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>__SAFE_TITLE__</title>

    <script>
        window.MathJax = { tex: { inlineMath: [['\\\\(', '\\\\)']], displayMath: [['\\\\[', '\\\\]']] }, startup: { typeset: false } };
    </script>
    <script id="MathJax-script" async src="https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-mml-chtml.js"></script>

    <style>
        :root {
            --bg-body: #f1f5f9;
            --bg-surface: #ffffff;
            --text-main: #1e293b;
            --text-muted: #64748b;
            --border-light: #e2e8f0;
            --border-dark: #cbd5e1;
            --brand-dark: #0f172a;
            --brand-blue: #2563eb;
            --brand-light: #eff6ff;
            --status-ans: #22c55e;
            --status-notans: #ef4444;
            --status-notvis: #ffffff;
            --status-mark: #8b5cf6;
            --status-correct: #22c55e;
            --status-wrong: #ef4444;
        }

        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
        }

        body {
            background-color: var(--bg-body);
            color: var(--text-main);
            height: 100vh;
            overflow: hidden;
            display: flex;
            flex-direction: column;
        }

        .hidden {
            display: none !important;
        }

        .flex {
            display: flex;
        }

        .flex-col {
            display: flex;
            flex-direction: column;
        }

        .items-center {
            align-items: center;
        }

        .justify-between {
            justify-content: space-between;
        }

        .gap-2 {
            gap: 0.5rem;
        }

        .gap-4 {
            gap: 1rem;
        }

        .w-full {
            width: 100%;
        }

        button {
            padding: 0.5rem 1rem;
            border: none;
            border-radius: 4px;
            cursor: pointer;
            font-weight: 600;
            font-size: 0.85rem;
            transition: all 0.2s;
        }

        button:disabled {
            opacity: 0.5;
            cursor: not-allowed;
        }

        .btn-primary {
            background-color: var(--brand-dark);
            color: white;
        }

        .btn-outline-blue {
            background: transparent;
            border: 1px solid var(--brand-blue);
            color: var(--brand-blue);
        }

        .btn-outline-red {
            background: transparent;
            border: 1px solid var(--status-wrong);
            color: var(--status-wrong);
        }

        .btn-light {
            background-color: #f8fafc;
            border: 1px solid var(--border-dark);
            color: var(--text-main);
        }

        .btn-orange {
            background-color: #f59e0b;
            color: white;
        }

        #instruction-screen {
            position: fixed;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            background: #f4f4f4;
            z-index: 50;
            overflow-y: auto;
            display: flex;
            align-items: flex-start;
            justify-content: center;
            padding: 2rem 1rem;
        }

        .inst-card {
            background: var(--bg-surface);
            border-radius: 8px;
            box-shadow: 0 10px 25px rgba(0, 0, 0, 0.1);
            width: 100%;
            max-width: 900px;
            overflow: hidden;
            display: flex;
            flex-direction: column;
            border: 1px solid var(--border-dark);
        }

        .inst-header {
            padding: 1rem 2rem;
            background: #232f3e;
            color: white;
            display: flex;
            align-items: center;
            gap: 1rem;
            font-weight: 600;
            font-size: 1.2rem;
        }

        .inst-content {
            padding: 2rem;
            flex: 1;
            color: #333;
            font-family: Arial, sans-serif;
        }

        .inst-content h3 {
            font-size: 1.1rem;
            margin-top: 1.5rem;
            margin-bottom: 0.8rem;
            text-decoration: underline;
            color: #d32f2f;
        }

        .inst-content p,
        .inst-content li {
            line-height: 1.6;
            font-size: 0.95rem;
            margin-bottom: 0.6rem;
        }

        .inst-content ol {
            margin-left: 1.5rem;
        }

        .inst-content ul {
            list-style: none;
            padding-left: 0;
            margin-top: 1rem;
        }

        .palette-instruction {
            display: flex;
            align-items: center;
            gap: 1rem;
            margin-bottom: 0.8rem;
            font-size: 0.95rem;
        }

        .palette-instruction .shape {
            width: 30px;
            height: 30px;
            flex-shrink: 0;
            font-size: 0.85rem;
        }

        .name-setup {
            margin-top: 2rem;
            padding: 1.5rem;
            background: #f8fafc;
            border: 1px solid var(--border-dark);
            border-radius: 6px;
        }

        .name-setup label {
            font-weight: bold;
            font-size: 1rem;
            display: block;
            margin-bottom: 0.5rem;
        }

        .name-setup input {
            width: 100%;
            max-width: 400px;
            padding: 0.6rem 1rem;
            border: 1px solid #ccc;
            border-radius: 4px;
            font-size: 1rem;
            outline: none;
        }

        .name-setup input:focus {
            border-color: #232f3e;
        }

        .inst-footer {
            padding: 1rem 2rem;
            border-top: 1px solid var(--border-light);
            background: #f1f1f1;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }

        .checkbox-container {
            display: flex;
            align-items: center;
            gap: 10px;
            font-size: 0.9rem;
            font-weight: bold;
            cursor: pointer;
        }

        .checkbox-container input {
            transform: scale(1.2);
            cursor: pointer;
        }

        .app-header {
            height: 50px;
            background: var(--bg-surface);
            border-bottom: 1px solid var(--border-light);
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 0 1rem;
            flex-shrink: 0;
        }

        .timer-block {
            display: flex;
            flex-direction: column;
            align-items: center;
        }

        .timer-digits {
            display: flex;
            gap: 3px;
            font-family: monospace;
            font-weight: bold;
            font-size: 1rem;
            align-items: center;
        }

        .t-box {
            background: #475569;
            color: white;
            padding: 2px 5px;
            border-radius: 3px;
        }

        .section-bar {
            height: 40px;
            background: var(--bg-surface);
            display: flex;
            align-items: center;
            padding: 0 1rem;
            border-bottom: 1px solid var(--border-light);
        }

        .sec-tab {
            background: var(--brand-dark);
            color: white;
            padding: 8px 16px;
            border-radius: 4px 4px 0 0;
            font-size: 0.85rem;
            font-weight: 600;
            align-self: flex-end;
            margin-top: auto;
        }

        .main-body {
            display: flex;
            flex: 1;
            overflow: hidden;
            flex-direction: row;
        }

        .q-pane {
            flex: 1;
            display: flex;
            flex-direction: column;
            background: var(--bg-surface);
            overflow: hidden;
        }

        .q-toolbar {
            padding: 0.8rem 1.5rem;
            border-bottom: 1px solid var(--border-light);
            display: flex;
            justify-content: space-between;
            align-items: center;
            background: #f8fafc;
            flex-wrap: wrap;
            gap: 1rem;
        }

        .q-scroll {
            flex: 1;
            overflow-y: auto;
            padding: 2rem;
        }

        .q-text {
            font-size: 1.05rem;
            line-height: 1.6;
            margin-bottom: 1.5rem;
        }

        .q-text img {
            max-width: 100%;
        }

        .opt-row {
            display: flex;
            align-items: center;
            gap: 1rem;
            padding: 0.8rem 1rem;
            border: 1px solid var(--border-dark);
            border-radius: 6px;
            cursor: pointer;
            transition: 0.1s;
            margin-bottom: 0.8rem;
            position: relative;
        }

        .opt-row.selected {
            border-color: var(--brand-blue);
            background: var(--brand-light);
        }

        .opt-row.is-correct {
            border-color: var(--status-correct) !important;
            background: #f0fdf4 !important;
        }

        .opt-row.is-wrong {
            border-color: var(--status-wrong) !important;
            background: #fef2f2 !important;
        }

        .opt-row img {
            max-width: 100%;
        }

        .badge-original {
            background: #e2e8f0;
            color: #475569;
            font-size: 0.7rem;
            font-weight: bold;
            padding: 2px 6px;
            border-radius: 4px;
            text-transform: uppercase;
            margin-left: 10px;
        }

        .solution-box {
            margin-top: 1rem;
            padding: 1.5rem;
            border: 1px solid var(--border-dark);
            border-left: 4px solid var(--status-correct);
            border-radius: 4px;
            background: #f8fafc;
            line-height: 1.6;
        }

        .solution-box img {
            max-width: 100%;
        }

        .review-nav {
            padding: 1rem 1.5rem;
            border-top: 1px solid var(--border-light);
            display: flex;
            justify-content: space-between;
            align-items: center;
            background: var(--bg-surface);
            flex-wrap: wrap;
            gap: 1rem;
        }

        .sidebar {
            width: 340px;
            background: #e2e8f0;
            display: flex;
            flex-direction: column;
            border-left: 1px solid var(--border-dark);
            flex-shrink: 0;
            overflow-y: auto;
        }

        .user-card {
            padding: 0.8rem 1rem;
            background: #dbeafe;
            display: flex;
            align-items: center;
            justify-content: space-between;
            border-bottom: 1px solid var(--border-dark);
        }

        .legend-area,
        .review-stats {
            padding: 1rem;
            background: var(--bg-surface);
            border-bottom: 1px solid var(--border-dark);
            font-size: 0.75rem;
            font-weight: 500;
        }

        .legend-area {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 0.8rem;
        }

        .shape {
            width: 28px;
            height: 28px;
            display: flex;
            align-items: center;
            justify-content: center;
            color: white;
            font-weight: bold;
            font-size: 0.75rem;
            box-shadow: 0 1px 2px rgba(0, 0, 0, 0.2);
        }

        .s-ans {
            background: var(--status-ans);
            clip-path: polygon(0 0, 100% 0, 100% 75%, 50% 100%, 0 75%);
        }

        .s-notans {
            background: var(--status-notans);
            clip-path: polygon(0 0, 100% 0, 100% 75%, 50% 100%, 0 75%);
        }

        .s-notvis {
            background: var(--status-notvis);
            color: var(--text-main);
            border: 1px solid #cbd5e1;
            border-radius: 4px;
            box-shadow: none;
        }

        .s-mark {
            background: var(--status-mark);
            border-radius: 50%;
        }

        .s-ansmark {
            background: var(--status-mark);
            border-radius: 50%;
            position: relative;
        }

        .s-ansmark::after {
            content: '';
            position: absolute;
            bottom: 0;
            right: 0;
            width: 8px;
            height: 8px;
            background: var(--status-ans);
            border-radius: 50%;
            border: 1px solid white;
        }

        .s-correct-review {
            background: var(--status-correct) !important;
            color: white !important;
            border-radius: 4px !important;
            border: none !important;
            clip-path: none !important;
        }

        .s-wrong-review {
            background: var(--status-wrong) !important;
            color: white !important;
            border-radius: 4px !important;
            border: none !important;
            clip-path: none !important;
        }

        .s-unatt-review {
            background: #cbd5e1 !important;
            color: #333 !important;
            border-radius: 4px !important;
            border: 1px solid #94a3b8 !important;
            clip-path: none !important;
            box-shadow: none !important;
        }

        .pal-grid {
            padding: 1rem;
            display: grid;
            grid-template-columns: repeat(5, 1fr);
            gap: 10px;
            flex: 1;
            align-content: start;
        }

        .pal-btn {
            padding: 0;
            border: none;
            cursor: pointer;
            outline: none;
            margin: 0 auto;
        }

        .pal-btn.active-q {
            box-shadow: 0 0 0 2px #0f172a;
            border-radius: 4px;
        }

        .sidebar-actions {
            padding: 1rem;
            background: #e2e8f0;
            border-top: 1px solid var(--border-dark);
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
        }

        .modal-wrap {
            position: fixed;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            background: rgba(0, 0, 0, 0.5);
            display: flex;
            align-items: center;
            justify-content: center;
            z-index: 100;
        }

        .modal-box {
            background: var(--bg-surface);
            border-radius: 8px;
            width: 90%;
            max-width: 850px;
            overflow: hidden;
        }

        .modal-head {
            padding: 1rem 1.5rem;
            border-bottom: 1px solid var(--border-light);
            display: flex;
            justify-content: space-between;
            font-weight: 600;
            font-size: 1.1rem;
        }

        .modal-body {
            padding: 1.5rem;
            overflow-x: auto;
        }

        .sum-table {
            width: 100%;
            border-collapse: collapse;
            text-align: center;
        }

        .sum-table th,
        .sum-table td {
            padding: 1rem;
            border-bottom: 1px solid var(--border-light);
        }

        .modal-foot {
            padding: 1rem 1.5rem;
            border-top: 1px solid var(--border-light);
            text-align: right;
            background: #f8fafc;
        }

        .analysis-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
            gap: 1rem;
            margin-bottom: 1.5rem;
            text-align: center;
        }

        .a-card {
            background: var(--bg-body);
            padding: 1.5rem;
            border-radius: 8px;
            border: 1px solid var(--border-light);
        }

        .a-card h2 {
            font-size: 2rem;
            margin-bottom: 0.5rem;
        }

        @media (max-width: 768px) {
            body,
            .app-container {
                height: auto !important;
                overflow: visible !important;
            }

            .main-body {
                flex-direction: column;
                overflow: visible;
                height: auto;
            }

            .q-pane {
                flex: none;
                height: auto;
                border-bottom: 2px solid var(--border-dark);
                overflow: visible;
                display: block;
            }

            .q-scroll {
                overflow: visible;
                height: auto;
                flex: none;
            }

            .sidebar {
                position: fixed;
                top: 0;
                right: -100%;
                width: 85%;
                max-width: 340px;
                height: 100vh !important;
                z-index: 1000;
                transition: right 0.3s ease;
                display: flex;
            }

            .sidebar.show-mobile {
                right: 0;
            }

            .mobile-overlay {
                display: none;
                position: fixed;
                top: 0;
                left: 0;
                width: 100vw;
                height: 100vh;
                background: rgba(0, 0, 0, 0.5);
                z-index: 999;
            }

            .mobile-overlay.show-mobile {
                display: block;
            }

            #mobile-pal-btn {
                display: inline-block !important;
            }

            .pal-grid {
                max-height: calc(100vh - 200px);
                overflow-y: auto;
            }

            .q-toolbar {
                flex-direction: column;
                align-items: flex-start;
            }

            #test-actions {
                width: 100%;
                display: flex;
                flex-wrap: wrap;
            }

            #test-actions button {
                flex: 1;
            }

            .app-header {
                height: auto;
                padding: 1rem;
                flex-direction: column;
                gap: 1rem;
                text-align: center;
            }

            #instruction-screen {
                align-items: flex-start;
            }

            .inst-card {
                height: auto;
                min-height: 100vh;
                border-radius: 0;
            }

            .inst-footer {
                flex-direction: column;
                gap: 1rem;
            }

            .inst-footer button {
                width: 100%;
            }
        }

        .btn-sec-tab {
            padding: 6px 12px;
            border: 1px solid #cbd5e1;
            background: white;
            border-radius: 4px;
            cursor: pointer;
            font-weight: 500;
            color: #475569;
            transition: 0.2s;
            font-size: 0.9rem;
        }

        .btn-sec-tab:hover {
            background: #f1f5f9;
        }

        .btn-sec-tab.active {
            background: #2563eb;
            color: white;
            border-color: #2563eb;
        }

        .quiz-pal-btn.active {
            background: #0f172a !important;
            color: white !important;
            border-color: #0f172a !important;
        }

        .quiz-pal-btn.correct {
            background: #bbf7d0 !important;
            color: #166534 !important;
            border-color: #bbf7d0 !important;
        }

        .quiz-pal-btn.wrong {
            background: #fecaca !important;
            color: #991b1b !important;
            border-color: #fecaca !important;
        }

        .opt-badge {
            position: absolute;
            top: -10px;
            right: 20px;
            padding: 2px 8px;
            font-size: 0.75rem;
            font-weight: bold;
            border-radius: 10px;
            background: white;
        }

        .opt-badge.correct {
            color: #16a34a;
            border: 1px solid #16a34a;
        }

        .opt-badge.wrong {
            color: #dc2626;
            border: 1px solid #dc2626;
        }
    </style>
</head>

<body>
    <div id="instruction-screen">
        <div class="inst-card">
            <div class="inst-header">
                <img src="https://i.ibb.co/pB02tRs3/image.png" alt="Logo"
                    style="width: 35px; height: 35px; border-radius: 4px; background: white; padding: 2px;">
                Please read the instructions carefully
            </div>

            <div class="inst-content">
                <h3>General Instructions:</h3>
                <div id="dynamic-exam-info"></div>
                <ol>
                    <li>The clock will be set at the server. The countdown timer in the top right corner of screen will
                        display the remaining time available for you to complete the examination.</li>
                    <li>The Question Palette displayed on the right side of screen will show the status of each question
                        using one of the following symbols:
                        <ul>
                            <li class="palette-instruction">
                                <div class="shape s-notvis">1</div>
                                <span>You have not visited the question yet.</span>
                            </li>
                            <li class="palette-instruction">
                                <div class="shape s-notans">2</div>
                                <span>You have not answered the question.</span>
                            </li>
                            <li class="palette-instruction">
                                <div class="shape s-ans">3</div>
                                <span>You have answered the question.</span>
                            </li>
                            <li class="palette-instruction">
                                <div class="shape s-mark">4</div>
                                <span>You have NOT answered the question, but have marked the question for
                                    review.</span>
                            </li>
                            <li class="palette-instruction">
                                <div class="shape s-ansmark">5</div>
                                <span>The question(s) "Answered and Marked for Review" will be considered for
                                    evaluation.</span>
                            </li>
                        </ul>
                    </li>
                </ol>

                <div class="name-setup">
                    <label for="student-name">Enter your name to begin:</label>
                    <input type="text" id="student-name" placeholder="" required autocomplete="off"
                        style="margin-bottom: 1rem;">

                    <label>Select Mode:</label>
                    <div style="display: flex; gap: 1rem; margin-top: 0.5rem; font-size: 1.1rem;">
                        <label
                            style="display:flex; align-items:center; gap:0.5rem; font-weight:normal; cursor:pointer;">
                            <input type="radio" name="exam-mode" value="test" checked
                                style="width:auto; transform:scale(1.2);"> Test Mode
                        </label>
                        <label
                            style="display:flex; align-items:center; gap:0.5rem; font-weight:normal; cursor:pointer;">
                            <input type="radio" name="exam-mode" value="quiz" style="width:auto; transform:scale(1.2);">
                            Quiz Mode
                        </label>
                    </div>
                </div>
            </div>

            <div class="inst-footer" style="flex-direction: column; align-items: stretch; gap: 1rem;">
                <div
                    style="background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 8px; padding: 1rem; text-align: center;">
                    <p
                        style="margin: 0 0 0.8rem 0; font-size: 0.95rem; color: #1e3a8a; font-weight: 500; line-height: 1.4;">
                        📢 <strong>Join our Official Telegram Channel</strong> to get more free tests for <strong>SSC
                            📚, Defence 🎖️, Banking 🏦, Railway 🚇</strong> & other competitive exams! 🚀
                    </p>
                    <a href="https://t.me/durov" target="_blank"
                        style="display: inline-block; background: #2563eb; color: white; text-decoration: none; padding: 0.6rem 1.5rem; border-radius: 6px; font-weight: 500; transition: 0.2s;">
                        <svg viewBox="0 0 24 24" width="16" height="16"
                            style="vertical-align: text-bottom; margin-right: 5px; fill: currentColor;">
                            <path
                                d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm4.64 6.8c-.15 1.58-.8 5.42-1.13 7.19-.14.75-.42 1-.68 1.03-.58.05-1.02-.38-1.58-.75-.88-.58-1.38-.94-2.23-1.5-.99-.65-.35-1.01.22-1.59.15-.15 2.71-2.48 2.76-2.69.01-.03.01-.14-.07-.19-.08-.05-.19-.02-.27 0-.12.03-1.98 1.25-5.58 3.68-.53.36-1.01.54-1.44.53-.47-.01-1.38-.27-2.06-.49-.83-.27-1.49-.41-1.43-.87.03-.23.36-.48.97-.75 3.79-1.65 6.32-2.73 7.58-3.26 3.61-1.5 4.36-1.77 4.85-1.78.11 0 .35.03.49.14.12.09.15.22.16.33.01.07.01.16 0 .28z" />
                        </svg>
                        Join Telegram Channel
                    </a>
                </div>
                <div
                    style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 1rem;">
                    <label class="checkbox-container">
                        <input type="checkbox" id="agree-check">
                        I have read and understood the instructions.
                    </label>
                    <button class="btn-primary" id="start-btn" onclick="startTest()"
                        style="padding: 0.8rem 2rem; font-size: 1rem; cursor: pointer; transition: all 0.3s;">I
                        am ready to begin</button>
                </div>
            </div>
        </div>
    </div>

    <div class="mobile-overlay" id="mobile-overlay" onclick="toggleMobilePalette()"></div>

    <div id="app-container" class="hidden flex-col" style="height: 100vh;">
        <header class="app-header">
            <div class="header-left"><span id="test-title" style="font-weight: bold;">__SAFE_TITLE__</span></div>
            <div class="timer-block" id="timer-ui">
                <div style="font-size: 0.65rem; color: #64748b;">TIME LEFT</div>
                <div class="timer-digits">
                    <div class="t-box" id="t-h1">0</div>
                    <div class="t-box" id="t-h2">0</div> :
                    <div class="t-box" id="t-m1">0</div>
                    <div class="t-box" id="t-m2">0</div> :
                    <div class="t-box" id="t-s1">0</div>
                    <div class="t-box" id="t-s2">0</div>
                </div>
            </div>
            <div id="hdr-actions-test"><button class="btn-light" onclick="toggleFullscreen()">Fullscreen</button></div>
            <div id="hdr-actions-review" class="hidden gap-2">
                <button class="btn-light" onclick="toggleFullscreen()">Fullscreen</button>
                <button class="btn-primary" onclick="openAnalysisModal()">Analysis</button>
            </div>
        </header>

        <div class="section-bar">
            <div class="sec-tab" id="sec-name" style="display: none;"></div>
            <button id="mobile-pal-btn" class="btn-primary"
                style="display: none; margin-left: 10px; padding: 4px 10px; font-size: 0.8rem;"
                onclick="toggleMobilePalette()">☰ Palette</button>
            <div
                style="margin-left: auto; margin-right: 15px; font-size: 14px; font-weight: 600; color: #64748b; display: flex; gap: 10px; align-items: center;">
                <div style="color: #22c55e;" id="display-pos-mark">+1</div>
                <div style="color: #ef4444;" id="display-neg-mark">-0</div>
            </div>
        </div>

        <div class="main-body">
            <div class="q-pane" style="position: relative;">

                <div id="quiz-header" class="hidden"
                    style="padding: 1rem 1.5rem; background: var(--bg-surface); border-bottom: 1px solid var(--border-light);">
                    <div
                        style="display: flex; justify-content: space-between; font-size: 0.85rem; color: #64748b; margin-bottom: 0.5rem;">
                        <span>Progress</span>
                        <span id="quiz-progress-text">1 of 1</span>
                    </div>
                    <div
                        style="width: 100%; background: #e2e8f0; height: 6px; border-radius: 3px; margin-bottom: 1rem;">
                        <div id="quiz-progress-bar"
                            style="width: 0%; height: 100%; background: #8b5cf6; border-radius: 3px; transition: 0.3s;">
                        </div>
                    </div>
                    <div id="quiz-palette" style="display: flex; gap: 8px; overflow-x: auto; padding-bottom: 5px;">
                    </div>
                </div>

                <div id="section-tabs"
                    style="display:none; gap: 10px; padding: 10px 15px; background: #f8fafc; border-bottom: 1px solid #e2e8f0; overflow-x: auto; white-space: nowrap;">
                </div>
                <div class="q-toolbar">
                    <div style="display: flex; align-items: center; gap: 15px;">
                        <div class="q-number" id="q-no"
                            style="background:#e0e7ff; color:#3730a3; padding:4px 12px; border-radius:12px; font-weight:bold; font-size:0.85rem;">
                            No. 1</div>
                        <div id="q-time-display"
                            style="color:#64748b; font-weight:bold; display:none; font-size: 0.9rem;"></div>
                    </div>
                    <div class="flex items-center gap-4">
                        <div id="test-actions" class="flex gap-2">
                            <button class="btn-outline-red" onclick="clearAns()">Clear Response</button>
                            <button class="btn-outline-blue" onclick="markAns()">Mark & Save</button>
                            <button class="btn-primary" onclick="nextQ()">Save & Next</button>
                        </div>
                    </div>
                </div>

                <div class="q-scroll">
                    <div class="q-text" id="q-text"></div>
                    <div class="options-grid" id="opt-container"></div>
                    <div class="flex items-center" style="margin-top:1.5rem;">
                        <button id="btn-solution" class="btn-primary hidden" onclick="toggleSolution()">View
                            Solution</button>
                    </div>
                    <div id="sol-box" class="solution-box hidden"></div>
                </div>

                <div id="quiz-actions" class="hidden"
                    style="padding: 1rem 1.5rem; border-top: 1px solid var(--border-light); display: flex; justify-content: space-between; align-items: center; background: #f8fafc;">
                    <div style="display: flex; gap: 10px;">
                        <button class="btn-light" onclick="prevQ()" id="btn-q-prev"
                            style="border-radius: 20px; padding: 0.5rem 1.2rem;">Previous</button>
                        <button class="btn-light" onclick="openSubmitModal()" id="btn-q-submit"
                            style="border-radius: 20px; padding: 0.5rem 1.2rem;">Submit Quiz</button>
                    </div>
                    <button class="btn-primary" onclick="nextQ()" id="btn-q-next"
                        style="background-color: #e11d48; border-radius: 20px; padding: 0.5rem 1.5rem;">Skip ></button>
                </div>

                <div class="review-nav hidden" id="review-nav-bar">
                    <button class="btn-light" onclick="prevQ()" id="btn-r-prev">Previous</button>
                    <div class="flex items-center gap-2 font-bold">
                        Re-attempt <input type="checkbox" id="reattempt-toggle" onchange="toggleReattempt()">
                    </div>
                    <button class="btn-primary" onclick="nextQ()" id="btn-r-next">Next</button>
                </div>
            </div>

            <div class="sidebar">
                <div class="user-card">
                    <div class="flex items-center gap-2">
                        <div style="width:35px;height:35px;background:#2563eb;color:white;border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:bold;"
                            id="u-avatar">U</div>
                        <div style="font-weight:600;" id="u-name">User</div>
                    </div>
                    <button class="btn-close"
                        style="background:none;border:none;font-size:1.5rem;cursor:pointer;display:none;"
                        id="mobile-close-btn" onclick="toggleMobilePalette()">&times;</button>
                </div>

                <div class="legend-area" id="test-legend">
                    <div class="flex items-center gap-2">
                        <div class="shape s-ans" id="c-ans">0</div> Answered
                    </div>
                    <div class="flex items-center gap-2">
                        <div class="shape s-mark" id="c-mark">0</div> Marked
                    </div>
                    <div class="flex items-center gap-2">
                        <div class="shape s-notvis" id="c-notvis">0</div> Not Visited
                    </div>
                    <div class="flex items-center gap-2">
                        <div class="shape s-ansmark" id="c-ansmark">0</div> Marked & Ans
                    </div>
                </div>

                <div class="pal-grid" id="palette"></div>
                <div class="sidebar-actions" id="sidebar-foot">
                    <button class="btn-primary" style="width:100%; padding:0.8rem;" onclick="openSubmitModal()">Submit
                        Test</button>
                </div>
            </div>
        </div>
    </div>

    <div id="submit-modal" class="modal-wrap hidden">
        <div class="modal-box">
            <div class="modal-head">Review test before submit<button class="btn-close"
                    style="background:none;border:none;font-size:1.2rem;cursor:pointer;"
                    onclick="closeSubmitModal()">&times;</button></div>
            <div class="modal-body">
                <table class="sum-table">
                    <tr>
                        <th>Total</th>
                        <th>Answered</th>
                        <th>Not Answered</th>
                    </tr>
                    <tr>
                        <td id="m-tot">0</td>
                        <td id="m-ans">0</td>
                        <td id="m-notans">0</td>
                    </tr>
                </table>
            </div>
            <div class="modal-foot"><button class="btn-primary" onclick="submitExam()">Confirm Submit</button></div>
        </div>
    </div>

    <div id="analysis-modal" class="modal-wrap hidden">
        <div class="modal-box" style="max-width: 600px;">
            <div class="modal-head">Performance Analysis<button class="btn-close"
                    style="background:none;border:none;font-size:1.2rem;cursor:pointer;"
                    onclick="closeAnalysisModal()">&times;</button></div>
            <div class="modal-body">
                <div class="analysis-grid">
                    <div class="a-card">
                        <h2 style="color:#2563eb;" id="a-score">0</h2>
                        <p>Score</p>
                    </div>
                    <div class="a-card">
                        <h2 id="a-attempted">0</h2>
                        <p>Attempted</p>
                    </div>
                    <div class="a-card">
                        <h2 style="color:#22c55e;" id="a-corr">0</h2>
                        <p>Correct</p>
                    </div>
                    <div class="a-card">
                        <h2 style="color:#ef4444;" id="a-wrong">0</h2>
                        <p>Wrong</p>
                    </div>
                </div>
            </div>
            <div class="modal-foot" style="display: flex; justify-content: flex-end; gap: 10px; flex-wrap: wrap;">
                <button class="btn-primary" id="btn-detailed-solution"
                    onclick="closeAnalysisModal(); document.getElementById('quiz-actions').classList.remove('hidden');"
                    style="display: none;">Detailed Solution</button>
                <button class="btn-primary" onclick="shareOnTelegram()"
                    style="background: #229ed9; border-color: #229ed9; color: white; display: flex; align-items: center; gap: 5px;">
                    <svg viewBox="0 0 24 24" width="16" height="16" style="fill: currentColor; vertical-align: middle;">
                        <path
                            d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm4.64 6.8c-.15 1.58-.8 5.42-1.13 7.19-.14.75-.42 1-.68 1.03-.58.05-1.02-.38-1.58-.75-.88-.58-1.38-.94-2.23-1.5-.99-.65-.35-1.01.22-1.59.15-.15 2.71-2.48 2.76-2.69.01-.03.01-.14-.07-.19-.08-.05-.19-.02-.27 0-.12.03-1.98 1.25-5.58 3.68-.53.36-1.01.54-1.44.53-.47-.01-1.38-.27-2.06-.49-.83-.27-1.49-.41-1.43-.87.03-.23.36-.48.97-.75 3.79-1.65 6.32-2.73 7.58-3.26 3.61-1.5 4.36-1.77 4.85-1.78.11 0 .35.03.49.14.12.09.15.22.16.33.01.07.01.16 0 .28z" />
                    </svg>
                    Share Score
                </button>
                <button class="btn-primary" onclick="downloadResponseCard()">Download Response Card</button>
                <button class="btn-orange" onclick="reattemptFullTest()">Re-attempt Test</button>
                <button class="btn-light" onclick="closeAnalysisModal()">Close</button>
            </div>
        </div>
    </div>

    <script>
        const DEFAULT_TEST_TIME = __TOTAL_SECONDS__;
        const testData = __TEST_DATA_JSON__;

        let s = { qs: testData, idx: 0, res: {}, time: DEFAULT_TEST_TIME, timer: null, mode: 'test', showSol: false, isReattempt: false, name: '', examMode: 'test' };
        let warningCount = 0;
        let lastQTime = null;
        const storageKey = 'appx_test_state_' + (document.title.replace(/[^a-zA-Z0-9]/g, '_') || 'default');

        function saveState() {
            if (s.mode === 'review') return;
            const dataToSave = { res: s.res, time: s.time, idx: s.idx, name: s.name, mode: s.mode, examMode: s.examMode };
            localStorage.setItem(storageKey, JSON.stringify(dataToSave));
        }

        function loadState() {
            const saved = localStorage.getItem(storageKey);
            if (saved) {
                try {
                    const parsed = JSON.parse(saved);
                    s.res = parsed.res || {};
                    s.time = parsed.time || DEFAULT_TEST_TIME;
                    s.idx = parsed.idx || 0;
                    s.name = parsed.name || '';
                    s.mode = parsed.mode || 'test';
                    s.examMode = parsed.examMode || 'test';
                    return true;
                } catch (e) { console.error(e); }
            }
            return false;
        }

        function populateInstructions() {
            if (!s.qs || !s.qs.length) return;
            let totalQ = s.qs.length;
            let duration = Math.floor(s.time / 60);
            let pos = (s.qs[0] && (s.qs[0].positive_marks || s.qs[0].correct_score)) ? (s.qs[0].positive_marks || s.qs[0].correct_score) : "2";
            let neg = (s.qs[0] && (s.qs[0].negative_marks || s.qs[0].negative_score)) ? (s.qs[0].negative_marks || s.qs[0].negative_score) : "0.25";

            let html = `
                <table style="width: 100%; border-collapse: collapse; margin-top: 10px; margin-bottom: 20px; font-size: 0.95rem; border: 1px solid #cbd5e1; text-align: center;">
                    <thead style="background: #f1f5f9; font-weight: bold; color: #333;">
                        <tr>
                            <th style="padding: 10px; border: 1px solid #cbd5e1;">Test Duration</th>
                            <th style="padding: 10px; border: 1px solid #cbd5e1;">Total Questions</th>
                            <th style="padding: 10px; border: 1px solid #cbd5e1;">Positive Marks</th>
                            <th style="padding: 10px; border: 1px solid #cbd5e1;">Negative Marks</th>
                        </tr>
                    </thead>
                    <tbody>
                        <tr>
                            <td style="padding: 10px; border: 1px solid #cbd5e1; font-weight: bold;">${duration} Minutes</td>
                            <td style="padding: 10px; border: 1px solid #cbd5e1; font-weight: bold;">${totalQ}</td>
                            <td style="padding: 10px; border: 1px solid #cbd5e1; color: #22c55e; font-weight: bold;">+${pos}</td>
                            <td style="padding: 10px; border: 1px solid #cbd5e1; color: #ef4444; font-weight: bold;">-${neg}</td>
                        </tr>
                    </tbody>
                </table>
            `;
            let el = document.getElementById('dynamic-exam-info');
            if (el) el.innerHTML = html;
        }

        window.onload = () => {
            populateInstructions();
            if (loadState() && s.mode === 'test') {
                if (confirm("You have an incomplete test saved. Do you want to resume it?")) {
                    document.getElementById('student-name').value = s.name;
                    document.getElementById('agree-check').checked = true;
                    const modeRadio = document.querySelector(`input[name="exam-mode"][value="${s.examMode}"]`);
                    if (modeRadio) modeRadio.checked = true;
                    startTest(true);
                }
            }
        };

        document.addEventListener('contextmenu', e => e.preventDefault());
        document.addEventListener('copy', e => { e.preventDefault(); alert("Copying is disabled."); });

        function startTest(isResume = false) {
            const checkBox = document.getElementById('agree-check');
            if (!checkBox.checked) return alert("Please check the box confirming you have read the instructions.");

            const nameInput = document.getElementById('student-name').value.trim();
            if (!nameInput) return alert("Please enter your name before starting the test.");

            s.name = nameInput;
            const modeInput = document.querySelector('input[name="exam-mode"]:checked');
            if (modeInput) s.examMode = modeInput.value;

            document.getElementById('instruction-screen').classList.add('hidden');
            document.getElementById('app-container').classList.remove('hidden');
            document.getElementById('app-container').classList.add('flex');

            if (window.innerWidth <= 768) {
                document.getElementById('mobile-close-btn').style.display = 'block';
            }

            initData(isResume);
        }

        function initData(isResume = false) {
            if (!isResume) {
                s.qs.forEach((_, i) => s.res[i] = { opt: null, stat: 'notvis', reopt: null, timeSpent: 0 });
                s.time = DEFAULT_TEST_TIME;
                s.idx = 0;
            } else {
                s.qs.forEach((_, i) => {
                    if (!s.res[i]) s.res[i] = { opt: null, stat: 'notvis', reopt: null, timeSpent: 0 };
                    else if (s.res[i].timeSpent === undefined) s.res[i].timeSpent = 0;
                });
            }

            document.getElementById('u-name').innerText = s.name;
            document.getElementById('u-avatar').innerText = s.name.charAt(0).toUpperCase();

            const firstQ = s.qs[0] || {};
            const sectionName = firstQ.subject || firstQ.topic || '';
            const secTab = document.getElementById('sec-name');
            if (sectionName.trim()) {
                secTab.innerText = sectionName;
                secTab.style.display = 'block';
            } else {
                secTab.style.display = 'none';
            }

            initSections();
            buildPalette(); startClock(); loadQ(s.idx);

            if (s.examMode === 'quiz') {
                document.querySelector('.sidebar').classList.add('hidden');
                document.getElementById('timer-ui').classList.add('hidden');
                document.getElementById('test-actions').classList.add('hidden');
                document.querySelector('.section-bar').classList.add('hidden');
                document.getElementById('quiz-header').classList.remove('hidden');
                document.getElementById('quiz-actions').classList.remove('hidden');
                buildQuizPalette();
                syncQuizPalette(s.idx);
            } else {
                document.querySelector('.sidebar').classList.remove('hidden');
                document.getElementById('timer-ui').classList.remove('hidden');
                document.getElementById('test-actions').classList.remove('hidden');
                document.querySelector('.section-bar').classList.remove('hidden');
                document.getElementById('quiz-header').classList.add('hidden');
                document.getElementById('quiz-actions').classList.add('hidden');
            }
        }

        function buildQuizPalette() {
            const grid = document.getElementById('quiz-palette'); grid.innerHTML = '';
            s.qs.forEach((_, i) => {
                const btn = document.createElement('button');
                btn.className = 'quiz-pal-btn';
                btn.style = 'padding: 6px 12px; min-width: 35px; border: 1px solid var(--border-light); background: white; border-radius: 4px; cursor: pointer; flex-shrink: 0;';
                btn.innerText = i + 1;
                btn.onclick = () => loadQ(i);
                btn.id = `qpal-${i}`;
                grid.appendChild(btn);
            });
        }

        let sectionStarts = {};
        let sectionOrder = [];

        function initSections() {
            sectionStarts = {};
            sectionOrder = [];
            s.qs.forEach((q, i) => {
                const sId = q.section_id || "Other";
                if (sectionStarts[sId] === undefined) {
                    sectionStarts[sId] = i;
                    sectionOrder.push(sId);
                }
            });
            const tabsContainer = document.getElementById('section-tabs');
            tabsContainer.innerHTML = '';
            if (sectionOrder.length > 1) {
                tabsContainer.style.display = 'flex';
                let secCounter = 1;
                sectionOrder.forEach(sId => {
                    let q = s.qs[sectionStarts[sId]];
                    let sName = q.subject || q.section_name || `Section ${secCounter++}`;
                    const btn = document.createElement('button');
                    btn.className = `btn-sec-tab`;
                    btn.id = `tab-${sId}`;
                    btn.innerText = sName;
                    btn.onclick = () => loadQ(sectionStarts[sId]);
                    tabsContainer.appendChild(btn);
                });
            } else {
                tabsContainer.style.display = 'none';
            }
        }

        function toggleMobilePalette() {
            const sidebar = document.querySelector('.sidebar');
            const overlay = document.getElementById('mobile-overlay');
            sidebar.classList.toggle('show-mobile');
            overlay.classList.toggle('show-mobile');
        }

        function reattemptFullTest() {
            if (!confirm("Are you sure you want to re-take this test? Your previous state will be cleared.")) return;
            localStorage.removeItem(storageKey);
            closeAnalysisModal(); warningCount = 0; s.mode = 'test'; s.time = DEFAULT_TEST_TIME;
            s.qs.forEach((_, i) => s.res[i] = { opt: null, stat: 'notvis', reopt: null, timeSpent: 0 });

            document.getElementById('hdr-actions-review').classList.add('hidden');
            document.getElementById('hdr-actions-review').classList.remove('flex');
            document.getElementById('review-nav-bar').classList.add('hidden');
            document.getElementById('review-nav-bar').classList.remove('flex');

            if (s.examMode === 'quiz') {
                document.getElementById('quiz-actions').classList.remove('hidden');
                document.getElementById('sol-box').classList.add('hidden');
                document.getElementById('btn-solution').classList.add('hidden');
            } else {
                document.getElementById('test-actions').classList.remove('hidden');
                document.getElementById('sidebar-foot').classList.remove('hidden');
                document.getElementById('test-legend').classList.remove('hidden');
                document.getElementById('hdr-actions-test').classList.remove('hidden');
                document.getElementById('sol-box').classList.add('hidden');
                document.getElementById('btn-solution').classList.add('hidden');
            }

            startClock(); loadQ(0);
        }

        function buildPalette() {
            const grid = document.getElementById('palette'); grid.innerHTML = '';
            s.qs.forEach((_, i) => {
                const btn = document.createElement('button');
                btn.className = 'shape pal-btn s-notvis'; btn.innerText = i + 1;
                btn.onclick = () => {
                    loadQ(i);
                    if (window.innerWidth <= 768) {
                        toggleMobilePalette();
                    }
                };
                btn.id = `pal-${i}`; grid.appendChild(btn);
            });
        }

        function loadQ(index) {
            if (lastQTime !== null && s.mode === 'test') {
                const timeSpent = Math.floor((Date.now() - lastQTime) / 1000);
                if (s.res[s.idx] && s.res[s.idx].timeSpent !== undefined) {
                    if (!(s.examMode === 'quiz' && s.res[s.idx].opt !== null)) {
                        s.res[s.idx].timeSpent += timeSpent;
                    }
                }
            }
            if (s.mode === 'review' && s.isReattempt && s.idx !== index) {
                s.showSol = false;
            }
            s.idx = index;
            lastQTime = Date.now();
            if (s.mode === 'test') saveState();

            if (s.mode === 'test' && s.res[index].stat === 'notvis') s.res[index].stat = 'notans';

            const q = s.qs[index];

            document.getElementById('q-no').innerText = s.examMode === 'quiz' ? `Question No: ${index + 1}` : `No. ${index + 1}`;

            const currentSectionId = q.section_id || "Other";
            document.querySelectorAll('.btn-sec-tab').forEach(btn => btn.classList.remove('active'));
            const activeTab = document.getElementById(`tab-${currentSectionId}`);
            if (activeTab) activeTab.classList.add('active');

            const qTimeDisplay = document.getElementById('q-time-display');
            qTimeDisplay.style.display = 'block';
            let initialQTime = s.res[index].timeSpent || 0;
            const initialM = Math.floor(initialQTime / 60);
            const initialSec = initialQTime % 60;
            qTimeDisplay.innerText = `⏱ ${String(initialM).padStart(2, '0')}:${String(initialSec).padStart(2, '0')}`;

            document.getElementById('q-text').innerHTML = q.question || '';
            document.getElementById('display-pos-mark').innerText = '+' + (q.positive_marks || q.correct_score || '2');
            document.getElementById('display-neg-mark').innerText = '-' + (q.negative_marks || q.negative_score || '0.5');

            const optsCon = document.getElementById('opt-container'); optsCon.innerHTML = '';
            let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;

            let optionsCount = 0;
            for (let i = 1; i <= 10; i++) {
                if (q[`option_${i}`] || q[`option_image_${i}`]) optionsCount++;
            }

            for (let i = 1; i <= optionsCount; i++) {
                let oIdx = i - 1;
                const txt = q[`option_${i}`] || '';
                const img = q[`option_image_${i}`] ? `<img src="${q[`option_image_${i}`]}">` : '';

                const div = document.createElement('div');
                let isOrigOpt = (s.res[index].opt === oIdx);
                let isReopt = (s.res[index].reopt === oIdx);

                div.className = 'opt-row';
                if (s.mode === 'test' && s.examMode !== 'quiz') {
                    if (isOrigOpt) div.classList.add('selected');
                    div.onclick = () => selOpt(oIdx);
                } else if (s.mode === 'test' && s.examMode === 'quiz') {
                    if (s.res[index].opt !== null) {
                        if (oIdx === cIdx) div.classList.add('is-correct');
                        if (isOrigOpt && oIdx !== cIdx) div.classList.add('is-wrong');
                        div.style.cursor = 'default';
                    } else {
                        div.onclick = () => selOptQuiz(oIdx);
                    }
                } else {
                    if (s.isReattempt) {
                        div.onclick = () => { s.res[s.idx].reopt = oIdx; s.showSol = true; loadQ(s.idx); };
                        if (isReopt || (s.showSol && oIdx === cIdx)) {
                            if (oIdx === cIdx) div.classList.add('is-correct'); else if (isReopt) div.classList.add('is-wrong');
                        }
                    } else {
                        div.classList.add('disabled');
                        if (oIdx === cIdx) div.classList.add('is-correct');
                        if (isOrigOpt && oIdx !== cIdx) div.classList.add('is-wrong');
                    }
                }

                const rad = document.createElement('input'); rad.type = 'radio';
                rad.checked = s.mode === 'test' ? isOrigOpt : (s.isReattempt ? isReopt : isOrigOpt);
                if ((s.mode !== 'test' && !s.isReattempt) || (s.mode === 'test' && s.examMode === 'quiz' && s.res[index].opt !== null)) rad.disabled = true;

                const cDiv = document.createElement('div');
                cDiv.innerHTML = `<div>${String.fromCharCode(65 + oIdx)}. ${txt} ${img}</div>` + (s.mode === 'review' && s.isReattempt && isOrigOpt ? `<span class="badge-original">[Original Answer]</span>` : '');

                div.appendChild(rad); div.appendChild(cDiv);

                if (s.mode === 'test' && s.examMode === 'quiz' && s.res[index].opt !== null) {
                    if (oIdx === cIdx) {
                        const badge = document.createElement('div');
                        badge.className = 'opt-badge correct';
                        badge.innerText = 'Correct ✔';
                        div.appendChild(badge);
                    } else if (isOrigOpt && oIdx !== cIdx) {
                        const badge = document.createElement('div');
                        badge.className = 'opt-badge wrong';
                        badge.innerText = 'Incorrect ✖';
                        div.appendChild(badge);
                    }
                }

                if (s.mode === 'review') {
                    if (oIdx === cIdx) {
                        const badge = document.createElement('div');
                        badge.className = 'opt-badge correct';
                        badge.innerText = 'Correct ✔';
                        div.appendChild(badge);
                    } else if (isOrigOpt && oIdx !== cIdx) {
                        const badge = document.createElement('div');
                        badge.className = 'opt-badge wrong';
                        badge.innerText = 'Incorrect ✖';
                        div.appendChild(badge);
                    }
                }

                optsCon.appendChild(div);
            }

            if (s.mode === 'review' || (s.mode === 'test' && s.examMode === 'quiz' && s.res[index].opt !== null)) {
                const solBox = document.getElementById('sol-box');
                if (s.mode === 'review') {
                    document.getElementById('btn-solution').classList.remove('hidden');
                    document.getElementById('btn-solution').innerText = s.showSol ? "Hide Solution" : "View Solution";
                } else {
                    document.getElementById('btn-solution').classList.add('hidden');
                }

                let solHtml = q.solution_text || '';
                if (q.solution_image_1) solHtml += `<br><img src="${q.solution_image_1}">`;
                if (q.solution_image_2) solHtml += `<br><img src="${q.solution_image_2}">`;

                const tempDiv = document.createElement('div');
                tempDiv.innerHTML = solHtml;
                const textContent = tempDiv.textContent.trim();
                const hasImages = solHtml.includes('<img');

                if (!textContent && !hasImages) {
                    solHtml = "No detailed solution provided.";
                }

                solBox.innerHTML = `<div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; flex-wrap:wrap; gap:8px;"><strong style="color:#3b82f6;">💡 Solution</strong><a href="https://t.me/Spartans_Prep" target="_blank" style="background:#229ed9; color:white; text-decoration:none; padding:4px 10px; border-radius:4px; font-size:0.8rem; display:flex; align-items:center; gap:5px; font-weight:bold;"><svg viewBox="0 0 24 24" width="12" height="12" style="fill:currentColor;"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm4.64 6.8c-.15 1.58-.8 5.42-1.13 7.19-.14.75-.42 1-.68 1.03-.58.05-1.02-.38-1.58-.75-.88-.58-1.38-.94-2.23-1.5-.99-.65-.35-1.01.22-1.59.15-.15 2.71-2.48 2.76-2.69.01-.03.01-.14-.07-.19-.08-.05-.19-.02-.27 0-.12.03-1.98 1.25-5.58 3.68-.53.36-1.01.54-1.44.53-.47-.01-1.38-.27-2.06-.49-.83-.27-1.49-.41-1.43-.87.03-.23.36-.48.97-.75 3.79-1.65 6.32-2.73 7.58-3.26 3.61-1.5 4.36-1.77 4.85-1.78.11 0 .35.03.49.14.12.09.15.22.16.33.01.07.01.16 0 .28z"/></svg>💬 Ask Doubt / Discuss</a></div>${solHtml}`;
                if (s.mode === 'review') {
                    s.showSol ? solBox.classList.remove('hidden') : solBox.classList.add('hidden');
                } else {
                    solBox.classList.remove('hidden');
                }
            } else {
                document.getElementById('sol-box').classList.add('hidden');
                document.getElementById('btn-solution').classList.add('hidden');
            }
            syncPalette();
            syncQuizPalette(index);
            if (window.MathJax && MathJax.typesetPromise) MathJax.typesetPromise();
        }

        function selOpt(idx) { if (s.mode === 'review') return; s.res[s.idx].opt = idx; s.res[s.idx].stat = (s.res[s.idx].stat === 'mark' || s.res[s.idx].stat === 'ansmark') ? 'ansmark' : 'ans'; loadQ(s.idx); }
        function selOptQuiz(idx) {
            if (lastQTime !== null && s.mode === 'test') {
                const timeSpent = Math.floor((Date.now() - lastQTime) / 1000);
                if (s.res[s.idx] && s.res[s.idx].timeSpent !== undefined) {
                    s.res[s.idx].timeSpent += timeSpent;
                }
                lastQTime = Date.now();
            }
            s.res[s.idx].opt = idx;
            s.res[s.idx].stat = 'ans';
            loadQ(s.idx);
        }
        function clearAns() { s.res[s.idx].opt = null; s.res[s.idx].stat = 'notans'; loadQ(s.idx); }
        function markAns() { s.res[s.idx].stat = s.res[s.idx].opt !== null ? 'ansmark' : 'mark'; nextQ(true); }
        function nextQ(skip = false) {
            if (s.mode === 'test' && !skip && s.res[s.idx].opt !== null && s.res[s.idx].stat !== 'ansmark') s.res[s.idx].stat = 'ans';
            if (s.idx < s.qs.length - 1) loadQ(s.idx + 1);
        }
        function prevQ() { if (s.idx > 0) loadQ(s.idx - 1); }

        function syncPalette() {
            let c = { ans: 0, mark: 0, notvis: 0, ansmark: 0, notans: 0 };
            s.qs.forEach((_, i) => {
                const btn = document.getElementById(`pal-${i}`); if (!btn) return;
                const stat = s.res[i].stat;

                btn.className = 'shape pal-btn';

                if (s.mode === 'test') {
                    btn.classList.add(`s-${stat}`);
                    if (i === s.idx) btn.classList.add('active-q');
                    c[stat]++;
                } else {
                    const q = s.qs[i];
                    const cIdx = q.answer ? parseInt(q.answer) - 1 : 0;
                    const opt = s.res[i].opt;

                    if (opt === null) {
                        btn.classList.add('s-unatt-review');
                    } else if (opt === cIdx) {
                        btn.classList.add('s-correct-review');
                    } else {
                        btn.classList.add('s-wrong-review');
                    }
                    if (i === s.idx) btn.classList.add('active-q');
                }
            });
            if (s.mode === 'test') {
                document.getElementById('c-ans').innerText = c.ans;
                document.getElementById('c-mark').innerText = c.mark;
                document.getElementById('c-notvis').innerText = c.notvis;
                document.getElementById('c-ansmark').innerText = c.ansmark;
            }
        }

        function syncQuizPalette(index) {
            if (s.examMode !== 'quiz') return;
            document.getElementById('quiz-progress-text').innerText = `${index + 1} of ${s.qs.length}`;
            document.getElementById('quiz-progress-bar').style.width = `${((index + 1) / s.qs.length) * 100}%`;

            s.qs.forEach((q, i) => {
                const btn = document.getElementById(`qpal-${i}`);
                if (!btn) return;

                btn.className = 'quiz-pal-btn';

                if (s.mode === 'review') {
                    let opt = s.res[i].opt;
                    let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;
                    if (opt !== null) {
                        if (opt === cIdx) btn.classList.add('correct');
                        else btn.classList.add('wrong');
                    }
                } else if (s.mode === 'test' && s.res[i].opt !== null) {
                    let opt = s.res[i].opt;
                    let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;
                    if (opt === cIdx) btn.classList.add('correct');
                    else btn.classList.add('wrong');
                }

                if (i === index) btn.classList.add('active');
            });

            const btnNext = document.getElementById('btn-q-next');
            if (s.mode === 'test' && s.res[index].opt !== null) {
                btnNext.innerText = 'Next >';
            } else {
                btnNext.innerText = 'Skip >';
            }

            if (s.mode === 'review') {
                btnNext.innerText = 'Next >';
                document.getElementById('btn-q-submit').classList.add('hidden');
            } else {
                document.getElementById('btn-q-submit').classList.remove('hidden');
            }

            const palBtn = document.getElementById(`qpal-${index}`);
            if (palBtn) {
                palBtn.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
            }
        }

        function toggleSolution() { s.showSol = !s.showSol; loadQ(s.idx); }
        function toggleReattempt() { s.isReattempt = document.getElementById('reattempt-toggle').checked; loadQ(s.idx); }
        function toggleFullscreen() { !document.fullscreenElement ? document.documentElement.requestFullscreen() : document.exitFullscreen(); }

        function startClock() {
            clearInterval(s.timer);
            s.timer = setInterval(() => {
                if (s.time <= 0) { clearInterval(s.timer); submitExam(); return; }
                s.time--;
                let h = Math.floor(s.time / 3600).toString().padStart(2, '0');
                let m = Math.floor((s.time % 3600) / 60).toString().padStart(2, '0');
                let sec = Math.floor(s.time % 60).toString().padStart(2, '0');
                document.getElementById('t-h1').innerText = h[0]; document.getElementById('t-h2').innerText = h[1];
                document.getElementById('t-m1').innerText = m[0]; document.getElementById('t-m2').innerText = m[1];
                document.getElementById('t-s1').innerText = sec[0]; document.getElementById('t-s2').innerText = sec[1];

                if (s.mode === 'test' && lastQTime !== null) {
                    let currentSpent = Math.floor((Date.now() - lastQTime) / 1000);
                    if (s.examMode === 'quiz' && s.res[s.idx].opt !== null) {
                        currentSpent = 0;
                    }
                    const totalSpentForQ = (s.res[s.idx].timeSpent || 0) + currentSpent;
                    const qm = Math.floor(totalSpentForQ / 60);
                    const qsec = totalSpentForQ % 60;
                    const qTimeDisplay = document.getElementById('q-time-display');
                    if (qTimeDisplay) {
                        qTimeDisplay.innerText = `⏱ ${String(qm).padStart(2, '0')}:${String(qsec).padStart(2, '0')}`;
                    }
                }
            }, 1000);
        }

        function openSubmitModal() {
            if (window.innerWidth <= 768) {
                const sidebar = document.querySelector('.sidebar');
                if (sidebar.classList.contains('show-mobile')) {
                    toggleMobilePalette();
                }
            }
            let a = 0, na = 0; s.qs.forEach((_, i) => s.res[i].opt !== null ? a++ : na++);
            document.getElementById('m-tot').innerText = s.qs.length; document.getElementById('m-ans').innerText = a; document.getElementById('m-notans').innerText = na;
            document.getElementById('submit-modal').classList.remove('hidden');
        }
        function closeSubmitModal() { document.getElementById('submit-modal').classList.add('hidden'); }
        function openAnalysisModal() { document.getElementById('analysis-modal').classList.remove('hidden'); }
        function closeAnalysisModal() { document.getElementById('analysis-modal').classList.add('hidden'); }
        function shareOnTelegram() {
            downloadResponseCard();

            const score = document.getElementById('a-score').innerText;
            const attempted = document.getElementById('a-attempted').innerText;
            const correct = document.getElementById('a-corr').innerText;
            const wrong = document.getElementById('a-wrong').innerText;
            const testTitle = document.getElementById('test-title').innerText || 'Quiz';

            const message = `🏆 *My Performance Analysis*\\n\\n📝 *Test:* ${testTitle}\\n🎯 *Score:* ${score}\\n✅ *Attempted:* ${attempted}\\n✔️ *Correct:* ${correct}\\n❌ *Wrong:* ${wrong}\\n\\n📂 *(My detailed Response Sheet HTML has been downloaded to my device)*\\n\\nCan you beat my score? Join *Spartans - Daily Challenge & Discussion* group to practice and solve doubts! 🚀\\n\\n👉 *Join Group:* https://t.me/Spartans_Prep`;

            const shareUrl = `https://t.me/share/url?url=https://t.me/Spartans_Prep&text=${encodeURIComponent(message)}`;
            window.open(shareUrl, '_blank');
        }

        function submitExam() {
            if (lastQTime !== null && s.mode === 'test') {
                const timeSpent = Math.floor((Date.now() - lastQTime) / 1000);
                if (s.res[s.idx]) {
                    if (s.res[s.idx].timeSpent === undefined) s.res[s.idx].timeSpent = 0;
                    s.res[s.idx].timeSpent += timeSpent;
                }
            }
            closeSubmitModal(); clearInterval(s.timer);
            localStorage.removeItem(storageKey);
            let c = 0, w = 0, att = 0;
            let totalScore = 0;

            s.qs.forEach((q, i) => {
                let opt = s.res[i].opt;
                let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;
                let posMarks = parseFloat(q.positive_marks || q.correct_score || 2);
                let negMarks = parseFloat(q.negative_marks || q.negative_score || 0.5);

                if (opt !== null) {
                    att++;
                    if (opt === cIdx) {
                        c++;
                        totalScore += posMarks;
                    } else {
                        w++;
                        totalScore -= negMarks;
                    }
                }
            });

            document.getElementById('a-score').innerText = totalScore.toFixed(2);
            document.getElementById('a-attempted').innerText = att;
            document.getElementById('a-corr').innerText = c;
            document.getElementById('a-wrong').innerText = w;

            s.mode = 'review';
            document.getElementById('test-actions').classList.add('hidden');
            document.getElementById('sidebar-foot').classList.add('hidden');
            document.getElementById('test-legend').classList.add('hidden');
            document.getElementById('hdr-actions-test').classList.add('hidden');

            if (s.examMode !== 'quiz') {
                document.getElementById('hdr-actions-review').classList.remove('hidden');
                document.getElementById('hdr-actions-review').classList.add('flex');
                document.getElementById('review-nav-bar').classList.remove('hidden');
                document.getElementById('review-nav-bar').classList.add('flex');
                document.getElementById('btn-detailed-solution').style.display = 'none';
            } else {
                document.getElementById('quiz-actions').classList.add('hidden');
                document.getElementById('btn-detailed-solution').style.display = 'inline-block';
            }

            loadQ(0); openAnalysisModal();
        }

        function downloadResponseCard() {
            let htmlContent = `
            <!DOCTYPE html>
            <html>
            <head>
                <title>Response Card - ${s.name}</title>
                <style>
                    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; background: #f8fafc; color: #334155; padding: 20px; line-height: 1.6; }
                    .header { text-align: center; margin-bottom: 20px; }
                    .summary { display: flex; justify-content: space-around; background: white; padding: 20px; border-radius: 8px; margin-bottom: 30px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
                    .summary div { text-align: center; }
                    .summary span { display: block; font-size: 24px; font-weight: bold; }
                    .q-container { background: white; padding: 20px; border-radius: 8px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); page-break-inside: avoid; }
                    .q-header { display: flex; justify-content: space-between; border-bottom: 1px solid #e2e8f0; padding-bottom: 10px; margin-bottom: 15px; font-weight: bold; color: #475569; }
                    .q-text { font-size: 1.05rem; margin-bottom: 15px; }
                    .q-text img, .opt-row img, .solution-box img { max-width: 100%; height: auto; }
                    .opt-row { display: flex; align-items: flex-start; padding: 12px 15px; margin-bottom: 10px; border: 1px solid #e2e8f0; border-radius: 6px; }
                    .opt-row.is-correct { border-color: #22c55e; background: #f0fdf4; }
                    .opt-row.is-wrong { border-color: #ef4444; background: #fef2f2; }
                    .opt-label { margin-right: 15px; font-weight: bold; }
                    .solution-box { margin-top: 15px; padding: 15px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; }
                    .badge { font-size: 0.8rem; padding: 2px 6px; border-radius: 4px; margin-left: 10px; }
                    .badge.correct { background: #22c55e; color: white; }
                    .badge.wrong { background: #ef4444; color: white; }
                    .badge.unattempted { background: #64748b; color: white; }
                </style>
            </head>
            <body>
                <div class="header">
                    <h1>Mock Test Response Card</h1>
                    <h2>Student: ${s.name}</h2>
                </div>
                <div class="summary">
                    <div><span style="color:#3b82f6;">${document.getElementById('a-score').innerText}</span>Score</div>
                    <div><span style="color:#1e293b;">${document.getElementById('a-attempted').innerText}</span>Attempted</div>
                    <div><span style="color:#22c55e;">${document.getElementById('a-corr').innerText}</span>Correct</div>
                    <div><span style="color:#ef4444;">${document.getElementById('a-wrong').innerText}</span>Wrong</div>
                </div>
            `;

            const sections = {};
            let secCounter = 1;
            s.qs.forEach((q, i) => {
                const sId = q.section_id || "Other";
                if (!sections[sId]) {
                    sections[sId] = {
                        name: q.subject || q.section_name || `Section ${secCounter++}`,
                        qs: []
                    };
                }
                sections[sId].qs.push({ q, i });
            });

            for (const [sId, group] of Object.entries(sections)) {
                htmlContent += `<h2 style="background:#e2e8f0; padding:12px; margin-top:40px; margin-bottom:20px; border-radius:6px; color:#1e293b; text-align:center;">${group.name}</h2>`;

                group.qs.forEach(({ q, i }) => {
                    let opt = s.res[i].opt;
                    let cIdx = q.answer ? parseInt(q.answer) - 1 : 0;

                    let statBadge = '<span class="badge unattempted">Unattempted</span>';
                    if (opt !== null) {
                        statBadge = (opt === cIdx) ? '<span class="badge correct">Correct</span>' : '<span class="badge wrong">Wrong</span>';
                    }

                    let timeStr = "";
                    if (s.res[i].timeSpent !== undefined) {
                        const m = Math.floor(s.res[i].timeSpent / 60);
                        const sec = s.res[i].timeSpent % 60;
                        timeStr = `⏱ ${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;
                    }

                    htmlContent += `
                    <div class="q-container">
                        <div class="q-header">
                            <div>No. ${i + 1} ${statBadge}</div>
                            <div>${timeStr}</div>
                        </div>
                        <div class="q-text">${q.question || ''}</div>
                    `;

                    let optionsCount = 0;
                    for (let j = 1; j <= 10; j++) {
                        if (q[`option_${j}`] || q[`option_image_${j}`]) optionsCount++;
                    }

                    for (let j = 1; j <= optionsCount; j++) {
                        let oIdx = j - 1;
                        const txt = q[`option_${j}`] || '';
                        const img = q[`option_image_${j}`] ? `<br><img src="${q[`option_image_${j}`]}">` : '';

                        let optClass = '';
                        let marker = '';
                        if (oIdx === cIdx) {
                            optClass = 'is-correct';
                        }
                        if (opt === oIdx && opt !== cIdx) {
                            optClass = 'is-wrong';
                            marker = ' <strong style="color:#ef4444;">[Your Answer]</strong>';
                        }
                        if (opt === oIdx && opt === cIdx) {
                            marker = ' <strong style="color:#22c55e;">[Your Answer]</strong>';
                        }

                        htmlContent += `
                        <div class="opt-row ${optClass}">
                            <div class="opt-label">${String.fromCharCode(65 + oIdx)}.</div>
                            <div>${txt} ${img} ${marker}</div>
                        </div>`;
                    }

                    let solHtml = q.solution_text || '';
                    if (q.solution_image_1) solHtml += `<br><img src="${q.solution_image_1}">`;
                    if (q.solution_image_2) solHtml += `<br><img src="${q.solution_image_2}">`;

                    if (!solHtml.trim()) solHtml = "No detailed solution provided.";

                    htmlContent += `
                        <div class="solution-box">
                            <strong>Solution:</strong><br><br>${solHtml}
                        </div>
                    </div>`;
                });
            }

            htmlContent += `
                <script>
                    window.onload = function() { window.print(); }
                <\\/script>
            </body>
            </html>`;

            const blob = new Blob([htmlContent], { type: 'text/html' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `Response_Card_${s.name.replace(/\\s+/g, '_')}.html`;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
        }
    </script>
</body>

</html>"""

    return (
        template.replace("__SAFE_TITLE__", safe_title)
        .replace("__TOTAL_SECONDS__", str(total_seconds))
        .replace("__TEST_DATA_JSON__", test_data_json)
    )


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
    chapter_thumb: str = "",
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

        quiz_refs = _extract_quiz_refs(item)
        video_id = item.get("id") or item.get("_id") or item.get("video_id")
        vid_meta: dict = {}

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
                    "thumbnail": vid_meta.get("thumbnail", ""),
                    "topicThumbnail": chapter_thumb,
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
                "video_id": video_id or "",
                "pdf_field": pdf_field,
                "cookie": vid_meta.get("cookie") or _extract_cookie_header(item),
                "subject_id": item.get("_subject_id", ""),
                "topic_id": item.get("_topic_id", ""),
                "concept_id": item.get("_concept_id", ""),
                "parent_id": item.get("_parent_id", ""),
                "topicThumbnail": chapter_thumb,
                "chapterName": forum_chapter,
                "topicName": item_trail,
                "subjectName": clean_subject,
                "timestamp": timestamp,
                "api_base": api_base,
                "batch_id": batch_id,
                "token": token,
                "userid": userid,
            })

        # If item wasn't queued as a video (e.g. PDF/other) yet has quiz_count/tests_count > 0 without inline quiz_id, probe details
        if (
            not quiz_refs
            and "quiz_items" not in vid_meta
            and video_id
            and (
                _is_valid_quiz_ref_val(item.get("quiz_count"))
                or _is_valid_quiz_ref_val(item.get("tests_count"))
            )
        ):
            await resolve_single_video_url(
                session,
                api_base,
                batch_id,
                video_id,
                headers,
                item_data=item,
                preferred_resolution=resolution,
                extra_meta=vid_meta,
            )

        # --- 3. QUIZ / ATTEMPT QUIZ -> INTERACTIVE HTML FILE (Supports standalone & lecture-attached quizzes) ---
        # Merge any quiz/test refs discovered inside fetchVideoDetailsById as well as folder/topic item
        merged_quiz_candidates: list[tuple[str, str, dict]] = [
            (qid, qkind, item) for qid, qkind in quiz_refs
        ]
        seen_pair_keys = {(qid, qkind) for qid, qkind, _ in merged_quiz_candidates}
        for q_vid_item in vid_meta.get("quiz_items", []) or []:
            for qid, qkind in _extract_quiz_refs(q_vid_item):
                if (qid, qkind) not in seen_pair_keys:
                    seen_pair_keys.add((qid, qkind))
                    merged_quiz_candidates.append((qid, qkind, q_vid_item))

        if not merged_quiz_candidates and (
            _extract_questions_list_from_payload(item)
            or any(isinstance(item.get(k), str) and item.get(k).strip() for k in QUIZ_JSON_URL_KEYS)
        ):
            inline_qid = _is_valid_quiz_ref_val(item.get("id") or item.get("_id")) or f"inline_{hash(title)}"
            merged_quiz_candidates.append((inline_qid, "test" if "TEST" in material_type else "quiz", item))

        for quiz_id, quiz_kind, quiz_source_item in merged_quiz_candidates:
            if stop_check and stop_check():
                stats["stopped"] = True
                return

            seen_qids = stats.setdefault("_seen_quiz_ids", set())
            seen_key = f"{quiz_kind}:{quiz_id}"
            if seen_key not in seen_qids:
                questions = await fetch_quiz_questions(
                    session, api_base, batch_id, quiz_id, headers, item_data=quiz_source_item, quiz_kind=quiz_kind
                )
                if questions:
                    seen_qids.add(seen_key)
                    quiz_label = f"{title} - Quiz" if "quiz" not in title.lower() else title
                    dur_raw = quiz_source_item.get("time") or quiz_source_item.get("duration") or quiz_source_item.get("total_time") or item.get("time")
                    dur_mins = int(str(dur_raw).strip()) if (dur_raw is not None and str(dur_raw).strip().isdigit()) else None
                    html_content = build_quiz_html_content(
                        quiz_label, clean_subject, item_trail, questions, duration_minutes=dur_mins, quiz_id=quiz_id
                    )
                    v_kind_path = "quiz" if quiz_kind == "quiz" else "test"
                    virtual_quiz_url = f"{api_base.rstrip('/')}/{v_kind_path}/{batch_id}/{quiz_id}"
                    stats["scanned"] += 1
                    await queue.put({
                        "url": virtual_quiz_url,
                        "name": quiz_label,
                        "type": "quiz_html",
                        "html_content": html_content,
                        "quiz_id": quiz_id,
                        "question_count": len(questions),
                        "topicThumbnail": chapter_thumb,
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
    """Fetch folder items trying ClassX v3, v2, and v1 endpoints (with parent_id=0 fallback)."""
    pid_candidates = [str(parent_id)]
    if str(parent_id) == "-1":
        pid_candidates.append("0")

    for pid in pid_candidates:
        endpoints = [
            f"{api_base}/get/folder_contentsv3?course_id={batch_id}&parent_id={pid}&start=-1",
            f"{api_base}/get/folder_contentsv2?course_id={batch_id}&parent_id={pid}&start=-1",
            f"{api_base}/get/folder_contentsv2?course_id={batch_id}&start={pid}",
            f"{api_base}/get/folder_contents?course_id={batch_id}&parent_id={pid}&start=-1",
        ]
        for ep in endpoints:
            res = await fetch(session, ep, headers)
            entries = res.get("data", []) if isinstance(res, dict) else []
            if isinstance(entries, list) and entries:
                return entries
    return []


async def _fetch_topic_concept_classes(
    session,
    api_base: str,
    batch_id,
    subject_id,
    topic_id,
    concept_id,
    headers: dict,
) -> list[dict]:
    """Fetch topic/concept classes trying ClassX v3 -> v2 -> v1 endpoints."""
    qs = f"courseid={batch_id}&subjectid={subject_id}&topicid={topic_id}&conceptid={concept_id}&start=-1"
    for suffix in ("apiv3", "apiv2", "api"):
        url = f"{api_base}/get/livecourseclassbycoursesubtopconcept{suffix}?{qs}"
        res = await fetch(session, url, headers)
        items = res.get("data", []) if isinstance(res, dict) else []
        if isinstance(items, list) and items:
            return items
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
            entry["_parent_id"] = str(parent_id)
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
    folder_thumb: str = "",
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
            entry["_parent_id"] = str(parent_id)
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
            chapter_thumb=folder_thumb,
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

        cur_folder_thumb = extract_topic_thumbnail(folder) or folder_thumb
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
                folder_thumb=cur_folder_thumb,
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
                    chapter_thumb=cur_folder_thumb,
                )


def _extract_list_from_api_payload(payload) -> list[dict]:
    """Extract a list of dicts from varied AppX/ClassX list/dict payloads."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for k in ("data", "tests", "test_list", "test_series", "quizzes", "quiz_list", "subjects", "items", "list"):
            val = payload.get(k)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                nested = _extract_list_from_api_payload(val)
                if nested:
                    return nested
    return []


def _extract_series_ids_from_obj(obj) -> list[str]:
    """Extract linked test_series_id values from a course or test-series dict."""
    ids: list[str] = []
    if not isinstance(obj, dict):
        return ids
    for k in ("test_series_id", "testseries_id", "testSeriesId", "linked_test_series_id", "linked_testseries_id"):
        raw = obj.get(k)
        if isinstance(raw, (int, str)):
            for part in str(raw).split(","):
                v = _is_valid_quiz_ref_val(part)
                if v and v not in ids:
                    ids.append(v)
        elif isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict):
                    v = _is_valid_quiz_ref_val(entry.get("id") or entry.get("test_series_id") or entry.get("testseries_id"))
                else:
                    v = _is_valid_quiz_ref_val(entry)
                if v and v not in ids:
                    ids.append(v)
    for list_k in ("test_series", "testseries", "testSeries", "test_series_details"):
        ts_list = obj.get(list_k)
        if isinstance(ts_list, list):
            for entry in ts_list:
                if isinstance(entry, dict):
                    v = _is_valid_quiz_ref_val(entry.get("id") or entry.get("test_series_id") or entry.get("testseries_id"))
                    if v and v not in ids:
                        ids.append(v)
    return ids


def _looks_like_direct_test_item(t: dict) -> bool:
    """Return True if a dict represents a test/quiz item rather than a test-series container."""
    if not isinstance(t, dict):
        return False
    if any(t.get(k) for k in QUIZ_JSON_URL_KEYS):
        return True
    if _extract_questions_list_from_payload(t):
        return True
    direct_test_keys = (
        "test_id", "testid", "test_title_id", "quiz_id", "quiz_title_id",
        "total_questions", "totalQuestions", "question_count", "duration", "time",
        "pdf_link", "solution_pdf", "question_pdf",
    )
    return any(_is_valid_quiz_ref_val(t.get(k)) for k in direct_test_keys)


async def _fetch_first_valid_list(session, endpoints: list[str], headers: dict) -> list[dict]:
    """Try endpoint variants in order and return the first non-empty list of dicts."""
    for ep in endpoints:
        res = await fetch(session, ep, headers)
        rows = _extract_list_from_api_payload(res)
        if rows:
            return rows
    return []


async def _emit_course_test_entry(
    session,
    api_base: str,
    batch_id,
    headers: dict,
    token: str,
    userid,
    queue: asyncio.Queue,
    stats: dict,
    t: dict,
    default_kind: str = "test",
    selected_norm: set[str] | None = None,
    from_linked_series: bool = False,
    series_title: str = "",
):
    """Resolve and queue a test/quiz (HTML + any attached PDF) into the dedicated Tests & Quizzes topic."""
    if not isinstance(t, dict):
        return

    if not from_linked_series:
        t_cid = str(t.get("course_id") or t.get("courseid") or t.get("batch_id") or "").strip()
        if t_cid and t_cid not in ("0", "-1", "none", "null") and str(batch_id) and t_cid != str(batch_id).strip():
            return

    raw_title = (
        t.get("Title")
        or t.get("title")
        or t.get("quiz_title")
        or t.get("test_title")
        or t.get("name")
        or ""
    )
    title = " ".join(str(raw_title).split())
    t_subj = " ".join(str(t.get("subject_name") or t.get("subject") or t.get("subjectName") or "").split())
    t_topic = " ".join(str(t.get("topic_name") or t.get("chapter_name") or series_title or "").split())

    include_all_tests = not selected_norm or bool(
        selected_norm & {"tests & quizzes", "tests", "test", "quizzes", "quiz"}
    )
    if not include_all_tests and t_subj and t_subj.casefold() not in selected_norm:
        return

    if default_kind == "quiz":
        qid = _is_valid_quiz_ref_val(
            t.get("quiz_title_id") or t.get("quiz_id") or t.get("quizId") or t.get("id")
        )
        qkind = "quiz"
    else:
        qid, qkind = _extract_quiz_ref(t)
        direct_id = _is_valid_quiz_ref_val(t.get("id") or t.get("test_id") or t.get("testid"))
        if direct_id and (not qid or qkind != "test" or _is_valid_quiz_ref_val(t.get("test_series_id")) == qid):
            qid = direct_id
            qkind = "test"

    test_forum_topic = "Tests & Quizzes"
    subj_label = t_subj or "Tests & Quizzes"
    display_topic = t_topic or test_forum_topic
    timestamp = t.get("strtotime") or t.get("date_and_time") or ""

    seen_qids = stats.setdefault("_seen_quiz_ids", set())
    if qid and f"{qkind}:{qid}" not in seen_qids:
        questions = await fetch_quiz_questions(
            session, api_base, batch_id, qid, headers, item_data=t, quiz_kind=qkind
        )
        if questions:
            seen_qids.add(f"{qkind}:{qid}")
            if not title:
                title = f"{'Quiz' if qkind == 'quiz' else 'Test'} {qid}"
            if qkind == "quiz":
                item_label = f"{title} - Quiz" if "quiz" not in title.lower() else title
            else:
                item_label = title if ("test" in title.lower() or "quiz" in title.lower()) else f"{title} - Test"
            dur_raw = t.get("time") or t.get("duration") or t.get("total_time")
            dur_mins = int(str(dur_raw).strip()) if (dur_raw is not None and str(dur_raw).strip().isdigit()) else None
            html_content = build_quiz_html_content(
                item_label, subj_label, display_topic, questions, duration_minutes=dur_mins, quiz_id=qid
            )
            v_kind_path = "quiz" if qkind == "quiz" else "test"
            virtual_quiz_url = f"{api_base.rstrip('/')}/{v_kind_path}/{batch_id}/{qid}"
            stats["scanned"] += 1
            await queue.put({
                "url": virtual_quiz_url,
                "name": item_label,
                "type": "quiz_html",
                "html_content": html_content,
                "quiz_id": qid,
                "question_count": len(questions),
                "chapterName": test_forum_topic,
                "topicName": display_topic,
                "subjectName": subj_label,
                "timestamp": timestamp,
                "api_base": api_base,
                "batch_id": batch_id,
                "token": token,
                "userid": userid,
            })

    # Also extract any attached test/solution PDFs on the test entry
    seen_test_pdfs = stats.setdefault("_seen_test_pdf_urls", set())
    test_pdf_keys = tuple(PDF_FIELD_KEYS) + ("solution_pdf", "question_pdf", "test_pdf", "paper_pdf")
    for pdf_field in test_pdf_keys:
        raw_pdf = t.get(pdf_field, "")
        if not raw_pdf or not isinstance(raw_pdf, str):
            continue
        pdf_url = _try_decrypt_url(raw_pdf.strip())
        if not pdf_url or not pdf_url.startswith("http") or pdf_url in seen_test_pdfs:
            continue
        lower_u = pdf_url.lower().split("?")[0]
        if lower_u.endswith((".m3u8", ".mp4", ".mpd", ".mkv")):
            continue
        seen_test_pdfs.add(pdf_url)
        pdf_label = _resolve_exact_pdf_name(
            t, pdf_field, pdf_url, title or f"Test {qid or 'Notes'}", 1, total_pdfs=1, is_pdf_only=True
        )
        stats["scanned"] += 1
        await queue.put({
            "url": pdf_url,
            "name": pdf_label,
            "type": "pdf",
            "is_pdf": True,
            "chapterName": test_forum_topic,
            "topicName": display_topic,
            "subjectName": subj_label,
            "timestamp": timestamp,
            "api_base": api_base,
            "batch_id": batch_id,
            "token": token,
            "userid": userid,
        })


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
    selected_subjects=None,
):
    """Scan separate course-level Test/Quiz/TestSeries tabs across AppX/ClassX apps and route into Tests & Quizzes topic."""
    if stop_check and stop_check():
        return
    selected_norm = {str(x).strip().casefold() for x in (selected_subjects or []) if str(x).strip()}
    uid_q = str(userid or (headers or {}).get("User-ID") or (headers or {}).get("User-Id") or "").strip()
    before_scanned = stats.get("scanned", 0)

    # 1. Discover any linked test_series_id(s) from course metadata
    discovered_series: dict[str, str] = {}
    for course_ep in (
        f"{api_base}/get/course_by_id?id={batch_id}",
        f"{api_base}/get/coursedetails?id={batch_id}",
    ):
        if stop_check and stop_check():
            return
        cres = await fetch(session, course_ep, headers)
        if isinstance(cres, dict):
            c_obj = cres.get("data")
            if isinstance(c_obj, list) and c_obj:
                c_obj = c_obj[0]
            if isinstance(c_obj, dict):
                for ts_id in _extract_series_ids_from_obj(c_obj):
                    discovered_series.setdefault(ts_id, "")
                break

    # 2. Scan course test-series list endpoints
    series_endpoint_groups = [
        [
            f"{api_base}/get/testseriesbycourse?courseid={batch_id}&userid={uid_q}&start=-1",
            f"{api_base}/get/testseriesbycourse?courseid={batch_id}&userid={uid_q}",
            f"{api_base}/get/testseriesbycourse?course_id={batch_id}&userid={uid_q}&start=-1",
            f"{api_base}/get/test_series_by_course?courseid={batch_id}&userid={uid_q}&start=-1",
            f"{api_base}/get/test_series_by_course?course_id={batch_id}&userid={uid_q}&start=-1",
        ],
        [
            f"{api_base}/get/alltestseriesfrmcourse?courseid={batch_id}&start=-1",
            f"{api_base}/get/course_test_series?course_id={batch_id}&start=-1",
            f"{api_base}/get/course_test_series?courseid={batch_id}&start=-1",
            f"{api_base}/get/get_test_series_by_course?course_id={batch_id}&start=-1",
            f"{api_base}/get/get_test_series_by_course?courseid={batch_id}&start=-1",
            f"{api_base}/get/test_series?course_id={batch_id}&start=-1",
            f"{api_base}/get/get_all_test_series?course_id={batch_id}&start=-1",
        ],
    ]
    for s_eps in series_endpoint_groups:
        if stop_check and stop_check():
            return
        s_rows = await _fetch_first_valid_list(session, s_eps, headers)
        for entry in _sort_bottom_to_top(s_rows):
            if stop_check and stop_check():
                stats["stopped"] = True
                return
            if _looks_like_direct_test_item(entry):
                await _emit_course_test_entry(
                    session, api_base, batch_id, headers, token, userid, queue, stats,
                    entry, default_kind="test", selected_norm=selected_norm,
                )
            else:
                ts_id = _is_valid_quiz_ref_val(
                    entry.get("test_series_id") or entry.get("testseries_id") or entry.get("id") or entry.get("_id")
                )
                ts_title = " ".join(str(entry.get("title") or entry.get("Title") or entry.get("name") or "").split())
                if ts_id:
                    discovered_series.setdefault(ts_id, ts_title)

    # 3. Fetch tests inside each discovered test series
    for ts_id, ts_title in list(discovered_series.items()):
        if stop_check and stop_check():
            stats["stopped"] = True
            return
        ts_test_rows = await _fetch_first_valid_list(
            session,
            [
                f"{api_base}/get/test_titlev2?testseriesid={ts_id}&subject_id=-1&userid={uid_q}&start=-1",
                f"{api_base}/get/test_titlev2?testseriesid={ts_id}&userid={uid_q}&start=-1",
                f"{api_base}/get/test_titlev2?test_series_id={ts_id}&userid={uid_q}&start=-1",
                f"{api_base}/get/test_titlev2?testseriesid={ts_id}&subject_id=-1&start=-1",
                f"{api_base}/get/test_title?testseriesid={ts_id}&userid={uid_q}&start=-1",
                f"{api_base}/get/test_title?testseriesid={ts_id}&start=-1",
                f"{api_base}/get/test_title?test_series_id={ts_id}&start=-1",
                f"{api_base}/get/test_title_list?test_series_id={ts_id}&start=-1",
                f"{api_base}/get/get_test_titles?test_series_id={ts_id}&start=-1",
            ],
            headers,
        )
        if not ts_test_rows:
            ts_subjects = await _fetch_first_valid_list(
                session,
                [
                    f"{api_base}/get/allsubjectfrmtestseries?testseriesid={ts_id}&start=-1",
                    f"{api_base}/get/allsubjectfrmtestseries?testseriesid={ts_id}",
                    f"{api_base}/get/test_subjects?testseriesid={ts_id}",
                    f"{api_base}/get/test_subjects?test_series_id={ts_id}",
                ],
                headers,
            )
            for sub in ts_subjects:
                if stop_check and stop_check():
                    stats["stopped"] = True
                    return
                sub_id = _is_valid_quiz_ref_val(sub.get("subjectid") or sub.get("subject_id") or sub.get("id"))
                if not sub_id:
                    continue
                sub_tests = await _fetch_first_valid_list(
                    session,
                    [
                        f"{api_base}/get/test_titlev2?testseriesid={ts_id}&subject_id={sub_id}&userid={uid_q}&start=-1",
                        f"{api_base}/get/test_title?testseriesid={ts_id}&subject_id={sub_id}&start=-1",
                    ],
                    headers,
                )
                ts_test_rows.extend(sub_tests)

        for t in _sort_bottom_to_top(ts_test_rows):
            if stop_check and stop_check():
                stats["stopped"] = True
                return
            await _emit_course_test_entry(
                session, api_base, batch_id, headers, token, userid, queue, stats,
                t, default_kind="test", selected_norm=selected_norm,
                from_linked_series=True, series_title=ts_title,
            )

    # 4. Scan direct course-level quiz & test endpoints (without breaking across distinct endpoints)
    direct_endpoint_groups = [
        (
            "quiz",
            [
                f"{api_base}/get/quiztitlesbycourse?courseid={batch_id}&userid={uid_q}&folder_wise_course=1",
                f"{api_base}/get/quiztitlesbycourse?courseid={batch_id}&userid={uid_q}&folder_wise_course=0",
            ],
        ),
        (
            "test",
            [
                f"{api_base}/get/testtitlesbycourse?courseid={batch_id}&userid={uid_q}&folder_wise_course=1",
                f"{api_base}/get/testtitlesbycourse?courseid={batch_id}&userid={uid_q}&folder_wise_course=0",
            ],
        ),
        (
            "test",
            [
                f"{api_base}/get/get_live_test?course_id={batch_id}&start=-1",
                f"{api_base}/get/get_live_test?courseid={batch_id}&start=-1",
            ],
        ),
        (
            "test",
            [
                f"{api_base}/get/livecoursetest?courseid={batch_id}&start=-1",
                f"{api_base}/get/livecoursetest?course_id={batch_id}&start=-1",
            ],
        ),
        (
            "test",
            [
                f"{api_base}/get/livecoursetestv2?courseid={batch_id}&start=-1",
            ],
        ),
        (
            "test",
            [
                f"{api_base}/get/test_titlev2?course_id={batch_id}&start=-1",
                f"{api_base}/get/test_titlev2?courseid={batch_id}&start=-1",
            ],
        ),
        (
            "test",
            [
                f"{api_base}/get/test_title?course_id={batch_id}&start=-1",
                f"{api_base}/get/test_title?courseid={batch_id}&start=-1",
            ],
        ),
        (
            "test",
            [
                f"{api_base}/get/test_title_list?course_id={batch_id}&start=-1",
                f"{api_base}/get/test_title_list?courseid={batch_id}&start=-1",
            ],
        ),
        (
            "test",
            [
                f"{api_base}/get/get_all_test_by_course?course_id={batch_id}&start=-1",
                f"{api_base}/get/get_all_test_by_course?courseid={batch_id}&start=-1",
            ],
        ),
        (
            "test",
            [
                f"{api_base}/get/get_test_by_course?course_id={batch_id}&start=-1",
                f"{api_base}/get/get_test_by_course?courseid={batch_id}&start=-1",
                f"{api_base}/get/course_tests?course_id={batch_id}&start=-1",
                f"{api_base}/get/alltestfrmcourse?courseid={batch_id}&start=-1",
                f"{api_base}/get/alltestsfrmcourse?courseid={batch_id}&start=-1",
                f"{api_base}/get/folder_wise_course_test?course_id={batch_id}&start=-1",
            ],
        ),
    ]

    for default_kind, ep_variants in direct_endpoint_groups:
        if stop_check and stop_check():
            return
        rows = await _fetch_first_valid_list(session, ep_variants, headers)
        for t in _sort_bottom_to_top(rows):
            if stop_check and stop_check():
                stats["stopped"] = True
                return
            await _emit_course_test_entry(
                session, api_base, batch_id, headers, token, userid, queue, stats,
                t, default_kind=default_kind, selected_norm=selected_norm,
            )
    added_tests = max(0, stats.get("scanned", 0) - before_scanned)
    LOGGER.info(
        f"[Course Tests Scan] Batch={batch_id} | LinkedSeries={list(discovered_series.keys())} | Added={added_tests}"
    )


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
                    session, api_base, batch_id, headers, token, userid, queue, stats, stop_check, selected_subjects=selected_subjects
                )
                return

            for subject in subjects:
                if stop_check and stop_check():
                    stats["stopped"] = True
                    return

                si = subject.get("subjectid")
                sn = " ".join(str(subject.get("subject_name") or "General").split())
                subj_thumb = extract_topic_thumbnail(subject)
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
                    chap_thumb = extract_topic_thumbnail(topic) or subj_thumb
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

                            items = await _fetch_topic_concept_classes(
                                session, api_base, batch_id, si, topic_id, concept_id, headers
                            )
                            for it in items:
                                if isinstance(it, dict):
                                    it["_custom_trail"] = clean_chapter_trail
                                    it["_subject_id"] = si
                                    it["_topic_id"] = topic_id
                                    it["_concept_id"] = concept_id
                                    merged_chapter_items.append(it)

                        if merged_chapter_items:
                            base_trail = topic_name if (topic_name and topic_name.lower() != sn.lower()) else sn
                            await _enqueue_content_items(
                                session, api_base, batch_id, headers, merged_chapter_items,
                                sn, base_trail, token, userid, queue, stats, stop_check,
                                primary_chapter_name=smart_chap,
                                resolution=resolution,
                                chapter_thumb=chap_thumb,
                            )
                        else:
                            subtopics = []

                    if not subtopics:
                        clean_chapter_trail = (
                            topic_name
                            if topic_name and topic_name.lower() != sn.lower()
                            else sn
                        )
                        items = await _fetch_topic_concept_classes(
                            session, api_base, batch_id, si, topic_id, "", headers
                        )
                        for it in items:
                            if isinstance(it, dict):
                                it["_subject_id"] = si
                                it["_topic_id"] = topic_id
                                it["_concept_id"] = ""
                        if items:
                            await _enqueue_content_items(
                                session, api_base, batch_id, headers, items,
                                sn, clean_chapter_trail, token, userid, queue, stats, stop_check,
                                primary_chapter_name=smart_chap,
                                resolution=resolution,
                                chapter_thumb=chap_thumb,
                            )

            await _scan_course_level_quizzes(
                session, api_base, batch_id, headers, token, userid, queue, stats, stop_check, selected_subjects=selected_subjects
            )
    except RateLimitError as rle:
        stats["rate_limited"] = str(rle)
        raise
    finally:
        stats["scan_done"] = True
        await queue.put(None)


async def extract_batch_apnaex_logic(batch_id, api_base, token, userid):
    queue = asyncio.Queue()
    stats = {"scanned": 0, "scan_done": False, "rate_limited": None, "stopped": False}
    await stream_batch_apnaex_logic(batch_id, api_base, token, userid, queue, stats)
    all_data = []
    while not queue.empty():
        item = await queue.get()
        if item is not None:
            all_data.append(item)
    return all_data