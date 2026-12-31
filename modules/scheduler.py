"""
modules/scheduler.py - Daily batch update scheduler
Uses start_live_stream_batch for incremental auto-uploads of newly added classes, PDFs, and quizzes.
"""
import asyncio
import base64
import html
import json
import pytz
from datetime import datetime, timedelta
from logger import LOGGER
from master.database import db_instance

IST = pytz.timezone("Asia/Kolkata")
ACTIVE_SCHEDULES: dict[str, asyncio.Task] = {}


def _extract_userid_from_token(token: str) -> str:
    """Decode userid from a ClassX/AppX JWT token when userid is not stored separately."""
    try:
        clean = str(token or "").replace("Bearer ", "").strip()
        parts = clean.split(".")
        if len(parts) < 2:
            return ""
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        return str(data.get("id") or data.get("userid") or data.get("user_id") or data.get("sub") or "")
    except Exception:
        return ""


def parse_schedule_time(time_str: str | None) -> str | None:
    """Validate and normalize a 24-hour HH:MM IST string, returning None if invalid."""
    try:
        parts = str(time_str or "").strip().split(":")
        if len(parts) != 2:
            return None
        hour, minute = int(parts[0].strip()), int(parts[1].strip())
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        return f"{hour:02d}:{minute:02d}"
    except Exception:
        return None


def is_schedule_off(value: str | None) -> bool:
    """Return True if the user input means disabling auto-upload."""
    return str(value or "").strip().lower() in ("off", "no", "none", "clear", "disable", "remove")


async def get_next_run_time(time_str):
    """Calculate the next run time based on a 24-hour HH:MM string in IST."""
    normalized = parse_schedule_time(time_str)
    if not normalized:
        return None
    try:
        hour, minute = (int(x) for x in normalized.split(":"))
        now = datetime.now(IST)
        next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        return next_run
    except Exception as e:
        LOGGER.error(f"Error calculating next run time ({time_str!r}): {e}")
        return None


async def collect_data(batch_id, api, token, userid=""):
    """Collect all content data from a batch using appx_master pipeline."""
    from modules.appx_master import RateLimitError
    try:
        from modules.appx_master import collect_data as master_collect
        return await master_collect(batch_id, api, token, userid=userid)
    except RateLimitError as rle:
        LOGGER.warning(f"collect_data paused by 429/cooldown for batch {batch_id}: {rle}")
        raise
    except Exception as e:
        LOGGER.error(f"Error collecting data: {e}")
        return []


async def process_batch_upload(bot, course_id, all_data):
    """Process and upload batch data."""
    from modules.appx_master import RateLimitError
    try:
        from modules.tasks import process_batch_upload as tasks_upload
        await tasks_upload(bot, course_id, all_data)
    except RateLimitError as rle:
        LOGGER.warning(f"process_batch_upload paused by 429/cooldown for batch {course_id}: {rle}")
        raise
    except asyncio.CancelledError:
        raise
    except Exception as e:
        LOGGER.error(f"Error in batch upload: {e}")


def cancel_batch_scheduler(course_id) -> bool:
    """Cancel an active sleeping daily scheduler task for a batch if present."""
    key = str(course_id or "").strip()
    if not key:
        return False
    task = ACTIVE_SCHEDULES.pop(key, None)
    if task and not task.done():
        task.cancel()
        LOGGER.info(f"Cancelled daily scheduler for batch {key}")
        return True
    return False


async def schedule_batch_update(bot, course_id, api_url="", time_str="", token="", length=0, course_name="", group_id="", price=None):
    """Schedule a batch for daily incremental auto-update at its configured IST time."""
    from modules.appx_master import RateLimitError, rate_limit_remaining, rate_limit_wait_label
    from modules.tasks import ACTIVE_BATCHES, start_live_stream_batch

    key = str(course_id).strip()
    try:
        while True:
            fresh_batch = await db_instance.get_batch(course_id)
            if (
                not fresh_batch
                or fresh_batch.get("user_deleted")
                or fresh_batch.get("status") in ("deleted_by_user", "deleted")
            ):
                LOGGER.info(f"Scheduler stopping for deleted/inactive batch {key} ({course_name})")
                break

            active_time = str(fresh_batch.get("time") or "").strip()
            if not active_time:
                LOGGER.info(f"Scheduler stopping for batch {key} (daily time cleared)")
                break

            next_run = await get_next_run_time(active_time)
            if not next_run:
                LOGGER.error(f"Could not calculate next run time for {key} ({active_time!r})")
                break

            sleep_seconds = max(1.0, (next_run - datetime.now(IST)).total_seconds())
            label = fresh_batch.get("select") or course_name or "Unknown"
            LOGGER.info(f"Scheduled batch {key} ({label}) - Next run in {sleep_seconds:.0f}s at {next_run}")
            await asyncio.sleep(sleep_seconds)

            # Re-verify batch config after waking up (token/time/deletion may have changed while sleeping)
            fresh_batch = await db_instance.get_batch(course_id)
            if (
                not fresh_batch
                or fresh_batch.get("user_deleted")
                or fresh_batch.get("status") in ("deleted_by_user", "deleted")
            ):
                LOGGER.info(f"Scheduler stopping for deleted/inactive batch {key} ({label})")
                break

            updated_time = str(fresh_batch.get("time") or "").strip()
            if not updated_time:
                LOGGER.info(f"Scheduler stopping for batch {key} (daily time cleared)")
                break
            if updated_time != active_time:
                LOGGER.info(f"Schedule time changed for batch {key} ({active_time} -> {updated_time}); rescheduling sleep.")
                continue

            if key in ACTIVE_BATCHES:
                LOGGER.info(f"Skipping scheduled run for batch {key}: upload already active.")
                await asyncio.sleep(60)
                continue

            fresh_api = str(fresh_batch.get("api") or api_url or "").strip()
            fresh_tok = str(fresh_batch.get("token") or token or "").replace("Bearer ", "").strip()
            fresh_name = str(fresh_batch.get("select") or course_name or "Unknown")
            fresh_gid = str(fresh_batch.get("group_id") or group_id or "").strip()
            fresh_uid = str(fresh_batch.get("userid") or _extract_userid_from_token(fresh_tok))

            if not fresh_api or not fresh_tok or not fresh_gid:
                LOGGER.warning(f"Skipping scheduled run for batch {key}: missing api/token/group_id.")
                await asyncio.sleep(60)
                continue

            if rate_limit_remaining(fresh_api) > 0:
                LOGGER.warning(
                    f"Skip scheduled batch {key}: 429 cooldown active for host ({rate_limit_wait_label(url_or_host=fresh_api)} left)"
                )
                try:
                    await bot.send_message(
                        int(fresh_gid),
                        f"<blockquote><b>⏳ AUTO-UPDATE SKIPPED — RATE LIMIT COOLDOWN</b></blockquote>\n\n"
                        f"<blockquote>📚 <b>Batch:</b> {html.escape(fresh_name)} (<code>{key}</code>)\n"
                        f"⏳ <b>Cooldown left:</b> <code>{html.escape(rate_limit_wait_label(url_or_host=fresh_api))}</code>\n"
                        f"📅 <b>Next Run:</b> Tomorrow at <code>{updated_time} IST</code></blockquote>",
                    )
                except Exception:
                    pass
                continue

            LOGGER.info(f"Starting scheduled daily auto-upload for batch {key} ({fresh_name})")
            try:
                run_res = await start_live_stream_batch(
                    bot=bot,
                    course_id=fresh_batch.get("course_id", course_id),
                    api_base=fresh_api,
                    token=fresh_tok,
                    userid=fresh_uid,
                    force_reupload=False,
                    use_log_cache=True,
                    scheduled=True,
                )
                if isinstance(run_res, dict) and run_res.get("rate_limited"):
                    raise RateLimitError(str(run_res["rate_limited"]))
            except RateLimitError as rle:
                LOGGER.warning(f"Scheduled batch {key} hit rate limit: {rle}")
                try:
                    await bot.send_message(
                        int(fresh_gid),
                        f"<blockquote><b>⚠️ AUTO-UPDATE PAUSED (429 RATE LIMIT)</b></blockquote>\n\n"
                        f"<blockquote>📚 <b>Batch:</b> {html.escape(fresh_name)} (<code>{key}</code>)\n"
                        f"⏳ <b>Next Retry:</b> Tomorrow at <code>{updated_time} IST</code></blockquote>",
                    )
                except Exception:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as run_err:
                LOGGER.error(f"Scheduled auto-upload error for batch {key}: {run_err}")
                await asyncio.sleep(60)

    except asyncio.CancelledError:
        LOGGER.info(f"Scheduler cancelled for batch {key}")
    except Exception as e:
        LOGGER.error(f"Scheduler error for batch {key}: {e}")
    finally:
        cur = asyncio.current_task()
        if cur and ACTIVE_SCHEDULES.get(key) is cur:
            ACTIVE_SCHEDULES.pop(key, None)


async def schedule_or_reschedule_batch(bot, course_id_or_doc) -> bool:
    """Start or replace the live daily scheduler task for a batch right away (or cancel if time cleared)."""
    batch_doc = (
        course_id_or_doc
        if isinstance(course_id_or_doc, dict)
        else await db_instance.get_batch(course_id_or_doc)
    )
    if not batch_doc:
        return False

    cid = batch_doc.get("course_id")
    key = str(cid or "").strip()
    if not key:
        return False

    cancel_batch_scheduler(key)

    if (
        batch_doc.get("user_deleted")
        or batch_doc.get("status") in ("deleted_by_user", "deleted")
    ):
        return False

    time_str = str(batch_doc.get("time") or "").strip()
    api_url = str(batch_doc.get("api") or "").strip()
    token = str(batch_doc.get("token") or "").strip()
    group_id = str(batch_doc.get("group_id") or "").strip()
    course_name = str(batch_doc.get("select") or "Unknown")

    if not (time_str and api_url and token and group_id):
        return False
    if not await get_next_run_time(time_str):
        LOGGER.warning(f"Invalid schedule time {time_str!r} for batch {key}; scheduler not started.")
        return False

    task = asyncio.create_task(
        schedule_batch_update(
            bot,
            cid,
            api_url,
            time_str,
            token,
            batch_doc.get("length", 0),
            course_name,
            group_id,
        )
    )
    ACTIVE_SCHEDULES[key] = task
    LOGGER.info(f"Scheduler started for: {course_name} ({key}) at {time_str} IST")
    return True


async def update_batch_schedule(bot, course_id, time_str: str | None) -> tuple[bool, str | None, bool]:
    """
    Set, update, or disable daily IST auto-upload for an already-saved batch.
    Returns (valid_input, normalized_time_or_none, scheduler_active).
    """
    if time_str is None or is_schedule_off(time_str):
        await db_instance.update_batch_schedule(course_id, None)
        cancel_batch_scheduler(course_id)
        return True, None, False

    normalized = parse_schedule_time(time_str)
    if not normalized:
        return False, None, False

    await db_instance.update_batch_schedule(course_id, normalized)
    scheduled_active = await schedule_or_reschedule_batch(bot, course_id)
    return True, normalized, scheduled_active


async def start_daily_schedulers(bot):
    """Start daily update schedulers for all batches with scheduled times."""
    try:
        batches = await db_instance.get_all_batches_with_schedule()

        if not batches:
            LOGGER.info("No scheduled batches found")
            return

        LOGGER.info(f"Starting {len(batches)} daily schedulers")

        for batch_doc in batches:
            try:
                await schedule_or_reschedule_batch(bot, batch_doc)
            except Exception as e:
                LOGGER.error(f"Error starting scheduler for batch: {e}")

    except Exception as e:
        LOGGER.error(f"Error in start_daily_schedulers: {e}")
