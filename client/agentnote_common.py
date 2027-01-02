"""Configuration and authenticated HTTP helpers shared by the local clients."""

import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import sqlite3
import ssl
import stat
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit


class AgentNoteError(RuntimeError):
    """Displayable failure. Never include tokens, response bodies or user content."""


def config_file():
    # The original per-user installer registered this exact runtime directory.
    # Keep its credential isolated even when another client is installed.
    legacy = Path.home() / ".local" / "share" / "agentnote-school"
    name = (
        "agentnote-school" if Path(__file__).resolve().parent == legacy.resolve() else "agentnote"
    )
    return Path.home() / ".config" / name / "client.json"


def origin(value):
    """Accept only canonical HTTPS origins or local development over HTTP."""
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isprintable()
        or any(c in value for c in " \\?#%@")
    ):
        raise ValueError
    parts = urlsplit(value)
    host = parts.hostname
    if (
        not host
        or len(host) > 253
        or parts.path not in ("", "/")
        or parts.netloc.endswith(":")
        or parts.port == 0
    ):
        raise ValueError
    if ":" in host:
        formatted = "[" + str(ipaddress.IPv6Address(host)) + "]"
    elif re.fullmatch(r"[0-9.]+", host):
        formatted = str(ipaddress.IPv4Address(host))
    else:
        if not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        ):
            raise ValueError
        formatted = host
    if parts.scheme != "https" and not (
        parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")
    ):
        raise ValueError
    port = f":{parts.port}" if parts.port is not None else ""
    if parts.netloc.lower() != formatted + port:
        raise ValueError
    return f"{parts.scheme}://{formatted}{port}"


def validate(cfg):
    url = origin(cfg["url"])
    token, source = cfg["token"], cfg["source"].strip()
    if not re.fullmatch(r"an_agent_[A-Za-z0-9_-]{43}", token):
        raise ValueError
    if not 1 <= len(source) <= 40 or not source.isprintable():
        raise ValueError
    return url, token, source


def read_owned(path, *, private=False):
    """Refuse links and special files. Preserve FileNotFoundError for the installer."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as fp:
        info = os.fstat(fp.fileno())
        permissions = stat.S_IMODE(info.st_mode)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or permissions & 0o022
            or (private and permissions != 0o600)
            or info.st_size > (8192 if private else 8 * 1024**2)
        ):
            raise AgentNoteError(f"请检查文件类型、大小、归属及权限（建议 600） {path}")
        return fp.read()


def configuration():
    try:
        return validate(json.loads(read_owned(config_file(), private=True)))
    except (AttributeError, KeyError, ValueError, OSError, TypeError):
        raise AgentNoteError("请先运行 client/manage.py configure 配置发送端。") from None


_connection = ContextVar("agentnote_http", default=None)


def new_connection(url):
    # HTTP(S)Connection ignores proxy environment variables and does not redirect.
    parts = urlsplit(origin(url))
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(
            parts.hostname, parts.port, timeout=4, context=ssl.create_default_context()
        )
    else:
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=4)
    return conn


@contextmanager
def keep_alive(url):
    """Reuse one origin-bound HTTPS connection across the policy, chunks and final receipt."""
    conn = new_connection(url)
    scope = _connection.set((url, conn))
    try:
        yield
    finally:
        _connection.reset(scope)
        conn.close()


def api(url, path, token=None, payload=None):
    active = _connection.get()
    reuse = active and active[0] == url
    conn = active[1] if reuse else new_connection(url)
    try:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn.request("POST" if body else "GET", path, body, headers)
        res = conn.getresponse()
        data = res.read(32769)
        if len(data) > 32768 or not 200 <= res.status < 300:
            return res.status, {}
        parsed = json.loads(data)
        if not isinstance(parsed, dict):
            raise AgentNoteError("服务返回格式错误。")
        return res.status, parsed
    finally:
        if not reuse:
            conn.close()


# These records live next to (not in) client.json. Rotating credentials must never transfer
# a project grant or a local Codex thread binding to a different AgentNote account.
def profile_id(cfg):
    return hashlib.sha256(json.dumps(cfg).encode()).hexdigest()


@contextmanager
def mobile_db(create=False):
    base = config_file().parent
    path = base / "mobile.sqlite3"
    info = base.lstat()
    if not (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077):
        raise AgentNoteError("请检查发送端配置目录，须为本人独占的 700 目录。")
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    try:
        info = os.fstat(fd)
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
        ):
            raise AgentNoteError("请核对手机会话记录的文件归属及 600 权限。")
    finally:
        os.close(fd)
    db = sqlite3.connect(path, timeout=2)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
            if create:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS projects (
                        scope TEXT PRIMARY KEY, profile TEXT NOT NULL, cwd TEXT NOT NULL,
                        project TEXT NOT NULL, reply INTEGER NOT NULL, steer INTEGER NOT NULL,
                        UNIQUE(profile,cwd), UNIQUE(profile,project));
                    CREATE TABLE IF NOT EXISTS bindings (
                        session TEXT PRIMARY KEY,
                        scope TEXT REFERENCES projects(scope) ON DELETE CASCADE,
                        thread TEXT NOT NULL, turn TEXT NOT NULL, mid TEXT NOT NULL,
                        updated INTEGER NOT NULL);
                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY, session TEXT NOT NULL, turn TEXT, started INTEGER NOT NULL);
                    CREATE INDEX IF NOT EXISTS by_turn ON runs(session,turn);
                """)
            # Only failed desktop notifications can carry a temporary answer.
            # An old grant cannot survive project deletion or reauthorization.
            db.execute("""CREATE TABLE IF NOT EXISTS notice_outbox (
                profile TEXT NOT NULL, mid TEXT NOT NULL,
                scope TEXT REFERENCES projects(scope) ON DELETE CASCADE,
                session TEXT, thread TEXT, turn TEXT, stamp INTEGER NOT NULL,
                retry_at INTEGER, attempts INTEGER NOT NULL DEFAULT 0, answer TEXT,
                PRIMARY KEY(profile,mid))""")
            expired = (int(time.time()) - 600,)
            if db.execute("SELECT 1 FROM notice_outbox WHERE stamp<=? LIMIT 1", expired).fetchone():
                db.execute("DELETE FROM notice_outbox WHERE stamp<=?", expired)
                db.commit()
            # Keep the v0.4 six-column INSERT valid across rollback. An absent grant
            # never enables inheritance. The key is bound to a single grant generation.
            db.execute("""CREATE TABLE IF NOT EXISTS inherited_grants (
                scope TEXT PRIMARY KEY REFERENCES projects(scope) ON DELETE CASCADE,
                project_key TEXT NOT NULL)""")
            # Interrupts require independent consent and a project key.
            db.execute("""CREATE TABLE IF NOT EXISTS interrupt_grants (
                scope TEXT PRIMARY KEY REFERENCES inherited_grants(scope) ON DELETE CASCADE,
                interrupt_epoch TEXT UNIQUE NOT NULL)""")
            # A separate opt-in. An off/on cycle cannot approve an older request.
            db.execute("""CREATE TABLE IF NOT EXISTS approval_grants (
                scope TEXT PRIMARY KEY REFERENCES projects(scope) ON DELETE CASCADE,
                approval_epoch TEXT UNIQUE NOT NULL)""")
            # Permanent command rules require a separate grant tied to the
            # particular approval generation the operator reviewed.
            db.execute("""CREATE TABLE IF NOT EXISTS prefix_grants (
                scope TEXT PRIMARY KEY REFERENCES approval_grants(scope) ON DELETE CASCADE,
                approval_epoch TEXT NOT NULL, prefix_epoch TEXT UNIQUE NOT NULL)""")
            # Prompt sharing is independent of write / reply permissions. An
            # off-on cycle mints a new grant, so an in-flight hook cannot reuse it.
            db.execute("""CREATE TABLE IF NOT EXISTS prompt_grants (
                scope TEXT PRIMARY KEY REFERENCES projects(scope) ON DELETE CASCADE,
                epoch TEXT UNIQUE NOT NULL)""")
            # Reading saved turns never requires, creates or extends a reply binding.
            db.execute("""CREATE TABLE IF NOT EXISTS history_grants (
                scope TEXT PRIMARY KEY REFERENCES projects(scope) ON DELETE CASCADE,
                history_epoch TEXT UNIQUE NOT NULL)""")
            # Only fingerprints of links from delivered answers. No file content,
            # names, arbitrary filesystem requests or additional reply bindings.
            db.execute("""CREATE TABLE IF NOT EXISTS media_grants (
                scope TEXT PRIMARY KEY REFERENCES projects(scope) ON DELETE CASCADE,
                media_epoch TEXT UNIQUE NOT NULL)""")
            # File-manager capabilities are independent of the legacy attachment grant.
            db.execute("""CREATE TABLE IF NOT EXISTS file_grants (
                scope TEXT PRIMARY KEY REFERENCES projects(scope) ON DELETE CASCADE,
                epoch TEXT UNIQUE NOT NULL, node TEXT NOT NULL, roots TEXT NOT NULL,
                upload TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS file_peers (
                peer TEXT PRIMARY KEY, epoch TEXT NOT NULL REFERENCES file_grants(epoch)
                ON DELETE CASCADE, secret TEXT NOT NULL, phone TEXT NOT NULL DEFAULT '',
                stamp INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS file_receipts (
                peer TEXT NOT NULL REFERENCES file_peers(peer) ON DELETE CASCADE,
                nonce TEXT NOT NULL, stamp INTEGER NOT NULL, PRIMARY KEY(peer,nonce))""")
            db.execute("CREATE INDEX IF NOT EXISTS file_receipt_age ON file_receipts(stamp)")
            # Local-only opaque handles and directory identities. Changing a grant
            # invalidates cached links, upload receipts and its local audit trail.
            db.execute("""CREATE TABLE IF NOT EXISTS file_roots (
                epoch TEXT NOT NULL REFERENCES file_grants(epoch) ON DELETE CASCADE,
                path TEXT NOT NULL, identity TEXT NOT NULL, PRIMARY KEY(epoch,path))""")
            db.execute("""CREATE TABLE IF NOT EXISTS file_handles (
                epoch TEXT NOT NULL REFERENCES file_grants(epoch) ON DELETE CASCADE,
                handle TEXT NOT NULL, path TEXT NOT NULL, stamp INTEGER NOT NULL,
                PRIMARY KEY(epoch,handle), UNIQUE(epoch,path))""")
            db.execute("CREATE INDEX IF NOT EXISTS file_handle_age ON file_handles(epoch,stamp)")
            db.execute("""CREATE TABLE IF NOT EXISTS file_writes (
                epoch TEXT NOT NULL REFERENCES file_grants(epoch) ON DELETE CASCADE,
                request TEXT NOT NULL, stamp INTEGER NOT NULL, size INTEGER NOT NULL,
                digest TEXT NOT NULL, path TEXT NOT NULL, version TEXT NOT NULL,
                PRIMARY KEY(epoch,request))""")
            db.execute("""CREATE TABLE IF NOT EXISTS file_audit (
                epoch TEXT NOT NULL REFERENCES file_grants(epoch) ON DELETE CASCADE,
                stamp INTEGER NOT NULL, peer TEXT NOT NULL, op TEXT NOT NULL,
                ok INTEGER NOT NULL, name TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS file_audit_age ON file_audit(epoch,stamp)")
            db.execute("""CREATE TABLE IF NOT EXISTS media_refs (
                media_epoch TEXT REFERENCES media_grants(media_epoch) ON DELETE CASCADE,
                mid TEXT NOT NULL, session TEXT NOT NULL, fingerprint TEXT NOT NULL,
                stamp INTEGER NOT NULL, PRIMARY KEY(media_epoch,mid,session,fingerprint))""")
            db.execute("CREATE INDEX IF NOT EXISTS media_age ON media_refs(stamp)")
            # Changing this opt-in must not invalidate a live reply or history binding.
            db.execute("""CREATE TABLE IF NOT EXISTS progress_grants (
                scope TEXT PRIMARY KEY REFERENCES projects(scope) ON DELETE CASCADE)""")
            db.execute("""CREATE TABLE IF NOT EXISTS progress_runs (
                scope TEXT REFERENCES progress_grants(scope) ON DELETE CASCADE,
                session TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL,
                PRIMARY KEY(scope,session,kind))""")
            # Send one final empty advertisement even after the last project is removed.
            db.execute("""CREATE TABLE IF NOT EXISTS history_advertised (
                profile TEXT PRIMARY KEY)""")
            # An existing reply grant never authorizes starting a thread. Each
            # change of access invalidates pending requests from the old grant.
            db.execute("""CREATE TABLE IF NOT EXISTS create_grants (
                scope TEXT PRIMARY KEY REFERENCES projects(scope) ON DELETE CASCADE,
                create_epoch TEXT UNIQUE NOT NULL,
                access TEXT NOT NULL CHECK (access IN ('readonly', 'workspace')))""")
            # Cold resume is node-bound and independent of creating a thread or
            # reading history. Its epoch changes even across a quick off/on.
            db.execute("""CREATE TABLE IF NOT EXISTS resume_grants (
                scope TEXT PRIMARY KEY REFERENCES projects(scope) ON DELETE CASCADE,
                resume_epoch TEXT UNIQUE NOT NULL, resume_node TEXT NOT NULL,
                resume_access TEXT NOT NULL CHECK (resume_access IN ('readonly','workspace')))""")
            # A rejected or interrupted resume can leave the thread loaded.
            # Keep enforcing its original cap on retries of the same parent.
            db.execute("""CREATE TABLE IF NOT EXISTS resume_checks (
                session TEXT PRIMARY KEY, scope TEXT NOT NULL REFERENCES projects(scope) ON DELETE CASCADE,
                parent TEXT NOT NULL, epoch TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS create_advertised (
                profile TEXT PRIMARY KEY)""")
            db.execute("""CREATE TABLE IF NOT EXISTS prompt_turns (
                epoch TEXT REFERENCES prompt_grants(epoch) ON DELETE CASCADE,
                session TEXT, turn TEXT, stamp INTEGER NOT NULL,
                prompt TEXT, truncated INTEGER, PRIMARY KEY(epoch,session,turn))""")
            # Only local identifiers. Neither queue can authorize a turn/start.
            # Keep the four-column runs tombstone table usable after rollback.
            db.execute("""CREATE TABLE IF NOT EXISTS tracking (
                id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
                scope TEXT NOT NULL REFERENCES projects(scope) ON DELETE CASCADE,
                parent TEXT NOT NULL)""")
            # Private, node-scoped wakeups only. Never persist a command,
            # RPC request id, proof, or any decision.
            db.execute("""CREATE TABLE IF NOT EXISTS approval_listeners (
                profile TEXT, node TEXT, stamp INTEGER NOT NULL, PRIMARY KEY(profile,node))""")
            db.execute("""CREATE TABLE IF NOT EXISTS approval_signals (
                scope TEXT REFERENCES projects(scope) ON DELETE CASCADE,
                node TEXT, thread TEXT, turn TEXT, stamp INTEGER NOT NULL,
                PRIMARY KEY(scope,node,thread,turn))""")
            # Pending fingerprints are never usable by media requests. Only the
            # matching delivery receipt can promote them, under the original grant.
            db.execute("""CREATE TABLE IF NOT EXISTS pending_media (
                id TEXT REFERENCES tracking(id) ON DELETE CASCADE,
                media_epoch TEXT REFERENCES media_grants(media_epoch) ON DELETE CASCADE,
                mid TEXT NOT NULL, session TEXT NOT NULL, fingerprint TEXT NOT NULL,
                stamp INTEGER NOT NULL, PRIMARY KEY(id,fingerprint))""")
            # A pre-v0.9.2 cloud does not mark a repeated, superseded Stop stale.
            db.execute("""CREATE TABLE IF NOT EXISTS delivered_turns (
                scope TEXT REFERENCES projects(scope) ON DELETE CASCADE,
                session TEXT NOT NULL, mid TEXT NOT NULL, stamp INTEGER NOT NULL,
                PRIMARY KEY(scope,session,mid))""")
            db.execute("CREATE INDEX IF NOT EXISTS delivered_age ON delivered_turns(stamp)")
            # File hints are local to the node. Promote only after the exact
            # synchronized answer is accepted. Grant rotation invalidates both.
            db.execute("""CREATE TABLE IF NOT EXISTS file_turns (
                epoch TEXT NOT NULL REFERENCES file_grants(epoch) ON DELETE CASCADE,
                mid TEXT NOT NULL, session TEXT NOT NULL, thread TEXT NOT NULL, turn TEXT NOT NULL,
                stamp INTEGER NOT NULL, hints TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
                outputs TEXT, PRIMARY KEY(epoch,mid))""")
            db.execute("CREATE INDEX IF NOT EXISTS file_turn_stamp ON file_turns(stamp)")
            db.execute("""CREATE TABLE IF NOT EXISTS file_drafts (
                id TEXT PRIMARY KEY, peer TEXT NOT NULL REFERENCES file_peers(peer) ON DELETE CASCADE,
                parent TEXT NOT NULL, body TEXT NOT NULL, refs TEXT NOT NULL, stamp INTEGER NOT NULL)""")
            # Only the exact existing binding may advance after an explicit
            # recovery. Revoking history cancels any outstanding receipt.
            db.execute("""CREATE TABLE IF NOT EXISTS recovery_receipts (
                id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
                scope TEXT NOT NULL REFERENCES history_grants(scope) ON DELETE CASCADE,
                session TEXT NOT NULL REFERENCES bindings(session) ON DELETE CASCADE,
                parent TEXT NOT NULL, prior_turn TEXT NOT NULL, turn TEXT NOT NULL)""")
            # A separate, explicit connection request can have a receipt before
            # the first binding exists. Never make a provisional anchor claimable.
            db.execute("""CREATE TABLE IF NOT EXISTS connection_receipts (
                id TEXT PRIMARY KEY, scope TEXT NOT NULL REFERENCES history_grants(scope) ON DELETE CASCADE,
                session TEXT NOT NULL UNIQUE, thread TEXT NOT NULL, turn TEXT NOT NULL,
                prior TEXT, generation TEXT NOT NULL, stamp INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS desktop_runs (
                session TEXT PRIMARY KEY, scope TEXT NOT NULL REFERENCES projects(scope) ON DELETE CASCADE,
                thread TEXT NOT NULL, turn TEXT NOT NULL, mid TEXT NOT NULL, started INTEGER NOT NULL)""")
            # Authorizing steers for phone jobs never grants desktop control.
            db.execute("""CREATE TABLE IF NOT EXISTS desktop_steer_grants (
                scope TEXT PRIMARY KEY REFERENCES inherited_grants(scope) ON DELETE CASCADE,
                desktop_steer_epoch TEXT NOT NULL)""")
            # Only explicit live links can supply the missing desktop Stop.
            # Invalidate a watch if a later Hook replaces its exact turn.
            db.execute("""CREATE TABLE IF NOT EXISTS live_watches (
                session TEXT PRIMARY KEY REFERENCES desktop_runs(session) ON DELETE CASCADE,
                scope TEXT NOT NULL, turn TEXT NOT NULL, history_epoch TEXT NOT NULL)""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS forget_live_watch
                AFTER UPDATE OF turn ON desktop_runs WHEN NEW.turn!=OLD.turn
                BEGIN DELETE FROM live_watches WHERE session=OLD.session; END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS revoke_live_watch
                BEFORE DELETE ON history_grants BEGIN
                DELETE FROM desktop_runs WHERE session IN
                    (SELECT session FROM live_watches WHERE scope=OLD.scope);
                END""")
            stale = (int(time.time()) - 3600,)
            if db.execute("SELECT 1 FROM prompt_turns WHERE stamp<=? LIMIT 1", stale).fetchone():
                db.execute("DELETE FROM prompt_turns WHERE stamp<=?", stale)
                db.commit()
            yield db
    finally:
        db.close()


PROJECTS = """SELECT p.*, i.project_key, g.epoch, h.history_epoch FROM projects p
              LEFT JOIN inherited_grants i USING(scope)
              LEFT JOIN prompt_grants g USING(scope)
              LEFT JOIN history_grants h USING(scope) WHERE profile=?"""


def project_row(db, profile, cwd):
    return db.execute(PROJECTS + " AND cwd=?", (profile, cwd)).fetchone()


def management_rows(db, profile, cwd=None):
    """Take a consistent snapshot for review and compare it again before saving."""
    return db.execute(
        f"""SELECT p.*, r.scope AS progress, m.media_epoch, c.create_epoch, c.access,
            d.desktop_steer_epoch, a.resume_epoch, a.resume_node, a.resume_access, v.approval_epoch, f.prefix_epoch, x.interrupt_epoch,
            g.epoch AS file_epoch, g.node AS file_node, g.roots AS file_dirs, g.upload AS file_upload
            FROM ({PROJECTS} AND (? IS NULL OR cwd=?)) AS p
            LEFT JOIN progress_grants r USING(scope)
            LEFT JOIN media_grants m USING(scope)
            LEFT JOIN create_grants c USING(scope)
            LEFT JOIN resume_grants a USING(scope)
            LEFT JOIN approval_grants v USING(scope)
            LEFT JOIN desktop_steer_grants d USING(scope)
            LEFT JOIN file_grants g USING(scope)
            LEFT JOIN interrupt_grants x USING(scope)
            LEFT JOIN prefix_grants f ON f.scope=v.scope AND f.approval_epoch=v.approval_epoch
            ORDER BY p.project""",
        (profile, cwd, cwd),
    )


def management_row(db, profile, cwd):
    return management_rows(db, profile, cwd).fetchone()


def project_rows(db, profile, *, history=False):
    clause = " AND h.history_epoch IS NOT NULL" if history else ""
    return db.execute(PROJECTS + clause + " ORDER BY project", (profile,))


def permission_mode(project):
    return "inherit" if project["project_key"] is not None else "readonly"


def register_progress(db, scope, session, identifier, kind):
    # One opt-in per exact active turn. An off/on cycle deletes these rows, so
    # enabling the project later cannot collect an already running conversation.
    db.execute(
        """INSERT OR REPLACE INTO progress_runs
           SELECT scope,?,?,? FROM progress_grants WHERE scope=?""",
        (session, identifier, kind, scope),
    )


def grant(cfg, cwd):
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return None
    with mobile_db() as db:
        if db is None:
            return None
        return project_row(db, profile_id(cfg), str(Path(cwd).resolve(strict=True)))


def canonical_id(value):
    # Codex uses UUIDv7. Do not accept names, paths, options or implicit latest sessions.
    return isinstance(value, str) and bool(
        re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", value)
    )


def session_key(scope, thread):
    return hmac.digest(scope.encode("ascii"), thread.encode("ascii"), "sha256").hex()


def remember_turn(
    project, mid, thread, turn, *, replyable, job_id=None, retry=False, confirm_files=True
):
    """Atomically accept a fresh Stop and confirm its pending link fingerprints."""
    key = session_key(project["scope"], thread)
    now = int(time.time())
    with mobile_db() as db:
        if db is None:
            return False
        db.execute("BEGIN IMMEDIATE")
        if (
            retry
            and not db.execute(
                "SELECT 1 FROM notice_outbox WHERE scope=? AND session=? AND mid=?",
                (project["scope"], key, mid),
            ).fetchone()
        ):
            return False
        db.execute("DELETE FROM bindings WHERE updated<?", (now - 30 * 86400,))
        db.execute("DELETE FROM delivered_turns WHERE stamp<?", (now - 31 * 86400,))
        # Also remember bindings made by an older client before this upgrade.
        db.execute(
            """INSERT OR IGNORE INTO delivered_turns
               SELECT scope,session,mid,updated FROM bindings WHERE session=?""",
            (key,),
        )
        if db.execute(
            "SELECT 1 FROM delivered_turns WHERE scope=? AND session=? AND mid=?",
            (project["scope"], key, mid),
        ).fetchone():
            return False
        if job_id:
            if not db.execute(
                """SELECT 1 FROM tracking t JOIN bindings b ON b.scope=t.scope AND b.mid=t.parent
                   JOIN runs r ON r.id=t.id AND r.session=b.session
                   WHERE t.id=? AND b.session=? AND r.turn=?""",
                (job_id, key, turn),
            ).fetchone():
                return False
            db.execute("DELETE FROM media_refs WHERE stamp<=?", (now - 30 * 86400,))
            db.execute(
                """INSERT OR IGNORE INTO media_refs
                   SELECT media_epoch,mid,session,fingerprint,stamp FROM pending_media
                   WHERE id=? AND session=? AND mid=? AND stamp>?""",
                (job_id, key, mid, now - 30 * 86400),
            )
        if confirm_files:
            db.execute(
                """UPDATE file_turns SET confirmed=1 WHERE mid=? AND session=? AND turn=?
                    AND epoch IN (SELECT epoch FROM file_grants WHERE scope=?)""",
                (mid, key, turn, project["scope"]),
            )
        db.execute("DELETE FROM notice_outbox WHERE session=?", (key,))
        db.execute("DELETE FROM resume_checks WHERE session=? AND parent<>?", (key, mid))
        db.execute("DELETE FROM resume_checks WHERE session NOT IN (SELECT session FROM bindings)")
        db.execute("DELETE FROM runs WHERE started<?", (now - 31 * 86400,))
        if not replyable:
            db.execute("DELETE FROM bindings WHERE session=?", (key,))
            return True
        db.execute(
            """INSERT OR REPLACE INTO bindings(session,scope,thread,turn,mid,updated)
                   VALUES(?,?,?,?,?,?)""",
            (key, project["scope"], thread, turn, mid, now),
        )
        return True


def bindings(cfg, *, session=None):
    with mobile_db() as db:
        if db is None:
            return {}
        rows = db.execute(
            """SELECT * FROM bindings JOIN projects USING(scope)
                    LEFT JOIN inherited_grants USING(scope)
                    LEFT JOIN resume_grants USING(scope)
                    WHERE profile=? AND reply=1 AND updated>=?
                    AND (? IS NULL OR session=?)
                    ORDER BY updated DESC LIMIT 100""",
            (profile_id(cfg), int(time.time()) - 30 * 86400, session, session),
        )
        return {r["session"]: r for r in rows}
