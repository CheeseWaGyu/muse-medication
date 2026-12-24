"""SQLite store for medicines and intake records (long-term, in /data)."""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))

SCHEMA = """
CREATE TABLE IF NOT EXISTS medicines (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  generic_name TEXT DEFAULT '',
  dosage TEXT DEFAULT '',
  unit TEXT DEFAULT '',
  code_type TEXT DEFAULT '',
  code TEXT DEFAULT '',
  usage TEXT DEFAULT '',
  quantity TEXT DEFAULT '',
  quantity_unit TEXT DEFAULT '',
  dosage_form TEXT DEFAULT '',
  dispensing_date TEXT DEFAULT '',
  pharmacy TEXT DEFAULT '',
  amount_per_intake REAL,
  remaining REAL,
  min_interval_minutes INTEGER,
  daily_max INTEGER,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intakes (
  id TEXT PRIMARY KEY,
  medicine_id TEXT NOT NULL REFERENCES medicines(id),
  taken_at TEXT NOT NULL,          -- ISO8601 with offset
  amount REAL,
  note TEXT DEFAULT '',
  source TEXT NOT NULL DEFAULT 'ingress',  -- ingress | muse | manual
  idempotency_key TEXT UNIQUE,
  created_at TEXT NOT NULL,
  deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_intakes_med_time ON intakes(medicine_id, taken_at);
CREATE TABLE IF NOT EXISTS imports (
  id TEXT PRIMARY KEY,
  imported_at TEXT NOT NULL,
  version TEXT DEFAULT '',
  summary_json TEXT NOT NULL       -- patient record already redacted by parser
);
CREATE TABLE IF NOT EXISTS patient_notes (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,              -- allergy | adverse | history | other | note
  text TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'ingress',
  recorded_at TEXT NOT NULL,
  UNIQUE(kind, text)
);
CREATE TABLE IF NOT EXISTS fhir_imports (
  resource_key TEXT PRIMARY KEY,
  medicine_id TEXT NOT NULL
);
"""

# Columns added after v0.1; applied as additive migrations so existing
# /data databases keep working.
MEDICINE_EXTRA_COLUMNS = {
    "rp": "TEXT DEFAULT ''",
    "usage_code_type": "TEXT DEFAULT ''",
    "usage_code": "TEXT DEFAULT ''",          # JAMI standard usage code
    "generic_code_type": "TEXT DEFAULT ''",
    "generic_code": "TEXT DEFAULT ''",
    "remarks": "TEXT DEFAULT ''",  # 備考 (JAHIS 501 / FHIR note)
    "manufacturer_code": "TEXT DEFAULT ''",  # e.g. TJ-16 (local extension)
}


def now_iso() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def parse_when(value: str | None) -> datetime:
    if not value:
        return datetime.now(JST)
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.replace(tzinfo=JST) if dt.tzinfo is None else dt


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)
            cols = {r["name"] for r in self._db.execute("PRAGMA table_info(medicines)")}
            for name, decl in MEDICINE_EXTRA_COLUMNS.items():
                if name not in cols:
                    self._db.execute(f"ALTER TABLE medicines ADD COLUMN {name} {decl}")
            self._db.commit()

    # ---- medicines -----------------------------------------------------
    def upsert_medicine(self, med: dict, *, mode: str = "add",
                        idempotency_key: str | None = None) -> dict:
        """Register a medicine from a QR import.

        mode: add = same active medicine (code or name) gets remaining topped
        up by the new dispensing; replace = remaining reset to new estimate;
        new = always a separate row. An idempotency_key prevents a repeated
        FHIR dispense from topping up the same dispensing more than once.
        """
        with self._lock:
            if idempotency_key:
                imported = self._db.execute(
                    "SELECT medicine_id FROM fhir_imports WHERE resource_key=?",
                    (idempotency_key,)).fetchone()
                if imported:
                    return self.get_medicine(imported["medicine_id"])
            row = None
            if mode != "new":
                if med.get("code"):
                    row = self._db.execute(
                        "SELECT * FROM medicines WHERE active=1 AND code_type=? AND code=?",
                        (med.get("code_type", ""), med["code"])).fetchone()
                if row is None:
                    row = self._db.execute(
                        "SELECT * FROM medicines WHERE active=1 AND name=?",
                        (med["name"],)).fetchone()
            ts = now_iso()
            if row is not None:
                remaining = med.get("remaining")
                if mode == "add" and remaining is not None and row["remaining"] is not None:
                    remaining = row["remaining"] + remaining
                self._db.execute(
                    """UPDATE medicines SET generic_name=?, dosage=?, unit=?, usage=?,
                       quantity=?, quantity_unit=?, dosage_form=?, dispensing_date=?,
                       pharmacy=?, amount_per_intake=COALESCE(?, amount_per_intake),
                       remaining=?, rp=?, usage_code_type=?, usage_code=?,
                       generic_code_type=?, generic_code=?, remarks=CASE WHEN ?<>'' THEN ? ELSE remarks END, updated_at=? WHERE id=?""",
                    (med.get("generic_name", ""), med.get("dosage", ""), med.get("unit", ""),
                     med.get("usage", ""), med.get("quantity", ""), med.get("quantity_unit", ""),
                     med.get("dosage_form", ""), med.get("dispensing_date", ""),
                     med.get("pharmacy", ""), med.get("amount_per_intake"),
                     remaining, med.get("rp", ""), med.get("usage_code_type", ""),
                     med.get("usage_code", ""), med.get("generic_code_type", ""),
                     med.get("generic_code", ""), med.get("remarks", ""),
                     med.get("remarks", ""), ts, row["id"]))
                if idempotency_key:
                    self._db.execute(
                        "INSERT INTO fhir_imports VALUES (?,?)",
                        (idempotency_key, row["id"]))
                self._db.commit()
                return self.get_medicine(row["id"])
            mid = "med_" + uuid.uuid4().hex[:12]
            self._db.execute(
                """INSERT INTO medicines (id,name,generic_name,dosage,unit,code_type,code,
                   usage,quantity,quantity_unit,dosage_form,dispensing_date,pharmacy,
                   amount_per_intake,remaining,min_interval_minutes,daily_max,
                   created_at,updated_at,rp,usage_code_type,usage_code,
                   generic_code_type,generic_code,remarks)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (mid, med["name"], med.get("generic_name", ""), med.get("dosage", ""),
                 med.get("unit", ""), med.get("code_type", ""), med.get("code", ""),
                 med.get("usage", ""), med.get("quantity", ""), med.get("quantity_unit", ""),
                 med.get("dosage_form", ""), med.get("dispensing_date", ""),
                 med.get("pharmacy", ""), med.get("amount_per_intake"), med.get("remaining"),
                 med.get("min_interval_minutes"), med.get("daily_max"), ts, ts,
                 med.get("rp", ""), med.get("usage_code_type", ""),
                 med.get("usage_code", ""), med.get("generic_code_type", ""),
                 med.get("generic_code", ""), med.get("remarks", "")))
            if idempotency_key:
                self._db.execute(
                    "INSERT INTO fhir_imports VALUES (?,?)",
                    (idempotency_key, mid))
            self._db.commit()
            return self.get_medicine(mid)

    def get_medicine(self, mid: str) -> dict | None:
        row = self._db.execute("SELECT * FROM medicines WHERE id=?", (mid,)).fetchone()
        return dict(row) if row else None

    def list_medicines(self, *, active_only: bool = True) -> list[dict]:
        q = "SELECT * FROM medicines" + (" WHERE active=1" if active_only else "")
        return [dict(r) for r in self._db.execute(q + " ORDER BY created_at")]

    def update_medicine(self, mid: str, fields: dict) -> dict | None:
        allowed = {"remaining", "amount_per_intake", "min_interval_minutes",
                   "daily_max", "active", "name", "usage", "remarks", "manufacturer_code"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets or self.get_medicine(mid) is None:
            return self.get_medicine(mid)
        cols = ", ".join(f"{k}=?" for k in sets)
        with self._lock:
            self._db.execute(f"UPDATE medicines SET {cols}, updated_at=? WHERE id=?",
                             (*sets.values(), now_iso(), mid))
            self._db.commit()
        return self.get_medicine(mid)

    def record_import(self, version: str, summary: dict) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO imports VALUES (?,?,?,?)",
                ("imp_" + uuid.uuid4().hex[:12], now_iso(), version,
                 json.dumps(summary, ensure_ascii=False)))
            self._db.commit()

    # ---- patient notes (allergy / adverse / history, JAHIS record 2) ---
    def add_patient_note(self, kind: str, text: str, *,
                         source: str = "ingress") -> bool:
        if kind not in ("allergy", "adverse", "history", "other", "note"):
            kind = "other"
        text = (text or "").strip()
        if not text:
            return False
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO patient_notes VALUES (?,?,?,?,?)",
                ("note_" + uuid.uuid4().hex[:12], kind, text, source, now_iso()))
            self._db.commit()
            return cur.rowcount > 0

    def list_patient_notes(self) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM patient_notes ORDER BY recorded_at")]

    # ---- intakes -------------------------------------------------------
    def add_intake(self, medicine_id: str, *, taken_at: str | None = None,
                   amount: float | None = None, note: str = "",
                   source: str = "ingress",
                   idempotency_key: str | None = None) -> tuple[dict, bool]:
        """Returns (intake, created). Same idempotency_key never double-counts,
        so a double-tap in Ingress or a retried Muse report is safe."""
        med = self.get_medicine(medicine_id)
        if med is None:
            raise KeyError(medicine_id)
        when = parse_when(taken_at)
        if amount is None:
            amount = med.get("amount_per_intake")
        if amount is not None:
            if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                raise ValueError(
                    "amount must be a finite non-negative number or null")
            try:
                valid_amount = math.isfinite(amount) and amount >= 0
            except OverflowError:
                valid_amount = False
            if not valid_amount:
                raise ValueError(
                    "amount must be a finite non-negative number or null")
        with self._lock:
            if idempotency_key:
                row = self._db.execute(
                    "SELECT * FROM intakes WHERE idempotency_key=? AND deleted_at IS NULL",
                    (idempotency_key,)).fetchone()
                if row:
                    return dict(row), False
            iid = "in_" + uuid.uuid4().hex[:12]
            self._db.execute(
                "INSERT INTO intakes VALUES (?,?,?,?,?,?,?,?,NULL)",
                (iid, medicine_id, when.isoformat(timespec="seconds"), amount,
                 note, source, idempotency_key, now_iso()))
            if amount is not None and med.get("remaining") is not None:
                self._db.execute(
                    "UPDATE medicines SET remaining=remaining-?, updated_at=? WHERE id=?",
                    (amount, now_iso(), medicine_id))
            self._db.commit()
            row = self._db.execute("SELECT * FROM intakes WHERE id=?", (iid,)).fetchone()
            return dict(row), True

    def update_intake(self, intake_id: str, fields: dict) -> dict | None:
        """Edit a recorded intake (e.g. tapped late, fix the time).

        taken_at / amount / note may change; an amount change adjusts the
        remaining estimate by the difference.
        """
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM intakes WHERE id=? AND deleted_at IS NULL",
                (intake_id,)).fetchone()
            if not row:
                return None
            taken_at = row["taken_at"]
            if fields.get("taken_at"):
                taken_at = parse_when(fields["taken_at"]).astimezone(JST) \
                    .isoformat(timespec="seconds")
            amount = row["amount"]
            if "amount" in fields:
                amount = fields["amount"]
                if amount is not None:
                    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                        raise ValueError(
                            "amount must be a finite non-negative number or null")
                    try:
                        valid_amount = math.isfinite(amount) and amount >= 0
                    except OverflowError:
                        valid_amount = False
                    if not valid_amount:
                        raise ValueError(
                            "amount must be a finite non-negative number or null")
            note = fields.get("note", row["note"])
            old = row["amount"] or 0
            new = amount or 0
            with self._db:
                self._db.execute(
                    "UPDATE intakes SET taken_at=?, amount=?, note=? WHERE id=?",
                    (taken_at, amount, note, intake_id))
                if new != old:
                    self._db.execute(
                        """UPDATE medicines SET remaining=remaining-?, updated_at=?
                           WHERE id=? AND remaining IS NOT NULL""",
                        (new - old, now_iso(), row["medicine_id"]))
            row = self._db.execute(
                "SELECT * FROM intakes WHERE id=?", (intake_id,)).fetchone()
            return dict(row)

    def delete_intake(self, intake_id: str) -> bool:
        """Soft-delete (mistap undo) and give the amount back to remaining."""
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM intakes WHERE id=? AND deleted_at IS NULL",
                (intake_id,)).fetchone()
            if not row:
                return False
            self._db.execute("UPDATE intakes SET deleted_at=? WHERE id=?",
                             (now_iso(), intake_id))
            if row["amount"] is not None:
                self._db.execute(
                    """UPDATE medicines SET remaining=remaining+?, updated_at=?
                       WHERE id=? AND remaining IS NOT NULL""",
                    (row["amount"], now_iso(), row["medicine_id"]))
            self._db.commit()
            return True

    def list_intakes(self, *, medicine_id: str | None = None,
                     limit: int = 200) -> list[dict]:
        q = ("SELECT i.*, m.name AS medicine_name FROM intakes i "
             "JOIN medicines m ON m.id=i.medicine_id WHERE i.deleted_at IS NULL")
        args: list = []
        if medicine_id:
            q += " AND i.medicine_id=?"
            args.append(medicine_id)
        q += " ORDER BY i.taken_at DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._db.execute(q, args)]

    def status(self) -> list[dict]:
        import tsumura as _tsumura
        """Per-medicine: last intake, elapsed, today / 7d / 30d counts."""
        now = datetime.now(JST)
        today = now.date()
        out = []
        for med in self.list_medicines():
            rows = self._db.execute(
                """SELECT taken_at FROM intakes
                   WHERE medicine_id=? AND deleted_at IS NULL ORDER BY taken_at DESC""",
                (med["id"],)).fetchall()
            times = [parse_when(r["taken_at"]) for r in rows]
            last = times[0] if times else None
            out.append({
                **med,
                "last_taken_at": last.isoformat(timespec="seconds") if last else None,
                "minutes_since_last": int((now - last).total_seconds() // 60) if last else None,
                "count_today": sum(1 for t in times if t.astimezone(JST).date() == today),
                "count_7d": sum(1 for t in times if now - t <= timedelta(days=7)),
                "count_30d": sum(1 for t in times if now - t <= timedelta(days=30)),
                "count_total": len(times),
                "classification": _tsumura.classify(
                    med.get("name", ""), med.get("manufacturer_code", "")),
            })
        return out
