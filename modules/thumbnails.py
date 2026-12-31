"""
modules/thumbnails.py - Video Thumbnail, Frame Picker & Watermark Utilities
Handles Telegram thumbnail sizing (<=320x320 JPEG, <200KB), URL/TG photo download,
smart non-black video frame seeking, and LEO MEDIA DOWNLOADER watermarking.
"""
import asyncio
import os
import shlex
import shutil
import ssl
import sys
import time
import uuid

import aiohttp
from PIL import Image, ImageStat

from logger import LOGGER

THUMB_WATERMARK = "LEO MEDIA DOWNLOADER"


async def _get_video_duration_sec(video_path: str) -> int:
    helper_mod = sys.modules.get("master.helper")
    if helper_mod and hasattr(helper_mod, "duration"):
        return await helper_mod.duration(video_path)
    try:
        proc = await asyncio.create_subprocess_shell(
            f'ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 {shlex.quote(video_path)}',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, _ = await proc.communicate()
        return int(float(output.decode().strip()))
    except Exception:
        return 0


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
    """Download a remote image (via aiohttp/cloudscraper/wget) and normalize it as a valid RGB JPEG."""
    try:
        clean_url = str(image_url or "").strip()
        if clean_url.startswith("//"):
            clean_url = f"https:{clean_url}"
        image_url = clean_url
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        timeout = aiohttp.ClientTimeout(total=25, connect=10)
        raw_bytes = None
        img_accept = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
        img_host = ""
        try:
            from urllib.parse import urlparse as _up
            img_host = (_up(image_url).hostname or "").strip()
        except Exception:
            img_host = ""
        header_attempts = (
            {"User-Agent": "okhttp/4.9.1", "Accept": img_accept},
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": img_accept,
                "Origin": "https://web.classx.co.in",
                "Referer": "https://web.classx.co.in/",
            },
            *(
                (
                    {
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                        ),
                        "Accept": "*/*",
                        "Referer": f"https://{img_host}/",
                    },
                )
                if img_host
                else ()
            ),
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": img_accept,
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

        await asyncio.to_thread(_convert_image_to_jpeg, dest_path, dest_path)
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
    dur = await _get_video_duration_sec(filename)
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


def _convert_image_to_jpeg(src_path: str, dest_path: str):
    with Image.open(src_path) as img:
        img.convert("RGB").save(dest_path, format="JPEG", quality=90)


def _get_image_height(image_path: str) -> int:
    with Image.open(image_path) as img:
        return int(img.size[1])


async def watermark_image(image_path, watermark=None):
    try:
        wm_text = str(watermark if watermark is not None else THUMB_WATERMARK)
        if not wm_text.strip():
            return image_path
        height = await asyncio.to_thread(_get_image_height, image_path)
        font_size = max(int(height * 0.05), 12)

        output_path = os.path.join(
            os.path.dirname(os.path.abspath(image_path)),
            f"wm_{uuid.uuid4().hex[:8]}_{os.path.basename(image_path)}",
        )
        safe_wm = (
            wm_text.replace("\\", "")
            .replace("'", "")
            .replace('"', "")
            .replace(":", " ")
            .replace("%", "")
            .replace(";", " ")
        )
        cmd = (
            f'ffmpeg -i {shlex.quote(image_path)} '
            f'-vf "drawtext=text=\'{safe_wm}\':fontsize={font_size}:fontcolor=white:x=10:y=H-th-10" '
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


async def thumbnail_gen(thumb, filename, bot=None, fallback_thumbs=()):
    ts = int(time.time() * 1000)
    raw_thumb = f"thumb_{ts}_{uuid.uuid4().hex[:6]}.jpg"
    try:
        candidates: list[str] = []
        seen_cands: set[str] = set()
        raw_list = [thumb] if thumb else []
        if isinstance(fallback_thumbs, (list, tuple)):
            raw_list.extend(fallback_thumbs)
        elif fallback_thumbs:
            raw_list.append(fallback_thumbs)
        for item in raw_list:
            s = str(item or "").strip()
            if not s or s.lower() in {"no", "none", "null", "0", "off", "__off__", "without", "auto", "__auto__", "autogen"}:
                continue
            if s.startswith("//"):
                s = f"https:{s}"
            if s not in seen_cands:
                seen_cands.add(s)
                candidates.append(s)

        for thumb_str in candidates:
            if thumb_str.lower().startswith("autothumb:"):
                src_path = thumb_str[10:].strip()
                if src_path and os.path.exists(src_path) and os.path.getsize(src_path) > 0:
                    try:
                        shutil.copyfile(src_path, raw_thumb)
                        await asyncio.to_thread(_fit_tg_thumb, raw_thumb)
                        LOGGER.info("[Thumb Source] Auto-generated topic thumbnail")
                        return raw_thumb
                    except Exception as ae:
                        LOGGER.warning(f"[Thumb Fallback] Auto-generated thumb error: {ae}")
                LOGGER.warning("[Thumb Fallback] Auto-generated thumb missing, trying next candidate")
            elif thumb_str.startswith("tgfile:") and bot is not None:
                fid = thumb_str[7:].strip()
                if fid:
                    try:
                        dl_path = await bot.download_media(fid, file_name=os.path.abspath(raw_thumb))
                        if dl_path and os.path.exists(dl_path) and os.path.getsize(dl_path) > 0:
                            await asyncio.to_thread(_convert_image_to_jpeg, dl_path, raw_thumb)
                            if os.path.abspath(dl_path) != os.path.abspath(raw_thumb):
                                try:
                                    os.remove(dl_path)
                                except Exception:
                                    pass
                            mark = await watermark_image(raw_thumb, THUMB_WATERMARK)
                            if mark != raw_thumb and os.path.exists(raw_thumb):
                                os.remove(raw_thumb)
                            await asyncio.to_thread(_fit_tg_thumb, mark)
                            LOGGER.info("[Thumb Source] Telegram photo")
                            return mark
                    except Exception as tge:
                        LOGGER.warning(f"[Thumb Fallback] Telegram photo error: {tge}")
                LOGGER.warning("[Thumb Fallback] Telegram photo failed, trying next thumbnail candidate")
            elif thumb_str.lower().startswith(("http://", "https://")):
                if await _download_image_as_jpeg(thumb_str, raw_thumb):
                    mark = await watermark_image(raw_thumb, THUMB_WATERMARK)
                    if mark != raw_thumb and os.path.exists(raw_thumb):
                        os.remove(raw_thumb)
                    await asyncio.to_thread(_fit_tg_thumb, mark)
                    LOGGER.info(f"[Thumb Source] URL -> {thumb_str[:70]}")
                    return mark
                LOGGER.warning(f"[Thumb Fallback] URL failed ({thumb_str[:70]}), trying next thumbnail candidate")
            elif os.path.exists(thumb_str):
                mark = await watermark_image(thumb_str, THUMB_WATERMARK)
                await asyncio.to_thread(_fit_tg_thumb, mark)
                LOGGER.info("[Thumb Source] Local file")
                return mark

        return await _pick_best_video_frame(filename, raw_thumb)
    except Exception as e:
        LOGGER.error(f"Thumbnail gen error: {e}")
        return None
