from contextlib import closing
from datetime import datetime, timezone
import hashlib
import os
import sqlite3

DEFAULT_DB_PATH = os.path.join(os.path.expanduser("~"), ".jreader", "history.db")
MAX_SAVE_BYTES = 5 * 1024 * 1024
MAX_SAVED_ITEMS = 200


class SqliteStore:
    def __init__(self, db_path=DEFAULT_DB_PATH, max_save_bytes=MAX_SAVE_BYTES, max_items=MAX_SAVED_ITEMS):
        self.db_path = db_path
        self.max_save_bytes = max_save_bytes
        self.max_items = max_items
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, mode=0o700, exist_ok=True)
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pasted_json (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        label TEXT NOT NULL,
                        content TEXT NOT NULL,
                        content_hash TEXT,
                        is_jsonl INTEGER NOT NULL DEFAULT 0,
                        size_bytes INTEGER NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                cols = {row["name"] for row in conn.execute("PRAGMA table_info(pasted_json)").fetchall()}
                if "content_hash" not in cols:
                    conn.execute("ALTER TABLE pasted_json ADD COLUMN content_hash TEXT")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pasted_json_hash ON pasted_json(content_hash)"
                )

    def next_label(self, prefix="pasted", ext=".json"):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM pasted_json").fetchone()
            return f"{prefix}_{row['next_id']}{ext}"

    def save(self, label, content, is_jsonl=False):
        raw_bytes = content.encode("utf-8")
        size_bytes = len(raw_bytes)
        if size_bytes > self.max_save_bytes:
            limit_mb = self.max_save_bytes / (1024 * 1024)
            raise ValueError(f"Pasted payload exceeds the {limit_mb:.0f} MB SQLite history limit.")

        content_hash = hashlib.sha256(raw_bytes).hexdigest()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        with closing(self._connect()) as conn:
            with conn:
                # Only an entry with the same label and content counts as a duplicate, so
                # saving identical content under a new label never renames an existing entry.
                # The old row is replaced rather than updated: listing and pruning go by id,
                # so the re-save has to get a new id to become the newest entry.
                conn.execute(
                    "DELETE FROM pasted_json WHERE content_hash = ? AND is_jsonl = ? AND label = ?",
                    (content_hash, int(is_jsonl), label),
                )

                cur = conn.execute(
                    """
                    INSERT INTO pasted_json (label, content, content_hash, is_jsonl, size_bytes, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (label, content, content_hash, int(is_jsonl), size_bytes, now),
                )
                conn.execute(
                    """
                    DELETE FROM pasted_json
                    WHERE id NOT IN (
                        SELECT id FROM pasted_json ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (self.max_items,),
                )
                return cur.lastrowid

    def list_items(self, limit=None):
        row_limit = self.max_items if limit is None else limit
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, label, is_jsonl, size_bytes, created_at
                FROM pasted_json
                ORDER BY id DESC
                LIMIT ?
                """,
                (row_limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get(self, item_id):
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT id, label, content, is_jsonl, size_bytes, created_at FROM pasted_json WHERE id = ?",
                (item_id,),
            ).fetchone()
            return dict(row) if row else None

    def delete(self, item_id):
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("DELETE FROM pasted_json WHERE id = ?", (item_id,))

    def purge(self):
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("DELETE FROM pasted_json")
                conn.execute("DELETE FROM sqlite_sequence WHERE name = 'pasted_json'")
            conn.execute("VACUUM")