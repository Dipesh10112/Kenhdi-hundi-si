"""
constant/msg.py - All Bot UI Messages, Prompts & Caption Templates
"""

START_MSG = """<b>⚡ Welcome to GUTS MEDIA DOWNLOADER!</b>

An automated, high-speed AppX & ClassX course archiver built for clean Telegram Forum Topic organization.

<b>✨ Key Features:</b>
• 🔐 <b>One-Tap Saved Logins</b> — Reuse saved coaching sessions instantly
• 📂 <b>Smart Chapter Topic Routing</b> — Auto-creates Forum Topics by Chapter Name
• 🎥 <b>16x High-Speed Video + Multi-PDF + Quiz (.html)</b> support
• 🔄 <b>Zero-Command Auto-Retry</b> — Automatically refreshes & retries failed links

👇 <i>Tap <b>Select AppX / ClassX App</b> below to get started!</i>

🛠 <i>Developer: <b>GUTS MEDIA DOWNLOADER</b></i>"""


HELP_MSG = """<b>📖 GUTS MEDIA DOWNLOADER — HELP & COMMANDS</b>

<b>🚀 How It Works (Smart Automated Flow):</b>
1. Tap <b>📚 Select AppX / ClassX App</b> and choose your coaching platform (A–Z).
2. <b>One-Tap Saved Login:</b> If you logged in earlier, choose <b>✅ Use Saved Login</b>, <b>🗑️ Remove Login</b>, or <b>➕ New Login</b>.
3. Select your batch, set optional schedule/credit/thumbnail, and enter your target <b>Group ID</b>.
4. <b>Smart Resume / Re-Upload Detection:</b>
   • <i>Same Group:</i> Choose <b>▶️ Resume From Where Stopped</b> or <b>♻️ Full Re-Upload</b>.
   • <i>New Group:</i> Confirm to upload the full batch from start to end.
5. <b>Zero-Command Auto-Retry:</b> Failed links automatically refresh and retry in the background—no manual <code>/retry</code> needed.

<b>🛠 Available Commands:</b>
• <code>/start</code> — Open main menu & app selector
• <code>/help</code> — Show this help guide
• <code>/stop</code> or <code>/stop &lt;batch_id&gt;</code> — Immediately stop & unlock running batch
• <code>/reupload &lt;batch_id&gt;</code> — Re-send all lectures to same group
• <code>/reupload &lt;batch_id&gt; &lt;new_group_id&gt;</code> — Forward/upload full batch to a new group
• <code>/id</code> — Check your User ID, Chat ID & Forum Topic ID
• <code>/legal</code> — View legal disclaimer

<b>👑 Admin Commands:</b>
• <code>/adduser &lt;user_id&gt; [days]</code> — Authorize a user (0 or blank = Lifetime)
• <code>/deluser &lt;user_id&gt;</code> — Revoke user access
• <code>/users</code> — List all authorized users
• <code>/restart</code> — Restart the bot

🛠 <i>Developer: <b>GUTS MEDIA DOWNLOADER</b></i>"""


LEGAL_DISCLAIMER = """<b>⚖️ LEGAL DISCLAIMER</b>

<b>GUTS MEDIA DOWNLOADER</b> is an automation utility designed strictly for personal educational backup and offline study of courses you have legitimately purchased or enrolled in.

• We do not host, pirate, or distribute copyrighted content.
• Users are solely responsible for complying with the Terms of Service of their respective educational platforms.

🛠 <i>Developer: <b>GUTS MEDIA DOWNLOADER</b></i>"""


# ==========================================
# LOGIN & BATCH SETUP PROMPTS
# ==========================================
LOGIN_OPTIONS = """<b>🔐 Login to Your Coaching Account</b>

Send your credentials in any of the following formats:
• <b>ID & Password:</b> <code>email_or_phone*password</code>
• <b>OTP Login:</b> <code>+919876543210</code> (or 10-digit number)
• <b>Direct JWT Token:</b> Paste your <code>eyJ...</code> authorization token

⏳ <i>Waiting for your input (5 mins timeout)...</i>"""

OTP_SENT = """<b>📲 OTP Sent Successfully!</b>

Please check your SMS/WhatsApp and send the <b>OTP code</b> now (120s timeout)..."""

LOGIN_SUCCESS = """✅ <b>Login Successful!</b>

⏳ <i>{}</i>"""

LOGIN_ERROR = """❌ <b>Login Failed!</b>

<b>Reason:</b> <code>{}</code>
<i>Please click the app again to retry.</i>"""

INVALID_TOKEN = """❌ <b>Invalid Token Format!</b>

Please send a valid JWT token, <code>phone*password</code>, or mobile number for OTP."""

BATCH_SELECTION = """<b>📚 Select Your Batch</b>

Send the <b>Serial Number</b> (e.g. <code>1</code>), <b>Batch ID</b>, or <b>Batch Name</b> from the list above:"""

SCHEDULE_TIME = """<b>⏰ Daily Auto-Update Schedule (Optional)</b>

Enter daily check time in 24-hour <code>HH:MM</code> format (IST, e.g. <code>22:30</code>), or send <code>no</code> to skip:"""

INVALID_TIME_FORMAT = """❌ <b>Invalid Time Format!</b>

Please use <code>HH:MM</code> (e.g. <code>21:00</code>) or send <code>no</code>."""

CREDIT_OPTIONS = """<b>🏷 Watermark / Credit Name (Optional)</b>

Send your custom credit/channel name (e.g. <code>@MyChannel</code>), or send <code>no</code> to use default:"""

THUMBNAIL_OPTIONS = """<b>🖼 Custom Video Thumbnail (Optional)</b>

Send a direct image URL (<code>https://...</code>) for video thumbnails, or send <code>no</code> for auto-generated thumbnail:"""

GROUP_SETUP = """<b>👥 Target Group / Channel ID</b>

Send the Telegram <b>Group / Supergroup ID</b> (with Topics enabled) <b>OR Channel ID</b> (e.g. <code>-1001234567890</code>) where the bot is Admin:"""

CONFIRM_CONFIG = """✅ <b>Batch Configuration Saved!</b>

📱 <b>App:</b> {}
🆔 <b>Batch ID:</b> <code>{}</code>
📚 <b>Batch:</b> {}
👥 <b>Target Group:</b> <code>{}</code>
🎞 <b>Resolution:</b> {}
⏰ <b>Daily Schedule:</b> {}
🏷 <b>Credit:</b> {}

🚀 <i>Starting live extraction & upload pipeline...</i>"""


# ==========================================
# CAPTION STYLES (TYPE 1, 2, 3) & MEDIA CAPTIONS
# ==========================================
CAPTION_STYLE_PREVIEW = """<b>🎨 Choose Live Caption Style</b>

Select how you want your uploaded Videos & PDFs to be formatted:

<b>1️⃣ Type 1 (Clean Classic):</b>
<blockquote>🎬 <b>Title:</b> Lecture 01 - Introduction
📚 <b>Course:</b> Target Batch
📂 <b>Chapter:</b> Basics
📅 <b>Date:</b> 08-12-2026
⚡ <b>Uploaded By:</b> GUTS MEDIA DOWNLOADER</blockquote>

<b>2️⃣ Type 2 (Modern Box):</b>
<blockquote>🎥 <b>Lecture 01 - Introduction</b>
━━━━━━━━━━━━━━━━━━
📘 <b>Batch:</b> Target Batch
🗂 <b>Topic:</b> Basics
🕒 <b>Added:</b> 08-12-2026
🛡 <b>Credit:</b> GUTS MEDIA DOWNLOADER</blockquote>

<b>3️⃣ Type 3 (Minimal Compact):</b>
<blockquote><b>Lecture 01 - Introduction</b>
📚 Target Batch • 📂 Basics
📅 08-12-2026 | ⚡ GUTS MEDIA DOWNLOADER</blockquote>

👇 <i>Tap a button below to apply immediately:</i>"""


CAPTION_STYLES = {
    "1": {
        "name": "Clean Classic",
        "video": (
            "🎬 <b>Title:</b> {}\n"
            "📚 <b>Course:</b> {}\n"
            "📂 <b>Chapter:</b> {}\n"
            "📅 <b>Date:</b> {}\n"
            "⚡ <b>Uploaded By:</b> {}"
        ),
        "pdf": (
            "📄 <b>Title:</b> {}\n"
            "📚 <b>Course:</b> {}\n"
            "📂 <b>Chapter:</b> {}\n"
            "📅 <b>Date:</b> {}\n"
            "⚡ <b>Uploaded By:</b> {}"
        ),
    },
    "2": {
        "name": "Modern Box",
        "video": (
            "🎥 <b>{}</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "📘 <b>Batch:</b> {}\n"
            "🗂 <b>Topic:</b> {}\n"
            "🕒 <b>Added:</b> {}\n"
            "🛡 <b>Credit:</b> {}"
        ),
        "pdf": (
            "📑 <b>{}</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "📘 <b>Batch:</b> {}\n"
            "🗂 <b>Topic:</b> {}\n"
            "🕒 <b>Added:</b> {}\n"
            "🛡 <b>Credit:</b> {}"
        ),
    },
    "3": {
        "name": "Minimal Compact",
        "video": (
            "🎬 <b>{}</b>\n"
            "📚 {} • 📂 {}\n"
            "📅 {} | ⚡ {}"
        ),
        "pdf": (
            "📄 <b>{}</b>\n"
            "📚 {} • 📂 {}\n"
            "📅 {} | ⚡ {}"
        ),
    },
}

VIDEO_CAPTION_V2 = CAPTION_STYLES["1"]["video"]
PDF_CAPTION_V2 = CAPTION_STYLES["1"]["pdf"]

YT_VIDEO_CAPTION = """▶️ <b>YouTube Lecture Link</b>

Tap the button below to watch this lecture directly on YouTube:"""

LAST_BATCH_COMPLETED = """🎉 <b>Batch Upload Completed!</b>

🆔 <b>Batch ID:</b> <code>{}</code>
📚 <b>Batch:</b> {}
📄 <b>Total PDFs/Quizzes:</b> <code>{}</code>
🎥 <b>Total Videos:</b> <code>{}</code>"""