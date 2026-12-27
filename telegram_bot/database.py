"""SQLite storage: subscribers, preferences, received alerts and the delivery outbox.

An alert and its deliveries are written in one transaction before the webhook is answered,
so a restart does not lose notifications that were still waiting to be sent.
"""
import json
import os
import sqlite3
import threading
import time

CATEGORIES = ("5-0", "reciprocal", "abcd", "bat", "altbat", "vol1", "impulse", "rsibamm")

DEFAULTS = {
    "bullish": True,
    "bearish": True,
    "rsibamm": True,
    "bamm": True,
    "developing": False,
    "confirmed_only": False,
    "min_score": 0,
    **{f"category:{name}": True for name in CATEGORIES},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS subscribers (chat_id TEXT PRIMARY KEY, active INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alerts (
  key TEXT PRIMARY KEY, received REAL NOT NULL, symbol TEXT, timeframe TEXT,
  pattern TEXT, event TEXT, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deliveries (
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, chat_id TEXT NOT NULL,
  text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0,
  UNIQUE (key, chat_id));
"""


class Database:
    def __init__(self, path, initial_chats=()):
        if path != ":memory:" and os.path.dirname(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        with self.lock, self.db:
            self.db.executescript(SCHEMA)
            # Seed only new ids, so /unsubscribe survives a restart.
            self.db.executemany("INSERT OR IGNORE INTO subscribers VALUES (?, 1)",
                                [(str(c),) for c in initial_chats])

    def _query(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def _write(self, sql, args=()):
        with self.lock, self.db:
            return self.db.execute(sql, args).rowcount

    # -- subscribers
    def subscribe(self, chat_id):
        self._write("INSERT INTO subscribers VALUES (?, 1) ON CONFLICT(chat_id) DO UPDATE SET active=1",
                    (str(chat_id),))

    def unsubscribe(self, chat_id):
        self._write("UPDATE subscribers SET active=0 WHERE chat_id=?", (str(chat_id),))

    def subscribers(self):
        return [r[0] for r in self._query("SELECT chat_id FROM subscribers WHERE active=1 ORDER BY chat_id")]

    # -- preferences
    def get(self, key):
        row = self._query("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row[0][0]) if row else DEFAULTS[key]

    def set(self, key, value):
        if key not in DEFAULTS:
            raise KeyError(key)
        self._write("INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value)))

    def preferences(self):
        return {key: self.get(key) for key in DEFAULTS}

    # -- alerts and outbox
    def add_alert(self, key, symbol, timeframe, pattern, event, text, chats, now=None):
        """Store an alert and queue it. Returns False if it was already received."""
        now = time.time() if now is None else now
        with self.lock, self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO alerts VALUES (?,?,?,?,?,?,?)",
                                  (key, now, symbol, timeframe, pattern, event, text))
            if cur.rowcount == 0:
                return False
            self.db.executemany("INSERT OR IGNORE INTO deliveries (key, chat_id, text) VALUES (?,?,?)",
                                [(key, str(c), text) for c in chats])
        return True

    def due(self, now=None, limit=20):
        now = time.time() if now is None else now
        return self._query("SELECT id, chat_id, text, attempts FROM deliveries "
                           "WHERE status='pending' AND next_try<=? ORDER BY id LIMIT ?", (now, limit))

    def mark(self, delivery_id, status, attempts, next_try=0):
        self._write("UPDATE deliveries SET status=?, attempts=?, next_try=? WHERE id=?",
                    (status, attempts, next_try, delivery_id))

    def counts(self):
        return dict(self._query("SELECT status, COUNT(*) FROM deliveries GROUP BY status"))

    def last(self):
        row = self._query("SELECT text FROM alerts ORDER BY received DESC, rowid DESC LIMIT 1")
        return row[0][0] if row else None

    def stats(self):
        return self._query("SELECT pattern, timeframe, COUNT(*) FROM alerts "
                           "GROUP BY pattern, timeframe ORDER BY 3 DESC, 1, 2 LIMIT 50")
