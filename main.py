import os
import socket
import asyncio
import threading
import aiohttp

# Enable uvloop on Linux for high-speed network & event loop I/O BEFORE creating loop/Client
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
from pyrogram.errors import FloodWait
from pyrogram.handlers import MessageHandler

from listener import Client
from config import Config
from logger import LOGGER
from master.database import db_instance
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
    """Self-ping Render external URL every 10 minutes to prevent 15-min idle sleep."""
    url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if not url:
        LOGGER.warning("RENDER_EXTERNAL_URL not found; relying on external monitor (UptimeRobot/Cron-job).")
        return

    while True:
        await asyncio.sleep(600)  # 10 minutes
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=15) as resp:
                    LOGGER.info(f"Keep-alive self-ping status: {resp.status}")
        except Exception as e:
            LOGGER.warning(f"Keep-alive ping failed: {e}")


async def debug_message(client, message):
    print(
        f"INCOMING MESSAGE: {message.text or message.caption or 'Non-text message'}",
        flush=True
    )


bot = Client(
    "Bot",
    bot_token=Config.BOT_TOKEN,
    api_id=Config.API_ID,
    api_hash=Config.API_HASH,
    sleep_threshold=30,
    plugins=dict(root="plugins"),
    workers=24,
    max_concurrent_transmissions=8,
)


async def main():
    tasks = []
    bot_started = False

    try:
        while True:
            try:
                await bot.start()
                break
            except FloodWait as e:
                wait = int(e.value) + 5
                print(f"FLOOD_WAIT on login: sleeping {wait}s", flush=True)
                await asyncio.sleep(wait)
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