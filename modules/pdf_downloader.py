"""
modules/pdf_downloader.py - PDF URL Validation, Download Profiles, Cloudscraper & Refresh
All PDF download headers, signed URL expiry checks, Cloudflare fallback, and URL refresh live here.
"""
import asyncio
import os
import re
import ssl
import time
from urllib.parse import parse_qs, urlparse

import aiohttp

from logger import LOGGER
from master import helper
from modules.appx_master import (
    RateLimitError,
    _activate_rate_limit,
    _format_retry_after,
    _format_wait_seconds,
    _get_shared_appx_session,
    _raise_if_rate_limited,
    resolve_single_pdf_url,
)
from modules.captions import _make_file_bar

ERROR_URL_MARKERS = (
    "error",
    "invalid",
    "not_found",
    "not-found",
    "404",
    "403",
    "500",
    "null",
    "undefined",
    "expired",
    "failed",
)


def _is_broken_or_error_url(url: str) -> tuple[bool, str]:
    if not url or not isinstance(url, str):
        return True, "Empty URL"

    clean = url.strip()
    first_url = clean.split("||")[0].strip()
    if not first_url.startswith(("http://", "https://")):
        return True, "URL does not start with http/https"

    base_url = first_url.split("*")[0]
    parsed = urlparse(base_url)
    if not parsed.netloc or "." not in parsed.netloc:
        return True, "Malformed domain in URL"

    lower_path = parsed.path.lower()
    if lower_path in ("", "/", "/null", "/none", "/undefined", "/error"):
        return True, "Empty or placeholder URL path"

    for marker in ERROR_URL_MARKERS:
        if f"/{marker}" in lower_path or lower_path.endswith(marker):
            return True, f"Error marker '{marker}' detected in URL"

    return False, ""


def _is_signed_url_expired(url: str) -> bool:
    """Return True if a CDN signed URL carries an Expires timestamp that has elapsed."""
    try:
        qs = parse_qs(urlparse(str(url or "")).query)
        for key in ("Expires", "expires", "X-Amz-Expires"):
            vals = qs.get(key)
            if vals and str(vals[0]).strip().isdigit():
                exp_ts = int(str(vals[0]).strip())
                if exp_ts > 1_000_000_000 and time.time() >= (exp_ts - 10):
                    return True
    except Exception:
        pass
    return False


def _build_pdf_header_profiles(url_data: dict) -> list[dict]:
    """Build ordered header profiles (derived web host -> clean mobile/browser -> web.classx -> app API)."""
    api_base = str(url_data.get("api_base") or "").strip()
    token = str(url_data.get("token") or "").strip()
    userid = str(url_data.get("userid") or "").strip()
    cookie = str(url_data.get("cookie") or "").strip()
    ua_chrome = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )

    profiles: list[dict] = []
    seen_refs: set[str] = set()

    def _add_web(origin_url: str):
        origin_clean = origin_url.rstrip("/")
        if not origin_clean or origin_clean in seen_refs:
            return
        seen_refs.add(origin_clean)
        h = {
            "User-Agent": ua_chrome,
            "Accept": "application/pdf,application/octet-stream,*/*",
            "Accept-Encoding": "identity",
            "Referer": f"{origin_clean}/",
            "Origin": origin_clean,
        }
        if cookie:
            h["Cookie"] = cookie
        profiles.append(h)

    if api_base:
        parsed_api = urlparse(api_base if api_base.startswith("http") else f"https://{api_base}")
        if parsed_api.netloc:
            host = parsed_api.netloc
            if "api." in host and not host.startswith("api."):
                web_host = re.sub(r"api(?=\.)", "", host, count=1)
                _add_web(f"https://{web_host}")
            _add_web(f"https://{host}")

    clean_mobile = {
        "User-Agent": "okhttp/4.9.1",
        "Accept": "application/pdf,application/octet-stream,*/*",
        "Accept-Encoding": "identity",
    }
    if cookie:
        clean_mobile["Cookie"] = cookie
    profiles.append(clean_mobile)

    clean_browser = {
        "User-Agent": ua_chrome,
        "Accept": "application/pdf,application/octet-stream,*/*",
        "Accept-Encoding": "identity",
    }
    if cookie:
        clean_browser["Cookie"] = cookie
    profiles.append(clean_browser)

    _add_web("https://web.classx.co.in")

    app_headers = {
        "User-Agent": "okhttp/4.9.1",
        "Accept": "application/pdf,application/octet-stream,*/*",
        "Accept-Encoding": "identity",
        "Client-Service": "Appx",
        "Auth-Key": "appxapi",
        "source": "website",
    }
    if token:
        app_headers["Authorization"] = token
    if userid:
        app_headers["User-ID"] = userid
    if api_base:
        app_headers["Referer"] = f"{api_base.rstrip('/')}/"
        app_headers["Origin"] = api_base.rstrip("/")
    if cookie:
        app_headers["Cookie"] = cookie
    profiles.append(app_headers)

    return profiles


def _download_pdf_cloudscraper_sync(url: str, pdf_path: str, headers_list: list[dict]) -> tuple[bool, str]:
    """Synchronous cloudscraper fallback for Cloudflare-protected PDF CDN URLs."""
    try:
        import cloudscraper
        scraper = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "mobile": False})
        is_cs = True
    except Exception:
        import requests
        scraper = requests.Session()
        is_cs = False

    attempts: list[dict] = [{}]
    seen_refs: set[str] = set()
    for h in headers_list:
        ref = h.get("Referer", "")
        cookie = h.get("Cookie", "")
        if ref and ref not in seen_refs:
            seen_refs.add(ref)
            d = {"Referer": ref}
            if cookie:
                d["Cookie"] = cookie
            attempts.append(d)

    last_err = "Unknown PDF error"
    for hdr in attempts:
        try:
            req_kwargs = dict(headers=hdr or None, stream=True, timeout=(20, 120), allow_redirects=True)
            if not is_cs:
                req_kwargs["verify"] = False
            with scraper.get(url, **req_kwargs) as resp:
                if resp.status_code == 429:
                    ra = str(resp.headers.get("Retry-After") or "").strip()
                    return False, f"HTTP 429 Too Many Requests from PDF server" + (f" [Retry-After:{ra}]" if ra else "")
                if resp.status_code != 200:
                    snippet = ""
                    try:
                        snippet = resp.text[:120].replace("\n", " ").strip()
                    except Exception:
                        pass
                    last_err = f"HTTP {resp.status_code} from PDF server" + (f" ({snippet})" if snippet else "")
                    continue
                ct = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ct:
                    last_err = "Server returned HTML instead of PDF"
                    continue
                written = 0
                with open(pdf_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1048576):
                        if chunk:
                            f.write(chunk)
                            written += len(chunk)
                if written > 0:
                    return True, ""
                last_err = "Downloaded 0 bytes (empty file)"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
    return False, last_err


async def _download_pdf_with_headers(url: str, pdf_path: str, url_data: dict, progress_cb=None) -> tuple[bool, str]:
    _raise_if_rate_limited(url)
    os.makedirs(os.path.dirname(pdf_path), exist_ok=True)
    header_profiles = _build_pdf_header_profiles(url_data)

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    timeout = aiohttp.ClientTimeout(total=120, connect=20)
    connector = aiohttp.TCPConnector(ssl=ssl_ctx)

    last_err = "Unknown PDF error"
    try:
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            for headers in header_profiles:
                async with session.get(url, headers=headers, allow_redirects=True) as resp:
                    if resp.status == 429:
                        retry_raw = resp.headers.get("Retry-After", "")
                        wait_note = _format_retry_after(retry_raw)
                        cooldown_s = _activate_rate_limit(retry_raw, source=url)
                        raise RateLimitError(
                            f"HTTP 429 Too Many Requests from PDF server ({wait_note}). "
                            f"Cooldown active for {_format_wait_seconds(cooldown_s)}."
                        )
                    if resp.status != 200:
                        last_err = f"HTTP {resp.status} from PDF server"
                        continue

                    content_type = resp.headers.get("Content-Type", "").lower()
                    if "text/html" in content_type:
                        body_snippet = (await resp.text(errors="ignore"))[:100].strip()
                        last_err = f"Server returned HTML instead of PDF ({body_snippet})"
                        continue

                    total_bytes = int(resp.headers.get("Content-Length", 0))
                    bytes_written = 0
                    last_update = time.time()
                    start_dl = last_update

                    with open(pdf_path, "wb") as f:
                        async for chunk in resp.content.iter_chunked(1048576):
                            if chunk:
                                f.write(chunk)
                                bytes_written += len(chunk)
                                now = time.time()
                                if progress_cb and (now - last_update >= 6.0):
                                    last_update = now
                                    speed = bytes_written / max(now - start_dl, 1.0)
                                    if total_bytes > 0:
                                        pct = bytes_written / total_bytes * 100
                                        bar = _make_file_bar(pct)
                                        eta_s = max(0, int((total_bytes - bytes_written) / max(speed, 1.0)))
                                        await progress_cb(
                                            f"⬇️ <b>PDF:</b> [{bar}] <b>{pct:.1f}%</b> • <code>{helper._format_bytes(bytes_written)}/{helper._format_bytes(total_bytes)}</code>\n"
                                            f"⚡ <code>{helper._format_bytes(speed)}/s</code> • ⏳ <code>{eta_s}s</code>"
                                        )
                                    else:
                                        await progress_cb(
                                            f"⬇️ <b>PDF:</b> <code>{helper._format_bytes(bytes_written)}</code> • ⚡ <code>{helper._format_bytes(speed)}/s</code>"
                                        )

                    if bytes_written == 0:
                        last_err = "Downloaded 0 bytes (empty file)"
                        continue

                    return True, ""

        if "403" in last_err or "HTML" in last_err:
            ok_cs, err_cs = await asyncio.to_thread(
                _download_pdf_cloudscraper_sync, url, pdf_path, header_profiles[:4]
            )
            if ok_cs:
                return True, ""
            if "429" in err_cs:
                m_ra = re.search(r"\[Retry-After:([^\]]+)\]", err_cs)
                retry_raw = m_ra.group(1).strip() if m_ra else ""
                wait_note = _format_retry_after(retry_raw)
                cooldown_s = _activate_rate_limit(retry_raw, source=url)
                raise RateLimitError(
                    f"HTTP 429 Too Many Requests from PDF server ({wait_note}). "
                    f"Cooldown active for {_format_wait_seconds(cooldown_s)}."
                )
            last_err = err_cs or last_err

        return False, last_err
    except RateLimitError:
        raise
    except asyncio.TimeoutError:
        return False, "PDF download timed out (120s)"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def _refresh_pdf_url(url_data: dict) -> str:
    """Re-fetch a fresh signed PDF URL from AppX/ClassX endpoints when 403/expired occurs."""
    api_base = url_data.get("api_base", "")
    batch_id = url_data.get("batch_id", "")
    token = url_data.get("token", "")
    userid = url_data.get("userid", "")
    if not (api_base and batch_id):
        return url_data.get("url", "")
    if not (
        url_data.get("video_id")
        or (url_data.get("subject_id") and url_data.get("topic_id"))
        or url_data.get("parent_id")
    ):
        return url_data.get("url", "")

    headers = {
        "Client-Service": "Appx",
        "source": "website",
        "Auth-Key": "appxapi",
        "Authorization": token,
        "User-ID": str(userid),
        "User-Agent": "okhttp/4.9.1",
    }
    try:
        session = await _get_shared_appx_session()
        if True:
            refreshed, new_cookie = await resolve_single_pdf_url(
                session, api_base, batch_id, headers, url_data
            )
            if new_cookie:
                url_data["cookie"] = new_cookie
            return refreshed or url_data.get("url", "")
    except RateLimitError:
        raise
    except Exception as e:
        LOGGER.error(f"Fresh PDF URL refresh failed ({url_data.get('name')}): {e}")
        return url_data.get("url", "")
