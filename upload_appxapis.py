import asyncio
import json
import os
import motor.motor_asyncio
from pymongo import UpdateOne

from config import Config
from logger import LOGGER

DB_NAME = "APPX_API"  # As defined in master/key.py
COLLECTION_NAME = "appx_api"
DEFAULT_JSON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "appxapis.json")


def load_repo_appxapis(json_path: str | None = None) -> list[dict]:
    """Load valid {name, api} entries from the repository's appxapis.json."""
    target_path = json_path or DEFAULT_JSON_PATH
    if not os.path.exists(target_path):
        return []
    with open(target_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        return []
    entries = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        api = str(item.get("api") or "").strip()
        if name and api:
            entries.append({"name": name, "api": api})
    return entries


async def sync_appxapis_to_db(client=None, json_path: str | None = None, verbose: bool = False) -> dict:
    """Sync appxapis.json into MongoDB APPX_API.appx_api, writing only new or changed APIs."""
    own_client = client is None
    if own_client:
        client = motor.motor_asyncio.AsyncIOMotorClient(Config.DB_URL)

    try:
        entries = load_repo_appxapis(json_path)
        if not entries:
            if verbose:
                print("No valid data found in appxapis.json.")
            return {"total_repo": 0, "upserted": 0, "modified": 0, "db_total": 0}

        collection = client[DB_NAME][COLLECTION_NAME]
        existing_docs = await collection.find({}, {"_id": 0, "name": 1, "api": 1}).to_list(length=50000)
        existing_by_api = {
            str(doc.get("api") or "").strip(): str(doc.get("name") or "").strip()
            for doc in existing_docs
            if doc.get("api")
        }

        operations = []
        for entry in entries:
            api = entry["api"]
            name = entry["name"]
            if existing_by_api.get(api) != name:
                operations.append(
                    UpdateOne(
                        {"api": api},
                        {"$set": {"name": name, "api": api}},
                        upsert=True,
                    )
                )

        upserted = 0
        modified = 0
        if operations:
            result = await collection.bulk_write(operations, ordered=False)
            upserted = int(result.upserted_count or 0)
            modified = int(result.modified_count or 0)
            LOGGER.info(
                f"[AppX API Sync] Synced {len(operations)} item(s) from appxapis.json "
                f"(new={upserted}, updated={modified})"
            )
        else:
            LOGGER.info(f"[AppX API Sync] APPX_API.appx_api already up to date ({len(existing_by_api)} APIs)")

        db_total = await collection.count_documents({})
        if verbose:
            print(
                f"Sync complete: repo={len(entries)}, new={upserted}, "
                f"updated={modified}, db_total={db_total}"
            )
        return {
            "total_repo": len(entries),
            "upserted": upserted,
            "modified": modified,
            "db_total": db_total,
        }
    except Exception as e:
        LOGGER.warning(f"[AppX API Sync] Skipped due to error: {e}")
        if verbose:
            print(f"An error occurred: {e}")
        return {"total_repo": 0, "upserted": 0, "modified": 0, "db_total": 0, "error": str(e)}
    finally:
        if own_client and client is not None:
            client.close()


async def upload_apis():
    await sync_appxapis_to_db(verbose=True)


if __name__ == "__main__":
    asyncio.run(upload_apis())
