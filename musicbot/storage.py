# -*- coding: utf-8 -*-

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List


class MusicStorage:
    """Small SQLite store for queues, history and per-guild settings."""

    def __init__(self, path: str = "data/musicbot.db"):
        db_path = Path(path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS queues (
                    guild_id INTEGER PRIMARY KEY,
                    tracks TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    webpage_url TEXT NOT NULL,
                    duration INTEGER,
                    requester_id INTEGER NOT NULL,
                    requester_name TEXT NOT NULL,
                    played_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_history_guild
                    ON history(guild_id, id DESC);
                CREATE TABLE IF NOT EXISTS settings (
                    guild_id INTEGER PRIMARY KEY,
                    loop_mode TEXT NOT NULL DEFAULT 'off'
                );
                """
            )

    def save_queue(self, guild_id: int, tracks: List[Dict[str, Any]]) -> None:
        payload = json.dumps(tracks, ensure_ascii=False)
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO queues(guild_id, tracks) VALUES(?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET tracks=excluded.tracks",
                (guild_id, payload),
            )

    def load_queue(self, guild_id: int) -> List[Dict[str, Any]]:
        with self._lock:
            row = self._db.execute("SELECT tracks FROM queues WHERE guild_id=?", (guild_id,)).fetchone()
        return json.loads(row["tracks"]) if row else []

    def add_history(self, guild_id: int, track: Dict[str, Any]) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO history(guild_id,title,webpage_url,duration,requester_id,requester_name) "
                "VALUES(?,?,?,?,?,?)",
                (guild_id, track["title"], track["webpage_url"], track.get("duration"),
                 track["requester_id"], track["requester_name"]),
            )
            self._db.execute(
                "DELETE FROM history WHERE guild_id=? AND id NOT IN "
                "(SELECT id FROM history WHERE guild_id=? ORDER BY id DESC LIMIT 100)",
                (guild_id, guild_id),
            )

    def history(self, guild_id: int, limit: int = 20) -> List[sqlite3.Row]:
        with self._lock:
            return self._db.execute(
                "SELECT * FROM history WHERE guild_id=? ORDER BY id DESC LIMIT ?",
                (guild_id, limit),
            ).fetchall()

    def get_loop_mode(self, guild_id: int) -> str:
        with self._lock:
            row = self._db.execute("SELECT loop_mode FROM settings WHERE guild_id=?", (guild_id,)).fetchone()
        return row["loop_mode"] if row else "off"

    def set_loop_mode(self, guild_id: int, mode: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO settings(guild_id,loop_mode) VALUES(?,?) "
                "ON CONFLICT(guild_id) DO UPDATE SET loop_mode=excluded.loop_mode",
                (guild_id, mode),
            )
