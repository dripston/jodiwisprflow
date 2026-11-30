"""SQLite store (stdlib only). Entries are append-only and hash-chained per mother."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS ashas (id TEXT PRIMARY KEY, name TEXT, phone TEXT UNIQUE, village TEXT);
CREATE TABLE IF NOT EXISTS mothers (
  id TEXT PRIMARY KEY, name TEXT, phone TEXT UNIQUE, language TEXT, delivery_date TEXT, delivery_type TEXT,
  complications TEXT, family TEXT, asha_id TEXT, baby_name TEXT, birth_weight_grams INTEGER,
  gestation_weeks INTEGER, lat REAL, lng REAL, status TEXT, baby_status TEXT, consent_at TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS entries (
  id TEXT PRIMARY KEY, seq INTEGER, mother_id TEXT, subject TEXT, kind TEXT, code TEXT, value TEXT,
  numeric_value REAL, quote TEXT, source TEXT, source_phone TEXT, interaction_id TEXT, created_at TEXT,
  prev_hash TEXT, hash TEXT);
CREATE TABLE IF NOT EXISTS assessments (
  id TEXT PRIMARY KEY, mother_id TEXT, interaction_id TEXT, mother_level TEXT, baby_level TEXT,
  rule_ids TEXT, reasons TEXT, engine TEXT, rules_version TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS tickets (
  id TEXT PRIMARY KEY, mother_id TEXT, level TEXT, subjects TEXT, rule_ids TEXT, reason_text TEXT, state TEXT,
  dismissed_by_family INTEGER, history TEXT, assigned_to TEXT, next_escalation_at TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS calls (
  id TEXT PRIMARY KEY, mother_id TEXT, phone TEXT, direction TEXT, purpose TEXT, interaction_id TEXT,
  status TEXT, transcript TEXT, note TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, mother_id TEXT, payload TEXT, created_at TEXT);
CREATE INDEX IF NOT EXISTS ix_entries_mother ON entries(mother_id, seq);
"""

JSON_FIELDS = {"complications", "family", "rule_ids", "reasons", "subjects", "history", "assigned_to", "payload"}


def now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def iso(t: datetime | None = None) -> str:
    return (t or now()).isoformat().replace("+00:00", "Z")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def canonical(obj: dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def entry_hash(prev_hash: str, entry: dict[str, Any]) -> str:
    body = {k: v for k, v in entry.items() if k not in ("hash", "prev_hash", "seq")}
    return hashlib.sha256((prev_hash + canonical(body)).encode("utf-8")).hexdigest()


class Store:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.db.executescript(SCHEMA)

    # ---------------------------------------------------------------- generic
    def _row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        for k in JSON_FIELDS & d.keys():
            d[k] = json.loads(d[k]) if d[k] else ([] if k != "payload" else {})
        return d

    def all(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        with self.lock:
            return [self._row(r) for r in self.db.execute(sql, args).fetchall()]  # type: ignore[misc]

    def one(self, sql: str, *args: Any) -> dict[str, Any] | None:
        with self.lock:
            return self._row(self.db.execute(sql, args).fetchone())

    def insert(self, table: str, data: dict[str, Any]) -> dict[str, Any]:
        row = {k: (json.dumps(v, ensure_ascii=False) if k in JSON_FIELDS else v) for k, v in data.items()}
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        with self.lock:
            self.db.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(row.values()))
            self.db.commit()
        return data

    def update(self, table: str, id_: str, **changes: Any) -> None:
        row = {k: (json.dumps(v, ensure_ascii=False) if k in JSON_FIELDS else v) for k, v in changes.items()}
        sets = ", ".join(f"{k} = ?" for k in row)
        with self.lock:
            self.db.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*row.values(), id_))
            self.db.commit()

    def wipe(self) -> None:
        with self.lock:
            for t in ("ashas", "mothers", "entries", "assessments", "tickets", "calls", "pending"):
                self.db.execute(f"DELETE FROM {t}")
            self.db.commit()

    # ---------------------------------------------------------------- mothers
    def mother(self, mother_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM mothers WHERE id = ?", mother_id)

    def mother_by_phone(self, phone: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM mothers WHERE phone = ?", normalise_phone(phone))

    def mothers(self) -> list[dict[str, Any]]:
        return self.all("SELECT * FROM mothers ORDER BY created_at DESC")

    def asha(self, asha_id: str | None) -> dict[str, Any] | None:
        return self.one("SELECT * FROM ashas WHERE id = ?", asha_id) if asha_id else None

    def asha_by_phone(self, phone: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM ashas WHERE phone = ?", normalise_phone(phone))

    def mother_by_family_phone(self, phone: str) -> dict[str, Any] | None:
        p = normalise_phone(phone)
        for m in self.mothers():
            if any(normalise_phone(f.get("phone", "")) == p for f in m["family"]):
                return m
        return None

    # ---------------------------------------------------------------- record (hash chain)
    def add_entry(self, mother_id: str, *, subject: str, kind: str, value: str, source: str, code: str | None = None,
                  numeric_value: float | None = None, quote: str = "", source_phone: str = "",
                  interaction_id: str = "", at: datetime | None = None) -> dict[str, Any]:  # fmt: skip
        with self.lock:
            last = self.one("SELECT seq, hash FROM entries WHERE mother_id = ? ORDER BY seq DESC LIMIT 1", mother_id)
            entry = {
                "id": new_id("e"), "mother_id": mother_id, "subject": subject, "kind": kind, "code": code,
                "value": value, "numeric_value": numeric_value, "quote": quote, "source": source,
                "source_phone": source_phone, "interaction_id": interaction_id, "created_at": iso(at),
            }  # fmt: skip
            prev = last["hash"] if last else "GENESIS"
            entry["seq"] = (last["seq"] + 1) if last else 1
            entry["prev_hash"] = prev
            entry["hash"] = entry_hash(prev, entry)
            return self.insert("entries", entry)

    def entries(self, mother_id: str) -> list[dict[str, Any]]:
        return self.all("SELECT * FROM entries WHERE mother_id = ? ORDER BY seq", mother_id)

    def verify_chain(self, mother_id: str) -> dict[str, Any]:
        prev = "GENESIS"
        rows = self.entries(mother_id)
        for e in rows:
            if e["prev_hash"] != prev or entry_hash(prev, e) != e["hash"]:
                return {"valid": False, "broken_at": e["id"], "entries": len(rows)}
            prev = e["hash"]
        return {"valid": True, "broken_at": None, "entries": len(rows), "head": prev}

    # ---------------------------------------------------------------- tickets / assessments
    def open_ticket(self, mother_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM tickets WHERE mother_id = ? AND state != 'closed' ORDER BY created_at DESC LIMIT 1", mother_id)

    def last_assessment(self, mother_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM assessments WHERE mother_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1", mother_id)


def normalise_phone(phone: str | None) -> str:
    """Indian mobile numbers in any form -> +91XXXXXXXXXX. Telephony often sends a trunk 0 (09876543210)."""
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    digits = digits.lstrip("0") if len(digits) > 10 else digits
    if len(digits) == 10:
        digits = "91" + digits
    return f"+{digits}" if digits else ""


def day_since(delivery_date: str | None, today: date | None = None) -> int:
    if not delivery_date:
        return 0
    try:
        d = date.fromisoformat(delivery_date[:10])
    except ValueError:
        return 0
    return max(0, ((today or now().date()) - d).days)


_store: Store | None = None


def get_store() -> Store:
    global _store
    if _store is None:
        from app.config import get_settings

        _store = Store(get_settings().database_path)
    return _store


def set_store(store: Store) -> None:
    global _store
    _store = store
