import base64
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_social
import animepi_learning
import animepi_web


class SocialApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.config = root / "config.json"
        animepi_web.save_json(self.config, {"library_dir": str(root)})
        state = animepi_web.default_state()
        state["profiles"] = {
            "profile-host": animepi_web.new_profile("profile-host", "Host"),
            "profile-guest": animepi_web.new_profile("profile-guest", "Guest"),
        }
        for user_id in ("host", "guest"):
            state["accounts"][user_id] = {
                "id": user_id, "username": user_id, "display_name": user_id.title(),
                "profile_id": f"profile-{user_id}", "role": "admin" if user_id == "host" else "learner",
                "created": 1, "password": animepi_web.password_record("test-password"),
            }
        animepi_web.save_state({"library_dir": str(root)}, state)
        animepi_web.WATCH_ROOMS = animepi_social.WatchRoomStore()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), animepi_web.AnimePiHandler)
        self.server.config_path = str(self.config)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.host = self.login("host")
        self.guest = self.login("guest")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def login(self, username, password="test-password"):
        session = requests.Session()
        response = session.post(
            self.url + "/api/auth/login",
            json={"username": username, "password": password}, timeout=3,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return session

    def test_room_control_is_authenticated_and_host_scoped(self):
        created = self.host.post(
            self.url + "/api/watch/rooms",
            json={
                "media": {"title": "Series", "season": 1, "episode": 2, "duration": 1400},
                "playback": {"position": 10, "paused": True, "rate": 1},
            }, timeout=3,
        )
        self.assertEqual(created.status_code, 201, created.text)
        code = created.json()["room"]["code"]
        joined = self.guest.post(
            self.url + "/api/watch/rooms/join", json={"code": code}, timeout=3
        )
        self.assertEqual(joined.status_code, 200, joined.text)
        denied = self.guest.post(
            self.url + f"/api/watch/rooms/{code}/state",
            json={"playback": {"position": 20, "paused": False}}, timeout=3,
        )
        self.assertEqual(denied.status_code, 403)
        snapshot = self.guest.get(self.url + f"/api/watch/rooms/{code}", timeout=3)
        self.assertEqual(len(snapshot.json()["room"]["members"]), 2)
        message = self.guest.post(
            self.url + f"/api/watch/rooms/{code}/chat",
            json={"text": "ready when you are"}, timeout=3,
        )
        self.assertEqual(message.status_code, 200, message.text)
        self.assertEqual(message.json()["room"]["messages"][0]["sender_id"], "guest")

    def test_avatar_upload_appears_in_public_user(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        uploaded = self.host.post(
            self.url + "/api/profile/avatar",
            json={"data_url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")},
            timeout=3,
        )
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        status = self.host.get(self.url + "/api/auth/status", timeout=3).json()
        self.assertTrue(status["user"]["avatar_url"])
        image = self.host.get(self.url + status["user"]["avatar_url"], timeout=3)
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.headers["Content-Type"], "image/png")

    def test_large_json_bootstrap_is_gzip_encoded(self):
        state = animepi_web.load_state({"library_dir": str(Path(self.temp.name))})
        profile = state["profiles"]["profile-host"]
        profile["progress"] = {
            f"episode-{index}": {"title": "Episode " + ("x" * 80), "time": index}
            for index in range(100)
        }
        animepi_web.save_state({"library_dir": str(Path(self.temp.name))}, state)

        response = self.host.get(self.url + "/api/state", timeout=3)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
        self.assertIn("profile-host", response.json()["profiles"])

    def test_onboarding_lifecycle_is_resumable_and_profile_scoped(self):
        initial = self.host.get(self.url + "/api/onboarding", timeout=3).json()
        self.assertEqual(initial["onboarding"]["status"], "available")

        started = self.host.post(self.url + "/api/onboarding/start", json={}, timeout=3).json()
        self.assertEqual(started["onboarding"]["status"], "in_progress")
        progressed = self.host.post(self.url + "/api/onboarding/progress", json={
            "step": "learning", "completed": True, "current_step": "playback",
        }, timeout=3).json()
        self.assertEqual(progressed["onboarding"]["current_step"], "playback")
        self.assertEqual(progressed["onboarding"]["completed_steps"], ["learning"])

        guest = self.guest.get(self.url + "/api/onboarding", timeout=3).json()
        self.assertEqual(guest["onboarding"]["status"], "available")
        completed = self.host.post(self.url + "/api/onboarding/complete", json={}, timeout=3).json()
        self.assertEqual(completed["onboarding"]["status"], "completed")
        self.assertTrue(completed["onboarding"]["completed_at"])

        restarted = self.host.post(
            self.url + "/api/onboarding/start", json={"restart": True}, timeout=3,
        ).json()
        self.assertEqual(restarted["onboarding"]["current_step"], "learning")
        self.assertEqual(restarted["onboarding"]["completed_steps"], [])

    def test_episode_plan_returns_normal_contextual_review_without_experiment_assignments(self):
        cfg = {"library_dir": str(Path(self.temp.name))}
        state = animepi_web.load_state(cfg)
        profile = state["profiles"]["profile-host"]
        animepi_learning.merge_word_events(profile, [{
            "lemma": "見る", "reading": "みる", "pos": "動詞", "kind": "notice",
            "sentence": "映画を見る。", "video": "show/episode.mp4", "title": "Show",
        }])
        animepi_web.save_state(cfg, state)

        response = self.host.post(
            self.url + "/api/learning/episode-plan",
            json={"title": "Show", "video": "show/episode.mp4"},
            timeout=3,
        )

        self.assertEqual(response.status_code, 200, response.text)
        plan = response.json()
        self.assertEqual(plan["primers"][0]["lemma"], "見る")
        self.assertEqual(plan["echoes"][0]["lemma"], "見る")
        self.assertNotIn("assignment", plan["primers"][0])

    def test_admin_can_create_account_and_validation_error_is_returned(self):
        invalid = self.host.post(
            self.url + "/api/accounts",
            json={"username": "new-user", "display_name": "New User", "password": "short"},
            timeout=3,
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("at least 8", invalid.json()["error"])

        created = self.host.post(
            self.url + "/api/accounts",
            json={"username": "new-user", "display_name": "New User", "password": "long-enough"},
            timeout=3,
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["user"]["username"], "new-user")
        new_user = self.login("new-user", "long-enough")
        onboarding = new_user.get(self.url + "/api/onboarding", timeout=3).json()["onboarding"]
        self.assertEqual(onboarding["status"], "pending")

        denied = self.guest.post(
            self.url + "/api/accounts",
            json={"username": "another", "display_name": "Another", "password": "long-enough"},
            timeout=3,
        )
        self.assertEqual(denied.status_code, 403)


if __name__ == "__main__":
    unittest.main()
