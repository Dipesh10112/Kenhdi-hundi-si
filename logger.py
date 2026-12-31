import logging
##Code Written By @ItsMeMaster
# Configure logging
logging.basicConfig(level=logging.INFO)
# Suppress noisy INFO connect/disconnect chatter from short-lived Pyrogram media sessions.
logging.getLogger("pyrogram.session").setLevel(logging.WARNING)
logging.getLogger("pyrogram.connection").setLevel(logging.WARNING)
LOGGER = logging.getLogger("AUTO_UPDATER")
LOGGER.info("Live log streaming to telegram.") 