"""
modules/quiz_fetcher.py - Quiz & Test Question Fetcher & Course-Level Quiz Scanner
Handles quiz/test ID extraction across AppX/ClassX item schemas, JSON payload parsing,
multi-endpoint question retrieval, and course-level quiz/test scanning.
"""
import asyncio
import json
import re
import sys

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


def _get_extractor_mod():
    mod = sys.modules.get("modules.appx_master")
    if mod is None:
        import modules.appx_master as mod
    return mod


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


def _extract_questions_list_from_payload(payload) -> list[dict]:
    """Extract question dicts from top-level arrays, JSON strings, nested dicts, or section lists."""
    if isinstance(payload, str):
        raw_s = payload.strip().lstrip("\ufeff")
        if raw_s.startswith(("[", "{")):
            try:
                payload = json.loads(raw_s)
            except Exception:
                return []
        else:
            return []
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
                raw_v = val.strip().lstrip("\ufeff")
                if raw_v.startswith(("[", "{")):
                    try:
                        val = json.loads(raw_v)
                    except Exception:
                        val = None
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
    return []


async def _fetch_questions_from_json_url(session, raw_url: str, headers: dict) -> list[dict]:
    """Fetch ClassX external quiz JSON URL (tries with API headers then clean browser headers)."""
    ext = _get_extractor_mod()
    dec_url = ext._try_decrypt_url(str(raw_url or "").strip())
    if not dec_url:
        return []
    for hdr in (headers, {"User-Agent": "Mozilla/5.0"}):
        res = await ext.fetch(session, dec_url, hdr)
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
        (f"{api_base}/get/test_question_list?test_id={quiz_id}", False),
        (f"{api_base}/get/get_test_questions?test_id={quiz_id}", False),
        (f"{api_base}/get/test_questions?test_id={quiz_id}", False),
        (f"{api_base}/get/get_test_title_by_id?id={quiz_id}", quiz_kind == "quiz"),
    ]

    ordered_endpoints = (quiz_endpoints + test_endpoints) if quiz_kind == "quiz" else (test_endpoints + quiz_endpoints)
    diag_samples: list[str] = []

    for ep, strict_ctx in ordered_endpoints:
        res = await ext.fetch(session, ep, headers)
        if not res and headers_noauth:
            res = await ext.fetch(session, ep, headers_noauth)
        if strict_ctx and not _quiz_response_matches_context(
            res, batch_id, expected_title=expected_title, strict_title_check=True
        ):
            LOGGER.warning(f"[Quiz Context Mismatch Skipped] id={quiz_id} ep={ep} expected={expected_title!r}")
            continue

        qlist = _extract_questions_list_from_payload(res)
        if qlist:
            return qlist

        if isinstance(res, dict) and res:
            raw_data = res.get("data")
            if len(diag_samples) < 3:
                d_keys = list(raw_data.keys())[:8] if isinstance(raw_data, dict) else type(raw_data).__name__
                diag_samples.append(f"{ep.split('?')[0].rsplit('/', 1)[-1]}:{d_keys}")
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

    if diag_samples:
        LOGGER.warning(
            f"[Quiz Questions Empty] id={quiz_id} kind={quiz_kind} title={expected_title!r} samples={diag_samples}"
        )
    return []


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
    """Scan course-level test/quiz endpoints across AppX/ClassX apps and emit HTML quizzes."""
    if stop_check and stop_check():
        return
    ext = _get_extractor_mod()
    selected_norm = {str(x).strip().casefold() for x in (selected_subjects or []) if str(x).strip()}
    uid_q = str(userid or (headers or {}).get("User-ID") or (headers or {}).get("User-Id") or "").strip()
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
                f"{api_base}/get/get_live_test?course_id={batch_id}&start=-1",
                f"{api_base}/get/get_live_test?courseid={batch_id}&start=-1",
                f"{api_base}/get/livecoursetest?courseid={batch_id}&start=-1",
                f"{api_base}/get/test_title_list?course_id={batch_id}&start=-1",
                f"{api_base}/get/get_all_test_by_course?course_id={batch_id}&start=-1",
            ],
        ),
    ]
    seen_qids = stats.setdefault("_seen_quiz_ids", set())
    for default_kind, group_eps in endpoint_groups:
        for ep in group_eps:
            if stop_check and stop_check():
                return
            res = await ext.fetch(session, ep, headers)
            data = res.get("data", []) if isinstance(res, dict) else []
            if not isinstance(data, list) or not data:
                continue
            queued_from_ep = 0
            for t in ext._sort_bottom_to_top(data):
                if stop_check and stop_check():
                    stats["stopped"] = True
                    return
                if not isinstance(t, dict):
                    continue

                t_cid = str(t.get("course_id") or t.get("courseid") or t.get("batch_id") or "").strip()
                if t_cid and t_cid not in ("0", "-1", "none", "null") and str(batch_id) and t_cid != str(batch_id).strip():
                    continue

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
                    if t_subj:
                        if t_subj.casefold() not in selected_norm:
                            continue
                    else:
                        title_cf = title.casefold()
                        if not any(s in title_cf for s in selected_norm):
                            continue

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
                if not qid or f"{qkind}:{qid}" in seen_qids:
                    continue
                questions = await fetch_quiz_questions(
                    session, api_base, batch_id, qid, headers, item_data=t, quiz_kind=qkind
                )
                if not questions:
                    LOGGER.warning(f"[Course Quiz Skipped] No questions found for id={qid} kind={qkind} title={title!r}")
                    continue
                seen_qids.add(f"{qkind}:{qid}")
                if not title:
                    title = f"Quiz {qid}"
                quiz_label = f"{title} - Quiz" if "quiz" not in title.lower() else title
                subj_label = t_subj or "Quizzes & Tests"
                chap_label = t_topic or ("Tests & Quizzes" if not t_subj else t_subj)
                dur_raw = t.get("time") or t.get("duration") or t.get("total_time")
                dur_mins = int(str(dur_raw).strip()) if (dur_raw is not None and str(dur_raw).strip().isdigit()) else None
                html_content = build_quiz_html_content(
                    quiz_label, subj_label, chap_label, questions, duration_minutes=dur_mins, quiz_id=qid
                )
                v_kind_path = "quiz" if qkind == "quiz" else "test"
                virtual_quiz_url = f"{api_base.rstrip('/')}/{v_kind_path}/{batch_id}/{qid}"
                stats["scanned"] += 1
                queued_from_ep += 1
                await queue.put({
                    "url": virtual_quiz_url,
                    "name": quiz_label,
                    "type": "quiz_html",
                    "html_content": html_content,
                    "quiz_id": qid,
                    "question_count": len(questions),
                    "chapterName": chap_label,
                    "topicName": chap_label,
                    "subjectName": subj_label,
                    "timestamp": t.get("strtotime") or t.get("date_and_time") or "",
                    "api_base": api_base,
                    "batch_id": batch_id,
                    "token": token,
                    "userid": userid,
                })
            if queued_from_ep > 0:
                break
