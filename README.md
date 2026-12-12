# ⚡ GUTS MEDIA DOWNLOADER (AppX / ClassX Batch Archiver)

> Original base concept by [@ItsMeMaster](https://t.me/ItsMeMaster) — upgraded to **GUTS MEDIA DOWNLOADER**, an automated AppX & ClassX Telegram Forum archiver with live sequential streaming, interactive quiz HTML export, log-group caching, and daily IST auto-upload scheduling.

---

## 🌟 Key Features

### 📚 Coaching App & Login Flow
- **A–Z AppX / ClassX Selector:** Browse saved coaching platforms alphabetically via inline menus (`📚 Select AppX / ClassX App`).
- **One-Tap Saved Logins:** Sign in once via `email_or_phone*password`, Mobile OTP, or direct JWT token and reuse saved sessions later.
- **Subject Filtering & Resolution Choice:** Pick all or specific batch subjects and set preferred video quality (`Best (Auto)` or specific resolution) from setup or `📋 My Batches`.

### 🎥 Media, PDF & Quiz Extraction
- **Sequential Live Stream Pipeline:** Streams lectures, PDFs, YouTube links, and quizzes in exact course order while preventing duplicate uploads via MongoDB history (`uploaded_files`) and Telegram Log Group caching (`msg_logs`).
- **Multi-Mirror ClassX / Akamai Resolution:** Supports `V1`, `V2`, and `V3` URL/CDN fallback patterns (`transcoded-recordings`, `transcoded-videos`, `appx-recordings-mcdn`, etc.) with 16-thread download + `yt-dlp` / `ffmpeg` / `appxdl` fallback and automatic 429 rate-limit handling.
- **Interactive Quiz `.html` Export:** Extracts ClassX / Parmar Academy test & lecture quizzes into standalone interactive `.html` files.
- **Smart Telegram Forum Topic Routing:** Auto-creates Forum Topics per chapter/topic inside Telegram supergroups (and also supports standard groups/channels).

### ⏰ Daily Auto-Upload Scheduler (IST)
- **Set During Setup or Anytime Later:** Configure daily `HH:MM` (IST) auto-scan during batch setup **or** add/update/disable it later on any already-uploaded batch via **`📋 My Batches` → `⏰ Auto-Upload`** or `/autoupload`.
- **Incremental Sync:** At the scheduled IST time, the bot refreshes batch data with saved credentials, skips already-uploaded items, and uploads only newly added videos, PDFs, and quizzes.

### 🛡️ Management & Access Control
- **Instant Stop & Unlock (`/stop`):** Stop running batches immediately and unlock re-uploads/resumes.
- **Full Recovery (`/reupload`):** Re-send or forward an entire batch to the same or a new group using instant log-group forwarding with live download fallback.
- **Clean Batch Delete (`/delbatch`):** Non-admins soft-delete from their list; admins permanently wipe batch configs, upload history, log cache, and topic mappings (plus cancel active schedulers).
- **User Authorization (`/adduser`, `/deluser`, `/users`):** Time-limited (in days) or lifetime user access managed by Admins.

---

## 🛠️ Available Commands

### User Commands
| Command | Description |
| :--- | :--- |
| `/start` | Open main menu & A–Z coaching app selector |
| `/help` | Show help guide and command reference |
| `/autoupload` | List saved batches with schedules (`schedule`, `setschedule` aliases) |
| `/autoupload <batch_id>` | Open preset/custom IST schedule buttons for a batch |
| `/autoupload <batch_id> <HH:MM\|off>` | Set daily IST auto-upload time or disable it (`off`) |
| `/reupload <batch_id> [new_group_id]` | Re-upload/forward a batch to the same or a new group (`resend`, `recover`) |
| `/stop [batch_id]` | Stop and unlock a specific running batch or all batches (`cancel`) |
| `/delbatch <batch_id>` | Delete a saved batch in PM (`deletebatch`) |
| `/id` | Check your User ID, Chat ID, and Forum Topic ID |
| `/legal` | View legal disclaimer (`disclaimer`) |

### Admin Commands
| Command | Description |
| :--- | :--- |
| `/adduser <user_id> [days]` | Authorize a user (`0` or blank = Lifetime) (`auth`) |
| `/deluser <user_id>` | Revoke user access (`unauth`, `removeuser`) |
| `/users` | List all authorized users and expiry (`userlist`, `authusers`) |
| `/restart` | Restart the bot process |

<details>
<summary>📋 Copy-Paste List for @BotFather (/setcommands)</summary>

```text
start - Open main menu and select coaching app
help - Show help guide and available commands
autoupload - Set or disable daily auto-upload schedule (IST)
reupload - Re-upload or forward a batch to same or new group
stop - Immediately stop and unlock running batch
delbatch - Delete a saved batch (PM only)
id - Check your User ID, Chat ID and Topic ID
legal - View legal disclaimer
adduser - Authorize a user with validity in days (Admin)
deluser - Revoke a user's bot access (Admin)
users - List all authorized users (Admin)
restart - Restart the bot (Admin)
```

</details>

---

## ⚙️ Environment Variables

All configuration is loaded via environment variables in `config.py` and `main.py` (no `config.example.py` edit needed):

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `BOT_TOKEN` | Yes | — | Telegram Bot Token from `@BotFather` |
| `API_ID` | Yes | — | Telegram API ID from `my.telegram.org` |
| `API_HASH` | Yes | — | Telegram API Hash from `my.telegram.org` |
| `DB_URL` | Yes | — | MongoDB connection string (`mongodb+srv://...`) |
| `DB_NAME` | No | `Cluster0` | MongoDB database name |
| `ADMIN_ID` / `OWNER` | No | `8195746277` | Admin Telegram User ID |
| `LOG_GROUP_ID` / `LOG_CHANNEL` | No | `-1004365720978` | Private supergroup ID used for log streaming & file cache (`msg_logs`) |
| `PORT` | No | `8080` | Web server port for Flask health check (`5000` in `render.yaml`) |
| `RENDER_EXTERNAL_URL` | No | — | Your Render service URL (`https://your-app.onrender.com`) so built-in `keep_alive_ping()` pings every 10 mins to prevent free-tier sleep |
| `USERLINK` | No | — | Custom uploader link shown in media captions |
| `TUTORIAL_VIDEO` | No | — | Link referenced in bot UI where configured |

### MongoDB Collections Used
- `batches` — Batch configuration, credentials, resolution, and `time` (daily IST schedule)
- `topics` — Created Telegram Forum Topic mappings
- `uploaded_files` — Per-batch uploaded item tracking (prevents duplicates)
- `msg_logs` — Log-group cached message IDs for fast `/reupload` & cross-group recovery
- `authorized_users` — User access & expiry records
- `app_logins` — Saved AppX/ClassX user tokens/logins

*(App list can also be stored in MongoDB or loaded from `appxapis.json` / imported via `upload_appxapis.py`.)*

---

## 🚀 Deployment & Local Setup

### Option 1: Docker / Render (Recommended)
The included `Dockerfile` installs `python:3.11-slim`, `ffmpeg`, `aria2`, `wget`, Python requirements, and `appxdl`, then runs `python main.py`:

1. Push this repository to GitHub.
2. Create a **Web Service** on Render using Docker (`render.yaml` / `Dockerfile`).
3. Set `BOT_TOKEN`, `API_ID`, `API_HASH`, `DB_URL`, `ADMIN_ID`, `LOG_GROUP_ID`, and **`RENDER_EXTERNAL_URL`** in the **Environment** tab.
   > **Important for Daily Auto-Upload on Render Free Tier:** Set `RENDER_EXTERNAL_URL` (or configure an external ping monitor every 10–14 minutes) so the service stays awake and `schedule_batch_update` triggers reliably at your scheduled IST time.

### Option 2: Run Locally
1. Prerequisites: **Python 3.11+**, **MongoDB**, **`ffmpeg`**, and **`aria2`**.
2. Clone & install dependencies:
   ```bash
   git clone <your-repo-url>
   cd Kenhdi-hundi-si
   pip install -r requirements.txt
   ```
3. Export required environment variables (or place them in `.env`), then start the bot:
   ```bash
   python main.py
   ```

---

## ⚠️ Important Notes
- Make sure the bot is **Admin** (with Topic management permissions in Forum Supergroups) inside both your **Target Group/Channel** and **Log Group** (`LOG_GROUP_ID`).
- Daily schedules always run in **IST (`Asia/Kolkata`)** 24-hour `HH:MM` format.
- Designed strictly for personal educational backup and offline study of courses you legitimately own/access.
