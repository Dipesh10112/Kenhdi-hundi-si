import os
import socket
import asyncio
import hashlib
import threading
import aiohttp

# Optional uvloop (Linux only). Disabled by default; set USE_UVLOOP=1 to opt in.
if os.environ.get("USE_UVLOOP", "0").strip() == "1":
    try:
        import uvloop
        uvloop.install()
    except ImportError:
        pass

# IMPORTANT: Set the loop BEFORE creating the Client and all other modules.
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from pyrogram import filters
from pyrogram.errors import (
    AuthKeyDuplicated,
    AuthKeyInvalid,
    AuthKeyUnregistered,
    FloodWait,
    SessionExpired,
    SessionRevoked,
)
from pyrogram.handlers import MessageHandler

from listener import Client
from config import Config
from logger import LOGGER
from master.database import db_instance
from modules.appx_master import load_rate_limit_state
from modules.scheduler import start_daily_schedulers
from modules.ui_editor import load_and_apply_ui_config
from upload_appxapis import sync_appxapis_to_db

from flask import Flask


# Flask web server (Render health check / keep-alive ping)
app = Flask(__name__)


@app.route("/")
def home():
    return "Bot is Running 24/7!"


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


async def keep_alive_ping():
    """Self-ping Render external URL every 5 minutes (with 1 quick retry) to prevent 15-min idle sleep."""
    url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if not url:
        LOGGER.warning("RENDER_EXTERNAL_URL not found; relying on external monitor (UptimeRobot/Cron-job).")
        return

    while True:
        await asyncio.sleep(300)  # 5 minutes (well under Render's 15-min idle sleep)
        for attempt in range(2):
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, timeout=25) as resp:
                        LOGGER.info(f"Keep-alive self-ping status: {resp.status}")
                        break
            except Exception as e:
                if attempt == 0:
                    await asyncio.sleep(10)
                else:
                    LOGGER.warning(f"Keep-alive ping failed: {e}")


async def debug_message(client, message):
    print(
        f"INCOMING MESSAGE: {message.text or message.caption or 'Non-text message'}",
        flush=True
    )


AUTH_KEY_ROTATE_EVERY = 4  # Reuse saved auth key across 4 deploys; rotate on deploy 5, 9, ...
_INVALID_SESSION_ERRORS = (
    AuthKeyUnregistered,
    AuthKeyInvalid,
    AuthKeyDuplicated,
    SessionRevoked,
    SessionExpired,
)


def _get_bot_session_key() -> str:
    return hashlib.sha256(str(Config.BOT_TOKEN or "").encode("utf-8")).hexdigest()[:16]


def _install_pyrogram_reconnect_guard():
    """Serialize Pyrogram Session.restart() calls.

    Pyrofork schedules restart() independently from the ping worker, receive
    worker and bad-packet handler. Under CPU pressure several can fire at once,
    stopping/restarting the same session repeatedly. Coalesce them and give the
    start handshake a more realistic timeout on free/low-CPU hosts.
    """
    try:
        from pyrogram.session import Session as PgSession
    except Exception as e:
        LOGGER.warning(f"[Pyrogram Reconnect] Could not install guard: {e}")
        return
    if getattr(PgSession, "_reconnect_guard_installed", False):
        return
    orig_restart = PgSession.restart

    async def _guarded_restart(self):
        if getattr(self, "_restart_in_progress", False):
            return
        self._restart_in_progress = True
        try:
            # Small delay lets burst triggers (ping + recv + bad packet) coalesce.
            await asyncio.sleep(0.25)
            await orig_restart(self)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            LOGGER.warning(f"[Pyrogram Reconnect] Session restart failed: {e}")
            try:
                await asyncio.sleep(1.0)
                if not getattr(self, "is_started", None) or not self.is_started.is_set():
                    await orig_restart(self)
            except asyncio.CancelledError:
                raise
            except Exception as e2:
                LOGGER.warning(f"[Pyrogram Reconnect] Session retry failed: {e2}")
        finally:
            self._restart_in_progress = False

    PgSession.restart = _guarded_restart
    PgSession._reconnect_guard_installed = True
    try:
        PgSession.START_TIMEOUT = max(int(getattr(PgSession, "START_TIMEOUT", 2)), 10)
        PgSession.WAIT_TIMEOUT = max(int(getattr(PgSession, "WAIT_TIMEOUT", 15)), 30)
        PgSession.PING_INTERVAL = max(int(getattr(PgSession, "PING_INTERVAL", 5)), 12)
    except Exception:
        pass
    LOGGER.info("[Pyrogram Reconnect] Guard installed (serialized restarts, START_TIMEOUT=10s, WAIT_TIMEOUT=30s, PING_INTERVAL=12s)")


def _build_bot_client(session_string: str = "") -> Client:
    common = dict(
        api_id=Config.API_ID,
        api_hash=Config.API_HASH,
        sleep_threshold=30,
        plugins=dict(root="plugins"),
        workers=4,
        max_concurrent_transmissions=2,
        in_memory=True,
    )
    if session_string:
        return Client("Bot", session_string=session_string, **common)
    return Client("Bot", bot_token=Config.BOT_TOKEN, **common)


bot = None


async def _start_bot_with_rotation():
    """Reuse MongoDB-saved Pyrogram session for 4 deploys before creating a fresh auth key."""
    bot_key = _get_bot_session_key()
    saved_session = ""
    prev_count = 0
    try:
        state = await db_instance.get_bot_session_state(bot_key)
        saved_session = str(state.get("session_string") or "").strip()
        prev_count = int(state.get("deploy_count") or 0)
    except Exception as db_err:
        LOGGER.warning(f"Could not read saved bot session state: {db_err}")

    use_saved = bool(saved_session) and 0 < prev_count < AUTH_KEY_ROTATE_EVERY
    if use_saved:
        LOGGER.info(
            f"[BotSession] Reusing saved auth key (deploy {prev_count + 1}/{AUTH_KEY_ROTATE_EVERY})"
        )
    elif saved_session and prev_count >= AUTH_KEY_ROTATE_EVERY:
        LOGGER.info(
            f"[BotSession] Reached {prev_count}/{AUTH_KEY_ROTATE_EVERY} deploys — generating fresh auth key"
        )
    else:
        LOGGER.info("[BotSession] No saved session — generating fresh auth key")

    client = _build_bot_client(saved_session if use_saved else "")
    used_saved = use_saved
    while True:
        try:
            await client.start()
            break
        except FloodWait as e:
            wait = int(e.value) + 5
            print(f"FLOOD_WAIT on login: sleeping {wait}s", flush=True)
            await asyncio.sleep(wait)
        except _INVALID_SESSION_ERRORS as sess_err:
            if not used_saved:
                raise
            LOGGER.warning(f"[BotSession] Saved session invalid ({type(sess_err).__name__}), creating fresh auth key...")
            try:
                await client.stop()
            except Exception:
                pass
            used_saved = False
            client = _build_bot_client("")

    try:
        if used_saved:
            new_count = prev_count + 1
            await db_instance.save_bot_session_state(bot_key, saved_session, new_count)
            LOGGER.info(f"[BotSession] Saved session reused (deploy {new_count}/{AUTH_KEY_ROTATE_EVERY})")
        else:
            exported = await client.export_session_string()
            if exported:
                await db_instance.save_bot_session_state(bot_key, exported, 1)
                LOGGER.info(f"[BotSession] Fresh auth key stored (deploy 1/{AUTH_KEY_ROTATE_EVERY})")
    except Exception as save_err:
        LOGGER.warning(f"Could not persist bot session state: {save_err}")

    return client


async def main():
    global bot
    tasks = []
    bot_started = False

    try:
        _install_pyrogram_reconnect_guard()
        bot = await _start_bot_with_rotation()
        bot_started = True

        bot.add_handler(MessageHandler(debug_message, filters.private), group=99)

        bot_info = await bot.get_me()
        print(f"BOT STARTED: @{bot_info.username}", flush=True)

        if getattr(Config, "ADMIN_ID", None):
            try:
                await bot.send_message(
                    int(Config.ADMIN_ID),
                    f"<blockquote><b>⚡ LEO MEDIA DOWNLOADER ONLINE</b></blockquote>\n\n"
                    f"<blockquote>🖥 <b>Host:</b> <code>{socket.gethostname()}</code>\n"
                    f"🤖 <b>Bot:</b> @{bot_info.username}</blockquote>\n\n"
                    f"<code>/start</code> • <code>/stop</code> • <code>/reupload</code> • <code>/delbatch</code>"
                )
                print("STARTUP MESSAGE SENT", flush=True)
            except Exception as e:
                print(f"STARTUP MESSAGE FAILED: {e!r}", flush=True)

        # Startup auto-recovery disabled to prevent 429 rate limits on restart; use /reupload <batch_id> manually
        try:
            await db_instance.ensure_indexes()
        except Exception as idx_err:
            LOGGER.warning(f"Failed to ensure MongoDB indexes on startup: {idx_err}")
        try:
            await load_rate_limit_state()
        except Exception as rl_err:
            LOGGER.warning(f"Failed to restore rate-limit cooldowns on startup: {rl_err}")
        try:
            await load_and_apply_ui_config()
        except Exception as ui_err:
            LOGGER.warning(f"Failed to load saved UI config on startup: {ui_err}")
        tasks.append(asyncio.create_task(keep_alive_ping()))
        tasks.append(asyncio.create_task(start_daily_schedulers(bot)))
        tasks.append(asyncio.create_task(sync_appxapis_to_db(db_instance.client)))
        print("KEEP-ALIVE & DAILY SCHEDULERS STARTED", flush=True)

        await asyncio.Event().wait()

    except Exception:
        LOGGER.exception("Bot runtime error")
        raise

    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if bot_started:
            await bot.stop()
        print("BOT STOPPED", flush=True)


if __name__ == "__main__":
    threading.Thread(target=run_flask, daemon=True).start()

    try:
        loop.run_until_complete(main())
    except KeyboardInterrupt:
        LOGGER.info("Bot stopped manually")
    except Exception:
        LOGGER.exception("Bot startup failed")