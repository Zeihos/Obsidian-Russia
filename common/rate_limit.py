"""SQLite-backed abuse throttling shared by the site, forum and Wiki.

A separate database in each service's data directory avoids deadlocks with
long-lived application transactions. Every update uses BEGIN IMMEDIATE, so
multiple threads/processes cannot accidentally exceed the same limit.

No raw IP, username or email is stored: actor identifiers are HMACed with a
per-database random key which is persisted between restarts.
"""
from contextlib import closing
import hashlib
import hmac
import logging
from pathlib import Path
import secrets
import sqlite3
import time


class PersistentRateLimiter:
    def __init__(self, db_file):
        self.db_file = Path(db_file)

    def allow(self, actor, scope, limit=12, window=900, *, timestamp=None):
        """Allow up to the configured number per fixed window; fail closed.

        The window begins with the first counted event. A denied event does
        not extend the window, so the account automatically recovers.
        """
        if (
            not isinstance(actor, str) or not (0 < len(actor) <= 256)
            or not isinstance(scope, str) or not (0 < len(scope) <= 80)
            or any(ord(c) < 32 for c in actor + scope)
            or type(limit) is not int or not (1 <= limit <= 10000)
            or type(window) is not int or not (1 <= window <= 86400)
        ):
            return False

        now = int(time.time() if timestamp is None else timestamp)
        try:
            self.db_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self.db_file.exists():
                self.db_file.touch(mode=0o600, exist_ok=True)
            with closing(sqlite3.connect(self.db_file, timeout=5)) as db:
                db.execute("PRAGMA busy_timeout=5000")
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS rate_meta "
                    "(name TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS rate_attempts ("
                    "identity_hash TEXT PRIMARY KEY, hits INTEGER NOT NULL,"
                    "expires_at INTEGER NOT NULL)"
                )
                existing=db.execute(
                    "SELECT value FROM rate_meta WHERE name='salt'"
                ).fetchone()
                if existing:
                    key=bytes.fromhex(existing[0])
                else:
                    key=secrets.token_bytes(32)
                    db.execute(
                        "INSERT INTO rate_meta(name,value) VALUES('salt',?)",
                        (key.hex(),),
                    )
                identity=hmac.new(
                    key, (scope+"\x00"+actor).encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                # Keep the database bounded by removing expired identities.
                db.execute("DELETE FROM rate_attempts WHERE expires_at<=?",(now,))
                row=db.execute(
                    "SELECT hits FROM rate_attempts WHERE identity_hash=?",
                    (identity,),
                ).fetchone()
                allowed=row is None or row[0] < limit
                if row is None:
                    db.execute(
                        "INSERT INTO rate_attempts(identity_hash,hits,expires_at)"
                        " VALUES(?,?,?)", (identity,1,now+window),
                    )
                elif allowed:
                    db.execute(
                        "UPDATE rate_attempts SET hits=hits+1 WHERE identity_hash=?",
                        (identity,),
                    )
                db.commit()
                return allowed
        except (OSError, ValueError, OverflowError, sqlite3.Error):
            # An unavailable limiter cannot be bypassed by restarting a
            # service or causing a write failure.
            logging.warning("Rate limiting unavailable; denying protected action")
            return False
