"""
master/helper.py - Multi-URL Fallback & 16-Thread Video Processing Engine
Includes:
- Automatic switching across '||' separated fallback URLs (active .m3u8 -> /drm/ -> legacy .mp4)
- Smart ClassX /drm/ & master_tunak_tunak_tun Playlist Fallback Resolver (master.m3u8, index.m3u8, /videos/)
- 16-Thread Concurrent Downloader (yt-dlp + aria2c) -> ffmpeg HLS Fallback
- Rate-Limit Safe Progress Updates (6s interval to avoid Telegram EditMessage FloodWait)
"""
import asyncio
import glob
import os
import re
import shlex
import shutil
import ssl
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
import aiohttp
from PIL import Image, ImageStat
from logger import LOGGER
from config import Config
from master.database import db_instance

UTC = timezone.utc
HAS_ARIA2 = bool(shutil.which("aria2c"))


def _format_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def _make_bar(pct: float, length: int = 12) -> str:
    filled = int(round(length * min(max(pct, 0.0), 100.0) / 100.0))
    return "█" * filled + "░" * (length - filled)


def convert_timestamp(ts):
    try:
        if isinstance(ts, (int, float)):
            dt = datetime.fromtimestamp(ts / 1000 if ts > 1e12 else ts, tz=UTC)
        elif isinstance(ts, str):
            for fmt in ["%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%d-%m-%Y %H:%M:%S"]:
                try:
                    dt = datetime.strptime(ts, fmt)
                    break
                except ValueError:
                    continue
            else:
                dt = datetime.now(UTC)
        else:
            dt = datetime.now(UTC)
        return dt.strftime("%d-%m-%Y %H:%M:%S")
    except Exception as e:
        LOGGER.error(f"Timestamp conversion error: {e}")
        return str(ts)


def _xor_decrypt_video_file(file_path: str, key: str) -> bool:
    """Decrypt first 28 bytes of Appx XOR-encrypted MP4/MKV files if key is provided."""
    try:
        if not key or not os.path.exists(file_path):
            return False
        key_bytes = key.encode("utf-8")
        with open(file_path, "r+b") as f:
            header = bytearray(f.read(28))
            if not header:
                return False
            for i in range(len(header)):
                header[i] ^= key_bytes[i % len(key_bytes)]
            f.seek(0)
            f.write(header)
        return True
    except Exception as e:
        LOGGER.error(f"XOR video decrypt error: {e}")
        return False


def _find_downloaded_file(save_dir: str, video_name: str) -> str | None:
    """Find the downloaded video file regardless of extension (.mkv, .mp4, .ts, .webm)."""
    for ext in (".mkv", ".mp4", ".webm", ".ts"):
        candidate = os.path.join(save_dir, f"{video_name}{ext}")
        if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
            return candidate

    pattern = os.path.join(save_dir, f"{glob.escape(video_name)}*")
    for fpath in sorted(glob.glob(pattern)):
        if (
            os.path.isfile(fpath)
            and os.path.getsize(fpath) > 0
            and not fpath.endswith((".part", ".ytdl", ".aria2", ".tmp"))
        ):
            return fpath
    return None


def _build_classx_header_profiles(
    stream_url: str, api_base: str = "", cookie: str = ""
) -> list[tuple[dict, str, str]]:
    """Build ordered header profiles (App Web Referer -> web.classx.co.in -> okhttp mobile) for ClassX CDNs."""
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    profiles = []
    seen_refs = set()
    clean_cookie = str(cookie or "").strip()

    def _add_web_profile(origin_url: str):
        origin_clean = origin_url.rstrip("/")
        if origin_clean in seen_refs:
            return
        seen_refs.add(origin_clean)
        ref = f"{origin_clean}/"
        h_dict = {
            "User-Agent": ua,
            "Referer": ref,
            "Origin": origin_clean,
            "Accept": "*/*",
        }
        h_str = (
            f"User-Agent: {ua}\r\n"
            f"Referer: {ref}\r\n"
            f"Origin: {origin_clean}\r\n"
            f"Accept: */*\r\n"
        )
        if clean_cookie:
            h_dict["Cookie"] = clean_cookie
            h_str += f"Cookie: {clean_cookie}\r\n"
        profiles.append((h_dict, h_str, ref))

    is_drm_stream = (
        "/drm/" in stream_url.lower()
        or "drm-hls" in stream_url.lower()
        or "hls-drm" in stream_url.lower()
    )
    if is_drm_stream:
        _add_web_profile("https://appx-play.akamai.net.in")
        _add_web_profile("https://appx-play.classx.co.in")

    match = re.search(r"/videos/([a-zA-Z0-9_-]+)-data/", stream_url)
    if match:
        _add_web_profile(f"https://{match.group(1)}.classx.co.in")

    if api_base:
        parsed_api = urlparse(api_base if api_base.startswith("http") else f"https://{api_base}")
        if parsed_api.netloc:
            host = parsed_api.netloc
            if "api." in host:
                web_host = re.sub(r"api(?=\.)", "", host, count=1)
                _add_web_profile(f"https://{web_host}")
            _add_web_profile(f"https://{host}")

    _add_web_profile("https://web.classx.co.in")
    if not is_drm_stream:
        _add_web_profile("https://appx-play.akamai.net.in")

    mobile_dict = {
        "User-Agent": "okhttp/4.9.1",
        "Client-Service": "Appx",
        "Auth-Key": "appxapi",
        "source": "website",
        "Accept": "*/*",
    }
    mobile_str = (
        "User-Agent: okhttp/4.9.1\r\n"
        "Client-Service: Appx\r\n"
        "Auth-Key: appxapi\r\n"
        "source: website\r\n"
        "Accept: */*\r\n"
    )
    if clean_cookie:
        mobile_dict["Cookie"] = clean_cookie
        mobile_str += f"Cookie: {clean_cookie}\r\n"
    profiles.append((mobile_dict, mobile_str, ""))
    return profiles


def _build_classx_headers(stream_url: str, api_base: str = "", cookie: str = "") -> tuple[dict, str, str]:
    """Return primary header profile for ClassX v2 / AppX CDN."""
    return _build_classx_header_profiles(stream_url, api_base=api_base, cookie=cookie)[0]


def _ordered_quality_list(resolution: str = "best") -> tuple[str, ...]:
    """Order candidate quality labels with preferred resolution first."""
    base = ["1080p", "720p", "480p", "360p", "240p"]
    res_digits = str(resolution or "best").lower().rstrip("p").strip()
    if res_digits.isdigit():
        pref = f"{res_digits}p"
        ordered = [pref] + [q for q in base if q != pref]
        return tuple(ordered)
    return ("720p", "480p", "360p")


def _generate_candidate_urls(clean_url: str, resolution: str = "best") -> list[str]:
    """Generate working fallback playlist URLs for ClassX /drm/ and /master- streams."""
    urls = [clean_url]
    parsed = urlparse(clean_url)
    path = parsed.path
    query = f"?{parsed.query}" if parsed.query else ""
    base_host = f"{parsed.scheme}://{parsed.netloc}"
    qualities = _ordered_quality_list(resolution)
    clean_queries = [query, ""] if query else [""]

    # Fix ClassX duplicate '.m3u8.m3u8' suffix first (keeping exact signed query & queryless fallback)
    cleaned_fname = ""
    short_master_fname = ""
    if path.lower().endswith(".m3u8.m3u8"):
        for q_str in clean_queries:
            urls.append(f"{base_host}{path[:-5]}{q_str}")
        cleaned_fname = path[:-5].rsplit("/", 1)[-1]
    elif path.lower().endswith(".m3u8"):
        cleaned_fname = path.rsplit("/", 1)[-1]

    m_dec_m3u8 = re.match(r"^(.*/master-\d+)\.\d+\.m3u8(?:\.m3u8)?$", path, re.I)
    if m_dec_m3u8:
        for q_str in clean_queries:
            urls.append(f"{base_host}{m_dec_m3u8.group(1)}.m3u8{q_str}")
        short_master_fname = m_dec_m3u8.group(1).rsplit("/", 1)[-1] + ".m3u8"

    # Rewrite dead ClassX Google-Edge-Cache legacy hosts to live Akamai mcdn mirrors (without edge-cache-token)
    netloc_lower = parsed.netloc.lower()
    _VIDEO_MIRRORS = (
        "https://appx-transcoded-videos-mcdn.akamai.net.in",
        "https://transcoded-videos-v2.classx.co.in",
        "https://transcoded-videos-v3.classx.co.in",
        "https://transcoded-videos-v1.classx.co.in",
    )
    mirror_hosts = []
    if (
        "transcoded-videos" in netloc_lower
        or "appx-transcoded-videos-mcdn.akamai.net.in" in netloc_lower
    ):
        for mh in _VIDEO_MIRRORS:
            if mh != base_host:
                mirror_hosts.append(mh)
    elif "transcoded-recordings.classx.co.in" in netloc_lower or "appx-recordings-mcdn.akamai.net.in" in netloc_lower:
        if "appx-recordings-mcdn.akamai.net.in" in netloc_lower and query:
            urls.append(f"https://transcoded-recordings.classx.co.in{path}{query}")
            if path.lower().endswith(".m3u8.m3u8"):
                urls.append(f"https://transcoded-recordings.classx.co.in{path[:-5]}{query}")
        for mh in ("https://appx-recordings-mcdn.akamai.net.in", "https://transcoded-recordings.classx.co.in") + _VIDEO_MIRRORS:
            if mh != base_host:
                mirror_hosts.append(mh)

    mirror_queries = [""] if (not query or "edge-cache-token" in query.lower()) else [query, ""]
    if mirror_hosts:
        for mh in mirror_hosts:
            for mq in mirror_queries:
                urls.append(f"{mh}{path}{mq}")
                if path.lower().endswith(".m3u8.m3u8"):
                    urls.append(f"{mh}{path[:-5]}{mq}")
                if m_dec_m3u8:
                    urls.append(f"{mh}{m_dec_m3u8.group(1)}.m3u8{mq}")
        if "/videos/" in path:
            parent_vdir = path.rsplit("/", 1)[0]
            for mh in mirror_hosts:
                for mq in mirror_queries:
                    for fname in ("master.m3u8", "index.m3u8", "playlist.m3u8"):
                        urls.append(f"{mh}{parent_vdir}/{fname}{mq}")

    if "/drm/" in path or "master_tunak_tunak_tun" in path or "drm-hls" in path or "hls-drm" in path:
        parent_dir = path.rsplit("/", 1)[0]
        non_drm_dir = re.sub(r"/(?:drm-hls|hls-drm-[a-z0-9]+)", "/hls", parent_dir, flags=re.I).replace("/drm/", "/videos/")
        drm_hls_dir = parent_dir.replace("/drm-hls", "/hls")
        extra_fnames = tuple(
            fn for fn in (cleaned_fname, short_master_fname, "master.m3u8", "index.m3u8", "playlist.m3u8") if fn
        )

        target_hosts = [(base_host, clean_queries)] + [(mh, mirror_queries) for mh in mirror_hosts]
        uuid_match = re.search(r"/drm/([0-9a-fA-F-]{36})", path)

        for thost, tqueries in target_hosts:
            for q_str in tqueries:
                for fname in ("master.m3u8", "index.m3u8", "playlist.m3u8"):
                    urls.append(f"{thost}{parent_dir}/{fname}{q_str}")
                for fname in extra_fnames:
                    urls.append(f"{thost}{non_drm_dir}/{fname}{q_str}")
                    urls.append(f"{thost}{drm_hls_dir}/{fname}{q_str}")

            if uuid_match:
                uuid_id = uuid_match.group(1)
                uuid_root = f"/drm/{uuid_id}"
                vid_root = f"/videos/{uuid_id}"
                for q_str in tqueries:
                    for fname in ("master.m3u8", "index.m3u8", "playlist.m3u8"):
                        urls.append(f"{thost}{uuid_root}/{fname}{q_str}")
                        urls.append(f"{thost}{vid_root}/{fname}{q_str}")
                        urls.append(f"{thost}{uuid_root}/drm-hls/{fname}{q_str}")
                        urls.append(f"{thost}{vid_root}/hls/{fname}{q_str}")
                for q in qualities[:4]:
                    for q_str in tqueries:
                        for fname in extra_fnames:
                            urls.append(f"{thost}{uuid_root}/{q}/drm-hls/{fname}{q_str}")
                            urls.append(f"{thost}{vid_root}/{q}/hls/{fname}{q_str}")
                        for fname in ("master.m3u8", "index.m3u8"):
                            urls.append(f"{thost}{uuid_root}/{q}/hls/{fname}{q_str}")
                            urls.append(f"{thost}{vid_root}/{q}/{fname}{q_str}")

    if "/master-" in path:
        if not path.lower().endswith(".m3u8"):
            urls.append(f"{base_host}{path}.m3u8{query}")
        parent_dir = path.rsplit("/", 1)[0]
        urls.append(f"{base_host}{parent_dir}/master.m3u8{query}")
        for q in qualities:
            urls.append(f"{base_host}{parent_dir}/{q}/index.m3u8{query}")

    seen = set()
    unique_urls = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            unique_urls.append(u)
    return unique_urls[:32]


async def _verify_working_candidate_urls(
    candidate_urls: list[str], header_profiles: list[tuple[dict, str, str]]
) -> tuple[list[tuple[str, dict, str, str]], str]:
    """Probe candidate URLs across header profiles; preserve non-404/primary status cleanly."""
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    timeout = aiohttp.ClientTimeout(total=4, connect=3)
    connector = aiohttp.TCPConnector(ssl=ssl_ctx)

    valid_hits = []
    primary_status = ""
    non_404_status = ""
    last_status = "No response"
    try:
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            for c_idx, cand in enumerate(candidate_urls):
                is_direct_media = cand.split("?")[0].lower().endswith((".mp4", ".mkv", ".webm", ".ts"))
                profiles_to_try = header_profiles if c_idx < 2 else [header_profiles[0], header_profiles[-1]] if len(header_profiles) > 1 else header_profiles
                for p_idx, (h_dict, h_str, ref) in enumerate(profiles_to_try):
                    probe_headers = {**h_dict, "Range": "bytes=0-512"} if is_direct_media else dict(h_dict)
                    try:
                        async with session.get(cand, headers=probe_headers, allow_redirects=True) as resp:
                            ctype = resp.headers.get("Content-Type", "").lower()
                            last_status = f"HTTP {resp.status}"
                            if c_idx == 0 and not primary_status:
                                primary_status = last_status
                            if resp.status in (200, 206) and "text/html" not in ctype:
                                LOGGER.info(f"[URL Probe OK] HTTP {resp.status} -> {cand[:140]}")
                                valid_hits.append((cand, h_dict, h_str, ref))
                                return valid_hits, last_status
                            if resp.status in (401, 403):
                                non_404_status = last_status
                                continue
                            # Google-Edge-Cache returns 404 on wrong Referer; try remaining profiles on top candidates.
                            if c_idx < 2:
                                continue
                            break
                    except Exception as e:
                        last_status = f"{type(e).__name__}"
                        if c_idx == 0 and not primary_status:
                            primary_status = last_status
                        non_404_status = non_404_status or last_status
                        break
    except Exception as e:
        last_status = f"{type(e).__name__}: {e}"
        LOGGER.error(f"URL probe session error: {e}")

    return valid_hits, (non_404_status or primary_status or last_status)


async def _monitor_dir_growth(save_dir: str, video_name: str, start_time: float, progress_cb, stop_event: asyncio.Event):
    """Tracks total bytes across active fragment/temp files in save_dir (6s interval to avoid FloodWait)."""
    pulse_step = 0
    prefix = os.path.join(save_dir, video_name)
    while not stop_event.is_set():
        await asyncio.sleep(6.0)
        if stop_event.is_set():
            break
        try:
            total_size = 0
            for fpath in glob.glob(f"{glob.escape(prefix)}*"):
                if os.path.isfile(fpath):
                    total_size += os.path.getsize(fpath)
            if total_size > 0 and progress_cb:
                elapsed = max(time.time() - start_time, 1.0)
                speed = total_size / elapsed
                pulse_step = (pulse_step % 11) + 1
                pulse_bar = "█" * pulse_step + "░" * (12 - pulse_step)
                await progress_cb(
                    f"⬇️ <b>Downloading Video (16x):</b> [{pulse_bar}] <b>Live</b>\n"
                    f"📦 <code>{_format_bytes(total_size)}</code> • ⚡ <code>{_format_bytes(speed)}/s</code>"
                )
        except Exception:
            pass


async def _run_fast_ytdlp(
    stream_url: str,
    save_dir: str,
    video_name: str,
    output_path: str,
    headers_dict: dict,
    referer: str,
    progress_cb=None,
    resolution: str = "best",
) -> tuple[str | None, str]:
    """Single-Video 16-Thread Concurrent Downloader (yt-dlp + aria2c for direct files)."""
    safe_url = shlex.quote(stream_url)
    safe_out = shlex.quote(output_path)
    is_direct_file = stream_url.split("?")[0].lower().endswith((".mp4", ".mkv", ".webm"))

    aria_flags = ""
    if HAS_ARIA2 and is_direct_file:
        aria_flags = '--downloader aria2c --downloader-args "aria2c:-x 16 -s 16 -k 1M --min-split-size=1M" '
    elif not is_direct_file:
        aria_flags = '--downloader-args "ffmpeg_i:-allowed_extensions ALL -allowed_segment_extensions ALL" '

    res_digits = str(resolution or "best").lower().rstrip("p").strip()
    format_flag = ""
    if res_digits.isdigit() and not is_direct_file:
        format_flag = f'-f "bestvideo[height<={res_digits}]+bestaudio/best[height<={res_digits}]/best" '

    referer_flag = f'--referer {shlex.quote(referer)} ' if referer else ''
    origin_val = headers_dict.get("Origin", "")
    origin_flag = f'--add-header "Origin:{origin_val}" ' if origin_val else ''
    extra_hdrs = ""
    for hk in ("Client-Service", "Auth-Key", "source", "Cookie"):
        if headers_dict.get(hk):
            extra_hdrs += f'--add-header "{hk}:{headers_dict[hk]}" '

    cmd_ytdlp = (
        f'yt-dlp --no-part --no-check-certificate --no-warnings '
        f'--concurrent-fragments 16 '
        f'--buffer-size 16M --http-chunk-size 10M '
        f'--retries 2 --fragment-retries 2 '
        f'{format_flag}'
        f'{aria_flags}'
        f'{referer_flag}'
        f'--add-header "User-Agent:{headers_dict["User-Agent"]}" '
        f'{origin_flag}{extra_hdrs}'
        f'--merge-output-format mkv '
        f'-o {safe_out} {safe_url}'
    )
    proc = await asyncio.create_subprocess_shell(
        cmd_ytdlp, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )

    stop_ev = asyncio.Event()
    watcher = asyncio.create_task(_monitor_dir_growth(save_dir, video_name, time.time(), progress_cb, stop_ev))
    try:
        _, stderr = await proc.communicate()
    finally:
        stop_ev.set()
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    found = _find_downloaded_file(save_dir, video_name)
    if proc.returncode == 0 and found:
        return found, ""
    raw_err = stderr.decode(errors="ignore").strip()
    err_lines = [
        ln.strip() for ln in raw_err.splitlines()
        if ln.strip()
        and not ln.strip().lower().startswith("warning:")
        and "passing cookies as a header" not in ln.lower()
    ]
    concise_err = " | ".join(err_lines)[-220:] if err_lines else raw_err[-220:]
    return None, concise_err


async def _run_ffmpeg_hls(
    stream_url: str, save_dir: str, video_name: str, output_path: str, headers_arg: str, progress_cb=None
) -> tuple[bool, str]:
    """Direct ffmpeg HLS / AES-128 fallback downloader."""
    cmd = (
        f'ffmpeg -y -loglevel error '
        f'-rw_timeout 15000000 '
        f'-headers {shlex.quote(headers_arg)} '
        f'-allowed_extensions ALL '
        f'-allowed_segment_extensions ALL '
        f'-protocol_whitelist "file,http,https,tcp,tls,crypto" '
        f'-i {shlex.quote(stream_url)} '
        f'-c copy -bsf:a aac_adtstoasc {shlex.quote(output_path)}'
    )
    proc = await asyncio.create_subprocess_shell(
        cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )

    stop_event = asyncio.Event()
    watcher = asyncio.create_task(_monitor_dir_growth(save_dir, video_name, time.time(), progress_cb, stop_event))
    try:
        _, stderr = await proc.communicate()
    finally:
        stop_event.set()
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    err = stderr.decode(errors="ignore").strip()
    if proc.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        return True, ""
    return False, err


def _decode_hls_key_bytes(dec_key: str) -> bytes:
    """Decode an API-provided HLS AES-128 key from raw 16B, 32-char hex, or base64."""
    if not dec_key or not isinstance(dec_key, str):
        return b""
    s = dec_key.strip()
    if len(s) == 16:
        return s.encode("latin-1", errors="ignore")
    if len(s) == 32 and re.fullmatch(r"[0-9a-fA-F]{32}", s):
        return bytes.fromhex(s)
    try:
        import base64
        raw = base64.b64decode(s, validate=True)
        if len(raw) == 16:
            return raw
    except Exception:
        pass
    return b""


async def _prepare_hls_manifest(
    stream_url: str, headers_dict: dict, save_dir: str, dec_key: str = ""
) -> tuple[str | None, list[str], str]:
    """
    Resolve HLS playlist & AES-128 key for ClassX hls-drm / edge-cache-token streams.
    - Inherits parent query token onto relative key/segment URIs when missing.
    - Fast-fails immediately if the #EXT-X-KEY returns 404 across mirrors (avoids 200x ffmpeg retries).
    Returns (local_m3u8_path_or_none, temp_files_to_cleanup, fatal_err_or_empty).
    """
    low_u = stream_url.lower()
    if ".m3u8" not in low_u or not (
        "edge-cache-token=" in low_u or "hls-drm" in low_u or "/drm/" in low_u or "drm-hls" in low_u
    ):
        return None, [], ""

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    timeout = aiohttp.ClientTimeout(total=12, connect=6)
    cleanup_files: list[str] = []

    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=ssl_ctx), timeout=timeout) as session:
            async def _fetch_text(u: str) -> tuple[int, str]:
                async with session.get(u, headers=headers_dict, allow_redirects=True) as r:
                    return r.status, await r.text(errors="ignore")

            st, manifest = await _fetch_text(stream_url)
            if st != 200 or "#EXTM3U" not in manifest:
                return None, [], ""

            base_u = stream_url
            base_q = urlparse(base_u).query
            # Resolve master playlist -> first media variant playlist
            if "#EXT-X-STREAM-INF" in manifest:
                variant_u = ""
                for ln in manifest.splitlines():
                    s = ln.strip()
                    if s and not s.startswith("#"):
                        variant_u = urljoin(base_u, s)
                        if base_q and "?" not in variant_u:
                            variant_u = f"{variant_u}?{base_q}"
                        break
                if variant_u:
                    vst, vtext = await _fetch_text(variant_u)
                    if vst == 200 and "#EXTM3U" in vtext:
                        base_u = variant_u
                        base_q = urlparse(base_u).query or base_q
                        manifest = vtext

            key_match = re.search(r'#EXT-X-KEY:[^\n]*URI="([^"]+)"', manifest)
            if not key_match:
                return None, [], ""

            raw_key_uri = key_match.group(1).strip()
            abs_key_url = urljoin(base_u, raw_key_uri)
            parsed_k = urlparse(abs_key_url)
            key_cands = []
            if base_q and not parsed_k.query:
                key_cands.append(f"{abs_key_url}?{base_q}")
            key_cands.append(abs_key_url)
            if parsed_k.query:
                key_cands.append(f"{parsed_k.scheme}://{parsed_k.netloc}{parsed_k.path}")
            for alt_host in (
                "https://transcoded-videos-legacy.classx.co.in",
                "https://transcoded-videos-v2.classx.co.in",
                "https://appx-transcoded-videos-mcdn.akamai.net.in",
            ):
                alt_u = f"{alt_host}{parsed_k.path}"
                if base_q:
                    key_cands.append(f"{alt_u}?{base_q}")
                key_cands.append(alt_u)

            # Check parent folders (e.g. .../hls-drm-xxx/<key>) in case key sits above quality dir
            k_dir, _, k_file = parsed_k.path.rpartition("/")
            if "/" in k_dir and k_file:
                up1 = k_dir.rsplit("/", 1)[0]
                up2 = up1.rsplit("/", 1)[0] if "/" in up1 else ""
                for rel_dir in (up1, up2):
                    if not rel_dir or rel_dir == "/videos":
                        continue
                    for khost in (
                        f"{parsed_k.scheme}://{parsed_k.netloc}",
                        "https://appx-transcoded-videos-mcdn.akamai.net.in",
                    ):
                        ku = f"{khost}{rel_dir}/{k_file}"
                        if base_q:
                            key_cands.append(f"{ku}?{base_q}")
                        key_cands.append(ku)

            key_bytes = b""
            last_kst = 0
            k_statuses: list[str] = []
            seen_kc = set()
            for kc in key_cands:
                if kc in seen_kc:
                    continue
                seen_kc.add(kc)
                try:
                    async with session.get(kc, headers=headers_dict, allow_redirects=True) as kr:
                        last_kst = kr.status
                        st_lbl = f"{urlparse(kc).netloc.split('.')[0]}:{kr.status}"
                        if st_lbl not in k_statuses and len(k_statuses) < 6:
                            k_statuses.append(st_lbl)
                        if kr.status == 200:
                            data = await kr.read()
                            if 8 <= len(data) <= 128:
                                key_bytes = data
                                break
                except Exception:
                    continue

            if not key_bytes and dec_key:
                key_bytes = _decode_hls_key_bytes(dec_key)

            if not key_bytes:
                key_line = next((ln.strip() for ln in manifest.splitlines() if ln.strip().startswith("#EXT-X-KEY:")), "")
                LOGGER.warning(f"[HLS Key Tag] {key_line[:160]}")
                st_summary = ",".join(k_statuses) if k_statuses else f"HTTP {last_kst}"
                return None, [], f"HLS key missing ({st_summary}) at {abs_key_url}"

            os.makedirs(save_dir, exist_ok=True)
            tag = f"{int(time.time() * 1000)}_{abs(hash(base_u)) % 100000}"
            key_fname = f".hls_key_{tag}.bin"
            key_path = os.path.join(save_dir, key_fname)
            with open(key_path, "wb") as kf:
                kf.write(key_bytes)
            cleanup_files.append(key_path)

            rewritten_lines = []
            for ln in manifest.splitlines():
                s = ln.strip()
                if s.startswith("#EXT-X-KEY:") and 'URI="' in s:
                    rewritten_lines.append(re.sub(r'URI="[^"]+"', f'URI="{key_fname}"', s, count=1))
                elif s and not s.startswith("#"):
                    seg_u = urljoin(base_u, s)
                    if base_q and "edge-cache-token" in base_q.lower() and "edge-cache-token" not in seg_u.lower():
                        sep = "&" if "?" in seg_u else "?"
                        seg_u = f"{seg_u}{sep}{base_q}"
                    rewritten_lines.append(seg_u)
                else:
                    rewritten_lines.append(ln)

            m3u8_path = os.path.join(save_dir, f".hls_manifest_{tag}.m3u8")
            with open(m3u8_path, "w", encoding="utf-8") as mf:
                mf.write("\n".join(rewritten_lines) + "\n")
            cleanup_files.append(m3u8_path)
            LOGGER.info(f"[HLS Key Resolved] key={len(key_bytes)}B -> local manifest ready")
            return m3u8_path, cleanup_files, ""
    except Exception as he:
        for p in cleanup_files:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
        LOGGER.debug(f"HLS pre-resolve skipped: {he}")
        return None, [], ""


async def _download_from_hits(
    verified_hits: list[tuple[str, dict, str, str]],
    save_dir: str,
    video_name: str,
    output_path: str,
    progress_cb=None,
    resolution: str = "best",
    dec_key: str = "",
    is_yt: bool = False,
) -> tuple[str | None, str]:
    """Run Stage 1 (yt-dlp 16x) then Stage 2 (ffmpeg HLS) across verified candidate hits."""
    last_err = ""
    hls_checked: list[tuple[str, dict, str, str]] = []
    for cand, h_dict, h_str, ref in verified_hits[:4]:
        local_m3u8, tmp_hls_files, key_fatal = await _prepare_hls_manifest(cand, h_dict, save_dir, dec_key=dec_key)
        if key_fatal:
            last_err = key_fatal
            LOGGER.warning(f"[HLS Key 404 Fast-Skip] {key_fatal[:140]}")
            continue
        if local_m3u8:
            try:
                ok, err = await _run_ffmpeg_hls(
                    local_m3u8, save_dir, video_name, output_path, h_str, progress_cb=progress_cb
                )
                if ok:
                    LOGGER.info(f"[ffmpeg-hls-resolved] Downloaded: {video_name} ({os.path.getsize(output_path)} bytes)")
                    return output_path, ""
                last_err = err
                LOGGER.warning(f"[ffmpeg-hls-resolved] Failed on {cand[:85]} -> {err[-220:]}")
            finally:
                for p in tmp_hls_files:
                    try:
                        if os.path.exists(p):
                            os.remove(p)
                    except Exception:
                        pass
            continue

        hls_checked.append((cand, h_dict, h_str, ref))
        found, err = await _run_fast_ytdlp(
            cand,
            save_dir,
            video_name,
            output_path,
            h_dict,
            ref,
            progress_cb=progress_cb,
            resolution=resolution,
        )
        if found:
            if dec_key and cand.split("?")[0].lower().endswith((".mp4", ".mkv", ".webm")):
                _xor_decrypt_video_file(found, dec_key)
            LOGGER.info(f"[yt-dlp-16x] Downloaded: {video_name} ({os.path.getsize(found)} bytes)")
            return found, ""
        last_err = err
        LOGGER.warning(f"[yt-dlp-16x] Fallback triggered on {cand[:85]} -> {err[-220:]}")

    if not is_yt:
        for cand, h_dict, h_str, ref in hls_checked[:4]:
            ok, err = await _run_ffmpeg_hls(
                cand, save_dir, video_name, output_path, h_str, progress_cb=progress_cb
            )
            if ok:
                if dec_key and cand.split("?")[0].lower().endswith((".mp4", ".mkv", ".webm")):
                    _xor_decrypt_video_file(output_path, dec_key)
                LOGGER.info(f"[ffmpeg-hls] Downloaded: {video_name} ({os.path.getsize(output_path)} bytes)")
                return output_path, ""
            last_err = err
            LOGGER.warning(f"[ffmpeg-hls] Fallback failed on {cand[:85]} -> {err[-220:]}")
    return None, last_err


async def download_video(url, name, save_dir, credit=None, progress_cb=None, resolution="best", api_base="", cookie=""):
    try:
        video_name = await sanitize_name(name)
        os.makedirs(save_dir, exist_ok=True)
        output_path = os.path.join(save_dir, f"{video_name}.mkv")

        # Support multiple fallback URLs separated by '||'
        raw_url_list = [u.strip() for u in str(url).split("||") if u.strip()]
        if not raw_url_list:
            return None

        last_err = ""
        attempted_fast_urls: set[str] = set()
        failed_key_dirs: set[str] = set()

        # Fast-path: probe each fallback entry's direct URL first before exhausting 32 mirror mutations on entry #0
        if len(raw_url_list) > 1:
            for raw_url in raw_url_list:
                is_yt = ("youtube.com" in raw_url or "youtu.be" in raw_url)
                if is_yt:
                    continue
                c_url, d_key = (raw_url.split("*", 1) if "*" in raw_url else (raw_url, ""))
                if "player.appx.co.in/" in c_url.lower() or "appx-play.classx.co.in/" in c_url.lower():
                    continue
                c_dir = urlparse(c_url).path.rsplit("/", 1)[0]
                if c_dir and c_dir in failed_key_dirs:
                    continue
                attempted_fast_urls.add(c_url)
                h_profs = _build_classx_header_profiles(c_url, api_base=api_base, cookie=cookie)
                fast_hits, _ = await _verify_working_candidate_urls([c_url], h_profs)
                if fast_hits:
                    downloaded, err = await _download_from_hits(
                        fast_hits, save_dir, video_name, output_path,
                        progress_cb=progress_cb, resolution=resolution, dec_key=d_key, is_yt=False,
                    )
                    if downloaded:
                        return downloaded
                    last_err = err
                    if "HLS key missing" in err and c_dir:
                        failed_key_dirs.add(c_dir)

        probed_candidates: set[str] = set(attempted_fast_urls)

        for raw_url in raw_url_list:
            is_yt = ("youtube.com" in raw_url or "youtu.be" in raw_url)

            clean_url = raw_url
            dec_key = ""
            if "*" in raw_url and not is_yt:
                clean_url, dec_key = raw_url.split("*", 1)

            if "player.appx.co.in/" in clean_url.lower() or "appx-play.classx.co.in/" in clean_url.lower():
                continue

            header_profiles = _build_classx_header_profiles(clean_url, api_base=api_base, cookie=cookie)

            if is_yt:
                h_dict, h_str, ref = header_profiles[0]
                verified_hits = [(clean_url, h_dict, h_str, ref)]
            else:
                raw_candidates = [
                    u for u in _generate_candidate_urls(clean_url, resolution=resolution)
                    if u not in probed_candidates and urlparse(u).path.rsplit("/", 1)[0] not in failed_key_dirs
                ]
                probed_candidates.update(raw_candidates)
                if not raw_candidates:
                    continue
                verified_hits, probe_status = await _verify_working_candidate_urls(raw_candidates, header_profiles)
                if not verified_hits:
                    last_err = f"{probe_status} on {clean_url[:160]}"
                    LOGGER.warning(f"[Skip Dead Candidate] {last_err} -> trying next fallback URL...")
                    # If blocked by non-404 (e.g. 403/timeout/TLS), still attempt mobile ffmpeg/yt-dlp on primary URL
                    if "404" not in probe_status:
                        m_dict, m_str, m_ref = header_profiles[-1]
                        verified_hits = [(clean_url, m_dict, m_str, m_ref)]
                    else:
                        continue

            downloaded, err = await _download_from_hits(
                verified_hits, save_dir, video_name, output_path,
                progress_cb=progress_cb, resolution=resolution, dec_key=dec_key, is_yt=is_yt,
            )
            if downloaded:
                return downloaded
            last_err = err
            if "HLS key missing" in err:
                for vh_u, _, _, _ in verified_hits:
                    v_dir = urlparse(vh_u).path.rsplit("/", 1)[0]
                    if v_dir:
                        failed_key_dirs.add(v_dir)

        LOGGER.error(f"All downloaders failed for {video_name} | Last Error: {last_err}")
        return None
    except Exception as e:
        LOGGER.error(f"Download error: {e}")
        return None


async def duration(video):
    try:
        proc = await asyncio.create_subprocess_shell(
            f'ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 {shlex.quote(video)}',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        output, _ = await proc.communicate()
        return int(float(output.decode().strip()))
    except Exception:
        return 0


async def get_youtube_video_id(url):
    try:
        youtube_regex = r'(?:youtube\.com/(?:[^/]+/.+/|(?:v|e(?:mbed)?)/|.*[?&]v=)|youtu\.be/)([^"&?/\s]{11})'
        match = re.search(youtube_regex, url)
        if match:
            return match.group(1)
        return None
    except Exception:
        return None


async def sanitize_name(name):
    if not name:
        return "untitled"
    name = re.sub(r'[<>:"/\\|?*]', '', name)
    name = name.strip()
    name = name[:200]
    return name if name else "untitled"


async def _video_dimensions(video) -> tuple[int, int]:
    try:
        proc = await asyncio.create_subprocess_shell(
            f'ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=s=x:p=0 {shlex.quote(video)}',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, _ = await proc.communicate()
        raw = output.decode().strip()
        if "x" in raw:
            w_str, h_str = raw.splitlines()[0].split("x", 1)
            return int(w_str), int(h_str)
    except Exception:
        pass
    return 0, 0


async def send_vid(bot, url, caption, filename, name, chat_id, forum_id=None, thumbs=None, progress_cb=None, log_forum_id=None, course_id=None):
    thumb = None
    try:
        frame_only = str(thumbs or "").strip().lower() in {"off", "__off__", "without"}
        if frame_only:
            # Skip custom/app thumbnail images, but extract a video frame so Telegram shows a proper preview.
            thumb = await thumbnail_gen(None, filename, bot=bot)
            LOGGER.info(f"[Video Thumb Preview] {name[:40]} | mode=without_thumbnail (video frame)")
        elif thumbs:
            thumb = await thumbnail_gen(thumbs, filename, bot=bot)
        else:
            thumb = await thumbnail_gen(None, filename, bot=bot)

        if thumb and os.path.exists(thumb):
            LOGGER.info(f"[Video Thumb Ready] {name[:40]} | size={os.path.getsize(thumb)}B")
        else:
            LOGGER.warning(f"[Video Thumb Missing] {name[:40]} | thumbs={bool(thumbs)}")

        dur = await duration(filename)
        vid_w, vid_h = await _video_dimensions(filename)
        ext = os.path.splitext(filename)[1] or ".mkv"

        last_edit = [0.0]
        start_up = time.time()

        async def _tg_upload_progress(current, total):
            now = time.time()
            if progress_cb and (now - last_edit[0] >= 6.0 or current == total):
                last_edit[0] = now
                pct = (current / total * 100) if total else 0
                speed = current / max(now - start_up, 1.0)
                eta_s = max(0, int((total - current) / max(speed, 1.0))) if total else 0
                bar = _make_bar(pct)
                await progress_cb(
                    f"⬆️ <b>Uploading Video:</b> [{bar}] <b>{pct:.1f}%</b>\n"
                    f"📦 <code>{_format_bytes(current)} / {_format_bytes(total)}</code> • ⚡ <code>{_format_bytes(speed)}/s</code> • ⏳ <code>{eta_s}s</code>"
                )

        # Upload the original media into the LOG GROUP first, then copy it to the main group.
        has_log_group = bool(Config.LOG_GROUP_ID)
        source_chat = int(Config.LOG_GROUP_ID) if has_log_group else int(chat_id)
        send_kwargs = dict(
            chat_id=source_chat,
            video=filename,
            caption=caption,
            duration=dur,
            width=vid_w,
            height=vid_h,
            thumb=thumb,
            file_name=f"{name}{ext}",
            supports_streaming=True,
            progress=_tg_upload_progress,
        )
        source_thread = log_forum_id if has_log_group else forum_id
        if source_thread and int(source_thread) > 1:
            send_kwargs["message_thread_id"] = int(source_thread)

        source_msg = await bot.send_video(**send_kwargs)
        await db_instance.save_msg_id(url, source_msg.id, course_id=course_id)

        if has_log_group:
            main_kwargs = {"chat_id": int(chat_id)}
            if forum_id and int(forum_id) > 1:
                main_kwargs["message_thread_id"] = int(forum_id)
            return await source_msg.copy(**main_kwargs)
        return source_msg
    except Exception as e:
        LOGGER.error(f"send_vid error: {e}")
        return None
    finally:
        try:
            if thumb and os.path.exists(thumb):
                os.remove(thumb)
            if filename and os.path.exists(filename):
                os.remove(filename)
        except Exception:
            pass


async def temp_File_name(name):
    name = await sanitize_name(name)
    name = name.replace(" ", "_")
    return os.path.join("downloads", f"{name}_{int(time.time())}")


def _fit_tg_thumb(image_path: str, max_bytes: int = 190 * 1024) -> bool:
    """Resize and compress a thumbnail in-place to Telegram's <=320x320px and <200KB JPEG spec."""
    try:
        if not image_path or not os.path.exists(image_path):
            return False
        with Image.open(image_path) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((320, 320))
            for quality in (90, 80, 70, 60, 50, 40):
                rgb.save(image_path, format="JPEG", quality=quality, optimize=True)
                if os.path.getsize(image_path) <= max_bytes:
                    return True
        return os.path.exists(image_path) and os.path.getsize(image_path) > 0
    except Exception as e:
        LOGGER.warning(f"Thumb normalize failed: {e}")
        return False


async def _download_image_as_jpeg(image_url: str, dest_path: str) -> bool:
    """Download a remote image (via aiohttp/wget) and normalize it as a valid RGB JPEG."""
    try:
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        timeout = aiohttp.ClientTimeout(total=25, connect=10)
        raw_bytes = None
        header_attempts = (
            {"User-Agent": "okhttp/4.9.1"},
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Referer": "https://web.classx.co.in/",
            },
        )
        try:
            async with aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=ssl_ctx), timeout=timeout
            ) as session:
                for hdr in header_attempts:
                    async with session.get(image_url, headers=hdr, allow_redirects=True) as resp:
                        if resp.status == 200:
                            raw_bytes = await resp.read()
                            if raw_bytes:
                                break
        except Exception:
            raw_bytes = None

        if not raw_bytes:
            def _cs_fetch_img():
                try:
                    import cloudscraper
                    sc = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "mobile": False})
                    for ref in (None, "https://web.classx.co.in/"):
                        kw = {"timeout": 20, "allow_redirects": True}
                        if ref:
                            kw["headers"] = {"Referer": ref}
                        r = sc.get(image_url, **kw)
                        if r.status_code == 200 and r.content:
                            return r.content
                except Exception:
                    return None
                return None

            raw_bytes = await asyncio.to_thread(_cs_fetch_img)

        if raw_bytes:
            with open(dest_path, "wb") as f:
                f.write(raw_bytes)
        elif shutil.which("wget"):
            cmd = f'wget -q -O {shlex.quote(dest_path)} {shlex.quote(image_url)}'
            proc = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            await proc.communicate()

        if not os.path.exists(dest_path) or os.path.getsize(dest_path) <= 0:
            LOGGER.warning(f"[Thumb Download Failed] url={image_url[:90]}")
            return False

        with Image.open(dest_path) as img:
            rgb_img = img.convert("RGB")
            rgb_img.save(dest_path, format="JPEG", quality=90)
        return os.path.exists(dest_path) and os.path.getsize(dest_path) > 0
    except Exception as e:
        LOGGER.warning(f"[Thumb Image Error] url={str(image_url)[:90]} err={e}")
        try:
            if os.path.exists(dest_path):
                os.remove(dest_path)
        except Exception:
            pass
        return False


def _frame_visual_score(image_path: str) -> tuple[float, float]:
    """Return (mean_brightness, stddev_contrast) for an extracted video frame."""
    try:
        with Image.open(image_path) as im:
            stat = ImageStat.Stat(im.convert("L"))
            return float(stat.mean[0]), float(stat.stddev[0])
    except Exception:
        return 0.0, 0.0


async def _pick_best_video_frame(filename: str, raw_thumb: str) -> str | None:
    """Seek inside the video to extract a non-black, contentful preview frame."""
    dur = await duration(filename)
    if dur >= 120:
        candidates = [max(60, int(dur * 0.15)), int(dur * 0.30), int(dur * 0.50), 30, 5]
    elif dur >= 20:
        candidates = [int(dur * 0.35), int(dur * 0.65), 10, 5, 1]
    elif dur >= 3:
        candidates = [int(dur * 0.50), 1, 0]
    else:
        candidates = [5, 0.5, 0]

    seen_t = set()
    ordered_t = []
    for t in candidates:
        if t not in seen_t:
            seen_t.add(t)
            ordered_t.append(t)

    best_score = -1.0
    best_tmp = f"{raw_thumb}.best.jpg"
    try:
        for seek_t in ordered_t:
            cand_tmp = f"{raw_thumb}.cand.jpg"
            cmd = f'ffmpeg -ss {seek_t} -i {shlex.quote(filename)} -vframes 1 -q:v 2 {shlex.quote(cand_tmp)} -y'
            proc = await asyncio.create_subprocess_shell(cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            await proc.communicate()
            if not (os.path.exists(cand_tmp) and os.path.getsize(cand_tmp) > 0):
                continue

            mean_b, std_c = _frame_visual_score(cand_tmp)
            if mean_b >= 14.0 and std_c >= 12.0:
                os.replace(cand_tmp, raw_thumb)
                _fit_tg_thumb(raw_thumb)
                LOGGER.info(f"[Thumb Source] ffmpeg frame (t={seek_t}s, mean={mean_b:.1f}, std={std_c:.1f})")
                return raw_thumb

            score = std_c if mean_b >= 4.0 else (mean_b * 0.25)
            if score > best_score:
                best_score = score
                os.replace(cand_tmp, best_tmp)
            else:
                try:
                    os.remove(cand_tmp)
                except Exception:
                    pass

        if os.path.exists(best_tmp) and os.path.getsize(best_tmp) > 0:
            os.replace(best_tmp, raw_thumb)
            _fit_tg_thumb(raw_thumb)
            LOGGER.info(f"[Thumb Source] ffmpeg best fallback frame (score={best_score:.1f})")
            return raw_thumb
        return None
    finally:
        for p in (f"{raw_thumb}.cand.jpg", best_tmp):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass


async def thumbnail_gen(thumb, filename, bot=None):
    ts = int(time.time() * 1000)
    raw_thumb = f"thumb_{ts}.jpg"
    thumb_watermark = "GUTS MEDIA DOWNLOADER"
    try:
        thumb_str = str(thumb or "").strip()
        if thumb_str.startswith("tgfile:") and bot is not None:
            fid = thumb_str[7:].strip()
            if fid:
                dl_path = await bot.download_media(fid, file_name=os.path.abspath(raw_thumb))
                if dl_path and os.path.exists(dl_path) and os.path.getsize(dl_path) > 0:
                    with Image.open(dl_path) as im:
                        im.convert("RGB").save(raw_thumb, format="JPEG", quality=90)
                    if os.path.abspath(dl_path) != os.path.abspath(raw_thumb):
                        try:
                            os.remove(dl_path)
                        except Exception:
                            pass
                    mark = await watermark_image(raw_thumb, thumb_watermark)
                    if mark != raw_thumb and os.path.exists(raw_thumb):
                        os.remove(raw_thumb)
                    _fit_tg_thumb(mark)
                    LOGGER.info("[Thumb Source] Telegram photo")
                    return mark
            LOGGER.warning("[Thumb Fallback] Telegram photo failed, using ffmpeg frame")
        elif thumb_str.lower().startswith(("http://", "https://")):
            if await _download_image_as_jpeg(thumb_str, raw_thumb):
                mark = await watermark_image(raw_thumb, thumb_watermark)
                if mark != raw_thumb and os.path.exists(raw_thumb):
                    os.remove(raw_thumb)
                _fit_tg_thumb(mark)
                LOGGER.info(f"[Thumb Source] URL -> {thumb_str[:70]}")
                return mark
            LOGGER.warning(f"[Thumb Fallback] URL failed, using ffmpeg frame for {os.path.basename(filename)}")
        elif thumb_str and os.path.exists(thumb_str):
            mark = await watermark_image(thumb_str, thumb_watermark)
            _fit_tg_thumb(mark)
            LOGGER.info("[Thumb Source] Local file")
            return mark

        return await _pick_best_video_frame(filename, raw_thumb)
    except Exception as e:
        LOGGER.error(f"Thumbnail gen error: {e}")
        return None


async def watermark_image(image_path, watermark):
    try:
        with Image.open(image_path) as img:
            _, height = img.size
        font_size = max(int(height * 0.05), 12)

        output_path = f"wm_{os.path.basename(image_path)}"
        cmd = (
            f'ffmpeg -i {shlex.quote(image_path)} '
            f'-vf "drawtext=text=\'{watermark}\':fontsize={font_size}:fontcolor=white:x=10:y=H-th-10" '
            f'{shlex.quote(output_path)} -y'
        )
        proc = await asyncio.create_subprocess_shell(cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        await proc.communicate()

        if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            return output_path
        return image_path
    except Exception as e:
        LOGGER.error(f"Watermark error: {e}")
        return image_path