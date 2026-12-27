"""
master/database.py - Async MongoDB Persistence Layer
Supports User Authorization, Saved App Logins, Batches, Complete Batch Wipe,
Scheduled Batches, Imported AppX Apps, Deduplicated Forum Topics & Uploaded File Tracking.
"""

import re
import secrets
from datetime import datetime, timezone, timedelta
from motor.motor_asyncio import AsyncIOMotorClient
from config import Config
from logger import LOGGER


def _parse_utc_iso(raw_val) -> datetime | None:
    """Parse ISO-8601 timestamp safely as timezone-aware UTC (handles legacy naive DB strings)."""
    s = str(raw_val or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class Database:
    def __init__(self, uri: str, db_name: str = "GutsMediaDownloader"):
        self.client = AsyncIOMotorClient(uri)
        self.db = self.client[db_name]
        self.batches = self.db.batches
        self.topics = self.db.topics
        self.batch_topics = self.db.batch_topics
        self.uploaded_files = self.db.uploaded_files
        self.msg_logs = self.db.msg_logs
        self.authorized_users = self.db.authorized_users
        self.verify_tokens = self.db.verify_tokens
        self.settings = self.db.settings
        self.app_logins = self.db.app_logins

    # ==========================================
    # 1. USER ACCESS CONTROL (AUTH SYSTEM)
    # ==========================================
    async def add_authorized_user(self, user_id: int, days: int = 0, added_by: int = 0):
        uid = int(user_id)
        now = datetime.now(timezone.utc)
        expires_at = (
            (now + timedelta(days=int(days))).isoformat() if int(days) > 0 else None
        )

        await self.authorized_users.update_one(
            {"user_id": uid},
            {
                "$set": {
                    "user_id": uid,
                    "added_by": int(added_by),
                    "added_at": now.isoformat(),
                    "expires_at": expires_at,
                    "days": int(days),
                }
            },
            upsert=True,
        )

    async def remove_authorized_user(self, user_id: int) -> bool:
        res = await self.authorized_users.delete_one({"user_id": int(user_id)})
        return res.deleted_count > 0

    def is_admin(self, user_id: int) -> bool:
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False
        admin_ids = set()
        for attr in ("ADMIN_ID", "OWNER_ID", "SUDO_USERS"):
            val = getattr(Config, attr, None)
            if isinstance(val, (list, tuple, set)):
                admin_ids.update(int(x) for x in val if str(x).isdigit())
            elif val and str(val).isdigit():
                admin_ids.add(int(val))
        return uid in admin_ids

    async def is_user_authorized(self, user_id: int) -> bool:
        uid = int(user_id)
        if self.is_admin(uid):
            return True

        doc = await self.authorized_users.find_one({"user_id": uid})
        if not doc:
            return False

        expires_at = doc.get("expires_at")
        if expires_at:
            try:
                exp_dt = _parse_utc_iso(expires_at)
                if exp_dt and datetime.now(timezone.utc) > exp_dt:
                    await self.authorized_users.delete_one({"user_id": uid})
                    return False
            except Exception:
                pass
        return True

    async def get_all_authorized_users(self) -> list[dict]:
        return await self.authorized_users.find({}).to_list(length=500)

    # ==========================================
    # 1B. URL SHORTENER VERIFICATION & EXPIRY
    # ==========================================
    async def get_shortener_config(self) -> dict:
        """Return effective shortener settings (DB override merged over Config)."""
        default_url = str(getattr(Config, "SHORTENER_URL", "") or "").strip()
        default_api = str(getattr(Config, "SHORTENER_API", "") or "").strip()
        try:
            default_hours = float(getattr(Config, "VERIFY_EXPIRE_HOURS", 4.0) or 4.0)
        except (TypeError, ValueError):
            default_hours = 4.0
        default_enabled = bool(getattr(Config, "SHORTENER_ENABLED", True)) and bool(default_url and default_api)

        doc = None
        try:
            doc = await self.settings.find_one({"_id": "shortener"})
        except Exception:
            doc = None

        enabled = bool(doc["enabled"]) if (doc and "enabled" in doc) else default_enabled
        api_url = str(doc.get("api_url") or default_url).strip() if doc else default_url
        api_key = str(doc.get("api_key") or default_api).strip() if doc else default_api
        try:
            hours = float(doc.get("expire_hours") if (doc and doc.get("expire_hours") is not None) else default_hours)
        except (TypeError, ValueError):
            hours = default_hours
        if hours <= 0:
            hours = 4.0

        return {
            "enabled": bool(enabled and api_url and api_key),
            "api_url": api_url,
            "api_key": api_key,
            "expire_hours": hours,
        }

    async def update_shortener_config(self, **fields) -> dict:
        """Persist shortener settings override (enabled, expire_hours, api_url, api_key)."""
        updates = {}
        if "enabled" in fields and fields["enabled"] is not None:
            updates["enabled"] = bool(fields["enabled"])
        if "expire_hours" in fields and fields["expire_hours"] is not None:
            updates["expire_hours"] = max(0.05, float(fields["expire_hours"]))
        if "api_url" in fields and fields["api_url"]:
            updates["api_url"] = str(fields["api_url"]).strip()
        if "api_key" in fields and fields["api_key"]:
            updates["api_key"] = str(fields["api_key"]).strip()
        if updates:
            updates["updated_at"] = datetime.now(timezone.utc).isoformat()
            await self.settings.update_one({"_id": "shortener"}, {"$set": updates}, upsert=True)
        return await self.get_shortener_config()

    # ==========================================
    # 1C. LIVE BOT UI CUSTOMIZATION CONFIG
    # ==========================================
    async def get_ui_config(self) -> dict:
        """Load saved UI customization overrides (messages, buttons, brand, start_media) from settings."""
        try:
            doc = await self.settings.find_one({"_id": "ui_config"})
            if isinstance(doc, dict):
                return {
                    "messages": dict(doc.get("messages") or {}),
                    "buttons": dict(doc.get("buttons") or {}),
                    "brand": dict(doc.get("brand") or {}),
                    "start_media": dict(doc.get("start_media") or {}),
                }
        except Exception as e:
            LOGGER.warning(f"Failed loading ui_config from DB: {e}")
        return {"messages": {}, "buttons": {}, "brand": {}, "start_media": {}}

    async def save_ui_config(self, ui_doc: dict) -> dict:
        """Persist UI customization overrides into settings collection."""
        clean = {
            "messages": dict(ui_doc.get("messages") or {}),
            "buttons": dict(ui_doc.get("buttons") or {}),
            "brand": dict(ui_doc.get("brand") or {}),
            "start_media": dict(ui_doc.get("start_media") or {}),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await self.settings.update_one({"_id": "ui_config"}, {"$set": clean}, upsert=True)
        return clean

    async def reset_ui_config(self) -> None:
        """Delete all saved UI overrides and restore factory defaults."""
        await self.settings.delete_one({"_id": "ui_config"})

    async def create_verify_token(self, user_id: int) -> str:
        """Create a single-use shortener verification token bound to user_id."""
        uid = int(user_id)
        now = datetime.now(timezone.utc)
        token = secrets.token_urlsafe(12).replace("-", "x").replace("_", "y")[:16]
        await self.verify_tokens.delete_many({"user_id": uid, "used": {"$ne": True}})
        await self.verify_tokens.insert_one(
            {
                "token": token,
                "user_id": uid,
                "created_at": now.isoformat(),
                "used": False,
            }
        )
        return token

    async def consume_verify_token(self, user_id: int, token: str, hours: float | None = None) -> dict:
        """Validate & consume a one-time verify token and grant N hours access."""
        uid = int(user_id)
        clean_tok = str(token or "").strip()
        if not clean_tok:
            return {"ok": False, "reason": "invalid"}

        doc = await self.verify_tokens.find_one({"token": clean_tok})
        if not doc:
            return {"ok": False, "reason": "invalid"}
        if int(doc.get("user_id") or 0) != uid:
            return {"ok": False, "reason": "wrong_user"}
        if doc.get("used"):
            return {"ok": False, "reason": "already_used"}

        now = datetime.now(timezone.utc)
        try:
            created_dt = _parse_utc_iso(doc.get("created_at"))
            if created_dt and (now - created_dt) > timedelta(minutes=60):
                return {"ok": False, "reason": "expired_link"}
        except Exception:
            pass

        if hours is None:
            cfg = await self.get_shortener_config()
            hours = cfg["expire_hours"]
        hours = max(0.05, float(hours))

        await self.verify_tokens.update_one(
            {"_id": doc["_id"]},
            {"$set": {"used": True, "used_at": now.isoformat()}},
        )

        new_exp = now + timedelta(hours=hours)
        existing = await self.authorized_users.find_one({"user_id": uid})
        if existing:
            ex_exp_raw = existing.get("expires_at")
            if ex_exp_raw is None:
                return {"ok": True, "expires_at": None, "hours": hours}
            try:
                ex_dt = _parse_utc_iso(ex_exp_raw)
                if ex_dt and ex_dt > new_exp:
                    return {"ok": True, "expires_at": ex_dt, "hours": hours}
            except Exception:
                pass

        await self.authorized_users.update_one(
            {"user_id": uid},
            {
                "$set": {
                    "user_id": uid,
                    "added_by": 0,
                    "added_at": now.isoformat(),
                    "expires_at": new_exp.isoformat(),
                    "days": 0,
                    "verified_via": "shortener",
                    "verify_hours": hours,
                }
            },
            upsert=True,
        )
        return {"ok": True, "expires_at": new_exp, "hours": hours}

    # ==========================================
    # 2. SAVED APPX / CLASSX LOGIN SESSIONS
    # ==========================================
    async def save_app_login(
        self,
        user_id: int,
        api: str,
        app_name: str,
        token: str,
        userid: str = "",
        login_label: str = "",
        password: str = "",
    ):
        clean_api = str(api).strip().rstrip("/").lower()
        await self.app_logins.update_one(
            {"user_id": int(user_id), "api_key": clean_api},
            {
                "$set": {
                    "user_id": int(user_id),
                    "api_key": clean_api,
                    "api": str(api).strip(),
                    "app_name": str(app_name).strip(),
                    "token": str(token).replace("Bearer ", "").strip(),
                    "userid": str(userid).strip(),
                    "login_label": str(login_label).strip(),
                    "password": (str(password)),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            },
            upsert=True,
        )

    async def get_app_login(self, user_id: int, api: str) -> dict | None:
        clean_api = str(api).strip().rstrip("/").lower()
        return await self.app_logins.find_one(
            {"user_id": int(user_id), "api_key": clean_api}
        )

    async def delete_app_login(self, user_id: int, api: str) -> bool:
        clean_api = str(api).strip().rstrip("/").lower()
        res = await self.app_logins.delete_one(
            {"user_id": int(user_id), "api_key": clean_api}
        )
        return res.deleted_count > 0

    # ==========================================
    # 3. APPX / CLASSX APPS DIRECTORY
    # ==========================================
    async def get_all_apps(self) -> list[dict]:
        apps = []
        for col_name in ("apps", "appx_apps", "appx", "apis", "platforms"):
            try:
                docs = await self.db[col_name].find({}).to_list(length=2000)
                if docs:
                    for d in docs:
                        name = (
                            d.get("name")
                            or d.get("app_name")
                            or d.get("title")
                            or d.get("select")
                            or d.get("platform")
                        )
                        api = (
                            d.get("api")
                            or d.get("api_url")
                            or d.get("url")
                            or d.get("base_url")
                        )
                        if name and api:
                            apps.append(
                                {"name": str(name).strip(), "api": str(api).strip()}
                            )
                    if apps:
                        break
            except Exception:
                continue

        if not apps:
            try:
                batches = await self.batches.find({}).to_list(length=500)
                seen = set()
                for b in batches:
                    api = str(b.get("api") or "").strip()
                    if api and api not in seen:
                        seen.add(api)
                        domain = (
                            api.replace("https://", "")
                            .replace("http://", "")
                            .split(".")[0]
                            .title()
                        )
                        apps.append({"name": domain, "api": api})
            except Exception:
                pass

        unique = {}
        for a in apps:
            unique[a["name"].lower()] = a
        return sorted(unique.values(), key=lambda x: x["name"].lower())

    # ==========================================
    # 4. BATCH MANAGEMENT, SCHEDULER & WIPE
    # ==========================================
    async def add_batch(
        self,
        user_id,
        course_id,
        api,
        token,
        select,
        time=None,
        group_id="",
        length=0,
        credit=None,
        filename=None,
        thumb=None,
        selected_subjects=None,
        resolution: str = "best",
        batch_thumb=None,
        userid: str = "",
        caption_style: str | None = None,
        no_topic_mode: bool | None = None,
        batch_topic_mode: str | None = None,
    ):
        existing_doc = await self.get_batch(course_id)
        eff_style = str(caption_style or (existing_doc or {}).get("caption_style") or "1").strip()
        existing_subj_groups = (existing_doc or {}).get("subject_groups") or []
        eff_batch_topic_mode = str(
            batch_topic_mode
            or ("none" if no_topic_mode is True else ("sub" if no_topic_mode is False else ""))
            or (existing_doc or {}).get("batch_topic_mode")
            or ("none" if (existing_doc or {}).get("no_topic_mode") else "sub")
        ).strip().lower()
        if eff_batch_topic_mode not in ("sub", "subject", "none"):
            eff_batch_topic_mode = "sub"
        eff_no_topic_mode = eff_batch_topic_mode == "none"
        existing_no_topic_subjects = list((existing_doc or {}).get("no_topic_subjects") or [])
        existing_subject_topic_modes = list((existing_doc or {}).get("subject_topic_modes") or [])
        batch_data = {
            "user_id": user_id,
            "userid": str(userid or ""),
            "course_id": course_id,
            "api": api,
            "token": token,
            "select": select,
            "time": time,
            "group_id": group_id,
            "length": length,
            "credit": credit,
            "filename": filename,
            "thumb": thumb,
            "batch_thumb": batch_thumb,
            "selected_subjects": list(selected_subjects or []),
            "subject_groups": existing_subj_groups,
            "no_topic_mode": eff_no_topic_mode,
            "no_topic_subjects": existing_no_topic_subjects,
            "batch_topic_mode": eff_batch_topic_mode,
            "subject_topic_modes": existing_subject_topic_modes,
            "resolution": str(resolution or "best"),
            "caption_style": eff_style,
            "user_deleted": False,
            "deleted_by_users": [],
            "status": "running",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await self.save_batch(batch_data)

    async def save_batch(self, batch_data: dict):
        cid = batch_data.get("course_id")
        await self.batches.update_one(
            {"course_id": cid},
            {"$set": batch_data},
            upsert=True,
        )

    async def update_batch_resolution(self, course_id, resolution: str):
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {
                "$set": {
                    "resolution": str(resolution or "best"),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            },
        )

    async def update_batch_caption_style(self, course_id, caption_style: str):
        """Persist selected caption style ('1'|'2'|'3'|'4') for a saved batch."""
        cid_str = str(course_id).strip()
        query_ids = [cid_str, int(cid_str)] if cid_str.isdigit() else [cid_str]
        await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {
                "$set": {
                    "caption_style": str(caption_style or "1").strip(),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            },
        )

    async def update_batch_credit(self, course_id, credit: str | None):
        """Persist or clear custom credit name/link for a saved batch."""
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        clean_credit = str(credit).strip() if credit else None
        if clean_credit and clean_credit.lower() in ("no", "none", "null"):
            clean_credit = None
        await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {
                "$set": {
                    "credit": clean_credit,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            },
        )

    @staticmethod
    def _norm_route_key(name: str) -> str:
        """Normalize subject or nested folder path ('A ▸ B') for case-insensitive matching."""
        raw = " ".join(str(name or "").split()).strip()
        if "▸" in raw:
            parts = [" ".join(p.split()).strip() for p in raw.split("▸")]
            raw = " ▸ ".join(p for p in parts if p)
        return raw.casefold()

    @classmethod
    def normalize_subject_groups_map(cls, raw_groups) -> dict[str, tuple[str, str]]:
        """Normalize stored subject_groups (list or dict) to {casefold_key: (display_name, group_id_str)}."""
        out: dict[str, tuple[str, str]] = {}
        if isinstance(raw_groups, dict):
            for k, v in raw_groups.items():
                disp = " ".join(str(k or "").split()).strip()
                gid = str(v or "").strip()
                if disp and gid:
                    out[cls._norm_route_key(disp)] = (disp, gid)
        elif isinstance(raw_groups, list):
            for item in raw_groups:
                if not isinstance(item, dict):
                    continue
                disp = " ".join(str(item.get("subject") or item.get("name") or "").split()).strip()
                gid = str(item.get("group_id") or "").strip()
                if disp and gid:
                    out[cls._norm_route_key(disp)] = (disp, gid)
        return out

    @classmethod
    def resolve_subject_group(
        cls,
        raw_groups,
        subject_name: str,
        default_group_id,
        fallback_names=(),
        priority_names=(),
    ):
        """Return custom target group_id mapped for subject_name (nested priority_names checked first), else default_group_id."""
        if not raw_groups:
            return default_group_id
        mapped = cls.normalize_subject_groups_map(raw_groups)
        if not mapped:
            return default_group_id

        # 0. Exact match on nested full paths (e.g. "Batch 1.0 Recorded Content ▸ PHYSICS") before broad parent names
        for raw_p in (priority_names or ()):
            pk = cls._norm_route_key(raw_p)
            if pk and pk in mapped:
                return mapped[pk][1]

        candidates: list[str] = []
        for raw_cand in (subject_name, *(fallback_names or ())):
            ck = cls._norm_route_key(raw_cand)
            if ck and ck not in candidates:
                candidates.append(ck)
        if not candidates:
            return default_group_id

        # 1. Exact case-insensitive match across primary subjectName, then fallback names
        for ck in candidates:
            if ck in mapped:
                return mapped[ck][1]

        # 2. Tests & Quizzes alias match (handles "Tests & Quizzes" vs "Quizzes & Tests")
        quiz_aliases = {"tests & quizzes", "quizzes & tests", "tests", "quizzes"}
        if any(ck in quiz_aliases for ck in candidates):
            for ak in quiz_aliases:
                if ak in mapped:
                    return mapped[ak][1]

        # 3. Unambiguous word-boundary match on PRIMARY subject_name only (avoids misrouting e.g. Physics ch "Basic Maths")
        primary_ck = cls._norm_route_key(subject_name)
        if primary_ck:
            hits = {
                gid
                for mk, (_, gid) in mapped.items()
                if len(mk) >= 4
                and "▸" not in mk
                and re.search(rf"(?<![a-z0-9]){re.escape(mk)}(?![a-z0-9])", primary_ck)
            }
            if len(hits) == 1:
                return next(iter(hits))

        return default_group_id

    async def update_batch_subject_group(
        self, course_id, subject_name: str, group_id: str | int | None
    ) -> list[dict]:
        """Set or remove (group_id=None) a custom target group for a single subject (Mongo dot-safe)."""
        clean_name = " ".join(str(subject_name or "").split()).strip()
        if not clean_name:
            return []
        key = self._norm_route_key(clean_name)
        batch_doc = await self.get_batch(course_id)
        cur_map = self.normalize_subject_groups_map((batch_doc or {}).get("subject_groups"))
        is_reset = group_id is None or str(group_id).strip().lower() in ("", "off", "none", "null", "default", "reset")
        if is_reset:
            cur_map.pop(key, None)
        else:
            cur_map[key] = (clean_name, str(group_id).strip())
        entries = [
            {"subject": disp, "group_id": gid}
            for disp, gid in cur_map.values()
        ]
        set_fields: dict = {
            "subject_groups": entries,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        # If the batch uses a filtered selected_subjects list, auto-include the routed subject so it isn't skipped.
        cur_sel = [" ".join(str(s).split()).strip() for s in ((batch_doc or {}).get("selected_subjects") or []) if str(s).strip()]
        if not is_reset and cur_sel and key not in {self._norm_route_key(s) for s in cur_sel}:
            cur_sel.append(clean_name)
            set_fields["selected_subjects"] = cur_sel

        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {"$set": set_fields},
        )
        return entries

    @classmethod
    def normalize_subject_topic_modes(cls, raw_modes) -> dict[str, tuple[str, str]]:
        """Normalize stored subject_topic_modes (list or dict) to {casefold_key: (display_name, mode)}."""
        out: dict[str, tuple[str, str]] = {}
        valid = {"sub", "subject", "none"}
        if isinstance(raw_modes, dict):
            for k, v in raw_modes.items():
                disp = " ".join(str(k or "").split()).strip()
                mode = str(v or "").strip().lower()
                if disp and mode in valid:
                    out[cls._norm_route_key(disp)] = (disp, mode)
        elif isinstance(raw_modes, list):
            for item in raw_modes:
                if not isinstance(item, dict):
                    continue
                disp = " ".join(str(item.get("subject") or item.get("name") or "").split()).strip()
                mode = str(item.get("mode") or "").strip().lower()
                if disp and mode in valid:
                    out[cls._norm_route_key(disp)] = (disp, mode)
        return out

    @classmethod
    def resolve_subject_topic_mode(
        cls,
        batch_doc: dict | None,
        subject_name: str,
        fallback_names=(),
        priority_names=(),
    ) -> str:
        """
        Return effective topic mode for a subject (nested priority_names checked first):
        - 'sub'     : Create separate Forum Topics for inner chapters/topics (default)
        - 'subject' : Create 1 Forum Topic for the subject; post inner chapters inline with thumb+name
        - 'none'    : Do not create any Forum Topic; post inline thumb+name cards in General
        """
        if not isinstance(batch_doc, dict):
            return "sub"

        mode_map = cls.normalize_subject_topic_modes(batch_doc.get("subject_topic_modes"))

        # 0. Exact match on nested full paths (e.g. "Batch 1.0 Recorded Content ▸ PHYSICS")
        for raw_p in (priority_names or ()):
            pk = cls._norm_route_key(raw_p)
            if pk and pk in mode_map:
                return mode_map[pk][1]

        candidates: list[str] = []
        for raw_cand in (subject_name, *(fallback_names or ())):
            ck = cls._norm_route_key(raw_cand)
            if ck and ck not in candidates:
                candidates.append(ck)

        # 1. Explicit per-subject mode (exact match)
        for ck in candidates:
            if ck in mode_map:
                return mode_map[ck][1]

        # 2. Word-boundary match on primary subject_name for manual/short names
        primary_ck = cls._norm_route_key(subject_name)
        if primary_ck and mode_map:
            hits = {
                mode
                for mk, (_, mode) in mode_map.items()
                if len(mk) >= 4
                and "▸" not in mk
                and re.search(rf"(?<![a-z0-9]){re.escape(mk)}(?![a-z0-9])", primary_ck)
            }
            if len(hits) == 1:
                return next(iter(hits))

        # 3. Legacy no_topic_subjects compatibility
        raw_list = batch_doc.get("no_topic_subjects") or []
        if raw_list:
            disabled_cf = {
                cls._norm_route_key(x)
                for x in raw_list
                if str(x).strip()
            }
            for raw_p in (priority_names or ()):
                pk = cls._norm_route_key(raw_p)
                if pk and pk in disabled_cf:
                    return "none"
            for ck in candidates:
                if ck in disabled_cf:
                    return "none"
            if primary_ck:
                for dk in disabled_cf:
                    if len(dk) >= 4 and "▸" not in dk and re.search(rf"(?<![a-z0-9]){re.escape(dk)}(?![a-z0-9])", primary_ck):
                        return "none"

        # 4. Global batch mode (fallback to legacy no_topic_mode bool)
        gmode = str(batch_doc.get("batch_topic_mode") or "").strip().lower()
        if gmode in ("sub", "subject", "none"):
            return gmode
        if batch_doc.get("no_topic_mode"):
            return "none"
        return "sub"

    @classmethod
    def should_create_topic_for_subject(
        cls,
        batch_doc: dict | None,
        subject_name: str,
        fallback_names=(),
    ) -> bool:
        """Return False when Forum Topic creation is disabled globally or for this subject."""
        return cls.resolve_subject_topic_mode(batch_doc, subject_name, fallback_names) != "none"

    async def update_batch_topic_settings(
        self,
        course_id,
        no_topic_mode: bool | None = None,
        no_topic_subjects: list[str] | None = None,
        batch_topic_mode: str | None = None,
        subject_topic_modes: list[dict] | None = None,
    ) -> dict:
        """Persist batch-wide and per-subject topic modes ('sub' | 'subject' | 'none')."""
        updates: dict = {"updated_at": datetime.now(timezone.utc).isoformat()}
        if batch_topic_mode is not None:
            norm_gm = str(batch_topic_mode).strip().lower()
            if norm_gm in ("sub", "subject", "none"):
                updates["batch_topic_mode"] = norm_gm
                updates["no_topic_mode"] = norm_gm == "none"
        elif no_topic_mode is not None:
            updates["no_topic_mode"] = bool(no_topic_mode)
            updates["batch_topic_mode"] = "none" if no_topic_mode else "sub"

        if subject_topic_modes is not None:
            norm_map = self.normalize_subject_topic_modes(subject_topic_modes)
            updates["subject_topic_modes"] = [
                {"subject": disp, "mode": mode}
                for disp, mode in norm_map.values()
            ]
            # Keep legacy no_topic_subjects synced for clarity
            updates["no_topic_subjects"] = [
                disp for disp, mode in norm_map.values() if mode == "none"
            ]
        elif no_topic_subjects is not None:
            clean_list: list[str] = []
            seen: set[str] = set()
            for s in no_topic_subjects:
                val = " ".join(str(s or "").split()).strip()
                if val and val.casefold() not in seen:
                    seen.add(val.casefold())
                    clean_list.append(val)
            updates["no_topic_subjects"] = clean_list
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {"$set": updates},
        )
        return updates

    async def update_batch_schedule(self, course_id, time_str: str | None):
        """Persist or clear daily IST auto-upload time for an existing batch."""
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {
                "$set": {
                    "time": time_str,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            },
        )

    async def update_batch_thumb(self, course_id, batch_thumb: str | None):
        """Persist the app's batch thumbnail URL for an existing batch."""
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {
                "$set": {
                    "batch_thumb": batch_thumb,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            },
        )

    async def update_batch_subjects(self, course_id, selected_subjects: list[str] | None):
        """Persist selected subject/topic names ([] means All Topics) for a saved batch."""
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        clean_list = []
        seen = set()
        for s in (selected_subjects or []):
            val = " ".join(str(s).split())
            if val and val.casefold() not in seen:
                seen.add(val.casefold())
                clean_list.append(val)
        await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {
                "$set": {
                    "selected_subjects": clean_list,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            },
        )

    async def soft_delete_batch_for_user(self, user_id: int, course_id) -> bool:
        """Hide/remove a saved batch for a non-admin user while keeping it for admins."""
        uid = int(user_id)
        cid_str = str(course_id).strip()
        query_ids = [cid_str, int(cid_str)] if cid_str.isdigit() else [cid_str]

        doc = await self.batches.find_one({"course_id": {"$in": query_ids}})
        if not doc:
            return False

        owner_id = doc.get("user_id")
        if str(owner_id) != str(uid):
            return False

        res = await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {
                "$set": {
                    "user_deleted": True,
                    "status": "deleted_by_user",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
                "$addToSet": {"deleted_by_users": uid},
            },
        )
        return res.modified_count > 0 or res.matched_count > 0

    def is_batch_visible(self, viewer_user_id: int, batch_doc: dict | None, respect_admin: bool = True) -> bool:
        """Check whether a batch is visible to the viewer (admins see all unless respect_admin=False)."""
        if not batch_doc:
            return False
        if respect_admin and self.is_admin(viewer_user_id):
            return True
        uid = int(viewer_user_id)
        if str(batch_doc.get("user_id")) != str(uid) or batch_doc.get("user_deleted"):
            return False
        deleted_list = [int(x) for x in batch_doc.get("deleted_by_users", []) if str(x).isdigit()]
        return uid not in deleted_list

    async def get_visible_batches(self, viewer_user_id: int, limit: int = 50) -> list[dict]:
        """Admins see all batches (including user-deleted ones); users see only their active batches."""
        if self.is_admin(viewer_user_id):
            return await self.batches.find({}).to_list(length=limit)

        uid = int(viewer_user_id)
        return await self.batches.find(
            {
                "user_id": {"$in": [uid, str(uid)]},
                "user_deleted": {"$ne": True},
                "deleted_by_users": {"$ne": uid},
            }
        ).to_list(length=limit)

    async def save_batch_status(self, user_id, course_id, status: str):
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        await self.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {
                "$set": {
                    "status": status,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            },
        )

    async def get_batch(self, *args):
        course_id = args[-1] if args else None
        if course_id is None:
            return None
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        return await self.batches.find_one({"course_id": {"$in": query_ids}})

    async def get_all_batches(self, user_id=None) -> list[dict]:
        query = {"user_id": user_id} if user_id else {}
        return await self.batches.find(query).to_list(length=200)

    async def get_all_batches_with_schedule(self) -> list[dict]:
        return await self.batches.find(
            {
                "time": {"$exists": True, "$nin": [None, ""]},
                "user_deleted": {"$ne": True},
            }
        ).to_list(length=200)

    async def delete_batch_completely(self, course_id, chat_id=None) -> dict:
        """Completely delete batch config, uploaded history, log cache (msg_logs), and topic cache."""
        cid_str = str(course_id).strip()
        query_ids = [cid_str, int(cid_str)] if cid_str.isdigit() else [cid_str]

        batch_doc = await self.batches.find_one({"course_id": {"$in": query_ids}})
        target_chat = str(
            chat_id or (batch_doc.get("group_id") if batch_doc else "")
        ).strip()

        file_docs = await self.uploaded_files.find(
            {"course_id": {"$in": query_ids}}, {"url_key": 1}
        ).to_list(length=50000)
        url_keys = [d.get("url_key") for d in file_docs if d.get("url_key")]

        log_query_clauses = [{"course_id": {"$in": list({cid_str, *query_ids})}}]
        if url_keys:
            log_query_clauses.append({"url_key": {"$in": url_keys}})
        log_query = {"$or": log_query_clauses}

        b_res = await self.batches.delete_many({"course_id": {"$in": query_ids}})
        f_res = await self.uploaded_files.delete_many({"course_id": {"$in": query_ids}})
        m_res = await self.msg_logs.delete_many(log_query)

        t_deleted = 0
        if target_chat:
            t_res = await self.topics.delete_many({"chat_id": target_chat})
            t_deleted = t_res.deleted_count
        bt_res = await self.batch_topics.delete_many({"course_id": {"$in": query_ids}})

        log_chat = str(
            getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", "") or ""
        ).strip()

        return {
            "batches_deleted": b_res.deleted_count,
            "files_cleared": f_res.deleted_count,
            "msg_logs_cleared": m_res.deleted_count,
            "topics_cleared": t_deleted,
            "batch_topics_cleared": bt_res.deleted_count,
            "chat_id": target_chat,
            "log_chat": log_chat,
            "log_topic_ids": [],
            "log_msg_ids": [],
        }

    # ==========================================
    # 5. TELEGRAM FORUM TOPICS (NO DUPLICATES)
    # ==========================================
    async def get_topic(self, chat_id, subject_name: str):
        clean_name = " ".join(str(subject_name).split())
        norm_key = clean_name.lower()
        doc = await self.topics.find_one(
            {
                "chat_id": str(chat_id),
                "$or": [
                    {"subject_key": norm_key},
                    {"subject_name": clean_name},
                ],
            }
        )
        tid = doc.get("topic_id") if doc else None
        try:
            return int(tid) if tid else None
        except Exception:
            return None

    async def save_topic(self, chat_id, subject_name: str, topic_id: int):
        clean_name = " ".join(str(subject_name).split())
        norm_key = clean_name.lower()
        await self.topics.update_one(
            {"chat_id": str(chat_id), "subject_key": norm_key},
            {
                "$set": {
                    "chat_id": str(chat_id),
                    "subject_key": norm_key,
                    "subject_name": clean_name,
                    "topic_id": int(topic_id),
                }
            },
            upsert=True,
        )

    async def record_batch_topic_entry(
        self,
        course_id,
        chat_id,
        topic_name: str,
        forum_id: int | None = None,
        first_msg_id: int | None = None,
    ):
        """Record a batch's topic/section and preserve its earliest Telegram message ID."""
        if not chat_id or course_id is None:
            return
        cid_str = str(course_id).strip()
        chat_str = str(chat_id).strip()
        clean_name = " ".join(str(topic_name or "General").split()).strip() or "General"
        topic_key = clean_name.lower()

        try:
            fid = int(forum_id) if (forum_id and int(forum_id) > 1) else 0
        except (TypeError, ValueError):
            fid = 0
        try:
            fmid = int(first_msg_id) if (first_msg_id and int(first_msg_id) > 0) else 0
        except (TypeError, ValueError):
            fmid = 0

        existing = await self.batch_topics.find_one(
            {"course_id": cid_str, "chat_id": chat_str, "topic_key": topic_key}
        )
        if not existing:
            order = await self.batch_topics.count_documents(
                {"course_id": cid_str, "chat_id": chat_str}
            ) + 1
            await self.batch_topics.insert_one(
                {
                    "course_id": cid_str,
                    "chat_id": chat_str,
                    "topic_key": topic_key,
                    "topic_name": clean_name,
                    "forum_id": fid,
                    "first_msg_id": fmid,
                    "order": order,
                }
            )
            return

        updates = {}
        ex_fid = int(existing.get("forum_id") or 0)
        ex_mid = int(existing.get("first_msg_id") or 0)
        if fid > 1 and ex_fid <= 1:
            updates["forum_id"] = fid
        if fmid > 0 and (ex_mid <= 0 or fmid < ex_mid):
            updates["first_msg_id"] = fmid
        if clean_name and not existing.get("topic_name"):
            updates["topic_name"] = clean_name
        if updates:
            await self.batch_topics.update_one({"_id": existing["_id"]}, {"$set": updates})

    async def get_batch_topic_entries(self, course_id, chat_id) -> list[dict]:
        """Return all recorded topics/sections for a batch in creation order."""
        if not chat_id or course_id is None:
            return []
        return await (
            self.batch_topics.find(
                {"course_id": str(course_id).strip(), "chat_id": str(chat_id).strip()}
            )
            .sort([("order", 1), ("_id", 1)])
            .to_list(length=500)
        )

    # ==========================================
    # 6. UPLOADED FILES & LOG CACHE TRACKING
    # ==========================================
    async def get_uploaded_file(self, course_id, url: str) -> dict | None:
        clean_u = str(url).split("?")[0].strip()
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        return await self.uploaded_files.find_one(
            {"course_id": {"$in": query_ids}, "url_key": clean_u}
        )

    async def get_batch_uploaded_files(self, course_id) -> list[dict]:
        """Return all uploaded_files rows for course_id (int/str safe), ordered by group_msg_id."""
        cid_str = str(course_id).strip()
        query_ids = [cid_str, int(cid_str)] if cid_str.isdigit() else [course_id]
        return await (
            self.uploaded_files.find({"course_id": {"$in": query_ids}})
            .sort("group_msg_id", 1)
            .to_list(length=50000)
        )

    async def is_file_uploaded(self, course_id, url: str) -> bool:
        return bool(await self.get_uploaded_file(course_id, url))

    async def mark_file_uploaded(
        self,
        course_id,
        url: str,
        chat_id,
        forum_id: int | None = None,
        group_msg_id: int | None = None,
        title_key: str = "",
        file_seq_id: int | None = None,
    ):
        clean_u = str(url).split("?")[0].strip()
        fid = int(forum_id) if (forum_id and int(forum_id) > 1) else 0
        cid_str = str(course_id).strip()
        query_ids = [cid_str, int(cid_str)] if cid_str.isdigit() else [course_id]
        set_doc = {
            "course_id": cid_str if cid_str.isdigit() else course_id,
            "url_key": clean_u,
            "chat_id": str(chat_id),
            "forum_id": fid,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
        }
        if group_msg_id is not None and int(group_msg_id) > 0:
            set_doc["group_msg_id"] = int(group_msg_id)
        if title_key:
            set_doc["title_key"] = str(title_key).strip()
        if file_seq_id is not None and int(file_seq_id) > 0:
            set_doc["file_seq_id"] = int(file_seq_id)
        existing = await self.uploaded_files.find_one(
            {"course_id": {"$in": query_ids}, "url_key": clean_u}
        )
        if existing and "_id" in existing:
            await self.uploaded_files.update_one({"_id": existing["_id"]}, {"$set": set_doc})
        else:
            await self.uploaded_files.update_one(
                {"course_id": set_doc["course_id"], "url_key": clean_u},
                {"$set": set_doc},
                upsert=True,
            )

    async def find_uploaded_files_by_title(
        self,
        course_id,
        chat_id,
        forum_id: int,
        title_key: str,
    ) -> list[dict]:
        """Find previously uploaded records in the same topic sharing normalized title_key."""
        if not title_key:
            return []
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        fid = int(forum_id) if (forum_id and int(forum_id) > 1) else 0
        query = {
            "course_id": {"$in": query_ids},
            "chat_id": str(chat_id),
            "forum_id": fid,
            "title_key": str(title_key).strip(),
        }
        return await self.uploaded_files.find(query).sort("group_msg_id", 1).to_list(length=100)

    async def update_uploaded_file_seq(
        self,
        doc_id,
        file_seq_id: int,
        title_key: str = "",
    ):
        """Update stored file_seq_id (and optional title_key) after in-place caption edit."""
        if not doc_id:
            return
        set_doc = {"file_seq_id": int(file_seq_id)}
        if title_key:
            set_doc["title_key"] = str(title_key).strip()
        await self.uploaded_files.update_one({"_id": doc_id}, {"$set": set_doc})

    async def get_topic_files_after_msg(
        self,
        course_id,
        chat_id,
        forum_id: int,
        after_msg_id: int,
        before_msg_id: int,
    ) -> list[dict]:
        """Return already-uploaded docs in the exact same topic sitting between after_msg_id and before_msg_id."""
        query_ids = (
            [course_id, int(course_id)] if str(course_id).isdigit() else [course_id]
        )
        fid = int(forum_id) if (forum_id and int(forum_id) > 1) else 0
        query = {
            "course_id": {"$in": query_ids},
            "chat_id": str(chat_id),
            "forum_id": fid,
            "group_msg_id": {"$gt": int(after_msg_id), "$lt": int(before_msg_id)},
        }
        return await self.uploaded_files.find(query).sort("group_msg_id", 1).to_list(length=5000)

    async def unmark_uploaded_files_by_ids(self, doc_ids: list):
        """Remove uploaded_files entries by MongoDB _id so they re-forward in sequence."""
        if not doc_ids:
            return
        await self.uploaded_files.delete_many({"_id": {"$in": list(doc_ids)}})

    async def unmark_uploaded_files_by_msg_ids(self, chat_id, msg_ids: list[int]) -> int:
        """Remove uploaded_files rows matching Telegram (chat_id, group_msg_id) after Telegram deletion."""
        clean_ids = sorted({int(m) for m in (msg_ids or []) if str(m).isdigit() and int(m) > 0})
        if not chat_id or not clean_ids:
            return 0
        res = await self.uploaded_files.delete_many(
            {"chat_id": str(chat_id).strip(), "group_msg_id": {"$in": clean_ids}}
        )
        return int(getattr(res, "deleted_count", 0) or 0)

    async def save_msg_id(self, url: str, msg_id: int, course_id=None):
        clean_u = str(url).split("?")[0].strip()
        update_doc = {"url_key": clean_u, "msg_id": int(msg_id)}
        if course_id is not None and str(course_id).strip():
            update_doc["course_id"] = str(course_id).strip()
        await self.msg_logs.update_one(
            {"url_key": clean_u},
            {"$set": update_doc},
            upsert=True,
        )

    async def get_msg_id(self, url: str):
        clean_u = str(url).split("?")[0].strip()
        doc = await self.msg_logs.find_one({"url_key": clean_u})
        return doc.get("msg_id") if doc else None


db_uri = (
    getattr(Config, "MONGO_URI", None)
    or getattr(Config, "DB_URL", None)
    or getattr(Config, "DATABASE_URL", "")
)
db_name = getattr(Config, "DB_NAME", "GutsMediaDownloader")
db_instance = Database(db_uri, db_name)
