"""
modules/quiz_fetcher.py - Quiz & Test Question Fetcher & Course-Level Quiz Scanner
Handles quiz/test ID extraction across AppX/ClassX item schemas, JSON payload parsing,
multi-endpoint question retrieval, and course-level quiz/test scanning.
"""
import asyncio
import base64
import json
import os
import re
import sys
import time

from logger import LOGGER
from modules.quiz_html import build_quiz_html_content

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
    "test_title_question",
    "test_questions_json",
    "question_paper_url",
    "questions_file",
    "quiz_questions_url",
    "quiz_question_url",
    "questions_url",
    "test_question_url",
    "question_url",
    "question_link",
    "question_json",
    "test_question_json",
    "questions_json",
    "quiz_json",
    "json_url",
    "quiz_url",
    "file_url",
)


_QUIZ_ENDPOINT_CACHE: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {}
_QUIZ_LIST_ENDPOINT_CACHE: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {}
_DEAD_QUIZ_PATHS: dict[str, set[str]] = {}
_QUIZ_EMPTY_EP_CACHE: dict[tuple[str, str, tuple[str, ...]], float] = {}
_QUIZ_EMPTY_STRIKES: dict[tuple[str, str, tuple[str, ...]], set[tuple[str, ...]]] = {}
_QUIZ_GLOBAL_EMPTY: dict[tuple[str, str, tuple[str, ...]], float] = {}
_QUIZ_CACHE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "cache",
    "quiz_endpoint_cache.json",
)
_QUIZ_CACHE_LOADED = False
_QUIZ_EMPTY_TTL = 3600.0
_QUIZ_GLOBAL_EMPTY_TTL = 1800.0
_QUIZ_GLOBAL_EMPTY_AFTER = 8
_MAX_QUIZ_PROBES_PER_FETCH = 28


def _load_quiz_caches():
    """Load known working quiz/list endpoints, dead paths and empty-endpoint TTLs from disk."""
    global _QUIZ_CACHE_LOADED
    if _QUIZ_CACHE_LOADED:
        return
    _QUIZ_CACHE_LOADED = True
    try:
        if not os.path.exists(_QUIZ_CACHE_FILE):
            return
        with open(_QUIZ_CACHE_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
        for k, v in (data.get("endpoints") or {}).items():
            if "|" in k and isinstance(v, list) and len(v) == 2:
                base, kind = k.split("|", 1)
                _QUIZ_ENDPOINT_CACHE[(base, kind)] = (str(v[0]), tuple(v[1] or ()))
        for k, v in (data.get("list_endpoints") or {}).items():
            if "|" in k and isinstance(v, list) and len(v) == 2:
                base, gkey = k.split("|", 1)
                _QUIZ_LIST_ENDPOINT_CACHE[(base, gkey)] = (str(v[0]), tuple(v[1] or ()))
        for base, paths in (data.get("dead_paths") or {}).items():
            if isinstance(paths, list):
                _DEAD_QUIZ_PATHS.setdefault(base, set()).update(str(p) for p in paths)
        now = time.time()
        for raw_key, exp in (data.get("empty_endpoints") or {}).items():
            try:
                if float(exp) <= now:
                    continue
                parts = json.loads(raw_key)
                if isinstance(parts, list) and len(parts) == 3:
                    _QUIZ_EMPTY_EP_CACHE[(str(parts[0]), str(parts[1]), tuple(parts[2] or ()))] = float(exp)
            except Exception:
                continue
        for raw_key, exp in (data.get("global_empty_endpoints") or {}).items():
            try:
                if float(exp) <= now:
                    continue
                parts = json.loads(raw_key)
                if isinstance(parts, list) and len(parts) == 3:
                    _QUIZ_GLOBAL_EMPTY[(str(parts[0]), str(parts[1]), tuple(parts[2] or ()))] = float(exp)
            except Exception:
                continue
    except Exception as e:
        LOGGER.warning(f"[Quiz Cache] Load skipped: {e}")


def _save_quiz_caches():
    """Persist endpoint knowledge so restarts/resumes don't repeat speculative probing."""
    try:
        os.makedirs(os.path.dirname(_QUIZ_CACHE_FILE), exist_ok=True)
        now = time.time()
        data = {
            "endpoints": {
                f"{base}|{kind}": [sig[0], list(sig[1])]
                for (base, kind), sig in _QUIZ_ENDPOINT_CACHE.items()
                if isinstance(sig, (tuple, list)) and len(sig) == 2
            },
            "list_endpoints": {
                f"{base}|{gkey}": [sig[0], list(sig[1])]
                for (base, gkey), sig in _QUIZ_LIST_ENDPOINT_CACHE.items()
                if isinstance(sig, (tuple, list)) and len(sig) == 2
            },
            "dead_paths": {base: sorted(paths) for base, paths in _DEAD_QUIZ_PATHS.items() if paths},
            "empty_endpoints": {
                json.dumps([base, path, list(keys)]): exp
                for (base, path, keys), exp in _QUIZ_EMPTY_EP_CACHE.items()
                if exp > now
            },
            "global_empty_endpoints": {
                json.dumps([base, path, list(keys)]): exp
                for (base, path, keys), exp in _QUIZ_GLOBAL_EMPTY.items()
                if exp > now
            },
        }
        tmp_path = _QUIZ_CACHE_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp_path, _QUIZ_CACHE_FILE)
    except Exception as e:
        LOGGER.warning(f"[Quiz Cache] Save skipped: {e}")


def _endpoint_sig(url: str) -> tuple[str, tuple[str, ...]]:
    base_u, _, q_u = url.partition("?")
    p = "/" + base_u.split("/", 3)[-1] if "://" in base_u else base_u
    keys = tuple(sorted(kv.split("=", 1)[0] for kv in q_u.split("&") if kv))
    return (p, keys)


def _endpoint_full_sig(url: str) -> tuple[str, tuple[str, ...]]:
    """Path + exact query key=value pairs (resource-specific empty-endpoint cache key)."""
    base_u, _, q_u = url.partition("?")
    p = "/" + base_u.split("/", 3)[-1] if "://" in base_u else base_u
    params = tuple(sorted(kv for kv in q_u.split("&") if kv))
    return (p, params)


def _endpoint_base(url: str) -> str:
    base_u = url.partition("?")[0]
    if "://" in base_u:
        parts = base_u.split("/", 3)
        return "/".join(parts[:3])
    return ""


def _quiz_endpoint_group_key(base_key: str, url: str) -> tuple[str, str, tuple[str, ...]]:
    path, keys = _endpoint_sig(url)
    return (base_key, path, keys)


def _quiz_endpoint_is_known_working(base_key: str, url: str) -> bool:
    """True if this exact endpoint signature is cached as a working quiz/list endpoint."""
    sig = _endpoint_sig(url)
    for (base, _kind), cached_sig in _QUIZ_ENDPOINT_CACHE.items():
        if base == base_key and tuple(cached_sig) == sig:
            return True
    for (base, _gkey), cached_sig in _QUIZ_LIST_ENDPOINT_CACHE.items():
        if base == base_key and tuple(cached_sig) == sig:
            return True
    return False


def _quiz_is_empty_skipped(base_key: str, url: str) -> bool:
    now = time.time()
    per_key = (base_key, *_endpoint_full_sig(url))
    if _QUIZ_EMPTY_EP_CACHE.get(per_key, 0.0) > now:
        return True
    if _quiz_endpoint_is_known_working(base_key, url):
        return False
    return _QUIZ_GLOBAL_EMPTY.get(_quiz_endpoint_group_key(base_key, url), 0.0) > now


def _quiz_note_endpoint_empty(base_key: str, url: str):
    _QUIZ_EMPTY_EP_CACHE[(base_key, *_endpoint_full_sig(url))] = time.time() + _QUIZ_EMPTY_TTL
    gkey = _quiz_endpoint_group_key(base_key, url)
    _, params = _endpoint_full_sig(url)
    strikes = _QUIZ_EMPTY_STRIKES.setdefault(gkey, set())
    strikes.add(params)
    # Never blacklist a known-working endpoint globally just because a few resources
    # legitimately have zero questions; only unknown paths/queries get the shorter global TTL.
    if (
        len(strikes) >= _QUIZ_GLOBAL_EMPTY_AFTER
        and not _quiz_endpoint_is_known_working(base_key, url)
    ):
        _QUIZ_GLOBAL_EMPTY[gkey] = time.time() + _QUIZ_GLOBAL_EMPTY_TTL
        _save_quiz_caches()


def _quiz_note_endpoint_ok(base_key: str, url: str):
    gkey = _quiz_endpoint_group_key(base_key, url)
    had_strikes = _QUIZ_EMPTY_STRIKES.pop(gkey, None)
    had_global = _QUIZ_GLOBAL_EMPTY.pop(gkey, None)
    had_per = _QUIZ_EMPTY_EP_CACHE.pop((base_key, *_endpoint_full_sig(url)), None)
    if had_global or had_strikes or had_per:
        _save_quiz_caches()


def _is_empty_api_payload(res) -> bool:
    if res is None:
        return True
    if isinstance(res, list):
        return len(res) == 0
    if isinstance(res, dict):
        if not res:
            return True
        data = res.get("data")
        if data is None:
            return not any(res.get(k) for k in ("questions", "question_data", "question_list"))
        if isinstance(data, (list, dict)):
            return len(data) == 0
    return False


def _get_extractor_mod():
    mod = sys.modules.get("modules.appx_master")
    if mod is None:
        import modules.appx_master as mod
    return mod


async def _probe_fetch(ext, session, url: str, headers: dict):
    """Fetch a speculative fallback endpoint while suppressing expected 404 route noise."""
    sup_var = getattr(ext, "_SUPPRESS_404_LOG", None)
    tok = sup_var.set(True) if sup_var is not None else None
    try:
        return await ext.fetch(session, url, headers)
    finally:
        if tok is not None and sup_var is not None:
            sup_var.reset(tok)


def _last_fetch_was_404(ext) -> bool:
    st_var = getattr(ext, "_LAST_FETCH_STATUS", None)
    try:
        return bool(st_var is not None and int(st_var.get() or 0) in (400, 404))
    except Exception:
        return False


def _last_fetch_was_auth_err(ext) -> bool:
    st_var = getattr(ext, "_LAST_FETCH_STATUS", None)
    try:
        return bool(st_var is not None and int(st_var.get() or 0) in (401, 403))
    except Exception:
        return False


def _last_fetch_was_ok(ext) -> bool:
    st_var = getattr(ext, "_LAST_FETCH_STATUS", None)
    try:
        return bool(st_var is not None and int(st_var.get() or 0) == 200)
    except Exception:
        return False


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
        "question", "question_title", "question_title_eng", "question_text",
        "ques", "ques_eng", "ques_hindi", "question_eng", "question_hindi",
        "option_1", "option1", "option1_text", "opt_1", "opt1", "options", "option_a", "a",
        "question_image", "image_link_1",
    )
    return any(q.get(k) not in (None, "", []) for k in question_keys)


def _decode_embedded_json_str(raw_val: str):
    """Try parsing plain JSON, AES-decrypted JSON, or base64-decoded JSON from an embedded string."""
    s = str(raw_val or "").strip().lstrip("\ufeff")
    if not s or s.startswith(("http://", "https://")):
        return None
    if s.startswith(("[", "{")):
        try:
            return json.loads(s)
        except Exception:
            pass
    ext = sys.modules.get("modules.appx_master")
    if ext is not None and hasattr(ext, "decrypt"):
        try:
            dec = ext.decrypt(s)
            if dec:
                dec_s = dec.strip().lstrip("\ufeff")
                if dec_s.startswith(("[", "{")):
                    return json.loads(dec_s)
        except Exception:
            pass
    try:
        if len(s) >= 8 and not any(ch.isspace() for ch in s):
            b_dec = base64.b64decode(s, validate=True).decode("utf-8", errors="ignore").strip().lstrip("\ufeff")
            if b_dec.startswith(("[", "{")):
                return json.loads(b_dec)
    except Exception:
        pass
    return None


def _extract_questions_list_from_payload(payload) -> list[dict]:
    """Extract question dicts from arrays, embedded/encrypted JSON strings, nested dicts, or section lists."""
    if isinstance(payload, str):
        parsed = _decode_embedded_json_str(payload)
        if parsed is None:
            return []
        payload = parsed
    if isinstance(payload, list) and len(payload) > 0:
        qs = [q for q in payload if _looks_like_question_dict(q)]
        if qs:
            return qs
        collected: list[dict] = []
        for entry in payload:
            if isinstance(entry, dict):
                sub_qs = _extract_questions_list_from_payload(entry)
                if sub_qs:
                    sec_name = str(entry.get("section_name") or entry.get("subject_name") or "").strip()
                    if sec_name:
                        for sq in sub_qs:
                            sq.setdefault("section_name", sec_name)
                    collected.extend(sub_qs)
        if collected:
            return collected
    if isinstance(payload, dict):
        for k in (
            "data", "questions", "question_list", "questions_list",
            "quiz_questions", "test_questions", "items",
            "sections", "section_list", "test_sections", "quiz_data", "test_data",
        ):
            val = payload.get(k)
            if isinstance(val, str):
                val = _decode_embedded_json_str(val)
            if isinstance(val, list) and len(val) > 0:
                qs = [q for q in val if _looks_like_question_dict(q)]
                if qs:
                    return qs
                nested_list_qs = _extract_questions_list_from_payload(val)
                if nested_list_qs:
                    return nested_list_qs
            if isinstance(val, dict):
                nested = _extract_questions_list_from_payload(val)
                if nested:
                    return nested
                dict_vals = [v for v in val.values() if isinstance(v, (dict, list))]
                if dict_vals:
                    nested_vals = _extract_questions_list_from_payload(dict_vals)
                    if nested_vals:
                        return nested_vals
    return []


async def _fetch_questions_from_json_url(
    session, raw_url: str, headers: dict, quiz_meta_out: dict | None = None
) -> list[dict]:
    """Fetch ClassX external quiz JSON URL (tries with API headers then clean browser headers)."""
    ext = _get_extractor_mod()
    dec_url = ext._try_decrypt_url(str(raw_url or "").strip())
    if not dec_url:
        return []
    for hdr in (headers, {"User-Agent": "Mozilla/5.0"}):
        res = await ext.fetch(session, dec_url, hdr)
        qlist = _extract_questions_list_from_payload(res)
        if qlist:
            _capture_quiz_metadata(res, quiz_meta_out, question_count=len(qlist))
            return qlist
    return []


def _is_video_payload(obj: dict) -> bool:
    """Return True if an AppX payload describes a video lecture (whose time/duration is video seconds)."""
    if not isinstance(obj, dict):
        return False
    mtype = str(obj.get("material_type") or obj.get("contentType") or obj.get("type") or "").upper()
    if mtype == "VIDEO" or obj.get("ytFlag") == 1:
        return True
    if mtype in QUIZ_MATERIAL_TYPES:
        return False
    video_markers = (
        "video_player_url", "hls_stream_type", "encrypted_links",
        "download_url_higher_version", "recording_hls", "yt_url",
    )
    if any(obj.get(k) not in (None, "", "0", 0, False, []) for k in video_markers):
        return True
    flink = str(obj.get("file_link") or obj.get("download_link") or "").lower()
    if any(ext in flink for ext in (".m3u8", ".mp4", ".mpd", ".mkv")):
        return True
    return False


def _parse_duration_minutes(raw_val, unit_hint: str = "", question_count: int = 0) -> int | None:
    """Parse ClassX quiz/test duration into clean minutes (never Unix timestamps or video seconds)."""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    sval = str(raw_val).strip()
    if not sval or sval.lower() in ("0", "none", "null", "false", "undefined", "na", "n/a", "-1"):
        return None

    # HH:MM:SS or MM:SS
    m_hms = re.match(r"^(\d{1,3}):(\d{1,2})(?::(\d{1,2}))?$", sval)
    if m_hms:
        p1, p2, p3 = int(m_hms.group(1)), int(m_hms.group(2)), m_hms.group(3)
        if p3 is not None:
            total_sec = p1 * 3600 + p2 * 60 + int(p3)
        else:
            total_sec = p1 * 60 + p2
        return max(1, round(total_sec / 60)) if total_sec > 0 else None

    # Text with units: "1 hr 30 min", "45 mins", "900 sec"
    lower = sval.lower()
    if any(u in lower for u in ("hr", "hour", "min", "sec", "h", "m", "s")) and not re.fullmatch(r"[\d.]+", lower):
        hrs = 0.0
        mins = 0.0
        secs = 0.0
        for num_s, unit_s in re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+)", lower):
            val = float(num_s)
            if unit_s.startswith(("hr", "hour", "h")):
                hrs += val
            elif unit_s.startswith("sec") or unit_s == "s":
                secs += val
            elif unit_s.startswith("min") or unit_s == "m":
                mins += val
        tot_m = hrs * 60.0 + mins + (secs / 60.0)
        if 0 < tot_m <= 720:
            return max(1, int(round(tot_m)))
        return None

    # Pure number (int / float string)
    try:
        num = float(sval)
    except ValueError:
        return None

    if num <= 0 or num > 43200:
        # <= 0 is unset; > 43200 (12h in sec) is a timestamp or ID, never a quiz duration
        return None

    if unit_hint == "seconds":
        return max(1, int(round(num / 60.0)))
    if unit_hint == "minutes":
        if num > 600:
            return None
        return max(1, int(round(num)))

    # Generic keys ("time", "duration", "total_time"):
    # ClassX quizzes/tests use minutes (5..240), while >= 300 with few questions or > 300 is seconds (e.g. 600, 1800, 3600).
    if num > 300 or (num >= 300 and question_count and question_count <= 40):
        mins_conv = int(round(num / 60.0))
        return mins_conv if 1 <= mins_conv <= 360 else None

    return max(1, int(round(num)))


def _extract_quiz_duration_minutes(
    obj, is_video_obj: bool | None = None, question_count: int = 0
) -> int | None:
    """Safely extract quiz duration in minutes from an AppX quiz/test dict without picking up video length."""
    if not isinstance(obj, dict):
        return None
    if is_video_obj is None:
        is_video_obj = _is_video_payload(obj)

    # Quiz-specific duration keys are safe even on video-linked objects
    quiz_sec_keys = ("quiz_time_in_sec", "test_time_in_sec", "duration_seconds", "time_in_seconds", "time_in_sec", "total_seconds")
    quiz_min_keys = ("duration_minutes", "time_in_minutes", "time_in_min", "quiz_duration", "test_duration", "quiz_time", "test_time", "exam_duration")
    generic_keys = ("total_time", "duration", "time")

    for k in quiz_sec_keys:
        parsed = _parse_duration_minutes(obj.get(k), unit_hint="seconds", question_count=question_count)
        if parsed is not None:
            return parsed

    for k in quiz_min_keys:
        parsed = _parse_duration_minutes(obj.get(k), unit_hint="minutes" if "minute" in k or "min" in k else "", question_count=question_count)
        if parsed is not None:
            return parsed

    if not is_video_obj:
        for k in generic_keys:
            parsed = _parse_duration_minutes(obj.get(k), unit_hint="", question_count=question_count)
            if parsed is not None:
                return parsed

    return None


def _capture_quiz_metadata(payload, quiz_meta_out: dict | None, question_count: int = 0) -> None:
    """Record quiz duration & default marks from a quiz/test endpoint payload into quiz_meta_out."""
    if quiz_meta_out is None or not isinstance(payload, dict):
        return
    objs = []
    raw_data = payload.get("data")
    if isinstance(raw_data, dict):
        objs.append(raw_data)
    elif isinstance(raw_data, list):
        objs.extend([x for x in raw_data if isinstance(x, dict) and not _looks_like_question_dict(x)])
    objs.append(payload)

    for obj in objs:
        if "duration_minutes" not in quiz_meta_out:
            dm = _extract_quiz_duration_minutes(obj, question_count=question_count)
            if dm is not None:
                quiz_meta_out["duration_minutes"] = dm
        for mk in ("positive_marks", "correct_score", "marks_per_question"):
            if "positive_marks" not in quiz_meta_out and obj.get(mk) not in (None, "", "0"):
                quiz_meta_out["positive_marks"] = str(obj.get(mk)).strip()
        for nk in ("negative_marks", "negative_score"):
            if "negative_marks" not in quiz_meta_out and obj.get(nk) not in (None, ""):
                quiz_meta_out["negative_marks"] = str(obj.get(nk)).strip()
    if "duration_minutes" not in quiz_meta_out and isinstance(raw_data, list) and raw_data and isinstance(raw_data[0], dict):
        q0 = raw_data[0]
        for qk in ("quiz_time", "test_time", "exam_duration", "total_time", "duration_minutes", "time_in_minutes"):
            dm = _parse_duration_minutes(q0.get(qk), unit_hint="minutes" if "minute" in qk else "", question_count=question_count)
            if dm is not None:
                quiz_meta_out["duration_minutes"] = dm
                break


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
        return resp_cid == str(batch_id).strip()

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
    quiz_meta_out: dict | None = None,
) -> list[dict]:
    """Fetch quiz questions & answers from inline fields, quiz endpoints, or course-scoped test endpoints."""
    ext = _get_extractor_mod()
    expected_title = ""
    if isinstance(item_data, dict):
        expected_title = str(
            item_data.get("Title") or item_data.get("title") or item_data.get("test_title") or item_data.get("name") or ""
        ).strip()
        inline_q = _extract_questions_list_from_payload(item_data)
        if inline_q:
            _capture_quiz_metadata(item_data, quiz_meta_out, question_count=len(inline_q))
            return inline_q

        for qurl_key in QUIZ_JSON_URL_KEYS:
            raw_qu = item_data.get(qurl_key)
            if isinstance(raw_qu, str) and raw_qu.strip():
                qlist = await _fetch_questions_from_json_url(session, raw_qu, headers, quiz_meta_out=quiz_meta_out)
                if qlist:
                    _capture_quiz_metadata(item_data, quiz_meta_out, question_count=len(qlist))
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
        (f"{api_base}/get/quizquestion?start=-1&quiz_id={quiz_id}", False),
        (f"{api_base}/get/quizquestion?start=0&quizid={quiz_id}", False),
        (f"{api_base}/get/quiztitlebyid?quiz_title_id={quiz_id}" + (f"&userid={uid}" if uid else ""), False),
        (f"{api_base}/get/quiz_title_by_id?id={quiz_id}", False),
        (f"{api_base}/get/quiz_title_by_id?quiz_id={quiz_id}", False),
        (f"{api_base}/get/quiz_title_by_id?quiz_title_id={quiz_id}", False),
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
        (f"{api_base}/get/livecoursequizbyid?courseid={batch_id}&quizid={quiz_id}", False),
        (f"{api_base}/get/livequizbyid?course_id={batch_id}&quiz_id={quiz_id}", False),
        (f"{api_base}/get/test_question_list?quiz_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/get_test_questions?quiz_id={quiz_id}&course_id={batch_id}", False),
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
        (f"{api_base}/get/testquestion?start=-1&testid={quiz_id}" + (f"&userid={uid}" if uid else ""), False),
        (f"{api_base}/get/testquestion?start=-1&testid={quiz_id}", False),
        (f"{api_base}/get/testquestion?testid={quiz_id}", False),
        (f"{api_base}/get/test_question?start=-1&testid={quiz_id}", False),
        (f"{api_base}/get/test_question?test_id={quiz_id}", False),
        (f"{api_base}/get/testquestionv2?testid={quiz_id}&courseid={batch_id}", False),
        (f"{api_base}/get/test_questionv2?test_id={quiz_id}&course_id={batch_id}", False),
        (f"{api_base}/get/testquestionv2?test_id={quiz_id}", False),
        (f"{api_base}/get/get_test_by_id?id={quiz_id}" + (f"&userid={uid}" if uid else ""), False),
        (f"{api_base}/get/get_test_questions_by_id?test_id={quiz_id}", False),
        (f"{api_base}/get/test_question_list?test_id={quiz_id}", False),
        (f"{api_base}/get/get_test_questions?test_id={quiz_id}", False),
        (f"{api_base}/get/test_questions?test_id={quiz_id}", False),
        (f"{api_base}/get/get_test_title_by_id?id={quiz_id}", quiz_kind == "quiz"),
    ]
    if ts_id_ctx:
        test_endpoints.insert(0, (f"{api_base}/get/test_title_by_id?id={quiz_id}&testseriesid={ts_id_ctx}" + (f"&userid={uid}" if uid else ""), False))
        test_endpoints.insert(1, (f"{api_base}/get/test_titlev2?testseriesid={ts_id_ctx}&id={quiz_id}" + (f"&userid={uid}" if uid else ""), False))
        test_endpoints.insert(2, (f"{api_base}/get/testquestionv2?testseriesid={ts_id_ctx}&testid={quiz_id}", False))

    def _ep_sig(u: str) -> tuple[str, tuple[str, ...]]:
        return _endpoint_sig(u)

    _load_quiz_caches()
    ordered_endpoints = (quiz_endpoints + test_endpoints) if quiz_kind == "quiz" else (test_endpoints + quiz_endpoints)
    base_key = api_base.rstrip("/")
    dead_paths = _DEAD_QUIZ_PATHS.setdefault(base_key, set())
    ep_cache_key = (base_key, quiz_kind)
    cached_ep_sig = _QUIZ_ENDPOINT_CACHE.get(ep_cache_key)
    if cached_ep_sig:
        ordered_endpoints = sorted(
            ordered_endpoints,
            key=lambda pair: 0 if _ep_sig(pair[0]) == cached_ep_sig else (1 if _ep_sig(pair[0])[0] == cached_ep_sig[0] else 2),
        )
    diag_samples: list[str] = []
    probes_done = 0

    for ep, strict_ctx in ordered_endpoints:
        ep_sig = _ep_sig(ep)
        if ep_sig[0] in dead_paths:
            continue
        if _quiz_is_empty_skipped(base_key, ep):
            continue
        if probes_done >= _MAX_QUIZ_PROBES_PER_FETCH:
            LOGGER.warning(
                f"[Quiz Probe Budget] id={quiz_id} kind={quiz_kind} stopped after {probes_done} probes (title={expected_title!r})"
            )
            break
        probes_done += 1
        res = await _probe_fetch(ext, session, ep, headers)
        if _last_fetch_was_404(ext):
            dead_paths.add(ep_sig[0])
            _save_quiz_caches()
            continue
        if not res and headers_noauth and _last_fetch_was_auth_err(ext):
            res = await _probe_fetch(ext, session, ep, headers_noauth)
        if strict_ctx and not _quiz_response_matches_context(
            res, batch_id, expected_title=expected_title, strict_title_check=True
        ):
            LOGGER.warning(f"[Quiz Context Mismatch Skipped] id={quiz_id} ep={ep} expected={expected_title!r}")
            continue

        qlist = _extract_questions_list_from_payload(res)
        if qlist:
            _quiz_note_endpoint_ok(base_key, ep)
            if cached_ep_sig != ep_sig:
                _QUIZ_ENDPOINT_CACHE[ep_cache_key] = ep_sig
                _save_quiz_caches()
            _capture_quiz_metadata(res, quiz_meta_out, question_count=len(qlist))
            return qlist

        if isinstance(res, dict) and res:
            raw_data = res.get("data")
            if len(diag_samples) < 3:
                if isinstance(raw_data, dict):
                    d_keys = list(raw_data.keys())[:8]
                    q_extra = ""
                    if "questions" in raw_data:
                        qv = raw_data.get("questions")
                        q_extra = f"|q={type(qv).__name__}:{repr(qv)[:90]}"
                    diag_samples.append(f"{ep.split('?')[0].rsplit('/', 1)[-1]}:{d_keys}{q_extra}")
                else:
                    diag_samples.append(f"{ep.split('?')[0].rsplit('/', 1)[-1]}:{type(raw_data).__name__}")
            candidate_objs = []
            if isinstance(raw_data, dict):
                candidate_objs.append(raw_data)
            elif isinstance(raw_data, list):
                candidate_objs.extend([x for x in raw_data if isinstance(x, dict)])
            candidate_objs.append(res)

            primary_qurl_keys = QUIZ_JSON_URL_KEYS + ("questions", "question_data", "test_solutions_link")
            for data_obj in candidate_objs:
                candidate_urls: list[str] = []
                for qurl_key in primary_qurl_keys:
                    raw_qu = data_obj.get(qurl_key)
                    if isinstance(raw_qu, str) and raw_qu.strip():
                        if qurl_key == "test_solutions_link" and ".json" not in raw_qu.lower():
                            continue
                        candidate_urls.append(raw_qu.strip())
                # Fallback: scan any remaining string field pointing to a ClassX *question*.json CDN file
                for k_name, raw_val in data_obj.items():
                    if k_name in primary_qurl_keys or not isinstance(raw_val, str):
                        continue
                    v_str = raw_val.strip()
                    if not v_str or k_name.lower() in ("thumbnail", "image", "banner", "logo", "pdf_url"):
                        continue
                    if not (v_str.startswith(("http://", "https://")) or (":" in v_str and len(v_str) >= 16)):
                        continue
                    dec_v = ext._try_decrypt_url(v_str)
                    low_v = dec_v.lower()
                    if dec_v.startswith(("http://", "https://")) and (
                        "test_title_question" in low_v or (".json" in low_v and "question" in low_v)
                    ):
                        if dec_v not in candidate_urls:
                            candidate_urls.append(dec_v)
                for raw_qu in candidate_urls:
                    qlist = await _fetch_questions_from_json_url(
                        session, raw_qu, headers, quiz_meta_out=quiz_meta_out
                    )
                    if qlist:
                        _quiz_note_endpoint_ok(base_key, ep)
                        if cached_ep_sig != ep_sig:
                            _QUIZ_ENDPOINT_CACHE[ep_cache_key] = ep_sig
                            _save_quiz_caches()
                        _capture_quiz_metadata(res, quiz_meta_out, question_count=len(qlist))
                        return qlist

        if _last_fetch_was_ok(ext) and _is_empty_api_payload(res):
            _quiz_note_endpoint_empty(base_key, ep)

    if probes_done:
        _save_quiz_caches()
    if diag_samples:
        LOGGER.warning(
            f"[Quiz Questions Empty] id={quiz_id} kind={quiz_kind} title={expected_title!r} samples={diag_samples}"
        )
    return []


def _extract_list_from_api_payload(payload) -> list[dict]:
    """Extract a list of dicts from varied AppX/ClassX list/dict payloads."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for k in ("data", "test_titles", "quiz_titles", "tests", "test_list", "test_series", "testseries", "quizzes", "quiz_list", "subjects", "items", "list"):
            val = payload.get(k)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                nested = _extract_list_from_api_payload(val)
                if nested:
                    return nested
    return []


def _extract_series_entries_from_obj(obj, ext) -> dict[str, dict]:
    """Extract linked test_series_id -> {title, thumb} from a course or test-series dict."""
    found: dict[str, dict] = {}
    if not isinstance(obj, dict):
        return found
    for k in ("test_series_id", "testseries_id", "testSeriesId", "linked_test_series_id", "linked_testseries_id"):
        raw = obj.get(k)
        if isinstance(raw, (int, str)):
            for part in str(raw).split(","):
                v = _is_valid_quiz_ref_val(part)
                if v and v not in found:
                    found[v] = {"title": "", "thumb": ""}
        elif isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict):
                    v = _is_valid_quiz_ref_val(entry.get("id") or entry.get("test_series_id") or entry.get("testseries_id"))
                    if v and v not in found:
                        found[v] = {
                            "title": " ".join(str(entry.get("title") or entry.get("Title") or entry.get("name") or "").split()),
                            "thumb": ext.extract_topic_thumbnail(entry) or "",
                        }
                else:
                    v = _is_valid_quiz_ref_val(entry)
                    if v and v not in found:
                        found[v] = {"title": "", "thumb": ""}
    for list_k in ("test_series", "testseries", "testSeries", "test_series_details"):
        ts_list = obj.get(list_k)
        if isinstance(ts_list, list):
            for entry in ts_list:
                if isinstance(entry, dict):
                    v = _is_valid_quiz_ref_val(entry.get("id") or entry.get("test_series_id") or entry.get("testseries_id"))
                    if v and v not in found:
                        found[v] = {
                            "title": " ".join(str(entry.get("title") or entry.get("Title") or entry.get("name") or "").split()),
                            "thumb": ext.extract_topic_thumbnail(entry) or "",
                        }
    return found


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


async def _fetch_first_valid_list(
    session, endpoints: list[str], headers: dict, cache_key: str | None = None
) -> list[dict]:
    """Try endpoint variants (cached working variant first) and return first non-empty list."""
    ext = _get_extractor_mod()
    _load_quiz_caches()
    base_key = _endpoint_base(endpoints[0]).rstrip("/") if endpoints else ""
    dead_paths = _DEAD_QUIZ_PATHS.setdefault(base_key, set()) if base_key else set()
    candidates = list(endpoints)
    lkey = None
    if cache_key and base_key:
        lkey = (base_key, str(cache_key))
        cached_sig = _QUIZ_LIST_ENDPOINT_CACHE.get(lkey)
        if cached_sig:
            candidates.sort(
                key=lambda ep: (
                    0
                    if _endpoint_sig(ep) == cached_sig
                    else (1 if _endpoint_sig(ep)[0] == cached_sig[0] else 2)
                )
            )
    probes = 0
    for ep in candidates:
        sig = _endpoint_sig(ep)
        if sig[0] in dead_paths:
            continue
        if _quiz_is_empty_skipped(base_key, ep):
            continue
        if probes >= 8:
            break
        probes += 1
        res = await _probe_fetch(ext, session, ep, headers)
        if _last_fetch_was_404(ext):
            dead_paths.add(sig[0])
            _save_quiz_caches()
            continue
        rows = _extract_list_from_api_payload(res)
        if rows:
            _quiz_note_endpoint_ok(base_key, ep)
            if lkey and _QUIZ_LIST_ENDPOINT_CACHE.get(lkey) != sig:
                _QUIZ_LIST_ENDPOINT_CACHE[lkey] = sig
                _save_quiz_caches()
            return rows
        if _last_fetch_was_ok(ext) and _is_empty_api_payload(res):
            _quiz_note_endpoint_empty(base_key, ep)
    if probes:
        _save_quiz_caches()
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
    series_id: str = "",
    series_title: str = "",
    series_thumb: str = "",
    subject_groups=None,
) -> int:
    """Resolve and queue a test/quiz (HTML + any attached PDF) from the batch's Tests/Quizzes tab."""
    if not isinstance(t, dict):
        return 0
    ext = _get_extractor_mod()

    if not from_linked_series:
        t_cid = str(t.get("course_id") or t.get("courseid") or t.get("batch_id") or "").strip()
        if t_cid and t_cid not in ("0", "-1", "none", "null") and str(batch_id) and t_cid != str(batch_id).strip():
            return 0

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
    t_topic = " ".join(str(t.get("topic_name") or t.get("chapter_name") or "").split())

    if selected_norm:
        allow_all_tests = bool(selected_norm & {"tests & quizzes", "tests", "test", "quizzes", "quiz"})
        clean_st = " ".join(str(series_title or "").split()).casefold()
        series_selected = bool(from_linked_series and clean_st and clean_st in selected_norm)
        sg_routed = False
        if subject_groups and hasattr(ext, "db_instance"):
            sg_routed = (
                ext.db_instance.resolve_subject_group(
                    subject_groups,
                    t_subj or clean_st or "Tests & Quizzes",
                    None,
                    fallback_names=(clean_st, t_topic),
                )
                is not None
            )
        if not allow_all_tests and not series_selected and not sg_routed:
            subj_match = bool(t_subj and t_subj.casefold() in selected_norm)
            topic_match = bool(t_topic and t_topic.casefold() in selected_norm)
            title_match = bool(not t_subj and title and any(s in title.casefold() for s in selected_norm))
            if not (subj_match or topic_match or title_match):
                return 0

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

    clean_series_title = " ".join(str(series_title or "").split())
    chap_label = clean_series_title or t_topic or t_subj or "Tests & Quizzes"
    subj_label = t_subj or clean_series_title or "Tests & Quizzes"
    display_topic = (
        f"{clean_series_title} ▸ {t_topic}"
        if (clean_series_title and t_topic and t_topic.lower() != clean_series_title.lower())
        else chap_label
    )
    item_thumb = ext.extract_topic_thumbnail(t) or series_thumb or ""
    timestamp = t.get("strtotime") or t.get("date_and_time") or ""
    emitted = 0

    query_item = dict(t)
    if series_id and not query_item.get("test_series_id"):
        query_item["test_series_id"] = series_id

    seen_qids = stats.setdefault("_seen_quiz_ids", set())
    if qid and f"{qkind}:{qid}" not in seen_qids:
        quiz_meta: dict = {}
        questions = await fetch_quiz_questions(
            session, api_base, batch_id, qid, headers, item_data=query_item, quiz_kind=qkind, quiz_meta_out=quiz_meta
        )
        if not questions:
            LOGGER.warning(f"[Course Quiz Skipped] No questions found for id={qid} kind={qkind} title={title!r}")
        else:
            seen_qids.add(f"{qkind}:{qid}")
            if not title:
                title = f"{'Quiz' if qkind == 'quiz' else 'Test'} {qid}"
            if qkind == "quiz":
                item_label = f"{title} - Quiz" if "quiz" not in title.lower() else title
            else:
                item_label = title if ("test" in title.lower() or "quiz" in title.lower()) else f"{title} - Test"
            dur_mins = quiz_meta.get("duration_minutes") or _extract_quiz_duration_minutes(
                t, is_video_obj=False, question_count=len(questions)
            )
            html_content = build_quiz_html_content(
                item_label, subj_label, display_topic, questions, duration_minutes=dur_mins, quiz_id=qid
            )
            v_kind_path = "quiz" if qkind == "quiz" else "test"
            virtual_quiz_url = f"{api_base.rstrip('/')}/{v_kind_path}/{batch_id}/{qid}"
            stats["scanned"] += 1
            emitted += 1
            await queue.put({
                "url": virtual_quiz_url,
                "name": item_label,
                "type": "quiz_html",
                "html_content": html_content,
                "quiz_id": qid,
                "question_count": len(questions),
                "topicThumbnail": item_thumb,
                "chapterName": chap_label,
                "topicName": display_topic,
                "subjectName": subj_label,
                "timestamp": timestamp,
                "api_base": api_base,
                "batch_id": batch_id,
                "token": token,
                "userid": userid,
            })

    # Also extract any attached test/question/solution PDFs on the test entry
    seen_test_pdfs = stats.setdefault("_seen_test_pdf_urls", set())
    test_pdf_keys = tuple(ext.PDF_FIELD_KEYS) + ("solution_pdf", "question_pdf", "test_pdf", "paper_pdf")
    for pdf_field in test_pdf_keys:
        raw_pdf = t.get(pdf_field, "")
        if not raw_pdf or not isinstance(raw_pdf, str):
            continue
        pdf_url = ext._try_decrypt_url(raw_pdf.strip())
        if not pdf_url or not pdf_url.startswith("http") or pdf_url in seen_test_pdfs:
            continue
        lower_u = pdf_url.lower().split("?")[0]
        if lower_u.endswith((".m3u8", ".mp4", ".mpd", ".mkv")):
            continue
        seen_test_pdfs.add(pdf_url)
        pdf_label = ext._resolve_exact_pdf_name(
            t, pdf_field, pdf_url, title or f"Test {qid or 'Notes'}", 1, total_pdfs=1, is_pdf_only=True
        )
        stats["scanned"] += 1
        emitted += 1
        await queue.put({
            "url": pdf_url,
            "name": pdf_label,
            "type": "pdf",
            "is_pdf": True,
            "topicThumbnail": item_thumb,
            "chapterName": chap_label,
            "topicName": display_topic,
            "subjectName": subj_label,
            "timestamp": timestamp,
            "api_base": api_base,
            "batch_id": batch_id,
            "token": token,
            "userid": userid,
        })

    return emitted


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
    subject_groups=None,
):
    """Scan course-level Tests tab (Test Series + live tests + quizzes) and emit HTML quizzes & PDFs."""
    if stop_check and stop_check():
        return
    ext = _get_extractor_mod()
    _load_quiz_caches()
    selected_norm = {str(x).strip().casefold() for x in (selected_subjects or []) if str(x).strip()}
    uid_q = str(userid or (headers or {}).get("User-ID") or (headers or {}).get("User-Id") or "").strip()

    # 1. Discover any linked test_series_id(s) from course metadata
    discovered_series: dict[str, dict] = {}
    for course_ep in (
        f"{api_base}/get/course_by_id?id={batch_id}",
        f"{api_base}/get/coursedetails?id={batch_id}",
    ):
        if stop_check and stop_check():
            return
        cres = await ext.fetch(session, course_ep, headers)
        if isinstance(cres, dict):
            c_obj = cres.get("data")
            if isinstance(c_obj, list) and c_obj:
                c_obj = c_obj[0]
            if isinstance(c_obj, dict):
                for ts_id, meta in _extract_series_entries_from_obj(c_obj, ext).items():
                    discovered_series.setdefault(ts_id, meta)
                break

    # 2. Scan course Test Series list endpoints (shown under the batch's "Tests" tab)
    # Tuples: (require_explicit_course_id_match, endpoint_list)
    series_endpoint_groups = [
        (
            False,
            [
                f"{api_base}/get/test_seriesbycourseid?courseid={batch_id}&userid={uid_q}&folder_wise_course=1&start=-1",
                f"{api_base}/get/test_seriesbycourseid?courseid={batch_id}&userid={uid_q}&folder_wise_course=0&start=-1",
                f"{api_base}/get/testseriesbycourse?courseid={batch_id}&userid={uid_q}&start=-1",
                f"{api_base}/get/testseriesbycourse?courseid={batch_id}&userid={uid_q}",
                f"{api_base}/get/testseriesbycourse?course_id={batch_id}&userid={uid_q}&start=-1",
                f"{api_base}/get/test_series_by_course?courseid={batch_id}&userid={uid_q}&start=-1",
                f"{api_base}/get/test_series_by_course?course_id={batch_id}&userid={uid_q}&start=-1",
            ],
        ),
        (
            False,
            [
                f"{api_base}/get/alltestseriesfrmcourse?courseid={batch_id}&start=-1",
                f"{api_base}/get/course_test_series?course_id={batch_id}&start=-1",
                f"{api_base}/get/course_test_series?courseid={batch_id}&start=-1",
                f"{api_base}/get/get_test_series_by_course?course_id={batch_id}&start=-1",
                f"{api_base}/get/get_test_series_by_course?courseid={batch_id}&start=-1",
            ],
        ),
        (
            True,
            [
                f"{api_base}/get/test_series?course_id={batch_id}&start=-1",
                f"{api_base}/get/get_all_test_series?course_id={batch_id}&start=-1",
            ],
        ),
    ]
    for require_cid_match, s_eps in series_endpoint_groups:
        if stop_check and stop_check():
            return
        s_rows = await _fetch_first_valid_list(
            session, s_eps, headers, cache_key="course_series_list"
        )
        for entry in ext._sort_bottom_to_top(s_rows):
            if stop_check and stop_check():
                stats["stopped"] = True
                return
            e_cid = str(entry.get("course_id") or entry.get("courseid") or entry.get("batch_id") or "").strip()
            if require_cid_match:
                if not e_cid or (str(batch_id) and e_cid != str(batch_id).strip()):
                    continue
            elif e_cid and e_cid not in ("0", "-1", "none", "null") and str(batch_id) and e_cid != str(batch_id).strip():
                continue
            if _looks_like_direct_test_item(entry):
                await _emit_course_test_entry(
                    session, api_base, batch_id, headers, token, userid, queue, stats,
                    entry, default_kind="test", selected_norm=selected_norm, subject_groups=subject_groups,
                )
            else:
                ts_id = _is_valid_quiz_ref_val(
                    entry.get("test_series_id") or entry.get("testseries_id") or entry.get("id") or entry.get("_id")
                )
                ts_title = " ".join(str(entry.get("title") or entry.get("Title") or entry.get("name") or "").split())
                ts_thumb = ext.extract_topic_thumbnail(entry) or ""
                if ts_id:
                    existing_meta = discovered_series.get(ts_id)
                    if not existing_meta:
                        discovered_series[ts_id] = {"title": ts_title, "thumb": ts_thumb}
                    else:
                        if ts_title and not existing_meta.get("title"):
                            existing_meta["title"] = ts_title
                        if ts_thumb and not existing_meta.get("thumb"):
                            existing_meta["thumb"] = ts_thumb

    # Resolve missing series titles/thumbnails via /Test_Series/test_series_by_id
    for ts_id, ts_meta in list(discovered_series.items()):
        if not ts_meta.get("title"):
            ts_info = await _probe_fetch(
                ext,
                session,
                f"{api_base}/Test_Series/test_series_by_id?id={ts_id}&client_api_url={api_base}/",
                headers,
            )
            ts_obj = ts_info.get("data") if isinstance(ts_info, dict) else None
            if isinstance(ts_obj, list) and ts_obj:
                ts_obj = ts_obj[0]
            if isinstance(ts_obj, dict):
                resolved_t = " ".join(
                    str(ts_obj.get("title") or ts_obj.get("Title") or ts_obj.get("name") or "").split()
                )
                if resolved_t:
                    ts_meta["title"] = resolved_t
                if not ts_meta.get("thumb"):
                    ts_meta["thumb"] = ext.extract_topic_thumbnail(ts_obj) or ""

    if discovered_series:
        LOGGER.info(
            f"[Course Test Series Found] Batch={batch_id} | Count={len(discovered_series)} | Titles={[m.get('title') or k for k, m in discovered_series.items()]}"
        )

    # 3. Fetch tests inside each discovered Test Series (only for selected topics/series when filtered)
    allow_all_tests = bool(selected_norm & {"tests & quizzes", "tests", "test", "quizzes", "quiz"})
    for ts_id, ts_meta in list(discovered_series.items()):
        if stop_check and stop_check():
            stats["stopped"] = True
            return
        ts_title = ts_meta.get("title", "")
        ts_thumb = ts_meta.get("thumb", "")
        if selected_norm and not allow_all_tests:
            ts_cf = ts_title.casefold()
            id_match = str(ts_id).casefold() in selected_norm
            title_match = bool(ts_cf and (ts_cf in selected_norm or any(s in ts_cf for s in selected_norm)))
            sg_ts_match = bool(
                subject_groups
                and hasattr(ext, "db_instance")
                and ext.db_instance.resolve_subject_group(subject_groups, ts_title, None, fallback_names=("Tests & Quizzes",)) is not None
            )
            if ts_cf and not title_match and not id_match and not sg_ts_match:
                LOGGER.info(f"[Course Test Series Skipped] Unselected series '{ts_title}' (id={ts_id})")
                continue
        ts_test_rows = await _fetch_first_valid_list(
            session,
            [
                f"{api_base}/get/test_titlev2?testseriesid={ts_id}&subject_id=-1&chapter_id=-1&concept_id=-1&userid={uid_q}&search=&start=-1",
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
            cache_key="series_test_titles",
        )
        if not ts_test_rows:
            struct_res = await _probe_fetch(
                ext, session, f"{api_base}/Test_Series/get_test_series_structure?testseries_id={ts_id}", headers
            )
            ts_subjects = []
            if isinstance(struct_res, dict) and isinstance(struct_res.get("data"), dict):
                s_list = struct_res["data"].get("subjects")
                if isinstance(s_list, list):
                    ts_subjects = [x for x in s_list if isinstance(x, dict)]
            if not ts_subjects:
                ts_subjects = await _fetch_first_valid_list(
                    session,
                    [
                        f"{api_base}/get/allsubjectfrmtestseries?testseriesid={ts_id}&start=-1",
                        f"{api_base}/get/allsubjectfrmtestseries?testseriesid={ts_id}",
                        f"{api_base}/get/test_subjects?testseriesid={ts_id}",
                        f"{api_base}/get/test_subjects?test_series_id={ts_id}",
                    ],
                    headers,
                    cache_key="series_subjects",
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
                        f"{api_base}/get/test_titlev2?testseriesid={ts_id}&subject_id={sub_id}&chapter_id=-1&concept_id=-1&userid={uid_q}&search=&start=-1",
                        f"{api_base}/get/test_titlev2?testseriesid={ts_id}&subject_id={sub_id}&userid={uid_q}&start=-1",
                        f"{api_base}/get/test_title?testseriesid={ts_id}&subject_id={sub_id}&start=-1",
                    ],
                    headers,
                    cache_key="series_subject_tests",
                )
                ts_test_rows.extend(sub_tests)

        for t in ext._sort_bottom_to_top(ts_test_rows):
            if stop_check and stop_check():
                stats["stopped"] = True
                return
            await _emit_course_test_entry(
                session, api_base, batch_id, headers, token, userid, queue, stats,
                t, default_kind="test", selected_norm=selected_norm,
                from_linked_series=True, series_id=ts_id, series_title=ts_title, series_thumb=ts_thumb,
                subject_groups=subject_groups,
            )

    # 4. Scan direct course-level quiz & test endpoints
    endpoint_groups = [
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
                f"{api_base}/get/livecoursetest?courseid={batch_id}&start=-1",
                f"{api_base}/get/test_title_list?course_id={batch_id}&start=-1",
                f"{api_base}/get/get_all_test_by_course?course_id={batch_id}&start=-1",
            ],
        ),
    ]
    base_key = api_base.rstrip("/")
    dead_paths = _DEAD_QUIZ_PATHS.setdefault(base_key, set())
    for default_kind, group_eps in endpoint_groups:
        if stop_check and stop_check():
            return
        dkey = (base_key, f"direct_{default_kind}_{_endpoint_sig(group_eps[0])[0]}")
        cached_sig = _QUIZ_LIST_ENDPOINT_CACHE.get(dkey)
        candidates = list(group_eps)
        if cached_sig:
            candidates.sort(
                key=lambda ep: (
                    0
                    if _endpoint_sig(ep) == cached_sig
                    else (1 if _endpoint_sig(ep)[0] == cached_sig[0] else 2)
                )
            )
        for ep in candidates:
            if stop_check and stop_check():
                return
            sig = _endpoint_sig(ep)
            if sig[0] in dead_paths:
                continue
            if _quiz_is_empty_skipped(base_key, ep):
                continue
            res = await _probe_fetch(ext, session, ep, headers)
            if _last_fetch_was_404(ext):
                dead_paths.add(sig[0])
                _save_quiz_caches()
                continue
            data = _extract_list_from_api_payload(res)
            if not data:
                if _last_fetch_was_ok(ext) and _is_empty_api_payload(res):
                    _quiz_note_endpoint_empty(base_key, ep)
                continue
            _quiz_note_endpoint_ok(base_key, ep)
            strict_ep_scope = "test_title_list" in ep
            queued_from_ep = 0
            for t in ext._sort_bottom_to_top(data):
                if stop_check and stop_check():
                    stats["stopped"] = True
                    return
                if not isinstance(t, dict):
                    continue
                t_cid = str(t.get("course_id") or t.get("courseid") or t.get("batch_id") or "").strip()
                t_ts = _is_valid_quiz_ref_val(t.get("test_series_id") or t.get("testseries_id"))
                if strict_ep_scope and not (t_cid and t_cid == str(batch_id).strip()):
                    if not (t_ts and t_ts in discovered_series):
                        continue
                elif t_ts and discovered_series and t_ts not in discovered_series and not (t_cid and t_cid == str(batch_id).strip()):
                    continue
                queued_from_ep += await _emit_course_test_entry(
                    session, api_base, batch_id, headers, token, userid, queue, stats,
                    t, default_kind=default_kind, selected_norm=selected_norm, subject_groups=subject_groups,
                )
            if queued_from_ep > 0:
                if _QUIZ_LIST_ENDPOINT_CACHE.get(dkey) != sig:
                    _QUIZ_LIST_ENDPOINT_CACHE[dkey] = sig
                    _save_quiz_caches()
                break
