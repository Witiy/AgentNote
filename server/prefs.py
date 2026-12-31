"""Account-scoped notification settings. Timestamps are UTC epoch seconds."""

import json
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Annotated, Literal

from admin import digest
from pydantic import BaseModel, ConfigDict, Field, model_validator

CHINA = timezone(timedelta(hours=8))
Category = Literal["stop", "permission", "ask", "notify", "progress", "error"]
Level = Literal["push", "silent", "off"]
Clock = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Levels(Strict):
    stop: Level
    permission: Level
    ask: Level
    notify: Level
    progress: Level
    error: Level


class Preferences(Strict):
    revision: int = Field(ge=0, lt=2**53)
    enabled: bool
    levels: Levels
    snooze_until: int = Field(ge=0, lt=2**40)
    quiet_enabled: bool
    quiet_start: Clock
    quiet_end: Clock
    dedup: bool

    @model_validator(mode="after")
    def check_hours(self):
        if self.quiet_enabled and self.quiet_start == self.quiet_end:
            raise ValueError("请指定不同的开始和结束时间")
        return self

    def delivery(self, category, now):
        level = getattr(self.levels, category)
        if level != "push":
            return level
        if not self.enabled or now < self.snooze_until:
            return "silent"
        if self.quiet_enabled:
            minute = datetime.fromtimestamp(now, CHINA).strftime("%H:%M")
            start, end = self.quiet_start, self.quiet_end
            muted = (start <= minute < end) if start < end else (minute >= start or minute < end)
            if muted:
                return "silent"
        return "push"

    def export(self, now):
        result = self.model_dump()
        if result["snooze_until"] <= now:
            result["snooze_until"] = 0
        return {**result, "server_time": now}


def initial():
    return Preferences(
        revision=0,
        enabled=True,
        snooze_until=0,
        dedup=True,
        quiet_enabled=False,
        quiet_start="23:00",
        quiet_end="08:00",
        levels=Levels(
            stop="silent",
            permission="push",
            ask="push",
            notify="silent",
            progress="off",
            error="push",
        ),
    )


def init(db):
    # Do not add columns to messages. The legacy publisher has an implicit column list.
    db.executescript("""
      CREATE TABLE IF NOT EXISTS an_preferences(
         slot INTEGER PRIMARY KEY CHECK (slot=1), value TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS an_delivery(
         mid TEXT PRIMARY KEY, category TEXT NOT NULL, mode TEXT NOT NULL,
         sig TEXT, first_at INTEGER NOT NULL, times INTEGER NOT NULL DEFAULT 1);
      CREATE INDEX IF NOT EXISTS an_delivery_sig ON an_delivery(sig,first_at);
      CREATE TRIGGER IF NOT EXISTS an_cleanup AFTER DELETE ON messages BEGIN
        DELETE FROM an_delivery WHERE mid = OLD.id;
      END;
    """)
    db.execute(
        "INSERT OR IGNORE INTO an_preferences(slot,value) VALUES(1,?)",
        (initial().model_dump_json(),),
    )


def read(db):
    value = db.execute("SELECT value FROM an_preferences WHERE slot=1").fetchone()[0]
    return Preferences.model_validate_json(value)


def write(db, settings, t):
    # Caller owns BEGIN IMMEDIATE. Only a phone can reach this endpoint.
    if settings.revision != read(db).revision:
        return None
    new = settings.model_copy(
        update={
            "revision": settings.revision + 1,
            "snooze_until": settings.snooze_until if settings.snooze_until > t else 0,
        }
    )
    db.execute("UPDATE an_preferences SET value=? WHERE slot=1", (new.model_dump_json(),))
    return new


def signature(message, category, policy, mode):
    # Stop is intentionally generic. Never conflate different approvals or questions.
    if not policy.dedup or category in ("ask", "permission"):
        return None
    parts = [message.source, category, mode, policy.revision]
    if category != "stop":
        parts.extend([message.title, message.body])
    return digest(json.dumps(parts, ensure_ascii=False))


def combine(db, sig, t):
    from access import identity

    if sig is None:
        return False
    item = db.execute(
        """SELECT mid FROM an_delivery WHERE sig=? AND first_at>? AND first_at<=?
                         AND NOT EXISTS (SELECT 1 FROM an_notes n WHERE n.uid=?
                           AND n.mid=an_delivery.mid AND n.dismissed=1)
                         ORDER BY first_at DESC LIMIT 1""",
        (sig, t - 60, t, identity().uid),
    ).fetchone()
    if item is None:
        return False
    db.execute("UPDATE an_delivery SET times=times+1 WHERE mid=?", (item[0],))
    return True


# Transient receipts prevent transport retries from reviving a suppressed request
# or counting it twice. No title, message, source, option or answer is retained.
_receipts = OrderedDict()
_receipt_lock = RLock()


def _key(mid):
    from access import identity

    actor = identity()
    return actor.uid, actor.device, mid


def remember(mid, reason, t):
    with _receipt_lock:
        _receipts[_key(mid)] = (reason, t + 300)
        while len(_receipts) > 4096:
            _receipts.popitem(last=False)
        return suppressed(mid, t)


def suppressed(mid, t):
    key = _key(mid)
    with _receipt_lock:
        if key in _receipts:
            reason, until = _receipts[key]
            if until > t:
                return dict(
                    id=mid, status="suppressed", delivery=reason, answer=None, expires_at=None
                )
            _receipts.pop(key, None)
    return None
