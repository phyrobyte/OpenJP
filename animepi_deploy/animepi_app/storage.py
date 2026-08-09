"""Transactional persistence and legacy JSON migration for AnimePi."""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path


SCHEMA_VERSION = 2
_DATABASES = {}


def database_path(cfg):
    configured = (cfg.get("database") or {}).get("path")
    if configured:
        return Path(configured).expanduser()
    if cfg.get("library_dir"):
        return Path(cfg["library_dir"]) / ".animepi.db"
    if cfg.get("state_file"):
        return Path(cfg["state_file"]).resolve().parent / ".animepi.db"
    raise KeyError("library_dir")


class Database:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.migrate()

    def connect(self):
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @contextlib.contextmanager
    def transaction(self, immediate=False):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def migrate(self):
        with self.transaction(immediate=True) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS documents (
                    name TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    source_path TEXT,
                    source_sha256 TEXT
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    dedupe_key TEXT,
                    worker_id TEXT,
                    lease_expires INTEGER,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    started_at INTEGER,
                    completed_at INTEGER,
                    error TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS jobs_active_dedupe
                    ON jobs(kind, dedupe_key)
                    WHERE dedupe_key IS NOT NULL AND status IN ('queued','running');
                CREATE INDEX IF NOT EXISTS jobs_claim_order
                    ON jobs(status, priority DESC, created_at);
                CREATE TABLE IF NOT EXISTS media_sources (
                    id TEXT PRIMARY KEY,
                    relative_path TEXT NOT NULL UNIQUE,
                    fingerprint TEXT NOT NULL,
                    probe TEXT NOT NULL,
                    timeline_origin_ms INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS renditions (
                    id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL REFERENCES media_sources(id) ON DELETE CASCADE,
                    profile TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    directory TEXT NOT NULL,
                    playlist TEXT,
                    progress REAL NOT NULL DEFAULT 0,
                    speed REAL NOT NULL DEFAULT 0,
                    bytes INTEGER NOT NULL DEFAULT 0,
                    timeline_origin_ms INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_accessed INTEGER NOT NULL,
                    error TEXT,
                    UNIQUE(source_id, profile, mode)
                );
                CREATE TABLE IF NOT EXISTS subtitle_tracks (
                    id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL REFERENCES media_sources(id) ON DELETE CASCADE,
                    relative_path TEXT NOT NULL,
                    language TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    cue_count INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    dialogue_count INTEGER NOT NULL DEFAULT 0,
                    excluded_count INTEGER NOT NULL DEFAULT 0,
                    classification TEXT NOT NULL DEFAULT '{}',
                    detected_language TEXT,
                    role TEXT,
                    UNIQUE(source_id, relative_path)
                );
                CREATE TABLE IF NOT EXISTS subtitle_sync (
                    id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL REFERENCES media_sources(id) ON DELETE CASCADE,
                    track_id TEXT NOT NULL REFERENCES subtitle_tracks(id) ON DELETE CASCADE,
                    audio_fingerprint TEXT NOT NULL,
                    engine_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    transform TEXT NOT NULL DEFAULT '{}',
                    confidence REAL NOT NULL DEFAULT 0,
                    anchors INTEGER NOT NULL DEFAULT 0,
                    coverage REAL NOT NULL DEFAULT 0,
                    median_residual_ms REAL,
                    error TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(source_id, track_id, audio_fingerprint, engine_version)
                );
                CREATE TABLE IF NOT EXISTS subtitle_adjustments (
                    profile_id TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    track_id TEXT NOT NULL DEFAULT '',
                    delta_ms INTEGER NOT NULL DEFAULT 0,
                    anchors TEXT NOT NULL DEFAULT '[]',
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(profile_id, source_id, track_id)
                );
                CREATE TABLE IF NOT EXISTS anki_capabilities (
                    profile_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    protocol_version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    schema_valid INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(profile_id, device_id)
                );
                CREATE TABLE IF NOT EXISTS audio_analyses (
                    id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL REFERENCES media_sources(id) ON DELETE CASCADE,
                    audio_fingerprint TEXT NOT NULL,
                    engine_version TEXT NOT NULL,
                    audio_index INTEGER,
                    audio_language TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0,
                    eta_seconds INTEGER,
                    cache_dir TEXT NOT NULL,
                    vad_path TEXT,
                    ja_path TEXT,
                    en_path TEXT,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(source_id,audio_fingerprint,engine_version)
                );
                CREATE TABLE IF NOT EXISTS subtitle_alignment_anchors (
                    sync_id TEXT NOT NULL REFERENCES subtitle_sync(id) ON DELETE CASCADE,
                    cue_id TEXT NOT NULL,
                    subtitle_ms REAL NOT NULL,
                    audio_ms REAL NOT NULL,
                    score REAL NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'engine',
                    residual_ms REAL,
                    PRIMARY KEY(sync_id,cue_id,audio_ms)
                );
                CREATE TABLE IF NOT EXISTS subtitle_cue_timings (
                    sync_id TEXT NOT NULL REFERENCES subtitle_sync(id) ON DELETE CASCADE,
                    cue_id TEXT NOT NULL,
                    start_ms INTEGER NOT NULL,
                    end_ms INTEGER NOT NULL,
                    score REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY(sync_id,cue_id)
                );
                """
            )
            # NOTE: one entry per table. A duplicate key here is silently
            # discarded by Python (last wins), which previously dropped three
            # subtitle_tracks columns from every fresh install.
            additions = {
                "subtitle_tracks": {
                    "dialogue_count": "INTEGER NOT NULL DEFAULT 0",
                    "excluded_count": "INTEGER NOT NULL DEFAULT 0",
                    "classification": "TEXT NOT NULL DEFAULT '{}'",
                    # Container metadata is unreliable, so store what the text
                    # itself says: which language it really is, and whether it
                    # is dialogue or just signs/songs. `role` is nullable on
                    # purpose -- no value means "not yet classified", which
                    # must fall through to content sniffing rather than
                    # silently claiming dialogue.
                    "detected_language": "TEXT",
                    "role": "TEXT",
                },
                "subtitle_sync": {
                    "stage": "TEXT NOT NULL DEFAULT 'queued'",
                    "progress": "REAL NOT NULL DEFAULT 0",
                    "eta_seconds": "INTEGER",
                    "p95_residual_ms": "REAL",
                    "mismatch_reason": "TEXT",
                    "analysis_id": "TEXT",
                    "revision": "INTEGER NOT NULL DEFAULT 0",
                    # Set when the viewer accepts an alignment the engine was
                    # not confident enough to apply on its own. Without this a
                    # usable-but-imperfect sync is computed and then ignored
                    # forever, with no way to opt into it.
                    "accepted_at": "INTEGER",
                },
                "subtitle_adjustments": {
                    "history": "TEXT NOT NULL DEFAULT '[]'",
                    "revision": "INTEGER NOT NULL DEFAULT 0",
                },
            }
            for table, columns in additions.items():
                existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                for name, declaration in columns.items():
                    if name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (SCHEMA_VERSION, int(time.time())),
            )

    def backup(self, destination):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        source = self.connect()
        target = sqlite3.connect(str(destination))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        return destination

    def restore(self, source):
        source = Path(source)
        if not source.is_file():
            raise FileNotFoundError(source)
        check = sqlite3.connect(str(source))
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise ValueError(f"Backup integrity check failed: {integrity}")
        finally:
            check.close()
        target = self.connect()
        backup = sqlite3.connect(str(source))
        try:
            backup.backup(target)
        finally:
            backup.close()
            target.close()
        return self.path

    def health(self):
        with self.connect() as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            jobs = {row["status"]: row["count"] for row in conn.execute(
                "SELECT status, COUNT(*) count FROM jobs GROUP BY status"
            ).fetchall()}
        return {"ok": integrity == "ok", "integrity": integrity, "schema_version": version, "jobs": jobs}


class DocumentRepository:
    def __init__(self, database):
        self.database = database

    def load(self, name, default=None):
        with self.database.connect() as conn:
            row = conn.execute("SELECT payload FROM documents WHERE name=?", (name,)).fetchone()
        if not row:
            return default
        return json.loads(row["payload"])

    def save(self, name, payload, source_path=None, source_sha256=None):
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """INSERT INTO documents(name,payload,updated_at,source_path,source_sha256)
                   VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
                   payload=excluded.payload,updated_at=excluded.updated_at,
                   source_path=COALESCE(excluded.source_path,documents.source_path),
                   source_sha256=COALESCE(excluded.source_sha256,documents.source_sha256)""",
                (name, encoded, int(time.time()), str(source_path) if source_path else None, source_sha256),
            )

    def import_json(self, name, source, default=None, dry_run=False, make_backup=True):
        source = Path(source)
        if self.load(name) is not None:
            return {"name": name, "status": "already_imported"}
        if not source.exists():
            if not dry_run:
                self.save(name, default if default is not None else {})
            return {"name": name, "status": "defaulted"}
        raw = source.read_bytes()
        payload = json.loads(raw.decode("utf-8"))
        digest = hashlib.sha256(raw).hexdigest()
        backup = source.with_name(f"{source.name}.pre-sqlite-{int(time.time())}.json")
        if not dry_run:
            if make_backup:
                shutil.copy2(source, backup)
            self.save(name, payload, source, digest)
        return {
            "name": name,
            "status": "validated" if dry_run else "imported",
            "source": str(source),
            "sha256": digest,
            "backup": str(backup) if make_backup and not dry_run else None,
        }

    def export_all(self, destination):
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        with self.database.connect() as conn:
            rows = conn.execute("SELECT name,payload FROM documents ORDER BY name").fetchall()
        exported = []
        for row in rows:
            target = destination / f"{row['name']}.json"
            target.write_text(json.dumps(json.loads(row["payload"]), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            exported.append(str(target))
        return exported


def repositories(cfg):
    path = database_path(cfg).resolve()
    db = _DATABASES.get(path)
    if db is None:
        db = Database(path)
        _DATABASES[path] = db
    return db, DocumentRepository(db)


def migrate_legacy_state(cfg, dry_run=False):
    db, documents = repositories(cfg)
    library = Path(cfg["library_dir"])
    results = [
        documents.import_json("web_state", library / ".animepi_web_state.json", {}, dry_run=dry_run),
        documents.import_json("acquisition_state", cfg["state_file"], {"seen": {}, "candidates": []}, dry_run=dry_run),
    ]
    return {"database": str(db.path), "dry_run": dry_run, "documents": results, "health": db.health()}
