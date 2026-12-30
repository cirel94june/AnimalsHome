"""Internal admission ledger for future TG shared-model execution.

No network, SDK invocation or HTTP endpoints. Only a trusted owner caller may
set a policy; only a trusted server caller may claim/finish a request after
authenticating the actor and checking the selected route. Limits are admission
limits, not a guarantee of upstream billing or measured token usage.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import re
import errno
import fcntl
import os
import stat
import secrets
import sqlite3
import time
from pathlib import Path

import config
import tg_shared_library as library

DB = config.DATA_DIR / "tg_shared_budget.db"
MAX_RECORDS = 100_000
GLOBAL_RUNNING = 3
MAX_HOUR = 600
MAX_DAY = 6000
MAX_INPUT_BYTES = 256 * 1024
MAX_OUTPUT_TOKENS = 8192
ID = re.compile(r"[A-Za-z0-9_.:-]{8,120}", re.ASCII)
REV = re.compile(r"[0-9a-f]{32}", re.ASCII)
OUTCOMES = ("completed", "failed", "cancelled", "timeout", "not_sent")


class Refused(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _actor(actor):
    if actor not in library.ACTORS:
        raise Refused("invalid_actor")


def _int(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise Refused("invalid_limit")
    return value


def _revision(value, *, empty=False):
    if not isinstance(value, str) or not (REV.fullmatch(value) or (empty and value == "")):
        raise Refused("invalid_revision")


def _connect(write=False):
    path = Path(DB)
    if not write and not path.exists():
        return None
    if write:
        conn = sqlite3.connect(path, timeout=3)
    else:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    if write:
        try:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS policies (
                actor TEXT PRIMARY KEY, model_key TEXT NOT NULL,
                grant_revision TEXT NOT NULL, revision TEXT NOT NULL,
                enabled INTEGER NOT NULL, hourly INTEGER NOT NULL,
                daily INTEGER NOT NULL, input_bytes INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS calls (
                actor TEXT NOT NULL, request_id TEXT NOT NULL,
                model_key TEXT NOT NULL, grant_revision TEXT NOT NULL,
                policy_revision TEXT NOT NULL, admitted_at INTEGER NOT NULL,
                input_bytes INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                status TEXT NOT NULL, handle TEXT NOT NULL,
                finished_at INTEGER, PRIMARY KEY(actor, request_id)
            );
            CREATE INDEX IF NOT EXISTS calls_actor_time ON calls(actor, admitted_at);
            CREATE INDEX IF NOT EXISTS calls_running ON calls(status, actor);
            """)
        except BaseException:
            conn.close()
            raise
    return conn


@dataclass
class _ExecutionLease:
    actor: str
    path: Path
    fd: int | None
    prefix: str = field(repr=False)


def _lease_path(actor):
    return Path(DB).with_name(Path(DB).name + ".lease-" + actor)


def _lease_identity(fd, path):
    try:
        opened = os.fstat(fd)
        current = path.stat(follow_symlinks=False)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or opened.st_uid != os.geteuid() or opened.st_mode & 0o077
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
            raise Refused("lease_unavailable")
        return opened
    except OSError:
        raise Refused("lease_unavailable") from None


def _lease_prefix(fd, path, *, initialize=False):
    st = _lease_identity(fd, path)
    marker = os.pread(fd,65,0)
    if not marker and initialize:
        marker = secrets.token_hex(32).encode("ascii")
        if os.pwrite(fd,marker,0) != len(marker):
            raise Refused("lease_unavailable")
        os.fsync(fd)
    if not re.fullmatch(rb"[0-9a-f]{64}", marker):
        raise Refused("lease_unavailable")
    return f"lease-v1:{st.st_dev:x}:{st.st_ino:x}:{marker.decode('ascii')}:"


def _verify_lease(lease, actor):
    if (not isinstance(lease, _ExecutionLease) or lease.actor != actor
            or lease.fd is None or lease.path != _lease_path(actor)):
        raise Refused("lease_unavailable")
    try:
        if lease.prefix != _lease_prefix(lease.fd, lease.path):
            raise Refused("lease_unavailable")
    except OSError:
        raise Refused("lease_unavailable") from None


def _recover_stranded(lease):
    # Exclusive lock on this persistent identity proves no cooperating
    # local executor still holds it. Never expire old/unmarked records,
    # or records tied to a replaced lock identity, on a timer.
    _verify_lease(lease, lease.actor)
    if not Path(DB).exists():
        return
    with closing(_connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _verify_lease(lease, lease.actor)
        conn.execute(
            "UPDATE calls SET status=CASE status WHEN 'reserved' THEN 'not_sent' "
            "ELSE 'uncertain' END, finished_at=? WHERE actor=? "
            "AND status IN ('reserved','running') AND substr(handle,1,?)=?",
            (int(time.time()),lease.actor,len(lease.prefix),lease.prefix))


@contextmanager
def execution_lease(actor):
    """Linux local-filesystem per-actor execution lock.

    Hold from before reservation through transport shutdown and receipt
    persistence. Lock files are persistent and must not be deleted, copied,
    replaced or restored with the application running. All new executors
    cooperate; legacy ledger rows deliberately remain fail-closed.
    A freed slot is not proof the remote provider stopped or did not bill.
    """
    _actor(actor)
    path = _lease_path(actor)
    fd = None
    lease = None
    try:
        try:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC |
                         os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            _lease_identity(fd,path)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (errno.EAGAIN,errno.EACCES):
                    raise Refused("actor_busy") from None
                raise
            lease = _ExecutionLease(actor,path,fd,_lease_prefix(fd,path,initialize=True))
        except OSError:
            raise Refused("lease_unavailable") from None
        _recover_stranded(lease)
        yield lease
    finally:
        if lease is not None:
            lease.fd = None
        if fd is not None:
            os.close(fd)


def _policy(conn, actor):
    return conn.execute("SELECT * FROM policies WHERE actor=?", (actor,)).fetchone()


def _authorize(actor, model_key, grant_revision):
    try:
        auth = library.resolve(actor, model_key)
    except library.Refused:
        raise Refused("grant_missing_or_changed") from None
    if auth.revision != grant_revision:
        raise Refused("grant_missing_or_changed")
    return auth


def policy(actor):
    """Owner projection. No creation on read; no secrets."""
    _actor(actor)
    conn = _connect()
    if conn is None:
        return None
    with closing(conn):
        row = _policy(conn, actor)
        return dict(row) if row else None


def set_policy(actor, model_key, grant_revision, expected, *, hourly, daily,
               input_bytes, output_tokens):
    """Internal owner-only action. No enabled-by-default policy.
    A policy binds one exact granted model; changing it needs CAS.
    All prior admissions for this actor still count, even after switching.
    """
    return _set_policy(actor,model_key,grant_revision,expected,hourly=hourly,
                       daily=daily,input_bytes=input_bytes,output_tokens=output_tokens,
                       authorize=_authorize,sdk=False)


def _set_policy(actor,model_key,grant_revision,expected,*,hourly,daily,
                input_bytes,output_tokens,authorize,sdk):
    # Trusted internal adapter only. Zero is a sentinel for SDK: NOT a
    # promised output cap, and not valid on the ordinary relay path.
    _actor(actor)
    _revision(grant_revision)
    _revision(expected, empty=True)
    hourly = _int(hourly, 1, MAX_HOUR)
    daily = _int(daily, hourly, MAX_DAY)
    input_bytes = _int(input_bytes, 1, MAX_INPUT_BYTES)
    output_tokens = _int(output_tokens, 0 if sdk else 1, 0 if sdk else MAX_OUTPUT_TOKENS)
    auth = authorize(actor, model_key, grant_revision)
    with closing(_connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _policy(conn, actor)
        if (row["revision"] if row else "") != expected:
            raise Refused("policy_changed")
        if authorize(actor, model_key, grant_revision) != auth:
            raise Refused("grant_missing_or_changed")
        revision = secrets.token_hex(16)
        conn.execute("INSERT OR REPLACE INTO policies VALUES (?,?,?,?,?,?,?,?,?)",
                     (actor, model_key, grant_revision, revision, 1, hourly,
                      daily, input_bytes, output_tokens))
    return revision


def pause(actor, expected):
    _actor(actor)
    _revision(expected, empty=True)
    if not Path(DB).exists():
        if expected != "":
            raise Refused("policy_changed")
        return ""
    with closing(_connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _policy(conn, actor)
        if (row["revision"] if row else "") != expected:
            raise Refused("policy_changed")
        if not row:
            return ""
        revision = secrets.token_hex(16)
        conn.execute("UPDATE policies SET enabled=0,revision=? WHERE actor=?",
                     (revision, actor))
        return revision


@dataclass(frozen=True)
class Admission:
    actor: str
    request_id: str
    policy_revision: str
    authorization: library.AuthorizedModel = field(repr=False)
    input_bytes: int
    output_tokens: int
    handle: str = field(repr=False)


def _check_policy(row, model_key, grant_revision, revision):
    if not row or not row["enabled"]:
        raise Refused("policy_disabled")
    if row["revision"] != revision or row["model_key"] != model_key or row["grant_revision"] != grant_revision:
        raise Refused("policy_changed")


def claim(actor, request_id, model_key, grant_revision, policy_revision, *,
          input_bytes, output_tokens, lease=None):
    """Reserve one attempt transactionally, including failures and cancellations.
    input_bytes must be measured server-side from the bounded final payload;
    output_tokens must be enforced by the actual future dispatch adapter.
    Never retry a claimed ID, even after restart or uncertain network failure.
    """
    return _claim(actor,request_id,model_key,grant_revision,policy_revision,
                  input_bytes=input_bytes,output_tokens=output_tokens,lease=lease,
                  authorize=_authorize,sdk=False)


def _claim(actor,request_id,model_key,grant_revision,policy_revision,*,
           input_bytes,output_tokens,lease,authorize,sdk):
    _actor(actor)
    if sdk or lease is not None:
        _verify_lease(lease,actor)
    if not isinstance(request_id, str) or not ID.fullmatch(request_id):
        raise Refused("invalid_request_id")
    _revision(grant_revision)
    _revision(policy_revision)
    input_bytes = _int(input_bytes, 1, MAX_INPUT_BYTES)
    output_tokens = _int(output_tokens,0 if sdk else 1,0 if sdk else MAX_OUTPUT_TOKENS)
    auth = authorize(actor, model_key, grant_revision)
    if not Path(DB).exists():
        raise Refused("policy_disabled")
    with closing(_connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM calls WHERE actor=? AND request_id=?",
                        (actor, request_id)).fetchone():
            raise Refused("duplicate_request")
        row = _policy(conn, actor)
        _check_policy(row, model_key, grant_revision, policy_revision)
        if (row["output_tokens"]==0)!=sdk:
            raise Refused("execution_kind_mismatch")
        if input_bytes > row["input_bytes"] or output_tokens > row["output_tokens"]:
            raise Refused("request_limit")
        if authorize(actor, model_key, grant_revision) != auth:
            raise Refused("grant_missing_or_changed")
        if conn.execute("SELECT 1 FROM calls WHERE actor=? AND status IN ('reserved','running')",
                        (actor,)).fetchone():
            raise Refused("actor_busy")
        if conn.execute("SELECT COUNT(*) FROM calls WHERE status IN ('reserved','running')").fetchone()[0] >= GLOBAL_RUNNING:
            raise Refused("global_busy")
        now = int(time.time())
        for seconds, cap in ((3600,row["hourly"]), (86400,row["daily"])):
            # Count future timestamps too if the wall clock moved backwards.
            if conn.execute("SELECT COUNT(*) FROM calls WHERE actor=? AND admitted_at>?",
                            (actor, now-seconds)).fetchone()[0] >= cap:
                raise Refused("rate_limit")
        # No automatic deletion: old IDs remain rejected. Fail closed at cap.
        if conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] >= MAX_RECORDS:
            raise Refused("ledger_full")
        if lease is not None:
            _verify_lease(lease,actor)
        # Relay recovery must not reclaim a possibly live external SDK unit.
        # Its reserved/running row remains fail closed after worker death.
        handle = ("sdk-v1:" if sdk else "") + (lease.prefix if lease is not None else "") + secrets.token_hex(32)
        conn.execute("INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                     (actor, request_id, model_key, grant_revision, policy_revision,
                      now, input_bytes, output_tokens, "reserved", handle))
    return Admission(actor, request_id, policy_revision, auth, input_bytes, output_tokens, handle)


def _call(conn, admission):
    row = conn.execute("SELECT * FROM calls WHERE actor=? AND request_id=?",
                       (admission.actor, admission.request_id)).fetchone()
    if not row or row["handle"] != admission.handle:
        raise Refused("invalid_admission")
    return row


def begin(admission):
    """One-use dispatch gate. A trusted adapter must call immediately before
    dispatch using the frozen snapshot, not resolve a default route.
    Never replay a running admission. No network is performed here.
    """
    if admission.output_tokens==0 or admission.handle.startswith("sdk-v1:"):
        raise Refused("execution_kind_mismatch")
    return _check_admission(admission, recheck=library.recheck, transition=True)


def _check_admission(admission,*,recheck,transition):
    auth = admission.authorization
    if auth.actor != admission.actor:
        raise Refused("invalid_admission")
    with closing(_connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _call(conn, admission)
        if row["status"] != "reserved":
            raise Refused("already_started")
        if (row["model_key"],row["grant_revision"],row["policy_revision"],
                row["input_bytes"],row["output_tokens"]) != (
                auth.model_key,auth.revision,admission.policy_revision,
                admission.input_bytes,admission.output_tokens):
            raise Refused("invalid_admission")
        _check_policy(_policy(conn, admission.actor),auth.model_key,
                      auth.revision,admission.policy_revision)
        try:
            recheck(auth)
        except library.Refused:
            raise Refused("grant_missing_or_changed") from None
        if transition:
            conn.execute("UPDATE calls SET status='running' WHERE actor=? AND request_id=?",
                         (admission.actor,admission.request_id))
    return auth


def finish(admission, outcome):
    """Record a terminal state without refunding an admission. No raw error,
    prompt, response, URL or key is stored. Only the original handle can finish.
    """
    if admission.output_tokens==0 or admission.handle.startswith("sdk-v1:"):
        raise Refused("execution_kind_mismatch")
    if outcome not in OUTCOMES:
        raise Refused("invalid_outcome")
    with closing(_connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _call(conn, admission)
        if row["status"] not in ("reserved","running"):
            return False
        if row["status"] == "reserved" and outcome != "not_sent":
            raise Refused("not_started")
        if row["status"] == "running" and outcome == "not_sent":
            raise Refused("already_started")
        conn.execute("UPDATE calls SET status=?,finished_at=? WHERE actor=? AND request_id=?",
                     (outcome,int(time.time()),admission.actor,admission.request_id))
        return True


def recent(actor, limit=30):
    """Owner-only status projection. No time-based recovery or refund.
    Only a cooperating execution lease may close its own stranded records.
    Legacy or different-identity records remain busy until verified recovery.
    """
    _actor(actor)
    limit = _int(limit,1,100)
    conn = _connect()
    if conn is None:
        return []
    with closing(conn):
        return [dict(row) for row in conn.execute(
            "SELECT request_id,model_key,admitted_at,input_bytes,output_tokens,status,finished_at "
            "FROM calls WHERE actor=? ORDER BY admitted_at DESC,rowid DESC LIMIT ?",(actor,limit))]

def current_receipt(actor, model_key, grant_revision, policy_revision):
    """Last admission for the exact current selection, not a delivery ACK.
    Old successful calls must never imply that a changed route is working.
    """
    _actor(actor)
    conn=_connect()
    if conn is None:
        return None
    with closing(conn):
        row=conn.execute(
            "SELECT status,admitted_at,finished_at FROM calls WHERE actor=? AND model_key=? "
            "AND grant_revision=? AND policy_revision=? ORDER BY admitted_at DESC,rowid DESC LIMIT 1",
            (actor,model_key,grant_revision,policy_revision)).fetchone()
        return dict(row) if row else None
