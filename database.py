"""
database.py - All MongoDB access for RO Filter Bot.

Collections
-----------
filters            one document per (chat_id, keyword)
chat_settings      one document per chat (auto-delete on/off)
scheduled_deletes  bot messages waiting to be auto-deleted (survives restarts)
locks              single-instance lock so two copies never run together

pymongo is synchronous. bot.py calls these methods through
asyncio.to_thread() so the bot's event loop is never blocked.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from pymongo import ASCENDING, MongoClient
from pymongo.errors import DuplicateKeyError

import config

log = logging.getLogger(__name__)

LOCK_ID = "bot_instance"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Database:
    def __init__(self, uri: str):
        self._uri = uri
        self.client: Optional[MongoClient] = None
        self.db = None

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------
    def connect(self) -> None:
        """Connect, verify the connection and create indexes.

        Raises a pymongo error if MongoDB cannot be reached.
        """
        self.client = MongoClient(
            self._uri,
            serverSelectionTimeoutMS=10_000,
            tz_aware=True,
        )
        self.client.admin.command("ping")  # fail fast if unreachable
        self.db = self.client.get_default_database(default=config.DEFAULT_DB_NAME)
        self._create_indexes()
        log.info("Connected to MongoDB (database: %s)", self.db.name)

    def close(self) -> None:
        if self.client is not None:
            self.client.close()

    def _create_indexes(self) -> None:
        # Unique: a keyword exists only once per group.
        # This index also makes "all filters of a chat" lookups fast.
        self.db.filters.create_index(
            [("chat_id", ASCENDING), ("keyword_lower", ASCENDING)],
            unique=True,
            name="uniq_chat_keyword",
        )
        self.db.scheduled_deletes.create_index(
            [("chat_id", ASCENDING), ("message_id", ASCENDING)],
            unique=True,
            name="uniq_chat_message",
        )
        self.db.scheduled_deletes.create_index("delete_at", name="by_delete_at")

    # ------------------------------------------------------------------
    # Filters
    # ------------------------------------------------------------------
    def add_filter(
        self,
        chat_id: int,
        keyword: str,
        ftype: str,
        file_id: Optional[str],
        text: Optional[str],
        created_by: int,
    ) -> bool:
        """Create or overwrite a filter. Returns True if it was newly created."""
        key = {"chat_id": chat_id, "keyword_lower": keyword.lower()}
        values = {
            "keyword": keyword,
            "type": ftype,
            "file_id": file_id,
            "text": text,
            "created_by": created_by,
            "created_at": utcnow(),
        }
        for _ in range(2):  # a second try covers a rare race on the unique index
            try:
                result = self.db.filters.update_one(key, {"$set": values}, upsert=True)
                return result.upserted_id is not None
            except DuplicateKeyError:
                continue
        return False

    def delete_filter(self, chat_id: int, keyword: str) -> bool:
        result = self.db.filters.delete_one(
            {"chat_id": chat_id, "keyword_lower": keyword.lower()}
        )
        return result.deleted_count > 0

    def delete_all_filters(self, chat_id: int) -> int:
        return self.db.filters.delete_many({"chat_id": chat_id}).deleted_count

    def list_filters(self, chat_id: int) -> list:
        """Filters of a chat, alphabetical (for /filters)."""
        return list(self.db.filters.find({"chat_id": chat_id}).sort("keyword_lower", 1))

    def get_filters_for_matching(self, chat_id: int) -> list:
        """Filters of a chat, LONGEST keyword first (so longer keywords win)."""
        docs = list(self.db.filters.find({"chat_id": chat_id}))
        docs.sort(key=lambda d: len(d["keyword_lower"]), reverse=True)
        return docs

    # ------------------------------------------------------------------
    # Per-group settings
    # ------------------------------------------------------------------
    def get_autodelete(self, chat_id: int) -> bool:
        doc = self.db.chat_settings.find_one({"_id": chat_id})
        return bool(doc and doc.get("autodelete", False))

    def set_autodelete(self, chat_id: int, enabled: bool) -> None:
        self.db.chat_settings.update_one(
            {"_id": chat_id}, {"$set": {"autodelete": enabled}}, upsert=True
        )

    # ------------------------------------------------------------------
    # Scheduled deletions (so pending deletes survive a restart)
    # ------------------------------------------------------------------
    def add_scheduled_delete(self, chat_id: int, message_id: int, delete_at: datetime) -> None:
        self.db.scheduled_deletes.update_one(
            {"chat_id": chat_id, "message_id": message_id},
            {"$set": {"delete_at": delete_at}},
            upsert=True,
        )

    def remove_scheduled_delete(self, chat_id: int, message_id: int) -> None:
        self.db.scheduled_deletes.delete_one({"chat_id": chat_id, "message_id": message_id})

    def get_scheduled_deletes(self) -> list:
        return list(self.db.scheduled_deletes.find().sort("delete_at", 1))

    # ------------------------------------------------------------------
    # Single-instance lock
    # ------------------------------------------------------------------
    def acquire_lock(self, owner: str, ttl: int) -> bool:
        """Take the lock if it is free, expired or already ours."""
        now = utcnow()
        try:
            self.db.locks.update_one(
                {"_id": LOCK_ID, "$or": [{"owner": owner}, {"expires_at": {"$lt": now}}]},
                {"$set": {"owner": owner, "expires_at": now + timedelta(seconds=ttl)}},
                upsert=True,
            )
            return True
        except DuplicateKeyError:
            # Document exists, belongs to someone else and has not expired.
            return False

    def renew_lock(self, owner: str, ttl: int) -> bool:
        result = self.db.locks.update_one(
            {"_id": LOCK_ID, "owner": owner},
            {"$set": {"expires_at": utcnow() + timedelta(seconds=ttl)}},
        )
        return result.matched_count == 1

    def release_lock(self, owner: str) -> None:
        self.db.locks.delete_one({"_id": LOCK_ID, "owner": owner})
