import os
##Code Written By @ItsMeMaster


def _int(name, default=0):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _float(name, default=0.0):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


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

    # --- URL Shortener Verification (4-Hour Access Pass) ---
    SHORTENER_ENABLED = os.environ.get("SHORTENER_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
    SHORTENER_URL = os.environ.get("SHORTENER_URL", "https://vplink.in/api").strip()
    SHORTENER_API = os.environ.get("SHORTENER_API", "534f3188e7f69e101b774c41f7021d24d56d39d9").strip()
    VERIFY_EXPIRE_HOURS = _float("VERIFY_EXPIRE_HOURS", 4.0)

    # --- Optional Hosting Metadata (shown in Admin-only Bot Stats) ---
    HOST_PLATFORM = os.environ.get("HOST_PLATFORM", "").strip()
    HOST_EMAIL = os.environ.get("HOST_EMAIL", "").strip()


# Clear error for missing values, so that the cause of a crash is visible in the logs
_missing = [k for k in ("BOT_TOKEN", "API_ID", "API_HASH", "DB_URL") if not getattr(Config, k)]
if _missing:
    raise RuntimeError(f"Missing environment variables: {', '.join(_missing)}")
