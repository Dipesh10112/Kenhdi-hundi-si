"""
constant/msg.py - All Bot UI Messages, Prompts & Caption Templates
"""

START_MSG = """<blockquote><b>⚡ LEO MEDIA DOWNLOADER</b>
<i>High-Speed AppX &amp; ClassX Course Archiver</i></blockquote>

<b>✨ Features</b>
<blockquote>• 🔐 Saved Logins • 📂 Forum Topics • 🎥 Video+PDF+Quiz • 🔄 Auto-Retry</blockquote>

<b>🚀 Kaise Use Karein (Quick Guide)</b>
<blockquote expandable>1. <b>App &amp; Login:</b> <b>Select AppX / ClassX App</b> ya <b>Direct AppX API Login</b> → <code>phone*pass</code>, OTP, JWT ya Saved Login use karein (<code>/cancel</code> sirf prompt rokta hai).
2. <b>Batch &amp; Folders:</b> Batch pick karein. Folder batch me <code>1,3</code> / <code>all</code>, andar jaane ko <code>open 3</code>, multi-pick ko <code>add 1,2</code>, upar ko <code>back</code>, save ko <code>done</code>.
3. <b>Setup:</b> Schedule (<code>HH:MM</code>/<code>no</code>), Credit+Link, Thumbnail aur Group/Channel ID dein (bot ko <b>Admin</b> banayein).
4. <b>Manage (My Batches):</b> <b>Topics</b>, <b>Subject Groups</b>, <b>Topic Mode</b> (Sub-Topics / Subj Only / General), <b>Credit / Link</b>, <b>Scan &amp; Clean Dups</b>, Auto-Upload, Resume &amp; Stop.</blockquote>

👇 <i>Start karne ke liye button dabayein — poori detail ke liye <b>📖 Help &amp; Guide</b> (<code>/help</code>) kholein.</i>"""


HELP_MSG = """<blockquote><b>📖 COMPLETE GUIDE &amp; COMMANDS</b>
<i>LEO MEDIA DOWNLOADER — Step-by-Step</i></blockquote>

<b>1️⃣ Login &amp; App Select</b>
<blockquote expandable>• <b>Select AppX / ClassX App</b> — A–Z list se app chunein.
• <b>Direct AppX API Login</b> — Apna <code>https://...api.classx.co.in</code> URL dalein.
• <b>Login Formats:</b> <code>email_or_phone*password</code>, 10-digit mobile (OTP), ya direct JWT token (<code>eyJ...</code>).
• Agli baar <b>Use Saved Login</b> se one-tap reuse karein.
• <code>/cancel</code> sirf chalte hue login/setup prompt ko cancel karta hai — running batch ko nahi rokta.</blockquote>

<b>2️⃣ Batch &amp; Nested Folder Selection</b>
<blockquote expandable>• Batch list se serial number, Batch ID, ya batch name bhejein.
• Folder batches (jaise <code>Home</code>) auto-unwrap hokar andar ke real folders aur loose files dikhate hain.
• <code>1,3</code> ya <code>all</code> — direct select karke aage badhein.
• <code>open 3</code> (ya <code>o 3</code>) — folder ke andar ke sub-folders dekhein.
• <code>add 1,2</code> — pick karke dusra folder browse karein.
• <code>back</code> (<code>b</code>) — upar wale folder pe wapas • <code>done</code> — picked list save karein.</blockquote>

<b>3️⃣ Batch Setup Options</b>
<blockquote expandable>• <b>Schedule (IST):</b> Daily auto-sync time <code>HH:MM</code> (e.g. <code>22:30</code>) ya <code>no</code>.
• <b>Credit / Link:</b> <code>Name | https://t.me/Channel</code>, <code>Name | @User</code>, sirf name, ya <code>no</code>.
• <b>Thumbnail:</b> Direct image URL, Telegram photo, <code>no</code> (auto app/frame), ya <code>off</code>.
• <b>Target Chat:</b> Group/Channel ID bhejein. Bot ko <b>Admin</b> banayein (Forum Supergroup me <b>Manage Topics</b>, Channel me <b>Post Messages</b>).</blockquote>

<b>4️⃣ My Batches Controls</b>
<blockquote expandable>• <b>▶️ Resume / ♻️ Full Re-Upload</b> — Baki files continue karein ya poora batch re-send karein.
• <b>🎞️ Quality &amp; 🎨 Caption Style</b> — Video resolution (Best/HD/480p/360p) aur caption template chunein.
• <b>⏰ Auto-Upload</b> — Daily IST preset/custom time ya turn-off; batch end/update pe General me topic links index aata hai.
• <b>📚 Topics</b> — Folder/loose file toggle, <b>📂 Open</b> nested folders, aur <b>Whole Folder</b>.
• <b>📍 Subject Groups</b> — Alag subject/folder ko alag Group/Channel pe bhejein (<b>Route Selected Subject(s) Here Only</b> login pe bhi milta hai).
• <b>🧵 Topic Mode</b> — Global ya per-subject/folder (<b>•</b> dot = inner rule):
  - <b>📂 Sub-Topics:</b> Har chapter ka alag Topic.
  - <b>📁 Subj Only:</b> 1 Topic + andar chapters ke photo+name cards.
  - <b>💬 General:</b> Koi Topic nahi; photo+name card + content General me.
• <b>🏷 Credit / Link</b> — Caption credit name/link badlein.
• <b>🧹 Scan &amp; Clean Dups</b> — Telegram duplicate uploads scan/delete karein.
• <b>🔄 Refresh List</b>, <b>🛑 Stop</b>, aur <b>🗑️ Delete</b>.</blockquote>

<b>5️⃣ Auto Features</b>
<blockquote expandable>• <b>Videos + Multi-PDF + Quiz HTML</b> — Interactive offline HTML tests included.
• <b>Zero-Command Auto-Retry</b> — Expired links auto-refresh hote hain.
• <b>ERROR LINKS Topic</b> — Skip/fail hue links exact reason ke saath Log Group ke alag topic me jaate hain.</blockquote>

<b>🛠 User Commands</b>
<blockquote expandable>• <code>/start</code> — Main menu &amp; quick guide
• <code>/help</code> — Full step-by-step guide
• <code>/stop</code> or <code>/stop &lt;batch_id&gt;</code> — Stop &amp; unlock active download
• <code>/cancel</code> — Cancel current login/setup prompt
• <code>/reupload &lt;batch_id&gt; [group_id]</code> — Re-send/forward batch (aliases: <code>/resend</code>, <code>/recover</code>)
• <code>/autoupload &lt;batch_id&gt; &lt;HH:MM|off&gt;</code> — Daily IST sync (alias: <code>/schedule</code>)
• <code>/cleandups &lt;batch_id&gt; [preview|start end]</code> — Clean Telegram dups (aliases: <code>/dedup</code>, <code>/scandups</code>)
• <code>/delbatch &lt;batch_id&gt;</code> — Remove saved batch (PM)
• <code>/id</code> — View User ID, Chat ID &amp; Topic ID
• <code>/legal</code> — View legal disclaimer</blockquote>

<b>👑 Admin Commands</b>
<blockquote expandable>• <b>📊 Bot Stats</b> — /start menu me (Admin only)
• <code>/adduser &lt;id&gt; [days]</code> / <code>/deluser &lt;id&gt;</code> / <code>/users</code> — Access control (0 = Lifetime)
• <code>/shortener</code> — Change shortener API/site &amp; multi-hour expiry
• <code>/ui</code> — Live UI customizer (texts, captions, buttons, colors)
• <code>/restart</code> — Restart bot</blockquote>"""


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