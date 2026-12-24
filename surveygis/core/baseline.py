"""What the server held when this copy was last in step. A small SQLite file beside the data."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional


class Baseline:
    VERSION = "1"

    def __init__(self, path: str):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS base (id TEXT PRIMARY KEY, v TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS pending (row TEXT PRIMARY KEY, v TEXT NOT NULL)")

    def close(self) -> None:
        self.db.close()

    def meta(self) -> Dict[str, Any]:
        return {k: json.loads(v) for k, v in self.db.execute("SELECT k, v FROM meta")}

    def set_meta(self, **values: Any) -> None:
        self.db.executemany("INSERT INTO meta VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", [(k, json.dumps(v)) for k, v in values.items()])

    def all(self) -> Dict[str, Dict[str, Any]]:
        return {i: json.loads(v) for i, v in self.db.execute("SELECT id, v FROM base")}

    @staticmethod
    def entry(f: Dict[str, Any]) -> Dict[str, Any]:
        return {"version": f["version"], "geometry": f.get("geometry"), "properties": f.get("properties") or {}, "review_status": f.get("review_status")}

    def put(self, features: List[Dict[str, Any]]) -> None:
        self.db.execute("BEGIN")
        self.db.executemany("INSERT INTO base VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET v = excluded.v", [(str(f["id"]), json.dumps(self.entry(f))) for f in features])
        self.db.execute("COMMIT")

    def remove(self, fid: str) -> None:
        self.db.execute("DELETE FROM base WHERE id = ?", (fid,))

    def set_pending(self, row: str, value: Dict[str, Any]) -> None:
        self.db.execute("INSERT INTO pending VALUES (?, ?) ON CONFLICT(row) DO UPDATE SET v = excluded.v", (row, json.dumps(value)))

    def get_pending(self, row: str) -> Optional[Dict[str, Any]]:
        found = self.db.execute("SELECT v FROM pending WHERE row = ?", (row,)).fetchone()
        return json.loads(found[0]) if found else None

    def clear_pending(self, row: str) -> None:
        self.db.execute("DELETE FROM pending WHERE row = ?", (row,))

    def pending(self) -> List[Dict[str, Any]]:
        return [{"row": r, **json.loads(v)} for r, v in self.db.execute("SELECT row, v FROM pending")]

    def has(self, fid: Optional[str]) -> bool:
        return bool(fid) and self.db.execute("SELECT 1 FROM base WHERE id = ?", (fid,)).fetchone() is not None
