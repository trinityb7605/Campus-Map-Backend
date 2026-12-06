"""
Connections between users (chat) + per-connection location sharing.

Everything here requires a logged-in user (Bearer token), like favorites/schedules.

Collections (indexes are created in mainmongo.py):
  connections     {requester, recipient, status: "pending"|"accepted", pair, created_at, accepted_at}
                  `pair` = both user ids sorted, so a pair of users can only have ONE row
  location_shares {owner, viewer, created_at}   "owner shares their location with viewer"

Live messages are NOT stored here: they go through the separate chat_server (WebSocket).
"""
import re
from datetime import datetime, timezone
from typing import Any, Annotated

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from auth import CurrentUser
from mainmongo import get_database
from schema import (
    ConnectionRequestCreate,
    ConnectionRequestOut,
    ConnectionRequestResult,
    ConnectionsResponse,
    ConnectionOut,
    RequestRef,
    SharingOut,
    UserSearchResult,
)

router = APIRouter(tags=["social"])

MAX_SEARCH_RESULTS = 20


def get_connections_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["connections"]


def get_shares_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["location_shares"]


def get_users(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["users"]


ConnectionsCollection = Annotated[Collection, Depends(get_connections_collection)]
SharesCollection = Annotated[Collection, Depends(get_shares_collection)]
UsersCol = Annotated[Collection, Depends(get_users)]


def _object_id(value: str, what: str = "User") -> ObjectId:
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{what} not found")


def _pair_key(a: ObjectId, b: ObjectId) -> str:
    return ":".join(sorted([str(a), str(b)]))


# search people by username or exact email (never returns emails)
@router.get("/users/search", response_model=list[UserSearchResult])
def search_users(
    q: Annotated[str, Query(min_length=2, max_length=254)],
    current_user: CurrentUser,
    users: UsersCol,
    connections: ConnectionsCollection,
) -> list[dict]:
    text = q.strip()
    if len(text) < 2:
        return []
    me = current_user["_id"]
    user_filter: dict[str, Any] = {"_id": {"$ne": me}}
    if "@" in text:
        user_filter["$or"] = [
            {"username": {"$regex": re.escape(text), "$options": "i"}},
            {"email": text.lower()},
        ]
    else:
        user_filter["username"] = {"$regex": re.escape(text), "$options": "i"}
    found = list(
        users.find(
            user_filter,
            {"username": 1},
        )
        .sort("username", 1)
        .limit(MAX_SEARCH_RESULTS)
    )
    links = {
        doc["pair"]: doc
        for doc in connections.find({"pair": {"$in": [_pair_key(me, u["_id"]) for u in found]}})
    }
    results = []
    for user in found:
        link = links.get(_pair_key(me, user["_id"]))
        if link is None:
            relationship = "none"
        elif link["status"] == "accepted":
            relationship = "connected"
        elif link["requester"] == me:
            relationship = "requested"
        else:
            relationship = "incoming"
        results.append({"id": str(user["_id"]), "username": user["username"], "relationship": relationship})
    return results


# everything the chat screens need in one call: my connections + pending requests
@router.get("/connections", response_model=ConnectionsResponse)
def get_connections(
    current_user: CurrentUser,
    users: UsersCol,
    connections: ConnectionsCollection,
    shares: SharesCollection,
) -> dict:
    me = current_user["_id"]
    docs = list(connections.find({"$or": [{"requester": me}, {"recipient": me}]}))
    other_of = lambda d: d["recipient"] if d["requester"] == me else d["requester"]  # noqa: E731
    names = {
        u["_id"]: u["username"]
        for u in users.find({"_id": {"$in": [other_of(d) for d in docs]}}, {"username": 1})
    }
    i_share_with = {s["viewer"] for s in shares.find({"owner": me})}
    shares_with_me = {s["owner"] for s in shares.find({"viewer": me})}

    accepted, pending = [], []
    for doc in sorted(docs, key=lambda d: d["created_at"]):
        other = other_of(doc)
        if other not in names:
            continue  # the other account was deleted
        if doc["status"] == "accepted":
            accepted.append({
                "id": str(other),
                "username": names[other],
                "sharesWithMe": other in shares_with_me,
                "sharingWithThem": other in i_share_with,
            })
        else:
            pending.append({
                "id": str(doc["_id"]),
                "userId": str(other),
                "username": names[other],
                "direction": "outgoing" if doc["requester"] == me else "incoming",
            })
    return {"connections": accepted, "requests": pending}


# send a connection request (if they already asked me, this accepts theirs)
@router.post("/connections/requests", response_model=ConnectionRequestResult, status_code=status.HTTP_201_CREATED)
def send_request(
    body: ConnectionRequestCreate,
    current_user: CurrentUser,
    users: UsersCol,
    connections: ConnectionsCollection,
) -> dict:
    me = current_user["_id"]
    target = _object_id(body.userId)
    if target == me:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You can't connect with yourself.")
    if users.find_one({"_id": target}, {"_id": 1}) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    pair = _pair_key(me, target)
    existing = connections.find_one({"pair": pair})
    if existing is not None:
        if existing["status"] == "accepted":
            raise HTTPException(status.HTTP_409_CONFLICT, "You are already connected.")
        if existing["requester"] == me:
            raise HTTPException(status.HTTP_409_CONFLICT, "Request already sent.")
        # they asked me first: sending one back means "yes"
        connections.update_one(
            {"_id": existing["_id"]},
            {"$set": {"status": "accepted", "accepted_at": datetime.now(timezone.utc)}},
        )
        return {"id": str(existing["_id"]), "userId": str(target), "status": "connected"}

    document = {
        "requester": me,
        "recipient": target,
        "status": "pending",
        "pair": pair,
        "created_at": datetime.now(timezone.utc),
    }
    try:
        connections.insert_one(document)
    except DuplicateKeyError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Request already sent.")
    return {"id": str(document["_id"]), "userId": str(target), "status": "pending"}


# accept a request someone sent ME
@router.post("/connections/requests/{request_id}/accept", response_model=RequestRef)
def accept_request(
    request_id: str,
    current_user: CurrentUser,
    connections: ConnectionsCollection,
) -> dict:
    result = connections.update_one(
        {"_id": _object_id(request_id, "Request"), "recipient": current_user["_id"], "status": "pending"},
        {"$set": {"status": "accepted", "accepted_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    return {"id": request_id}


# decline a request sent to me, or cancel one I sent (pending only)
@router.delete("/connections/requests/{request_id}", response_model=RequestRef)
def delete_request(
    request_id: str,
    current_user: CurrentUser,
    connections: ConnectionsCollection,
) -> dict:
    me = current_user["_id"]
    result = connections.delete_one({
        "_id": _object_id(request_id, "Request"),
        "status": "pending",
        "$or": [{"requester": me}, {"recipient": me}],
    })
    if result.deleted_count == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    return {"id": request_id}


# start sharing MY location with a connection
@router.put("/sharing/{user_id}", response_model=SharingOut)
def start_sharing(
    user_id: str,
    current_user: CurrentUser,
    connections: ConnectionsCollection,
    shares: SharesCollection,
) -> dict:
    me = current_user["_id"]
    other = _object_id(user_id)
    link = connections.find_one({"pair": _pair_key(me, other), "status": "accepted"}, {"_id": 1})
    if link is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only share with your connections.")
    shares.update_one(
        {"owner": me, "viewer": other},
        {"$setOnInsert": {"created_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return {"userId": user_id, "sharing": True}


# stop sharing MY location with that user
@router.delete("/sharing/{user_id}", response_model=SharingOut)
def stop_sharing(
    user_id: str,
    current_user: CurrentUser,
    shares: SharesCollection,
) -> dict:
    shares.delete_one({"owner": current_user["_id"], "viewer": _object_id(user_id)})
    return {"userId": user_id, "sharing": False}
