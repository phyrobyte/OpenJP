"""Anki UI and collection integration for AnimePi."""

import json
import base64
import platform
import re
import urllib.error
import urllib.request

from aqt import gui_hooks, mw
from aqt.operations import QueryOp
from aqt.qt import QInputDialog, QMenu, QMessageBox, QTimer
from aqt.utils import showInfo, showWarning, tooltip

from .core import (
    ADDON_VERSION, MANAGED_DECK, MANAGED_FIELDS, MANAGED_MODEL, MAX_BATCH,
    PROTOCOL_VERSION, merge_config, review_payload, scan_floor, validate_base_url,
)


class Bridge:
    def __init__(self):
        self.package = mw.addonManager.addonFromModule(__name__)
        self.busy = False
        self.menu = None
        self.review_timer = QTimer(mw)
        self.review_timer.setSingleShot(True)
        self.review_timer.setInterval(30_000)
        self.review_timer.timeout.connect(lambda: self.sync_now(False))

    def config(self):
        return merge_config(mw.addonManager.getConfig(self.package))

    def save_config(self, config):
        mw.addonManager.writeConfig(self.package, config)

    def request(self, method, path, payload=None, token=None, base_url=None):
        config = self.config()
        base = validate_base_url(base_url or config["base_url"])
        headers = {"Accept": "application/json", "User-Agent": f"AnimePi-Anki/{ADDON_VERSION}"}
        auth = token if token is not None else config.get("token")
        if auth:
            headers["Authorization"] = f"Bearer {auth}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=8) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read().decode("utf-8")).get("error")
            except Exception:
                detail = None
            raise RuntimeError(detail or f"AnimePi returned HTTP {exc.code}") from exc

    def paired(self):
        config = self.config()
        return bool(config.get("base_url") and config.get("token") and config.get("enabled", True))

    def pair(self):
        config = self.config()
        url, ok = QInputDialog.getText(mw, "Pair AnimePi", "AnimePi URL:", text=config.get("base_url") or "http://192.168.0.238:8090")
        if not ok:
            return
        try:
            url = validate_base_url(url)
        except ValueError as exc:
            showWarning(str(exc))
            return
        code, ok = QInputDialog.getText(mw, "Pair AnimePi", "Six-digit pairing code:")
        if not ok or not code.strip():
            return

        def operation(_col):
            return self.request("POST", "/api/anki-bridge/pair", {
                "code": code.strip(), "device_name": f"{platform.node()} - Anki Desktop",
            }, token="", base_url=url)

        def success(result):
            config.update({"base_url": result.get("base_url") or url, "token": result["token"],
                           "device_id": result["device_id"], "watermark": 0, "enabled": True})
            self.save_config(config)
            tooltip("AnimePi paired. Running first bridge sync.")
            self.sync_now(interactive=False)

        QueryOp(parent=mw, op=operation, success=success).without_collection().failure(
            lambda exc: showWarning(f"AnimePi pairing failed: {exc}")
        ).run_in_background()

    def settings(self):
        config = self.config()
        scope, ok = QInputDialog.getItem(
            mw, "AnimePi telemetry", "Review scope:",
            ["japanese", "animepi", "all"],
            ["japanese", "animepi", "all"].index(config["telemetry_scope"]), False,
        )
        if not ok:
            return
        searches = config.get("japanese_searches", [])
        value, ok = QInputDialog.getMultiLineText(
            mw, "Japanese card searches", "One Anki search per line:", "\n".join(searches)
        )
        if not ok:
            return
        config["telemetry_scope"] = scope
        config["japanese_searches"] = [line.strip() for line in value.splitlines() if line.strip()]
        self.save_config(config)
        tooltip("AnimePi bridge settings saved.")

    def unpair(self):
        config = self.config()

        def operation(_col):
            return self.request("POST", "/api/anki-bridge/unpair", {})

        def success(_result):
            config.update({"token": "", "device_id": "", "watermark": 0, "enabled": False})
            self.save_config(config)
            tooltip("AnimePi bridge unpaired and its token was revoked.")

        if not self.paired():
            success({})
            return
        QueryOp(parent=mw, op=operation, success=success).without_collection().failure(
            lambda exc: showWarning(
                f"AnimePi could not revoke this device, so local credentials were kept: {exc}"
            )
        ).run_in_background()

    def status(self):
        config = self.config()
        if not self.paired():
            showInfo("AnimePi is not paired.")
            return

        def success(result):
            showInfo(
                f"AnimePi Bridge {ADDON_VERSION}\n"
                f"Server: {config['base_url']}\n"
                f"Telemetry: {config['telemetry_scope']}\n"
                f"Pending cards: {len(result.get('items', []))}\n"
                f"Last review watermark: {config.get('watermark', 0)}"
            )

        QueryOp(parent=mw, op=lambda _col: self.request("GET", "/api/anki-bridge/outbox?limit=10"), success=success).without_collection().failure(
            lambda exc: showWarning(f"AnimePi is unreachable: {exc}")
        ).run_in_background()

    def selected_card_ids(self, col, config):
        scope = config["telemetry_scope"]
        if scope == "all":
            return None
        searches = ["tag:animepi"] if scope == "animepi" else config.get("japanese_searches", [])
        ids = set()
        for search in searches:
            ids.update(col.find_cards(search))
        return ids

    def scoped_card_ids(self, col, config, suffix):
        scope = config["telemetry_scope"]
        if scope == "all":
            return set(col.find_cards(suffix))
        searches = ["tag:animepi"] if scope == "animepi" else config.get("japanese_searches", [])
        ids = set()
        for search in searches:
            ids.update(col.find_cards(f"({search}) {suffix}"))
        return ids

    def collect_reviews(self, col):
        config = self.config()
        watermark = int(config.get("watermark", 0) or 0)
        newest_review = int(col.db.scalar("select coalesce(max(id), 0) from revlog") or 0)
        if newest_review and newest_review < watermark:
            watermark = 0
        floor = scan_floor(watermark)
        selected = self.selected_card_ids(col, config)
        if selected is not None and not selected:
            return {"reviews": [], "max_id": watermark, "snapshot": self.snapshot(col, config)}
        rows = []
        if selected is None:
            rows = col.db.all(
                "select r.id,r.cid,r.ease,r.ivl,r.lastIvl,r.time,r.type,n.tags "
                "from revlog r join cards c on c.id=r.cid join notes n on n.id=c.nid "
                "where r.id>? order by r.id limit ?", floor, MAX_BATCH
            )
        else:
            card_ids = list(selected)
            for start in range(0, len(card_ids), 800):
                chunk = card_ids[start:start + 800]
                marks = ",".join("?" for _ in chunk)
                rows.extend(col.db.all(
                    "select r.id,r.cid,r.ease,r.ivl,r.lastIvl,r.time,r.type,n.tags "
                    f"from revlog r join cards c on c.id=r.cid join notes n on n.id=c.nid where r.id>? and r.cid in ({marks}) order by r.id limit ?",
                    floor, *chunk, MAX_BATCH - len(rows)
                ))
                if len(rows) >= MAX_BATCH:
                    break
        rows.sort(key=lambda row: row[0])
        rows = rows[:MAX_BATCH]
        return {
            "reviews": [review_payload(row) for row in rows],
            "max_id": max([watermark] + [int(row[0]) for row in rows]),
            "snapshot": self.snapshot(col, config),
        }

    def ensure_managed_schema(self, col):
        model = col.models.by_name(MANAGED_MODEL)
        if not model:
            model = col.models.new(MANAGED_MODEL)
            for name in MANAGED_FIELDS:
                col.models.add_field(model, col.models.new_field(name))
            template = col.models.new_template("Immersion")
            template["qfmt"] = (
                '<div class="sentence">{{Sentence}}</div>'
                '<div class="expression">{{Expression}}</div>{{Audio}}'
            )
            template["afmt"] = (
                '{{FrontSide}}<hr id="answer"><div class="reading">{{Reading}}</div>'
                '<div class="meaning">{{Meaning}}</div>{{Image}}'
                '<div class="source">{{Source}} {{Episode}} {{Timestamp}}</div>'
            )
            col.models.add_template(model, template)
            model["css"] = (
                ".card{font-family:Arial,sans-serif;font-size:28px;text-align:center;color:#202124;background:#fff}"
                ".sentence{font-size:34px;margin:18px}.expression{font-weight:700}.reading,.meaning{margin:12px}"
                ".source{font-size:14px;color:#777;margin-top:20px}img{max-width:95%;height:auto}"
            )
            col.models.add(model)
        else:
            existing = {field["name"] for field in model.get("flds", [])}
            changed = False
            for name in MANAGED_FIELDS:
                if name not in existing:
                    col.models.add_field(model, col.models.new_field(name))
                    changed = True
            if changed:
                col.models.save(model)
        col.decks.id(MANAGED_DECK)
        return model

    def capabilities(self, col, config):
        models = []
        for model in col.models.all():
            models.append({
                "id": int(model.get("id") or 0), "name": model.get("name", ""),
                "fields": [field.get("name", "") for field in model.get("flds", [])],
            })
        decks = []
        try:
            raw_decks = col.decks.all()
        except AttributeError:
            raw_decks = []
        for deck in raw_decks:
            decks.append({"id": int(deck.get("id") or 0), "name": deck.get("name", "")})
        searches = []
        for query in config.get("japanese_searches", [])[:50]:
            try:
                count = len(col.find_cards(query))
                searches.append({"query": query, "matches": count, "valid": True})
            except Exception as exc:
                searches.append({"query": query, "matches": 0, "valid": False, "error": str(exc)[:200]})
        return {
            "protocol_version": PROTOCOL_VERSION,
            "addon_version": ADDON_VERSION,
            "anki_version": getattr(mw, "appVersion", ""),
            "models": models, "decks": decks, "searches": searches,
        }

    def snapshot(self, col, config):
        due = len(self.scoped_card_ids(col, config, "is:due"))
        new = len(self.scoped_card_ids(col, config, "is:new"))
        learning = len(self.scoped_card_ids(col, config, "is:learn"))
        return {"due": due, "new": new, "learning": learning, "scope": config["telemetry_scope"]}

    def import_outbox(self, col, items):
        results = []
        for item in items[:3]:
            item_id = item.get("id", "")
            try:
                existing = col.find_notes(f"tag:animepi::id::{item_id}")
                if existing:
                    note_id = int(existing[0])
                    results.append({"id": item_id, "ok": True, "note_id": note_id,
                                    "card_ids": col.find_cards(f"nid:{note_id}")})
                    continue
                data = item["note"]
                model = col.models.by_name(data["model"])
                if not model:
                    raise ValueError(f"Note type not found: {data['model']}")
                note = col.new_note(model)
                written = 0
                for name, value in data.get("fields", {}).items():
                    if name in note:
                        note[name] = value
                        written += 1
                if not written:
                    raise ValueError("None of the configured AnimePi fields exist in this note type.")
                written_media = []
                for media in data.get("media", [])[:2]:
                    filename = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(media.get("filename") or ""))[:180]
                    raw = base64.b64decode(str(media.get("data") or ""), validate=True)
                    if not filename or len(raw) > 2 * 1024 * 1024:
                        raise ValueError("AnimePi media payload failed validation.")
                    col.media.write_data(filename, raw)
                    written_media.append((filename, str(media.get("mime") or "")))
                for filename, mime in written_media:
                    if mime.startswith("audio/") and "Audio" in note and not note["Audio"]:
                        note["Audio"] = f"[sound:{filename}]"
                    elif mime.startswith("image/") and "Image" in note and not note["Image"]:
                        note["Image"] = f'<img src="{filename}">'
                note.tags.extend(tag for tag in data.get("tags", []) if tag not in note.tags)
                deck_id = col.decks.id(data["deck"])
                col.add_note(note, deck_id)
                results.append({"id": item_id, "ok": True, "note_id": int(note.id),
                                "card_ids": col.find_cards(f"nid:{note.id}")})
            except Exception as exc:
                results.append({"id": item_id, "ok": False, "error": str(exc)})
        return results

    def upload_cycle(self, collected, capabilities, import_results, interactive):
        def operation(_col):
            self.request("POST", "/api/anki-bridge/capabilities", capabilities)
            reviews = collected["reviews"]
            if reviews:
                self.request("POST", "/api/anki-bridge/reviews", {"reviews": reviews})
            self.request("POST", "/api/anki-bridge/snapshot", collected["snapshot"])
            for result in import_results:
                item_id = result["id"]
                payload = {key: value for key, value in result.items() if key != "id"}
                self.request("POST", f"/api/anki-bridge/outbox/{item_id}/result", payload)
            self.request("POST", "/api/anki-bridge/heartbeat", {
                "version": ADDON_VERSION, "anki_version": getattr(mw, "appVersion", "")
            })
            return {"reviews": len(reviews), "imports": sum(x.get("ok", False) for x in import_results)}

        def success(result):
            config = self.config()
            config["watermark"] = collected["max_id"]
            self.save_config(config)
            self.busy = False
            if interactive or result["imports"]:
                tooltip(f"AnimePi: {result['reviews']} reviews uploaded, {result['imports']} cards imported. Sync Anki for mobile.")

        def failure(exc):
            self.busy = False
            if interactive:
                showWarning(f"AnimePi sync failed: {exc}")

        QueryOp(parent=mw, op=operation, success=success).without_collection().failure(failure).run_in_background()

    def sync_now(self, interactive=True):
        if not self.paired() or self.busy or mw.col is None:
            if interactive and not self.paired():
                showWarning("Pair AnimePi first.")
            return
        self.busy = True

        def fetch(_col):
            return self.request("GET", "/api/anki-bridge/outbox?limit=3").get("items", [])

        def fetched(items):
            def collect_and_import(col):
                self.ensure_managed_schema(col)
                config = self.config()
                return self.collect_reviews(col), self.capabilities(col, config), self.import_outbox(col, items)

            def completed(result):
                collected, capabilities, imports = result
                self.upload_cycle(collected, capabilities, imports, interactive)

            QueryOp(parent=mw, op=collect_and_import, success=completed).failure(
                lambda exc: self._fail(exc, interactive)
            ).run_in_background()

        QueryOp(parent=mw, op=fetch, success=fetched).without_collection().failure(
            lambda exc: self._fail(exc, interactive)
        ).run_in_background()

    def _fail(self, exc, interactive):
        self.busy = False
        if interactive:
            showWarning(f"AnimePi sync failed: {exc}")

    def schedule_review_sync(self):
        if self.paired():
            self.review_timer.start()

    def install(self):
        self.menu = QMenu("AnimePi", mw)
        self.menu.addAction("Pair", self.pair)
        self.menu.addAction("Sync Now", lambda: self.sync_now(True))
        self.menu.addAction("Status", self.status)
        self.menu.addAction("Settings", self.settings)
        self.menu.addSeparator()
        self.menu.addAction("Unpair", self.unpair)
        mw.form.menuTools.addMenu(self.menu)
        gui_hooks.profile_did_open.append(lambda: QTimer.singleShot(3000, lambda: self.sync_now(False)))
        gui_hooks.sync_did_finish.append(lambda: QTimer.singleShot(1000, lambda: self.sync_now(False)))
        gui_hooks.reviewer_did_answer_card.append(
            lambda _reviewer, _card, _ease: self.schedule_review_sync()
        )


_bridge = None


def install():
    global _bridge
    if _bridge is None:
        _bridge = Bridge()
        _bridge.install()
