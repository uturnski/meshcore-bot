"""Conservative parser and persistent queue for Spam-to-Fleet.

Only single-line, targeted, additive drop rules are accepted. This is not a
replacement for the repeater's pattern compiler.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
import unicodedata
import uuid
from pathlib import Path

# Keep backslashes, punctuation, case and the firmware's double quotes intact.
_TOKEN = re.compile(r'([a-z]+)=("[^"\r\n]*"|[^ "\r\n]+)(?: +|$)')
_PATH = re.compile(r'\^?[0-9a-fA-F]{2}(?:[0-9a-fA-F]{2}){0,3}(?:>[0-9a-fA-F]{2}(?:[0-9a-fA-F]{2}){0,3})*\$?')
_TYPES = set("advert txt data req response anonreq msg ack path trace control raw multipart".split())
_TARGETS = {"sender", "text", "path", "src"}


def parse_rule(line: str) -> tuple[str, str]:
    """Return exact normalized command and order-independent semantic fingerprint."""
    if any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in line):
        raise ValueError("control character")
    line = line.strip()
    if line.startswith("`") and line.endswith("`"):
        line = line[1:-1].strip()
    prefix = "filter add "
    if not line.startswith(prefix):
        raise ValueError("only filter add is supported")
    rest = line[len(prefix):].strip()
    values: dict[str, str] = {}
    tokens = []
    while rest:
        match = _TOKEN.match(rest)
        if not match:
            raise ValueError("expected key=value (double-quote spaces)")
        key, token = match.groups()
        value = token[1:-1] if token.startswith('"') else token
        if key in values or not value.strip():
            raise ValueError("duplicate or empty condition")
        if key in ("sender", "text"):
            # Require a substantive target, not solely wildcard/anchor syntax.
            if not any(c.isalnum() for c in value):
                raise ValueError("sender/text must contain a literal target")
        elif key == "path":
            if not _PATH.fullmatch(value):
                raise ValueError("invalid path")
            value = value.upper()
        elif key == "src":
            if not re.fullmatch(r"[0-9a-fA-F]{2}(?:,[0-9a-fA-F]{2}){0,3}", value):
                raise ValueError("invalid src")
            value = ",".join(sorted(set(value.upper().split(","))))
        elif key == "route":
            if value not in ("direct", "flood"):
                raise ValueError("invalid route")
        elif key == "hsize":
            if not re.fullmatch(r"[1-3](?:,[1-3])*", value):
                raise ValueError("invalid hsize")
            value = ",".join(sorted(set(value.split(","))))
        elif key == "type":
            if not set(value.split(",")) <= _TYPES:
                raise ValueError("unsupported type")
            value = ",".join(sorted(set(value.split(","))))
        elif key == "chan":
            if any(not v.strip() or any(c in v for c in '="') for v in value.split(",")):
                raise ValueError("invalid channel")
        elif key == "action":
            if value != "drop":
                raise ValueError("only drop rules are allowed")
        else:
            raise ValueError(f"unsupported condition: {key}")
        values[key] = value
        tokens.append(f"{key}={token}")
        rest = rest[match.end():]
    if not values.keys() & _TARGETS:
        raise ValueError("sender, text, path, or src target required")
    values.setdefault("action", "drop")
    fingerprint = hashlib.sha256(repr(sorted(values.items())).encode("utf-8")).hexdigest()
    return prefix + " ".join(tokens), fingerprint


def candidate_lines(body: str):
    """Reports may include a header and one or more complete command lines."""
    # Split on LF only; do not reinterpret Unicode/control characters as newlines.
    for raw in body.split("\n"):
        line = raw.removesuffix("\r").strip(" ")
        if line.lstrip("`").startswith("filter "):
            yield line


def fleet_script(job: str, command: str, ack: bool = True) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", job):
        raise ValueError("invalid fleet ID")
    rule, _ = parse_rule(command)
    return f"!id {job}\n" + ("!ack\n" if ack else "") + rule


class Queue:
    """SQLite journal. Claim before transmission; never auto-retry uncertain sends."""
    def __init__(self, path: str):
        p = Path(path)
        if path != ":memory:":
            p.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(p, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        self.db = sqlite3.connect(path, timeout=3)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS rules(
                    id INTEGER PRIMARY KEY, job TEXT UNIQUE NOT NULL,
                    fingerprint TEXT UNIQUE NOT NULL, command TEXT NOT NULL,
                    sender TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
                    sent REAL, note TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS acks(
                    job TEXT NOT NULL, sender TEXT NOT NULL, reply TEXT NOT NULL,
                    received REAL NOT NULL, PRIMARY KEY(job,sender)
                );
            """)
            self.db.execute("UPDATE rules SET state='unknown', note='Interrupted send; verify fleet' WHERE state='sending'")

    def close(self):
        self.db.close()

    def add(self, command: str, sender: str, *, auto: bool = False) -> int | None:
        command, fingerprint = parse_rule(command)
        with self.db:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO rules(job,fingerprint,command,sender,state,created) VALUES(?,?,?,?,?,?)",
                ("sp-" + uuid.uuid4().hex[:16], fingerprint, command, sender,
                 "approved" if auto else "pending", time.time()),
            )
            return cur.lastrowid if cur.rowcount else None

    def get(self, number: int):
        return self.db.execute("SELECT * FROM rules WHERE id=?", (number,)).fetchone()

    def list(self, state: str | None = None, *, limit: int = 5, after: int = 0):
        if state:
            return self.db.execute("SELECT * FROM rules WHERE state=? AND id>? ORDER BY id LIMIT ?", (state, after, limit)).fetchall()
        return self.db.execute("SELECT * FROM rules ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def counts(self):
        return self.db.execute("SELECT state,COUNT(*) AS n FROM rules GROUP BY state ORDER BY state").fetchall()

    def transition(self, number: int, old: str, new: str) -> bool:
        with self.db:
            cur = self.db.execute("UPDATE rules SET state=? WHERE id=? AND state=?", (new, number, old))
            return cur.rowcount == 1

    def claim(self, number: int) -> bool:
        with self.db:
            cur = self.db.execute("UPDATE rules SET state='sending',sent=? WHERE id=? AND state='approved'", (time.time(), number))
            return cur.rowcount == 1

    def finish(self, number: int, state: str, note: str = ""):
        with self.db:
            self.db.execute("UPDATE rules SET state=?,note=? WHERE id=? AND state='sending'", (state, note, number))

    def last_send(self) -> float:
        return self.db.execute("SELECT COALESCE(MAX(sent),0) FROM rules").fetchone()[0]

    def record_ack(self, job: str, sender: str, reply: str):
        with self.db:
            row = self.db.execute("SELECT state FROM rules WHERE job=?", (job,)).fetchone()
            if not row or row["state"] not in ("sending", "sent", "unknown", "timeout", "acked", "error"):
                return False
            self.db.execute("INSERT OR IGNORE INTO acks VALUES(?,?,?,?)", (job, sender, reply, time.time()))
            return True

    def ack_rows(self, job: str):
        return self.db.execute("SELECT * FROM acks WHERE job=? ORDER BY sender", (job,)).fetchall()

    def reconcile(self, expected: set[str], timeout: int, job: str | None = None):
        now = time.time()
        with self.db:
            if job:
                rows = self.db.execute("SELECT * FROM rules WHERE job=? AND state IN ('sent','unknown','timeout')", (job,)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM rules WHERE state IN ('sent','unknown')").fetchall()
            for row in rows:
                if not expected:
                    continue  # no roster: intentionally never claim all repeaters applied it
                replies = {a["sender"]: a["reply"] for a in self.ack_rows(row["job"]) if a["sender"] in expected}
                if any(re.match(r"^(?:err(?:or)?\b|unknown command)", r, re.I) for r in replies.values()):
                    state = "error"
                elif expected <= replies.keys() and all(re.match(r"^OK\b", replies[n]) for n in expected):
                    state = "acked"
                elif now - (row["sent"] or now) >= timeout and row["state"] in ("sent", "unknown"):
                    state = "timeout"
                else:
                    continue
                self.db.execute("UPDATE rules SET state=? WHERE id=?", (state, row["id"]))
