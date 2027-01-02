"""
master/helper.py - Multi-URL Fallback & 16-Thread Video Processing Engine
Includes:
- Automatic switching across '||' separated fallback URLs (active .m3u8 -> /drm/ -> legacy .mp4)
- Smart ClassX /drm/ & master_tunak_tunak_tun Playlist Fallback Resolver (master.m3u8, index.m3u8, /videos/)
- 16-Thread Concurrent Downloader (yt-dlp + aria2c) -> ffmpeg HLS Fallback
- Rate-Limit Safe Progress Updates (6s interval to avoid Telegram EditMessage FloodWait)
"""
import asyncio
import base64
import glob
import hashlib
import html as _html_lib
import os
import re
import shlex
import shutil
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from fractions import Fraction
from urllib.parse import quote, urljoin, urlparse
import aiohttp
from logger import LOGGER
from config import Config
from master.database import db_instance

UTC = timezone.utc
HAS_ARIA2 = bool(shutil.which("aria2c"))


def _env_timeout_sec(name: str, default: float) -> float:
    try:
        val = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        val = float(default)
    return val if val > 0 else float(default)


# Overall per-command caps so a stalled CDN can never leave a download "in progress" forever.
FFMPEG_CMD_TIMEOUT = _env_timeout_sec("FFMPEG_CMD_TIMEOUT_SEC", 1800.0)
YTDLP_CMD_TIMEOUT = _env_timeout_sec("YTDLP_CMD_TIMEOUT_SEC", 3600.0)

_PERMANENT_HTTP_ERROR_RE = re.compile(
    r"(?:http(?:\s+error)?\s*|server returned\s*|status(?:\s+code)?\s*[:=]?\s*)(?:401|403|404|410|451)\b"
    r"|(?:401|403)\s+forbidden|404\s+not\s+found|410\s+gone|451\s+unavailable",
    re.I,
)

_HARD_DEAD_HTTP_ERROR_RE = re.compile(
    r"(?:http(?:\s+error)?\s*|server returned\s*|status(?:\s+code)?\s*[:=]?\s*)(?:404|410|451)\b"
    r"|404\s+not\s+found|410\s+gone|451\s+unavailable",
    re.I,
)


def _is_permanent_http_error_text(text: str) -> bool:
    """True for dead/unauthorized CDN responses where retrying every codec/fallback is pointless."""
    return bool(_PERMANENT_HTTP_ERROR_RE.search(str(text or "")))


def _is_hard_dead_http_error_text(text: str) -> bool:
    """True only for permanently missing media (404/410/451); 401/403 may be UA/TLS recoverable."""
    return bool(_HARD_DEAD_HTTP_ERROR_RE.search(str(text or "")))


def _is_cmd_timeout_text(text: str) -> bool:
    low = str(text or "").lower()
    return "yt-dlp timed out" in low or "ffmpeg timed out" in low or "timed out after" in low
# Dedicated small pool for segment deobfuscation/AES: keeps the default executor
# and the asyncio event loop free for Pyrogram heartbeats on low-CPU hosts.
_HLS_DECRYPT_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="hls-dec")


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
    """Find the downloaded video file regardless of extension (.mkv, .mp4, .webm, .ts)."""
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


def _looks_like_mp4(path: str) -> bool:
    """Best-effort ISO-BMFF sniff so renamed TS/MKV files still get remuxed."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
        return len(head) >= 8 and head[4:8] in (
            b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"styp",
        )
    except Exception:
        return False


async def _exec_ffmpeg_cmd(cmd: str, timeout: float | None = None) -> tuple[int, str]:
    """Run ffmpeg directly (no shell) so filter parens like N/(FRAME_RATE*TB) are not syntax errors."""
    try:
        args = shlex.split(cmd)
    except ValueError as exc:
        return 1, f"invalid ffmpeg command: {exc}"
    if not args:
        return 1, "empty ffmpeg command"
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    limit = FFMPEG_CMD_TIMEOUT if timeout is None else timeout
    try:
        if limit and limit > 0:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=limit)
        else:
            _, stderr = await proc.communicate()
    except asyncio.TimeoutError:
        if proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        return 124, f"ffmpeg timed out after {limit:.0f}s"
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        raise
    return proc.returncode, stderr.decode(errors="ignore").strip()


_FFMPEG_MP4_BASE_ATTEMPTS = (
    ("copy", "-c copy"),
    ("audio-aac", "-c:v copy -c:a aac -b:a 192k -ac 2"),
    # Last resorts for streams with completely unreadable audio (bad ADTS):
    # a playable video-only MP4 is better than skipping the whole lesson.
    # Try the fast copy rescue before any slow full re-encode.
    ("video-only", "-c:v copy -an"),
)

_FFMPEG_MP4_ATTEMPT_LABELS = (
    "copy",
    "audio-aac",
    "video-only",
    "pts-normalize",
    "pts-normalize-audio",
    "video-only-reencode",
    "reencode",
)


def _fps_time_base(fps: str) -> str:
    """Convert an ffprobe/ffmpeg frame-rate value (e.g. 24000/1001) to its inverse time base."""
    try:
        fr = Fraction(str(fps).strip())
        if fr > 0:
            return f"{fr.denominator}/{fr.numerator}"
    except Exception:
        pass
    return ""


def _build_mp4_attempts(
    video_fps: str = "", audio_sr: str = "", audio_codec: str = ""
) -> list[tuple[str, str]]:
    """Build ordered MP4 attempts; timestamp-corrupt HLS needs explicit PTS/DTS repair."""
    fps = str(video_fps or "").strip()
    sr = str(audio_sr or "").strip()
    ac = str(audio_codec or "").strip().lower()
    has_fps = bool(fps and fps not in ("0", "0/0") and _fps_time_base(fps))
    base_attempts = list(_FFMPEG_MP4_BASE_ATTEMPTS)
    attempts = base_attempts[:1]  # fast plain copy first

    # E1 / obfuscated HLS segments can contain valid H.264/AAC with scrambled
    # PTS/DTS. Stream copy into MP4 then fails with AVERROR_PATCHWELCOME.
    # Fast path: give the H.264 bsf a clean decode-order DTS, let dts2pts
    # rebuild display-order PTS from slice POC, and rebuild AAC packet clocks.
    # Keep it right after plain copy: audio transcode fallback can spend a long
    # time before noticing the MP4 muxer rejects the video timestamps.
    tb = _fps_time_base(fps) if has_fps else ""
    if tb and sr.isdigit() and int(sr) > 0 and ac == "aac":
        attempts.append(
            (
                "pts-normalize",
                f'-c:v copy -bsf:v "setts=pts=N:dts=N:duration=1:time_base={tb},dts2pts" '
                f"-r {fps} -c:a copy "
                f'-bsf:a "setts=pts=N*1024:dts=N*1024:duration=1024:time_base=1/{sr}"',
            )
        )
    attempts.extend(base_attempts[1:])

    norm = f"-vf {shlex.quote('setpts=N/(FRAME_RATE*TB)')} " + (f"-r {fps} " if has_fps else "")
    attempts.append(
        (
            "pts-normalize-audio",
            f"{norm}-af {shlex.quote('asetpts=N/SR/TB')} -c:v libx264 -preset ultrafast -crf 28 "
            f"-pix_fmt yuv420p -c:a aac -b:a 128k -ac 2",
        )
    )
    attempts.append(
        (
            "video-only-reencode",
            f"{norm}-c:v libx264 -preset ultrafast -crf 28 -pix_fmt yuv420p -an",
        )
    )
    attempts.append(
        (
            "reencode",
            f"{norm}-af {shlex.quote('asetpts=N/SR/TB')} -c:v libx264 -preset veryfast -crf 23 "
            f"-pix_fmt yuv420p -c:a aac -b:a 128k -ac 2",
        )
    )
    return attempts


async def _probe_clock_params(
    input_path: str, local_input: bool = True, headers_arg: str = ""
) -> tuple[str, str, str]:
    """Return (video_fps_fraction, audio_sample_rate, audio_codec) for a local/remote manifest input."""
    path = str(input_path or "")
    if not path:
        return "", "", ""
    fps = sr = acodec = ""
    input_args: list[str] = []
    is_remote_input = path.lower().startswith(("http://", "https://"))
    if is_remote_input:
        if headers_arg:
            input_args += ["-headers", str(headers_arg)]
        input_args += [
            "-allowed_extensions",
            "ALL",
            "-protocol_whitelist",
            "file,http,https,tcp,tls,crypto",
            "-fflags",
            "+genpts+discardcorrupt",
        ]
    elif local_input:
        is_hls_manifest = os.path.splitext(path)[1].lower() in (".m3u8", ".m3u")
        if is_hls_manifest:
            input_args = [
                "-allowed_extensions",
                "ALL",
                "-protocol_whitelist",
                "file,http,https,tcp,tls,crypto",
            ]
        input_args += ["-fflags", "+genpts+discardcorrupt"]
    try:
        args = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,r_frame_rate,avg_frame_rate,sample_rate",
            "-of",
            "default=noprint_wrappers=1",
        ] + input_args + ["-i", path]
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        if proc.returncode == 0:
            streams: list[dict[str, str]] = []
            cur: dict[str, str] = {}
            for ln in out.decode(errors="ignore").splitlines():
                if "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                k, v = k.strip(), v.strip()
                if k in cur:
                    streams.append(cur)
                    cur = {}
                cur[k] = v
            if cur:
                streams.append(cur)
            for st in streams:
                ctype = st.get("codec_type", "")
                if ctype == "video" and not fps:
                    # r_frame_rate can be field rate (e.g. 48/1) for H.264 TS
                    # with B-frames while real playback rate is avg_frame_rate
                    # (24/1). Using 48 here makes video run 2x fast.
                    rate = st.get("avg_frame_rate", "")
                    if not rate or rate in ("0/0", "0"):
                        rate = st.get("r_frame_rate", "")
                    if rate and rate not in ("0/0", "0"):
                        fps = rate
                elif ctype == "audio" and not sr:
                    rate = st.get("sample_rate", "")
                    if rate:
                        sr = rate
                        acodec = st.get("codec_name", "").lower()
            if fps or sr:
                return fps, sr, acodec
    except Exception:
        pass
    # Fallback for environments where only ffmpeg (no ffprobe) is installed.
    try:
        args2 = ["ffmpeg", "-hide_banner", "-nostdin"] + input_args + ["-i", path]
        proc2 = await asyncio.create_subprocess_exec(
            *args2, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        _, err = await asyncio.wait_for(proc2.communicate(), timeout=15)
        for ln in err.decode(errors="ignore").splitlines():
            if "Stream #0:" not in ln:
                continue
            if " Video:" in ln and not fps:
                mfps = re.search(r"(\d+(?:\.\d+)?)\s+fps\b", ln) or re.search(
                    r"(\d+(?:\.\d+)?)\s+tbr\b", ln
                )
                if mfps:
                    try:
                        fr = Fraction(mfps.group(1)).limit_denominator(1001)
                        fps = f"{fr.numerator}/{fr.denominator}"
                    except Exception:
                        pass
            elif " Audio:" in ln and not sr:
                mcodec = re.search(r"Audio:\s*([A-Za-z0-9_]+)", ln)
                msr = re.search(r"(\d+)\s+Hz\b", ln)
                if mcodec:
                    acodec = mcodec.group(1).lower()
                if msr:
                    sr = msr.group(1)
    except Exception:
        pass
    return fps, sr, acodec


def _ffmpeg_err_tail(err: str, limit: int = 500) -> str:
    flat = " | ".join(ln.strip() for ln in str(err or "").splitlines() if ln.strip())
    return flat[-limit:]


def _local_manifest_duration(stream_url: str) -> float:
    """Sum #EXTINF durations from a local HLS manifest (0.0 when unknown/remote)."""
    try:
        su = str(stream_url or "")
        if not su or su.lower().startswith(("http://", "https://")) or not os.path.exists(su):
            return 0.0
        total = 0.0
        with open(su, "r", encoding="utf-8", errors="ignore") as mf:
            for ln in mf:
                s = ln.strip()
                if not s.upper().startswith("#EXTINF:"):
                    continue
                try:
                    total += float(s.split(":", 1)[1].split(",", 1)[0].strip())
                except Exception:
                    continue
        return total
    except Exception:
        return 0.0


async def _probe_duration_sec(path: str) -> float | None:
    """Return container duration in seconds via ffprobe, or None if unreadable."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        lines = out.decode(errors="ignore").strip().splitlines()
        if not lines:
            return None
        dur = float(lines[0].strip())
        return dur if dur > 0 else None
    except Exception:
        return None


async def _probe_has_video_stream(path: str) -> bool:
    """True when the output contains a decodable/muxed video stream with dimensions."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_type,width,height",
            "-of", "csv=p=0", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        parts = [p.strip() for p in out.decode(errors="ignore").strip().splitlines()[0].split(",")]
        if not parts:
            return False
        has_video = any(p == "video" for p in parts)
        dims = [p for p in parts if p.isdigit()]
        return has_video and len(dims) >= 2 and int(dims[0]) > 0 and int(dims[1]) > 0
    except Exception:
        return False


def _output_duration_ok(out_dur: float | None, expected_dur: float) -> tuple[bool, str]:
    """Reject tiny/truncated ffmpeg outputs (corrupt streams often yield GIF-like clips)."""
    if expected_dur > 4.0:
        if out_dur is None:
            return False, f"unreadable/invalid output (expected ~{expected_dur:.1f}s)"
        min_dur = max(3.0, expected_dur * 0.8)
        if out_dur < min_dur:
            return False, f"too short ({out_dur:.1f}s vs expected ~{expected_dur:.1f}s)"
        max_dur = expected_dur * 1.5 + 30.0
        if out_dur > max_dur:
            return False, f"too long ({out_dur:.1f}s vs expected ~{expected_dur:.1f}s)"
    elif out_dur is not None and out_dur < 1.0:
        return False, f"too short ({out_dur:.1f}s)"
    return True, ""


async def _ensure_mp4_output(src_path: str, output_path: str) -> tuple[str, str]:
    """Return a real MP4 file: skip if already MP4, otherwise remux it to MP4
    with copy -> audio transcode -> video-only -> full transcode fallbacks."""
    if not src_path or not os.path.exists(src_path):
        return src_path, ""
    dst = output_path if output_path else src_path
    if not dst.lower().endswith(".mp4"):
        dst = os.path.splitext(dst)[0] + ".mp4"
    try:
        if _looks_like_mp4(src_path):
            if os.path.abspath(src_path) != os.path.abspath(dst):
                if os.path.exists(dst):
                    os.remove(dst)
                os.replace(src_path, dst)
            return dst, ""

        same_path = os.path.abspath(src_path) == os.path.abspath(dst)
        tmp_dst = (os.path.splitext(dst)[0] + ".remux.mp4") if same_path else dst
        base_cmd = (
            f'ffmpeg -y -hide_banner -nostdin -loglevel error -fflags +genpts '
            f'-i {shlex.quote(src_path)} -map "0:v:0?" -map "0:a:0?" -sn -dn '
        )
        out_args = (
            f'-avoid_negative_ts make_zero -max_muxing_queue_size 4096 '
            f'-movflags +faststart -f mp4 {shlex.quote(tmp_dst)}'
        )
        errors: list[str] = []
        fps, sr, acodec = await _probe_clock_params(src_path, local_input=True)
        for label, codec_args in _build_mp4_attempts(fps, sr, acodec):
            try:
                if os.path.exists(tmp_dst):
                    os.remove(tmp_dst)
            except Exception:
                pass
            rc, err = await _exec_ffmpeg_cmd(f"{base_cmd}{codec_args} {out_args}")
            if rc == 0 and os.path.exists(tmp_dst) and os.path.getsize(tmp_dst) > 0:
                if same_path:
                    try:
                        os.remove(src_path)
                    except Exception:
                        pass
                    os.replace(tmp_dst, dst)
                else:
                    try:
                        os.remove(src_path)
                    except Exception:
                        pass
                LOGGER.info(
                    f"[MP4 Remux OK] ({label}) {os.path.basename(src_path)} -> {os.path.basename(dst)}"
                )
                if label.startswith("video-only"):
                    LOGGER.warning(
                        f"[MP4 Remux] Audio could not be decoded; saved video-only MP4: "
                        f"{os.path.basename(dst)}"
                    )
                return dst, ""
            tail = _ffmpeg_err_tail(err)
            errors.append(f"[{label}] {tail or f'ffmpeg exited with code {rc}'}")
            LOGGER.warning(f"[MP4 Remux:{label}] Failed ({rc}) -> {tail or 'no stderr'}")
            try:
                if os.path.exists(tmp_dst):
                    os.remove(tmp_dst)
            except Exception:
                pass
        final_err = errors[-1] if errors else "mp4 remux failed"
        LOGGER.warning(
            f"[MP4 Remux Failed] {os.path.basename(src_path)} -> "
            f"{' || '.join(e[-350:] for e in errors[-3:])}"
        )
        return src_path, final_err
    except Exception as exc:
        LOGGER.warning(f"[MP4 Remux Error] {os.path.basename(src_path)} -> {exc}")
        return src_path, str(exc)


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
        or "/drm-" in stream_url.lower()
        or "drm-hls" in stream_url.lower()
        or "hls-drm" in stream_url.lower()
        or stream_url.lower().split("?", 1)[0].endswith(".mpd")
        or "transcoded-videos-drm." in stream_url.lower()
        or "live-serve-wm." in stream_url.lower()
        or ("appx-play." in stream_url.lower() and "/s/" in stream_url.lower())
    )
    is_appx_player_cdn = is_drm_stream or "static-mgv." in stream_url.lower()
    if is_appx_player_cdn:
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
    if not is_appx_player_cdn:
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
    return tuple(base)


def _generate_candidate_urls(clean_url: str, resolution: str = "best") -> list[str]:
    """Generate working fallback playlist URLs for ClassX /drm/ and /master- streams."""
    urls = [clean_url]
    parsed = urlparse(clean_url)
    path = parsed.path
    query = f"?{parsed.query}" if parsed.query else ""
    base_host = f"{parsed.scheme}://{parsed.netloc}"
    qualities = _ordered_quality_list(resolution)
    # A signed edge-cache URL is an authorization-bearing resource. Never strip its
    # query, rewrite its host, or synthesize alternate paths: those changes invalidate
    # the signature and can turn a transient authorization failure into noisy retries.
    if "edge-cache-token=" in parsed.query.lower():
        return [clean_url]

    clean_queries = [query, ""] if query else [""]

    # Fix ClassX duplicate '.m3u8.m3u8' suffix first for unsigned URLs only.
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

    if "/drm/" in path or "/drm-" in path or "master_tunak_tunak_tun" in path or "drm-hls" in path or "hls-drm" in path or path.lower().endswith(".mpd"):
        parent_dir = path.rsplit("/", 1)[0]
        non_drm_dir = re.sub(r"/(?:drm-hls|hls-drm-[a-z0-9]+|drm-[a-z0-9]+)", "/hls", parent_dir, flags=re.I).replace("/drm/", "/videos/")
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
                try_all_profiles = c_idx < 2 or "static-mgv." in cand.lower() or "urlprefix=" in cand.lower()
                profiles_to_try = header_profiles if try_all_profiles else [header_profiles[0], header_profiles[-1]] if len(header_profiles) > 1 else header_profiles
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
                            # Google-Edge-Cache / static-mgv returns 404 on wrong Referer; try remaining profiles.
                            if try_all_profiles:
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
        await asyncio.sleep(8.0)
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
                    f"⬇️ <b>Video (16x):</b> [{pulse_bar}] <b>Live</b>\n"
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
        aria_flags = '--downloader-args "ffmpeg_i:-allowed_extensions ALL" '

    res_digits = str(resolution or "best").lower().rstrip("p").strip()
    format_flag = ""
    if res_digits.isdigit() and not is_direct_file:
        format_flag = f'-f "bestvideo[height<={res_digits}]+bestaudio/best[height<={res_digits}]/best" '

    referer_flag = f'--referer {shlex.quote(referer)} ' if referer else ''
    origin_val = headers_dict.get("Origin", "")
    origin_flag = f'--add-header {shlex.quote(f"Origin:{origin_val}")} ' if origin_val else ''
    extra_hdrs = ""
    for hk in ("Client-Service", "Auth-Key", "source", "Cookie"):
        hv = headers_dict.get(hk)
        if hv:
            extra_hdrs += f'--add-header {shlex.quote(f"{hk}:{hv}")} '
    ua_val = headers_dict.get("User-Agent", "")
    ua_flag = f'--add-header {shlex.quote(f"User-Agent:{ua_val}")} ' if ua_val else ''

    cmd_ytdlp = (
        f'yt-dlp --no-part --no-check-certificate --no-warnings '
        f'--concurrent-fragments 16 '
        f'--buffer-size 16M --http-chunk-size 10M '
        f'--retries 2 --fragment-retries 2 '
        f'{format_flag}'
        f'{aria_flags}'
        f'{referer_flag}'
        f'{ua_flag}'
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
        if YTDLP_CMD_TIMEOUT and YTDLP_CMD_TIMEOUT > 0:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=YTDLP_CMD_TIMEOUT)
        else:
            _, stderr = await proc.communicate()
    except asyncio.TimeoutError:
        if proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        LOGGER.warning(
            f"[yt-dlp-16x] Timed out after {YTDLP_CMD_TIMEOUT:.0f}s for {video_name} -> aborting"
        )
        return None, f"yt-dlp timed out after {YTDLP_CMD_TIMEOUT:.0f}s"
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        raise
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


def _propagate_base_query(target_url: str, base_url: str, base_q: str) -> str:
    """Carry signed playlist query strings onto same-host relative segment URLs."""
    if not target_url or not base_q:
        return target_url
    try:
        t_parsed = urlparse(target_url)
        b_parsed = urlparse(base_url)
    except Exception:
        return target_url
    if t_parsed.scheme not in ("http", "https"):
        return target_url
    if t_parsed.netloc.lower() != b_parsed.netloc.lower():
        return target_url
    if not t_parsed.query:
        sep = "&" if "?" in target_url else "?"
        return f"{target_url}{sep}{base_q}"
    if "edge-cache-token" in base_q.lower() and "edge-cache-token" not in t_parsed.query.lower():
        return f"{target_url}&{base_q}"
    return target_url


def _local_manifest_has_remote_segments(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for ln in fh:
                s = ln.strip()
                if s and not s.startswith("#") and s.lower().startswith(("http://", "https://")):
                    return True
    except Exception:
        return False
    return False


class _LocalManifestServer:
    """Serve a rewritten manifest over loopback so ffmpeg forwards -headers to remote segments.

    ffmpeg copies HTTP options (headers/user_agent/cookies/referer/rw_timeout) from the
    input AVIOContext to HLS segment requests (`ffio_copy_url_options`). With file://
    input those headers are lost, so protected CDNs reject segment requests and ffmpeg
    reports "Invalid data found when processing input"/"Error when loading first segment".
    """

    def __init__(self, manifest_path: str):
        self.manifest_path = os.path.abspath(manifest_path)
        self.base_dir = os.path.dirname(self.manifest_path)
        self.files: dict[str, str] = {"manifest.m3u8": self.manifest_path}
        self._server = None
        self.url = ""

    def _collect_dependencies(self):
        try:
            with open(self.manifest_path, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        except Exception:
            return
        names: set[str] = set()
        for ln in text.splitlines():
            s = ln.strip()
            if not s:
                continue
            if s.startswith("#"):
                for m in re.finditer(r'URI="([^"]+)"', s):
                    uri = m.group(1).strip()
                    if uri and "://" not in uri and not uri.startswith("/"):
                        names.add(os.path.basename(uri))
            elif "://" not in s and not s.startswith("/"):
                names.add(os.path.basename(s))
        for name in names:
            if not name or os.path.basename(name) != name or name in self.files:
                continue
            fpath = os.path.join(self.base_dir, name)
            if os.path.isfile(fpath):
                self.files[name] = fpath

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=10)
            if not request_line:
                return
            while True:
                hdr = await asyncio.wait_for(reader.readline(), timeout=10)
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            parts = request_line.decode("latin-1", errors="ignore").split(" ", 2)
            method = parts[0].upper() if parts else ""
            raw_path = parts[1] if len(parts) > 1 else "/"
            name = urlparse(raw_path).path.lstrip("/")
            fpath = self.files.get(name)
            if method in ("GET", "HEAD") and fpath and os.path.isfile(fpath):
                with open(fpath, "rb") as fh:
                    body = fh.read()
                if name.endswith((".m3u8", ".m3u")):
                    ctype = "application/vnd.apple.mpegurl"
                elif name.endswith(".ts"):
                    ctype = "video/mp2t"
                else:
                    ctype = "application/octet-stream"
                head = (
                    "HTTP/1.1 200 OK\r\n"
                    f"Content-Type: {ctype}\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("latin-1")
                writer.write(head)
                if method == "GET":
                    writer.write(body)
            else:
                writer.write(
                    b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def start(self) -> str:
        self._collect_dependencies()
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = 0
        if self._server.sockets:
            port = int(self._server.sockets[0].getsockname()[1])
        self.url = f"http://127.0.0.1:{port}/manifest.m3u8"
        return self.url

    async def close(self):
        srv = self._server
        self._server = None
        if srv is not None:
            srv.close()
            try:
                await srv.wait_closed()
            except Exception:
                pass


async def _run_ffmpeg_hls(
    stream_url: str, save_dir: str, video_name: str, output_path: str, headers_arg: str, progress_cb=None
) -> tuple[bool, str]:
    """Direct ffmpeg HLS / AES-128 downloader -> MKV/MP4 (with robust fallbacks)."""
    stream_url_str = str(stream_url)
    is_local_input = not stream_url_str.lower().startswith(("http://", "https://"))
    is_mpd = stream_url_str.split("?", 1)[0].lower().endswith(".mpd")
    hls_opts = "" if is_mpd else "-allowed_extensions ALL "
    out_lower = str(output_path).lower()
    want_mp4 = out_lower.endswith(".mp4")
    want_mkv = out_lower.endswith((".mkv", ".matroska"))

    manifest_server = None
    ffmpeg_input_url = stream_url_str
    served_manifest = False
    if is_local_input and headers_arg and _local_manifest_has_remote_segments(stream_url_str):
        manifest_server = _LocalManifestServer(stream_url_str)
        try:
            ffmpeg_input_url = await manifest_server.start()
            served_manifest = True
        except Exception as srv_err:
            manifest_server = None
            LOGGER.warning(f"[HLS Local Manifest Server] Loopback start failed: {srv_err}")

    # Local rewritten/decrypted manifests normally use the `file` protocol; HTTP-only
    # options (`-headers`, `-rw_timeout`) are rejected there. When remote segments need
    # headers, serve the manifest over loopback HTTP so ffmpeg applies them to segments.
    if is_local_input and not served_manifest:
        input_part = (
            f'{hls_opts}'
            f'-protocol_whitelist "file,http,https,tcp,tls,crypto" '
            f'-fflags +genpts+discardcorrupt -err_detect ignore_err -ignore_unknown '
            f'-i {shlex.quote(stream_url_str)} '
        )
    else:
        headers_part = f'-headers {shlex.quote(headers_arg)} ' if headers_arg else ""
        input_part = (
            f'-rw_timeout 15000000 '
            f'{headers_part}'
            f'{hls_opts}'
            f'-protocol_whitelist "file,http,https,tcp,tls,crypto" '
            f'-fflags +genpts+discardcorrupt -err_detect ignore_err -ignore_unknown '
            f'-i {shlex.quote(ffmpeg_input_url)} '
        )

    base_cmd = (
        f'ffmpeg -y -hide_banner -nostdin -loglevel error '
        f'{input_part}'
        f'-map "0:v:0?" -map "0:a:0?" -sn -dn '
    )
    if want_mp4:
        container_tail = f'-movflags +faststart -f mp4 {shlex.quote(output_path)}'
    elif want_mkv:
        container_tail = f'-f matroska {shlex.quote(output_path)}'
    else:
        container_tail = shlex.quote(output_path)
    out_tail = f'-avoid_negative_ts make_zero -max_muxing_queue_size 4096 {container_tail}'
    # 1) Fast stream copy (mp4 muxer auto-inserts aac_adtstoasc when needed, but
    #    malformed ADTS frames can make that bsf fail with -22).
    # 2) Copy video + transcode only audio (fixes broken AAC headers/extradata).
    # 3) Drop undecodable audio fast (copy).
    # 4) Timestamp-normalized paths for corrupt E1-style PTS/DTS: dts2pts
    #    stream-copy fast path, then setpts/asetpts re-encode fallbacks.
    stop_event = asyncio.Event()
    watcher = None
    if progress_cb:
        watcher = asyncio.create_task(
            _monitor_dir_growth(save_dir, video_name, time.time(), progress_cb, stop_event)
        )
    errors: list[str] = []
    try:
        if is_local_input:
            if served_manifest:
                fps, sr, acodec = await _probe_clock_params(
                    ffmpeg_input_url, local_input=False, headers_arg=headers_arg
                )
            else:
                fps, sr, acodec = await _probe_clock_params(stream_url_str, local_input=True)
        else:
            fps = sr = acodec = ""
        attempts = _build_mp4_attempts(fps, sr, acodec)
        expected_dur = _local_manifest_duration(stream_url_str)
        for label, codec_args in attempts:
            try:
                if os.path.exists(output_path):
                    os.remove(output_path)
            except Exception:
                pass
            cmd = f"{base_cmd}{codec_args} {out_tail}"
            rc, err = await _exec_ffmpeg_cmd(cmd)
            if rc == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                out_dur = await _probe_duration_sec(output_path)
                dur_ok, dur_reason = _output_duration_ok(out_dur, expected_dur)
                if not dur_ok:
                    errors.append(f"[{label}] {dur_reason}")
                    LOGGER.warning(
                        f"[ffmpeg-hls:{label}] Rejected bad output -> {dur_reason}"
                    )
                    try:
                        os.remove(output_path)
                    except Exception:
                        pass
                    continue
                if expected_dur > 0 and not await _probe_has_video_stream(output_path):
                    errors.append(f"[{label}] missing video stream in output")
                    LOGGER.warning(
                        f"[ffmpeg-hls:{label}] Rejected bad output -> missing video stream"
                    )
                    try:
                        os.remove(output_path)
                    except Exception:
                        pass
                    continue
                if label != "copy":
                    LOGGER.info(
                        f"[ffmpeg-hls:{label}] OK (fallback after {len(errors)} failed "
                        f"attempt(s), dur={out_dur:.1f}s)" if out_dur is not None
                        else f"[ffmpeg-hls:{label}] OK (fallback after {len(errors)} failed attempt(s))"
                    )
                if label.startswith("video-only"):
                    LOGGER.warning(
                        f"[ffmpeg-hls:{label}] Audio could not be decoded; saved video-only "
                        f"output: {os.path.basename(output_path)}"
                    )
                return True, ""
            tail = _ffmpeg_err_tail(err)
            errors.append(f"[{label}] {tail or f'ffmpeg exit {rc}'}")
            LOGGER.warning(
                f"[ffmpeg-hls:{label}] Failed ({rc}) -> {tail or 'no stderr'}"
            )
            try:
                if os.path.exists(output_path):
                    os.remove(output_path)
            except Exception:
                pass
            if _is_permanent_http_error_text(tail) or "timed out after" in tail.lower():
                LOGGER.warning(
                    f"[ffmpeg-hls] Permanent HTTP/timeout error on '{label}' -> skipping remaining fallback attempts"
                )
                break
    finally:
        stop_event.set()
        if watcher is not None:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass
        if manifest_server is not None:
            await manifest_server.close()
    return False, " || ".join(errors)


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


_PLAYER_HOSTS = (
    "https://appx-play.classx.co.in",
    "https://appx-play.akamai.net.in",
    "https://appx-play.appx.co.in",
)
_OBF_TS_EXTS = ("tsa", "tsb", "tsc", "tsd", "tse", "cssa", "cssb", "cssc", "cssd", "csse")


def _derive_player_key_bytes(datetime_str: str, token: str) -> bytes:
    """Derive the 16/24/32-byte player key from page datetime + video_player_token."""
    dt = str(datetime_str or "").strip()
    if len(dt) < 4 or not token:
        return b""
    try:
        n = dt[-4:]
        start = int(n[0])
        end = int(n[1:3])
        mode = int(n[3])
    except Exception:
        return b""
    digest = hashlib.sha256((dt + str(token)[start:end]).encode("utf-8")).digest()
    if mode == 6:
        return digest[:16]
    if mode == 7:
        return digest[:24]
    return digest


def _decrypt_player_kstr(kstr_b64: str, datetime_str: str, token: str, ivb6_b64: str) -> bytes:
    """Decrypt player `kstr` (AES-CBC) -> base64 HLS key -> 16 raw AES key bytes."""
    try:
        key_enc = base64.b64decode(str(kstr_b64 or "").strip(), validate=True)
        iv = base64.b64decode(str(ivb6_b64 or "").strip())
        derive_key = _derive_player_key_bytes(datetime_str, token)
        if len(key_enc) < 16 or len(key_enc) % 16 != 0 or len(iv) != 16 or not derive_key:
            return b""
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import unpad

        pt = AES.new(derive_key, AES.MODE_CBC, iv).decrypt(key_enc)
        try:
            pt = unpad(pt, 16)
        except Exception:
            pass
        for cand in (pt, pt.strip()):
            try:
                raw_key = base64.b64decode(cand.strip(), validate=True)
                if len(raw_key) == 16:
                    return raw_key
            except Exception:
                continue
        return b""
    except Exception:
        return b""


def _parse_player_page_data(page_html: str) -> tuple[str, str, list[dict]]:
    """Extract datetime, ivb6 and per-quality {kstr,url,quality} entries from combined-img-player HTML."""
    if not page_html:
        return "", "", []
    txt = _html_lib.unescape(page_html)
    # Next.js flight payload usually has JSON escaped inside JS strings: \"kstr\":\"...\".
    txt = re.sub(r'\\+"', '"', txt)
    txt = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), txt)
    txt = txt.replace("\\/", "/")

    m_iv = re.search(r'"ivb6"\s*:\s*"([^"]+)"', txt) or re.search(r'\bivb6\b\s*[:=]\s*["\']([^"\']+)', txt)
    ivb6 = m_iv.group(1).strip() if m_iv else ""
    m_dt = (
        re.search(r'"(?:date.?time)"\s*:\s*"?(\d{10,16})"?', txt, re.I)
        or re.search(r'\bdate.?time\b\s*[:=]\s*["\']?(\d{10,16})', txt, re.I)
    )
    datetime_str = m_dt.group(1).strip() if m_dt else ""

    entries: list[dict] = []
    seen: set[tuple[str, str]] = set()
    text_norm = txt
    for m in re.finditer(r'"kstr"\s*:\s*"([^"]+)"', text_norm):
        kstr = m.group(1).strip()
        if not kstr:
            continue
        # Prefer the JSON object that owns this kstr. Entries may carry huge
        # fields (e.g. jstr) before/after kstr, so a fixed backward window can
        # land in the previous entry and pick the wrong quality/path.
        obj_start = text_norm.rfind("{", 0, m.start())
        obj_end = text_norm.find("}", m.end())
        obj = (
            text_norm[obj_start:obj_end + 1]
            if 0 <= obj_start < m.start() and obj_end > m.end()
            else ""
        )
        ctx = obj or text_norm[max(0, m.start() - 1800):m.start()]
        url = ""
        url_matches = list(re.finditer(r'"(?:url|path)"\s*:\s*"([^"]+)"', ctx))
        if url_matches:
            url = url_matches[-1].group(1).strip()
        quality = ""
        probes = (url, obj) if obj else (url, ctx[-500:])
        for probe in probes:
            if not probe:
                continue
            mq = (
                re.search(r"(?:quality=|[?&]q=)(\d{3,4}p?)", probe, re.I)
                or re.search(r'"(?:quality|resolution|label|bitrate)"\s*:\s*"([^"]*?\d{3,4}p?)"', probe, re.I)
                or re.search(r"/(\d{3,4})p(?:/|$|&)", probe, re.I)
            )
            if mq:
                quality = mq.group(1).strip().lower()
                qm = re.search(r"(\d{3,4})p?", quality)
                if qm:
                    quality = f"{qm.group(1)}p"
                    break
        sig = (kstr, url)
        if sig in seen:
            continue
        seen.add(sig)
        entries.append({"kstr": kstr, "url": url, "quality": quality})
    return datetime_str, ivb6, entries


async def resolve_player_hls_key(
    player_token: str,
    stream_url: str = "",
    resolution: str = "best",
) -> str:
    """Fetch combined-img-player page and resolve the real HLS AES key from `kstr`.

    Returns base64-encoded 16-byte key (accepted by `_decode_hls_key_bytes`) or "".
    """
    token = str(player_token or "").strip()
    if not token:
        return ""
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    stream_q = ""
    m_sq = re.search(r"/(\d{3,4})p/", str(stream_url or ""), re.I)
    if m_sq:
        stream_q = f"{m_sq.group(1)}p"
    res_q = str(resolution or "").lower().rstrip("p").strip()
    if res_q.isdigit():
        res_q = f"{res_q}p"

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    # Short per-host timeout + one retry round with a short backoff so a temporary
    # network blip does not leave the stream without its player HLS key.
    timeout = aiohttp.ClientTimeout(total=12, connect=6)
    max_attempts = 2
    retry_backoff = 2.0
    token_expired = False
    for attempt in range(max_attempts):
        if attempt:
            LOGGER.info(f"[PlayerHLSKey] retrying player page fetch (attempt {attempt + 1}/{max_attempts})")
            await asyncio.sleep(retry_backoff * attempt)
        try:
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=ssl_ctx), timeout=timeout) as session:
                for host in _PLAYER_HOSTS:
                    url = f"{host}/combined-img-player?isMobile=true&debug=true&token={quote(token)}"
                    headers = {
                        "User-Agent": ua,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Referer": f"{host}/",
                        "Origin": host,
                    }
                    try:
                        async with session.get(url, headers=headers, allow_redirects=True) as r:
                            if r.status != 200:
                                continue
                            page = await r.text(errors="ignore")
                    except Exception:
                        continue
                    dt, ivb6, entries = _parse_player_page_data(page)
                    if not entries or not dt or not ivb6:
                        page_low = page.lower()
                        if "token expired" in page_low or "expired token" in page_low:
                            LOGGER.warning("[PlayerHLSKey] combined-img-player token expired before page could be read")
                            token_expired = True
                            break
                        if "expired" in page_low:
                            LOGGER.warning("[PlayerHLSKey] combined-img-player page looked expired before it could be read")
                        continue

                    def _score(entry: dict) -> int:
                        q = str(entry.get("quality") or "").lower()
                        score = 0
                        if stream_q and q == stream_q:
                            score += 4
                        if res_q and q == res_q:
                            score += 2
                        entry_url = str(entry.get("url") or "").lower()
                        if stream_q and stream_q in entry_url:
                            score += 2
                        return score

                    for entry in sorted(entries, key=_score, reverse=True):
                        raw_key = _decrypt_player_kstr(entry.get("kstr", ""), dt, token, ivb6)
                        if len(raw_key) == 16:
                            LOGGER.info(
                                f"[PlayerHLSKey] Resolved HLS key from kstr "
                                f"(quality={entry.get('quality') or '?'}, entries={len(entries)})"
                            )
                            return base64.b64encode(raw_key).decode("ascii")
        except Exception as e:
            LOGGER.debug(f"[PlayerHLSKey] resolve attempt {attempt + 1} failed: {e}")
        if token_expired:
            break
    LOGGER.warning(f"[PlayerHLSKey] player key not resolved after {max_attempts} attempt(s) (network/page issue)")
    return ""


def _playlist_segment_extensions(playlist_text: str) -> set[str]:
    exts: set[str] = set()
    for ln in str(playlist_text or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        ext = os.path.splitext(urlparse(s).path)[1].lower().lstrip(".")
        if ext:
            exts.add(ext)
    return exts


_OBF_LAYER_TRANSFORMS = {
    "a": lambda cp: cp - 20,
    "b": lambda cp: (cp >> 3) ^ 42,
    "c": lambda cp: cp - 10,
    "d": lambda cp: cp >> 2,
    "e": lambda cp: (cp ^ 42) >> 3,
}


def _build_obf_byte_tables():
    """Precompute C-speed bytes.translate tables for the five player.js layers."""
    shift_tables: dict[str, bytes] = {}
    for layer, delta, lo, hi in (("a", 20, 0x3F, 0x8E), ("c", 10, 0x35, 0x84)):
        tbl = bytearray(range(256))
        for b in range(lo, hi + 1):
            tbl[b] = b - delta
        shift_tables[layer] = bytes(tbl)

    pair_tables: dict[str, tuple[bytes, bytes]] = {}
    for layer, lead_fn, cont_fn in (
        ("b", lambda x: (x << 3) ^ 40, lambda x: (x >> 3) ^ 2),
        ("d", lambda x: x << 4, lambda x: x >> 2),
        ("e", lambda x: x << 3, lambda x: (x ^ 42) >> 3),
    ):
        lead = bytearray(range(256))
        cont = bytearray(range(256))
        for b in range(0xC0, 0xD0):
            lead[b] = lead_fn(b - 0xC0)
        for b in range(0x80, 0xC0):
            cont[b] = cont_fn(b - 0x80)
        pair_tables[layer] = (bytes(lead), bytes(cont))
    return shift_tables, pair_tables


_OBF_SHIFT_TABLES, _OBF_PAIR_TABLES = _build_obf_byte_tables()
_OBF_ASCII_BYTES = bytes(range(0x80))


def _deobfuscate_ts_segment(raw: bytes, ext: str) -> bytes:
    """Layer-1 deobfuscation for AppX .tsa-.tse / .cssa-.csse segments (matches player.js).

    Uses precomputed byte-translation tables instead of UTF-8 decode + per-char
    Python loops. ~5-20x faster, so segment batches do not starve the event loop
    (Pyrogram heartbeat/ping) on low-CPU Render instances.
    """
    e = str(ext or "").lower().lstrip(".")
    if e.startswith("css") and len(e) == 4:
        layer = e[3]
    elif e.startswith("ts") and len(e) == 3:
        layer = e[2]
    else:
        return raw
    if layer not in _OBF_LAYER_TRANSFORMS:
        return raw
    try:
        # Layers a/c map each character to either one ASCII byte or a 2-byte
        # UTF-8 sequence (C2 80..8E / C2 80..84). Drop the C2 lead byte and
        # translate the rest directly in the byte domain.
        shift_tbl = _OBF_SHIFT_TABLES.get(layer)
        if shift_tbl is not None:
            mapped = raw.translate(shift_tbl, b"\xc2")
            return base64.b64decode(mapped)

        # Layers b/d/e map each base64 char to a (mostly) 2-byte UTF-8 sequence.
        # Reconstruct the 6-bit lead/continuation pieces with two translations
        # and OR them back into the original ASCII base64 stream.
        pair = _OBF_PAIR_TABLES.get(layer)
        if pair is None:
            return raw
        data = raw
        if layer == "b":
            # Only '+' (0x2B) and '/' (0x2F) encode as single bytes 0x08 / 0x28.
            if b"\x08" in data:
                data = data.replace(b"\x08", b"\xc0\x88")
            if b"\x28" in data:
                data = data.replace(b"\x28", b"\xc0\xa8")
        # Other single-byte ASCII values (e.g. newline encoded as 0x28 in
        # layer d) are not part of any 2-byte UTF-8 sequence. Drop them so
        # lead/continuation bytes stay aligned in pairs.
        data = data.translate(None, _OBF_ASCII_BYTES)
        if not data or len(data) % 2:
            return b""
        half = len(data) // 2
        leads = data[0::2].translate(pair[0])
        conts = data[1::2].translate(pair[1])
        mapped = (int.from_bytes(leads, "big") | int.from_bytes(conts, "big")).to_bytes(half, "big")
        return base64.b64decode(mapped)
    except Exception:
        return b""


def _decode_decrypt_segment_to_file(
    raw_seg: bytes,
    ext: str,
    key_bytes: bytes,
    iv_bytes: bytes | None,
    seq_no: int,
    path: str,
) -> None:
    cipher = _deobfuscate_ts_segment(raw_seg, ext) if ext in _OBF_TS_EXTS else raw_seg
    if not cipher:
        raise RuntimeError("segment deobfuscate failed")
    use_iv = iv_bytes if (iv_bytes and len(iv_bytes) == 16) else int(seq_no).to_bytes(16, "big")
    plain = _decrypt_hls_cbc(cipher, key_bytes, use_iv)
    if not plain:
        raise RuntimeError("segment AES decrypt failed")
    with open(path, "wb") as sf:
        sf.write(plain)


def _decrypt_hls_cbc(ciphertext: bytes, key: bytes, iv: bytes) -> bytes:
    if not ciphertext or len(ciphertext) % 16 != 0 or not key or len(iv) != 16:
        return b""
    try:
        from Crypto.Cipher import AES
        return AES.new(key, AES.MODE_CBC, iv).decrypt(ciphertext)
    except Exception:
        return b""


_KEY_MIRROR_HOSTS = (
    "https://transcoded-videos-legacy.classx.co.in",
    "https://appx-transcoded-videos-mcdn.akamai.net.in",
    "https://transcoded-videos-v2.classx.co.in",
    "https://transcoded-videos-v3.classx.co.in",
    "https://transcoded-videos.classx.co.in",
    "https://transcoded-videos-v1.classx.co.in",
)
_HLS_QUALITY_DIRS = ("240p", "360p", "480p", "720p", "1080p")


def _extract_variant_height(url: str, attrs: str = "") -> int:
    m = re.search(r"RESOLUTION=\d+x(\d+)", attrs or "", re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(?<!\d)(\d{3,4})p(?!\d)", url or "", re.I)
    if m:
        return int(m.group(1))
    return 0


def _parse_master_variants(manifest: str, base_u: str, base_q: str, resolution: str = "best") -> list[str]:
    """Return all variant playlist URLs from a master playlist, preferred resolution first."""
    variants: list[tuple[str, int, int]] = []
    pending_attrs = ""
    for ln in manifest.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.upper().startswith("#EXT-X-STREAM-INF"):
            pending_attrs = s
            continue
        if s.startswith("#"):
            continue
        variant_u = urljoin(base_u, s)
        if base_q and "?" not in variant_u:
            variant_u = f"{variant_u}?{base_q}"
        height = _extract_variant_height(variant_u, pending_attrs)
        variants.append((variant_u, height, len(variants)))
        pending_attrs = ""
    if not variants:
        return []
    res_digits = str(resolution or "best").lower().rstrip("p").strip()

    def _rank(item: tuple[str, int, int]):
        _, height, idx = item
        if res_digits.isdigit():
            target = int(res_digits)
            if height == target:
                return (0, 0, idx)
            if height and height < target:
                return (1, target - height, idx)
            if height > target:
                return (2, height - target, idx)
            return (3, idx, 0)
        if height:
            return (0, -height, idx)
        return (1, idx, 0)

    out: list[str] = []
    seen: set[str] = set()
    for variant_u, _, _ in sorted(variants, key=_rank):
        if variant_u not in seen:
            seen.add(variant_u)
            out.append(variant_u)
    return out


def _build_key_candidate_urls(
    abs_key_url: str,
    base_q: str,
    resolution: str = "best",
    include_sibling: bool = True,
) -> tuple[list[str], list[str]]:
    """Build ordered key URL candidates as (exact_path_candidates, fallback_dir_candidates)."""
    parsed_k = urlparse(abs_key_url)
    orig_host = f"{parsed_k.scheme}://{parsed_k.netloc}"
    orig_dir, _, k_file = parsed_k.path.rpartition("/")
    q = parsed_k.query
    signed = "edge-cache-token=" in (base_q or "").lower() or "edge-cache-token=" in (q or "").lower()
    hosts = [orig_host] + [
        mh for mh in _KEY_MIRROR_HOSTS if mh.rstrip("/").lower() != orig_host.rstrip("/").lower()
    ]
    dir_hosts = [orig_host] + [
        mh for mh in ("https://transcoded-videos-legacy.classx.co.in", "https://appx-transcoded-videos-mcdn.akamai.net.in")
        if mh.rstrip("/").lower() != orig_host.rstrip("/").lower()
    ]
    exact: list[str] = []
    fallback: list[str] = []
    seen: set[str] = set()

    def _add(bucket: list[str], u: str):
        if u and u not in seen:
            seen.add(u)
            bucket.append(u)

    def _add_queries(bucket: list[str], host: str, path: str, is_orig: bool):
        if q and is_orig:
            _add(bucket, f"{host}{path}?{q}")
        # Signed edge-cache tokens are scoped to the requested host; do not replay them on mirrors.
        if base_q and (is_orig or not signed):
            _add(bucket, f"{host}{path}?{base_q}")
        _add(bucket, f"{host}{path}")

    _add(exact, abs_key_url)
    # 1. Exact key path: original host then CDN mirrors
    for idx, host in enumerate(hosts):
        _add_queries(exact, host, parsed_k.path, idx == 0)

    if not k_file:
        return exact, fallback

    # 2. Sibling quality folders (higher requested quality first; used only as a fallback)
    sibling_dirs: list[str] = []
    m_qdir = re.match(r"^(.*)/(240p|360p|480p|720p|1080p)$", orig_dir, re.I)
    if include_sibling and m_qdir:
        q_parent = m_qdir.group(1)
        cur_q = m_qdir.group(2).lower()
        for qq in _ordered_quality_list(resolution):
            if qq.lower() != cur_q:
                sibling_dirs.append(f"{q_parent}/{qq}")
        for qq in _HLS_QUALITY_DIRS:
            cand_dir = f"{q_parent}/{qq}"
            if qq.lower() != cur_q and cand_dir not in sibling_dirs:
                sibling_dirs.append(cand_dir)

    # 3. Parent folders (e.g. .../hls-drm-xxx/<key>)
    parent_dirs: list[str] = []
    cur_dir = orig_dir
    for _ in range(3):
        if "/" not in cur_dir:
            break
        cur_dir = cur_dir.rsplit("/", 1)[0]
        if not cur_dir or cur_dir in ("/videos", "/"):
            break
        parent_dirs.append(cur_dir)

    for alt_dir in sibling_dirs + parent_dirs:
        alt_path = f"{alt_dir}/{k_file}"
        for idx, host in enumerate(dir_hosts):
            _add_queries(fallback, host, alt_path, idx == 0)
    return exact, fallback


async def _prepare_hls_manifest(
    stream_url: str,
    headers_dict: dict,
    save_dir: str,
    dec_key: str = "",
    resolution: str = "best",
    header_profiles: list | None = None,
    player_token: str = "",
    player_hls_key: str = "",
    video_name: str = "",
    progress_cb=None,
) -> tuple[str | None, list[str], str]:
    """
    Resolve HLS playlist & AES-128 key for ClassX hls-drm / edge-cache-token streams.
    - Prefers the requested/best quality variant instead of blindly taking the first (often 240p).
    - Falls back across other quality variants when a variant's key file is missing.
    - Resolves missing #EXT-X-KEY files via AppX player page `kstr` (video_player_token).
    - Decrypts obfuscated `.tsa`-.tse segments to local plain `.ts` before ffmpeg.
    - Fast-fails immediately if the #EXT-X-KEY returns 404 across mirrors (avoids 200x ffmpeg retries).
    Returns (local_m3u8_path_or_none, temp_files_to_cleanup, fatal_err_or_empty).
    """
    low_u = stream_url.lower()
    if ".m3u8" not in low_u or not (
        "edge-cache-token=" in low_u or "hls-drm" in low_u or "/drm/" in low_u or "/drm-" in low_u or "drm-hls" in low_u
    ):
        return None, [], ""

    profiles: list[dict] = []
    for prof in [headers_dict] + list(header_profiles or []):
        hd = prof[0] if isinstance(prof, tuple) else prof
        if isinstance(hd, dict) and hd and hd not in profiles:
            profiles.append(hd)
    primary_headers = profiles[0] if profiles else (headers_dict or {})

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    timeout = aiohttp.ClientTimeout(total=10, connect=5)
    cleanup_files: list[str] = []
    budget_deadline = time.monotonic() + 45.0

    def _cleanup_files(files: list[str]):
        for p in files:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass

    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=ssl_ctx), timeout=timeout) as session:
            active_headers = primary_headers

            async def _fetch_text(u: str, headers: dict) -> tuple[int, str]:
                async with session.get(u, headers=headers, allow_redirects=True) as r:
                    return r.status, await r.text(errors="ignore")

            async def _fetch_manifest(u: str) -> tuple[int, str, dict, bool]:
                st, txt, hd_used = 0, "", active_headers
                saw_non_permanent_failure = False
                attempted = 0
                for hd in profiles:
                    attempted += 1
                    try:
                        st, txt = await _fetch_text(u, hd)
                    except Exception:
                        saw_non_permanent_failure = True
                        continue
                    hd_used = hd
                    if st == 200 and "#EXTM3U" in txt:
                        return st, txt, hd, False
                    if st not in (404, 410, 451):
                        saw_non_permanent_failure = True
                all_hard_dead = (
                    attempted > 0
                    and not saw_non_permanent_failure
                    and st in (404, 410, 451)
                )
                return st, txt, hd_used, all_hard_dead

            st, manifest, active_headers, manifest_fatal = await _fetch_manifest(stream_url)
            if st != 200:
                if manifest_fatal:
                    fatal_msg = f"HLS manifest unavailable (HTTP {st})"
                    LOGGER.warning(f"[HLS Manifest Fast-Skip] {fatal_msg} -> {stream_url[:120]}")
                    return None, [], fatal_msg
                if st in (401, 403):
                    LOGGER.info(
                        f"[HLS Manifest Auth Fallback] HTTP {st} -> letting yt-dlp/ffmpeg try alternate headers"
                    )
                return None, [], ""
            if "#EXTM3U" not in manifest:
                return None, [], ""

            stream_q = urlparse(stream_url).query

            def _has_media_segments(pl_text: str) -> bool:
                return any(
                    ln.strip() and not ln.strip().startswith("#")
                    for ln in pl_text.splitlines()
                )

            async def _collect_media_playlists(
                pl_text: str, pl_url: str, pl_q: str, depth: int = 0
            ) -> list[tuple[str, str, str]]:
                nonlocal active_headers
                found: list[tuple[str, str, str]] = []
                if "#EXT-X-STREAM-INF" not in pl_text:
                    if _has_media_segments(pl_text):
                        found.append((pl_url, pl_text, pl_q))
                    return found
                if depth >= 2:
                    return found
                for variant_u in _parse_master_variants(
                    pl_text, pl_url, pl_q, resolution=resolution
                )[:8]:
                    vst, vtext, v_headers, _ = await _fetch_manifest(variant_u)
                    if vst != 200 or "#EXTM3U" not in vtext:
                        continue
                    active_headers = v_headers
                    vq = urlparse(variant_u).query or pl_q
                    found.extend(
                        await _collect_media_playlists(vtext, variant_u, vq, depth + 1)
                    )
                    if len(found) >= 8:
                        break
                return found

            playlists: list[tuple[str, str, str]] = await _collect_media_playlists(
                manifest, stream_url, stream_q
            )

            if not playlists:
                return None, [], ""

            k_statuses: list[str] = []
            failed_hosts: set[str] = set()
            tried_key_requests: set[tuple[str, int]] = set()
            key_request_count = 0
            max_key_requests = 160
            last_key_url = ""
            last_kst = 0
            player_key_bytes = _decode_hls_key_bytes(player_hls_key)
            player_key_attempted = False

            def _note_status(u: str, status: int):
                nonlocal last_kst
                last_kst = status
                lbl = f"{urlparse(u).netloc.split('.')[0]}:{status}"
                if lbl not in k_statuses and len(k_statuses) < 8:
                    k_statuses.append(lbl)

            async def _request_key(key_url: str, hd: dict) -> tuple[bytes, bool, bool]:
                """Returns (key_bytes, fatal_token_expired, host_network_failed)."""
                try:
                    async with session.get(key_url, headers=hd, allow_redirects=True) as kr:
                        _note_status(key_url, kr.status)
                        if kr.status == 200:
                            data = await kr.read()
                            # Some edge authorization failures are returned as HTTP 200 HTML.
                            # Detect the public error text without storing/logging response bodies.
                            body_hint = data[:4096].decode("utf-8", errors="ignore").lower()
                            if "token expired" in body_hint or "expired token" in body_hint:
                                return b"", True, False
                            if 8 <= len(data) <= 128:
                                return data, False, False
                        elif kr.status in (401, 403):
                            data = await kr.content.read(4096)
                            body_hint = data.decode("utf-8", errors="ignore").lower()
                            if "token expired" in body_hint or "expired token" in body_hint:
                                return b"", True, False
                        return b"", False, False
                except Exception:
                    return b"", False, True

            async def _try_key_candidates(urls: list[str], header_options: list[dict]) -> tuple[bytes, bool]:
                nonlocal key_request_count
                for kc in urls:
                    if time.monotonic() > budget_deadline or key_request_count >= max_key_requests:
                        break
                    kh = f"{urlparse(kc).scheme}://{urlparse(kc).netloc}"
                    if kh in failed_hosts:
                        continue
                    for hd in header_options:
                        req_sig = (kc, id(hd))
                        if req_sig in tried_key_requests:
                            continue
                        tried_key_requests.add(req_sig)
                        key_request_count += 1
                        data, fatal, host_fail = await _request_key(kc, hd)
                        if host_fail:
                            failed_hosts.add(kh)
                            break
                        if fatal:
                            return b"", True
                        if data:
                            return data, False
                return b"", False

            async def _resolve_key_for_uri(abs_key_url: str, base_q: str, allow_sibling: bool) -> tuple[bytes, bool]:
                """Return (key_bytes, fatal_token_expired)."""
                nonlocal last_key_url
                last_key_url = abs_key_url
                exact, fallback = _build_key_candidate_urls(
                    abs_key_url, base_q, resolution=resolution, include_sibling=allow_sibling
                )
                data, fatal = await _try_key_candidates(exact, [active_headers])
                if not data and not fatal:
                    alt_headers = [hd for hd in profiles if hd != active_headers][:3]
                    if alt_headers:
                        data, fatal = await _try_key_candidates(exact[:6], alt_headers)
                if not data and not fatal:
                    data, fatal = await _try_key_candidates(fallback, [active_headers])
                return data, fatal

            async def _build_decrypted_local_manifest(
                base_u: str,
                vtext: str,
                base_q: str,
                key_map: dict[str, bytes],
                default_key: bytes,
                headers_used: dict,
            ) -> tuple[str | None, str]:
                """Download .tsa-.tse obfuscated segments, decode + AES-CBC decrypt to local .ts files."""
                specs: list[tuple[str, bytes, bytes | None, int]] = []
                cur_key = default_key or b""
                cur_iv: bytes | None = None
                seq = 0
                for ln in vtext.splitlines():
                    s = ln.strip()
                    if not s:
                        continue
                    up = s.upper()
                    if up.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                        try:
                            seq = int(s.split(":", 1)[1].strip())
                        except Exception:
                            pass
                        continue
                    if up.startswith("#EXT-X-KEY"):
                        m_method = re.search(r"METHOD=([^,\s]+)", s, re.I)
                        method = (m_method.group(1) if m_method else "AES-128").upper()
                        if method == "NONE":
                            cur_key = b""
                            cur_iv = None
                            continue
                        m_uri = re.search(r'URI="([^"]+)"', s)
                        raw_uri = m_uri.group(1).strip() if m_uri else ""
                        cur_key = key_map.get(raw_uri) or (
                            next(iter(key_map.values())) if len(key_map) == 1 else (default_key or b"")
                        )
                        m_iv = re.search(r"IV=0x([0-9a-fA-F]+)", s)
                        if m_iv:
                            try:
                                cur_iv = bytes.fromhex(m_iv.group(1).zfill(32)[-32:])
                            except Exception:
                                cur_iv = None
                        else:
                            cur_iv = None
                        continue
                    if s.startswith("#"):
                        continue
                    seg_u = _propagate_base_query(urljoin(base_u, s), base_u, base_q)
                    specs.append((seg_u, cur_key, cur_iv, seq))
                    seq += 1

                if not specs:
                    return None, "no media segments found"

                safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(video_name or "video")).strip("._")[:80] or "video"
                tag = f"{int(time.time() * 1000)}_{abs(hash(base_u)) % 100000}"
                os.makedirs(save_dir, exist_ok=True)
                local_paths = [
                    os.path.join(save_dir, f"{safe_name}.hlsseg_{tag}_{idx:05d}.ts")
                    for idx in range(len(specs))
                ]
                loop = asyncio.get_running_loop()
                sem = asyncio.Semaphore(8)
                hd_options = [headers_used] + [hd for hd in profiles if hd != headers_used][:2]

                async def _fetch_decrypt_one(spec: tuple[str, bytes, bytes | None, int], path: str):
                    seg_url, key_bytes, iv_bytes, seq_no = spec
                    ext = os.path.splitext(urlparse(seg_url).path)[1].lower().lstrip(".")
                    if len(key_bytes) != 16:
                        raise RuntimeError("HLS key unavailable")
                    last_exc: Exception | None = None
                    for attempt in range(3):
                        try:
                            hd = hd_options[attempt % len(hd_options)]
                            async with sem:
                                async with session.get(
                                    seg_url,
                                    headers=hd,
                                    timeout=aiohttp.ClientTimeout(total=90, sock_read=40),
                                ) as sr:
                                    st_seg = sr.status
                                    raw_seg = await sr.read()
                            if st_seg != 200 or not raw_seg:
                                raise RuntimeError(f"segment HTTP {st_seg}")
                            await loop.run_in_executor(
                                _HLS_DECRYPT_EXECUTOR,
                                _decode_decrypt_segment_to_file,
                                raw_seg,
                                ext,
                                key_bytes,
                                iv_bytes,
                                seq_no,
                                path,
                            )
                            return
                        except Exception as ex:
                            last_exc = ex
                            await asyncio.sleep(0.5 * (attempt + 1))
                    raise RuntimeError(str(last_exc) or "segment download failed")

                stop_ev = asyncio.Event()
                mon_task = None
                if progress_cb and video_name:
                    mon_task = asyncio.create_task(
                        _monitor_dir_growth(save_dir, safe_name, time.time(), progress_cb, stop_ev)
                    )
                seg_tasks = [
                    asyncio.create_task(_fetch_decrypt_one(spec, path))
                    for spec, path in zip(specs, local_paths)
                ]
                try:
                    await asyncio.gather(*seg_tasks)
                except Exception as seg_ex:
                    for t in seg_tasks:
                        if not t.done():
                            t.cancel()
                    try:
                        results = await asyncio.gather(*seg_tasks, return_exceptions=True)
                        for res in results:
                            if isinstance(res, Exception) and not isinstance(res, asyncio.CancelledError):
                                LOGGER.debug(f"[HLS Segment Task] {res}")
                    except Exception:
                        pass
                    stop_ev.set()
                    if mon_task:
                        try:
                            await mon_task
                        except Exception:
                            pass
                    _cleanup_files(local_paths)
                    LOGGER.warning(f"[HLS Segment Decrypt Failed] {base_u.rsplit('/', 1)[-1]} -> {seg_ex}")
                    return None, f"segment decrypt failed: {seg_ex}"
                stop_ev.set()
                if mon_task:
                    try:
                        await mon_task
                    except Exception:
                        pass

                out_lines = ["#EXTM3U"]
                idx = 0
                for ln in vtext.splitlines():
                    s = ln.strip()
                    if not s:
                        continue
                    up = s.upper()
                    if up.startswith("#EXTM3U") or up.startswith("#EXT-X-KEY") or up.startswith("#EXT-X-BYTERANGE") or up.startswith("#EXT-X-MAP"):
                        continue
                    if s.startswith("#"):
                        out_lines.append(s)
                    else:
                        if idx < len(local_paths):
                            out_lines.append(os.path.basename(local_paths[idx]))
                            idx += 1
                if not any(ln.strip().upper().startswith("#EXT-X-ENDLIST") for ln in out_lines):
                    out_lines.append("#EXT-X-ENDLIST")
                m3u8_path = os.path.join(save_dir, f".hls_manifest_{tag}.m3u8")
                with open(m3u8_path, "w", encoding="utf-8") as mf:
                    mf.write("\n".join(out_lines) + "\n")
                cleanup_files.extend(local_paths)
                cleanup_files.append(m3u8_path)
                LOGGER.info(
                    f"[HLS Obfuscated Segments Decrypted] count={len(local_paths)} "
                    f"ext={','.join(sorted(_playlist_segment_extensions(vtext)))}"
                )
                return m3u8_path, ""

            async def _process_variant(
                base_u: str, vtext: str, base_q: str, allow_sibling: bool
            ) -> tuple[str | None, str]:
                nonlocal player_key_bytes, player_key_attempted
                key_lines = [
                    ln.strip() for ln in vtext.splitlines()
                    if ln.strip().upper().startswith("#EXT-X-KEY")
                ]
                key_fname_by_uri: dict[str, str] = {}
                key_bytes_by_uri: dict[str, bytes] = {}
                variant_key_files: list[str] = []
                variant_ok = True
                variant_had_key = False

                for ln in key_lines:
                    m_method = re.search(r"METHOD=([^,\s]+)", ln, re.I)
                    method = (m_method.group(1) if m_method else "AES-128").upper()
                    if method == "NONE":
                        continue
                    m_uri = re.search(r'URI="([^"]+)"', ln)
                    if not m_uri:
                        continue
                    variant_had_key = True
                    raw_key_uri = m_uri.group(1).strip()
                    if raw_key_uri in key_fname_by_uri:
                        continue
                    key_bytes = b""
                    fatal = False
                    # Prefer player-page kstr key when available; CDN key files are often missing for hls-drm.
                    if player_key_bytes:
                        key_bytes = player_key_bytes
                    elif player_token and not player_key_attempted:
                        player_key_attempted = True
                        dyn_key_b64 = await resolve_player_hls_key(player_token, base_u, resolution)
                        if dyn_key_b64:
                            player_key_bytes = _decode_hls_key_bytes(dyn_key_b64)
                            key_bytes = player_key_bytes
                    if not key_bytes:
                        abs_key_url = urljoin(base_u, raw_key_uri)
                        key_bytes, fatal = await _resolve_key_for_uri(abs_key_url, base_q, allow_sibling)
                    if fatal:
                        return None, "ClassX playback authorization expired (key endpoint returned Token Expired)"
                    if not key_bytes and dec_key:
                        key_bytes = _decode_hls_key_bytes(dec_key)
                    if not key_bytes:
                        variant_ok = False
                        continue
                    key_bytes_by_uri[raw_key_uri] = key_bytes
                    tag = f"{int(time.time() * 1000)}_{abs(hash(base_u)) % 100000}_{len(cleanup_files)}"
                    key_fname = f".hls_key_{tag}.bin"
                    os.makedirs(save_dir, exist_ok=True)
                    key_path = os.path.join(save_dir, key_fname)
                    with open(key_path, "wb") as kf:
                        kf.write(key_bytes)
                    cleanup_files.append(key_path)
                    variant_key_files.append(key_path)
                    key_fname_by_uri[raw_key_uri] = key_fname

                if variant_had_key and not variant_ok:
                    # This variant's own key is unavailable; clean partial key files and try next variant.
                    _cleanup_files(variant_key_files)
                    for p in variant_key_files:
                        if p in cleanup_files:
                            cleanup_files.remove(p)
                    LOGGER.warning(
                        f"[HLS Variant Key Missing] {base_u.rsplit('/', 1)[-1]} "
                        f"(sibling_keys={'on' if allow_sibling else 'off'}) -> trying next variant"
                    )
                    return None, ""

                seg_exts = _playlist_segment_extensions(vtext)
                if any(ext in _OBF_TS_EXTS for ext in seg_exts):
                    if not player_key_bytes and player_token and not player_key_attempted:
                        player_key_attempted = True
                        dyn_key_b64 = await resolve_player_hls_key(player_token, base_u, resolution)
                        if dyn_key_b64:
                            player_key_bytes = _decode_hls_key_bytes(dyn_key_b64)
                    default_key = player_key_bytes or (next(iter(key_bytes_by_uri.values())) if len(key_bytes_by_uri) == 1 else b"")
                    if not key_bytes_by_uri and default_key:
                        key_bytes_by_uri = {"": default_key}
                    m3u8_path, seg_err = await _build_decrypted_local_manifest(
                        base_u, vtext, base_q, key_bytes_by_uri, default_key, active_headers
                    )
                    if m3u8_path:
                        return m3u8_path, ""
                    _cleanup_files(variant_key_files)
                    for p in variant_key_files:
                        if p in cleanup_files:
                            cleanup_files.remove(p)
                    LOGGER.warning(
                        f"[HLS Variant Segment Decrypt Failed] {base_u.rsplit('/', 1)[-1]} -> {seg_err}; trying next variant"
                    )
                    return None, ""

                rewritten_lines = []
                has_media_segment = False
                for ln in vtext.splitlines():
                    s = ln.strip()
                    if s.upper().startswith("#EXT-X-KEY") and 'URI="' in s:
                        m_uri = re.search(r'URI="([^"]+)"', s)
                        raw_uri = m_uri.group(1).strip() if m_uri else ""
                        if raw_uri in key_fname_by_uri:
                            rewritten_lines.append(
                                re.sub(r'URI="[^"]+"', f'URI="{key_fname_by_uri[raw_uri]}"', s, count=1)
                            )
                        else:
                            rewritten_lines.append(ln)
                    elif s.upper().startswith("#EXT-X-MAP") and 'URI="' in s:
                        m_map = re.search(r'URI="([^"]+)"', s)
                        raw_map = m_map.group(1).strip() if m_map else ""
                        if raw_map:
                            map_u = _propagate_base_query(urljoin(base_u, raw_map), base_u, base_q)
                            rewritten_lines.append(
                                re.sub(r'URI="[^"]+"', lambda _m, u=map_u: f'URI="{u}"', s, count=1)
                            )
                        else:
                            rewritten_lines.append(ln)
                    elif s and not s.startswith("#"):
                        has_media_segment = True
                        seg_u = _propagate_base_query(urljoin(base_u, s), base_u, base_q)
                        rewritten_lines.append(seg_u)
                    else:
                        rewritten_lines.append(ln)

                if not has_media_segment:
                    return None, ""

                tag = f"{int(time.time() * 1000)}_{abs(hash(base_u)) % 100000}"
                m3u8_path = os.path.join(save_dir, f".hls_manifest_{tag}.m3u8")
                with open(m3u8_path, "w", encoding="utf-8") as mf:
                    mf.write("\n".join(rewritten_lines) + "\n")
                cleanup_files.append(m3u8_path)
                return m3u8_path, ""

            # Phase A: resolve each variant using its own key path/parents only.
            # Phase B: if nothing worked, retry variants allowing sibling-quality key folders.
            for allow_sibling in (False, True):
                for base_u, vtext, base_q in playlists:
                    m3u8_path, fatal_msg = await _process_variant(base_u, vtext, base_q, allow_sibling)
                    if fatal_msg:
                        _cleanup_files(cleanup_files)
                        return None, [], fatal_msg
                    if m3u8_path:
                        LOGGER.info(
                            f"[HLS Key Resolved] variants={len(playlists)} "
                            f"keys={len([f for f in cleanup_files if '.hls_key_' in f])} -> local manifest ready"
                        )
                        return m3u8_path, cleanup_files, ""
                    if time.monotonic() > budget_deadline:
                        break

            key_line = next(
                (ln.strip() for ln in playlists[0][1].splitlines() if ln.strip().startswith("#EXT-X-KEY:")), ""
            )
            if key_line:
                LOGGER.warning(f"[HLS Key Tag] {key_line[:160]}")
            st_summary = ",".join(k_statuses) if k_statuses else f"HTTP {last_kst}"
            return None, [], f"HLS key missing ({st_summary}) at {last_key_url}"
    except Exception as he:
        _cleanup_files(cleanup_files)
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
    header_profiles: list | None = None,
    player_token: str = "",
    player_hls_key: str = "",
) -> tuple[str | None, str]:
    """Run Stage 1 (yt-dlp 16x) then Stage 2 (ffmpeg HLS) across verified candidate hits."""

    def _flat(raw: str, limit: int = 1800) -> str:
        return " | ".join(str(raw or "").split())[-limit:]

    async def _finalize_output(src_path: str, label: str) -> tuple[str | None, str]:
        final_path = src_path
        remux_err = ""
        if str(output_path).lower().endswith(".mp4"):
            final_path, remux_err = await _ensure_mp4_output(src_path, output_path)
            if remux_err:
                LOGGER.warning(f"[{label}] MP4 finalize warning -> {_flat(remux_err, 500)}")
        if not final_path or not os.path.exists(final_path) or os.path.getsize(final_path) <= 0:
            return None, remux_err or "Output finalize failed"
        LOGGER.info(
            f"[{label}] Downloaded: {video_name} "
            f"({os.path.getsize(final_path)} bytes, {os.path.splitext(final_path)[1] or '.mkv'})"
        )
        return final_path, ""

    last_err = ""
    hls_checked: list[tuple[str, dict, str, str]] = []
    for cand, h_dict, h_str, ref in verified_hits[:4]:
        local_m3u8, tmp_hls_files, key_fatal = await _prepare_hls_manifest(
            cand, h_dict, save_dir, dec_key=dec_key, resolution=resolution, header_profiles=header_profiles,
            player_token=player_token, player_hls_key=player_hls_key,
            video_name=video_name, progress_cb=progress_cb,
        )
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
                    done_path, fin_err = await _finalize_output(output_path, "ffmpeg-hls-resolved")
                    if done_path:
                        return done_path, ""
                    last_err = fin_err
                    LOGGER.warning(f"[ffmpeg-hls-resolved] Finalize failed on {cand[:85]} -> {_flat(fin_err, 800)}")
                else:
                    last_err = err
                    LOGGER.warning(f"[ffmpeg-hls-resolved] Failed on {cand[:85]} -> {_flat(err)}")
            finally:
                for p in tmp_hls_files:
                    try:
                        if os.path.exists(p):
                            os.remove(p)
                    except Exception:
                        pass
            continue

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
            done_path, fin_err = await _finalize_output(found, "yt-dlp-16x")
            if done_path:
                return done_path, ""
            last_err = fin_err
            continue
        last_err = err
        LOGGER.warning(f"[yt-dlp-16x] Fallback triggered on {cand[:85]} -> {_flat(err)}")
        if _is_hard_dead_http_error_text(err) or _is_cmd_timeout_text(err):
            LOGGER.warning(
                f"[Dead Candidate Fast-Skip] yt-dlp hard-dead/timeout error on {cand[:85]} -> skipping ffmpeg fallback"
            )
            continue
        hls_checked.append((cand, h_dict, h_str, ref))

    if not is_yt:
        for cand, h_dict, h_str, ref in hls_checked[:4]:
            ok, err = await _run_ffmpeg_hls(
                cand, save_dir, video_name, output_path, h_str, progress_cb=progress_cb
            )
            if ok:
                if dec_key and cand.split("?")[0].lower().endswith((".mp4", ".mkv", ".webm")):
                    _xor_decrypt_video_file(output_path, dec_key)
                done_path, fin_err = await _finalize_output(output_path, "ffmpeg-hls")
                if done_path:
                    return done_path, ""
                last_err = fin_err
                continue
            last_err = err
            LOGGER.warning(f"[ffmpeg-hls] Fallback failed on {cand[:85]} -> {_flat(err)}")
    return None, last_err


def _format_short_dl_error(raw_err: str) -> str:
    """Turn raw downloader error text into a concise, token-free alert reason."""
    txt = " ".join(str(raw_err or "").split()).strip()
    if not txt:
        return ""
    low = txt.lower()
    if "hls key missing" in low:
        return txt[:200]
    if "this video is drm protected" in low or "drm protected" in low:
        return "DRM protected stream (no direct playable URL)"
    if "only web-player wrapper" in low:
        return "Only web-player wrapper URL (no direct stream)"
    m_http = re.search(r"http(?:\s+error)?\s*(4\d{2}|5\d{2})", txt, re.I)
    if m_http:
        code = m_http.group(1)
        labels = {
            "401": "Unauthorized",
            "403": "Forbidden",
            "404": "Not Found",
            "410": "Gone",
            "429": "Rate Limited",
            "500": "Server Error",
            "502": "Bad Gateway",
            "503": "Unavailable",
            "504": "Gateway Timeout",
        }
        suffix = f" {labels[code]}" if code in labels else ""
        return f"HTTP {code}{suffix}"
    # Strip query strings (signed tokens) and noisy ffmpeg context/pointer prefixes.
    cleaned = re.sub(r"\?[^\s]+", "", txt)
    cleaned = re.sub(r"\[[^\]]{1,70}@\s*0x[0-9a-fA-F]+\]\s*", "", cleaned).strip()
    # ffmpeg fallback chains look like: [copy] err || [audio-aac] err || [reencode] err
    attempt_labels = "|".join(re.escape(lbl) for lbl in _FFMPEG_MP4_ATTEMPT_LABELS)
    parts = re.split(rf"\s*\|\|\s*(?=\[(?:{attempt_labels})\])", cleaned)
    if len(parts) > 1:
        detail = parts[-1]
    else:
        detail = cleaned
    # Warnings like "Picture timing SEI payload too large" start the log; the
    # actual mux/decode failure is at the end, so keep the tail.
    return detail[-220:].strip()


def _url_dedup_sig(u: str) -> str:
    """Normalize a stream URL to (host, path) so duplicate mirrors with different query tokens run only once."""
    lu = str(u or "").strip()
    if "youtube.com" in lu.lower() or "youtu.be" in lu.lower():
        return lu
    try:
        p = urlparse(lu)
        return f"{p.netloc.lower()}{p.path}" if p.netloc else lu.split("?", 1)[0]
    except Exception:
        return lu.split("?", 1)[0]


async def download_video(
    url,
    name,
    save_dir,
    credit=None,
    progress_cb=None,
    resolution="best",
    api_base="",
    cookie="",
    error_out: dict | None = None,
    player_token="",
    player_hls_key="",
):
    try:
        video_name = await sanitize_name(name)
        os.makedirs(save_dir, exist_ok=True)
        output_path = os.path.join(save_dir, f"{video_name}.mkv")

        def _set_err(msg_txt: str):
            if error_out is not None and msg_txt:
                error_out["error"] = _format_short_dl_error(msg_txt)

        # Support multiple fallback URLs separated by '||' (deduplicated by host+path)
        raw_url_list: list[str] = []
        seen_raw_sigs: set[str] = set()
        for entry in str(url).split("||"):
            u = entry.strip()
            if not u:
                continue
            is_yt_entry = "youtube.com" in u.lower() or "youtu.be" in u.lower()
            c_part = u if is_yt_entry else (u.split("*", 1)[0] if "*" in u else u)
            sig = _url_dedup_sig(c_part)
            if sig in seen_raw_sigs:
                continue
            seen_raw_sigs.add(sig)
            raw_url_list.append(u)
        if not raw_url_list:
            _set_err("Empty video URL")
            return None

        last_err = ""
        best_err = ""
        attempted_fast_urls: set[str] = set()
        probed_sigs: set[str] = set()

        best_rank = 0

        def _record_err(err_txt: str, probe: bool = False):
            nonlocal last_err, best_err, best_rank
            if not err_txt:
                return
            last_err = err_txt
            low = err_txt.lower()
            rank = 1 if probe else 2
            if "token expired" in low or "authorization expired" in low:
                rank = 5
            elif "hls key missing" in low or "drm protected" in low:
                rank = 4
            # Keep a real download failure visible over an earlier mirror's probe 404.
            if not best_err or rank >= best_rank:
                best_err = err_txt
                best_rank = rank

        def _is_web_player_wrapper(u: str) -> bool:
            lu = str(u or "").lower()
            return any(
                h in lu
                for h in (
                    "player.appx.co.in/",
                    "player.classx.co.in/",
                    "appx-play.classx.co.in/",
                    "iframeplayer.classx.co.in/",
                    "combined-img-player",
                    "/secure-player",
                    "/app-player",
                )
            )

        # Fast-path: probe each unique fallback entry's direct URL first before expanding mirror mutations
        if len(raw_url_list) > 1:
            for raw_url in raw_url_list:
                is_yt = ("youtube.com" in raw_url or "youtu.be" in raw_url)
                if is_yt:
                    continue
                c_url, d_key = (raw_url.split("*", 1) if "*" in raw_url else (raw_url, ""))
                if _is_web_player_wrapper(c_url):
                    if not last_err:
                        _record_err("Only web-player wrapper URL (no direct stream)")
                    continue
                attempted_fast_urls.add(c_url)
                probed_sigs.add(_url_dedup_sig(c_url))
                h_profs = _build_classx_header_profiles(c_url, api_base=api_base, cookie=cookie)
                fast_hits, fast_status = await _verify_working_candidate_urls([c_url], h_profs)
                if fast_hits:
                    downloaded, err = await _download_from_hits(
                        fast_hits, save_dir, video_name, output_path,
                        progress_cb=progress_cb, resolution=resolution, dec_key=d_key, is_yt=False,
                        header_profiles=h_profs,
                        player_token=player_token, player_hls_key=player_hls_key,
                    )
                    if downloaded:
                        return downloaded
                    _record_err(err)
                else:
                    _record_err(f"{fast_status} on {c_url[:160]}", probe=True)
                    # Only skip the main-loop retry for hard-dead URLs (404/410/451);
                    # 401/403 may recover with the mobile header profile fallback.
                    if not _is_hard_dead_http_error_text(str(fast_status)):
                        attempted_fast_urls.discard(c_url)
                        probed_sigs.discard(_url_dedup_sig(c_url))

        probed_candidates: set[str] = set(attempted_fast_urls)

        for raw_url in raw_url_list:
            is_yt = ("youtube.com" in raw_url or "youtu.be" in raw_url)

            clean_url = raw_url
            dec_key = ""
            if "*" in raw_url and not is_yt:
                clean_url, dec_key = raw_url.split("*", 1)

            if _is_web_player_wrapper(clean_url):
                if not last_err:
                    _record_err("Only web-player wrapper URL (no direct stream)")
                continue

            header_profiles = _build_classx_header_profiles(clean_url, api_base=api_base, cookie=cookie)

            if is_yt:
                h_dict, h_str, ref = header_profiles[0]
                verified_hits = [(clean_url, h_dict, h_str, ref)]
            else:
                raw_candidates = []
                for u in _generate_candidate_urls(clean_url, resolution=resolution):
                    sig = _url_dedup_sig(u)
                    if u in probed_candidates or sig in probed_sigs:
                        continue
                    probed_candidates.add(u)
                    probed_sigs.add(sig)
                    raw_candidates.append(u)
                if not raw_candidates:
                    continue
                verified_hits, probe_status = await _verify_working_candidate_urls(raw_candidates, header_profiles)
                if not verified_hits:
                    _record_err(f"{probe_status} on {clean_url[:160]}", probe=True)
                    LOGGER.warning(f"[Skip Dead Candidate] {last_err} -> trying next fallback URL...")
                    # Only fast-skip clearly dead URLs (404/410/451). 401/403 can be
                    # UA/TLS-sensitive, so still try yt-dlp/ffmpeg with the mobile header profile.
                    probe_hard_dead = _is_hard_dead_http_error_text(str(probe_status))
                    if (
                        not probe_hard_dead
                        and not clean_url.split("?", 1)[0].lower().endswith(".mpd")
                    ):
                        m_dict, m_str, m_ref = header_profiles[-1]
                        verified_hits = [(clean_url, m_dict, m_str, m_ref)]
                    else:
                        if probe_hard_dead:
                            LOGGER.warning(
                                f"[Dead URL Fast-Skip] hard-dead probe failure ({probe_status}) on {clean_url[:110]}"
                            )
                        continue

            downloaded, err = await _download_from_hits(
                verified_hits, save_dir, video_name, output_path,
                progress_cb=progress_cb, resolution=resolution, dec_key=dec_key, is_yt=is_yt,
                header_profiles=header_profiles,
                player_token=player_token, player_hls_key=player_hls_key,
            )
            if downloaded:
                return downloaded
            _record_err(err)

        final_err = best_err or last_err
        _set_err(final_err)
        LOGGER.error(f"All downloaders failed for {video_name} | Last Error: {final_err}")
        return None
    except Exception as e:
        if error_out is not None:
            error_out["error"] = _format_short_dl_error(f"{type(e).__name__}: {e}")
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


async def send_vid(bot, url, caption, filename, name, chat_id, forum_id=None, thumbs=None, progress_cb=None, log_forum_id=None, course_id=None, fallback_thumbs=()):
    thumb = None
    try:
        frame_only = str(thumbs or "").strip().lower() in {"off", "__off__", "without"}
        if frame_only:
            # Skip custom/app thumbnail images, but extract a video frame so Telegram shows a proper preview.
            thumb = await thumbnail_gen(None, filename, bot=bot)
            LOGGER.info(f"[Video Thumb Preview] {name[:40]} | mode=without_thumbnail (video frame)")
        elif thumbs or fallback_thumbs:
            thumb = await thumbnail_gen(thumbs, filename, bot=bot, fallback_thumbs=fallback_thumbs)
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
            if progress_cb and (now - last_edit[0] >= 8.0 or current == total):
                last_edit[0] = now
                pct = (current / total * 100) if total else 0
                speed = current / max(now - start_up, 1.0)
                eta_s = max(0, int((total - current) / max(speed, 1.0))) if total else 0
                bar = _make_bar(pct)
                await progress_cb(
                    f"⬆️ <b>Uploading:</b> [{bar}] <b>{pct:.1f}%</b> • <code>{_format_bytes(current)}/{_format_bytes(total)}</code>\n"
                    f"⚡ <code>{_format_bytes(speed)}/s</code> • ⏳ <code>{eta_s}s</code>"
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


from modules.thumbnails import (  # noqa: F401
    _download_image_as_jpeg,
    _fit_tg_thumb,
    _frame_visual_score,
    _pick_best_video_frame,
    thumbnail_gen,
    watermark_image,
)