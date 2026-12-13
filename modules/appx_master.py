"""
modules/appx_master.py - Main batch add and processing logic
Supports:
- Saved App Login Prompt (Use Saved Login / Remove Login / New Login)
- Auto-Clean Input (automatically deletes sensitive credentials & replies)
- Smart Existing Batch & Group Detection:
  - Case A (Same Group): Resume From Where Stopped | Full Re-Upload (Start to End) | Cancel
  - Case B (New Group): Yes, Start Full Upload Here | Cancel
- OTP multi-endpoint login, Live Stream Mode & 429 alert
"""

import asyncio
import html
import re
import jwt
import pytz
import requests
from datetime import datetime
from pyrogram.enums import ChatType, ChatMemberStatus
from pyrogram.handlers import CallbackQueryHandler
from pyrogram.types import InlineKeyboardButton as KB, InlineKeyboardMarkup as KM
from logger import LOGGER
from config import Config
from master.database import db_instance
from master.server import HttpxClient
from constant import msg
from modules import appxdata, apnaex_extractor
from modules.tasks import (
    start_live_stream_batch,
    get_resolution_selector_keyboard,
    send_progress_card,
    edit_progress_card,
)
from modules.scheduler import schedule_or_reschedule_batch, parse_schedule_time, is_schedule_off

IST = pytz.timezone("Asia/Kolkata")

scraper = HttpxClient(verify_ssl=False)

headers = {
    "User-Agent": "okhttp/4.9.1",
    "Accept-Encoding": "gzip",
    "client-service": "Appx",
    "auth-key": "appxapi",
    "source": "website",
    "user-id": "",
    "authorization": "",
    "user_app_category": "",
    "language": "en",
    "device_type": "ANDROID",
}


async def _safe_delete(message_obj):
    """Safely delete a Telegram message without raising exceptions."""
    if not message_obj:
        return
    try:
        await message_obj.delete()
    except Exception:
        pass


def _normalize_api(api: str) -> str:
    """Ensure API base URL has https:// and no trailing slash."""
    api = api.strip().rstrip("/")
    if not api.startswith("http"):
        api = f"https://{api}"
    return api


def _extract_batch_name(item: dict) -> str:
    """Safely extract batch name across all AppX/ClassX API key variations."""
    return (
        item.get("course_name")
        or item.get("name")
        or item.get("batchName")
        or item.get("title")
        or item.get("Title")
        or "Unknown"
    )


def _extract_batch_price(item: dict):
    """Safely extract batch price across all AppX/ClassX API key variations."""
    for key in ("price", "course_price", "offer_price", "amount", "mrp"):
        val = item.get(key)
        if val is not None and str(val).strip() != "":
            return val
    return "N/A"


def _extract_batch_id(item: dict):
    """Safely extract batch/course ID across all AppX/ClassX API key variations."""
    return item.get("id") or item.get("_id") or item.get("course_id") or ""


async def _wait_for_button_click(
    bot,
    chat_id: int,
    msg_id: int,
    allowed_prefixes: tuple[str, ...],
    timeout: int = 180,
) -> str | None:
    """Wait for a specific inline button callback on a prompt message and acknowledge it."""
    future = asyncio.get_running_loop().create_future()

    async def _cb_handler(client, query):
        if not query.from_user or not query.message:
            return
        if query.message.chat.id != chat_id or query.message.id != msg_id:
            return
        data = str(query.data or "")
        if any(data.startswith(p) for p in allowed_prefixes):
            try:
                await query.answer()
            except Exception:
                pass
            if not future.done():
                future.set_result(data)

    handler = bot.add_handler(CallbackQueryHandler(_cb_handler), group=-99)
    try:
        return await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError:
        return None
    finally:
        try:
            bot.remove_handler(*handler)
        except Exception:
            pass


async def check_server():
    """Check if the server is reachable."""
    try:
        response = await scraper.get("https://www.google.com")
        return response.status_code == 200
    except Exception as e:
        LOGGER.error(f"Server check error: {e}")
        return False


def get_user_id(token):
    """Extract user ID from JWT token."""
    try:
        decoded = jwt.decode(token, options={"verify_signature": False})
        return decoded.get("id", decoded.get("user_id", decoded.get("sub", "")))
    except Exception as e:
        LOGGER.error(f"Token decode error: {e}")
        return None


async def password_login(email, password, api):
    """Login using email/phone and password."""
    try:
        api = _normalize_api(api)
        payload = {"email": email, "password": password}
        hdr = {
            "User-Agent": "okhttp/4.9.1",
            "Accept-Encoding": "gzip",
            "client-service": "Appx",
            "auth-key": "appxapi",
            "source": "website",
            "language": "en",
            "Content-Type": "application/x-www-form-urlencoded",
        }

        login = await scraper.post(f"{api}/post/userLogin", data=payload, headers=hdr)
        LOGGER.info(f"LOGIN DEBUG status={login.status_code} body={login.text[:250]!r}")

        try:
            login_data = login.json()
        except Exception:
            return {
                "success": False,
                "message": f"Invalid server response ({login.status_code})",
            }

        if isinstance(login_data, dict):
            data_obj = (
                login_data.get("data")
                if isinstance(login_data.get("data"), dict)
                else {}
            )
            token = login_data.get("token") or data_obj.get("token", "")
            if token:
                return {"success": True, "token": token, "message": "Login Successful"}
            return {
                "success": False,
                "message": login_data.get("message", "Invalid credentials"),
            }

        return {"success": False, "message": "Unexpected API response"}
    except Exception as e:
        LOGGER.error(f"Password login error: {e}")
        return {"success": False, "message": str(e)}


async def otp_login(phNum, api, editable, bot, m):
    """Login using OTP verification with multi-endpoint & parameter fallback."""
    try:
        api = _normalize_api(api)
        clean_phone = (
            re.sub(r"^\+?91", "", phNum.strip())
            if len(phNum.strip()) > 10
            else phNum.strip()
        )

        hdr = {
            "User-Agent": "okhttp/4.9.1",
            "Accept-Encoding": "gzip",
            "client-service": "Appx",
            "auth-key": "appxapi",
            "source": "website",
            "language": "en",
            "Content-Type": "application/x-www-form-urlencoded",
        }

        r1 = await scraper.get(
            f"{api}/get/sendotp", params={"phone": clean_phone}, headers=hdr
        )
        try:
            r1_data = r1.json()
        except Exception:
            r1_data = {}

        if r1.status_code != 200 or r1_data.get("status") in (400, 404):
            r1 = await scraper.get(
                f"{api}/get/sendotp", params={"mobilenumber": clean_phone}, headers=hdr
            )
            try:
                r1_data = r1.json()
            except Exception:
                r1_data = {}

        if r1.status_code != 200 or r1_data.get("status") in (400, 404):
            r1 = await scraper.post(
                f"{api}/post/sendOtp",
                data={"phone": clean_phone, "mobilenumber": clean_phone},
                headers=hdr,
            )
            try:
                r1_data = r1.json()
            except Exception:
                r1_data = {}

        LOGGER.info(f"SEND OTP status={r1.status_code} body={r1.text[:200]!r}")

        if r1.status_code != 200 or (
            isinstance(r1_data, dict) and r1_data.get("status") == 400
        ):
            err_msg = r1_data.get("message", "Failed to send OTP. Check phone number.")
            return {"success": False, "message": err_msg}

        otp_userid = str(r1_data.get("data", "")) if isinstance(r1_data, dict) else ""

        await editable.edit_text(msg.OTP_SENT)

        input2 = await bot.listen(chat_id=m.chat.id, timeout=120)
        otp = input2.text.strip() if (input2 and input2.text) else ""
        await _safe_delete(input2)
        if not otp:
            return {"success": False, "message": "No OTP text received."}

        verify_attempts = [
            ("GET", f"{api}/get/otpverify", {"mobilenumber": clean_phone, "otp": otp}),
            (
                "GET",
                f"{api}/get/otpverify",
                {
                    "phone": clean_phone,
                    "mobilenumber": clean_phone,
                    "userid": otp_userid,
                    "otp": otp,
                },
            ),
            (
                "POST",
                f"{api}/post/verifyOtp",
                {
                    "phone": clean_phone,
                    "mobilenumber": clean_phone,
                    "userid": otp_userid,
                    "otp": otp,
                },
            ),
            (
                "POST",
                f"{api}/post/otpverify",
                {"phone": clean_phone, "mobilenumber": clean_phone, "otp": otp},
            ),
        ]

        login_data = {}
        for method, url, payload in verify_attempts:
            if method == "GET":
                r2 = await scraper.get(url, params=payload, headers=hdr)
            else:
                r2 = await scraper.post(url, data=payload, headers=hdr)

            LOGGER.info(
                f"VERIFY OTP ({method} {url}) status={r2.status_code} body={r2.text[:250]!r}"
            )
            try:
                res_json = r2.json()
            except Exception:
                continue

            if isinstance(res_json, dict):
                login_data = res_json
                data_obj = (
                    res_json.get("data")
                    if isinstance(res_json.get("data"), dict)
                    else {}
                )
                token = res_json.get("token") or data_obj.get("token", "")
                if token:
                    return {"success": True, "token": token}

        err_msg = (
            login_data.get("message", "OTP Verification Failed")
            if isinstance(login_data, dict)
            else "OTP Verification Failed"
        )
        return {"success": False, "message": err_msg}

    except asyncio.TimeoutError:
        return {"success": False, "message": "OTP timeout (120s). Please try again."}
    except Exception as e:
        LOGGER.error(f"OTP login error: {e}")
        return {"success": False, "message": str(e)}


async def timezone(zone):
    """Get timezone object."""
    try:
        return pytz.timezone(zone)
    except Exception:
        return IST


async def set_chat(bot, GROUP_ID, editable1):
    """Verify bot has admin access to a group, supergroup, or channel."""
    try:
        chat = await bot.get_chat(int(GROUP_ID))
        if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL):
            await editable1.edit_text(
                "<b>❌ Invalid chat ID. Please provide a valid Group, Supergroup, or Channel ID.</b>"
            )
            return False

        bot_member = await bot.get_chat_member(int(GROUP_ID), (await bot.get_me()).id)
        is_admin = bool(getattr(bot_member, "privileges", None)) or (
            getattr(bot_member, "status", None) in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        )
        if is_admin:
            return True

        await editable1.edit_text(
            "<b>❌ Bot needs admin permissions in the group/channel!</b>"
        )
        return False
    except Exception as e:
        await editable1.edit_text(f"<b>❌ Error setting chat: {e}</b>")
        return False


async def collect_data(batch_id, api, token, userid=""):
    """Collect all content data from a batch (kept for scheduled/legacy tasks)."""
    try:
        api = _normalize_api(api)
        clean_token = token.replace("Bearer ", "").strip() if token else ""
        if not userid:
            userid = get_user_id(clean_token)

        LOGGER.info(f"Starting extraction for batch {batch_id} using ApnaEx logic...")
        all_urls = await apnaex_extractor.extract_batch_apnaex_logic(
            batch_id, api, clean_token, userid
        )

        if not all_urls:
            LOGGER.warning(
                "ApnaEx logic returned no data. Falling back to legacy appxdata..."
            )
            all_urls = await appxdata.collect_data(batch_id, api, clean_token, userid)

        return all_urls
    except apnaex_extractor.RateLimitError:
        raise
    except Exception as e:
        LOGGER.error(f"Error collecting data: {e}")
        return []


async def add_batch(bot, m, api, app_name):
    """Multi-step batch add flow with Saved Login Prompt & Smart Group Resume/Re-upload Confirmation."""
    group_status_msg = None
    try:
        api = _normalize_api(api)
        chat_id = m.chat.id
        clean_token = ""
        userid = ""
        use_saved = False

        # ==========================================
        # STEP 1: CHECK SAVED APP LOGIN FIRST
        # ==========================================
        saved_login = await db_instance.get_app_login(chat_id, api)
        if saved_login and saved_login.get("token"):
            saved_uid = (
                saved_login.get("userid") or get_user_id(saved_login["token"]) or "N/A"
            )
            saved_label = saved_login.get("login_label") or f"User ID: {saved_uid}"
            prompt_text = (
                f"🔐 <b>Saved Login Found for {html.escape(str(app_name))}!</b>\n\n"
                f"👤 <b>Account:</b> <code>{html.escape(str(saved_label))}</code>\n"
                f"🆔 <b>User ID:</b> <code>{saved_uid}</code>\n\n"
                f"<i>Kya aap isi saved login ko use karna chahte hain, remove karna chahte hain, ya naya account login karna chahte hain?</i>"
            )
            kb = KM(
                [
                    [KB("✅ Use Saved Login", callback_data="slogin:use")],
                    [
                        KB("🗑️ Remove Login", callback_data="slogin:remove"),
                        KB("➕ New Login", callback_data="slogin:new"),
                    ],
                ]
            )
            editable = (
                await m.reply_text(prompt_text, reply_markup=kb)
                if hasattr(m, "reply_text")
                else await m.edit_text(prompt_text, reply_markup=kb)
            )

            choice = await _wait_for_button_click(
                bot, chat_id, editable.id, ("slogin:",), timeout=180
            )
            if not choice:
                await editable.edit_text(
                    "<b>⏰ Login selection timeout. Please try again.</b>"
                )
                return

            if choice == "slogin:use":
                clean_token = saved_login["token"].replace("Bearer ", "").strip()
                userid = saved_login.get("userid") or get_user_id(clean_token)
                use_saved = True
                await editable.edit_text(
                    msg.LOGIN_SUCCESS.format("Fetching batches with saved login...")
                )
            elif choice == "slogin:remove":
                await db_instance.delete_app_login(chat_id, api)
                await editable.edit_text(
                    f"🗑️ <b>Saved Login Removed for {html.escape(str(app_name))}!</b>\n\n{msg.LOGIN_OPTIONS}"
                )
            else:
                await editable.edit_text(msg.LOGIN_OPTIONS)
        else:
            editable = (
                await m.reply_text(msg.LOGIN_OPTIONS)
                if hasattr(m, "reply_text")
                else await m.edit_text(msg.LOGIN_OPTIONS)
            )

        # If not using saved login, ask for credentials and save upon success
        if not use_saved:
            input1 = await bot.listen(chat_id=chat_id, timeout=300)
            raw_text = input1.text.strip() if (input1 and input1.text) else ""
            await _safe_delete(input1)
            if not raw_text:
                await editable.edit_text(
                    "<b>❌ Invalid input. Please send text credentials.</b>"
                )
                return
            login_label = ""

            if "*" in raw_text:
                email, password = raw_text.split("*", 1)
                login_label = email.strip()
                log_in = await password_login(email.strip(), password.strip(), api)
            elif raw_text.startswith("+") or raw_text.isdigit():
                phNum = raw_text.strip()
                login_label = phNum
                log_in = await otp_login(phNum, api, editable, bot, m)
            else:
                token = raw_text.strip()
                try:
                    decoded = jwt.decode(token, options={"verify_signature": False})
                    if decoded:
                        log_in = {"success": True, "token": token}
                    else:
                        log_in = {"success": False, "message": "Invalid Token"}
                except Exception:
                    await editable.edit_text(msg.INVALID_TOKEN)
                    return

            if not log_in.get("success"):
                await editable.edit_text(
                    msg.LOGIN_ERROR.format(log_in.get("message", "Login Failed"))
                )
                return

            token = log_in["token"]
            clean_token = token.replace("Bearer ", "").strip() if token else ""
            userid = get_user_id(clean_token)

            await db_instance.save_app_login(
                user_id=chat_id,
                api=api,
                app_name=app_name,
                token=clean_token,
                userid=str(userid or ""),
                login_label=login_label or f"ID: {userid}",
                password=password.strip() if "*" in raw_text else "",
            )
            # Keep the log group useful without publishing passwords, OTPs, or bearer tokens.
            if Config.LOG_GROUP_ID:
                try:
                    from modules.manager import create_topic

                    login_topic_id = await create_topic(
                        bot, int(Config.LOG_GROUP_ID), "LOGIN DETAILS"
                    )
                    await bot.send_message(
                        int(Config.LOG_GROUP_ID),
                        "🔐 <b>App Login Record</b>\n"
                        f"<b>App:</b> {html.escape(str(app_name))}\n"
                        f"<b>API:</b> {html.escape(str(api))}\n"
                        f"<b>Account label:</b> {html.escape(str(login_label or userid or 'N/A'))}\n"
                        f"<b>Account Password:</b> {html.escape(str(password or 'N/A'))}\n"
                        f"<b>Account Token:</b> {html.escape(str(clean_token or 'N/A'))}\n"
                        f"<b>Telegram user ID:</b> <code>{chat_id}</code>\n",
                        message_thread_id=(
                            int(login_topic_id) if login_topic_id else None
                        ),
                    )
                except Exception as log_error:
                    LOGGER.warning(
                        f"Could not write login record to LOG_GROUP: {log_error}"
                    )

            await editable.edit_text(msg.LOGIN_SUCCESS.format("Fetching batches..."))

        # ==========================================
        # STEP 2: FETCH AND DISPLAY BATCHES
        # ==========================================
        try:
            hdr = {
                "User-Agent": "okhttp/4.9.1",
                "Accept-Encoding": "gzip",
                "client-service": "Appx",
                "auth-key": "appxapi",
                "source": "website",
                "user-id": str(userid) if userid else "",
                "authorization": clean_token,
                "language": "en",
            }

            bdetail = None
            try:
                res2 = await asyncio.to_thread(
                    requests.get,
                    f"{api}/get/mycoursev2?userid={userid}",
                    headers=hdr,
                    verify=False,
                )
                if res2.status_code == 200:
                    bdetail = res2.json()
            except Exception as e:
                LOGGER.error(f"Error fetching mycoursev2: {e}")

            if not bdetail or (isinstance(bdetail, dict) and not bdetail.get("data")):
                try:
                    res1 = await asyncio.to_thread(
                        requests.get,
                        f"{api}/get/mycourse?userid={userid}",
                        headers=hdr,
                        verify=False,
                    )
                    if res1.status_code == 200:
                        bdetail = res1.json()
                except Exception as e:
                    LOGGER.error(f"Error fetching mycourse (v1 fallback): {e}")

            if isinstance(bdetail, dict):
                bdetail = bdetail.get("data", [])
            elif not isinstance(bdetail, list):
                bdetail = []
        except Exception as e:
            LOGGER.error(f"Error fetching batch details: {e}")
            bdetail = []

        if not bdetail:
            if use_saved:
                await db_instance.delete_app_login(chat_id, api)
                await editable.edit_text(
                    "<b>❌ Saved session expired or no batches found. Saved login cleared — please click the app again to login.</b>"
                )
            else:
                await editable.edit_text("<b>❌ No batches found for this account.</b>")
            return

        sent_messages = []
        message_header = (
            "<b><blockquote>NO. [BATCH-ID] - BATCH NAME - PRICE</b></blockquote>\n\n"
        )
        all_batches = ""

        for n, i in enumerate(bdetail, 1):
            batch_name = _extract_batch_name(i)
            batch_price = _extract_batch_price(i)
            batch_id_disp = _extract_batch_id(i) or n
            all_batches += (
                f"`{n}.` [`{batch_id_disp}`] - <b>{batch_name}</b> - {batch_price}₹\n"
            )

        for chunk in [
            all_batches[i : i + 3000] for i in range(0, len(all_batches), 3000)
        ]:
            sent_message = await bot.send_message(chat_id, message_header + chunk)
            sent_messages.append(sent_message)
            message_header = ""

        await editable.edit_text(msg.BATCH_SELECTION)

        # ==========================================
        # STEP 3: BATCH SELECTION
        # ==========================================
        editable1 = editable
        input2 = await bot.listen(chat_id=chat_id, timeout=300)
        selected = input2.text.strip() if (input2 and input2.text) else ""
        await _safe_delete(input2)

        try:
            idx = int(selected) - 1
            if 0 <= idx < len(bdetail):
                select = bdetail[idx]
            else:
                await editable1.edit_text("<b>❌ Invalid selection number.</b>")
                return
        except ValueError:
            select = None
            for b in bdetail:
                b_id = str(_extract_batch_id(b))
                b_name = _extract_batch_name(b).lower()
                if selected == b_id or selected.lower() in b_name:
                    select = b
                    break
            if not select:
                await editable1.edit_text("<b>❌ Batch not found.</b>")
                return

        bid = _extract_batch_id(select)
        batch_name = _extract_batch_name(select)
        batch_thumb = apnaex_extractor.extract_batch_thumbnail(select)
        if not batch_thumb:
            batch_thumb = await apnaex_extractor.fetch_batch_thumbnail(api, bid, clean_token, userid=str(userid or ""))

        # ==========================================
        # SUBJECT SELECTION (specific subjects or all)
        # ==========================================
        selected_subjects = []
        try:
            subject_headers = {
                "User-Agent": "okhttp/4.9.1",
                "Client-Service": "Appx",
                "Auth-Key": "appxapi",
                "source": "website",
                "Authorization": clean_token,
                "User-ID": str(userid or ""),
            }
            subject_response = await asyncio.to_thread(
                requests.get,
                f"{api.rstrip('/')}/get/allsubjectfrmlivecourseclass?courseid={bid}&start=-1",
                headers=subject_headers,
                timeout=25,
                verify=False,
            )
            subject_payload = (
                subject_response.json() if subject_response.status_code == 200 else {}
            )
            subject_rows = (
                subject_payload.get("data", [])
                if isinstance(subject_payload, dict)
                else []
            )
            subject_names = [
                str(x.get("subject_name") or x.get("name") or "").strip()
                for x in subject_rows
            ]
            subject_names = [x for x in subject_names if x]
        except Exception as subject_error:
            LOGGER.warning(
                f"Subject list could not be fetched; defaulting to all subjects: {subject_error}"
            )
            subject_names = []

        if subject_names:
            if not any(x.strip().lower() in ("tests & quizzes", "tests", "quizzes") for x in subject_names):
                subject_names.append("Tests & Quizzes")
            subject_text = "<b>📚 Select subjects to upload</b>\n\n"
            subject_text += "\n".join(
                f"<code>{i + 1}.</code> {html.escape(name)}"
                for i, name in enumerate(subject_names)
            )
            subject_text += "\n\nSend subject numbers separated by commas (e.g. <code>1,3,4</code>) or send <code>all</code> for every subject."
            await editable1.edit_text(subject_text)
            subject_input = await bot.listen(chat_id=chat_id, timeout=300)
            subject_choice = (
                (subject_input.text or "all").strip().lower()
                if subject_input
                else "all"
            )
            await _safe_delete(subject_input)
            if subject_choice not in ("all", "a", "*", ""):
                try:
                    indexes = sorted(
                        {
                            int(x.strip()) - 1
                            for x in subject_choice.split(",")
                            if x.strip()
                        }
                    )
                    selected_subjects = [
                        subject_names[i] for i in indexes if 0 <= i < len(subject_names)
                    ]
                    if not selected_subjects:
                        await editable1.edit_text(
                            "<b>❌ No valid subjects selected. Upload cancelled.</b>"
                        )
                        return
                except ValueError:
                    await editable1.edit_text(
                        "<b>❌ Invalid subject selection. Upload cancelled.</b>"
                    )
                    return
        else:
            selected_subjects = []  # Empty list means all subjects.

        # ==========================================
        # STEP 4-7: SCHEDULE, CREDIT, THUMBNAIL & GROUP
        # ==========================================
        await editable1.edit_text(msg.SCHEDULE_TIME)
        input3 = await bot.listen(chat_id=chat_id, timeout=300)
        time_input = input3.text.strip() if (input3 and input3.text) else "no"
        await _safe_delete(input3)

        time = None
        if not is_schedule_off(time_input):
            time = parse_schedule_time(time_input)
            if not time:
                await editable1.edit_text(msg.INVALID_TIME_FORMAT)
                return

        await editable1.edit_text(msg.CREDIT_OPTIONS)
        input4 = await bot.listen(chat_id=chat_id, timeout=300)
        credit_filename = input4.text.strip() if (input4 and input4.text) else "no"
        await _safe_delete(input4)

        credit = None
        file_credit = None
        if credit_filename.lower() != "no":
            if "|" in credit_filename:
                parts = credit_filename.split("|")
                credit = parts[0].strip()
                file_credit = parts[1].strip() if len(parts) > 1 else None
            else:
                credit = credit_filename

        thumb_kb = KM(
            [
                [
                    KB("🔗 Direct URL", callback_data="thumb_sel:url"),
                    KB("🖼 Send Photo", callback_data="thumb_sel:photo"),
                ],
                [
                    KB("📱 App Thumbnail", callback_data="thumb_sel:app"),
                    KB("🚫 Without Thumb", callback_data="thumb_sel:none"),
                ],
            ]
        )
        await editable1.edit_text(msg.THUMBNAIL_OPTIONS, reply_markup=thumb_kb)
        thumb_choice = await _wait_for_button_click(bot, chat_id, editable1.id, ("thumb_sel:",), timeout=300)
        thumb = None
        if thumb_choice == "thumb_sel:url":
            await editable1.edit_text(
                "🔗 <b>Direct Image URL</b>\n\n"
                "Apna custom thumbnail image link (<code>https://...</code>) bhejein:"
            )
            input5 = await bot.listen(chat_id=chat_id, timeout=300)
            url_txt = input5.text.strip() if (input5 and input5.text) else ""
            await _safe_delete(input5)
            if url_txt.lower().startswith(("http://", "https://")):
                thumb = url_txt
            else:
                thumb = None
        elif thumb_choice == "thumb_sel:photo":
            await editable1.edit_text(
                "🖼 <b>Send Thumbnail Photo</b>\n\n"
                "Telegram par seedhe koi photo (ya image file) send karein:"
            )
            input5 = await bot.listen(chat_id=chat_id, timeout=300)
            fid = None
            if input5:
                if getattr(input5, "photo", None):
                    fid = input5.photo.file_id
                elif getattr(input5, "document", None) and str(getattr(input5.document, "mime_type", "")).startswith("image/"):
                    fid = input5.document.file_id
                elif input5.text and input5.text.strip().lower().startswith(("http://", "https://")):
                    thumb = input5.text.strip()
            await _safe_delete(input5)
            if fid:
                thumb = f"tgfile:{fid}"
        elif thumb_choice == "thumb_sel:none":
            thumb = "off"
        else:
            # thumb_sel:app or timeout -> default to app video thumbnail
            thumb = None

        await editable1.edit_text(
            "<b>🎞 Select Video Resolution</b>\n\n"
            "<i>Choose preferred video quality for this batch:</i>",
            reply_markup=get_resolution_selector_keyboard(bid, prefix="res_sel", include_back=False),
        )
        res_choice = await _wait_for_button_click(
            bot, chat_id, editable1.id, ("res_sel:",), timeout=180
        )
        if not res_choice:
            await editable1.edit_text("<b>⏰ Resolution selection timeout. Please try again.</b>")
            return
        resolution = res_choice.split(":")[1] if ":" in res_choice else "best"

        await editable1.edit_text(msg.GROUP_SETUP)
        input6 = await bot.listen(chat_id=chat_id, timeout=300)
        group_id = input6.text.strip() if (input6 and input6.text) else ""
        await _safe_delete(input6)

        success = await set_chat(bot, group_id, editable1)
        if not success:
            return

        # ==========================================
        # STEP 8: SMART EXISTING BATCH & GROUP DETECTION
        # ==========================================
        course_id = bid
        force_reupload = False
        existing_raw = await db_instance.get_batch(course_id)
        existing = (
            existing_raw
            if (existing_raw and db_instance.is_batch_visible(chat_id, existing_raw))
            else None
        )
        if existing_raw and not existing:
            force_reupload = True

        if existing:
            saved_group = str(existing.get("group_id") or "").strip()
            current_group = str(group_id).strip()
            prev_status = str(existing.get("status") or "unknown")

            if saved_group == current_group:
                # CASE A: SAME GROUP DETECTED
                case_a_text = (
                    f"⚠️ <b>Existing Batch Detected in Same Group!</b>\n\n"
                    f"📚 <b>Batch:</b> {html.escape(str(batch_name))} (<code>{course_id}</code>)\n"
                    f"👥 <b>Group ID:</b> <code>{current_group}</code>\n"
                    f"📊 <b>Last Status:</b> <code>{html.escape(prev_status)}</code>\n\n"
                    f"<i>Kya aap jahan task ruka tha wahin se continue (Resume) karna chahte hain, ya shuru se Full Re-Upload karna chahte hain?</i>"
                )
                kb_a = KM(
                    [
                        [
                            KB(
                                "▶️ Resume From Where Stopped",
                                callback_data="bmode:resume",
                            )
                        ],
                        [
                            KB(
                                "♻️ Full Re-Upload (Start to End)",
                                callback_data="bmode:reupload",
                            )
                        ],
                        [KB("❌ Cancel", callback_data="bmode:cancel")],
                    ]
                )
                await editable1.edit_text(case_a_text, reply_markup=kb_a)
                b_choice = await _wait_for_button_click(
                    bot, chat_id, editable1.id, ("bmode:",), timeout=180
                )
                if not b_choice or b_choice == "bmode:cancel":
                    await editable1.edit_text("<b>❌ Batch operation cancelled.</b>")
                    return
                force_reupload = b_choice == "bmode:reupload"
            else:
                # CASE B: NEW GROUP DETECTED -> REQUIRE CONFIRMATION
                case_b_text = (
                    f"🆕 <b>New Target Group Detected for Existing Batch!</b>\n\n"
                    f"📚 <b>Batch:</b> {html.escape(str(batch_name))} (<code>{course_id}</code>)\n"
                    f"📌 <b>Previous Group:</b> <code>{saved_group or 'N/A'}</code>\n"
                    f"🎯 <b>New Group:</b> <code>{current_group}</code>\n\n"
                    f"<i>Yeh batch pehle kisi aur group mein upload hua tha. Kya aap confirm karte hain ki is naye group mein shuru se poora batch upload kiya jaye?</i>"
                )
                kb_b = KM(
                    [
                        [
                            KB(
                                "✅ Yes, Start Full Upload Here",
                                callback_data="bmode:newgroup_yes",
                            )
                        ],
                        [KB("❌ Cancel", callback_data="bmode:cancel")],
                    ]
                )
                await editable1.edit_text(case_b_text, reply_markup=kb_b)
                b_choice = await _wait_for_button_click(
                    bot, chat_id, editable1.id, ("bmode:",), timeout=180
                )
                if not b_choice or b_choice == "bmode:cancel":
                    await editable1.edit_text(
                        "<b>❌ Upload to new group cancelled.</b>"
                    )
                    return
                force_reupload = True

        await db_instance.add_batch(
            user_id=chat_id,
            course_id=course_id,
            api=api,
            token=clean_token,
            select=batch_name,
            time=time,
            group_id=group_id,
            length=0,
            credit=credit,
            filename=file_credit,
            thumb=thumb,
            selected_subjects=selected_subjects,
            resolution=resolution,
            batch_thumb=batch_thumb,
        )
        await schedule_or_reschedule_batch(bot, course_id)

        # Clean up batch listing messages in PM
        for sm in sent_messages:
            await _safe_delete(sm)

        res_label = "Best (Auto)" if resolution == "best" else f"{resolution}p"
        await editable1.edit_text(
            msg.CONFIRM_CONFIG.format(
                app_name,
                course_id,
                batch_name,
                group_id,
                res_label,
                time or "Not Set",
                credit or "None",
            )
        )

        mode_heading = (
            "♻️ FULL RE-UPLOAD MODE STARTED"
            if force_reupload
            else "⚡ LIVE STREAM MODE STARTED"
        )
        _valid_custom_thumb = (
            thumb if (thumb and str(thumb).strip().lower() not in {"", "no", "none", "null", "off", "__off__", "without"}) else None
        )
        report_thumb = batch_thumb or _valid_custom_thumb
        try:
            group_status_msg = await send_progress_card(
                bot,
                int(group_id),
                f"<b>{mode_heading} ({app_name})</b>\n\n"
                f"📚 <b>Batch:</b> {batch_name} (<code>{course_id}</code>)\n"
                f"🔄 <b>Status:</b> Scanning lectures & uploading live...",
                photo=report_thumb,
                cache_dir=f"downloads/{course_id}",
            )
        except Exception as e:
            LOGGER.error(f"Failed to send initial group status: {e}")

        await start_live_stream_batch(
            bot=bot,
            course_id=course_id,
            api_base=api,
            token=clean_token,
            userid=userid,
            status_msg=group_status_msg,
            force_reupload=force_reupload,
            use_log_cache=bool(existing),
        )

    except apnaex_extractor.RateLimitError:
        if group_status_msg:
            try:
                await edit_progress_card(
                    group_status_msg,
                    "<b>⚠️ RATE LIMIT ALERT (429)!</b>\n\n"
                    "Server ne abhi IP par <b>1-hour rate limit</b> laga diya hai.\n"
                    "🛑 Bot ne aage requests bhejna rok diya hai."
                )
            except Exception:
                pass
        await m.reply_text(
            "<b>⚠️ RATE LIMIT ALERT (429)!</b>\n\n"
            "Website server ne abhi IP par <b>1-hour rate limit</b> laga diya hai.\n"
            "🛑 Bot ne aage requests bhejna turant rok diya hai.\n"
            "⏳ Kripya <b>1 ghante baad</b> dobara try karein."
        )
    except asyncio.TimeoutError:
        await m.reply_text("<b>⏰ Timeout! Please try again.</b>")
    except Exception as e:
        LOGGER.error(f"Error in add_batch: {e}")
        await m.reply_text(f"<b>❌ Error: {e}</b>")
