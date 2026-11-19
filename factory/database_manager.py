import os
import certifi
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List
import pymongo
from motor.motor_asyncio import AsyncIOMotorClient

from factory.config import MONGO_URL, FACTORY_DB_NAME

log = logging.getLogger("factory.db")

_async_client: Optional[AsyncIOMotorClient] = None
_sync_client: Optional[pymongo.MongoClient] = None


def get_sync_client() -> pymongo.MongoClient:
    """Get or create synchronous PyMongo client for quick scripts/runners."""
    global _sync_client
    if _sync_client is None:
        _sync_client = pymongo.MongoClient(
            MONGO_URL,
            tlsCAFile=certifi.where(),
            tlsAllowInvalidCertificates=True,
            maxPoolSize=10,
            minPoolSize=1,
            serverSelectionTimeoutMS=5000,
        )
    return _sync_client


def get_async_client() -> AsyncIOMotorClient:
    """Get or create asynchronous Motor client for Telegram bots."""
    global _async_client
    if _async_client is None:
        _async_client = AsyncIOMotorClient(
            MONGO_URL,
            tlsCAFile=certifi.where(),
            tlsAllowInvalidCertificates=True,
            maxPoolSize=20,
            minPoolSize=2,
            maxIdleTimeMS=45000,
            serverSelectionTimeoutMS=5000,
        )
    return _async_client


def get_async_factory_db():
    return get_async_client()[FACTORY_DB_NAME]


def get_sync_factory_db():
    return get_sync_client()[FACTORY_DB_NAME]


# ----------------- Async Operations (for Telegram Bot UI) ----------------- #

async def async_register_bot(
    bot_id: int,
    name: str,
    username: str,
    encrypted_token: str,
    masked_token: str,
    db_name: str,
    auto_restart: bool = True
) -> Dict[str, Any]:
    """Register a new bot instance or update an existing one in the Factory."""
    db = get_async_factory_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    doc = {
        "bot_id": int(bot_id),
        "name": name,
        "username": username.lstrip("@"),
        "encrypted_token": encrypted_token,
        "masked_token": masked_token,
        "db_name": db_name,
        "status": "stopped",
        "pid": None,
        "created_at": now_iso,
        "last_started_at": None,
        "last_stopped_at": None,
        "error_message": None,
        "auto_restart": auto_restart,
    }
    await db.bots.update_one(
        {"bot_id": int(bot_id)},
        {"$set": doc},
        upsert=True
    )
    return doc


async def async_get_bot(bot_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve bot metadata by bot_id."""
    db = get_async_factory_db()
    return await db.bots.find_one({"bot_id": int(bot_id)})


async def async_get_all_bots() -> List[Dict[str, Any]]:
    """Retrieve all registered bots ordered by creation date."""
    db = get_async_factory_db()
    cursor = db.bots.find({}).sort("created_at", -1)
    return await cursor.to_list(length=100)


async def async_update_bot_status(
    bot_id: int,
    status: str,
    pid: Optional[int] = None,
    error_message: Optional[str] = None
):
    """Update runtime status (running, stopped, error) of a bot."""
    db = get_async_factory_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    update_data: Dict[str, Any] = {"status": status}
    if pid is not None:
        update_data["pid"] = pid
    if status == "running":
        update_data["last_started_at"] = now_iso
        update_data["error_message"] = None
    elif status == "stopped":
        update_data["last_stopped_at"] = now_iso
        update_data["pid"] = None
    elif status == "error":
        update_data["error_message"] = error_message
        update_data["pid"] = None

    await db.bots.update_one({"bot_id": int(bot_id)}, {"$set": update_data})


async def async_delete_bot(bot_id: int, drop_database: bool = False) -> bool:
    """Delete a bot from the factory, optionally dropping its isolated database."""
    client = get_async_client()
    db = client[FACTORY_DB_NAME]
    bot = await db.bots.find_one({"bot_id": int(bot_id)})
    if not bot:
        return False

    if drop_database and bot.get("db_name"):
        try:
            await client.drop_database(bot["db_name"])
            log.info("Dropped isolated database %s for bot %s", bot["db_name"], bot_id)
        except Exception as e:
            log.error("Failed to drop database %s: %s", bot.get("db_name"), e)

    res = await db.bots.delete_one({"bot_id": int(bot_id)})
    return res.deleted_count > 0


async def async_get_factory_stats() -> Dict[str, int]:
    """Calculate aggregate stats across all factory bots."""
    db = get_async_factory_db()
    bots = await db.bots.find({}).to_list(length=500)
    total = len(bots)
    running = sum(1 for b in bots if b.get("status") == "running")
    stopped = sum(1 for b in bots if b.get("status") == "stopped")
    errors = sum(1 for b in bots if b.get("status") == "error")
    return {
        "total": total,
        "running": running,
        "stopped": stopped,
        "error": errors,
    }


async def async_get_bot_db_stats(bot_id: int) -> Dict[str, Any]:
    """Retrieve isolated database stats for a specific bot."""
    bot = await async_get_bot(bot_id)
    if not bot:
        return {"users_count": 0, "monitors_count": 0, "db_name": "N/A"}

    db_name = bot.get("db_name", f"tokspy_bot_{bot_id}")
    client = get_async_client()
    child_db = client[db_name]
    try:
        users_count = await child_db.users.count_documents({})
        monitors_count = await child_db.monitors.count_documents({})
        snapshots_count = await child_db.snapshots.count_documents({})
        return {
            "db_name": db_name,
            "users_count": users_count,
            "monitors_count": monitors_count,
            "snapshots_count": snapshots_count,
        }
    except Exception as e:
        log.warning("Could not fetch child DB stats for %s: %s", db_name, e)
        return {
            "db_name": db_name,
            "users_count": 0,
            "monitors_count": 0,
            "snapshots_count": 0,
            "error": str(e)
        }


# ----------------- Synchronous Operations (for CLI / Process Runner) ----------------- #

def sync_get_bot(bot_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve bot metadata synchronously."""
    db = get_sync_factory_db()
    return db.bots.find_one({"bot_id": int(bot_id)})


def sync_update_bot_status(
    bot_id: int,
    status: str,
    pid: Optional[int] = None,
    error_message: Optional[str] = None
):
    """Update runtime status synchronously."""
    db = get_sync_factory_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    update_data: Dict[str, Any] = {"status": status}
    if pid is not None:
        update_data["pid"] = pid
    if status == "running":
        update_data["last_started_at"] = now_iso
        update_data["error_message"] = None
    elif status == "stopped":
        update_data["last_stopped_at"] = now_iso
        update_data["pid"] = None
    elif status == "error":
        update_data["error_message"] = error_message
        update_data["pid"] = None

    db.bots.update_one({"bot_id": int(bot_id)}, {"$set": update_data})


def sync_get_all_bots() -> List[Dict[str, Any]]:
    """Retrieve all bots synchronously."""
    db = get_sync_factory_db()
    return list(db.bots.find({}).sort("created_at", -1))
