"""Archive, remove and restore the index entries of Antigravity conversations.

``python -m ai_cli.agy_records ARCHIVE`` puts back what ``remove`` took out.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .atomic_file import replace_file

TABLES = ("conversation_summaries", "conversations_fts", "conversation_parents")
SUMMARY_DB = "conversation_summaries.db"
CACHE = Path("cache", "last_conversations.json")
METADATA = Path("cache", "conversation_metadata.json")


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} is malformed")
    return data


def _dump(path: Path, data: dict) -> None:
    staged = path.with_name(f".{path.name}.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(json.dumps(data), encoding="utf-8")
    replace_file(str(staged), path)


def _tables(conn: sqlite3.Connection) -> list[str]:
    known = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    return [table for table in TABLES if table in known]


def _encode(value: object) -> object:
    return {"base64": base64.b64encode(value).decode("ascii")} if isinstance(value, bytes) else value


def _decode(value: object) -> object:
    return base64.b64decode(value["base64"]) if isinstance(value, dict) else value


def export(store: Path, ids: list[str]) -> dict:
    """Every index entry that names one of ``ids``."""
    rows: list[dict] = []
    db = store / SUMMARY_DB
    if db.is_file():
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=2.0)) as conn:
            for table in _tables(conn):
                for cid in ids:
                    cursor = conn.execute(f"SELECT * FROM {table} WHERE conversation_id = ?", (cid,))
                    columns = [column[0] for column in cursor.description]
                    rows.extend(
                        {"table": table, "row": {c: _encode(v) for c, v in zip(columns, found, strict=True)}}
                        for found in cursor.fetchall()
                    )
    cache = {key: value for key, value in _load(store / CACHE).items() if str(value).lower() in ids}
    known = _load(store / METADATA).get("conversations")
    metadata = {key: value for key, value in known.items() if key.lower() in ids} if isinstance(known, dict) else {}
    return {"store": str(store), "ids": ids, "rows": rows, "cache": cache, "metadata": metadata}


def remove(saved: dict) -> None:
    store = Path(saved["store"])
    db = store / SUMMARY_DB
    if db.is_file():
        with closing(sqlite3.connect(db, timeout=5.0)) as conn, conn:
            for table in _tables(conn):
                conn.executemany(f"DELETE FROM {table} WHERE conversation_id = ?", [(cid,) for cid in saved["ids"]])
    if saved["cache"]:
        cache = _load(store / CACHE)
        _dump(store / CACHE, {key: value for key, value in cache.items() if key not in saved["cache"]})
    if saved["metadata"]:
        document = _load(store / METADATA)
        document["conversations"] = {
            key: value for key, value in document["conversations"].items() if key not in saved["metadata"]
        }
        _dump(store / METADATA, document)


def restore(saved: dict) -> None:
    store = Path(saved["store"])
    if saved["rows"]:
        with closing(sqlite3.connect(store / SUMMARY_DB, timeout=5.0)) as conn, conn:
            for table in _tables(conn):
                conn.executemany(f"DELETE FROM {table} WHERE conversation_id = ?", [(cid,) for cid in saved["ids"]])
            for entry in saved["rows"]:
                if entry["table"] not in TABLES:
                    raise ValueError(f"unknown table {entry['table']!r}")
                columns = ", ".join('"' + column.replace('"', '""') + '"' for column in entry["row"])
                marks = ", ".join("?" for _ in entry["row"])
                conn.execute(
                    f"INSERT INTO {entry['table']} ({columns}) VALUES ({marks})",
                    [_decode(value) for value in entry["row"].values()],
                )
    if saved["cache"]:
        _dump(store / CACHE, {**_load(store / CACHE), **saved["cache"]})
    if saved["metadata"]:
        document = _load(store / METADATA)
        document["conversations"] = {**document.get("conversations", {}), **saved["metadata"]}
        _dump(store / METADATA, document)


if __name__ == "__main__":
    restore(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
