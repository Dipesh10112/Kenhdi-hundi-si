import os
##Code Written By @ItsMeMaster


def _int(name, default=0):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


class Config(object):
    # --- Secrets: Set in  Render ke Environment tab ---
    BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
    API_ID = _int("API_ID")
    API_HASH = os.environ.get("API_HASH", "").strip()
    DB_URL = os.environ.get("DB_URL", "").strip()

    # --- Settings ---
    DB_NAME = os.environ.get("DB_NAME", "Cluster0")
    ADMIN_ID = _int("ADMIN_ID", _int("OWNER", 8195746277))
    # Separate private log supergroup. LOG_CHANNEL remains a backward-compatible fallback.
    LOG_GROUP_ID = os.environ.get("LOG_GROUP_ID", os.environ.get("LOG_CHANNEL", "-1004365720978")).strip()
    LOG_CHANNEL = LOG_GROUP_ID
    USERLINK = os.environ.get("USERLINK", "https://t.me/dddddiuhdd")
    TUTORIAL_VIDEO = os.environ.get("TUTORIAL_VIDEO", "https://t.me/testing_extractor6554bot")


# Clear error for missing values, so that the cause of a crash is visible in the logs
_missing = [k for k in ("BOT_TOKEN", "API_ID", "API_HASH", "DB_URL") if not getattr(Config, k)]
if _missing:
    raise RuntimeError(f"Missing environment variables: {', '.join(_missing)}")
