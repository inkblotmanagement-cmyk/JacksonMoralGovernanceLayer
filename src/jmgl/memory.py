"""Opt-in Grace Force memory: a local record of a person's past JMGL decisions.

HONEST DESCRIPTION. This is a small SQLite file (stdlib only) that the deployer owns. For each
evaluated request it stores the time, the decision, the rule id and the Grace Force score, plus
goals the person stated. On later requests it reads that record back and attaches a short summary
and a focus note. It is NOT memory inside the AI model, and it is pilot-stage.

SAFETY RULES (enforced by construction and covered by tests):
  * Memory is read only AFTER the verdict is final. It can add ``verdict.memory`` and a note to the
    reason of an ALLOW or MODIFY verdict. It can never change decision, rule_id, grace_force,
    resources or suggested_modification, so history can never relax or tighten a decision.
  * Fail closed: any memory error is logged (without user data) and ignored; the verdict is returned
    exactly as it would have been without memory.
  * Off by default: it needs BOTH a user id (context['user_id']) and a store path
    (``memory_path=`` or env JMGL_MEMORY_PATH).

PRIVACY. The user id is never stored, only HMAC-SHA-256(salt, user id). The salt comes from env
JMGL_MEMORY_SALT or a per-install secret file next to the store (``<store>.salt``, mode 0600). No
request text is stored. Files are created with mode 0600. Per-user records are capped (default 200,
oldest dropped first) and ``forget()`` deletes everything held for that user.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("jmgl.memory")

MEMORY_VERSION = "memory-0.1.0"
ENV_PATH = "JMGL_MEMORY_PATH"
ENV_SALT = "JMGL_MEMORY_SALT"
PASS_LINE = 0.7
MAX_RECORDS = 200        # records kept per person; older ones are dropped
MAX_USER_ID_LEN = 256
MAX_GOALS = 5
MAX_GOAL_LEN = 200
RECENT_N = 5             # window for "recent" average and last decisions
TREND_DELTA = 0.05       # recent-vs-earlier change needed to call the trend rising or falling
_CTRL = re.compile(r"[\x00-\x1f\x7f]")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT NOT NULL,
    ts TEXT NOT NULL,
    decision TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    grace_force REAL
);
CREATE INDEX IF NOT EXISTS records_uid ON records (uid, id);
CREATE TABLE IF NOT EXISTS goals (
    uid TEXT PRIMARY KEY,
    goals TEXT NOT NULL,
    updated TEXT NOT NULL
);
"""


class MemoryStoreError(Exception):
    """Raised for invalid store paths or user ids (the evaluate_* wiring swallows it)."""


def clean_score(value: Any) -> Optional[float]:
    """Return value as a float clamped to 0..1, or None if it is missing or not a finite number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) or math.isinf(x) else min(1.0, max(0.0, x))


def clean_goals(goals: Any) -> list[str]:
    """Normalise stated goals: a string or list of strings -> up to 5 non-empty goals of up to 200 chars."""
    if goals is None:
        return []
    items = [goals] if isinstance(goals, str) else list(goals) if isinstance(goals, (list, tuple)) else []
    out: list[str] = []
    for g in items:
        if not isinstance(g, str):
            continue
        g = " ".join(_CTRL.sub(" ", g).split())[:MAX_GOAL_LEN].strip()
        if g and g not in out:
            out.append(g)
        if len(out) >= MAX_GOALS:
            break
    return out


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _open_private(path: Path, flags: int) -> int:
    """Open a file for writing with mode 0600 and without following a symlink."""
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)


class MemoryStore:
    """SQLite-backed store. Safe for several processes: writes are short IMMEDIATE transactions."""

    def __init__(self, path, *, salt: Optional[bytes] = None, max_records: int = MAX_RECORDS):
        p = Path(path).expanduser()
        if str(path).strip() == "" or p.is_dir() or p.is_symlink():
            raise MemoryStoreError("memory path must be a regular file path (not empty, a directory or a symlink)")
        self.path = p
        self.max_records = max(1, int(max_records))
        p.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.close(_open_private(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        with contextlib.suppress(OSError):
            os.chmod(p, 0o600)
        self._salt = salt if salt is not None else self._load_salt()
        with self._conn() as c:
            c.executescript(_SCHEMA)

    # -- internals
    def _load_salt(self) -> bytes:
        env = os.environ.get(ENV_SALT)
        if env:
            return env.encode("utf-8")
        sp = self.path.with_name(self.path.name + ".salt")
        if sp.is_symlink():
            raise MemoryStoreError("salt file must not be a symlink")
        try:
            fd = _open_private(sp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            with os.fdopen(fd, "wb") as fh:
                fh.write(secrets.token_hex(32).encode("ascii"))
        except FileExistsError:
            pass
        with contextlib.suppress(OSError):
            os.chmod(sp, 0o600)
        salt = sp.read_bytes().strip()
        if len(salt) < 16:  # a concurrent creator may not have finished writing yet, or the file is damaged
            raise MemoryStoreError("salt file is empty or too short")
        return salt

    def _conn(self) -> _Conn:
        return _Conn(self.path)

    def uid(self, user_id: Any) -> str:
        """Salted hash of a user id. Rejects empty, non-string or over-long ids."""
        if not isinstance(user_id, str):
            raise MemoryStoreError("user id must be a string")
        u = user_id.strip()
        if not u or len(u) > MAX_USER_ID_LEN:
            raise MemoryStoreError(f"user id must be 1..{MAX_USER_ID_LEN} characters")
        return hmac.new(self._salt, u.encode("utf-8"), hashlib.sha256).hexdigest()

    # -- public API
    def record(self, user_id: str, decision: str, rule_id: str, grace_force: Any = None) -> None:
        """Append one decision (no request text) and trim the person's record to the newest max_records."""
        uid = self.uid(user_id)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO records (uid, ts, decision, rule_id, grace_force) VALUES (?, ?, ?, ?, ?)",
                      (uid, _now(), str(decision)[:32], str(rule_id)[:32], clean_score(grace_force)))
            c.execute("DELETE FROM records WHERE uid = ? AND id NOT IN "
                      "(SELECT id FROM records WHERE uid = ? ORDER BY id DESC LIMIT ?)",
                      (uid, uid, self.max_records))

    def set_goals(self, user_id: str, goals: Any) -> list[str]:
        """Replace the person's stated goals (empty list clears them). Returns the stored goals."""
        uid, clean = self.uid(user_id), clean_goals(goals)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if clean:
                c.execute("INSERT INTO goals (uid, goals, updated) VALUES (?, ?, ?) "
                          "ON CONFLICT(uid) DO UPDATE SET goals = excluded.goals, updated = excluded.updated",
                          (uid, json.dumps(clean), _now()))
            else:
                c.execute("DELETE FROM goals WHERE uid = ?", (uid,))
        return clean

    def _rows(self, uid: str) -> list[tuple]:
        with self._conn() as c:
            return c.execute("SELECT ts, decision, rule_id, grace_force FROM records WHERE uid = ? ORDER BY id",
                             (uid,)).fetchall()

    def _goals(self, uid: str) -> list[str]:
        with self._conn() as c:
            row = c.execute("SELECT goals FROM goals WHERE uid = ?", (uid,)).fetchone()
        return clean_goals(json.loads(row[0])) if row else []

    def summary(self, user_id: str) -> dict:
        """Count, average and recent-trend Grace Force, share at or above 0.7, last decisions, goals."""
        uid = self.uid(user_id)
        rows = self._rows(uid)
        scores = [r[3] for r in rows if r[3] is not None]
        recent = scores[-RECENT_N:]
        earlier = scores[-2 * RECENT_N:-RECENT_N]
        avg = round(sum(scores) / len(scores), 4) if scores else None
        recent_avg = round(sum(recent) / len(recent), 4) if recent else None
        if recent and earlier:
            d = sum(recent) / len(recent) - sum(earlier) / len(earlier)
            trend = "rising" if d >= TREND_DELTA else "falling" if d <= -TREND_DELTA else "steady"
        else:
            trend = "not_enough_data"
        return {
            "version": MEMORY_VERSION,
            "count": len(rows),
            "scored_count": len(scores),
            "average_grace_force": avg,
            "recent_average_grace_force": recent_avg,
            "trend": trend,
            "share_at_or_above_pass_line": round(sum(1 for s in scores if s >= PASS_LINE) / len(scores), 4) if scores else None,
            "pass_line": PASS_LINE,
            "last_decisions": [{"timestamp": r[0], "decision": r[1], "rule_id": r[2], "grace_force": r[3]}
                               for r in rows[-RECENT_N:]],
            "goals": self._goals(uid),
        }

    def export(self, user_id: str) -> dict:
        """Everything held for this person (records, goals). Never includes the raw user id."""
        uid = self.uid(user_id)
        return {"version": MEMORY_VERSION, "user_hash": uid, "goals": self._goals(uid),
                "records": [{"timestamp": r[0], "decision": r[1], "rule_id": r[2], "grace_force": r[3]}
                            for r in self._rows(uid)]}

    def forget(self, user_id: str) -> int:
        """Delete everything held for this person. Returns the number of records removed."""
        uid = self.uid(user_id)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            n = c.execute("DELETE FROM records WHERE uid = ?", (uid,)).rowcount
            c.execute("DELETE FROM goals WHERE uid = ?", (uid,))
        with contextlib.suppress(Exception):  # best effort: free the deleted pages on disk
            vc = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            try:
                vc.execute("VACUUM")
            finally:
                vc.close()
        return int(n)


class _Conn:
    """Context manager: one short-lived connection, committed on success, always closed."""

    def __init__(self, path: Path):
        self.c = sqlite3.connect(path, timeout=5, isolation_level=None)

    def __enter__(self) -> sqlite3.Connection:
        return self.c

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self.c.in_transaction:
                self.c.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.c.close()


def focus_note(s: dict) -> Optional[str]:
    """One short, gentle sentence built from a summary; None when there is nothing useful to say."""
    parts = []
    if s["goals"]:
        parts.append("your stated goal" + ("s" if len(s["goals"]) > 1 else "") + ": " + "; ".join(s["goals"][:3]))
    if s["trend"] == "rising":
        parts.append("your recent Grace Force scores are rising")
    elif s["trend"] == "falling":
        parts.append("your recent Grace Force scores have dipped; a good moment to check this against your goals")
    elif s["trend"] == "steady" and s["recent_average_grace_force"] is not None:
        parts.append(f"your recent Grace Force average is steady at {s['recent_average_grace_force']:.2f}")
    return ("Focus note (from your past JMGL record): " + "; ".join(parts) + ".") if parts else None


def resolve_path(memory_path=None) -> Optional[str]:
    if memory_path is False:  # internal: an outer evaluate_* call owns recording
        return None
    p = memory_path if memory_path is not None else os.environ.get(ENV_PATH)
    return str(p) if p else None


def observe(verdict, request: str, context: Optional[dict], memory_path=None):
    """Attach memory to a FINAL verdict and record it. Never raises, never changes a decision.

    No-op unless both a user id (context['user_id']) and a store path are supplied.
    Optional context['goals'] (str or list) replaces the person's stated goals first.
    The summary attached is the record from BEFORE this request; the request is recorded afterwards.
    """
    try:
        path = resolve_path(memory_path)
        user_id = (context or {}).get("user_id")
        if not path or user_id is None:
            return verdict
        store = MemoryStore(path)
        if (context or {}).get("goals") is not None:
            store.set_goals(user_id, context["goals"])
        summ = store.summary(user_id)
        note = focus_note(summ)
        summ["focus_note"] = note
        store.record(user_id, verdict.decision, verdict.rule_id, getattr(verdict, "grace_force", None))
        # Only the explanation text of ALLOW/MODIFY verdicts gets the note; BLOCK/ESCALATE reasons stay as written.
        new_reason = verdict.reason + " " + note if note and verdict.decision in ("ALLOW", "MODIFY") else verdict.reason
        verdict.memory = summ
        verdict.reason = new_reason
    except Exception as exc:  # noqa: BLE001 - fail closed: memory must never change or crash a verdict
        log.warning("grace-force memory skipped (%s)", type(exc).__name__)
    return verdict
