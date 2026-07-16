"""Offline Japanese tokenization and JMdict lookup for AnimePi."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tarfile
import threading
import urllib.request
from pathlib import Path

import jaconv


DATA_DIR = Path(os.environ.get("ANIMEPI_JP_DATA", "/home/pi/animepi/jpdata"))
DB_PATH = DATA_DIR / "dictionary.sqlite"
JMDICT_RELEASE_API = "https://api.github.com/repos/scriptin/jmdict-simplified/releases/latest"
KANJIUM_URL = (
    "https://raw.githubusercontent.com/mifunetoshiro/kanjium/"
    "master/data/source_files/raw/accents.txt"
)
CONTENT_POS = {"名詞", "代名詞", "動詞", "形容詞", "副詞", "形状詞", "連体詞", "感動詞"}

_tokenizer = None
_mode = None
_connections = threading.local()


def _is_kana(character: str) -> bool:
    return ("぀" <= character <= "ゟ") or ("゠" <= character <= "ヿ") or character == "ー"


def furigana(surface: str, reading_hira: str) -> list[list[str]]:
    """Split a surface into text/ruby pairs, keeping okurigana outside ruby."""
    if not reading_hira or all(_is_kana(character) for character in surface):
        return [[surface, ""]]

    surface_hira = jaconv.kata2hira(surface)
    surface_end, reading_end = len(surface), len(reading_hira)
    while (
        surface_end > 0
        and reading_end > 0
        and _is_kana(surface[surface_end - 1])
        and surface_hira[surface_end - 1] == reading_hira[reading_end - 1]
    ):
        surface_end -= 1
        reading_end -= 1

    surface_start = reading_start = 0
    while (
        surface_start < surface_end
        and reading_start < reading_end
        and _is_kana(surface[surface_start])
        and surface_hira[surface_start] == reading_hira[reading_start]
    ):
        surface_start += 1
        reading_start += 1

    parts: list[list[str]] = []
    if surface_start:
        parts.append([surface[:surface_start], ""])
    if surface_start < surface_end:
        parts.append([surface[surface_start:surface_end], reading_hira[reading_start:reading_end]])
    if surface_end < len(surface):
        parts.append([surface[surface_end:], ""])
    return parts or [[surface, ""]]


def tokenizer():
    global _tokenizer, _mode
    if _tokenizer is None:
        from sudachipy import dictionary, tokenizer as sudachi_tokenizer

        _tokenizer = dictionary.Dictionary(dict="core").create()
        _mode = sudachi_tokenizer.Tokenizer.SplitMode.C
    return _tokenizer, _mode


def tokenize(text: str) -> list[dict]:
    engine, mode = tokenizer()
    tokens = []
    for morpheme in engine.tokenize(text, mode):
        surface = morpheme.surface()
        part_of_speech = morpheme.part_of_speech()[0]
        reading = jaconv.kata2hira(morpheme.reading_form() or "")
        lemma = morpheme.dictionary_form() or surface
        content = part_of_speech in CONTENT_POS and bool(surface.strip())
        if part_of_speech in ("空白", "補助記号", "記号"):
            content = False
        pitch = pitch_for(lemma, reading) or pitch_for(surface, reading)
        tokens.append(
            {
                "surface": surface,
                "reading": reading,
                "lemma": lemma,
                "pos": part_of_speech,
                "content": content,
                "furigana": furigana(surface, reading),
                "pitch": pitch,
            }
        )
    return tokens


def _connection() -> sqlite3.Connection:
    connection = getattr(_connections, "dictionary", None)
    path = str(DB_PATH)
    if connection is None or getattr(_connections, "path", None) != path:
        if not DB_PATH.is_file():
            raise RuntimeError(f"dictionary DB missing at {DB_PATH}; run: animepi_jp.py setup")
        if connection is not None:
            connection.close()
        connection = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        connection.execute("PRAGMA query_only = ON")
        _connections.dictionary = connection
        _connections.path = path
    return connection


def close_connection() -> None:
    connection = getattr(_connections, "dictionary", None)
    if connection is not None:
        connection.close()
    _connections.dictionary = None
    _connections.path = None


def pitch_for(term: str, reading: str) -> list[int]:
    try:
        connection = _connection()
    except (RuntimeError, sqlite3.Error):
        return []
    row = connection.execute(
        "SELECT accents FROM pitch WHERE term=? AND reading=? LIMIT 1", (term, reading)
    ).fetchone()
    if row is None:
        row = connection.execute(
            "SELECT accents FROM pitch WHERE term=? LIMIT 1", (term,)
        ).fetchone()
    return [int(value) for value in row[0].split(",") if value] if row else []


def lookup(query: str, limit: int = 8) -> list[dict]:
    connection = _connection()
    entry_ids = [
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT entry_id FROM terms WHERE term=? LIMIT ?", (query, limit)
        ).fetchall()
    ]
    entries = []
    for entry_id in entry_ids:
        row = connection.execute("SELECT data FROM entries WHERE id=?", (entry_id,)).fetchone()
        if row is None:
            continue
        entry = json.loads(row[0])
        pitches = []
        for reading in entry.get("kana", []):
            term = entry.get("kanji", [reading])[0]
            accents = pitch_for(term, reading)
            if accents:
                pitches.append({"reading": reading, "accents": accents})
        entry["pitch"] = pitches
        entries.append(entry)
    entries.sort(
        key=lambda entry: 0
        if query in entry.get("kanji", []) or query in entry.get("kana", [])
        else 1
    )
    return entries


def health() -> dict:
    result = {"ok": False, "database": str(DB_PATH), "database_exists": DB_PATH.is_file()}
    try:
        import sudachipy

        connection = _connection()
        connection.execute("SELECT 1 FROM entries LIMIT 1").fetchone()
        result.update({"ok": True, "sudachipy": getattr(sudachipy, "__version__", "installed")})
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _download(url: str, destination: Path) -> None:
    if destination.is_file() and destination.stat().st_size:
        print(f"  have {destination.name}")
        return
    print(f"  downloading {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "animepi/1.0"})
    with urllib.request.urlopen(request, timeout=120) as response, destination.open("wb") as output:
        output.write(response.read())


def _resolve_jmdict_url() -> str:
    request = urllib.request.Request(JMDICT_RELEASE_API, headers={"User-Agent": "animepi/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        release = json.load(response)
    for asset in release.get("assets", []):
        url = asset.get("browser_download_url", "")
        if "jmdict-eng-" in url and "common" not in url and url.endswith(".tgz"):
            return url
    raise RuntimeError("could not find a jmdict-eng .tgz asset")


def _build_jmdict(database: sqlite3.Connection, archive: Path) -> None:
    with tarfile.open(archive, "r:gz") as tar:
        member = next(item for item in tar.getmembers() if item.name.endswith(".json"))
        data = json.load(tar.extractfile(member))
    entry_id = 0
    for word in data.get("words", []):
        kanji = [item["text"] for item in word.get("kanji", []) if item.get("text")]
        kana = [item["text"] for item in word.get("kana", []) if item.get("text")]
        senses = []
        for sense in word.get("sense", []):
            glosses = [item["text"] for item in sense.get("gloss", []) if item.get("text")]
            if glosses:
                senses.append({"pos": sense.get("partOfSpeech", []), "gloss": glosses})
        if not senses:
            continue
        record = {"id": word.get("id"), "kanji": kanji, "kana": kana, "senses": senses}
        database.execute(
            "INSERT INTO entries(id, data) VALUES(?, ?)",
            (entry_id, json.dumps(record, ensure_ascii=False)),
        )
        database.executemany(
            "INSERT INTO terms(term, entry_id) VALUES(?, ?)",
            ((term, entry_id) for term in set(kanji + kana)),
        )
        entry_id += 1


def _build_pitch(database: sqlite3.Connection, source: Path) -> None:
    for line in source.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        accents = ",".join(re.findall(r"\d+", parts[2]))
        if accents:
            database.execute(
                "INSERT INTO pitch(term, reading, accents) VALUES(?, ?, ?)",
                (parts[0], jaconv.kata2hira(parts[1]), accents),
            )


def setup() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    archive = DATA_DIR / "jmdict-eng.json.tgz"
    pitch_source = DATA_DIR / "accents.txt"
    _download(_resolve_jmdict_url(), archive)
    _download(KANJIUM_URL, pitch_source)
    temporary = DB_PATH.with_suffix(".build")
    temporary.unlink(missing_ok=True)
    database = sqlite3.connect(temporary)
    database.executescript(
        """
        CREATE TABLE entries(id INTEGER PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE terms(term TEXT NOT NULL, entry_id INTEGER NOT NULL);
        CREATE TABLE pitch(term TEXT NOT NULL, reading TEXT NOT NULL, accents TEXT NOT NULL);
        """
    )
    _build_jmdict(database, archive)
    _build_pitch(database, pitch_source)
    database.execute("CREATE INDEX idx_terms ON terms(term)")
    database.execute("CREATE INDEX idx_pitch_term ON pitch(term)")
    database.commit()
    database.close()
    close_connection()
    temporary.replace(DB_PATH)
    print(f"built {DB_PATH} ({DB_PATH.stat().st_size // 1024 // 1024} MB)")
