"""SQLite lifecycle. Each operation opens a short-lived connection."""

import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager, suppress

import prefs
from admin import DB

MAX_AGE = 7 * 86400


def now():
    return int(time.time())


@contextmanager
def connect(write=False):
    db = sqlite3.connect(DB, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        with db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def cleanup():
    with connect(True) as db:
        db.execute("DELETE FROM messages WHERE created_at <= ?", (now() - MAX_AGE,))


async def periodic():
    while True:
        await asyncio.sleep(3600)
        await asyncio.to_thread(cleanup)


@asynccontextmanager
async def lifespan(_):
    with connect() as db:
        db.executescript("""
          CREATE TABLE IF NOT EXISTS messages (
              id TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL,
              title TEXT NOT NULL, body TEXT NOT NULL, options TEXT NOT NULL,
              created_at INTEGER NOT NULL, expires_at INTEGER, answer TEXT,
              request_hash TEXT NOT NULL);
          CREATE INDEX IF NOT EXISTS recent ON messages(created_at);
          CREATE TABLE IF NOT EXISTS subs (endpoint TEXT PRIMARY KEY, payload TEXT NOT NULL);
        """)
        prefs.init(db)
    cleanup()
    task = asyncio.create_task(periodic())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
