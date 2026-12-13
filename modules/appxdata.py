"""
modules/appxdata.py - Appx platform data fetching
Reconstructed from appxdata.so analysis
"""
import asyncio
from logger import LOGGER
from master.server import HttpxClient
from master import utils

scraper = HttpxClient(verify_ssl=False)
semaphore = asyncio.Semaphore(36)


def build_headers(token: str = "", userid: str = "") -> dict:
    """Build authenticated headers for Appx legacy endpoints."""
    clean_token = token.replace("Bearer ", "").strip() if token else ""
    return {
        'User-Agent': 'okhttp/4.9.1',
        'Accept-Encoding': 'gzip',
        'client-service': 'Appx',
        'auth-key': 'appxapi',
        'source': 'website',
        'user-id': str(userid) if userid else '',
        'authorization': clean_token,
        'user_app_category': '',
        'language': 'en'
    }


async def check_server():
    """Check if the Appx server is reachable."""
    try:
        response = await scraper.get("https://www.google.com")
        if response.status_code == 200:
            LOGGER.info("Server check: Online")
            return True
        return False
    except Exception as e:
        LOGGER.error(f"Server check error: {e}")
        return False


async def collect_data(batch_id, api, token, userid=""):
    """Collect all data (videos, PDFs) from a batch."""
    try:
        api = api.strip().rstrip("/")
        if not api.startswith("http"):
            api = f"https://{api}"

        hdr = build_headers(token, userid)

        all_urls = await fetch_appx_v1(api, batch_id, hdr)
        if not all_urls:
            all_urls = await fetch_appx_v2(api, batch_id, hdr)
        return all_urls
    except Exception as e:
        LOGGER.error(f"Error collecting data: {e}")
        return []


async def fetch_appx_v1(api, batch_id, hdr):
    """Fetch data using Appx API v1 (subject/topic hierarchy)."""
    try:
        all_urls = []

        # Get all subjects for the course
        subject_url = f"{api}/get/allsubjectfrmlivecourseclass?courseid={batch_id}&start=-1"
        subject_resp = await scraper.get(subject_url, headers=hdr)

        if subject_resp.status_code != 200:
            return []

        subjects = subject_resp.json()
        if isinstance(subjects, dict):
            subjects = subjects.get("data", [])

        for subject in subjects:
            u = subject.get("_id", subject.get("id", subject.get("subjectid", "")))
            SubjectName = subject.get("subject_name", subject.get("name", "Unknown Subject"))

            # Get topics for each subject
            topic_url = f"{api}/get/alltopicfrmlivecourseclass?courseid={batch_id}&subjectid={u}&start=-1"
            topic_resp = await scraper.get(topic_url, headers=hdr)

            if topic_resp.status_code != 200:
                continue

            topics = topic_resp.json()
            if isinstance(topics, dict):
                topics = topics.get("data", [])

            for Topic in topics:
                v = Topic.get("_id", Topic.get("id", Topic.get("topicid", "")))
                TopicName = Topic.get("topic_name", Topic.get("name", "Unknown Topic"))

                # Get content details for each topic
                ids_details = await fetch_details(semaphore, api, batch_id, u, v, hdr, TopicName, SubjectName)
                all_urls.extend(ids_details)

        return all_urls
    except Exception as e:
        LOGGER.error(f"Error in fetch_appx_v1: {e}")
        return []


def _extract_item_thumbnail(item: dict) -> str:
    """Extract video thumbnail URL from an AppX item dict if present."""
    if not isinstance(item, dict):
        return ""
    for key in (
        "thumbnail",
        "video_thumbnail",
        "thumbnail_url",
        "thumb",
        "thumb_url",
        "yt_thumbnail",
        "yt_thumb",
        "poster",
        "poster_url",
        "image",
        "image_url",
        "cover",
    ):
        val = item.get(key)
        if isinstance(val, str):
            s = val.strip()
            if s.startswith("//"):
                return f"https:{s}"
            if s.startswith(("http://", "https://")):
                return s
    return ""


async def fetch_appx_v2(api, Batch_id, hdr, u=-1, TopicName=None, SubjectName=None):
    """Fetch data using Appx API v2 (folder-based structure)."""
    try:
        all_urls = []

        # Try folder_contentsv3 first, then folder_contentsv2
        items = None
        for ep in (
            f"{api}/get/folder_contentsv3?course_id={Batch_id}&parent_id={u}&start=-1",
            f"{api}/get/folder_contentsv2?course_id={Batch_id}&start={u}",
        ):
            res = await scraper.get(ep, headers=hdr)
            if res.status_code == 200:
                parsed = res.json()
                data_list = parsed.get("data", []) if isinstance(parsed, dict) else parsed
                if isinstance(data_list, list) and data_list:
                    items = data_list
                    break
        if not items:
            return []

        for item in items:
            r = item.get("_id", item.get("id", ""))
            folder_wise_course = str(item.get("folder_wise_course", item.get("type", ""))).upper()

            if folder_wise_course == "FOLDER":
                sub_items = await fetch_appx_v2(
                    api, Batch_id, hdr, r,
                    item.get("topic_name", TopicName),
                    item.get("subject_name", SubjectName)
                )
                all_urls.extend(sub_items)
            elif folder_wise_course == "VIDEO":
                url = await get_video_url(api, item, hdr, Batch_id)
                if url:
                    all_urls.append({
                        "url": url,
                        "name": item.get("topic_name", item.get("name", item.get("Title", ""))),
                        "type": "video",
                        "thumbnail": _extract_item_thumbnail(item),
                        "topicName": TopicName if TopicName else "",
                        "subjectName": SubjectName if SubjectName else "",
                        "timestamp": item.get("strtotime", item.get("createdAt", ""))
                    })
            else:
                pdf_link = item.get("pdf_link") or item.get("file_link") or item.get("url") or item.get("link", "")
                if pdf_link and not str(pdf_link).startswith("http"):
                    pdf_link = await utils.decrypt_link(pdf_link)
                if pdf_link and str(pdf_link).startswith("http"):
                    all_urls.append({
                        "url": pdf_link,
                        "name": item.get("topic_name", item.get("name", item.get("Title", ""))),
                        "type": "pdf",
                        "is_pdf": True,
                        "topicName": TopicName if TopicName else "",
                        "subjectName": SubjectName if SubjectName else "",
                        "timestamp": item.get("strtotime", item.get("createdAt", ""))
                    })

        return all_urls
    except Exception as e:
        LOGGER.error(f"Error in fetch_appx_v2: {e}")
        return []


async def fetch_details(semaphore, api, batch_id, subject_id, topic_id, hdr, topicName=None, subjectName=None):
    """Fetch content details for a specific topic."""
    async with semaphore:
        try:
            all_data = []

            content_url = (
                f"{api}/get/livecourseclassbycoursesubtopconceptapiv3"
                f"?courseid={batch_id}&subjectid={subject_id}&topicid={topic_id}&conceptid=&start=-1"
            )
            res = await scraper.get(content_url, headers=hdr)

            if res.status_code != 200:
                return []

            items = res.json()
            if isinstance(items, dict):
                items = items.get("data", [])

            for j in items:
                MTYPE = str(j.get("material_type", j.get("contentType", j.get("type", j.get("folder_wise_course", ""))))).upper()
                name = j.get("Title") or j.get("topic_name") or j.get("name") or j.get("title", "")

                if MTYPE == "VIDEO" or j.get("ytFlag") == 1:
                    video_url = await get_video_url(api, j, hdr, batch_id)
                    if video_url:
                        all_data.append({
                            "url": video_url,
                            "name": name,
                            "type": "video",
                            "thumbnail": _extract_item_thumbnail(j),
                            "topicName": topicName if topicName else "",
                            "subjectName": subjectName if subjectName else "",
                            "timestamp": j.get("strtotime", j.get("createdAt", j.get("startDate", "")))
                        })

                # Check for PDF/notes attached either standalone or alongside a lecture
                for key in ["pdf_link", "pdf_link2", "file_link", "fileUrl", "url", "link"]:
                    pdf_link = j.get(key, "")
                    if pdf_link:
                        if not str(pdf_link).startswith("http"):
                            pdf_link = await utils.decrypt_link(pdf_link)
                        if pdf_link and str(pdf_link).startswith("http"):
                            all_data.append({
                                "url": pdf_link,
                                "name": f"{name} ({key})" if key == "pdf_link2" else name,
                                "type": "pdf",
                                "is_pdf": True,
                                "topicName": topicName if topicName else "",
                                "subjectName": subjectName if subjectName else "",
                                "timestamp": j.get("strtotime", j.get("createdAt", j.get("startDate", "")))
                            })

            return all_data
        except Exception as e:
            LOGGER.error(f"Error in fetch_details: {e}")
            return []


async def get_video_url(api, i, hdr, batch_id=""):
    """Get and decrypt the actual video URL from content item or ID."""
    try:
        if isinstance(i, dict):
            video_id = i.get("video_id") or i.get("_id") or i.get("id", "")
            yt_flag = i.get("ytFlag", 0)
        else:
            video_id = i
            yt_flag = 0

        hdr_noauth = {k: v for k, v in hdr.items() if k.lower() not in ("authorization", "user-id")}

        for fwc in (1, 0):
            querystring = {
                "course_id": batch_id,
                "video_id": video_id,
                "ytflag": yt_flag,
                "folder_wise_course": fwc,
            }
            video_url = f"{api}/get/fetchVideoDetailsById"
            res = await scraper.get(video_url, headers=hdr, params=querystring)
            if res.status_code != 200:
                res = await scraper.get(video_url, headers=hdr_noauth, params=querystring)
            if res.status_code != 200:
                continue

            data = res.json()
            if isinstance(data, dict):
                data = data.get("data", data)
            if not isinstance(data, dict) or not data:
                continue

            # 1. Modern encrypted_links list format (with backup_url1 / backup_url2)
            encrypted_links = data.get("encrypted_links") or data.get("download_links")
            if isinstance(encrypted_links, list) and encrypted_links:
                for item in encrypted_links:
                    if not isinstance(item, dict):
                        continue
                    key = item.get("key", "")
                    for raw_p in (
                        item.get("path", ""),
                        item.get("backup_url1", ""),
                        item.get("backup_url2", ""),
                    ):
                        if not raw_p:
                            continue
                        dec_path = raw_p if str(raw_p).startswith("http") else await utils.decrypt_link(raw_p)
                        if dec_path and str(dec_path).startswith("http"):
                            is_mp4 = dec_path.lower().split("?")[0].endswith((".mp4", ".mkv", ".webm"))
                            if key and is_mp4:
                                dec_key = await utils.decrypt_link(key)
                                if dec_key and dec_key != key:
                                    return f"{dec_path}*{dec_key}"
                            return dec_path

            # 2. Standard download_link / videoUrl / hls_url fields
            for field in ("hls_url", "stream_url", "download_link", "videoUrl", "video_url", "url", "link"):
                enc_link = data.get(field, "")
                if enc_link:
                    if "youtu.be/" in str(enc_link) or "youtube.com" in str(enc_link):
                        return enc_link
                    if str(enc_link).startswith("http"):
                        return enc_link
                    dec_link = await utils.decrypt_link(enc_link)
                    if dec_link and str(dec_link).startswith("http"):
                        return dec_link

            # 3. Fallback to get_mpd_drm_links
            drm_res = await scraper.get(
                f"{api}/get/get_mpd_drm_links",
                headers=hdr,
                params={"videoid": video_id, "folder_wise_course": fwc},
            )
            if drm_res.status_code != 200:
                drm_res = await scraper.get(
                    f"{api}/get/get_mpd_drm_links",
                    headers=hdr_noauth,
                    params={"videoid": video_id, "folder_wise_course": fwc},
                )
            if drm_res.status_code == 200:
                drm_json = drm_res.json()
                drm_list = drm_json.get("data", []) if isinstance(drm_json, dict) else []
                if isinstance(drm_list, list):
                    for drm_item in drm_list:
                        if not isinstance(drm_item, dict):
                            continue
                        raw_p = drm_item.get("path") or drm_item.get("url") or ""
                        if raw_p:
                            dec_p = raw_p if str(raw_p).startswith("http") else await utils.decrypt_link(raw_p)
                            if dec_p and str(dec_p).startswith("http"):
                                return dec_p

        LOGGER.warning(f"No valid video link found for video_id: {video_id}")
        return None
    except Exception as e:
        LOGGER.error(f"Error in get_video_url: {e}")
        return None
