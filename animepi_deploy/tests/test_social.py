import base64
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_social as social


def account(user_id, profile_id=None):
    return {
        "id": user_id, "username": user_id, "display_name": user_id.title(),
        "profile_id": profile_id or f"profile-{user_id}",
    }


class WatchRoomTests(unittest.TestCase):
    def setUp(self):
        self.time = 1_000_000
        self.rooms = social.WatchRoomStore(clock=lambda: self.time)
        self.host = account("host")
        self.guest = account("guest")

    def test_room_lifecycle_and_host_authority(self):
        room = self.rooms.create(
            self.host,
            {"title": "Series", "season": 1, "episode": 2, "duration": 1440},
            {"position": 12, "paused": True, "rate": 1},
        )
        joined = self.rooms.join(room["code"].lower(), self.guest, media_available=True)
        self.assertEqual(len(joined["members"]), 2)
        with self.assertRaisesRegex(PermissionError, "host"):
            self.rooms.update(room["code"], self.guest, {"position": 20, "paused": False})
        updated = self.rooms.update(room["code"], self.host, {"position": 20, "paused": False})
        self.assertEqual(updated["revision"], 2)
        self.assertFalse(updated["playback"]["paused"])
        self.assertEqual(updated["media"]["video"], "")

    def test_chat_is_bounded_and_member_scoped(self):
        room = self.rooms.create(self.host, {"title": "Series", "video": "Series/E02.web.mp4"})
        self.rooms.join(room["code"], self.guest)
        posted = self.rooms.chat(room["code"], self.guest, "  hello   room  ")
        self.assertEqual(posted["messages"][0]["text"], "hello room")
        self.assertEqual(posted["messages"][0]["sender_id"], "guest")
        self.assertEqual(posted["media"]["video"], "Series/E02.web.mp4")
        outsider = account("outsider")
        with self.assertRaises(PermissionError):
            self.rooms.chat(room["code"], outsider, "nope")
        for index in range(social.MAX_CHAT_MESSAGES + 5):
            self.rooms.chat(room["code"], self.host, f"message {index}")
        snapshot = self.rooms.get(room["code"], self.host)
        self.assertEqual(len(snapshot["messages"]), social.MAX_CHAT_MESSAGES)
        self.assertEqual(snapshot["messages"][-1]["text"], "message 104")

    def test_host_transfer_and_presence(self):
        room = self.rooms.create(self.host, {"title": "Series"})
        self.time += 100
        self.rooms.join(room["code"], self.guest)
        result = self.rooms.leave(room["code"], self.host)
        self.assertEqual(result["room"]["host_id"], "guest")
        self.time += social.ONLINE_WINDOW_MS + 1
        snapshot = self.rooms.get(room["code"], self.guest)
        self.assertTrue(snapshot["members"][0]["online"])

    def test_room_requires_membership_and_expires(self):
        room = self.rooms.create(self.host, {"title": "Series"})
        with self.assertRaises(PermissionError):
            self.rooms.get(room["code"], self.guest)
        self.time += social.ROOM_TTL_MS + 1
        with self.assertRaises(KeyError):
            self.rooms.join(room["code"], self.guest)

    def test_disconnected_host_eventually_transfers_control(self):
        room = self.rooms.create(self.host, {"title": "Series"})
        self.time += 100
        self.rooms.join(room["code"], self.guest)
        self.time += social.MEMBER_TTL_MS - 50
        snapshot = self.rooms.get(room["code"], self.guest)
        self.assertEqual(snapshot["host_id"], "guest")


class AvatarTests(unittest.TestCase):
    def test_avatar_round_trip_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"library_dir": tmp}
            png = b"\x89PNG\r\n\x1a\n" + b"small-image"
            data = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
            path, mime = social.save_avatar(cfg, "profile-one", data)
            self.assertEqual(mime, "image/png")
            self.assertEqual(path.read_bytes(), png)
            self.assertEqual(social.find_avatar(cfg, "profile-one")[0], path)
            social.delete_avatar(cfg, "profile-one")
            self.assertIsNone(social.find_avatar(cfg, "profile-one")[0])

    def test_avatar_rejects_mismatched_signature(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = "data:image/png;base64," + base64.b64encode(b"not png").decode("ascii")
            with self.assertRaisesRegex(ValueError, "signature"):
                social.save_avatar({"library_dir": tmp}, "profile-one", data)


if __name__ == "__main__":
    unittest.main()
