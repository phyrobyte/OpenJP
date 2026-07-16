#!/usr/bin/env python3
"""Bounded social identity and watch-room primitives for AnimePi."""

import base64
import binascii
import os
import re
import secrets
import threading
import time
from pathlib import Path


ROOM_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ROOM_TTL_MS = 6 * 60 * 60 * 1000
MEMBER_TTL_MS = 5 * 60 * 1000
ONLINE_WINDOW_MS = 15 * 1000
MAX_ROOMS = 100
MAX_MEMBERS = 12
MAX_CHAT_MESSAGES = 100
MAX_CHAT_LENGTH = 300
MAX_AVATAR_BYTES = 512 * 1024
AVATAR_TYPES = {
    "png": ("image/png", ".png"),
    "jpeg": ("image/jpeg", ".jpg"),
    "webp": ("image/webp", ".webp"),
}


def now_ms():
    return int(time.time() * 1000)


def public_actor(account):
    return {
        "id": str(account.get("id") or "")[:64],
        "profile_id": str(account.get("profile_id") or "")[:96],
        "display_name": str(account.get("display_name") or account.get("username") or "User")[:60],
        "avatar_version": int(account.get("avatar_version") or 0),
    }


def sanitize_media(value):
    value = value if isinstance(value, dict) else {}
    return {
        "title": str(value.get("title") or "")[:200],
        "season": max(0, min(999, int(value.get("season") or 0))),
        "episode": max(0, min(9999, int(value.get("episode") or 0))),
        "video": str(value.get("video") or "")[:500],
        "duration": max(0.0, min(24 * 60 * 60, float(value.get("duration") or 0))),
    }


def sanitize_playback(value, timestamp=None):
    value = value if isinstance(value, dict) else {}
    return {
        "position": max(0.0, min(24 * 60 * 60, float(value.get("position") or 0))),
        "paused": bool(value.get("paused", True)),
        "rate": max(0.25, min(4.0, float(value.get("rate") or 1))),
        "updated_ms": int(timestamp if timestamp is not None else now_ms()),
    }


class WatchRoomStore:
    def __init__(self, clock=now_ms):
        self.clock = clock
        self.rooms = {}
        self.lock = threading.RLock()

    def _cleanup(self, timestamp):
        for code, room in list(self.rooms.items()):
            if timestamp - room["activity_ms"] > ROOM_TTL_MS:
                self.rooms.pop(code, None)
                continue
            for user_id, member in list(room["members"].items()):
                if timestamp - member["last_seen_ms"] > MEMBER_TTL_MS:
                    room["members"].pop(user_id, None)
            if not room["members"]:
                self.rooms.pop(code, None)
                continue
            if room["host_id"] not in room["members"]:
                successor = min(room["members"].values(), key=lambda item: item["joined_ms"])
                room["host_id"] = successor["id"]
                room["revision"] += 1

    def _room(self, code, user_id, timestamp):
        room = self.rooms.get(str(code or "").strip().upper())
        if not room:
            raise KeyError("Watch room was not found or has expired.")
        if user_id not in room["members"]:
            raise PermissionError("Join this watch room before reading it.")
        room["members"][user_id]["last_seen_ms"] = timestamp
        room["activity_ms"] = timestamp
        return room

    def _snapshot(self, room, timestamp):
        members = []
        for member in room["members"].values():
            item = dict(member)
            item["online"] = timestamp - item["last_seen_ms"] <= ONLINE_WINDOW_MS
            item["is_host"] = item["id"] == room["host_id"]
            members.append(item)
        members.sort(key=lambda item: (not item["is_host"], item["joined_ms"], item["display_name"].casefold()))
        return {
            "code": room["code"],
            "host_id": room["host_id"],
            "media": dict(room["media"]),
            "playback": dict(room["playback"]),
            "revision": room["revision"],
            "messages": [dict(message) for message in room["messages"]],
            "members": members,
            "server_ms": timestamp,
        }

    def create(self, account, media, playback=None):
        timestamp = self.clock()
        actor = public_actor(account)
        if not actor["id"]:
            raise PermissionError("A signed-in account is required.")
        with self.lock:
            self._cleanup(timestamp)
            if len(self.rooms) >= MAX_ROOMS:
                raise ValueError("Too many watch rooms are active. Try again shortly.")
            code = ""
            while not code or code in self.rooms:
                code = "".join(secrets.choice(ROOM_ALPHABET) for _ in range(8))
            member = {
                **actor, "joined_ms": timestamp, "last_seen_ms": timestamp,
                "ready": True, "media_available": True,
            }
            room = {
                "code": code, "host_id": actor["id"], "media": sanitize_media(media),
                "playback": sanitize_playback(playback, timestamp), "revision": 1,
                "created_ms": timestamp, "activity_ms": timestamp,
                "chat_seq": 0, "messages": [],
                "members": {actor["id"]: member},
            }
            self.rooms[code] = room
            return self._snapshot(room, timestamp)

    def join(self, code, account, ready=False, media_available=False):
        timestamp = self.clock()
        actor = public_actor(account)
        with self.lock:
            self._cleanup(timestamp)
            room = self.rooms.get(str(code or "").strip().upper())
            if not room:
                raise KeyError("Watch room was not found or has expired.")
            if actor["id"] not in room["members"] and len(room["members"]) >= MAX_MEMBERS:
                raise ValueError("This watch room is full.")
            previous = room["members"].get(actor["id"], {})
            room["members"][actor["id"]] = {
                **actor,
                "joined_ms": previous.get("joined_ms", timestamp),
                "last_seen_ms": timestamp,
                "ready": bool(ready),
                "media_available": bool(media_available),
            }
            room["activity_ms"] = timestamp
            return self._snapshot(room, timestamp)

    def get(self, code, account):
        timestamp = self.clock()
        actor = public_actor(account)
        with self.lock:
            self._cleanup(timestamp)
            return self._snapshot(self._room(code, actor["id"], timestamp), timestamp)

    def update(self, code, account, playback, media=None):
        timestamp = self.clock()
        actor = public_actor(account)
        with self.lock:
            self._cleanup(timestamp)
            room = self._room(code, actor["id"], timestamp)
            if room["host_id"] != actor["id"]:
                raise PermissionError("Only the room host can control playback.")
            room["playback"] = sanitize_playback(playback, timestamp)
            if media is not None:
                room["media"] = sanitize_media(media)
                for user_id, member in room["members"].items():
                    if user_id != actor["id"]:
                        member["ready"] = False
            room["revision"] += 1
            return self._snapshot(room, timestamp)

    def heartbeat(self, code, account, ready=None, media_available=None):
        timestamp = self.clock()
        actor = public_actor(account)
        with self.lock:
            self._cleanup(timestamp)
            room = self._room(code, actor["id"], timestamp)
            member = room["members"][actor["id"]]
            member.update(actor)
            if ready is not None:
                member["ready"] = bool(ready)
            if media_available is not None:
                member["media_available"] = bool(media_available)
            return self._snapshot(room, timestamp)

    def chat(self, code, account, text):
        timestamp = self.clock()
        actor = public_actor(account)
        clean = " ".join(str(text or "").split())[:MAX_CHAT_LENGTH]
        if not clean:
            raise ValueError("Message cannot be empty.")
        with self.lock:
            self._cleanup(timestamp)
            room = self._room(code, actor["id"], timestamp)
            room["chat_seq"] += 1
            room["messages"].append({
                "id": room["chat_seq"], "sender_id": actor["id"],
                "display_name": actor["display_name"], "text": clean,
                "sent_ms": timestamp,
            })
            room["messages"] = room["messages"][-MAX_CHAT_MESSAGES:]
            return self._snapshot(room, timestamp)

    def leave(self, code, account):
        timestamp = self.clock()
        actor = public_actor(account)
        with self.lock:
            self._cleanup(timestamp)
            room = self.rooms.get(str(code or "").strip().upper())
            if not room or actor["id"] not in room["members"]:
                return {"ok": True, "closed": not bool(room)}
            room["members"].pop(actor["id"], None)
            if not room["members"]:
                self.rooms.pop(room["code"], None)
                return {"ok": True, "closed": True}
            if room["host_id"] == actor["id"]:
                successor = min(room["members"].values(), key=lambda item: item["joined_ms"])
                room["host_id"] = successor["id"]
                room["revision"] += 1
            room["activity_ms"] = timestamp
            return {"ok": True, "closed": False, "room": self._snapshot(room, timestamp)}


def avatar_dir(cfg):
    return Path(cfg["library_dir"]) / ".animepi_avatars"


def avatar_stem(profile_id):
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(profile_id or ""))[:96]
    if not clean:
        raise ValueError("Invalid profile identity.")
    return clean


def find_avatar(cfg, profile_id):
    directory = avatar_dir(cfg)
    stem = avatar_stem(profile_id)
    for mime, suffix in AVATAR_TYPES.values():
        path = directory / f"{stem}{suffix}"
        if path.is_file():
            return path, mime
    return None, None


def delete_avatar(cfg, profile_id):
    directory = avatar_dir(cfg)
    stem = avatar_stem(profile_id)
    for _mime, suffix in AVATAR_TYPES.values():
        (directory / f"{stem}{suffix}").unlink(missing_ok=True)


def save_avatar(cfg, profile_id, data_url):
    match = re.fullmatch(r"data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=\r\n]+)", str(data_url or ""))
    if not match:
        raise ValueError("Avatar must be a PNG, JPEG, or WebP image.")
    kind = match.group(1)
    try:
        payload = base64.b64decode(match.group(2), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Avatar image data is invalid.") from exc
    if not payload or len(payload) > MAX_AVATAR_BYTES:
        raise ValueError("Avatar must be smaller than 512 KB after resizing.")
    valid = (
        kind == "png" and payload.startswith(b"\x89PNG\r\n\x1a\n")
        or kind == "jpeg" and payload.startswith(b"\xff\xd8\xff")
        or kind == "webp" and payload.startswith(b"RIFF") and payload[8:12] == b"WEBP"
    )
    if not valid:
        raise ValueError("Avatar file signature does not match its image type.")
    directory = avatar_dir(cfg)
    directory.mkdir(parents=True, exist_ok=True)
    stem = avatar_stem(profile_id)
    delete_avatar(cfg, profile_id)
    mime, suffix = AVATAR_TYPES[kind]
    target = directory / f"{stem}{suffix}"
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temporary.write_bytes(payload)
    temporary.replace(target)
    return target, mime
