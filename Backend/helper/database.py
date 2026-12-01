import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import quote

from bson import ObjectId
from bson.errors import InvalidId
import motor.motor_asyncio
from pydantic import ValidationError

from Backend.logger import LOGGER
from Backend.config import Telegram
from Backend.helper.encrypt import encode_string
from Backend.helper.modal import MediaSchema
from Backend.helper.settings import settings
from Backend.helper.titles import match_collections


def _is_object_id(value: str) -> bool:
    """24 hex chars = Mongo _id (used in the short bot deep-link)."""
    return isinstance(value, str) and len(value) == 24 and re.fullmatch(r"[0-9a-fA-F]{24}", value) is not None


class Database:
    def __init__(self, connection_uri: str = Telegram.DATABASE, db_name: str = "projectS"):
        self._conn = None
        self.db = None
        self.media_collection = None
        self.deploy_config = None
        self.settings_collection = None
        self.join_requests = None
        self.connection_uri = connection_uri
        self.db_name = db_name

    async def connect(self):
        """Establish a connection to the database."""
        try:
            if self._conn is not None:
                self._conn.close()

            self._conn = motor.motor_asyncio.AsyncIOMotorClient(self.connection_uri)
            self.db = self._conn[self.db_name]

            # One collection for every file
            self.media_collection = self.db["media"]
            self.deploy_config = self.db["deploy_config"]
            self.settings_collection = self.db["settings"]
            self.join_requests = self.db["join_requests"]

            LOGGER.info("Database connection established")
        except Exception as e:
            LOGGER.error(f"Error connecting to the database: {e}")
            self._conn = None
            self.db = None
            return

        # Indexes (unique file_unique_id stops duplicates)
        try:
            await self.media_collection.create_index("file_unique_id", unique=True)
            await self.media_collection.create_index("id")
            await self.media_collection.create_index("collections")
            await self.media_collection.create_index([("added_on", -1)])
            await self.join_requests.create_index([("user_id", 1), ("chat_id", 1)], unique=True)
            # a join request is only trusted for 30 days
            await self.join_requests.create_index("at", expireAfterSeconds=30 * 24 * 3600)
        except Exception as e:
            LOGGER.warning(f"Could not create indexes: {e}")

    async def disconnect(self):
        """Close the database connection."""
        if self._conn is not None:
            self._conn.close()
            LOGGER.info("Database connection closed")
        self._conn = None
        self.db = None
        self.media_collection = None
        self.settings_collection = None
        self.join_requests = None

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    @staticmethod
    def to_public(doc: dict) -> dict:
        """Shape of one item in every API response."""
        media_id = doc["id"]
        name = quote(doc.get("file_name") or "video.mkv")
        added_on = doc.get("added_on")
        return {
            "id": media_id,
            "title": doc.get("title", ""),
            "collections": doc.get("collections", []),
            "size": doc.get("size", ""),
            "file_name": doc.get("file_name", ""),
            "added_on": added_on.isoformat() if isinstance(added_on, datetime) else added_on,
            "thumbnail": f"/thumb/{media_id}",
            "stream": f"/dl/{media_id}/{name}",
            "watch": f"/watch/{media_id}",
            # use as  https://t.me/<bot>?start=<bot_param>
            "bot_param": f"file_{doc['_id']}" if "_id" in doc else None,
        }

    @staticmethod
    def resolve_collection(name: str) -> str:
        """Case-insensitive lookup of a collection name from the config."""
        wanted = name.strip().lower()
        for col in settings.collections:
            if col.name.lower() == wanted:
                return col.name
        if settings.default_collection.lower() == wanted:
            return settings.default_collection
        return name.strip()

    @staticmethod
    def _id_filter(identifier: str) -> dict:
        """Accept the long encoded id or the short Mongo _id."""
        if _is_object_id(identifier):
            try:
                return {"_id": ObjectId(identifier)}
            except InvalidId:
                pass
        return {"id": identifier}

    # ------------------------------------------------------------------
    # write
    # ------------------------------------------------------------------
    async def insert_media(
        self,
        title: str,
        collections: List[str],
        hash: str,
        channel: int,
        msg_id: int,
        size: str,
        file_name: str,
        mime_type: str,
        file_unique_id: str,
        has_thumb: bool,
    ) -> Optional[dict]:
        """
        Save one file. Returns {"id": <encoded id>, "created": bool}
        (created=False -> same file was already saved, nothing changed).
        """
        if self.media_collection is None:
            LOGGER.error("Database is not connected. Did you call db.connect()?")
            return None

        encoded_id = await encode_string({"chat_id": channel, "msg_id": msg_id, "hash": hash})

        try:
            doc = MediaSchema(
                title=title,
                collections=collections,
                id=encoded_id,
                size=size,
                file_name=file_name or "video.mkv",
                mime_type=mime_type or "",
                file_unique_id=file_unique_id,
                has_thumb=has_thumb,
            ).model_dump()
        except ValidationError as e:
            LOGGER.error(f"Validation error: {e}")
            return None

        on_insert = {k: v for k, v in doc.items() if k != "file_unique_id"}
        result = await self.media_collection.update_one(
            {"file_unique_id": file_unique_id},
            {"$setOnInsert": on_insert},
            upsert=True,
        )
        return {"id": encoded_id, "created": result.upserted_id is not None}

    async def delete_media(self, identifier: str) -> bool:
        result = await self.media_collection.delete_one(self._id_filter(identifier))
        if result.deleted_count > 0:
            LOGGER.info(f"Media {identifier} deleted successfully.")
            return True
        LOGGER.info(f"No media found for {identifier}.")
        return False

    # ------------------------------------------------------------------
    # read
    # ------------------------------------------------------------------
    async def get_media(self, identifier: str) -> Optional[dict]:
        """Return one raw document by encoded id or by short Mongo _id."""
        return await self.media_collection.find_one(self._id_filter(identifier))

    async def list_media(self, collection: Optional[str], page: int, page_size: int) -> dict:
        query = {"collections": self.resolve_collection(collection)} if collection else {}
        skip = (page - 1) * page_size

        total = await self.media_collection.count_documents(query)
        cursor = (
            self.media_collection.find(query)
            .sort([("added_on", -1), ("_id", -1)])
            .skip(skip)
            .limit(page_size)
        )
        items = [self.to_public(d) for d in await cursor.to_list(length=page_size)]
        return {"total_count": total, "media": items}

    async def search_documents(
        self, query: str, page: int, page_size: int, collection: Optional[str] = None
    ) -> dict:
        words = [w for w in query.split() if w][:20]
        if not words:
            return {"total_count": 0, "results": []}

        # every word must be present in the title (any order)
        mongo_query: dict = {"$and": [{"title": {"$regex": re.escape(w), "$options": "i"}} for w in words]}
        if collection:
            mongo_query["$and"].append({"collections": self.resolve_collection(collection)})

        skip = (page - 1) * page_size
        total = await self.media_collection.count_documents(mongo_query)
        cursor = (
            self.media_collection.find(mongo_query)
            .sort([("added_on", -1), ("_id", -1)])
            .skip(skip)
            .limit(page_size)
        )
        items = [self.to_public(d) for d in await cursor.to_list(length=page_size)]
        return {"total_count": total, "results": items}

    async def list_collections(self) -> dict:
        """Every collection with its file count (configured ones first, even if empty)."""
        pipeline = [
            {"$unwind": "$collections"},
            {"$group": {"_id": "$collections", "count": {"$sum": 1}}},
        ]
        rows = await self.media_collection.aggregate(pipeline).to_list(None)
        counts = {r["_id"]: r["count"] for r in rows}

        names = [c.name for c in settings.collections]
        if settings.default_collection not in names:
            names.append(settings.default_collection)
        # collections that exist in DB but were later removed from config
        names += sorted(n for n in counts if n not in names)

        total = await self.media_collection.count_documents({})
        return {
            "total_count": total,
            "collections": [{"name": n, "count": counts.get(n, 0)} for n in names],
        }

    # ------------------------------------------------------------------
    # admin panel
    # ------------------------------------------------------------------
    @classmethod
    def to_admin(cls, doc: dict) -> dict:
        item = cls.to_public(doc)
        item["_id"] = str(doc["_id"])
        item["mime_type"] = doc.get("mime_type", "")
        return item

    @staticmethod
    def _split_ids(identifiers: List[str]) -> dict:
        """Mixed list of short Mongo ids and long encoded ids -> one Mongo filter."""
        oids, encoded = [], []
        for ident in identifiers:
            if _is_object_id(ident):
                oids.append(ObjectId(ident))
            else:
                encoded.append(ident)
        clauses = []
        if oids:
            clauses.append({"_id": {"$in": oids}})
        if encoded:
            clauses.append({"id": {"$in": encoded}})
        return {"$or": clauses} if clauses else {"_id": None}

    async def admin_list_media(
        self, query: str, collection: Optional[str], page: int, page_size: int
    ) -> dict:
        clauses: List[dict] = [
            {"title": {"$regex": re.escape(w), "$options": "i"}} for w in (query or "").split()[:20]
        ]
        if collection:
            clauses.append({"collections": self.resolve_collection(collection)})
        mongo_query = {"$and": clauses} if clauses else {}

        total = await self.media_collection.count_documents(mongo_query)
        cursor = (
            self.media_collection.find(mongo_query)
            .sort([("added_on", -1), ("_id", -1)])
            .skip((page - 1) * page_size)
            .limit(page_size)
        )
        items = [self.to_admin(d) for d in await cursor.to_list(length=page_size)]
        return {"total_count": total, "page": page, "page_size": page_size, "media": items}

    async def update_media(
        self, identifier: str, title: Optional[str] = None, collections: Optional[List[str]] = None,
        reclassify: bool = False,
    ) -> Optional[dict]:
        """Edit one file. reclassify=True recomputes its collections from the (new) title."""
        flt = self._id_filter(identifier)
        doc = await self.media_collection.find_one(flt)
        if not doc:
            return None
        changes: dict = {}
        if title is not None:
            changes["title"] = title
        if collections is not None:
            changes["collections"] = collections
        elif reclassify:
            changes["collections"] = match_collections(
                changes.get("title", doc.get("title", "")), settings.collections, settings.default_collection
            )
        if changes:
            await self.media_collection.update_one({"_id": doc["_id"]}, {"$set": changes})
            doc.update(changes)
        return self.to_admin(doc)

    async def delete_many(self, identifiers: List[str]) -> int:
        result = await self.media_collection.delete_many(self._split_ids(identifiers))
        LOGGER.info(f"Bulk delete: {result.deleted_count} file(s) removed")
        return result.deleted_count

    async def bulk_set_collections(self, identifiers: List[str], collections: List[str], mode: str) -> int:
        update = (
            {"$set": {"collections": collections}}
            if mode == "replace"
            else {"$addToSet": {"collections": {"$each": collections}}}
        )
        result = await self.media_collection.update_many(self._split_ids(identifiers), update)
        return result.modified_count

    async def reapply_collections(self) -> dict:
        """Run the current collection rules over every stored title."""
        from pymongo import UpdateOne

        scanned = changed = 0
        ops: List[UpdateOne] = []
        cursor = self.media_collection.find({}, {"title": 1, "collections": 1})
        async for doc in cursor:
            scanned += 1
            wanted = match_collections(doc.get("title", ""), settings.collections, settings.default_collection)
            if sorted(wanted) != sorted(doc.get("collections", [])):
                ops.append(UpdateOne({"_id": doc["_id"]}, {"$set": {"collections": wanted}}))
                changed += 1
            if len(ops) >= 500:
                await self.media_collection.bulk_write(ops, ordered=False)
                ops = []
        if ops:
            await self.media_collection.bulk_write(ops, ordered=False)
        LOGGER.info(f"Collections re-applied: {changed} of {scanned} files changed")
        return {"scanned": scanned, "changed": changed}
