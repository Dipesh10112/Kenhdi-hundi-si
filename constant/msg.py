"""
constant/msg.py - All Bot UI Messages, Prompts & Caption Templates
"""

START_MSG = """<blockquote><b>⚡ LEO MEDIA DOWNLOADER</b>
<i>High-Speed AppX &amp; ClassX Course Archiver</i></blockquote>

<b>✨ What You Can Do</b>
<blockquote>• 🔐 <b>One-Tap Saved Logins</b> — Reuse saved sessions instantly
• 📂 <b>Smart Topic Routing</b> — Auto-creates chapter Forum Topics
• 🎥 <b>16x Media + Multi-PDF + Quiz</b> — Videos, notes &amp; interactive HTML tests
• 🔄 <b>Zero-Command Auto-Retry</b> — Auto-refreshes expired links</blockquote>

👇 <i>Tap <b>Select AppX / ClassX App</b> below to get started.</i>"""


HELP_MSG = """<blockquote><b>📖 HELP &amp; COMMAND GUIDE</b>
<i>LEO MEDIA DOWNLOADER</i></blockquote>

<b>🚀 Quick Start</b>
<blockquote>1. Tap <b>Select AppX / ClassX App</b> and pick your platform (A–Z).
2. Sign in once (or tap <b>Use Saved Login</b> next time).
3. Choose batch, subjects, quality, schedule &amp; target Group/Channel.
4. Sit back — failed or expired links auto-retry in the background.</blockquote>

<b>🛠 User Commands</b>
<blockquote expandable>• <code>/start</code> — Open main menu &amp; app selector
• <code>/help</code> — View this guide
• <code>/stop</code> or <code>/stop &lt;batch_id&gt;</code> — Stop &amp; unlock active download
• <code>/cancel</code> — Cancel current login/setup prompt
• <code>/reupload &lt;batch_id&gt;</code> — Re-send batch to same group
• <code>/reupload &lt;batch_id&gt; &lt;group_id&gt;</code> — Forward batch to new group
• <code>/autoupload &lt;batch_id&gt; &lt;HH:MM|off&gt;</code> — Daily IST auto-sync
• <code>/cleandups &lt;batch_id&gt; [preview]</code> — Scan &amp; delete Telegram duplicates
• <code>/delbatch &lt;batch_id&gt;</code> — Remove a saved batch (PM)
• <code>/id</code> — View User ID, Chat ID &amp; Topic ID
• <code>/legal</code> — View legal disclaimer</blockquote>

<b>👑 Admin Commands</b>
<blockquote expandable>• <code>/adduser &lt;user_id&gt; [days]</code> — Authorize user (0 = Lifetime)
• <code>/deluser &lt;user_id&gt;</code> — Revoke user access
• <code>/users</code> — List authorized users &amp; validity
• <code>/shortener</code> — Manage URL shortener verification
• <code>/ui</code> — Live UI customizer (texts, captions, buttons, colors)
• <code>/restart</code> — Restart the bot</blockquote>"""


LEGAL_DISCLAIMER = """<blockquote><b>⚖️ LEGAL DISCLAIMER</b>
<i>LEO MEDIA DOWNLOADER</i></blockquote>

<blockquote>• Designed strictly for personal educational backup and offline study of courses you legitimately own or are enrolled in.
• We do not host, pirate, or distribute copyrighted content.
• Users are solely responsible for complying with each platform's Terms of Service.</blockquote>"""


# ==========================================
# LOGIN & BATCH SETUP PROMPTS
# ==========================================
LOGIN_OPTIONS = """<blockquote><b>🔐 COACHING ACCOUNT LOGIN</b></blockquote>

Send your credentials in any format below:
<blockquote>• <b>ID &amp; Password:</b> <code>email_or_phone*password</code>
• <b>Mobile OTP:</b> <code>+919876543210</code> <i>(or 10-digit number)</i>
• <b>JWT Token:</b> Paste your <code>eyJ...</code> token directly</blockquote>

⏳ <i>Waiting for input (5m timeout) • Send <code>/cancel</code> to abort</i>"""

OTP_SENT = """<blockquote><b>📲 OTP SENT SUCCESSFULLY</b></blockquote>

Check your SMS or WhatsApp and send the <b>OTP code</b> now.

⏳ <i>Expires in 120s • Send <code>/cancel</code> to abort</i>"""

LOGIN_SUCCESS = """<blockquote><b>✅ LOGIN SUCCESSFUL</b></blockquote>

⏳ <i>{}</i>"""

LOGIN_ERROR = """<blockquote><b>❌ LOGIN FAILED</b></blockquote>

<b>Reason:</b> <code>{}</code>

<i>Tap the app again from the menu to retry.</i>"""

INVALID_TOKEN = """<blockquote><b>❌ INVALID CREDENTIALS FORMAT</b></blockquote>

Please send a valid <b>JWT token</b>, <code>phone*password</code>, or a <b>mobile number</b> for OTP login."""

BATCH_SELECTION = """<blockquote><b>📚 SELECT YOUR BATCH</b></blockquote>

Send any of the following from the list above:
<blockquote>• <b>Serial Number</b> — e.g. <code>1</code>
• <b>Batch ID</b> — e.g. <code>1042</code>
• <b>Batch Name</b> — partial or full name</blockquote>

<i>Send <code>/cancel</code> to abort</i>"""

SCHEDULE_TIME = """<blockquote><b>⏰ DAILY AUTO-UPDATE (OPTIONAL)</b></blockquote>

Enter a daily check time in 24-hour <b>IST</b> format:
<blockquote>• Example: <code>22:30</code> or <code>07:00</code>
• Skip: Send <code>no</code></blockquote>"""

INVALID_TIME_FORMAT = """<blockquote><b>❌ INVALID TIME FORMAT</b></blockquote>

Use 24-hour <code>HH:MM</code> format (e.g. <code>21:00</code>) or send <code>no</code> to skip."""

CREDIT_OPTIONS = """<b>🏷 Credit Name &amp; Link (Optional)</b>

Send your custom credit name with an optional link (replaces <b>LEO UPLOADER</b> in file captions):
• <code>My Name | https://t.me/MyChannel</code> <i>(Name + Link)</i>
• <code>My Name | @MyChannel</code> <i>(Name + Username link)</i>
• <code>My Name</code> or <code>@MyChannel</code> <i>(Name only — ya text par Telegram link laga kar bhejein)</i>

Send <code>no</code> to use default <b>LEO UPLOADER</b>:"""

THUMBNAIL_OPTIONS = """<blockquote><b>🖼 VIDEO THUMBNAIL SETTINGS</b></blockquote>

Choose how video thumbnails should be applied:
<blockquote>• <b>🔗 Direct Image URL</b> — Custom <code>https://...</code> image
• <b>🖼 Send Photo</b> — Upload a Telegram photo
• <b>📱 App Video Thumbnail</b> — Auto-fetch from course
• <b>🚫 Without Thumbnail</b> — Video frame preview only</blockquote>"""

GROUP_SETUP = """<blockquote><b>👥 TARGET GROUP / CHANNEL ID</b></blockquote>

Send the Telegram <b>Group / Supergroup ID</b> <i>(Topics supported)</i> or <b>Channel ID</b> where this bot is an <b>Admin</b>:
<blockquote>• Example: <code>-1001234567890</code></blockquote>"""

CONFIRM_CONFIG = """<blockquote><b>✅ BATCH CONFIGURATION SAVED</b></blockquote>

<blockquote>📱 <b>App:</b> {}
🆔 <b>Batch ID:</b> <code>{}</code>
📚 <b>Batch:</b> {}
👥 <b>Target:</b> <code>{}</code>
🎞 <b>Quality:</b> {}
⏰ <b>Schedule:</b> {}
🏷 <b>Credit:</b> {}</blockquote>

🚀 <i>Launching live extraction &amp; upload pipeline...</i>"""


# ==========================================
# MEDIA CAPTION STYLES (1: Classic Hybrid, 2: Original Classic, 3: Academy Box, 4: Modern Card)
# ==========================================
FIXED_VIDEO_CAPTION = (
    "<blockquote>🎥 <b>VIDEO ID: #{file_id}</b>  •  <code>{date}</code></blockquote>\n\n"
    "<b>📌 Title:</b> ({topic}) {title} [{date}] [{uploader_link}].mp4\n\n"
    "<blockquote expandable>"
    "<b>📂 Topic Name :</b> {topic}\n\n"
    "<b>📁 Folder :</b> {folder}\n\n"
    "<b>📖 Subject Name :</b> {subject}\n\n"
    "<b>📚 Batch Name :</b> {batch}"
    "</blockquote>\n\n"
    "<b>⚡ Downloaded by:</b> {downloaded_by}"
)

FIXED_PDF_CAPTION = (
    "<blockquote>📄 <b>FILE ID: #{file_id}</b>  •  <code>{date}</code></blockquote>\n\n"
    "<b>📌 Title:</b> ({topic}) {title} [{date}] [{uploader_link}].pdf\n\n"
    "<blockquote expandable>"
    "<b>📂 Topic Name :</b> {topic}\n\n"
    "<b>📁 Folder :</b> {folder}\n\n"
    "<b>📖 Subject Name :</b> {subject}\n\n"
    "<b>📚 Batch Name :</b> {batch}"
    "</blockquote>\n\n"
    "<b>⚡ Downloaded by:</b> {downloaded_by}"
)

FIXED_QUIZ_CAPTION = (
    "<blockquote>📝 <b>HTML ID: #{file_id}</b>  •  <code>{date}</code></blockquote>\n\n"
    "<b>📌 Title:</b> ({topic}) {title} [{date}] [{uploader_link}].html\n\n"
    "<blockquote expandable>"
    "<b>📂 Topic Name :</b> {topic}\n\n"
    "<b>📁 Folder :</b> {folder}\n\n"
    "<b>📖 Subject Name :</b> {subject}\n\n"
    "<b>📚 Batch Name :</b> {batch}\n\n"
    "<b>🧠 Quiz Details :</b> {quiz_details}"
    "</blockquote>\n\n"
    "<b>⚡ Downloaded by:</b> {downloaded_by}"
)

CLASSIC_VIDEO_CAPTION = (
    "╭━━━━━━━━━━━╮\n"
    "<b>🎥 VIDEO ID: {file_id}</b>\n"
    "╰━━━━━━━━━━━╯\n\n"
    "<b>📌 Title:</b> ({topic}) {title} [{date}] [{uploader_link}].mp4\n\n"
    "<blockquote expandable>"
    "<b>📂 Topic Name :</b> {topic}\n\n"
    "<b>📁 Folder :</b> {folder}\n\n"
    "<b>📖 Subject Name :</b> {subject}\n\n"
    "<b>📚 Batch Name :</b> {batch}"
    "</blockquote>\n\n"
    "<b>⚡ Downloaded by:</b> {downloaded_by}"
)

CLASSIC_PDF_CAPTION = (
    "╭━━━━━━━━━━━╮\n"
    "<b>📄 FILE ID: {file_id}</b>\n"
    "╰━━━━━━━━━━━╯\n\n"
    "<b>📌 Title:</b> ({topic}) {title} [{date}] [{uploader_link}].pdf\n\n"
    "<blockquote expandable>"
    "<b>📂 Topic Name :</b> {topic}\n\n"
    "<b>📁 Folder :</b> {folder}\n\n"
    "<b>📖 Subject Name :</b> {subject}\n\n"
    "<b>📚 Batch Name :</b> {batch}"
    "</blockquote>\n\n"
    "<b>⚡ Downloaded by:</b> {downloaded_by}"
)

CLASSIC_QUIZ_CAPTION = (
    "╭━━━━━━━━━━━╮\n"
    "<b>📝 HTML ID: {file_id}</b>\n"
    "╰━━━━━━━━━━━╯\n\n"
    "<b>📌 Title:</b> ({topic}) {title} [{date}] [{uploader_link}].html\n\n"
    "<blockquote expandable>"
    "<b>📂 Topic Name :</b> {topic}\n\n"
    "<b>📁 Folder :</b> {folder}\n\n"
    "<b>📖 Subject Name :</b> {subject}\n\n"
    "<b>📚 Batch Name :</b> {batch}\n\n"
    "<b>🧠 Quiz Details :</b> {quiz_details}"
    "</blockquote>\n\n"
    "<b>⚡ Downloaded by:</b> {downloaded_by}"
)

BOXED_VIDEO_CAPTION = (
    "<b>╭─ 🎥 VIDEO ID: #{file_id} ─╮</b>\n\n"
    "<b>📌 Title:</b> ({topic}) {title} [{date}] [{uploader_link}].mp4\n\n"
    "<blockquote expandable>"
    "<b>📂 Topic Name :</b> {topic}\n\n"
    "<b>📁 Folder :</b> {folder}\n\n"
    "<b>📖 Subject Name :</b> {subject}\n\n"
    "<b>📚 Batch Name :</b> {batch}"
    "</blockquote>\n\n"
    "<b>⚡ Downloaded by:</b> {downloaded_by}"
)

BOXED_PDF_CAPTION = (
    "<b>╭─ 📄 FILE ID: #{file_id} ─╮</b>\n\n"
    "<b>📌 Title:</b> ({topic}) {title} [{date}] [{uploader_link}].pdf\n\n"
    "<blockquote expandable>"
    "<b>📂 Topic Name :</b> {topic}\n\n"
    "<b>📁 Folder :</b> {folder}\n\n"
    "<b>📖 Subject Name :</b> {subject}\n\n"
    "<b>📚 Batch Name :</b> {batch}"
    "</blockquote>\n\n"
    "<b>⚡ Downloaded by:</b> {downloaded_by}"
)

BOXED_QUIZ_CAPTION = (
    "<b>╭─ 📝 HTML ID: #{file_id} ─╮</b>\n\n"
    "<b>📌 Title:</b> ({topic}) {title} [{date}] [{uploader_link}].html\n\n"
    "<blockquote expandable>"
    "<b>📂 Topic Name :</b> {topic}\n\n"
    "<b>📁 Folder :</b> {folder}\n\n"
    "<b>📖 Subject Name :</b> {subject}\n\n"
    "<b>📚 Batch Name :</b> {batch}\n\n"
    "<b>🧠 Quiz Details :</b> {quiz_details}"
    "</blockquote>\n\n"
    "<b>⚡ Downloaded by:</b> {downloaded_by}"
)

MODERN_VIDEO_CAPTION = (
    "<blockquote>🎬 <b>LECTURE #{file_id}</b>  •  <code>{date}</code></blockquote>\n\n"
    "<b>{title}</b>\n"
    "<i>{subject} ▸ {topic}</i>\n\n"
    "<blockquote expandable>"
    "📂 <b>Topic:</b> {topic}\n"
    "📁 <b>Folder:</b> {folder}\n"
    "📖 <b>Subject:</b> {subject}\n"
    "📚 <b>Batch:</b> {batch}"
    "</blockquote>\n\n"
    "⚡ <b>Uploaded by:</b> {downloaded_by}"
)

MODERN_PDF_CAPTION = (
    "<blockquote>📄 <b>NOTES #{file_id}</b>  •  <code>{date}</code></blockquote>\n\n"
    "<b>{title}</b>\n"
    "<i>{subject} ▸ {topic}</i>\n\n"
    "<blockquote expandable>"
    "📂 <b>Topic:</b> {topic}\n"
    "📁 <b>Folder:</b> {folder}\n"
    "📖 <b>Subject:</b> {subject}\n"
    "📚 <b>Batch:</b> {batch}"
    "</blockquote>\n\n"
    "⚡ <b>Uploaded by:</b> {downloaded_by}"
)

MODERN_QUIZ_CAPTION = (
    "<blockquote>📝 <b>QUIZ #{file_id}</b>  •  <code>{date}</code></blockquote>\n\n"
    "<b>{title}</b>\n"
    "<i>{subject} ▸ {topic}</i>\n\n"
    "<blockquote expandable>"
    "📂 <b>Topic:</b> {topic}\n"
    "📁 <b>Folder:</b> {folder}\n"
    "📖 <b>Subject:</b> {subject}\n"
    "📚 <b>Batch:</b> {batch}\n"
    "🧠 <b>Quiz:</b> {quiz_details}"
    "</blockquote>\n\n"
    "⚡ <b>Uploaded by:</b> {downloaded_by}"
)

CAPTION_STYLES = {
    "1": {
        "name": "Classic Hybrid",
        "video": FIXED_VIDEO_CAPTION,
        "pdf": FIXED_PDF_CAPTION,
        "quiz": FIXED_QUIZ_CAPTION,
    },
    "2": {
        "name": "Original Classic",
        "video": CLASSIC_VIDEO_CAPTION,
        "pdf": CLASSIC_PDF_CAPTION,
        "quiz": CLASSIC_QUIZ_CAPTION,
    },
    "3": {
        "name": "Academy Box",
        "video": BOXED_VIDEO_CAPTION,
        "pdf": BOXED_PDF_CAPTION,
        "quiz": BOXED_QUIZ_CAPTION,
    },
    "4": {
        "name": "Modern Card",
        "video": MODERN_VIDEO_CAPTION,
        "pdf": MODERN_PDF_CAPTION,
        "quiz": MODERN_QUIZ_CAPTION,
    },
}

VIDEO_CAPTION_V2 = FIXED_VIDEO_CAPTION
PDF_CAPTION_V2 = FIXED_PDF_CAPTION
QUIZ_CAPTION_V2 = FIXED_QUIZ_CAPTION

YT_VIDEO_CAPTION = """<blockquote><b>▶️ YOUTUBE LECTURE</b></blockquote>

<i>Tap the button below to watch this lecture directly on YouTube:</i>"""

LAST_BATCH_COMPLETED = """<blockquote><b>🎉 BATCH UPLOAD COMPLETED</b></blockquote>

<blockquote>🆔 <b>Batch ID:</b> <code>{}</code>
📚 <b>Batch:</b> {}
📄 <b>PDFs / Quizzes:</b> <code>{}</code>
🎥 <b>Videos:</b> <code>{}</code></blockquote>"""