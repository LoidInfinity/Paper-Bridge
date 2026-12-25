"""Local per-host gate shared by jobs using one library. No automatic retry."""

import sqlite3
import time
from contextlib import closing
from email.utils import parsedate_to_datetime
from pathlib import Path

GAP = 4.0
COOLDOWNS = {"challenge": 1800, "access": 1800, "rate": 900, "busy": 300}


def delay(code, header, now):
    seconds = COOLDOWNS[code]
    if header:
        try:
            raw = str(header).strip()
            parsed = int(raw) if raw.isdecimal() else parsedate_to_datetime(raw).timestamp() - now
            seconds = max(seconds, min(parsed, 253402214400 - now))
        except (ValueError, OverflowError, TypeError, OSError):
            pass
    return seconds


class Gate:
    def __init__(self, root=None):
        self.path = Path(root) / ".paperbridge.sqlite3" if root else None
        self.local = {}

    def transact(self, site, block=None):
        if not self.path:
            now = time.time()
            old = self.local.get(site, (0, ""))
            if block or old[0] <= now:
                self.local[site] = block or (now + GAP, "")
                return 0, ""
            return old
        self.path.parent.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS gates (host TEXT PRIMARY KEY, until_at REAL, cause TEXT)"
            )
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT until_at,cause FROM gates WHERE host=?", (site,)).fetchone() or (
                0,
                "",
            )
            now = time.time()
            if block or old[0] <= now:
                until, code = block or (now + GAP, "")
                if until > old[0]:
                    db.execute("INSERT OR REPLACE INTO gates VALUES (?,?,?)", (site, until, code))
                return 0, ""
            return old

    def enter(self, site, stop):
        while True:
            if stop():
                raise InterruptedError("已停止")
            end, code = self.transact(site)
            if code and end > time.time():
                return end, code
            if not end:
                return None
            # A positive wait means another worker already holds the next slot.
            remain = end - time.time()
            while remain > 0:
                if stop():
                    raise InterruptedError("已停止")
                time.sleep(min(0.2, remain))
                remain = end - time.time()

    def defer(self, site, code, header):
        now = time.time()
        end = now + delay(code, header, now)
        self.transact(site, (end, code))
        return end
