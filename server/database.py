"""SQLite lifecycle. The original four tables stay owner-only, even on downgrade."""

import asyncio
import sqlite3
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager, suppress
from threading import Lock
from uuid import uuid4

import prefs
from admin import DB
from fastapi import HTTPException

MAX_AGE = 7 * 86400
EXTENSIONS = []
CLEANUPS = []

# A single worker also owns live approvals. Changes are only invalidations:
# an authorized snapshot is always the source of truth. No event history,
# plaintext or raw account IDs are exposed in cursors.
_changes = OrderedDict()
_change_lock = Lock()


def change_cursor(uid, *, advance=False):
    with _change_lock:
        if advance or uid not in _changes:
            _changes[uid] = uuid4().hex
        _changes.move_to_end(uid)
        if len(_changes) > 4096:
            _changes.popitem(last=False)
        return _changes[uid]


WORKERS = []


def now():
    return int(time.time())


# No new rows for guest messages, subscriptions or settings in v0.3's tables.
# An older binary must never return guest data to the instance owner.
ACCOUNTS = """
CREATE TABLE IF NOT EXISTS an_users (
    uid TEXT PRIMARY KEY, name TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1);
INSERT OR IGNORE INTO an_users(uid,name) VALUES ('owner','管理员');
CREATE TABLE IF NOT EXISTS an_devices (
    id TEXT PRIMARY KEY, uid TEXT NOT NULL, role TEXT NOT NULL, name TEXT NOT NULL,
    token_hash TEXT UNIQUE NOT NULL, primary_phone INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS an_devices_user ON an_devices(uid,role);
CREATE TABLE IF NOT EXISTS an_codes (
    code_hash TEXT PRIMARY KEY, uid TEXT NOT NULL, name TEXT NOT NULL,
    role TEXT NOT NULL, expires_at INTEGER NOT NULL, invite INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS an_endpoints (
    endpoint TEXT PRIMARY KEY, uid TEXT NOT NULL, device TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS an_push_info (
    endpoint TEXT PRIMARY KEY, platform TEXT NOT NULL, last_at INTEGER, code INTEGER, category TEXT);
CREATE TRIGGER IF NOT EXISTS push_info_cleanup AFTER DELETE ON an_endpoints BEGIN
    DELETE FROM an_push_info WHERE endpoint=OLD.endpoint;
END;
CREATE TABLE IF NOT EXISTS an_push_focus (endpoint TEXT PRIMARY KEY);
CREATE TRIGGER IF NOT EXISTS focus_cleanup AFTER DELETE ON an_endpoints BEGIN
    DELETE FROM an_push_focus WHERE endpoint=OLD.endpoint;
END;
CREATE TABLE IF NOT EXISTS guest_messages (
    uid TEXT NOT NULL, id TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL,
    title TEXT NOT NULL, body TEXT NOT NULL, options TEXT NOT NULL, created_at INTEGER NOT NULL,
    expires_at INTEGER, answer TEXT, request_hash TEXT NOT NULL, PRIMARY KEY(uid,id));
CREATE INDEX IF NOT EXISTS guest_recent ON guest_messages(uid,created_at);
CREATE TABLE IF NOT EXISTS guest_preferences (
    uid TEXT PRIMARY KEY, slot INTEGER CHECK(slot=1), value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS guest_delivery (
    uid TEXT NOT NULL, mid TEXT NOT NULL, category TEXT NOT NULL, mode TEXT NOT NULL,
    sig TEXT, first_at INTEGER NOT NULL, times INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(uid,mid));
CREATE INDEX IF NOT EXISTS guest_sig ON guest_delivery(uid,sig,first_at);
CREATE TABLE IF NOT EXISTS guest_subs (
    uid TEXT NOT NULL, endpoint TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS guest_cleanup AFTER DELETE ON guest_messages BEGIN
    DELETE FROM guest_delivery WHERE uid=OLD.uid AND mid=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS guest_endpoint_cleanup AFTER DELETE ON guest_subs BEGIN
    DELETE FROM an_endpoints WHERE uid=OLD.uid AND endpoint=OLD.endpoint;
END;
CREATE TRIGGER IF NOT EXISTS owner_endpoint_cleanup AFTER DELETE ON subs BEGIN
    DELETE FROM an_endpoints WHERE uid='owner' AND endpoint=OLD.endpoint;
END;
INSERT OR IGNORE INTO an_endpoints SELECT endpoint, 'owner', 'owner' FROM subs;
"""


# Map the subscription generation, not the full URL, into the dispatch log.
# No previews, credentials, operation details or device keys are copied into jobs.
PUSH_QUEUE = """
CREATE TABLE IF NOT EXISTS an_push_targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT, endpoint TEXT UNIQUE NOT NULL);
INSERT OR IGNORE INTO an_push_targets(endpoint) SELECT endpoint FROM an_endpoints;
CREATE TABLE IF NOT EXISTS an_push_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, target INTEGER NOT NULL,
    uid TEXT NOT NULL, mid TEXT NOT NULL, category TEXT NOT NULL,
    queued_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, last_at INTEGER, retry_at INTEGER,
    status TEXT NOT NULL DEFAULT 'pending', received_at INTEGER, clicked_at INTEGER,
    UNIQUE(uid,mid,target));
CREATE INDEX IF NOT EXISTS an_push_due ON an_push_jobs(retry_at) WHERE retry_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS an_push_recent ON an_push_jobs(target,id DESC);
CREATE TRIGGER IF NOT EXISTS push_target_add AFTER INSERT ON an_endpoints BEGIN
    INSERT INTO an_push_targets(endpoint) VALUES(NEW.endpoint);
END;
CREATE TRIGGER IF NOT EXISTS push_target_drop AFTER DELETE ON an_endpoints BEGIN
    DELETE FROM an_push_targets WHERE endpoint=OLD.endpoint;
END;
CREATE TRIGGER IF NOT EXISTS push_target_cleanup AFTER DELETE ON an_push_targets BEGIN
    DELETE FROM an_push_jobs WHERE target=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS push_note_cleanup AFTER DELETE ON an_notes BEGIN
    DELETE FROM an_push_jobs WHERE uid=OLD.uid AND mid=OLD.mid;
END;
"""

# Each authenticated connection has one immutable UID. TEMP views shadow the
# original names only on guest connections, including background delivery jobs.
# Unsupported writes fail closed. Register the UID as a value, never an identifier.
VIEWS = """
CREATE TEMP VIEW messages AS
  SELECT rowid AS rowid,id,source,kind,title,body,options,created_at,expires_at,answer,request_hash
  FROM main.guest_messages WHERE uid=current_uid();
CREATE TEMP TRIGGER add_msg INSTEAD OF INSERT ON messages BEGIN
  INSERT INTO guest_messages VALUES(current_uid(),NEW.id,NEW.source,NEW.kind,NEW.title,
      NEW.body,NEW.options,NEW.created_at,NEW.expires_at,NEW.answer,NEW.request_hash);
END;
CREATE TEMP TRIGGER answer_msg INSTEAD OF UPDATE OF answer ON messages BEGIN
  UPDATE guest_messages SET answer=NEW.answer WHERE uid=current_uid() AND id=OLD.id;
END;
CREATE TEMP TRIGGER del_msg INSTEAD OF DELETE ON messages BEGIN
  DELETE FROM guest_messages WHERE uid=current_uid() AND id=OLD.id;
END;
CREATE TEMP VIEW an_preferences AS
  SELECT slot,value FROM main.guest_preferences WHERE uid=current_uid();
CREATE TEMP TRIGGER set_prefs INSTEAD OF UPDATE OF value ON an_preferences BEGIN
  UPDATE guest_preferences SET value=NEW.value WHERE uid=current_uid();
END;
CREATE TEMP VIEW an_delivery AS
  SELECT mid,category,mode,sig,first_at,times FROM main.guest_delivery WHERE uid=current_uid();
CREATE TEMP TRIGGER add_receipt INSTEAD OF INSERT ON an_delivery BEGIN
  INSERT INTO guest_delivery VALUES(current_uid(),NEW.mid,NEW.category,NEW.mode,NEW.sig,
                                    NEW.first_at,coalesce(NEW.times,1));
END;
CREATE TEMP TRIGGER add_occurrence INSTEAD OF UPDATE OF times ON an_delivery BEGIN
  UPDATE guest_delivery SET times=NEW.times WHERE uid=current_uid() AND mid=OLD.mid;
END;
CREATE TEMP VIEW subs AS
  SELECT endpoint,payload FROM main.guest_subs WHERE uid=current_uid();
CREATE TEMP TRIGGER add_sub INSTEAD OF INSERT ON subs BEGIN
  INSERT INTO guest_subs VALUES(current_uid(),NEW.endpoint,NEW.payload);
END;
CREATE TEMP TRIGGER remove_sub INSTEAD OF DELETE ON subs BEGIN
  DELETE FROM guest_subs WHERE uid=current_uid() AND endpoint=OLD.endpoint;
END;
"""


@contextmanager
def connect(write=False, uid=None):
    from access import identity

    actor = identity()
    if uid is None:
        uid = actor.uid
    if not uid:
        raise HTTPException(401, "请先连接设备。")
    db = sqlite3.connect(DB, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        if uid != "owner":
            db.create_function("current_uid", 0, lambda: uid, deterministic=True)
            db.executescript(VIEWS)
        with db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            # Recheck in the write transaction to prevent queued operations by
            # devices revoked between authentication and obtaining the write lock.
            if actor.device not in ("", "owner") and actor.uid == uid:
                if not db.execute(
                    """SELECT 1 FROM an_devices d JOIN an_users u ON u.uid=d.uid
                       WHERE d.uid=? AND d.id=? AND u.enabled=1""",
                    (uid, actor.device),
                ).fetchone():
                    raise HTTPException(401, "设备已解绑或账户已停用。")
            yield db
        # Only publish after the surrounding transaction committed successfully.
        if db.total_changes:
            change_cursor(uid, advance=True)
    finally:
        db.close()


def verify_endpoint(db, endpoint, register=False):
    """A Web Push endpoint belongs to one phone, even within the same account."""
    from access import identity

    actor = identity()
    row = db.execute("SELECT uid,device FROM an_endpoints WHERE endpoint=?", (endpoint,)).fetchone()
    if row:
        if tuple(row) != (actor.uid, actor.device):
            raise HTTPException(404, "未找到本机订阅。")
    elif register:
        db.execute("INSERT INTO an_endpoints VALUES(?,?,?)", (endpoint, actor.uid, actor.device))


def cleanup():
    with connect(True, uid="owner") as db:
        t = now()
        db.execute("DELETE FROM an_codes WHERE expires_at<=?", (t,))
        users = db.execute("SELECT uid FROM an_users").fetchall()
    for (uid,) in users:
        with connect(True, uid=uid) as db:
            for fn in CLEANUPS:
                fn(db, t, uid)


async def periodic():
    while True:
        await asyncio.sleep(3600)
        await asyncio.to_thread(cleanup)


@asynccontextmanager
async def lifespan(_):
    with connect(uid="owner") as db:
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
        db.executescript(ACCOUNTS)
        for fn in EXTENSIONS:
            fn(db)
        db.executescript(PUSH_QUEUE)
    cleanup()
    tasks = [asyncio.create_task(fn()) for fn in (periodic, *WORKERS)]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


# History is a cache, never a source of executable jobs, inbox notifications
# or reply bindings. Keep separate tables so a rollback cannot surface it in
# the legacy owner-only tables, even for a completely empty conversation.
HISTORY = """
CREATE TABLE IF NOT EXISTS an_history_projects(
 uid TEXT NOT NULL, device TEXT NOT NULL, origin TEXT NOT NULL, project TEXT NOT NULL,
 prompts INTEGER NOT NULL, stamp INTEGER NOT NULL, generation TEXT, PRIMARY KEY(uid,device,origin,project));
CREATE TABLE IF NOT EXISTS an_history_jobs(
 uid TEXT NOT NULL, id TEXT NOT NULL, device TEXT NOT NULL, origin TEXT NOT NULL,
 project TEXT NOT NULL, session TEXT, phone TEXT NOT NULL, kind TEXT NOT NULL,
 n INTEGER NOT NULL, from_ts INTEGER, to_ts INTEGER, prompts INTEGER NOT NULL,
 status TEXT NOT NULL, stamp INTEGER NOT NULL, count INTEGER DEFAULT 0, error TEXT,
 titles INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(uid,id));
CREATE INDEX IF NOT EXISTS an_history_queue ON an_history_jobs(uid,device,origin,status,stamp);
CREATE TABLE IF NOT EXISTS an_history_entries(
 uid TEXT NOT NULL, job TEXT NOT NULL, id TEXT NOT NULL, session TEXT NOT NULL,
 updated INTEGER NOT NULL, title TEXT, preview TEXT, PRIMARY KEY(uid,job,session));
CREATE TABLE IF NOT EXISTS an_history_parts(
 uid TEXT NOT NULL, job TEXT NOT NULL, mid TEXT NOT NULL, idx INTEGER NOT NULL,
 body TEXT NOT NULL, PRIMARY KEY(uid,job,mid,idx));
CREATE TABLE IF NOT EXISTS an_history_chats(
 uid TEXT NOT NULL, device TEXT NOT NULL, origin TEXT NOT NULL, project TEXT NOT NULL,
 session TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL, stamp INTEGER NOT NULL,
 last_sync INTEGER, revision INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(uid,device,origin,project,session), UNIQUE(uid,id));
CREATE TABLE IF NOT EXISTS an_history_turns(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL, chat TEXT NOT NULL,
 mid TEXT NOT NULL, created_at INTEGER NOT NULL, imported INTEGER NOT NULL,
 position INTEGER NOT NULL,
 full_text TEXT NOT NULL, truncated INTEGER NOT NULL, desktop_prompt TEXT,
 prompt_truncated INTEGER NOT NULL, prompt_stamp INTEGER, UNIQUE(uid,mid));
CREATE INDEX IF NOT EXISTS an_history_chat_time
 ON an_history_turns(uid,chat,created_at DESC,seq);
CREATE INDEX IF NOT EXISTS an_history_expiry ON an_history_turns(uid,imported);
CREATE INDEX IF NOT EXISTS an_history_prompt_expiry ON an_history_turns(uid,prompt_stamp);
CREATE TABLE IF NOT EXISTS an_history_erased(
 uid TEXT NOT NULL, fingerprint TEXT NOT NULL, PRIMARY KEY(uid,fingerprint));
"""


# A new conversation is isolated from the session-based reply queue until the
# desktop has durably recorded a fresh local thread. A v0.8 Bridge cannot claim it.
CREATION = """
CREATE TABLE IF NOT EXISTS an_create_sources(
 uid TEXT NOT NULL, device TEXT NOT NULL, origin TEXT NOT NULL, stamp INTEGER NOT NULL,
 grants TEXT NOT NULL, models TEXT NOT NULL, PRIMARY KEY(uid,device,origin));
CREATE TABLE IF NOT EXISTS an_creates(
 uid TEXT NOT NULL, id TEXT NOT NULL, device TEXT NOT NULL, origin TEXT NOT NULL,
 project TEXT NOT NULL, phone TEXT NOT NULL, mid TEXT NOT NULL, fingerprint TEXT NOT NULL,
 stamp INTEGER NOT NULL, epoch TEXT NOT NULL, access TEXT NOT NULL, key_id TEXT,
 model TEXT, effort TEXT, proof TEXT, text TEXT, status TEXT NOT NULL, session TEXT,
 error TEXT, revoked INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(uid,id), UNIQUE(uid,mid));
CREATE INDEX IF NOT EXISTS an_create_queue ON an_creates(uid,status,device,origin,stamp);
CREATE INDEX IF NOT EXISTS an_create_recent ON an_creates(uid,stamp);
CREATE INDEX IF NOT EXISTS an_received_jobs ON an_jobs(uid) WHERE status='received';
CREATE TRIGGER IF NOT EXISTS an_remove_start AFTER DELETE ON an_notes BEGIN
 DELETE FROM an_creates WHERE uid=OLD.uid AND mid=OLD.mid;
END;
"""
