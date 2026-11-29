"""TalentForge Global R0 API (FastAPI).

Scores come from stored answer keys + deterministic server logic. For descriptive
answers an AI-assisted hybrid draft is advisory only: every mark stays pending
until a human administrator approves or edits it."""
import os, io, re, json, time, uuid, base64, hmac, hashlib, secrets, sqlite3, zipfile, logging, asyncio, threading
from datetime import date
from pathlib import Path
from typing import Optional, List
from urllib.parse import urlparse

import httpx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token
from psycopg.errors import UniqueViolation
from fastapi import FastAPI, HTTPException, Header, Depends, UploadFile, File, Form, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field

import engine as E
import proctoring as PROCTOR
import identity as ID
import security as SEC
from content import TAXONOMY, JOB, QBYID

log = logging.getLogger("skillbridge")
DB_PATH = os.getenv("DB_PATH", "/data/skillbridge.db")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
COOLDOWN_HOURS = float(os.getenv("RETEST_COOLDOWN_HOURS", "0"))   # spec default is 14 days (336h); 0 for demos
MAX_ATTEMPTS_90D = int(os.getenv("MAX_ATTEMPTS_90D", "3"))
# Demo/test accounts whose *legacy* attempts run without a timer. Comma list from
# the environment, empty by default and ignored entirely in production.
UNLIMITED_EXAM_EMAILS = {
    e.strip().lower() for e in os.getenv("UNLIMITED_EXAM_EMAILS", "").split(",") if e.strip()
}
EVIDENCE_RETENTION_DAYS = max(1, min(90, int(os.getenv("EVIDENCE_RETENTION_DAYS", "30"))))
MAX_EVIDENCE_BYTES = 180 * 1024
EXPORT_EVIDENCE_MAX_BYTES = int(os.getenv("EXPORT_EVIDENCE_MAX_BYTES", str(8 * 1024 * 1024)))
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "claude-haiku-5-5")
CONSENT_VERSION = "r0-2"
ENVIRONMENT = (os.getenv("ENV") or os.getenv("ENVIRONMENT") or "development").strip().lower()
IS_PRODUCTION = ENVIRONMENT in {"production", "prod", "live"}
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", str(7 * 86400)))
MFA_REQUIRED_ROLES = {
    role.strip()
    for role in os.getenv("MFA_REQUIRED_ROLES", "admin,company_owner").split(",")
    if role.strip()
}


SECRET_KEY_PLACEHOLDER = "change-me-to-a-long-random-string"


def _production_secret_problem(value: Optional[str]) -> Optional[str]:
    """Why a SECRET_KEY is unacceptable in production, or None when it is fine."""
    value = (value or "").strip()
    if not value:
        return "SECRET_KEY is not set"
    if value == SECRET_KEY_PLACEHOLDER:
        return "SECRET_KEY still uses the .env.example placeholder"
    if len(value) < 32:
        return "SECRET_KEY must be at least 32 characters"
    return None


def _secret() -> str:
    if IS_PRODUCTION:
        problem = _production_secret_problem(os.getenv("SECRET_KEY"))
        if problem:
            # Tokens signed with a guessable or per-container key are forgeable
            # or silently invalidated on redeploy; refuse to start instead.
            raise RuntimeError(f"Refusing to start in production: {problem}")
    if os.getenv("SECRET_KEY"): return os.environ["SECRET_KEY"]
    p = Path(DB_PATH).parent / ".secret"
    try:
        if not p.exists(): p.write_text(secrets.token_hex(32))
        return p.read_text().strip()
    except OSError:
        return secrets.token_hex(32)


SECRET = _secret()

# ------------------------------------------------------------------ database
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE, name TEXT, salt TEXT, pw_hash TEXT, created REAL, google_sub TEXT);
CREATE TABLE IF NOT EXISTS consents(id INTEGER PRIMARY KEY, user_id INT, version TEXT, lang TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS profiles(user_id INTEGER PRIMARY KEY, redacted TEXT, redaction TEXT, extracted TEXT, source TEXT, confirmed TEXT);
CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, user_id INT, kind TEXT, seed INT, status TEXT, state TEXT, started DOUBLE PRECISION, finished DOUBLE PRECISION, result TEXT, appeal TEXT, session_id TEXT, last_event_seq INTEGER NOT NULL DEFAULT 0, last_heartbeat DOUBLE PRECISION, session_ip TEXT, session_ua TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, attempt_id TEXT, type TEXT, ts DOUBLE PRECISION, question_id TEXT, question_index INTEGER, seq INTEGER, client_ts DOUBLE PRECISION, metadata TEXT);
CREATE TABLE IF NOT EXISTS passports(id TEXT PRIMARY KEY, user_id INT, payload TEXT, signature TEXT, created REAL, revoked INT DEFAULT 0, source_attempt TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts REAL, actor INT, action TEXT, target TEXT);
CREATE TABLE IF NOT EXISTS user_roles(user_id INTEGER PRIMARY KEY, role TEXT NOT NULL DEFAULT 'candidate');
CREATE TABLE IF NOT EXISTS companies(id TEXT PRIMARY KEY, owner_user_id INTEGER UNIQUE NOT NULL, name TEXT NOT NULL, website TEXT, verified INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, company_id TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL, location TEXT NOT NULL DEFAULT 'Remote', employment_type TEXT NOT NULL DEFAULT 'Full-time', skills TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'draft', is_mock INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS applications(id TEXT PRIMARY KEY, job_id TEXT NOT NULL, candidate_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'submitted', results_shared INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, UNIQUE(job_id, candidate_id));
CREATE TABLE IF NOT EXISTS company_assessments(id TEXT PRIMARY KEY, company_id TEXT NOT NULL, job_id TEXT, title TEXT NOT NULL, requirements TEXT NOT NULL, questions TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'draft', created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS candidate_profiles(user_id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', email TEXT NOT NULL DEFAULT '', headline TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', linkedin TEXT NOT NULL DEFAULT '', github TEXT NOT NULL DEFAULT '', portfolio TEXT NOT NULL DEFAULT '', education TEXT NOT NULL DEFAULT '[]', experience TEXT NOT NULL DEFAULT '[]', projects TEXT NOT NULL DEFAULT '[]', skills TEXT NOT NULL DEFAULT '[]', certifications TEXT NOT NULL DEFAULT '[]', achievements TEXT NOT NULL DEFAULT '[]', languages TEXT NOT NULL DEFAULT '[]', profile_references TEXT NOT NULL DEFAULT '[]', volunteer TEXT NOT NULL DEFAULT '[]', preferences TEXT NOT NULL DEFAULT '{}', updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS candidate_avatars(user_id INTEGER PRIMARY KEY, storage_key TEXT NOT NULL, content_type TEXT NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS assessment_blueprints(id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS assessment_answer_events(id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, question_id TEXT NOT NULL, revision INTEGER NOT NULL, answer_hash TEXT NOT NULL, answer_length INTEGER NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS attempt_questions(attempt_id TEXT NOT NULL, question_id TEXT NOT NULL, PRIMARY KEY(attempt_id, question_id));
CREATE TABLE IF NOT EXISTS answer_evaluations(
  attempt_id TEXT NOT NULL, question_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending_approval',
  max_marks REAL NOT NULL DEFAULT 1, ai_marks REAL NOT NULL DEFAULT 0,
  final_marks REAL, method TEXT NOT NULL DEFAULT '',
  components TEXT NOT NULL DEFAULT '{}', keywords TEXT NOT NULL DEFAULT '{}',
  rationale TEXT NOT NULL DEFAULT '', confidence REAL,
  llm_provider TEXT NOT NULL DEFAULT '', llm_model TEXT NOT NULL DEFAULT '',
  flags TEXT NOT NULL DEFAULT '[]', admin_note TEXT NOT NULL DEFAULT '',
  additional_info TEXT NOT NULL DEFAULT '', evaluated_at REAL NOT NULL,
  reviewed_by INTEGER, reviewed_at REAL,
  PRIMARY KEY(attempt_id, question_id));
CREATE TABLE IF NOT EXISTS cv_skill_nodes(user_id INTEGER NOT NULL, skill_id TEXT NOT NULL, label TEXT NOT NULL, evidence TEXT NOT NULL DEFAULT '', confidence REAL NOT NULL DEFAULT 0.8, PRIMARY KEY(user_id, skill_id));
CREATE TABLE IF NOT EXISTS skill_question_edges(skill_id TEXT NOT NULL, question_id TEXT NOT NULL, PRIMARY KEY(skill_id, question_id));
CREATE TABLE IF NOT EXISTS auth_sessions(id TEXT PRIMARY KEY, user_id INT NOT NULL, created REAL NOT NULL, last_seen REAL NOT NULL, expires REAL NOT NULL, ip TEXT, ua TEXT, revoked INT NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS email_verifications(token TEXT PRIMARY KEY, user_id INT NOT NULL, email TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, used REAL);
CREATE TABLE IF NOT EXISTS password_resets(token_hash TEXT PRIMARY KEY, user_id INT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, used REAL);
CREATE TABLE IF NOT EXISTS auth_throttle(key TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0, first_failure REAL, last_failure REAL, locked_until REAL);
CREATE TABLE IF NOT EXISTS identity_reviews(id TEXT PRIMARY KEY, user_id INT NOT NULL, status TEXT NOT NULL DEFAULT 'open', signal TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL, reviewed_by INT, reviewed_at REAL, note TEXT NOT NULL DEFAULT '');
"""


class PgCompatConnection:
    """Small DB-API adapter so the prototype can keep parameterized SQL on PostgreSQL.

    Pooled connections run in autocommit mode, so ``with db() as c`` alone does
    NOT make a block atomic on PostgreSQL. Code that needs a transaction (row
    locks, read-modify-write) must use ``transaction()`` or issue BEGIN itself;
    ``__exit__`` then really commits / rolls back because psycopg acts on the
    server-side transaction status, not on the autocommit flag.
    """
    def __init__(self, connection, pool=None):
        self.connection = connection
        self._pool = pool
    def execute(self, sql, args=()):
        # psycopg treats "%" as a placeholder marker: escape literal percent
        # signs (e.g. LIKE 'cv/%') before turning SQLite "?" into "%s".
        return self.connection.execute(sql.replace("%", "%%").replace("?", "%s"), args)
    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)
    def commit(self):
        self.connection.commit()
    def rollback(self):
        self.connection.rollback()
    def close(self):
        if self._pool is not None:
            pool, connection = self._pool, self.connection
            self._pool = None
            try:
                pool.putconn(connection)
            except Exception:
                try:
                    connection.close()
                except Exception:
                    pass
            return
        self.connection.close()
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type:
                self.connection.rollback()
            else:
                self.connection.commit()
        finally:
            self.close()


_pg_pool = None
_pg_pool_lock = threading.Lock()
PG_POOL_MAX = max(2, int(os.getenv("PG_POOL_MAX", "20")))
PG_POOL_TIMEOUT_SECONDS = max(0.5, float(os.getenv("PG_POOL_TIMEOUT_SECONDS", "3")))


def _connection_pool():
    """Reuse PostgreSQL connections; a fresh TLS connection per query is very slow."""
    global _pg_pool
    if _pg_pool is None:
        with _pg_pool_lock:
            if _pg_pool is None:
                from psycopg_pool import ConnectionPool
                from psycopg.rows import dict_row
                _pg_pool = ConnectionPool(
                    DATABASE_URL,
                    min_size=1,
                    max_size=PG_POOL_MAX,
                    max_idle=240,
                    timeout=PG_POOL_TIMEOUT_SECONDS,
                    open=False,
                    # Autocommit keeps single statements cheap. Multi-statement
                    # critical sections use transaction(), which issues BEGIN.
                    # prepare_threshold=None: Neon's pooler (PgBouncer) shares server connections, so
                    # server-side prepared statements go stale after a schema change and fail with
                    # "cached plan must not change result type". Never use them.
                    kwargs={"row_factory": dict_row, "prepare_threshold": None, "autocommit": True},
                )
                _pg_pool.open(wait=False)
    return _pg_pool


class DatabaseBusy(HTTPException):
    """Every pooled connection is in use: fail fast instead of opening more."""
    def __init__(self):
        super().__init__(503, "database_busy")


def db():
    if DATABASE_URL:
        pool = _connection_pool()
        try:
            connection = pool.getconn(timeout=PG_POOL_TIMEOUT_SECONDS)
        except Exception as ex:
            # Never fall back to an unpooled connection: under load that only
            # multiplies connections past the server limit and leaks them.
            log.warning("PostgreSQL pool exhausted or unreachable: %s", type(ex).__name__)
            raise DatabaseBusy() from ex
        return PgCompatConnection(connection, pool)
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


from contextlib import contextmanager


@contextmanager
def transaction():
    """A real write-locking transaction on both engines.

    SQLite: BEGIN IMMEDIATE takes the database write lock up-front.
    PostgreSQL: the pool runs in autocommit mode, so without an explicit BEGIN
    every ``SELECT ... FOR UPDATE`` would run (and release its lock) on its
    own. Here BEGIN opens one transaction so FOR UPDATE row locks are held until
    COMMIT. Any exception (including HTTPException) rolls everything back.
    """
    conn = db()
    try:
        conn.execute("BEGIN" if DATABASE_URL else "BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                log.warning("Transaction rollback failed", exc_info=True)
            raise
        conn.execute("COMMIT")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _for_update() -> str:
    """Row-lock suffix; SQLite already holds the database lock via BEGIN IMMEDIATE."""
    return " FOR UPDATE" if DATABASE_URL else ""


def init_db():
    with db() as c:
        schema = SCHEMA
        if DATABASE_URL:
            schema = schema.replace("users(id INTEGER PRIMARY KEY", "users(id BIGSERIAL PRIMARY KEY")
            schema = schema.replace("consents(id INTEGER PRIMARY KEY", "consents(id BIGSERIAL PRIMARY KEY")
            schema = schema.replace("events(id INTEGER PRIMARY KEY", "events(id BIGSERIAL PRIMARY KEY")
            schema = schema.replace("audit(id INTEGER PRIMARY KEY", "audit(id BIGSERIAL PRIMARY KEY")
        c.executescript(schema)
        # Hot-path indexes (idempotent on SQLite and PostgreSQL).
        for index_sql in (
            "CREATE INDEX IF NOT EXISTS idx_events_attempt_ts ON events(attempt_id, ts)",
            "CREATE INDEX IF NOT EXISTS idx_attempts_user_status ON attempts(user_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_attempts_status_finished ON attempts(status, finished)",
            "CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts)",
            "CREATE INDEX IF NOT EXISTS idx_consents_user_version ON consents(user_id, version)",
            "CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_passports_user ON passports(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_attempts_status_started ON attempts(status, started)",
        ):
            c.execute(index_sql)
        c.execute("CREATE TABLE IF NOT EXISTS exam_evidence(id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, event_id INTEGER, captured_at REAL NOT NULL, mime_type TEXT NOT NULL, image_data BYTEA NOT NULL, size_bytes INTEGER NOT NULL, expires_at REAL NOT NULL, vision_json TEXT, vision_model TEXT, vision_at DOUBLE PRECISION)")
        # (attempt_id, captured_at) also serves attempt_id-only lookups.
        c.execute("CREATE INDEX IF NOT EXISTS idx_exam_evidence_attempt ON exam_evidence(attempt_id, captured_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_exam_evidence_expires ON exam_evidence(expires_at)")
        # Candidate replies to a reviewer's "needs more information" decision.
        c.execute("CREATE TABLE IF NOT EXISTS attempt_review_responses(id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, user_id INTEGER NOT NULL, note TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_attempt_review_responses_attempt ON attempt_review_responses(attempt_id, created)")
        # Additive migration for existing databases.
        if DATABASE_URL:
            event_columns = {row["column_name"] for row in c.execute("SELECT column_name FROM information_schema.columns WHERE table_name='events'").fetchall()}
        else:
            event_columns = {row["name"] for row in c.execute("PRAGMA table_info(events)").fetchall()}
        for column, definition in {
            "question_id": "TEXT", "question_index": "INTEGER", "seq": "INTEGER",
            "client_ts": "REAL", "metadata": "TEXT"
        }.items():
            if column not in event_columns:
                c.execute(f"ALTER TABLE events ADD COLUMN {column} {definition}")
        if DATABASE_URL:
            attempt_columns = {row["column_name"] for row in c.execute("SELECT column_name FROM information_schema.columns WHERE table_name='attempts'").fetchall()}
        else:
            attempt_columns = {row["name"] for row in c.execute("PRAGMA table_info(attempts)").fetchall()}
        for column, definition in {
            "session_id": "TEXT", "last_event_seq": "INTEGER NOT NULL DEFAULT 0",
            "last_heartbeat": "REAL", "session_ip": "TEXT", "session_ua": "TEXT"
        }.items():
            if column not in attempt_columns:
                c.execute(f"ALTER TABLE attempts ADD COLUMN {column} {definition}")
        if DATABASE_URL:
            evidence_columns = {row["column_name"] for row in c.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='exam_evidence'").fetchall()}
        else:
            evidence_columns = {row["name"] for row in c.execute("PRAGMA table_info(exam_evidence)").fetchall()}
        for column, definition in {
            "vision_json": "TEXT", "vision_model": "TEXT", "vision_at": "DOUBLE PRECISION"
        }.items():
            if column not in evidence_columns:
                c.execute(f"ALTER TABLE exam_evidence ADD COLUMN {column} {definition}")

        # Auth hardening columns (SB-003).
        if DATABASE_URL:
            user_columns = {row["column_name"] for row in c.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name='users'").fetchall()}
        else:
            user_columns = {row["name"] for row in c.execute("PRAGMA table_info(users)").fetchall()}
        for column, definition in {
            "email_verified": "REAL", "google_sub": "TEXT", "mfa_secret": "TEXT",
            "mfa_enabled": "INTEGER NOT NULL DEFAULT 0",
            "mfa_recovery": "TEXT", "updated": "REAL",
        }.items():
            if column not in user_columns:
                c.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub "
            "ON users(google_sub) WHERE google_sub IS NOT NULL"
        )

        # CV identity signal (SB-004).
        if DATABASE_URL:
            profile_columns = {row["column_name"] for row in c.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name='profiles'").fetchall()}
        else:
            profile_columns = {row["name"] for row in c.execute("PRAGMA table_info(profiles)").fetchall()}
        if "identity" not in profile_columns:
            c.execute("ALTER TABLE profiles ADD COLUMN identity TEXT")

        # PostgreSQL REAL cannot preserve sub-minute Unix timestamp precision at
        # current epoch magnitudes. Promote existing proctoring timestamp columns
        # to DOUBLE PRECISION; SQLite already stores these values as floating point.
        if DATABASE_URL:
            timestamp_columns = {
                "attempts": ("started", "finished", "last_heartbeat"),
                "events": ("ts", "client_ts"),
            }
            for table, columns in timestamp_columns.items():
                types = {row["column_name"]: row["data_type"] for row in c.execute(
                    f"SELECT column_name, data_type FROM information_schema.columns "
                    f"WHERE table_schema=current_schema() AND table_name='{table}'"
                ).fetchall()}
                for column in columns:
                    if types.get(column) == "real":
                        c.execute(
                            f"ALTER TABLE {table} ALTER COLUMN {column} "
                            f"TYPE DOUBLE PRECISION USING {column}::double precision"
                        )
    if DATABASE_URL:
        profile_columns = {
            row["column_name"]
            for row in allr(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name='candidate_profiles'"
            )
        }
    else:
        profile_columns = {
            row["name"] for row in allr("PRAGMA table_info(candidate_profiles)")
        }
    if "name" not in profile_columns:
        run(
            "ALTER TABLE candidate_profiles ADD COLUMN name "
            "TEXT NOT NULL DEFAULT ''"
        )
    # Add every candidate_profiles column that may predate the CV-profile schema
    # (e.g. a table created before these columns existed). Idempotent per column.
    profile_text_columns = {
        "email": "",
        "headline": "",
        "phone": "",
        "location": "",
        "summary": "",
        "linkedin": "",
        "github": "",
        "portfolio": "",
        "education": "[]",
        "experience": "[]",
        "projects": "[]",
        "skills": "[]",
        "certifications": "[]",
        "achievements": "[]",
        "languages": "[]",
        "profile_references": "[]",
        "volunteer": "[]",
        "preferences": "{}",
    }
    for column, default in profile_text_columns.items():
        if column not in profile_columns:
            run(
                f"ALTER TABLE candidate_profiles ADD COLUMN {column} "
                f"TEXT NOT NULL DEFAULT '{default}'"
            )
    if "updated" not in profile_columns:
        run(
            "ALTER TABLE candidate_profiles ADD COLUMN updated "
            "REAL NOT NULL DEFAULT 0"
        )
    # Link a passport to the verified assessment attempt that produced it.
    if DATABASE_URL:
        passport_columns = {
            row["column_name"]
            for row in allr(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name='passports'"
            )
        }
    else:
        passport_columns = {
            row["name"] for row in allr("PRAGMA table_info(passports)")
        }
    if "source_attempt" not in passport_columns:
        run("ALTER TABLE passports ADD COLUMN source_attempt TEXT")
    import cv_store  # CV document + extraction-draft tables (imported here to avoid a circular import)
    cv_store.ensure_schema()
    import notification_center
    notification_center.ensure_schema()
    import assessment_workflow
    assessment_workflow.ensure_schema()
    backfill_passport_holders()


def one(sql, args=()):
    c = db()
    try: return c.execute(sql, args).fetchone()
    finally: c.close()


def allr(sql, args=()):
    c = db()
    try: return c.execute(sql, args).fetchall()
    finally: c.close()


def run(sql, args=()):
    c = db()
    try:
        if DATABASE_URL:
            if sql.lstrip().upper().startswith("INSERT INTO USERS("):
                cur = c.execute(sql + " RETURNING id", args)
                result = cur.fetchone()["id"]
            else:
                c.execute(sql, args)
                result = None
            c.commit()
            return result
        cur = c.execute(sql, args)
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def email_fingerprint(email: str) -> str:
    """Short, non-reversible audit reference for an email address (no raw PII in audit rows)."""
    return "email-sha256:" + hashlib.sha256((email or "").strip().lower().encode("utf-8")).hexdigest()[:16]


_DUMMY_PASSWORD_HASH = None


def _dummy_password_hash() -> str:
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        _DUMMY_PASSWORD_HASH = SEC.hash_password(secrets.token_urlsafe(24))
    return _DUMMY_PASSWORD_HASH


def audit(actor, action, target=""):
    run("INSERT INTO audit(ts,actor,action,target) VALUES (?,?,?,?)", (time.time(), actor, action, str(target)))


# ------------------------------------------------------------------ auth
# PBKDF2-SHA256 with the iteration count embedded in the hash (SB-003).
# Legacy rows (bare hex + separate salt column) still verify and are upgraded
# to the new format on the next successful sign-in.
def hash_pw(pw, salt=None):
    return SEC.hash_password(pw)


def verify_pw(u, password):
    stored = u["pw_hash"] if hasattr(u, "__getitem__") else ""
    legacy_salt = u["salt"] if hasattr(u, "__getitem__") else None
    matches, needs_rehash = SEC.verify_password(stored, password, legacy_salt)
    return matches, needs_rehash


def rehash_password(uid, password):
    run("UPDATE users SET pw_hash=? WHERE id=?", (SEC.hash_password(password), uid))


def _trusted_proxy_hops() -> int:
    try:
        return max(0, int(os.getenv("TRUSTED_PROXY_HOPS", "1")))
    except ValueError:
        return 1


def _client_ip(request: Optional[Request]) -> str:
    """Best-effort client address that a caller cannot spoof.

    Each trusted proxy appends the address it received the request from, so
    the left part of X-Forwarded-For is attacker-controlled. With N trusted
    hops the real client is the N-th entry from the right.
    """
    if request is None:
        return ""
    peer = request.client.host if request.client else ""
    hops = _trusted_proxy_hops()
    if hops <= 0:
        return peer
    entries = [part.strip() for part in (request.headers.get("x-forwarded-for") or "").split(",") if part.strip()]
    if len(entries) >= hops:
        return entries[-hops]
    return peer


def create_session(uid, request: Optional[Request] = None) -> str:
    sid = secrets.token_urlsafe(24)
    now = time.time()
    run(
        "INSERT INTO auth_sessions(id,user_id,created,last_seen,expires,ip,ua,revoked) VALUES (?,?,?,?,?,?,?,0)",
        (sid, uid, now, now, now + SESSION_TTL_SECONDS,
         _client_ip(request), (request.headers.get("user-agent") if request else "") or ""),
    )
    return sid


def make_token(uid, sid: Optional[str] = None, *, mfa: bool = False):
    sid = sid or create_session(uid)
    payload = {"uid": uid, "sid": sid, "mfa": bool(mfa), "exp": time.time() + SESSION_TTL_SECONDS}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    return body + "." + hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()


def revoke_session(sid: str):
    if sid:
        run("UPDATE auth_sessions SET revoked=1 WHERE id=?", (sid,))


def revoke_all_sessions(uid, *, keep: Optional[str] = None):
    if keep:
        run("UPDATE auth_sessions SET revoked=1 WHERE user_id=? AND id<>?", (uid, keep))
    else:
        run("UPDATE auth_sessions SET revoked=1 WHERE user_id=?", (uid,))


def _user_roles(uid) -> set[str]:
    roles = {r["role"] for r in allr("SELECT role FROM user_roles WHERE user_id=?", (uid,)) if r["role"]}
    return roles


def _throttle_state(key: str):
    return one("SELECT * FROM auth_throttle WHERE key=?", (key,))


def throttle_check(key: str) -> int:
    """Raise 429 when the key is locked; return the current failure count."""
    row = _throttle_state(key)
    if not row:
        return 0
    locked_until = row["locked_until"] or 0
    if locked_until > time.time():
        retry = max(1, int(locked_until - time.time()))
        raise HTTPException(429, f"Too many attempts. Try again in {retry} seconds.")
    return int(row["failures"] or 0)


def throttle_fail(key: str):
    now = time.time()
    row = _throttle_state(key)
    failures = (int(row["failures"] or 0) if row else 0) + 1
    wait = SEC.backoff_seconds(failures)
    locked_until = now + wait if wait else None
    if row:
        run("UPDATE auth_throttle SET failures=?, last_failure=?, locked_until=? WHERE key=?",
            (failures, now, locked_until, key))
    else:
        run("INSERT INTO auth_throttle(key,failures,first_failure,last_failure,locked_until) VALUES (?,?,?,?,?)",
            (key, failures, now, now, locked_until))


def throttle_reset(key: str):
    run("DELETE FROM auth_throttle WHERE key=?", (key,))


def _is_verified(u) -> bool:
    try:
        return bool(u["email_verified"])
    except (KeyError, IndexError, TypeError):
        return False


def require_verified_email(u):
    if not _is_verified(u):
        raise HTTPException(403, "email_not_verified")


def _roles_requiring_mfa(u) -> set[str]:
    return _user_roles(u["id"]) & MFA_REQUIRED_ROLES


def mfa_required_for(u) -> bool:
    """MFA is mandatory for privileged roles in production (SB-003 / AUTH-04)."""
    if not MFA_REQUIRED_ROLES or not IS_PRODUCTION:
        return False
    return bool(_roles_requiring_mfa(u))


def current_user(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.startswith("Bearer "): raise HTTPException(401, "Not signed in")
    try:
        body, sig = authorization[7:].split(".")
        if not hmac.compare_digest(sig, hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()): raise ValueError
        data = json.loads(base64.urlsafe_b64decode(body))
        if data["exp"] < time.time(): raise ValueError
    except Exception:
        raise HTTPException(401, "Invalid or expired session")
    u = one("SELECT * FROM users WHERE id=?", (data["uid"],))
    if not u: raise HTTPException(401, "Unknown user")
    # Revocable sessions (AUTH-05): a signed-out token stops working immediately.
    # make_token always embeds a session id; a token without one could never be
    # revoked, so it is rejected outright.
    sid = data.get("sid")
    if not sid:
        raise HTTPException(401, "Session revoked or expired")
    session = one("SELECT * FROM auth_sessions WHERE id=? AND user_id=?", (sid, data["uid"]))
    if not session or session["revoked"] or (session["expires"] or 0) < time.time():
        raise HTTPException(401, "Session revoked or expired")
    if time.time() - (session["last_seen"] or 0) > 300:
        run("UPDATE auth_sessions SET last_seen=? WHERE id=?", (time.time(), sid))
    # Suspended accounts lose access on their next authenticated request.
    try:
        status = one("SELECT status FROM admin_user_status WHERE user_id=?", (data["uid"],))
        if status and status["status"] == "suspended":
            raise HTTPException(403, "account_suspended")
    except sqlite3.OperationalError:
        pass  # Admin schema may not have been initialised during an early migration.
    if IS_PRODUCTION and not data.get("mfa") and mfa_required_for(u):
        if int(u["mfa_enabled"] or 0):
            raise HTTPException(403, "mfa_required")
    payload = dict(u)
    payload["_session_id"] = sid
    payload["_mfa_verified"] = bool(data.get("mfa"))
    return payload


def need_consent(u):
    if not one("SELECT 1 FROM consents WHERE user_id=? AND version=?", (u["id"], CONSENT_VERSION)):
        raise HTTPException(403, "consent_required")


# ------------------------------------------------------------------ app
app = FastAPI(title="TalentForge Global R0 API", version="0.1.0")
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:5173,http://localhost:8080").split(","),
                   allow_methods=["*"], allow_headers=["*"])


SWEEP_INTERVAL_SECONDS = max(10, int(os.getenv("ATTEMPT_SWEEP_INTERVAL_SECONDS", "60")))


def finalize_expired_attempts(user_id=None, limit: int = 200) -> int:
    """Grade every 'active' attempt whose server-side deadline passed.

    Used by /api/state (finalize-on-read), the background sweeper and admin
    queues. Same rule as the exam endpoints (attempt_timed_out), so the
    non-production demo bypass is honoured consistently. Returns how many
    attempts this call finalized.
    """
    sql = "SELECT * FROM attempts WHERE status='active'"
    args: tuple = ()
    if user_id is not None:
        sql += " AND user_id=?"
        args = (user_id,)
    finalized = 0
    for row in allr(sql + " ORDER BY started LIMIT ?", (*args, limit)):
        att = dict(row)
        try:
            st = json.loads(att["state"] or "{}")
            if not attempt_timed_out(att, st):
                continue
            if finalize(att, st):
                finalized += 1
                import notification_center
                notification_center.notify(
                    att["user_id"], "assessment_time_ended", "Your assessment time ended",
                    "Your saved answers were submitted automatically when the time ran out. "
                    "The result appears after human review.",
                    link="exams", dedupe_key="attempt-auto-submitted:" + att["id"])
        except HTTPException:
            raise
        except Exception:
            log.exception("Could not finalize expired attempt %s", att.get("id"))
    return finalized


def _sweep_once() -> None:
    try:
        finalize_expired_attempts()
    except Exception:
        log.exception("Expired-attempt sweep failed")
    try:
        import storage as storage_module
        storage_module.retry_pending_deletes()
    except Exception:
        log.exception("Deferred storage delete retry failed")


def _purge_evidence_once() -> None:
    try:
        run("DELETE FROM exam_evidence WHERE expires_at<?", (time.time(),))
    except Exception:
        log.exception("Could not purge expired exam evidence")
    # Voice AI interview retention: recordings/transcripts are removed after
    # AI_INTERVIEW_RETENTION_DAYS, independent of the evidence window.
    try:
        import ai_interview
        ai_interview.purge_expired()
        ai_interview.purge_expired_shots()
    except Exception:
        log.exception("Could not purge expired AI interview data")


async def _purge_expired_exam_evidence():
    """Background maintenance loop (blocking DB work runs in the threadpool)."""
    last_purge = 0.0
    while True:
        if time.time() - last_purge >= 3600:
            await run_in_threadpool(_purge_evidence_once)
            last_purge = time.time()
        await run_in_threadpool(_sweep_once)
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


_evidence_cleanup_task = None


@app.on_event("startup")
async def _startup():
    global _evidence_cleanup_task
    init_db()
    if DATABASE_URL:
        # Warm the pool so the first page load does not pay TLS setup costs.
        try:
            pool = _connection_pool()
            pool.wait(timeout=10)
        except Exception:
            log.warning("Database connection pool warm-up failed", exc_info=True)
    _evidence_cleanup_task = asyncio.create_task(_purge_expired_exam_evidence())


@app.on_event("shutdown")
async def _shutdown():
    if _evidence_cleanup_task:
        _evidence_cleanup_task.cancel()
        try:
            await _evidence_cleanup_task
        except asyncio.CancelledError:
            pass


@app.get("/api/health")
def health(): return {"ok": True, "llm_configured": bool(ANTHROPIC_API_KEY), "version": "r0"}


READY_TIMEOUT_SECONDS = float(os.getenv("READY_TIMEOUT_SECONDS", "2"))


def _database_ping() -> None:
    if DATABASE_URL:
        pool = _connection_pool()
        connection = pool.getconn(timeout=READY_TIMEOUT_SECONDS)
        try:
            connection.execute(f"SET statement_timeout = {int(READY_TIMEOUT_SECONDS * 1000)}")
            try:
                connection.execute("SELECT 1").fetchone()
            finally:
                connection.execute("RESET statement_timeout")  # pooled: do not leak the setting
        finally:
            pool.putconn(connection)
        return
    c = sqlite3.connect(DB_PATH, timeout=READY_TIMEOUT_SECONDS)
    try:
        c.execute("SELECT 1").fetchone()
    finally:
        c.close()


@app.get("/api/ready")
def ready(response: Response):
    """Readiness: 200 only when the database answers SELECT 1 quickly (health stays cheap)."""
    try:
        _database_ping()
    except Exception as ex:
        log.warning("Readiness check failed: %s", type(ex).__name__)
        response.status_code = 503
        return {"ready": False, "database": "unreachable"}
    return {"ready": True, "database": "ok"}


class Reg(BaseModel):
    email: str = Field(min_length=5, max_length=120)
    name: str = Field(min_length=2, max_length=80)
    password: str = Field(min_length=8, max_length=128)
    role: str = "candidate"


class Login(BaseModel):
    email: str
    password: str


class GoogleCredential(BaseModel):
    credential: str = Field(min_length=1, max_length=8192)
    role: str = "candidate"


class MfaCode(BaseModel):
    code: str = Field(min_length=6, max_length=32)


class MfaChallenge(BaseModel):
    challenge: str
    code: str = Field(min_length=6, max_length=32)


class EmailToken(BaseModel):
    token: str = Field(min_length=10, max_length=200)


class ForgotPassword(BaseModel):
    email: str = Field(min_length=5, max_length=120)


class ResetPassword(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: str = Field(min_length=8, max_length=128)


class ChangePassword(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)


# -- password reset / email verification mail ---------------------------------
def _smtp_configured() -> bool:
    return bool(os.getenv("SMTP_HOST") and os.getenv("SMTP_FROM"))


def _send_email(to: str, subject: str, body: str) -> bool:
    """Send transactional mail. Returns False when no transport is configured."""
    if not _smtp_configured():
        log.warning("SMTP is not configured; transactional mail to %s was not sent", to)
        return False
    import smtplib
    from email.message import EmailMessage
    message = EmailMessage()
    message["From"] = os.environ["SMTP_FROM"]
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    try:
        port = int(os.getenv("SMTP_PORT", "587"))
        with smtplib.SMTP(os.environ["SMTP_HOST"], port, timeout=15) as smtp:
            if os.getenv("SMTP_STARTTLS", "true").lower() != "false":
                smtp.starttls()
            if os.getenv("SMTP_USER"):
                smtp.login(os.environ["SMTP_USER"], os.getenv("SMTP_PASSWORD", ""))
            smtp.send_message(message)
        return True
    except Exception:
        log.exception("Could not send mail to %s", to)
        return False


def _issue_verification(uid, email: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    run("DELETE FROM email_verifications WHERE user_id=? AND used IS NULL", (uid,))
    run("INSERT INTO email_verifications(token,user_id,email,created,expires,used) VALUES (?,?,?,?,?,NULL)",
        (token, uid, email, now, now + 48 * 3600))
    base = os.getenv("APP_BASE_URL", "").rstrip("/")
    link = f"{base}/#verify-email?token={token}" if base else f"verify-email?token={token}"
    _send_email(
        email,
        "Confirm your TalentForge email",
        "Welcome to TalentForge.\n\n"
        f"Confirm your email address within 48 hours:\n{link}\n\n"
        "If you did not create this account you can ignore this message.",
    )
    return token


def _issue_password_reset(uid, email: str) -> str:
    """Create a single-use, one-hour reset token and email its link."""
    token = secrets.token_urlsafe(32)
    now = time.time()
    run("DELETE FROM password_resets WHERE user_id=? AND used IS NULL", (uid,))
    run("INSERT INTO password_resets(token_hash,user_id,created,expires,used) VALUES (?,?,?,?,NULL)",
        (hashlib.sha256(token.encode()).hexdigest(), uid, now, now + 3600))
    base = os.getenv("APP_BASE_URL", "").rstrip("/")
    link = f"{base}/#/reset-password?token={token}" if base else f"reset-password?token={token}"
    _send_email(
        email,
        "Reset your TalentForge password",
        "We received a request to reset your TalentForge password.\n\n"
        f"Choose a new password within one hour:\n{link}\n\n"
        "If you did not request this, you can ignore this message. Your password has not changed.",
    )
    return token


def _registration_result(uid, email: str, role: str) -> dict:
    """Verify the address when possible, otherwise mark it verified and say so."""
    if _smtp_configured():
        token = _issue_verification(uid, email)
        result = {
            "ok": True,
            "email_verification": "sent",
            "message": "Check your inbox to confirm your email address before uploading a CV or applying.",
        }
        if not IS_PRODUCTION:
            result["verification_token"] = token
        return result
    # No mail transport: local development, CI and judged demos keep working.
    run("UPDATE users SET email_verified=? WHERE id=?", (time.time(), uid))
    result = {
        "ok": True,
        "email_verification": "auto",
        "message": "Email verification is not configured on this deployment, so the address was verified automatically.",
    }
    if not IS_PRODUCTION:
        result["token"] = make_token(uid)
    return result


@app.post("/api/auth/register")
def register(b: Reg, request: Request):
    email = b.email.strip().lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email): raise HTTPException(422, "Invalid email")
    if b.role not in ("candidate", "company"):
        raise HTTPException(422, "Role must be candidate or company")
    ip_key = f"register:ip:{_client_ip(request)}"
    throttle_check(ip_key)
    problems = SEC.password_errors(b.password, email=email, name=b.name)
    if problems:
        raise HTTPException(422, " ".join(problems))
    existing = one("SELECT id, email_verified FROM users WHERE email=?", (email,))
    if existing:
        # Never disclose whether an address already has an account (SB-003).
        throttle_fail(ip_key)
        audit(None, "register_duplicate_email")
        return {
            "ok": True,
            "email_verification": "sent" if _smtp_configured() else "auto",
            "message": "If that address can be used, we have emailed next steps. You can also sign in.",
        }
    if not IS_PRODUCTION:
        throttle_reset(ip_key)
    uid = run(
        "INSERT INTO users(email,name,salt,pw_hash,created,email_verified) VALUES (?,?,?,?,?,NULL)",
        (email, b.name.strip(), secrets.token_hex(16), SEC.hash_password(b.password), time.time()),
    )
    run("INSERT INTO user_roles(user_id,role) VALUES (?,?)", (uid, b.role))
    audit(uid, "register", b.role)
    return _registration_result(uid, email, b.role)


def _mfa_challenge(uid) -> str:
    payload = {"uid": uid, "purpose": "mfa", "exp": time.time() + 300}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    return body + "." + hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()


def _read_challenge(token: str) -> dict:
    try:
        body, sig = token.split(".")
        if not hmac.compare_digest(sig, hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()):
            raise ValueError
        data = json.loads(base64.urlsafe_b64decode(body))
        if data.get("purpose") != "mfa" or data["exp"] < time.time():
            raise ValueError
        return data
    except Exception:
        raise HTTPException(401, "This verification step expired. Sign in again.")


def _mfa_recovery_codes(uid) -> list[str]:
    codes = [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(8)]
    hashed = [hashlib.sha256(c.encode()).hexdigest() for c in codes]
    run("UPDATE users SET mfa_recovery=? WHERE id=?", (json.dumps(hashed), uid))
    return codes


def _check_mfa_code(u, code: str) -> bool:
    code = code.strip()
    if u["mfa_secret"] and SEC.verify_totp(u["mfa_secret"], code):
        return True
    try:
        stored = json.loads(u["mfa_recovery"] or "[]")
    except (TypeError, ValueError):
        stored = []
    digest = hashlib.sha256(code.lower().encode()).hexdigest()
    if digest in stored:
        stored.remove(digest)
        run("UPDATE users SET mfa_recovery=? WHERE id=?", (json.dumps(stored), u["id"]))
        return True
    return False


@app.post("/api/auth/login")
def login(b: Login, request: Request):
    email = b.email.strip().lower()
    ip = _client_ip(request)
    keys = [f"login:ip:{ip}", f"login:email:{email}"]
    for key in keys:
        throttle_check(key)
    u = one("SELECT * FROM users WHERE email=?", (email,))
    ok = False
    needs_rehash = False
    if u:
        ok, needs_rehash = verify_pw(dict(u), b.password)
    else:
        # Same PBKDF2 cost for unknown addresses, so response time does not
        # reveal which emails have accounts.
        SEC.verify_password(_dummy_password_hash(), b.password, None)
    if not u or not ok:
        for key in keys:
            throttle_fail(key)
        audit(u["id"] if u else None, "login_failed", email_fingerprint(email))
        raise HTTPException(401, "Wrong email or password")
    for key in keys:
        throttle_reset(key)
    if needs_rehash:
        rehash_password(u["id"], b.password)
    audit(u["id"], "login")
    if int(u["mfa_enabled"] or 0):
        return {"mfa_required": True, "challenge": _mfa_challenge(u["id"])}
    token = make_token(u["id"])
    return {"token": token, "email_verified": _is_verified(u)}


def _verified_google_identity(credential: str) -> dict:
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    if not client_id:
        raise HTTPException(503, "Google Sign-In is not configured")
    try:
        claims = id_token.verify_oauth2_token(
            credential, GoogleRequest(), audience=client_id
        )
    except (ValueError, GoogleAuthError) as ex:
        raise HTTPException(401, "Google credential is invalid or expired") from ex

    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if client_id not in audiences or claims.get("iss") not in {
        "accounts.google.com", "https://accounts.google.com"
    }:
        raise HTTPException(401, "Google credential is invalid or expired")
    email_verified = claims.get("email_verified")
    if email_verified is not True:
        raise HTTPException(403, "Google must verify this email address")

    sub = claims.get("sub")
    email = claims.get("email")
    if not isinstance(sub, str) or not sub or len(sub) > 255:
        raise HTTPException(401, "Google credential is missing a valid account ID")
    if not isinstance(email, str):
        raise HTTPException(401, "Google credential is missing an email address")
    email = email.strip().lower()
    if len(email) > 120 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(401, "Google credential is missing a valid email address")
    name = claims.get("name")
    name = name.strip()[:80] if isinstance(name, str) else ""
    if len(name) < 2:
        name = email.split("@", 1)[0][:80] or "Google User"
    return {
        "sub": sub,
        "email": email,
        "name": name,
        "email_verified": email_verified,
    }


def _google_login_result(user_id: int) -> dict:
    user = one("SELECT * FROM users WHERE id=?", (user_id,))
    if not user:
        raise HTTPException(401, "Google account is not available")
    audit(user_id, "google_login")
    if int(user["mfa_enabled"] or 0):
        return {"mfa_required": True, "challenge": _mfa_challenge(user_id)}
    return {"token": make_token(user_id), "email_verified": _is_verified(user)}


@app.post("/api/auth/google")
def google_login(b: GoogleCredential):
    identity = _verified_google_identity(b.credential)
    if b.role not in ("candidate", "company"):
        raise HTTPException(422, "Role must be candidate or company")

    linked = one("SELECT id FROM users WHERE google_sub=?", (identity["sub"],))
    if linked:
        return _google_login_result(linked["id"])
    if one("SELECT id FROM users WHERE lower(email)=?", (identity["email"],)):
        raise HTTPException(
            409,
            "An account already uses this email. Sign in with email/password, "
            "then link Google from Account settings.",
        )
    random_password_hash = SEC.hash_password(secrets.token_urlsafe(32))
    created = False
    try:
        with transaction() as conn:
            linked = conn.execute(
                "SELECT id FROM users WHERE google_sub=?" + _for_update(),
                (identity["sub"],),
            ).fetchone()
            if linked:
                user_id = linked["id"]
            else:
                existing = conn.execute(
                    "SELECT id FROM users WHERE lower(email)=?" + _for_update(),
                    (identity["email"],),
                ).fetchone()
                if existing:
                    raise HTTPException(
                        409,
                        "An account already uses this email. Sign in with email/password, "
                        "then link Google from Account settings.",
                    )
                user = conn.execute(
                    "INSERT INTO users(email,name,salt,pw_hash,created,email_verified,google_sub) "
                    "VALUES (?,?,?,?,?,?,?) RETURNING id",
                    (
                        identity["email"], identity["name"], secrets.token_hex(16),
                        random_password_hash, time.time(),
                        time.time() if identity["email_verified"] else None,
                        identity["sub"],
                    ),
                ).fetchone()
                user_id = user["id"]
                conn.execute(
                    "INSERT INTO user_roles(user_id,role) VALUES (?,?)",
                    (user_id, b.role),
                )
                created = True
    except (sqlite3.IntegrityError, UniqueViolation) as ex:
        linked = one("SELECT id FROM users WHERE google_sub=?", (identity["sub"],))
        if linked:
            user_id = linked["id"]
        elif one("SELECT id FROM users WHERE lower(email)=?", (identity["email"],)):
            raise HTTPException(
                409,
                "An account already uses this email. Sign in with email/password, "
                "then link Google from Account settings.",
            ) from ex
        else:
            raise

    if created:
        audit(user_id, "google_register", b.role)
    return _google_login_result(user_id)


@app.post("/api/auth/google/link")
def google_link(b: GoogleCredential, user=Depends(current_user)):
    identity = _verified_google_identity(b.credential)
    if identity["email"] != str(user["email"] or "").strip().lower():
        raise HTTPException(409, "Sign in with the Google account that uses this email address")
    try:
        with transaction() as conn:
            linked = conn.execute(
                "SELECT id FROM users WHERE google_sub=?" + _for_update(),
                (identity["sub"],),
            ).fetchone()
            if linked and linked["id"] != user["id"]:
                raise HTTPException(409, "This Google account is already linked to another user")
            conn.execute(
                "UPDATE users SET google_sub=? WHERE id=?",
                (identity["sub"], user["id"]),
            )
    except (sqlite3.IntegrityError, UniqueViolation) as ex:
        raise HTTPException(409, "This Google account is already linked to another user") from ex
    audit(user["id"], "google_linked")
    return {"ok": True, "linked": True}


@app.post("/api/auth/mfa/verify")
def mfa_verify(b: MfaChallenge, request: Request):
    data = _read_challenge(b.challenge)
    key = f"mfa:ip:{_client_ip(request)}"
    throttle_check(key)
    u = one("SELECT * FROM users WHERE id=?", (data["uid"],))
    if not u or not _check_mfa_code(dict(u), b.code):
        throttle_fail(key)
        raise HTTPException(401, "That code is not valid. Try the next one from your authenticator.")
    throttle_reset(key)
    audit(u["id"], "login_mfa")
    return {"token": make_token(u["id"], mfa=True), "email_verified": _is_verified(u)}


@app.post("/api/auth/mfa/enroll")
def mfa_enroll(b: Login, request: Request):
    """Start MFA enrolment. Requires the password, so it is safe before sign-in."""
    email = b.email.strip().lower()
    key = f"mfa-enroll:ip:{_client_ip(request)}"
    throttle_check(key)
    u = one("SELECT * FROM users WHERE email=?", (email,))
    ok = False
    if u:
        ok, _ = verify_pw(dict(u), b.password)
    if not u or not ok:
        throttle_fail(key)
        raise HTTPException(401, "Wrong email or password")
    secret = SEC.new_totp_secret()
    run("UPDATE users SET mfa_secret=?, mfa_enabled=0 WHERE id=?", (secret, u["id"]))
    return {
        "secret": secret,
        "otpauth_url": SEC.otpauth_url(secret, email),
        "recovery_codes": _mfa_recovery_codes(u["id"]),
        "challenge": _mfa_challenge(u["id"]),
        "message": "Add the secret to your authenticator app, then confirm with a 6-digit code.",
    }


@app.post("/api/auth/mfa/activate")
def mfa_activate(b: MfaChallenge, request: Request):
    data = _read_challenge(b.challenge)
    u = one("SELECT * FROM users WHERE id=?", (data["uid"],))
    if not u or not _check_mfa_code(dict(u), b.code):
        raise HTTPException(401, "That code is not valid.")
    run("UPDATE users SET mfa_enabled=1 WHERE id=?", (u["id"],))
    audit(u["id"], "mfa_enabled")
    revoke_all_sessions(u["id"])
    return {"token": make_token(u["id"], mfa=True), "enabled": True}


@app.post("/api/auth/mfa/disable")
def mfa_disable(b: Login, u=Depends(current_user)):
    """Turn MFA off with the account password. Blocked for roles that require it."""
    if mfa_required_for(u):
        raise HTTPException(403, "mfa_required_for_role")
    ok, _ = verify_pw(u, b.password)
    if not ok:
        raise HTTPException(401, "Wrong password")
    run("UPDATE users SET mfa_enabled=0, mfa_secret=NULL, mfa_recovery=NULL WHERE id=?", (u["id"],))
    audit(u["id"], "mfa_disabled")
    return {"enabled": False}


@app.get("/api/auth/mfa/status")
def mfa_status(u=Depends(current_user)):
    return {
        "email": u["email"],
        "enabled": bool(int(u["mfa_enabled"] or 0)),
        "required": mfa_required_for(u),
        "roles": sorted(_user_roles(u["id"])),
        "recovery_codes_remaining": len(json.loads(u["mfa_recovery"] or "[]")) if u["mfa_recovery"] else 0,
    }


@app.post("/api/auth/logout")
def logout(u=Depends(current_user)):
    revoke_session(u.get("_session_id"))
    audit(u["id"], "logout")
    return {"ok": True}


@app.post("/api/auth/logout-all")
def logout_all(u=Depends(current_user)):
    revoke_all_sessions(u["id"])
    audit(u["id"], "logout_all")
    return {"ok": True}


@app.get("/api/auth/sessions")
def list_sessions(u=Depends(current_user)):
    rows = allr("SELECT id,created,last_seen,expires,revoked,ip,ua FROM auth_sessions "
                "WHERE user_id=? ORDER BY last_seen DESC", (u["id"],))
    return {"sessions": [{**dict(r), "current": r["id"] == u.get("_session_id")} for r in rows]}


@app.delete("/api/auth/sessions/{sid}")
def end_session(sid: str, u=Depends(current_user)):
    row = one("SELECT * FROM auth_sessions WHERE id=? AND user_id=?", (sid, u["id"]))
    if not row:
        raise HTTPException(404, "Session not found")
    revoke_session(sid)
    audit(u["id"], "session_revoked", sid)
    return {"ok": True}


@app.post("/api/auth/verify-email")
def verify_email(b: "EmailToken"):
    row = one("SELECT * FROM email_verifications WHERE token=?", (b.token.strip(),))
    if not row or row["used"] or row["expires"] < time.time():
        raise HTTPException(400, "This verification link is invalid or has expired.")
    run("UPDATE email_verifications SET used=? WHERE token=?", (time.time(), row["token"]))
    run("UPDATE users SET email_verified=? WHERE id=?", (time.time(), row["user_id"]))
    audit(row["user_id"], "email_verified")
    return {"ok": True, "verified": True}


@app.post("/api/auth/resend-verification")
def resend_verification(u=Depends(current_user)):
    if _is_verified(u):
        return {"ok": True, "verified": True}
    token = _issue_verification(u["id"], u["email"])
    audit(u["id"], "verification_resent")
    return {"ok": True, "email_verification": "sent" if _smtp_configured() else "auto",
            **({} if IS_PRODUCTION else {"verification_token": token})}


@app.post("/api/auth/change-password")
def change_password(b: ChangePassword, u=Depends(current_user)):
    """Change a signed-in user's password after verifying the current one."""
    key = f"change-password:user:{u['id']}"
    throttle_check(key)
    ok, _ = verify_pw(u, b.current_password)
    if not ok:
        throttle_fail(key)
        audit(u["id"], "password_change_failed")
        raise HTTPException(401, "Wrong current password")
    same, _ = verify_pw(u, b.new_password)
    if same:
        raise HTTPException(422, "New password must be different from the current password")
    problems = SEC.password_errors(b.new_password, email=u["email"], name=u["name"])
    if problems:
        raise HTTPException(422, " ".join(problems))
    throttle_reset(key)
    rehash_password(u["id"], b.new_password)
    revoke_all_sessions(u["id"], keep=u.get("_session_id"))
    run("DELETE FROM password_resets WHERE user_id=?", (u["id"],))
    audit(u["id"], "password_changed")
    return {"ok": True, "message": "Password updated. Other signed-in devices were signed out."}


@app.post("/api/auth/forgot-password")
def forgot_password(b: ForgotPassword, request: Request):
    """Email a reset link without revealing whether the address has an account."""
    email = b.email.strip().lower()
    ip_key = f"forgot-password:ip:{_client_ip(request)}"
    email_key = f"forgot-password:email:{email}"
    for key in (ip_key, email_key):
        throttle_check(key)
    result = {"ok": True, "message": "If an account uses that address, a reset link has been sent."}
    u = one("SELECT id,email FROM users WHERE email=?", (email,))
    if u:
        token = _issue_password_reset(u["id"], u["email"])
        audit(u["id"], "password_reset_requested")
        if not IS_PRODUCTION:
            result["reset_token"] = token
    for key in (ip_key, email_key):
        throttle_fail(key)
    return result


@app.post("/api/auth/reset-password")
def reset_password(b: ResetPassword, request: Request):
    """Consume a one-time reset token and replace the account password."""
    key = f"reset-password:ip:{_client_ip(request)}"
    throttle_check(key)
    row = one("SELECT * FROM password_resets WHERE token_hash=?",
              (hashlib.sha256(b.token.strip().encode()).hexdigest(),))
    if not row or row["used"] or row["expires"] < time.time():
        throttle_fail(key)
        raise HTTPException(400, "This reset link is invalid or has expired.")
    u = one("SELECT * FROM users WHERE id=?", (row["user_id"],))
    if not u:
        throttle_fail(key)
        raise HTTPException(400, "This reset link is invalid or has expired.")
    problems = SEC.password_errors(b.password, email=u["email"], name=u["name"])
    if problems:
        raise HTTPException(422, " ".join(problems))
    throttle_reset(key)
    rehash_password(u["id"], b.password)
    run("UPDATE password_resets SET used=? WHERE token_hash=?", (time.time(), row["token_hash"]))
    run("DELETE FROM password_resets WHERE user_id=? AND used IS NULL", (u["id"],))
    revoke_all_sessions(u["id"])
    audit(u["id"], "password_reset_completed")
    return {"ok": True, "message": "Password updated. Sign in with your new password."}


# ------------------------------------------------------------------ state / consent / data rights

# One registry of user-linked tables (SB-008). ``delete_me`` and ``export_data``
# both walk it, so a new table cannot silently survive an account deletion.
# (table, column, label). Every column MUST exist: registry_problems() reports a
# typo loudly and tests/test_core_privacy.py fails on it.
USER_DATA_REGISTRY = (
    ("consents", "user_id", "consents"),
    ("profiles", "user_id", "profiles"),
    ("attempts", "user_id", "attempts"),
    ("passports", "user_id", "passports"),
    ("candidate_profiles", "user_id", "candidate_profiles"),
    ("candidate_profile_drafts", "user_id", "candidate_profile_drafts"),
    ("candidate_avatars", "user_id", "candidate_avatars"),
    ("notifications", "user_id", "notifications"),
    ("user_roles", "user_id", "user_roles"),
    ("assessment_blueprints", "user_id", "assessment_blueprints"),
    ("cv_skill_nodes", "user_id", "cv_skill_nodes"),
    ("cv_documents", "user_id", "cv_documents"),
    ("cv_files", "user_id", "cv_files"),
    ("cv_extractions", "user_id", "cv_extractions"),
    ("auth_sessions", "user_id", "sessions"),
    ("email_verifications", "user_id", "email_verifications"),
    ("password_resets", "user_id", "password_resets"),
    ("identity_reviews", "user_id", "identity_reviews"),
    ("admin_user_status", "user_id", "admin_status"),
    ("admin_staff_roles", "user_id", "admin_roles"),
    ("learning_progress", "user_id", "learning_progress"),
    ("learning_feedback", "user_id", "learning_feedback"),
    ("assessment_releases", "user_id", "assessment_releases"),
    ("assessment_learning_plans", "user_id", "assessment_learning_plans"),
    ("attempt_review_responses", "user_id", "attempt_review_responses"),
    ("company_members", "user_id", "company_membership"),
    ("applications", "candidate_id", "applications"),
    ("application_notes", "author_id", "application_notes_authored"),
    ("agent_runs", "user_id", "agent_runs"),
    ("agent_artifacts", "user_id", "agent_artifacts"),
)
# Rows that hang off one of the user's applications rather than the user:
# (table, label). Deleted/exported via application_id IN (their applications).
APPLICATION_DATA_REGISTRY = (
    ("application_history", "application_history"),
    ("application_notes", "application_notes"),
    ("phase_two_invites", "phase_two_invites"),
)
# Financial records are retained for accounting (bookkeeping retention) after an
# account is erased: they are exported, but on deletion only the link to the
# person is removed (person columns set to ERASED_USER_ID).
# (table, column, label, extra person columns to anonymize)
RETAINED_FINANCIAL_REGISTRY = (
    ("billing_invoices", "user_id", "billing_invoices", ()),
    ("billing_subscriptions", "user_id", "billing_subscriptions", ()),
    ("billing_credit_ledger", "user_id", "billing_credits", ("actor_id",)),
)
ERASED_USER_ID = 0
# Rows that hang off an attempt rather than the user.
ATTEMPT_DATA_REGISTRY = (
    "events",
    "answer_evaluations",
    "attempt_questions",
    "assessment_answer_events",
    "exam_evidence",
    "admin_attempt_reviews",
    "admin_appeal_decisions",
    "attempt_honesty_reviews",
    "attempt_review_responses",
)


def known_tables() -> set[str]:
    # Not cached: several modules create their tables lazily, and export /
    # deletion are rare enough that one catalogue query does not matter.
    if DATABASE_URL:
        rows = allr("SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()")
        return {r["table_name"] for r in rows}
    rows = allr("SELECT name FROM sqlite_master WHERE type='table'")
    return {r["name"] for r in rows}


def known_columns(table: str) -> set[str]:
    try:
        if DATABASE_URL:
            rows = allr("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=current_schema() AND table_name=?", (table,))
            return {r["column_name"] for r in rows}
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            return set()
        rows = allr(f"PRAGMA table_info({table})")
        return {r["name"] for r in rows}
    except sqlite3.OperationalError:
        return set()


def registry_problems() -> list[str]:
    """Registry entries whose table exists but whose linking column does not."""
    tables = known_tables()
    entries = [(t, c) for t, c, _l in USER_DATA_REGISTRY]
    entries += [(t, "application_id") for t, _l in APPLICATION_DATA_REGISTRY]
    for t, c, _l, extra in RETAINED_FINANCIAL_REGISTRY:
        entries += [(t, c)] + [(t, e) for e in extra]
    entries += [(t, "attempt_id") for t in ATTEMPT_DATA_REGISTRY]
    return [f"{t}.{c}" for t, c in entries if t in tables and c not in known_columns(t)]


def _registry_tables():
    tables = known_tables()
    for table, column, label in USER_DATA_REGISTRY:
        if table not in tables:
            continue  # module not initialised on this deployment
        if column not in known_columns(table):
            # A wrong column would silently leave personal data behind.
            log.error("USER_DATA_REGISTRY column %s.%s does not exist; rows were NOT exported/deleted",
                      table, column)
            continue
        yield table, column, label


# Answer keys, rubrics and hidden test material. Never part of a client
# payload, including the account data export (AGENTS.md).
_KEY_MATERIAL_FIELDS = frozenset({
    "correct_answer", "reference_answer", "grading_rubric", "rubric", "answer_key",
    "expected_answer", "expected_output", "explanation", "solution", "solutions",
    "hidden_tests", "test_cases", "hidden_datasets", "keywords", "expected_keywords",
    "ref", "correct", "correct_option", "correct_index", "model_answer",
})
# In a question object "answer" is the key, not the candidate's response.
_QUESTION_MARKERS = frozenset({"question_text", "prompt", "options", "question_type"})


def strip_key_material(value):
    """Recursively remove answer keys / rubrics from JSON-like data."""
    if isinstance(value, dict):
        is_question = bool(_QUESTION_MARKERS & value.keys())
        return {
            k: strip_key_material(v) for k, v in value.items()
            if k not in _KEY_MATERIAL_FIELDS and not (is_question and k == "answer")
        }
    if isinstance(value, list):
        return [strip_key_material(v) for v in value]
    return value


def _sanitize_export_row(row: dict) -> dict:
    """Strip key material from JSON text columns (attempt state/result, blueprint payload ...)."""
    clean = {}
    for key, value in row.items():
        if key in _KEY_MATERIAL_FIELDS:
            continue
        if isinstance(value, (bytes, bytearray, memoryview)):
            clean[key] = {"omitted_binary_bytes": len(bytes(value))}
            continue
        if isinstance(value, str) and value[:1] in ("{", "["):
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError):
                clean[key] = value
                continue
            clean[key] = json.dumps(strip_key_material(parsed), ensure_ascii=False)
            continue
        clean[key] = value
    return clean


def _application_ids(uid) -> list[str]:
    if "applications" not in known_tables():
        return []
    return [r["id"] for r in allr("SELECT id FROM applications WHERE candidate_id=?", (uid,))]


def user_data_rows(uid) -> dict:
    data = {}
    tables = known_tables()
    for table, column, label in _registry_tables():
        if table == "cv_files":
            # Never inline binary PDF bytes into the JSON export; the document
            # metadata below already describes what is stored.
            columns = "document_id,user_id,content_type,size_bytes,created"
            data[label] = [dict(r) for r in allr(f"SELECT {columns} FROM {table} WHERE {column}=?", (uid,))]
            continue
        data[label] = [_sanitize_export_row(dict(r))
                       for r in allr(f"SELECT * FROM {table} WHERE {column}=?", (uid,))]
    app_ids = _application_ids(uid)
    for table, label in APPLICATION_DATA_REGISTRY:
        if table not in tables or not app_ids:
            continue
        marks = ",".join("?" for _ in app_ids)
        data[label] = [_sanitize_export_row(dict(r)) for r in allr(
            f"SELECT * FROM {table} WHERE application_id IN ({marks})", tuple(app_ids))]
    for table, column, label, _extra in RETAINED_FINANCIAL_REGISTRY:
        if table in tables and column in known_columns(table):
            data[label] = [_sanitize_export_row(dict(r))
                           for r in allr(f"SELECT * FROM {table} WHERE {column}=?", (uid,))]
    if "billing_refunds" in tables and "billing_invoices" in tables:
        data["billing_refunds"] = [dict(r) for r in allr(
            "SELECT * FROM billing_refunds WHERE invoice_id IN "
            "(SELECT id FROM billing_invoices WHERE user_id=?)", (uid,))]
    return data


def purge_user_data(uid) -> list[str]:
    """Delete every row linked to ``uid`` and report which tables were touched."""
    tables = known_tables()
    touched: list[str] = []
    try:
        import ai_interview as _ai_interview
    except Exception:  # pragma: no cover - optional module
        _ai_interview = None
    attempt_ids = []
    if "attempts" in tables:
        attempt_ids = [r["id"] for r in allr("SELECT id FROM attempts WHERE user_id=?", (uid,))]
    for aid in attempt_ids:
        for table in ATTEMPT_DATA_REGISTRY:
            if table not in tables:
                continue
            try:
                run(f"DELETE FROM {table} WHERE attempt_id=?", (aid,))
                touched.append(table)
            except sqlite3.OperationalError:
                continue
    # Companies owned by the user are removed together with their postings.
    if "companies" in tables:
        owned = [r["id"] for r in allr("SELECT id FROM companies WHERE owner_user_id=?", (uid,))]
        for cid in owned:
            if "jobs" in tables:
                job_ids = [r["id"] for r in allr("SELECT id FROM jobs WHERE company_id=?", (cid,))]
                for jid in job_ids:
                    if "applications" in tables:
                        app_ids = [r["id"] for r in allr("SELECT id FROM applications WHERE job_id=?", (jid,))]
                        for app_id in app_ids:
                            if _ai_interview:
                                _ai_interview.purge_for_application(app_id)
                            for table, _label in APPLICATION_DATA_REGISTRY:
                                if table in tables:
                                    run(f"DELETE FROM {table} WHERE application_id=?", (app_id,))
                        run("DELETE FROM applications WHERE job_id=?", (jid,))
                    if "job_details" in tables:
                        run("DELETE FROM job_details WHERE job_id=?", (jid,))
                    if "job_revisions" in tables:
                        run("DELETE FROM job_revisions WHERE job_id=?", (jid,))
                run("DELETE FROM jobs WHERE company_id=?", (cid,))
            for table in ("company_verification", "company_members", "company_assessments"):
                if table in tables:
                    run(f"DELETE FROM {table} WHERE company_id=?", (cid,))
            run("DELETE FROM companies WHERE id=?", (cid,))
            touched.append("companies")
    # Voice AI interviews: audio objects plus invite/session/turn rows.
    try:
        import ai_interview
        ai_interview.purge_for_candidate(uid)
        touched.append("ai_interviews")
    except Exception:
        log.exception("Could not purge AI interview data for a deleted account")
    # Rows hanging off the candidate's own applications (stage history,
    # recruiter notes about them, phase-two invites) go before the applications.
    for app_id in _application_ids(uid):
        if _ai_interview:
            _ai_interview.purge_for_application(app_id)
        for table, _label in APPLICATION_DATA_REGISTRY:
            if table in tables:
                run(f"DELETE FROM {table} WHERE application_id=?", (app_id,))
                touched.append(table)
    for table, column, _label in _registry_tables():
        run(f"DELETE FROM {table} WHERE {column}=?", (uid,))
        touched.append(table)
    for table, column, _label, extra in RETAINED_FINANCIAL_REGISTRY:
        if table not in tables:
            continue
        columns = known_columns(table)
        for col in (column, *extra):
            if col in columns:
                run(f"UPDATE {table} SET {col}=? WHERE {col}=?", (ERASED_USER_ID, uid))
        touched.append(table + ":anonymized")
    if "billing_refunds" in tables:
        refund_columns = known_columns("billing_refunds")
        for col in ("requested_by", "reviewed_by"):
            if col in refund_columns:
                run(f"UPDATE billing_refunds SET {col}=? WHERE {col}=?", (ERASED_USER_ID, uid))
    if "audit" in tables:
        # Keep the audit trail, but drop the link to the deleted identity.
        run("UPDATE audit SET actor=NULL WHERE actor=?", (uid,))
    return sorted(set(touched))


def latest_done(uid, kind=None):
    q = "SELECT * FROM attempts WHERE user_id=? AND status='done'" + (" AND kind=?" if kind else "") + " ORDER BY finished DESC LIMIT 1"
    return one(q, (uid, kind) if kind else (uid,))


def profile_skill_entries(profile):
    """Return profile skill names and every taxonomy id their names explicitly match.

    A single free-text skill can legitimately map to more than one canonical
    skill (for example "SQL Server" -> SQL). The first id is kept in ``id`` for
    backwards compatibility and ``taxonomy_ids`` carries the full match.
    """
    import graphrag as G
    entries = []
    seen = set()
    for skill in profile.get("skills", []) or []:
        name = skill.get("name", "").strip() if isinstance(skill, dict) else str(skill).strip()
        if not name:
            continue
        taxonomy_ids = G.canonical_skill_ids(name)
        primary = taxonomy_ids[0] if taxonomy_ids else None
        key = (name.casefold(), primary)
        if key in seen:
            continue
        seen.add(key)
        entries.append({
            "name": name,
            "label": G.SKILL_LABELS.get(primary, name) if primary else name,
            "id": primary,
            "taxonomy_id": primary,
            "taxonomy_ids": taxonomy_ids,
        })
    return entries


def _profile_evidence_text(profile, entries):
    """Build profile evidence used for GraphRAG and for the stored redacted CV view."""
    experience = profile.get("experience", []) or []
    projects = profile.get("projects", []) or []
    evidence = [
        "Candidate profile evidence with claimed skills",
        str(profile.get("summary") or ""),
        str(profile.get("headline") or ""),
        *[
            str(item.get("description") or "")
            for item in experience if isinstance(item, dict)
        ],
        *[
            str(item.get("name") or "")
            for item in projects if isinstance(item, dict)
        ],
        "Skills: " + ", ".join(entry["name"] for entry in entries),
    ]
    return "\n".join(line for line in evidence if line)


def profile_cv_skills(profile, confirmed_ids=None):
    """Return GraphRAG CVSkill objects derived from the confirmed profile.

    This is the bridge that keeps the assessment aligned with the profile and CV:
    the assessment no longer re-guesses skills from raw text and then intersects
    two different namespaces. Every confirmed profile skill becomes a CVSkill.
    """
    import graphrag as G
    entries = profile_skill_entries(profile)
    confirmed = set(confirmed_ids or [])
    ordered_ids: list[str] = []
    evidence_by_id: dict[str, list[str]] = {}
    for entry in entries:
        ids = entry.get("taxonomy_ids") or ([entry["id"]] if entry.get("id") else [])
        for skill_id in ids:
            if confirmed and skill_id not in confirmed:
                continue
            if skill_id not in evidence_by_id:
                ordered_ids.append(skill_id)
                evidence_by_id[skill_id] = []
            evidence_by_id[skill_id].append(entry["name"])
    # A confirmed id may exist without a matching profile skill row (legacy CV
    # confirmations and direct /api/skills confirmations). Keep it assessable.
    for skill_id in confirmed:
        if skill_id not in evidence_by_id and skill_id in G.SKILL_LABELS:
            ordered_ids.append(skill_id)
            evidence_by_id[skill_id] = [G.SKILL_LABELS[skill_id]]
    summary = " ".join(str(profile.get("summary") or "").split())
    skills = []
    for skill_id in ordered_ids:
        names = list(dict.fromkeys(evidence_by_id.get(skill_id, [])))
        evidence = ", ".join(names)[:500]
        if summary:
            evidence = (evidence + " — " + summary)[:500]
        skills.append(G.CVSkill(
            skill_id=skill_id,
            label=G.SKILL_LABELS.get(skill_id, skill_id.replace("_", " ").title()),
            evidence=evidence,
            confidence=1.0,
            source="profile",
        ))
    return skills


def sync_cv_skill_nodes(user_id, skills):
    """Persist the candidate's Skill graph nodes (HAS_SKILL) for every source."""
    import graphrag as G
    for skill in skills:
        label = skill.label if hasattr(skill, "label") else G.SKILL_LABELS.get(skill, skill)
        evidence = getattr(skill, "evidence", "") or ""
        confidence = float(getattr(skill, "confidence", 1.0) or 1.0)
        run("""INSERT INTO cv_skill_nodes(user_id,skill_id,label,evidence,confidence)
               VALUES (?,?,?,?,?)
               ON CONFLICT(user_id,skill_id) DO UPDATE SET
                 label=excluded.label, evidence=excluded.evidence, confidence=excluded.confidence""",
            (user_id, skill.skill_id if hasattr(skill, "skill_id") else skill, label, evidence, confidence))


def sync_skill_journey(user_id, profile):
    """Rebuild the CV/assessment view from the candidate's confirmed profile."""
    skill_entries = profile_skill_entries(profile)
    confirmed = list(dict.fromkeys(
        skill_id
        for entry in skill_entries
        for skill_id in (entry.get("taxonomy_ids") or ([entry["id"]] if entry.get("id") else []))
        if skill_id
    ))
    extracted = [
        {
            "id": skill_id,
            "name": TAXONOMY[skill_id]["name"],
            "evidence": next(
                entry["name"] for entry in skill_entries
                if skill_id in (entry.get("taxonomy_ids") or [entry.get("id")])
            )[:160],
            "status": "claimed",
        }
        for skill_id in confirmed
    ]

    text = _profile_evidence_text(profile, skill_entries)
    redacted, counts = E.redact(text, [str(profile.get("name") or "")])
    run(
        """INSERT INTO profiles(user_id,redacted,redaction,extracted,source,confirmed)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET redacted=excluded.redacted,
           redaction=excluded.redaction,extracted=excluded.extracted,
           source=excluded.source,confirmed=excluded.confirmed""",
        (
            user_id,
            redacted,
            json.dumps(counts),
            json.dumps(extracted),
            "profile",
            json.dumps(confirmed),
        ),
    )
    # Keep the candidate Skill graph in step with the profile. Skills that are
    # not in the taxonomy remain visible in the profile but have no graph node.
    run("DELETE FROM cv_skill_nodes WHERE user_id=?", (user_id,))
    sync_cv_skill_nodes(user_id, profile_cv_skills(profile, confirmed))
    return skill_entries, confirmed


def avatar_metadata(user_id):
    avatar = one(
        "SELECT updated FROM candidate_avatars WHERE user_id=?",
        (user_id,),
    )
    return {
        "has_avatar": bool(avatar),
        "avatar_updated": avatar["updated"] if avatar else None,
    }


@app.get("/api/state")
def state(u=Depends(current_user)):
    import assessment_workflow as workflow
    # An expired attempt must not sit 'active' until the candidate clicks again.
    finalize_expired_attempts(u["id"])
    prof = one("SELECT * FROM profiles WHERE user_id=?", (u["id"],))
    candidate_profile = one(
        "SELECT skills FROM candidate_profiles WHERE user_id=?", (u["id"],)
    )
    skill_entries = []
    if candidate_profile:
        profile_skills = json.loads(candidate_profile["skills"] or "[]")
        skill_entries = profile_skill_entries({"skills": profile_skills})
    atts = allr("""SELECT a.id,a.kind,a.status,a.result,a.finished,a.started,a.state,
                   r.decision AS review_decision,r.reason AS review_reason,r.reviewed_at,
                   a.appeal,d.decision AS appeal_decision,d.reason AS appeal_reason,d.decided_at AS appeal_decided_at
                   FROM attempts a LEFT JOIN admin_attempt_reviews r ON r.attempt_id=a.id
                   LEFT JOIN admin_appeal_decisions d ON d.attempt_id=a.id
                   WHERE a.user_id=? ORDER BY a.finished DESC,a.started DESC""", (u["id"],))
    pp = allr("SELECT id,created,revoked,payload,source_attempt FROM passports WHERE user_id=? ORDER BY created DESC", (u["id"],))
    responses = latest_review_responses([a["id"] for a in atts])
    attempt_items = []
    for a in atts:
        try:
            result = json.loads(a["result"]) if a["result"] else {}
        except Exception:
            result = {}
        result = workflow.candidate_summary(a["id"], result)
        attempt_items.append({
            "id": a["id"], "kind": a["kind"], "status": a["status"],
            "overall": result.get("overall"), "level": result.get("level"),
            "trust": result.get("trust"), "date": result.get("date"),
            "publication": result.get("publication"), "honesty": result.get("honesty"),
            "finalized": result.get("finalized", False), "objective_summary": result.get("objective_summary"),
            "finished": a["finished"],
            "started": a["started"],
            "proctoring": json.loads(a["state"] or "{}").get("proctoring", {"mode": "legacy_unproctored"}),
            "topics": result.get("topics", {}),
            "review_decision": a["review_decision"], "review_reason": a["review_reason"],
            "reviewed_at": a["reviewed_at"], "appeal": a["appeal"],
            "appeal_decision": a["appeal_decision"], "appeal_reason": a["appeal_reason"],
            "appeal_decided_at": a["appeal_decided_at"],
            # Additive fields: terminal outcomes and the reviewer conversation.
            "publication_stage": (result.get("publication") or {}).get("stage"),
            "terminal": bool((result.get("publication") or {}).get("terminal")),
            "appealable": bool((result.get("publication") or {}).get("appealable")) and not a["appeal"],
            "honesty_status": (result.get("publication") or {}).get("honesty_status"),
            "honesty_reason": ((result.get("publication") or {}).get("honesty") or {}).get("reason"),
            "review_response": responses.get(a["id"]),
            "review_response_allowed": review_response_allowed(a, responses.get(a["id"])),
        })
    approved_attempt_ids = {a["id"] for a in attempt_items if a["finalized"]}
    passport_items = []
    for p in pp:
        payload = json.loads(p["payload"])
        attempt_id = p["source_attempt"] or payload.get("assessment", {}).get("attempt_id") or payload.get("attempt_id")
        reviewed = bool(attempt_id and attempt_id in approved_attempt_ids)
        release = workflow.current_release(attempt_id) if reviewed else None
        reviewed = bool(release and payload.get("release_id") == release["id"])
        passport_items.append({
            "id": p["id"], "created": p["created"], "revoked": bool(p["revoked"]) or not reviewed,
            "reviewed": reviewed,
            "source_attempt": p["source_attempt"],
            "auto": bool(p["source_attempt"]),
        })
    return {
        "user": {
            "name": u["name"],
            "email": u["email"],
            "google_linked": bool(u.get("google_sub")),
        },
        "consented": bool(one("SELECT 1 FROM consents WHERE user_id=? AND version=?", (u["id"], CONSENT_VERSION))),
        "has_cv": bool(prof and prof["extracted"]),
        "confirmed": json.loads(prof["confirmed"]) if prof and prof["confirmed"] else None,
        "profile_skills": [entry["name"] for entry in skill_entries],
        "profile_skill_items": skill_entries,
        "from_profile": bool(candidate_profile),
        "not_assessable_yet": [
            entry["name"] for entry in skill_entries if not entry["id"]
        ],
        **avatar_metadata(u["id"]),
        "attempts": attempt_items,
        "passports": passport_items,
        "proctoring_policy": PROCTOR.policy(),
    }


class ConsentBody(BaseModel):
    lang: str = "en"


@app.post("/api/consent")
def consent(b: ConsentBody, u=Depends(current_user)):
    run("INSERT INTO consents(user_id,version,lang,ts) VALUES (?,?,?,?)", (u["id"], CONSENT_VERSION, b.lang[:5], time.time()))
    audit(u["id"], "consent", CONSENT_VERSION)
    return {"ok": True}


@app.get("/api/me/export")
def export_data(u=Depends(current_user)):
    d = {"user": {"name": u["name"], "email": u["email"]}}
    # Every table in the deletion registry is also included in the export, so
    # export and deletion stay in step (SB-008 / AUTH-08).
    d.update(user_data_rows(u["id"]))
    d.setdefault("consents", [])
    d["candidate_profile"] = (d.get("candidate_profiles") or [None])[0]
    avatar = one("SELECT * FROM candidate_avatars WHERE user_id=?", (u["id"],))
    d["candidate_avatar"] = None
    if avatar:
        from storage import StorageError, StorageNotFound, get_storage
        try:
            avatar_data = get_storage().get(avatar["storage_key"])
        except StorageNotFound:
            avatar_data = None  # file already lost; export the rest instead of failing
        except StorageError as ex:
            log.error("Avatar export failed: %s", ex)
            raise HTTPException(503, "Could not export the profile photo, please try again")
        if avatar_data is not None:
            d["candidate_avatar"] = {
                **dict(avatar),
                "data_base64": base64.b64encode(avatar_data).decode("ascii"),
            }
    import cv_store
    d["cv_documents"] = cv_store.list_documents(u["id"])
    d["cv_extractions"] = cv_store.list_extractions(u["id"])
    # Voice AI interviews are the candidate's own data: transcripts only, no
    # audio bytes (audio is served separately and expires on retention).
    try:
        import ai_interview
        d["ai_interviews"] = ai_interview.export_for_candidate(u["id"])
    except Exception:
        log.warning("AI interview export unavailable", exc_info=True)
        d["ai_interviews"] = []
    # Rubric keywords are grading-key material: strip them like attempt state.
    d["answer_evaluations"] = [strip_key_material(evaluation_view(r)) for r in allr(
        "SELECT * FROM answer_evaluations WHERE attempt_id IN "
        "(SELECT id FROM attempts WHERE user_id=?)", (u["id"],))]
    # Proctoring snapshots are the candidate's own data and stay in the export,
    # but inline bytes are capped so one request cannot build a huge JSON body.
    # Frames past the cap are listed with a download path instead (the
    # per-frame endpoint already serves them to the owner).
    budget = EXPORT_EVIDENCE_MAX_BYTES
    evidence = []
    for row in allr("SELECT * FROM exam_evidence WHERE attempt_id IN (SELECT id FROM attempts WHERE user_id=?) "
                    "AND expires_at>? ORDER BY captured_at", (u["id"], time.time())):
        item = {key: value for key, value in dict(row).items() if key != "image_data"}
        image = bytes(row["image_data"])
        if len(image) <= budget:
            item["image_base64"] = base64.b64encode(image).decode("ascii")
            budget -= len(image)
        else:
            item["image_omitted"] = True
            item["download_path"] = f"/api/attempts/{row['attempt_id']}/evidence/{row['id']}"
        evidence.append(item)
    d["exam_evidence"] = evidence
    audit(u["id"], "export")
    return d


@app.delete("/api/me")
def delete_me(u=Depends(current_user)):
    avatar = one("SELECT storage_key FROM candidate_avatars WHERE user_id=?", (u["id"],))
    if avatar:
        from storage import StorageError, get_storage
        try:
            get_storage().delete(avatar["storage_key"])
        except StorageError as ex:
            log.error("Avatar storage deletion failed: %s", ex)
            raise HTTPException(503, "Could not remove the profile photo, please try again")
    import cv_store
    import storage as storage_module
    cv_store.delete_user_documents(u["id"])   # removes the stored CV files and extraction drafts too
    # Older avatars that were replaced but never cleaned up live under the same
    # folder; a failed delete is recorded and retried by the background sweeper.
    storage_module.delete_or_defer(f"avatars/{int(u['id'])}/", is_prefix=True)
    touched = purge_user_data(u["id"])
    run("DELETE FROM users WHERE id=?", (u["id"],))
    # Pseudonymised audit entry: the account is gone, the action is still traceable.
    audit(None, "delete_account", "pseudonym:" + hashlib.sha256(str(u["id"]).encode()).hexdigest()[:16])
    return {"deleted": True, "tables": touched}


# ------------------------------------------------------------------ CV intelligence
def read_upload(name: str, data: bytes) -> str:
    """CV text for the skill-extraction flow. Same reader as profile creation
    (headers, tables, OCR for scanned pages, PDF links), minus the link footer."""
    n = (name or "").lower()
    if len(data) > 2_000_000: raise HTTPException(413, "File too large (max 2 MB)")
    if not n.endswith((".pdf", ".docx", ".txt", ".md")):
        raise HTTPException(415, "Upload PDF, DOCX or TXT (or paste text)")
    text, _ = read_profile_cv(name, data)
    return _strip_link_footer(text)


LINK_FOOTER_MARKER = "\n\nLINKS FOUND IN DOCUMENT:"


def _strip_link_footer(text: str) -> str:
    """Drop the appended link list; links are PII-bearing and handled separately."""
    return (text or "").split(LINK_FOOTER_MARKER, 1)[0].rstrip()


def _redacted_link_block(links: list[str], known_names=()) -> str:
    """Link list safe for an LLM prompt: every URL and identifier is redacted."""
    if not links:
        return ""
    redacted, _ = E.redact("\n".join(links), known_names=known_names, assume_first_line_name=False)
    return redacted


def llm_extract(redacted: str):
    """Optional LLM extraction. Input is already PII-redacted. Output is schema-validated; one retry; else fall back to rules."""
    system = (Path(__file__).parent / "prompts" / "skill_extract.v1.md").read_text()
    import ai_routing
    prompt = "<cv>\n" + redacted[:12000] + "\n</cv>"
    for _ in range(2):
        # Shared AI budget guard: estimate generously (chars/3 tokens in, the
        # full max_tokens out) and fall back to the rule extractor when the
        # call would overrun the budget.
        estimate = ai_routing.estimate_cost("anthropic", (len(system) + len(prompt)) // 3, 800)
        if not ai_routing.can_spend(estimate):
            log.warning("LLM extraction skipped: AI budget exhausted")
            return None
        try:
            r = httpx.post("https://api.anthropic.com/v1/messages", timeout=30,
                           headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                           json={"model": LLM_MODEL, "max_tokens": 800, "system": system, "messages": [{"role": "user", "content": prompt}]})
            r.raise_for_status()
            body = r.json()
            usage = body.get("usage") or {}
            ai_routing.record_usage("anthropic", LLM_MODEL, int(usage.get("input_tokens") or 0),
                                    int(usage.get("output_tokens") or 0), purpose="legacy_cv_skill_extract")
            text = "".join(b.get("text", "") for b in body["content"]).strip()
            text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
            skills = E.validate_llm_skills(json.loads(text).get("skills"))
            if skills: return skills
        except Exception as ex:
            log.warning("LLM extraction failed: %s", type(ex).__name__)
    return None


_URL_RE = re.compile(
    r"(?i)(?<![a-z0-9@._-])(?:https?://|www\.)?[a-z0-9][a-z0-9.-]*\.[a-z]{2,}"
    r"(?![a-z0-9.-])"
    r"(?:/[^\s<>\"']*)?"
)


# Contact links are personal data, not profile URLs: never turn them into
# "https://mailto:..." and never carry them into AI input.
_NON_WEB_SCHEMES = ("mailto:", "tel:", "sms:", "callto:", "fax:", "skype:", "whatsapp:")


def _normalize_profile_url(value: str) -> str:
    value = (value or "").strip().rstrip(".,;:!?)]}")
    if not value:
        return ""
    lowered = value.lower()
    if lowered.startswith(_NON_WEB_SCHEMES) or re.match(r"^[a-z][a-z0-9+-]*:(?!//)", lowered):
        return ""  # any non-web scheme (mailto:, tel:, javascript:, ...)
    if "@" in re.sub(r"^[a-z]+://", "", lowered).split("/", 1)[0]:
        return ""  # user@host is an email address (or credentials), not a profile link
    if value.startswith("//"):
        value = value[2:]
    value = re.sub(r"^https?://", "", value, flags=re.I)
    if value.lower().startswith("www."):
        value = value[4:]
    parsed = urlparse("https://" + value)
    if not parsed.hostname or "." not in parsed.hostname:
        return ""
    return "https://" + parsed.netloc.lower() + parsed.path + (
        "?" + parsed.query if parsed.query else ""
    ) + ("#" + parsed.fragment if parsed.fragment else "")


def _urls_in_text(text: str) -> list[str]:
    return list(dict.fromkeys(
        normalized
        for match in _URL_RE.findall(text or "")
        if (normalized := _normalize_profile_url(match))
    ))


def _append_document_links(text: str, links: list[str]) -> str:
    links = list(dict.fromkeys(url for url in links if url))
    if not links:
        return text
    return text.rstrip() + "\n\nLINKS FOUND IN DOCUMENT:\n" + "\n".join(links)


class _PdfEngineUnavailable(Exception):
    """Raised when the optional PyMuPDF engine is not installed."""


def _pdf_text_pymupdf(data: bytes):
    """Extract PDF text with PyMuPDF, OCR-ing pages that have no text layer."""
    try:
        import fitz
    except ImportError as ex:  # PyMuPDF is optional in local development
        raise _PdfEngineUnavailable(str(ex)) from ex

    pdf = fitz.open(stream=data, filetype="pdf")
    if pdf.needs_pass:
        raise HTTPException(422, "Password-protected PDFs are not supported")
    if pdf.page_count > 10:
        raise HTTPException(413, "CV PDF must contain 10 pages or fewer")

    page_texts: list[str] = []
    ocr_pages: list[int] = []
    links: list[str] = []
    try:
        for page_number, page in enumerate(pdf, start=1):
            text = (page.get_text("text") or "").strip()
            links.extend(_urls_in_text(text))

            if len(text) < 40:
                try:
                    import pytesseract
                    from PIL import Image

                    pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                    image = Image.open(io.BytesIO(pixmap.tobytes("png")))
                    preferred = os.getenv("TESSERACT_LANG", "eng+ben")
                    ocr_text = ""
                    for lang in (preferred, "eng"):
                        try:
                            ocr_text = pytesseract.image_to_string(image, lang=lang).strip()
                            if ocr_text:
                                break
                        except Exception as lang_ex:
                            log.warning("OCR lang=%s failed on page %s: %s",
                                        lang, page_number, type(lang_ex).__name__)
                    if ocr_text:
                        text = ocr_text
                        ocr_pages.append(page_number)
                except ImportError:
                    pass  # OCR dependencies absent: keep whatever text exists
                except Exception as ex:
                    log.warning("OCR failed on page %s: %s", page_number, type(ex).__name__)

            if text:
                page_texts.append(f"[Page {page_number}]\n{text}")
    finally:
        pdf.close()
    return page_texts, ocr_pages, links


def _pdf_text_pypdf(data: bytes):
    """Extract PDF text and link annotations with pypdf (no native dependencies)."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if getattr(reader, "is_encrypted", False):
        raise HTTPException(422, "Password-protected PDFs are not supported")
    if len(reader.pages) > 10:
        raise HTTPException(413, "CV PDF must contain 10 pages or fewer")

    page_texts: list[str] = []
    links: list[str] = []
    for page_number, page in enumerate(reader.pages, start=1):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        if text:
            page_texts.append(f"[Page {page_number}]\n{text}")
            links.extend(_urls_in_text(text))
        try:
            for annotation in page.get("/Annots", []) or []:
                annotation = annotation.get_object()
                action = annotation.get("/A")
                if not action:
                    continue
                target = action.get_object().get("/URI")
                if target:
                    normalized = _normalize_profile_url(str(target))
                    if normalized:
                        links.append(normalized)
        except Exception:
            continue
    return page_texts, links


_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


def _docx_lines(root) -> list[str]:
    """Visible text lines of one WordprocessingML part, in reading order.

    Tabs become a space and line breaks a newline, so "Engineer<tab>2021"
    does not collapse into "Engineer2021". Text boxes are stored twice (modern
    shape + legacy VML fallback); the fallback copy is skipped, as are
    formatting properties (their <w:tab> elements are tab stops, not text),
    deleted tracked-change text and field codes.
    """
    lines: list[str] = []
    skipped = {_MC_FALLBACK, _W_NS + "pPr", _W_NS + "rPr", _W_NS + "sectPr",
               _W_NS + "delText", _W_NS + "instrText", _W_NS + "del"}

    def walk(node, buffer: list[str]):
        for child in node:
            tag = child.tag
            if tag in skipped:
                continue
            if tag == _W_NS + "p":
                inner: list[str] = []
                walk(child, inner)
                for line in "".join(inner).split("\n"):
                    line = re.sub(r"[ \t ]+", " ", line).strip()
                    if line:
                        lines.append(line)
                continue
            if tag == _W_NS + "t":
                buffer.append(child.text or "")
            elif tag == _W_NS + "tab":
                buffer.append("\t")
            elif tag in (_W_NS + "br", _W_NS + "cr"):
                buffer.append("\n")
            elif tag == _W_NS + "noBreakHyphen":
                buffer.append("-")
            walk(child, buffer)

    walk(root, [])
    return lines


def read_profile_cv(filename: str, data: bytes):

    """
    Read a PDF or DOCX CV.
    Embedded PDF text is preferred; OCR is only used for image-based pages.
    """
    name = (filename or "").lower()

    if len(data) > 5_000_000:
        raise HTTPException(413, "CV file must be 5 MB or smaller")

    if name.endswith(".pdf"):
        if not data.startswith(b"%PDF-"):
            raise HTTPException(415, "Invalid PDF file")

        page_texts: list[str] = []
        ocr_pages: list[int] = []
        links: list[str] = []
        parser_name = ""

        # Prefer PyMuPDF (fast, and the only path that can OCR a scanned page).
        try:
            page_texts, ocr_pages, links = _pdf_text_pymupdf(data)
            parser_name = "pymupdf"
        except _PdfEngineUnavailable:
            parser_name = ""
        except HTTPException:
            raise
        except Exception as ex:
            log.warning("PyMuPDF parsing failed: %s", type(ex).__name__)

        # Pure-Python fallback (pypdf) so a PDF still works when PyMuPDF is not
        # installed or fails on the file.
        if not "".join(page_texts).strip():
            try:
                fallback_texts, fallback_links = _pdf_text_pypdf(data)
                if fallback_texts:
                    page_texts = fallback_texts
                    parser_name = parser_name or "pypdf"
                links.extend(fallback_links)
            except HTTPException:
                raise
            except Exception as ex:
                log.warning("pypdf parsing failed: %s", type(ex).__name__)

        links = list(dict.fromkeys(links))
        raw_text = _append_document_links("\n\n".join(page_texts), links)

        if len(raw_text.strip()) < 30:
            raise HTTPException(
                422,
                "We could not find selectable text in this PDF. It may be a scan or "
                "an image-only export. Upload a DOCX/TXT file, or paste the CV text.",
            )

        return raw_text, {
            "parser": parser_name or "pypdf",
            "ocr_used": bool(ocr_pages),
            "ocr_pages": ocr_pages,
            "links_found": links,
        }

    if name.endswith(".docx"):
        if not data.startswith(b"PK"):
            raise HTTPException(415, "Invalid DOCX file")

        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = archive.namelist()

                if "word/document.xml" not in names:
                    raise HTTPException(422, "Invalid DOCX document")

                if len(names) > 500:
                    raise HTTPException(422, "DOCX contains too many internal files")

                total_size = sum(item.file_size for item in archive.infolist())

                if total_size > 20_000_000:
                    raise HTTPException(413, "DOCX expands beyond the allowed size")

                xml = archive.read("word/document.xml")
                relations = (
                    archive.read("word/_rels/document.xml.rels")
                    if "word/_rels/document.xml.rels" in names
                    else b""
                )
                # Many CV templates put the name, email and phone in the page
                # header, so headers come first and footers last.
                headers = [archive.read(n) for n in sorted(names) if re.fullmatch(r"word/header\d*\.xml", n)]
                footers = [archive.read(n) for n in sorted(names) if re.fullmatch(r"word/footer\d*\.xml", n)]

            import xml.etree.ElementTree as ET

            paragraphs = []
            seen_edge_lines = set()
            for part in headers:
                for line in _docx_lines(ET.fromstring(part)):
                    if line not in seen_edge_lines:  # first-page and default headers often repeat
                        seen_edge_lines.add(line)
                        paragraphs.append(line)
            paragraphs.extend(_docx_lines(ET.fromstring(xml)))
            for part in footers:
                for line in _docx_lines(ET.fromstring(part)):
                    if line not in seen_edge_lines:
                        seen_edge_lines.add(line)
                        paragraphs.append(line)

            raw_text = "\n".join(paragraphs)
            links = _urls_in_text(raw_text)
            if relations:
                relation_root = ET.fromstring(relations)
                for relation in relation_root:
                    target = relation.attrib.get("Target", "")
                    if (
                        relation.attrib.get("TargetMode") == "External"
                        or target.lower().startswith(("http://", "https://", "www."))
                    ):
                        normalized = _normalize_profile_url(target)
                        if normalized:
                            links.append(normalized)
            links = list(dict.fromkeys(links))
            raw_text = _append_document_links(raw_text, links)

            if len(raw_text.strip()) < 30:
                raise HTTPException(422, "Could not extract enough text from this DOCX")

            return raw_text, {
                "parser": "docx_xml",
                "ocr_used": False,
                "ocr_pages": [],
                "links_found": links,
            }

        except HTTPException:
            raise
        except Exception as ex:
            log.warning("DOCX parsing failed: %s", type(ex).__name__)
            raise HTTPException(422, "Could not read this DOCX file")

    if name.endswith((".txt", ".md")):
        try:
            raw_text = data.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            raise HTTPException(422, "Text CV must be encoded as UTF-8")
        if len(raw_text) < 30:
            raise HTTPException(422, "Could not extract enough text from this CV")
        links = _urls_in_text(raw_text)
        raw_text = _append_document_links(raw_text, links)
        return raw_text, {
            "parser": "utf8_text",
            "ocr_used": False,
            "ocr_pages": [],
            "links_found": links,
        }

    raise HTTPException(415, "Please upload a PDF, DOCX, TXT or MD file")


def extract_profile_fields(raw_text: str, identity: Optional[dict] = None):
    """
    Offline rule-based profile extraction used as the primary fallback when
    AI providers are unavailable. Fills as many fields as the CV text supports
    without inventing facts. identity may supply name/email from the account.
    """
    identity = identity or {}

    lines = [
        re.sub(r"\s+", " ", line).strip()
        for line in (raw_text or "").splitlines()
    ]
    lines = [line for line in lines if line]
    text = "\n".join(lines)
    low = text.lower()

    profile = {
        "name": str(identity.get("name") or "").strip(),
        "email": str(identity.get("email") or "").strip(),
        "phone": "",
        "headline": "",
        "location": "",
        "summary": "",
        "linkedin": "",
        "github": "",
        "portfolio": "",
        "education": [],
        "experience": [],
        "projects": [],
        "skills": [],
        "certifications": [],
        "achievements": [],
        "languages": [],
        "references": [],
        "volunteer": [],
        "preferences": {
            "job_types": [],
            "work_mode": "",
            "locations": [],
        },
    }
    evidence = []

    def add_evidence(field, value, confidence, snippet=""):
        if value is None:
            return
        if isinstance(value, str) and not value.strip():
            return
        evidence.append({
            "field": field,
            "value": json.dumps(value, ensure_ascii=False)
            if isinstance(value, (list, dict))
            else str(value),
            "confidence": confidence,
            "source_snippet": (snippet or str(value))[:600],
            "source_location": "CV text",
            "source": "deterministic_parser",
        })

    # ---- Contact ----
    email_match = re.search(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
        text,
    )
    if email_match:
        profile["email"] = email_match.group(0)
        add_evidence("email", profile["email"], 0.99, email_match.group(0))

    phone_match = re.search(
        r"(?<!\w)(?:\+?\d[\d\s().-]{7,}\d)(?!\w)",
        text,
    )
    if phone_match:
        profile["phone"] = phone_match.group(0).strip()
        add_evidence("phone", profile["phone"], 0.85, phone_match.group(0))

    for url in _urls_in_text(text):
        parsed_url = urlparse(url)
        path_parts = [part for part in parsed_url.path.split("/") if part]
        if parsed_url.hostname == "linkedin.com" and len(path_parts) >= 2 and path_parts[0].lower() == "in":
            profile["linkedin"] = url
            add_evidence("linkedin", url, 0.98, url)
        elif (
            parsed_url.hostname == "github.com"
            and len(path_parts) == 1
            and path_parts[0].lower() not in {"features", "topics", "settings", "organizations"}
        ):
            profile["github"] = url
            add_evidence("github", url, 0.98, url)

    portfolio_match = re.search(
        r"(?i)\bportfolio\b\s*[:|,-]?\s*((?:https?://|www\.)?[a-z0-9][a-z0-9.-]*\.[a-z]{2,}(?:/[^\s<>\"']*)?)",
        text,
    )
    if portfolio_match:
        profile["portfolio"] = _normalize_profile_url(portfolio_match.group(1))
        add_evidence("portfolio", profile["portfolio"], 0.9, portfolio_match.group(1))

    # ---- Name (first non-contact short line) ----
    if not profile["name"]:
        for line in lines[:8]:
            if "@" in line or re.search(r"\d{3,}", line):
                continue
            if re.search(r"https?://|www\.", line, re.I):
                continue
            words = line.split()
            if 1 <= len(words) <= 5 and len(line) <= 60:
                if re.match(r"^[A-Za-z .'\-]+$", line):
                    profile["name"] = line.strip()
                    add_evidence("name", profile["name"], 0.70, line)
                    break

    # ---- Location (city/country style lines near the top) ----
    location_pattern = re.compile(
        r"\b("
        r"Dhaka|Chittagong|Chattogram|Sylhet|Khulna|Rajshahi|Barisal|"
        r"Rangpur|Mymensingh|Gazipur|Narayanganj|"
        r"Bangladesh|India|Pakistan|Nepal|Sri Lanka|"
        r"Remote|Hybrid|"
        r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?,\s*[A-Z]{2,}"
        r")\b",
    )
    for line in lines[:15]:
        if re.search(
            r"(?i)\b(permanent address|address|house|road|rd\.|flat|block|sector|village)\b",
            line,
        ):
            continue
        location_hint = location_pattern.search(line)
        if location_hint:
            profile["location"] = location_hint.group(0)
            add_evidence("location", profile["location"], 0.55, location_hint.group(0))
            break

    # ---- Section split ----
    section_aliases = {
        "summary": [
            "summary", "professional summary", "profile", "career objective",
            "objective", "about me", "about", "professional profile",
        ],
        "education": [
            "education", "academic qualification", "academic qualifications",
            "academic background", "academics",
        ],
        "experience": [
            "experience", "work experience", "employment history",
            "professional experience", "work history", "employment",
            "internships", "internship experience",
        ],
        "projects": [
            "projects", "personal projects", "academic projects",
            "key projects", "selected projects", "project experience",
        ],
        "skills": [
            "skills", "technical skills", "core skills", "key skills",
            "technologies", "tech stack", "tools", "competencies",
        ],
        "certifications": [
            "certifications", "certificates", "licenses", "credentials",
            "professional certifications",
        ],
        "achievements": [
            "achievements", "awards", "honors", "accomplishments",
            "awards and achievements",
        ],
        "languages": [
            "languages", "language proficiency", "spoken languages",
        ],
    }

    def normalise_heading(line: str) -> str:
        return re.sub(r"[^a-z ]", "", line.lower()).strip()

    heading_lookup = {}
    for section, aliases in section_aliases.items():
        for alias in aliases:
            heading_lookup[normalise_heading(alias)] = section

    sections: dict = {}
    current_section = None
    for line in lines:
        heading = normalise_heading(line)
        if heading in heading_lookup and len(line) < 80:
            current_section = heading_lookup[heading]
            sections.setdefault(current_section, [])
            continue
        # Standalone ALL-CAPS heading ends the previous section if unknown
        if (
            current_section
            and len(line) < 50
            and line.isupper()
            and re.search(r"[A-Z]", line)
            and heading not in heading_lookup
        ):
            current_section = None
            continue
        if current_section:
            sections.setdefault(current_section, []).append(line)

    # ---- Summary / headline ----
    summary_lines = [
        line for line in sections.get("summary", [])
        if not re.match(
            r"(?i)^\s*(?:gender|dob|date of birth|religion|permanent address)\s*[:\-]",
            line,
        )
    ]
    if summary_lines:
        summary = " ".join(summary_lines)[:3000]
        profile["summary"] = summary
        add_evidence("summary", summary, 0.75, " ".join(summary_lines)[:600])
        # First sentence often works as headline
        first = re.split(r"[.!?]\s+", summary, maxsplit=1)[0].strip()
        if 10 <= len(first) <= 120:
            profile["headline"] = first
            add_evidence("headline", first, 0.55, first)

    if not profile["headline"]:
        title_match = re.search(
            r"\b("
            r"(?:Senior |Junior |Lead |Principal |Staff )?"
            r"(?:Software|Full[- ]?Stack|Frontend|Backend|Data|Machine Learning|ML|AI|"
            r"DevOps|Cloud|Mobile|Android|iOS|Web|QA|Security)?"
            r"\s*(?:Engineer|Developer|Analyst|Scientist|Intern|Designer|Architect|"
            r"Manager|Consultant|Specialist)"
            r")\b",
            text,
            re.I,
        )
        if title_match:
            profile["headline"] = title_match.group(1).strip()
            add_evidence("headline", profile["headline"], 0.60, title_match.group(0))

    # ---- Education ----
    degree_re = re.compile(
        r"\b("
        r"B\.?Sc\.?|M\.?Sc\.?|B\.?S\.?|M\.?S\.?|B\.?A\.?|M\.?A\.?|"
        r"Bachelors?(?:\s+of\s+Science|\s+of\s+Arts)?|"
        r"Masters?(?:\s+of\s+Science|\s+of\s+Arts)?|"
        r"Ph\.?D\.?|Doctorate|Diploma|HSC|SSC|A[- ]?Level|O[- ]?Level|"
        r"Bachelor(?:'s)?|Master(?:'s)?"
        r")\b",
        re.I,
    )
    institution_words = (
        "university", "college", "institute", "school", "academy",
        "polytechnic", "varsity",
    )
    year_re = re.compile(r"\b(19|20)\d{2}\b")

    education_lines = sections.get("education", [])
    if not education_lines:
        # Fallback: scan whole text for degree + institution patterns
        for line in lines:
            if degree_re.search(line) and any(w in line.lower() for w in institution_words):
                education_lines.append(line)

    seen_edu = set()
    for line in education_lines:
        key = line.lower()[:80]
        if key in seen_edu:
            continue
        seen_edu.add(key)

        degree_m = degree_re.search(line)
        years = year_re.findall(line)
        # findall with groups returns tuples; normalize
        year_nums = re.findall(r"\b(?:19|20)\d{2}\b", line)
        institution = ""
        for word in institution_words:
            if word in line.lower():
                # take a chunk around the institution word
                institution = line[:200]
                break
        if not institution and degree_m:
            institution = line[:200]

        if not (degree_m or any(w in line.lower() for w in institution_words)):
            continue

        item = {
            "degree": degree_m.group(0) if degree_m else "",
            "field_of_study": "",
            "institution": institution[:160] if institution else line[:160],
            "location": "",
            "start_date": year_nums[0] if len(year_nums) >= 2 else "",
            "end_date": year_nums[-1] if year_nums else "",
            "graduation_year": year_nums[-1] if year_nums else "",
            "grade": "",
            "description": line[:500],
        }
        # Field of study heuristics
        field_m = re.search(
            r"(?:in|of)\s+([A-Za-z][A-Za-z &/]{2,40})(?:\s+from|\s*$|,)",
            line,
            re.I,
        )
        if field_m:
            item["field_of_study"] = field_m.group(1).strip()[:80]

        grade_m = re.search(
            r"(?:CGPA|GPA|Grade)\s*[:=]?\s*([0-9.]+(?:\s*/\s*[0-9.]+)?)",
            line,
            re.I,
        )
        if grade_m:
            item["grade"] = grade_m.group(1).strip()

        profile["education"].append(item)
        add_evidence("education", item, 0.70, line)

    # ---- Experience ----
    experience_lines = sections.get("experience", [])
    # Group consecutive lines into job blocks separated by blank-ish boundaries
    job_blocks: list[list[str]] = []
    current_block: list[str] = []
    for line in experience_lines:
        # New block often starts with a title-like short line or company + date
        looks_like_header = (
            len(line) < 100
            and (
                bool(year_re.search(line))
                or bool(re.search(
                    r"\b(intern|engineer|developer|analyst|manager|assistant|"
                    r"associate|officer|consultant|trainee)\b",
                    line,
                    re.I,
                ))
            )
        )
        if looks_like_header and current_block and len(current_block) >= 1:
            job_blocks.append(current_block)
            current_block = [line]
        else:
            current_block.append(line)
    if current_block:
        job_blocks.append(current_block)

    date_chunk_re = re.compile(
        r"(?:,?\s*)?(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
        r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
        r"|\d{1,2}[/-]\d{1,2})?[.\s/-]*(?:19|20)\d{2}\s*[-–—to]+\s*"
        r"(?:Present|Current|Now|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
        r"[a-z]*\.?\s*(?:19|20)\d{2}|(?:19|20)\d{2})",
        re.I,
    )

    for block in job_blocks[:12]:
        header = block[0]
        body = " ".join(block[1:])[:2000] if len(block) > 1 else ""
        years = re.findall(r"\b(?:19|20)\d{2}\b", header + " " + body)
        is_current = bool(re.search(r"\b(present|current|now|ongoing)\b", header + " " + body, re.I))

        # Strip trailing date ranges so company parsing stays clean
        header_no_dates = date_chunk_re.sub("", header).strip(" |,-–—")
        if not header_no_dates:
            header_no_dates = header

        title_m = re.search(
            r"\b("
            r"(?:Senior |Junior |Lead |Principal |Staff |Associate )?"
            r"(?:Software |Full[- ]?Stack |Frontend |Backend |Data |ML |AI )?"
            r"(?:Engineer|Developer|Analyst|Scientist|Intern|Designer|"
            r"Architect|Manager|Consultant|Specialist|Officer|Assistant|"
            r"Trainee|Coordinator)"
            r"(?:\s+Intern)?"
            r")\b",
            header_no_dates,
            re.I,
        )
        company = ""
        # Prefer explicit separators: @, " at ", |, " - "
        company_m = re.search(
            r"(?:@|\bat\b|\||\s[-–—]\s)\s*([A-Za-z0-9][A-Za-z0-9 .,&'()-]{1,60})",
            header_no_dates,
            re.I,
        )
        if company_m:
            company = company_m.group(1).strip(" ,-|–—")
            # Drop residual date tokens from company
            company = re.sub(
                r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b",
                "",
                company,
                flags=re.I,
            ).strip(" ,-|")
            company = re.sub(r"\b(?:19|20)\d{2}\b", "", company).strip(" ,-|")
        elif title_m:
            # Remainder of the header after the title is often the company
            after = header_no_dates[title_m.end():].strip(" ,-|–—@")
            after = re.sub(r"^(?:at\s+)", "", after, flags=re.I).strip()
            if after and not re.match(r"^(?:19|20)\d{2}", after):
                company = after[:120]

        job_title = title_m.group(0).strip() if title_m else header_no_dates[:120]
        # Prefer longer title phrase when "Software Engineer Intern" style
        long_title = re.search(
            r"\b((?:Senior |Junior |Lead |Principal |Staff |Associate )?"
            r"[A-Za-z][A-Za-z /&-]{0,40}"
            r"(?:Engineer|Developer|Analyst|Scientist|Intern|Designer|"
            r"Architect|Manager|Consultant|Specialist|Officer|Assistant|"
            r"Trainee|Coordinator)(?:\s+Intern)?)\b",
            header_no_dates,
            re.I,
        )
        if long_title and len(long_title.group(1)) > len(job_title):
            job_title = long_title.group(1).strip()

        item = {
            "job_title": job_title[:120],
            "company": company[:120],
            "location": "",
            "employment_type": "",
            "start_date": years[0] if years else "",
            "end_date": "Present" if is_current else (years[-1] if years else ""),
            "is_current": is_current,
            "duration_months": 0,
            "description": body or header[:500],
            "achievements": [],
            "technologies": [],
        }
        if re.search(r"\bintern\b", header, re.I):
            item["employment_type"] = "Internship"
        elif re.search(r"\bfull[- ]?time\b", header, re.I):
            item["employment_type"] = "Full-time"
        elif re.search(r"\bpart[- ]?time\b", header, re.I):
            item["employment_type"] = "Part-time"

        profile["experience"].append(item)
        add_evidence("experience", item, 0.60, header)

    # ---- Projects ----
    for line in sections.get("projects", [])[:20]:
        cleaned = line.strip()
        if len(cleaned) < 3:
            continue
        item = {
            "name": cleaned[:160],
            "url": "",
        }
        profile["projects"].append(item)
        add_evidence("projects", item, 0.55, line)

    # ---- Skills (taxonomy + free-form from skills section) ----
    skill_seen = set()
    for sid, meta in TAXONOMY.items():
        for alias in meta.get("aliases", []) + [meta.get("name", "")]:
            alias = (alias or "").strip()
            if len(alias) < 2:
                continue
            if re.search(
                r"(?<![a-z0-9])" + re.escape(alias.lower()) + r"(?![a-z0-9])",
                low,
            ):
                if sid in skill_seen:
                    break
                skill_seen.add(sid)
                item = {
                    "name": meta["name"],
                    "category": "Technical",
                    "source_snippet": alias[:120],
                    "status": "claimed",
                }
                profile["skills"].append(item)
                add_evidence("skills", item, 0.70, alias)
                break

    # Extra skills from the skills section (comma / bullet separated)
    for line in sections.get("skills", []):
        parts = re.split(r"[,|•·/]| {2,}", line)
        for part in parts:
            name = part.strip(" -•*·\t")
            if not (2 <= len(name) <= 40):
                continue
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9 .+#\-]{1,38}$", name):
                continue
            key = name.lower()
            if key in skill_seen:
                continue
            skill_seen.add(key)
            item = {
                "name": name,
                "category": "Technical",
                "source_snippet": name,
                "status": "claimed",
            }
            profile["skills"].append(item)
            add_evidence("skills", item, 0.55, name)

    # ---- Certifications ----
    for line in sections.get("certifications", [])[:15]:
        cleaned = line.lstrip("•-*–—0123456789. ").strip()
        if len(cleaned) < 3:
            continue
        item = {
            "name": cleaned[:160],
            "issuer": "",
            "issue_date": "",
            "expiry_date": "",
            "credential_id": "",
            "credential_url": "",
        }
        years = re.findall(r"\b(?:19|20)\d{2}\b", cleaned)
        if years:
            item["issue_date"] = years[0]
        issuer_m = re.search(r"\b(?:by|from|issued by)\s+([A-Za-z0-9 .,&-]{2,60})", cleaned, re.I)
        if issuer_m:
            item["issuer"] = issuer_m.group(1).strip()
        profile["certifications"].append(item)
        add_evidence("certifications", item, 0.55, line)

    # ---- Achievements ----
    for line in sections.get("achievements", [])[:15]:
        cleaned = line.lstrip("•-*–—0123456789. ").strip()
        if len(cleaned) < 3:
            continue
        years = re.findall(r"\b(?:19|20)\d{2}\b", cleaned)
        item = {
            "title": cleaned[:160],
            "description": cleaned[:500],
            "date": years[0] if years else "",
        }
        profile["achievements"].append(item)
        add_evidence("achievements", item, 0.50, line)

    # ---- Languages ----
    for line in sections.get("languages", [])[:10]:
        parts = re.split(r"[,|•·;]", line)
        for part in parts:
            name = part.strip(" -•*")
            if not (2 <= len(name) <= 40):
                continue
            # Strip proficiency in parentheses
            prof = ""
            pm = re.search(r"\(([^)]+)\)", name)
            if pm:
                prof = pm.group(1).strip()
                name = name[: pm.start()].strip()
            if not name:
                continue
            item = {"name": name[:60], "proficiency": prof[:40]}
            profile["languages"].append(item)
            add_evidence("languages", item, 0.55, part)

    from ai_providers import normalize_profile

    canonical = normalize_profile({**profile, "evidence": []})["profile"]
    return canonical, evidence


_SKILL_CANONICAL = {
    "git": "Git & GitHub",
    "github": "Git & GitHub",
    "gitlab": "Git & GitHub",
    "js": "JavaScript (ES6+)",
    "javascript": "JavaScript (ES6+)",
    "es6": "JavaScript (ES6+)",
    "ecmascript6": "JavaScript (ES6+)",
    "react": "React.js",
    "reactjs": "React.js",
    "node": "Node.js",
    "nodejs": "Node.js",
    "typescript": "TypeScript",
    "ts": "TypeScript",
}

_TAXONOMY_SKILL_CATEGORIES = {
    "sql": "Database",
    "mongodb": "Database",
    "neo4j": "Database",
    "redis": "Database",
    "python": "Language",
    "javascript": "Language",
    "java": "Language",
    "cpp": "Language",
    "csharp": "Language",
    "html_css": "Frontend",
    "docker": "Tool",
    "kubernetes": "Tool",
    "aws": "Tool",
    "azure": "Tool",
    "gcp": "Tool",
    "git": "Tool",
    "excel": "Tool",
    "visualization": "Tool",
    "linux": "Tool",
}


def _skill_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").casefold())


def _skill_aliases() -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    aliases = {}
    for taxonomy_id, entry in TAXONOMY.items():
        canonical = _SKILL_CANONICAL.get(taxonomy_id, entry["name"])
        category = _TAXONOMY_SKILL_CATEGORIES.get(taxonomy_id, "Other")
        for alias in [entry["name"], *entry.get("aliases", [])]:
            aliases[_skill_key(alias)] = (canonical, category)
    for alias, canonical in _SKILL_CANONICAL.items():
        category = "Tool" if canonical == "Git & GitHub" else "Language"
        if canonical == "React.js":
            category = "Frontend"
        elif canonical == "Node.js":
            category = "Backend"
        aliases[_skill_key(alias)] = (canonical, category)
        aliases[_skill_key(canonical)] = (canonical, category)
    return aliases, {canonical: category for canonical, category in aliases.values()}


def _profile_item_name(field: str, item: dict) -> str:
    return str(item.get({
        "education": "institution",
        "experience": "company",
        "projects": "name",
        "skills": "name",
        "certifications": "name",
        "achievements": "title",
        "languages": "name",
        "volunteer": "organization",
    }.get(field, "name"), "") or "").strip()


def _dedupe_key(value: str) -> str:
    return re.sub(r"[\W_]+", "", (value or "").casefold(), flags=re.UNICODE)


def _date_parts(value: str) -> tuple[Optional[int], Optional[int]]:
    value = (value or "").strip()
    month_names = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }
    match = re.search(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(19|20)\d{2}\b",
        value,
        re.I,
    )
    if match:
        year = int(re.search(r"(?:19|20)\d{2}", match.group(0)).group(0))
        month = month_names[match.group(1)[:3].lower()]
        return year, month
    year_match = re.search(r"\b((?:19|20)\d{2})\b", value)
    if year_match:
        return int(year_match.group(1)), None
    return None, None


def _experience_duration(item: dict) -> tuple[int, bool]:
    month = (
        r"(?:January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\.?\s+"
    )
    year_or_month = rf"(?:{month})?(?:19|20)\d{{2}}"
    text = " ".join(
        str(item.get(field) or "")
        for field in ("start_date", "end_date", "description")
    )
    date_range = re.search(
        rf"(?i)(?P<start>{year_or_month})\s*(?:[-–—]|\bto\b)\s*"
        rf"(?P<end>Present|Current|Now|{year_or_month})",
        text,
    )
    current = bool(item.get("current")) or bool(
        re.search(r"\b(present|current|now|ongoing|on going)\b",
                  " ".join(str(item.get(field) or "") for field in ("company", "end_date", "description")),
                  re.I)
    )
    start = item.get("start_date", "")
    end = item.get("end_date", "")
    if date_range:
        start = date_range.group("start").strip()
        end = date_range.group("end").strip()
        item["start_date"] = start[:20]
        item["end_date"] = end[:20]
        current = current or bool(re.search(r"\b(present|current|now)\b", end, re.I))
    if current and not end:
        end = "Present"
        item["end_date"] = end
    start_year, start_month = _date_parts(str(start))
    if current:
        end_year, end_month = date.today().year, date.today().month
    else:
        end_year, end_month = _date_parts(str(end))
    if start_year is None or end_year is None:
        return 0, current
    if start_month is None or end_month is None:
        months = (end_year - start_year) * 12 + 1
    else:
        months = (end_year - start_year) * 12 + end_month - start_month + 1
    return max(0, min(months, 600)), current


def clean_profile(profile: dict) -> dict:
    """Canonicalize CV fields, remove parser noise, and deduplicate sections."""
    from ai_providers import empty_profile, normalize_profile, normalize_project

    canonical = {**empty_profile(), **(profile or {})}
    canonical["projects"] = [
        normalize_project(item)
        for item in canonical.get("projects", [])
        if isinstance(item, dict)
    ]
    normalized_experience = []
    for source_item in canonical.get("experience", []):
        if not isinstance(source_item, dict):
            normalized_experience.append(source_item)
            continue
        item = dict(source_item)
        item["duration_months"], item["current"] = _experience_duration(item)
        normalized_experience.append(item)
    canonical["experience"] = normalized_experience
    cleaned = normalize_profile({**canonical, "evidence": []})["profile"]

    def normalized_name(value: str) -> str:
        value = re.sub(r"\s+", " ", (value or "")).strip()
        if (
            re.match(r"^[\s●•*\-−]", value)
            or "[page" in value.casefold()
            or "tech stack" in value.casefold()
            or value.casefold().strip(" :-") == "tech stack"
            or (field == "projects" and value.endswith((".", ":", ";")))
            or len(value) < 3
            or len(value) > 120
        ):
            return ""
        return value

    for field in (
        "education", "experience", "projects", "skills", "certifications",
        "achievements", "languages", "volunteer",
    ):
        results, seen = [], []
        for original in cleaned.get(field, []):
            item = dict(original)
            if field == "experience":
                company = item.get("company", "")
                stripped = re.sub(
                    r"\s*[-–—]\s*(?:on\s*going|ongoing|present|current)\s*$",
                    "",
                    company,
                    flags=re.I,
                ).strip()
                if stripped != company.strip():
                    item["company"] = stripped
                    item["current"] = True
                item["duration_months"], item["current"] = _experience_duration(item)
            name = normalized_name(_profile_item_name(field, item))
            if not name:
                continue
            if field == "education":
                institution = item.get("institution", "")
                if not re.search(
                    r"\b(university|college|institute|school|academy|polytechnic)\b",
                    institution,
                    re.I,
                ):
                    continue
            if field == "skills":
                aliases, canonical_categories = _skill_aliases()
                alias = aliases.get(_skill_key(name))
                if alias:
                    name, category = alias
                else:
                    name = name[:1].upper() + name[1:]
                    category = canonical_categories.get(name, "Other")
                item["name"] = name
                item["category"] = category if category in {
                    "Language", "Frontend", "Backend", "Database", "Tool", "Other",
                } else "Other"
                item["status"] = "claimed"
            elif field == "volunteer":
                item["organization"] = name
            elif field == "education":
                item["institution"] = name
            elif field == "experience":
                item["company"] = name
            elif field == "achievements":
                item["title"] = name
            else:
                item["name"] = name
            key = _dedupe_key(name)
            if any(key == other or key in other or other in key for other in seen):
                continue
            seen.append(key)
            if field == "skills" and len(results) >= 60:
                continue
            if field == "projects":
                item = {**normalize_project(item), "url": _normalize_profile_url(item.get("url", ""))}
            results.append(item)
        cleaned[field] = results

    for field in ("linkedin", "github", "portfolio"):
        cleaned[field] = _normalize_profile_url(cleaned.get(field, ""))
    for item in cleaned["certifications"]:
        item["credential_url"] = _normalize_profile_url(item.get("credential_url", ""))
    return cleaned


def _merge_profiles(ai_profile: dict, deterministic: dict) -> dict:
    """Use AI lists when valid; fall back to offline lists only when empty."""
    from ai_providers import empty_profile

    ai = clean_profile(ai_profile or {})
    offline = clean_profile(deterministic or {})
    merged = empty_profile()
    for field in (
        "name", "email", "phone", "headline", "location", "summary",
        "linkedin", "github", "portfolio",
    ):
        merged[field] = offline.get(field) or ai.get(field) or ""
    for field in (
        "education", "experience", "projects", "skills", "certifications",
        "achievements", "languages", "volunteer",
    ):
        merged[field] = ai[field] if ai.get(field) else offline.get(field, [])
    merged["references"] = []
    preferences = ai.get("preferences") or {}
    offline_preferences = offline.get("preferences") or {}
    for key in ("job_types", "work_mode", "locations"):
        merged["preferences"][key] = preferences.get(key) or offline_preferences.get(key) or (
            [] if key != "work_mode" else ""
        )
    return clean_profile(merged)


def _assign_project_links(profile: dict, links: list[str]) -> dict:
    """Attach document links only when the project title matches their URL."""
    projects = profile.get("projects", [])
    for project in projects:
        project["url"] = ""
    for url in links:
        normalized = _normalize_profile_url(url)
        if not normalized:
            continue
        parsed = urlparse(normalized)
        host = (parsed.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        parts = [part for part in parsed.path.split("/") if part]
        if host == "linkedin.com":
            if len(parts) >= 2 and parts[0].lower() == "in":
                profile["linkedin"] = normalized
            continue
        if host == "github.com" and len(parts) == 1:
            profile["github"] = normalized
            continue

        link_terms = {
            token for token in re.split(r"[^a-z0-9]+", host + " " + " ".join(parts))
            if len(token) > 2
        }
        best, best_score = None, 0
        for project in projects:
            project_terms = {
                token for token in re.split(r"[^a-z0-9]+", project.get("name", "").casefold())
                if len(token) > 2
            }
            score = len(link_terms & project_terms)
            if score > best_score:
                best, best_score = project, score
        if best and best_score:
            best["url"] = normalized
    return clean_profile(profile)


def profile_completeness(profile: dict) -> dict:
    """Measure filled profile sections only; this is not an employability score."""
    profile = profile or {}
    preferences = profile.get("preferences") or {}

    def scalar_pct(values: list) -> int:
        return round(100 * sum(bool(value) for value in values) / len(values)) if values else 0

    def items_pct(items: list, fields: tuple[str, ...]) -> int:
        if not items:
            return 0
        expected = len(items) * len(fields)
        filled = sum(
            bool(item.get(field))
            for item in items
            if isinstance(item, dict)
            for field in fields
        )
        return round(100 * filled / expected) if expected else 0

    sections = {
        "Personal Details": scalar_pct([
            profile.get("name"), profile.get("email"), profile.get("phone"),
            profile.get("location"),
        ]),
        "Career Snapshot": scalar_pct([profile.get("headline"), profile.get("summary")]),
        "Work Experience": items_pct(profile.get("experience", []), ("company", "title")),
        "Education": items_pct(profile.get("education", []), ("institution", "degree")),
        "Key Skills": 100 if profile.get("skills") else 0,
        "Availability & Job Preferences": scalar_pct([
            preferences.get("job_types"), preferences.get("work_mode"),
            preferences.get("locations"),
        ]),
        "Training & Certification": items_pct(
            profile.get("certifications", []), ("name",),
        ),
        "Projects": items_pct(profile.get("projects", []), ("name", "url")),
        "Language Skills": items_pct(profile.get("languages", []), ("name",)),
        "References": items_pct(profile.get("references", []), ("name", "relationship")),
        "Club & Volunteer Experience": max(
            items_pct(profile.get("achievements", []), ("title",)),
            items_pct(profile.get("volunteer", []), ("organization", "role")),
        ),
        "Portfolio & Social Links": scalar_pct([
            profile.get("linkedin"), profile.get("github"), profile.get("portfolio"),
        ]),
    }
    weights = {
        "Personal Details": 10,
        "Career Snapshot": 10,
        "Work Experience": 15,
        "Education": 10,
        "Key Skills": 15,
        "Availability & Job Preferences": 10,
        "Training & Certification": 5,
        "Projects": 15,
        "Language Skills": 3,
        "References": 0,
        "Club & Volunteer Experience": 3,
        "Portfolio & Social Links": 4,
    }
    optional_empty = {
        "Club & Volunteer Experience"
    } if not profile.get("achievements") and not profile.get("volunteer") else set()
    active_weight = sum(
        weight for name, weight in weights.items()
        if name not in optional_empty
    )
    total = round(
        sum(weights[name] * pct for name, pct in sections.items())
        / active_weight
    ) if active_weight else 0
    return {"total": total, "sections": sections}


def profile_review_summary(profile: dict, evidence: list[dict]) -> dict:
    """Return only review flags, not source snippets or the stored evidence list."""
    low_confidence = []
    for item in evidence:
        try:
            if float(item.get("confidence", 0)) < 0.6:
                field = str(item.get("field", "")).strip()
                if field and field not in low_confidence:
                    low_confidence.append(field)
        except (TypeError, ValueError):
            continue

    profile = profile or {}
    preferences = profile.get("preferences") or {}
    checks = [
        ("Personal Details", any(profile.get(key) for key in ("name", "email", "phone", "location"))),
        ("Career Snapshot", any(profile.get(key) for key in ("headline", "summary"))),
        ("Work Experience", bool(profile.get("experience"))),
        ("Education", bool(profile.get("education"))),
        ("Key Skills", bool(profile.get("skills"))),
        ("Availability & Job Preferences", any(
            preferences.get(key) for key in ("job_types", "work_mode", "locations")
        )),
        ("Training & Certification", bool(profile.get("certifications"))),
        ("Projects", bool(profile.get("projects"))),
        ("Language Skills", bool(profile.get("languages"))),
        ("References", bool(profile.get("references"))),
        ("Club & Volunteer Experience", bool(profile.get("achievements") or profile.get("volunteer"))),
        ("Portfolio & Social Links", any(profile.get(key) for key in ("linkedin", "github", "portfolio"))),
    ]
    return {
        "low_confidence_fields": low_confidence,
        "missing_fields": [name for name, found in checks if not found],
    }


def _cv_name_suggestion(raw_text: str, account_name: str = "") -> str:
    """Return a short, explicit name-like CV heading for candidate review."""
    non_name_headings = {
        "cv", "resume", "curriculum vitae", "profile", "professional profile",
        "summary", "contact", "skills", "education", "experience", "projects",
        "certifications", "achievements", "languages", "work experience",
    }
    for line in (raw_text or "").splitlines()[:8]:
        candidate = re.sub(r"\s+", " ", line).strip(" \t|,;")
        if (
            1 <= len(candidate.split()) <= 5
            and len(candidate) <= 80
            and re.fullmatch(r"[A-Za-z][A-Za-z .'\-]*", candidate)
            and candidate.casefold() not in non_name_headings
            and not re.search(
                r"\b(engineer|developer|analyst|scientist|intern|designer|manager|"
                r"consultant|architect|specialist|officer|objective|experience)\b",
                candidate,
                re.I,
            )
            and candidate.casefold() != account_name.strip().casefold()
        ):
            return candidate
    return ""


def _profile_value_for_evidence(profile: dict, field: str):
    value = profile
    for token in re.findall(r"[A-Za-z_]+|\d+", field.replace(".", ".")):
        if isinstance(value, dict):
            value = value.get(token)
        elif isinstance(value, list) and token.isdigit():
            index = int(token)
            value = value[index] if index < len(value) else None
        else:
            return None
        if value is None:
            return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value) if value not in (None, "") else None


def _cv_identity_signal(u: dict, raw_text: str) -> dict:
    """Derived CV-vs-account identity signal. No raw CV name or email is kept."""
    compared = ID.compare(u, ID.extract_identity((raw_text or "")[:30000]))
    return {
        "status": compared["status"],
        "score": compared.get("score"),
        "email_match": bool(compared.get("email_match")),
        "reasons": list(compared.get("reasons") or []),
        "checked_at": time.time(),
        "confirmed": compared["status"] == "match",
    }


def _record_cv_identity_signal(uid, signal: dict) -> None:
    """Queue (or clear) the human identity review exactly like the legacy CV flow.

    The signal never rejects anything by itself (AGENTS.md); it is a review cue.
    """
    if one("SELECT user_id FROM profiles WHERE user_id=?", (uid,)):
        run("UPDATE profiles SET identity=? WHERE user_id=?", (json.dumps(signal), uid))
    if signal["status"] in ("weak", "no_match", "unknown"):
        _queue_identity_review(uid, signal)
    else:
        _supersede_identity_reviews(uid, "A later CV upload matched the account holder.")


def _extract_cv_upload(u: dict, filename: str, file_bytes: bytes) -> dict:
    """Parse, extract and store one uploaded CV. Blocking: run it in a worker thread.

    Shared by first-time profile creation and later CV updates. The CV text is
    PII-redacted before it reaches any AI provider and is treated as data only.
    """
    raw_text, parser_info = read_profile_cv(filename, file_bytes)

    identity = {
        "name": u.get("name", "") or "",
        "email": u.get("email", "") or "",
    }
    # Same identity check as the legacy /api/cv flow (SB-004): read from the raw
    # CV before redaction; only the derived signal is kept, never the raw name.
    identity_signal = _cv_identity_signal(u, raw_text)
    deterministic_profile, deterministic_evidence = extract_profile_fields(
        raw_text,
        identity=identity,
    )
    suggested_name = _cv_name_suggestion(raw_text, identity["name"])
    if suggested_name:
        deterministic_evidence.append({
            "field": "name_suggestion",
            "value": suggested_name,
            "source_snippet": suggested_name,
            "source": "uploaded_cv",
            "confidence": 0.6,
        })

    # Keep extraction available offline when the deterministic parser finds
    # meaningful, evidence-backed fields; otherwise return an explicit failure.
    extraction_result = None
    ai_error = None
    links = parser_info.get("links_found", [])
    cv_body = _strip_link_footer(raw_text)
    redacted_text, _ = E.redact(cv_body, known_names=[identity["name"]])
    if links:
        # The deterministic parser keeps the real LinkedIn/GitHub URLs for the
        # profile fields; the AI only ever sees the redacted link list.
        redacted_text = (redacted_text.rstrip() + LINK_FOOTER_MARKER + "\n"
                         + _redacted_link_block(links, known_names=[identity["name"]]))
    from ai_providers import AIExtractionError, extract_cv_profile

    try:
        extraction_result = extract_cv_profile(
            redacted_text,
            identity=identity,
        )
    except AIExtractionError as ex:
        ai_error = str(ex)
        log.warning("CV AI extraction unavailable, using offline parser: %s", ai_error)

    if extraction_result:
        profile = _merge_profiles(
            extraction_result["profile"],
            deterministic_profile,
        )
        evidence = []
        for item in extraction_result.get("evidence") or []:
            if not isinstance(item, dict):
                continue
            field = str(item.get("field") or "")
            value = _profile_value_for_evidence(profile, field)
            if value:
                evidence.append({
                    **item,
                    "value": value,
                    "confidence": float(item.get("confidence", 0.85)),
                    "source": item.get("source", "ai_extraction"),
                })
        ai_collections = {
            "education", "experience", "projects", "skills",
            "certifications", "achievements", "languages",
        }
        for item in deterministic_evidence:
            field = str(item.get("field", ""))
            collection = field.split(".", 1)[0]
            if collection not in ai_collections or not extraction_result["profile"].get(collection):
                if field in {"phone", "email", "linkedin", "github", "portfolio", "name"} or collection not in ai_collections:
                    evidence.append(item)
        method = "cv_ai"
        ai_provider = extraction_result.get("provider", "")
        ai_model = extraction_result.get("model", "")
        message = (
            "CV processed with AI. Please review and correct your profile before confirming."
        )
    else:
        profile = clean_profile(deterministic_profile)
        evidence = deterministic_evidence
        method = "cv_offline"
        ai_provider = ""
        ai_model = ""
        message = (
            "AI providers were unavailable, so your profile was built with the offline parser. "
            "Please review carefully and fill any missing fields before confirming."
        )

    profile["name"] = suggested_name or profile.get("name") or identity["name"]
    profile["email"] = deterministic_profile.get("email") or identity["email"]
    for field in ("linkedin", "github", "portfolio"):
        profile[field] = deterministic_profile.get(field, "")
    profile = _assign_project_links(profile, links)
    profile["email"] = deterministic_profile.get("email") or identity["email"]
    profile = clean_profile(profile)

    meaningful_fields = (
        "phone", "headline", "location", "summary", "linkedin", "github",
        "portfolio", "education", "experience", "projects", "skills",
        "certifications", "achievements", "languages",
    )
    if not any(profile.get(field) for field in meaningful_fields):
        detail = (
            "The CV text was read, but no supported profile information could be extracted. "
            "Please try another CV or create your profile manually."
        )
        if ai_error:
            detail += f" AI extraction status: {ai_error}"
        raise HTTPException(422, detail)

    import cv_store
    from storage import StorageError

    try:
        document = cv_store.save_document(
            u["id"],
            filename,
            file_bytes,
            text=raw_text,
        )

        cv_store.add_extractions(
            u["id"],
            document["id"],
            evidence,
        )
        stored_evidence = cv_store.list_extractions(
            u["id"], document["id"]
        )

    except StorageError as ex:
        log.error("CV storage failed: %s", type(ex).__name__)
        raise HTTPException(
            503,
            "Could not store the CV. Please try again.",
        )

    _record_cv_identity_signal(u["id"], identity_signal)

    return {
        "identity": identity_signal,
        "profile": profile,
        "document": document,
        "stored_evidence": stored_evidence,
        "method": method,
        "message": message,
        "parser_info": parser_info,
        "ai_provider": ai_provider,
        "ai_model": ai_model,
        "ai_error": ai_error,
    }


def _extraction_payload(result: dict) -> dict:
    parser_info = result["parser_info"]
    return {
        "parser": parser_info["parser"],
        "ocr_used": parser_info["ocr_used"],
        "ocr_pages": parser_info["ocr_pages"],
        "ai_provider": result["ai_provider"],
        "ai_model": result["ai_model"],
        "ai_error": result["ai_error"],
        "fields_found": len(result["stored_evidence"]),
        **profile_review_summary(result["profile"], result["stored_evidence"]),
    }


def _document_payload(document: dict) -> dict:
    return {k: document[k] for k in ("id", "filename", "size_bytes", "status")}


MAX_CV_UPLOAD_BYTES = 5_000_000


def _read_bounded(file: UploadFile, limit: int, message: str) -> bytes:
    """Read at most ``limit`` bytes from an upload (sync: endpoints run in the threadpool)."""
    data = file.file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, message)
    return data


def _read_cv_upload(file: UploadFile) -> tuple[str, bytes]:
    filename = file.filename or "cv"
    # Parse first. Do not store files that fail basic validation/parsing.
    file_bytes = _read_bounded(file, MAX_CV_UPLOAD_BYTES, "CV file must be 5 MB or smaller")
    return filename, file_bytes


# The CV and evidence endpoints are plain ``def``: FastAPI runs them in its
# threadpool, so parsing, OCR, AI calls and database writes never block the
# event loop, and uploads are read with a hard byte bound.
@app.post("/api/cv/profile-extract")
def upload_cv_profile(
    file: UploadFile = File(...),
    u=Depends(current_user),
):
    need_consent(u)
    require_verified_email(u)

    role = one(
        "SELECT role FROM user_roles WHERE user_id=?",
        (u["id"],),
    )

    if role and role["role"] != "candidate":
        raise HTTPException(403, "Only candidates can create candidate profiles")

    # A confirmed profile must be updated through the normal profile endpoint.
    existing = one(
        "SELECT user_id FROM candidate_profiles WHERE user_id=?",
        (u["id"],),
    )

    if existing:
        raise HTTPException(
            409,
            "Your profile is already confirmed. Update it from My Profile.",
        )

    filename, file_bytes = _read_cv_upload(file)
    result = _extract_cv_upload(u, filename, file_bytes)
    profile, document, method, message = (
        result["profile"], result["document"], result["method"], result["message"],
    )

    now = time.time()

    # Store the extracted profile as a private draft.
    # This does NOT create a candidate_profiles row.
    run(
        """
        INSERT INTO candidate_profile_drafts(
            user_id,
            profile_json,
            status,
            method,
            document_id,
            created,
            updated
        )
        VALUES (?, ?, 'draft', ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            profile_json=excluded.profile_json,
            status='draft',
            method=excluded.method,
            document_id=excluded.document_id,
            updated=excluded.updated
        """,
        (
            u["id"],
            json.dumps(profile, ensure_ascii=False),
            method,
            document["id"],
            now,
            now,
        ),
    )

    audit(
        u["id"],
        "candidate_profile_cv_extracted",
        document["id"],
    )

    return {
        "ok": True,
        "status": "draft",
        "method": method,
        "profile": profile,
        "document": _document_payload(document),
        "extraction": _extraction_payload(result),
        "completeness": profile_completeness(profile),
        "identity": result["identity"],
        "message": message,
    }


@app.post("/api/cv/profile-update")
def update_cv_profile(
    file: UploadFile = File(...),
    draft_mode: bool = Form(False),
    u=Depends(current_user),
):
    """Extract CV suggestions for a confirmed profile or an editable manual draft.

    The file is parsed and stored like the first upload, but the confirmed
    profile is never overwritten here: the extracted values come back as a
    suggestion that the candidate reviews and saves from My Profile.
    """
    need_consent(u)
    require_verified_email(u)
    role = one("SELECT role FROM user_roles WHERE user_id=?", (u["id"],))
    if role and role["role"] != "candidate":
        raise HTTPException(403, "Only candidates can update a candidate CV")
    if draft_mode:
        draft = one("SELECT status FROM candidate_profile_drafts WHERE user_id=?", (u["id"],))
        confirmed = one("SELECT user_id FROM candidate_profiles WHERE user_id=?", (u["id"],))
        if not draft or draft["status"] != "draft" or confirmed:
            raise HTTPException(409, "Open your current profile before extracting CV suggestions.")
    elif not one("SELECT user_id FROM candidate_profiles WHERE user_id=?", (u["id"],)):
        raise HTTPException(409, "Create your profile first, then update your CV.")

    filename, file_bytes = _read_cv_upload(file)
    result = _extract_cv_upload(u, filename, file_bytes)
    audit(u["id"], "candidate_cv_updated", result["document"]["id"])
    return {
        "ok": True,
        "status": "suggestion",
        "method": result["method"],
        "profile": result["profile"],
        "document": _document_payload(result["document"]),
        "extraction": _extraction_payload(result),
        "identity": result["identity"],
        "message": result["message"],
    }


@app.get("/api/cv/documents")
def list_my_cv_documents(u=Depends(current_user)):
    """The candidate's own stored CV uploads, newest first (metadata only)."""
    import cv_store
    return {
        "documents": [
            {k: doc[k] for k in ("id", "filename", "size_bytes", "status", "created")}
            for doc in cv_store.list_documents(u["id"])
        ],
        "keep": cv_store.KEEP_DOCUMENTS_PER_USER,
    }


@app.post("/api/cv")
def upload_cv(text: str = Form(""), file: Optional[UploadFile] = File(None), u=Depends(current_user)):
    need_consent(u)
    require_verified_email(u)
    raw, file_bytes = text, None
    if file is not None:
        file_bytes = _read_bounded(file, MAX_CV_UPLOAD_BYTES, "CV file must be 5 MB or smaller")
        raw = read_upload(file.filename or "", file_bytes)
    raw = raw.strip()
    if len(raw) < 30: raise HTTPException(422, "CV text is too short")
    document = None
    import cv_store
    from storage import StorageError
    if file_bytes is not None:
        # Keep the original file and store the viewable PDF in the database.
        try:
            document = cv_store.save_document(u["id"], file.filename or "cv", file_bytes, text=raw)
        except StorageError as ex:
            log.error("CV storage failed: %s", ex)
            raise HTTPException(503, "Could not store the CV file, please try again")
        except ValueError as ex:
            log.error("CV document rejected: %s", ex)
            raise HTTPException(415, "Could not read that CV file")
    else:
        # Pasted CV text: store it as a document too, with a generated PDF so the
        # admin and recruiter panels always have something to open.
        try:
            document = cv_store.save_document(
                u["id"], "pasted-cv.txt", raw.encode("utf-8"), text=raw
            )
        except (StorageError, ValueError) as ex:
            log.warning("Could not persist the pasted CV: %s", ex)
            document = None
    redacted, counts = E.redact(raw[:30000], [u["name"]])
    # Identity is read from the raw CV, before redaction, and never stored as
    # raw PII: only the derived signal and masked identifiers are kept (SB-004).
    identity = ID.compare(u, ID.extract_identity(raw[:30000]))
    identity["checked_at"] = time.time()
    identity["confirmed"] = identity["status"] == "match"
    skills, source = (llm_extract(redacted) if ANTHROPIC_API_KEY else None), "llm"
    if not skills: skills, source = E.rule_extract(redacted), "rules"
    run("INSERT INTO profiles(user_id,redacted,redaction,extracted,source,confirmed,identity) VALUES (?,?,?,?,?,NULL,?) "
        "ON CONFLICT(user_id) DO UPDATE SET redacted=excluded.redacted,redaction=excluded.redaction,extracted=excluded.extracted,source=excluded.source,confirmed=NULL,identity=excluded.identity",
        (u["id"], redacted, json.dumps(counts), json.dumps(skills), source, json.dumps(identity)))
    audit(u["id"], "cv_parsed", source)
    if identity["status"] in ("weak", "no_match", "unknown"):
        _queue_identity_review(u["id"], identity)
    else:
        # A later upload can clear the underlying mismatch. Keep the old row for
        # history but remove it from the actionable queue.
        _supersede_identity_reviews(u["id"], "A later CV upload matched the account holder.")
    return {"redacted_preview": redacted[:1500], "redaction": counts, "skills": skills, "source": source,
            "identity": identity,
            "document": {k: document[k] for k in ("id", "filename", "size_bytes", "status")} if document else None,
            "taxonomy": [{"id": k, "name": v["name"]} for k, v in TAXONOMY.items()]}


@app.get("/api/cv/file")
def download_my_cv(document_id: Optional[str] = None, u=Depends(current_user)):
    """Return the stored PDF of the candidate's CV (their own data)."""
    import cv_store
    doc = cv_store.latest_pdf_for_document(u["id"], document_id) if document_id else cv_store.latest_pdf(u["id"])
    if not doc:
        raise HTTPException(404, "No CV PDF is stored for this account")
    return Response(
        content=doc["data"],
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'inline; filename="skillbridge-cv.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


IDENTITY_CONFIRMATION = (
    "This CV looks like it may belong to someone else. Confirm that this CV is yours "
    "to continue. The mismatch is recorded as a signal for human review and never "
    "rejects an application automatically."
)


_ACTIONABLE_IDENTITY_REVIEWS = ("open", "needs_review", "escalated")


def _identity_signature(identity) -> str:
    """The part of an identity signal that identifies *what* was compared, so a
    re-upload of the same CV is recognised. Timestamps are ignored."""
    if isinstance(identity, str):
        try:
            identity = json.loads(identity)
        except ValueError:
            return identity
    if not isinstance(identity, dict):
        return ""
    stable = {k: v for k, v in identity.items() if k not in ("checked_at", "confirmed")}
    return json.dumps(stable, sort_keys=True, default=str)


def _queue_identity_review(uid, identity):
    placeholders = ",".join("?" for _ in _ACTIONABLE_IDENTITY_REVIEWS)
    existing = one(
        f"SELECT id FROM identity_reviews WHERE user_id=? AND status IN ({placeholders}) "
        "ORDER BY created DESC LIMIT 1", (uid, *_ACTIONABLE_IDENTITY_REVIEWS)
    )
    if existing:
        run("UPDATE identity_reviews SET signal=?, created=? WHERE id=?",
            (json.dumps(identity), time.time(), existing["id"]))
        return existing["id"]
    # A reviewer already cleared this exact signal: re-uploading the same CV must
    # not put the candidate back in the queue.
    cleared = one("SELECT id,signal FROM identity_reviews WHERE user_id=? AND status='cleared' "
                  "ORDER BY reviewed_at DESC LIMIT 1", (uid,))
    if cleared and _identity_signature(cleared["signal"]) == _identity_signature(identity):
        return cleared["id"]
    rid = uuid.uuid4().hex
    run("INSERT INTO identity_reviews(id,user_id,status,signal,created,note) VALUES (?,?,?,?,?,?)",
        (rid, uid, "open", json.dumps(identity), time.time(), ""))
    audit(uid, "cv_identity_review_queued", rid)
    return rid


def _supersede_identity_reviews(uid, note):
    open_rows = allr("SELECT id FROM identity_reviews WHERE user_id=? AND status IN (?,?,?)", (uid, *_ACTIONABLE_IDENTITY_REVIEWS))
    for row in open_rows:
        run("UPDATE identity_reviews SET status='superseded', reviewed_at=?, note=? WHERE id=?",
            (time.time(), note, row["id"]))
        audit(uid, "cv_identity_review_superseded", row["id"])


class Confirm(BaseModel):
    skills: List[str]
    cv_identity_confirmed: bool = False


@app.put("/api/skills")
def confirm_skills(b: Confirm, u=Depends(current_user)):
    need_consent(u)
    profile_row = one("SELECT identity FROM profiles WHERE user_id=?", (u["id"],))
    if profile_row and profile_row["identity"]:
        try:
            signal = json.loads(profile_row["identity"])
        except (TypeError, ValueError):
            signal = {}
        if (
            signal.get("status") in ("weak", "no_match")
            and not signal.get("confirmed")
            and not b.cv_identity_confirmed
        ):
            raise HTTPException(409, IDENTITY_CONFIRMATION)
        if b.cv_identity_confirmed and not signal.get("confirmed"):
            signal["confirmed"] = True
            signal["confirmed_at"] = time.time()
            run("UPDATE profiles SET identity=? WHERE user_id=?", (json.dumps(signal), u["id"]))
            audit(u["id"], "cv_identity_confirmed", signal.get("status", ""))
            _queue_identity_review(u["id"], signal)
    ids = [s for s in dict.fromkeys(b.skills) if s in TAXONOMY]
    candidate_profile = one(
        "SELECT * FROM candidate_profiles WHERE user_id=?", (u["id"],)
    )
    if candidate_profile:
        profile = dict(candidate_profile)
        for key in ("skills", "experience", "projects"):
            profile[key] = json.loads(profile[key] or "[]")
        existing_ids = {
            entry["taxonomy_id"] for entry in profile_skill_entries(profile)
            if entry["taxonomy_id"]
        }
        for skill_id in ids:
            if skill_id not in existing_ids:
                profile["skills"].append({
                    "name": TAXONOMY[skill_id]["name"],
                    "category": "Other",
                    "status": "claimed",
                })
                existing_ids.add(skill_id)
        run(
            "UPDATE candidate_profiles SET skills=?,updated=? WHERE user_id=?",
            (json.dumps(profile["skills"]), time.time(), u["id"]),
        )
        ids = list(dict.fromkeys(
            entry["taxonomy_id"] for entry in profile_skill_entries(profile)
            if entry["taxonomy_id"]
        ))
        current_journey = one(
            "SELECT source FROM profiles WHERE user_id=?", (u["id"],)
        )
        if current_journey and current_journey["source"] != "profile":
            run(
                "UPDATE profiles SET confirmed=? WHERE user_id=?",
                (json.dumps(ids), u["id"]),
            )
            # Keep the candidate Skill graph aligned even when the stored CV
            # evidence predates the profile update.
            sync_cv_skill_nodes(u["id"], profile_cv_skills(profile, set(ids)))
        else:
            _, ids = sync_skill_journey(u["id"], profile)
    else:
        run(
            """INSERT INTO profiles(user_id,confirmed) VALUES (?,?)
               ON CONFLICT(user_id) DO UPDATE SET confirmed=excluded.confirmed""",
            (u["id"], json.dumps(ids)),
        )
        import graphrag as G
        sync_cv_skill_nodes(u["id"], [
            G.CVSkill(skill_id=skill_id, label=G.SKILL_LABELS[skill_id])
            for skill_id in ids if skill_id in G.SKILL_LABELS
        ])
    return {"confirmed": ids}

# ------------------------------------------------------------------ GraphRAG assessment blueprint
@app.post("/api/assessment/blueprint")
def generate_assessment_blueprint(u=Depends(current_user)):
    """Retrieve an auditable question set from the approved bank; no LLM question fabrication."""
    need_consent(u)
    prof = one("SELECT redacted,confirmed FROM profiles WHERE user_id=?", (u["id"],))
    if not prof or not prof["redacted"]:
        raise HTTPException(409, "Upload and analyse your CV before generating a CV-based assessment")
    confirmed = set(json.loads(prof["confirmed"] or "[]")) if prof["confirmed"] else set()
    if not confirmed:
        raise HTTPException(409, "Confirm your CV skills before generating the assessment")

    import graphrag as G
    from graphrag import build_assessment

    # Profile first: every confirmed profile/CV skill becomes a canonical CVSkill.
    # This is what keeps the assessment, skill journey, admin coverage and company
    # view aligned instead of re-guessing skills from raw text.
    candidate_profile = one("SELECT * FROM candidate_profiles WHERE user_id=?", (u["id"],))
    profile_data = {}
    if candidate_profile:
        profile_data = dict(candidate_profile)
        for key in ("skills", "experience", "projects"):
            profile_data[key] = json.loads(profile_data[key] or "[]")
    skills = profile_cv_skills(profile_data, confirmed)
    if not skills:
        # Legacy CV confirmations may not have a candidate_profiles row. Build the
        # canonical skill list directly from the confirmed taxonomy ids.
        skills = [
            G.CVSkill(skill_id=skill_id, label=G.SKILL_LABELS.get(skill_id, skill_id.replace("_", " ").title()),
                      evidence=(prof["redacted"] or "")[:300], confidence=0.9, source="cv")
            for skill_id in sorted(confirmed) if skill_id in G.SKILL_LABELS
        ]
    if not skills:
        raise HTTPException(422, "No confirmed technical skills were found in the profile or CV evidence")

    import enterprise as admin_data
    admin_data._seed_question_bank()
    rows = allr("SELECT * FROM question_bank WHERE status='active' AND subcategory != 'Legacy curated' ORDER BY created_at DESC")
    # Retake filter: never re-serve a question this candidate has already been asked.
    result = build_assessment(rows, skills, retrieval=True, exclude_ids=asked_question_ids(u["id"]))
    # Persist the CV -> Skill graph edges (HAS_SKILL) for every confirmed skill.
    sync_cv_skill_nodes(u["id"], skills)
    coverage = G.skill_coverage(rows)
    blueprint_id = uuid.uuid4().hex
    snapshot = {**result, "user_id": u["id"], "blueprint_id": blueprint_id,
                "mode": "profile_retake",
                "skill_coverage": {s.skill_id: coverage.get(s.skill_id, {}) for s in skills}}
    run("INSERT INTO assessment_blueprints(id,user_id,status,payload,created) VALUES (?,?,?,?,?)",
        (blueprint_id, u["id"], result["status"], json.dumps(snapshot), time.time()))
    audit(u["id"], "assessment_blueprint_generated",
          f"{blueprint_id};questions={result['total_questions']};status={result['status']};ms={result['retrieval_ms']};excluded={len(result.get('excluded_ids') or [])};uncovered={len(result.get('uncovered_skills') or [])}")
    return {
        "blueprint_id": blueprint_id, "status": result["status"], "mode": "profile_retake",
        "fundamental_count": result["fundamental_count"], "cv_count": result["cv_count"],
        "total_questions": result["total_questions"], "skills": result["skills"],
        "covered_skill_ids": result.get("covered_skill_ids", []),
        "uncovered_skills": result.get("uncovered_skills", []),
        "skill_coverage": snapshot["skill_coverage"],
        "estimated_duration_seconds": result["estimated_duration_seconds"],
        "estimated_duration_minutes": result["estimated_duration_minutes"],
        "difficulty_targets": result["difficulty_targets"],
        "fundamental_targets": result["fundamental_targets"],
        "fundamental_difficulty_matrix": result["fundamental_difficulty_matrix"],
        "per_skill_targets": result["per_skill_targets"], "shortages": result["shortages"],
        "retrieval_ms": result["retrieval_ms"], "retrieval_providers": result["retrieval_providers"],
        "message": ("Assessment question bank is ready." if result["status"] == "ready"
                    else "The approved question bank does not yet contain enough questions for every required quota. No questions were fabricated.")
    }


class JobBlueprintRequest(BaseModel):
    department: str = Field(default="", max_length=40)
    requested_skill_ids: List[str] = Field(default_factory=list, max_length=5)


@app.post("/api/assessment/job-blueprint")
@app.post("/api/assessment/initial-blueprint")
def generate_job_blueprint(body: Optional[JobBlueprintRequest] = None, u=Depends(current_user)):
    """Build the Initial CV + fundamentals exam (old job-blueprint URL is an alias).

    No question is fabricated: the policy selector returns ``question_bank_incomplete``
    with explicit shortages when a quota cannot be met. The client never receives
    answer keys from this endpoint; they stay in the stored blueprint/attempt.
    """
    need_consent(u)
    prof = one("SELECT redacted,confirmed FROM profiles WHERE user_id=?", (u["id"],))
    if not prof or not prof["redacted"]:
        raise HTTPException(409, "Upload and analyse your CV before generating the Initial exam")
    confirmed = set(json.loads(prof["confirmed"] or "[]")) if prof["confirmed"] else set()
    if not confirmed:
        raise HTTPException(409, "Confirm your CV skills before generating the assessment")

    import exam_policy
    from graphrag import SKILL_LABELS

    candidate_profile = one("SELECT * FROM candidate_profiles WHERE user_id=?", (u["id"],))
    profile_data = dict(candidate_profile) if candidate_profile else {}
    for key in ("skills", "experience", "projects", "education"):
        if key in profile_data and isinstance(profile_data[key], str):
            try:
                profile_data[key] = json.loads(profile_data[key] or "[]")
            except (TypeError, ValueError):
                profile_data[key] = []
    if not profile_data:
        profile_data = {"skills": [{"name": SKILL_LABELS.get(s, s)} for s in confirmed]}
    department = (body.department if body else "").strip() or exam_policy.detect_department(
        " ".join(str(item) for item in (profile_data.get("education") or []) if item)
    )
    if not department:
        raise HTTPException(422, "Confirm your department before starting this assessment")
    if not exam_policy.launched_department(department):
        raise HTTPException(422, f"The {department} track is not launched yet")
    track = exam_policy.load_track_configs().get(department)
    if not track:
        raise HTTPException(422, f"No assessment budget is configured for {department}")

    import enterprise as admin_data
    admin_data._seed_question_bank()
    rows = allr("SELECT * FROM question_bank WHERE status='active' AND subcategory != 'Legacy curated'")
    # Never re-serve a question shown in an earlier finished or quit attempt.
    seen = asked_question_ids(u["id"])
    if seen:
        rows = [row for row in rows if str(row["id"]) not in seen]
    result = exam_policy.plan_job_exam(
        rows, profile_data, department=department, track=track,
        confirmed_skills=sorted(confirmed), job_skills=[],
        requested_skill_ids=(body.requested_skill_ids if body else []),
    )
    if result["status"] != "ready":
        return {
            "status": result["status"], "department": department, "mode": "initial_cv_fundamentals",
            "total_questions": result["total_questions"],
            "sections": result["sections"], "shortages": result["shortages"],
            "message": "The approved question bank cannot fill every quota yet. No questions were fabricated.",
        }
    import uuid as _uuid
    blueprint_id = _uuid.uuid4().hex
    # The 40-minute window is a hard product budget. Per-question allocation is
    # planning metadata, not the attempt timer.
    snapshot = {**result, "user_id": u["id"], "blueprint_id": blueprint_id,
                 "mode": "initial_cv_fundamentals", "estimated_duration_seconds": exam_policy.TIME_BUDGET_SECONDS,
                 "policy": {"version": "initial_cv_fundamentals_v1", "question_count": exam_policy.TOTAL_QUESTIONS,
                            "duration_seconds": exam_policy.TIME_BUDGET_SECONDS, "sections": result["sections"]}}
    run("INSERT INTO assessment_blueprints(id,user_id,status,payload,created) VALUES (?,?,?,?,?)",
        (blueprint_id, u["id"], result["status"], json.dumps(snapshot), time.time()))
    audit(u["id"], "job_assessment_blueprint_generated",
          f"{blueprint_id};department={department};questions={result['total_questions']};coding={result['coding_tasks']};clusters={len(result['clusters'])}")
    return {
        "blueprint_id": blueprint_id, "status": result["status"], "mode": "initial_cv_fundamentals",
        "department": department, "total_questions": result["total_questions"],
        "sections": result["sections"], "time_budget_seconds": result["time_budget_seconds"],
        "coding_tasks": result["coding_tasks"], "sql_questions": result["sql_questions"],
        "clusters": result["clusters"], "requested_skill_ids": result["requested_skill_ids"],
        "shortages": result["shortages"],
    }


@app.get("/api/admin/assessment/graphrag/status")
def admin_graphrag_status(u=Depends(current_user)):
    import enterprise as admin_data
    admin_data.admin_only(u, "questions")
    import graphrag as G
    rows = allr("SELECT category_id,difficulty_level,COUNT(*) AS n FROM question_bank WHERE status='active' AND subcategory != 'Legacy curated' GROUP BY category_id,difficulty_level")
    active_rows = allr("SELECT * FROM question_bank WHERE status='active' AND subcategory != 'Legacy curated'")
    fundamental_check = G.build_assessment(active_rows, [], retrieval=False)
    coverage = G.skill_coverage(active_rows)
    # The admin panel labels this section "CV skills"; fundamental topics are
    # already reported by the 25-question fundamental readiness check.
    cv_coverage = [item for item in coverage.values() if not item["is_fundamental_topic"]]
    covered = [item for item in cv_coverage if item["covered"]]
    uncovered = [item for item in cv_coverage if not item["covered"]]
    return {
        "active_question_count": one("SELECT COUNT(*) AS n FROM question_bank WHERE status='active' AND subcategory != 'Legacy curated'")["n"],
        "question_distribution": [dict(r) for r in rows],
        "fundamental_readiness": fundamental_check["status"],
        "fundamental_selected_count": fundamental_check["fundamental_count"],
        "fundamental_shortages": fundamental_check["shortages"],
        "fundamental_targets": G.FUNDAMENTAL_TARGETS,
        "fundamental_difficulty_matrix": G.FUNDAMENTAL_DIFFICULTY_MATRIX,
        "cv_questions_per_skill": G.PER_SKILL_TARGETS,
        "skill_coverage": list(coverage.values()),
        "covered_skill_count": len(covered),
        "uncovered_skill_count": len(uncovered),
        "covered_skills": [{"skill_id": s["skill_id"], "label": s["label"], "active_questions": s["active_questions"]} for s in covered],
        "uncovered_skills": [{"skill_id": s["skill_id"], "label": s["label"], "active_questions": s["active_questions"], "missing": s["missing"]} for s in uncovered],
        "meilisearch_configured": bool(os.getenv("MEILISEARCH_URL")),
        "neo4j_configured": bool(os.getenv("NEO4J_URI")),
        "note": "Only active, curator-approved question-bank records are eligible for retrieval. Skills without a complete per-difficulty quota are reported, never silently fabricated."
    }


@app.post("/api/admin/assessment/graphrag/reindex")
def admin_graphrag_reindex(u=Depends(current_user)):
    import enterprise as admin_data
    admin_data.admin_only(u, "questions")
    import graphrag as G
    admin_data._seed_question_bank()
    rows = allr("SELECT * FROM question_bank WHERE status='active' AND subcategory != 'Legacy curated'")
    result = G.index_question_bank(rows)
    result["graph_edges"] = sync_skill_question_edges()
    audit(u["id"], "graphrag_question_bank_reindex",
          f"active={result['active_questions']};meili={result['meilisearch']};neo4j={result['neo4j']};edges={result['graph_edges']}")
    return result


@app.get("/api/assessment/blueprint/{blueprint_id}")
def get_assessment_blueprint(blueprint_id: str, u=Depends(current_user)):
    row = one("SELECT status,payload,created FROM assessment_blueprints WHERE id=? AND user_id=?",
              (blueprint_id, u["id"]))
    if not row:
        raise HTTPException(404, "Assessment blueprint not found")
    payload = json.loads(row["payload"])
    sections = payload.get("sections", {})
    return {"blueprint_id": blueprint_id, "status": row["status"],
            "mode": payload.get("mode"), "department": payload.get("department"),
            "total_questions": payload["total_questions"],
            "fundamental_count": payload.get("fundamental_count", sections.get("fundamentals", 0)),
            "cv_count": payload.get("cv_count", sections.get("cv_clusters", 0)), "sections": sections,
            "estimated_duration_seconds": payload["estimated_duration_seconds"],
            "retrieval_ms": payload.get("retrieval_ms"), "shortages": payload.get("shortages", []),
            "created": row["created"]}




# ------------------------------------------------------------------ job + gap
def topic_scores(uid):
    a = latest_done(uid)
    if not a:
        return {}
    import assessment_workflow as workflow
    return workflow.candidate_summary(a["id"], json.loads(a["result"])).get("topics", {})


def _score_for_topic(topics, skill_id):
    entry = (topics or {}).get(skill_id)
    if isinstance(entry, dict):
        return entry.get("score")
    return None


@app.get("/api/skill-journey")
def skill_journey(u=Depends(current_user)):
    """The candidate's profile/CV skills aligned to bank coverage and results.

    This is the single view used by the skill journey. It reports claimed skills,
    what can be verified today (approved question coverage), what has been
    verified (latest attempt topic score) and which skills still need question
    bank coverage. The admin coverage report and company application view use the
    same canonical ids and coverage calculation.
    """
    import graphrag as G

    profile_row = one("SELECT * FROM candidate_profiles WHERE user_id=?", (u["id"],))
    profile = {}
    if profile_row:
        profile = dict(profile_row)
        for key in ("skills", "experience", "projects"):
            profile[key] = json.loads(profile[key] or "[]")
    prof = one("SELECT confirmed FROM profiles WHERE user_id=?", (u["id"],))
    confirmed = set(json.loads(prof["confirmed"] or "[]")) if prof and prof["confirmed"] else set()
    entries = profile_skill_entries(profile)
    # Legacy CV-only confirmations may not have candidate_profiles skill rows.
    entry_ids = {skill_id for entry in entries for skill_id in (entry.get("taxonomy_ids") or [])}
    for skill_id in sorted(confirmed):
        if skill_id not in entry_ids and skill_id in G.SKILL_LABELS:
            entries.append({
                "name": G.SKILL_LABELS[skill_id],
                "label": G.SKILL_LABELS[skill_id],
                "id": skill_id,
                "taxonomy_id": skill_id,
                "taxonomy_ids": [skill_id],
            })
    attempts = latest_done(u["id"])
    import assessment_workflow as workflow
    result_data = workflow.candidate_summary(attempts["id"], json.loads(attempts["result"])) if attempts and attempts["result"] else {}
    topics = result_data.get("topics", {})
    review = one("SELECT decision,reason,reviewed_at FROM admin_attempt_reviews WHERE attempt_id=?",
                 (attempts["id"],)) if attempts else None
    approved = bool(result_data.get("finalized"))
    latest_result = None
    if attempts:
        if not isinstance(result_data, dict):
            result_data = {}
        latest_result = {
            "attempt_id": attempts["id"],
            "overall": result_data.get("overall"),
            "level": result_data.get("level"),
            "trust": result_data.get("trust"),
            "date": result_data.get("date"),
            "finished": attempts["finished"],
            "approved": approved,
            "review_status": (review["decision"] if review else
                              (result_data.get("review_status") or "pending_review")),
            "reviewed_at": review["reviewed_at"] if review else None,
            "review_reason": review["reason"] if review else None,
            "section_scores": result_data.get("section_scores"),
            "scoring_version": result_data.get("scoring_version"),
            "publication": result_data.get("publication"), "honesty": result_data.get("honesty"),
            "objective_summary": result_data.get("objective_summary"),
        }

    import enterprise as admin_data
    admin_data._seed_question_bank()
    rows = allr("SELECT * FROM question_bank WHERE status='active' AND subcategory != 'Legacy curated'")
    coverage = G.skill_coverage(rows)
    skill_nodes = {
        row["skill_id"]: dict(row)
        for row in allr("SELECT skill_id,label,evidence,confidence FROM cv_skill_nodes WHERE user_id=?", (u["id"],))
    }

    journey = []
    seen_ids: set[str] = set()
    for entry in entries:
        ids = entry.get("taxonomy_ids") or ([entry["id"]] if entry.get("id") else [])
        ids = [skill_id for skill_id in ids if skill_id]
        if not ids:
            journey.append({
                "name": entry["name"], "label": entry["name"], "skill_ids": [],
                "skill_id": None,
                "status": "not_assessable", "score": None, "level": None,
                "coverage": None, "reason": "not_in_taxonomy",
                "evidence": None, "confidence": None,
            })
            continue
        seen_ids.update(ids)
        scored = [(skill_id, _score_for_topic(topics, skill_id)) for skill_id in ids]
        scored = [(skill_id, score) for skill_id, score in scored if score is not None]
        attempted = [skill_id for skill_id in ids if skill_id in topics]
        if scored:
            skill_id, score = max(scored, key=lambda item: item[1])
            status = "verified" if score >= 60 else "needs_practice"
            level = E.level_of(score)
        elif attempted:
            skill_id, score, level, status = attempted[0], None, None, "pending_review"
        elif any(coverage.get(skill_id, {}).get("covered") for skill_id in ids):
            skill_id, score, level, status = ids[0], None, None, "ready_to_verify"
        elif any(skill_id in G.FUNDAMENTAL_SKILL_IDS for skill_id in ids):
            skill_id, score, level, status = ids[0], None, None, "covered_by_fundamental"
        else:
            skill_id, score, level, status = ids[0], None, None, "question_bank_pending"
        node = skill_nodes.get(skill_id, {})
        journey.append({
            "name": entry["name"],
            "label": entry.get("label") or coverage.get(skill_id, {}).get("label") or entry["name"],
            "skill_ids": ids,
            "skill_id": skill_id,
            "status": status,
            "score": score,
            "level": level,
            "coverage": coverage.get(skill_id),
            "evidence": node.get("evidence") or "",
            "confidence": node.get("confidence"),
        })

    # Fundamental topics already scored in an attempt are part of the journey too.
    for skill_id in ("dsa", "oop", "networking", "coding", "database", "critical_thinking"):
        score = _score_for_topic(topics, skill_id)
        if score is None or skill_id in seen_ids:
            continue
        journey.append({
            "name": G.SKILL_LABELS.get(skill_id, skill_id.replace("_", " ").title()) if skill_id in G.SKILL_LABELS
                    else skill_id.replace("_", " ").title(),
            "label": G.SKILL_LABELS.get(skill_id, skill_id.replace("_", " ").title()),
            "skill_ids": [skill_id], "skill_id": skill_id,
            "status": "verified" if score >= 60 else "needs_practice",
            "score": score, "level": E.level_of(score),
            "coverage": coverage.get(skill_id),
            "source": "fundamental_section",
        })

    covered = [item for item in coverage.values() if item["covered"]]
    passport = one("SELECT id,created,revoked FROM passports WHERE user_id=? AND source_attempt=? ORDER BY created DESC LIMIT 1",
                   (u["id"], attempts["id"])) if attempts else None
    return {
        "profile_skill_count": len(entries),
        "confirmed_skill_ids": sorted(confirmed),
        "journey": journey,
        "verified_count": sum(1 for item in journey if item["status"] == "verified"),
        "pending_question_bank": [
            {"name": item["name"], "label": item["label"], "skill_ids": item["skill_ids"]}
            for item in journey if item["status"] == "question_bank_pending"
        ],
        "not_assessable": [item["name"] for item in journey if item["status"] == "not_assessable"],
        "coverage_summary": {
            "covered_skill_count": len(covered),
            "covered_skill_ids": [item["skill_id"] for item in covered],
            "total_taxonomy_skills": len(coverage),
        },
        "based_on_attempt": attempts["id"] if attempts else None,
        "latest_topics": topics,
        "latest_result": latest_result,
        "passport": dict(passport) if passport else None,
        "approved": bool(approved),
        "note": "Claimed skills become verified only through approved assessment questions. Skills without question-bank coverage stay visible and are reported here; no questions are invented.",
    }


@app.get("/api/job")
def job(u=Depends(current_user)):
    prof = one("SELECT confirmed FROM profiles WHERE user_id=?", (u["id"],))
    claimed = set(json.loads(prof["confirmed"])) if prof and prof["confirmed"] else set()
    latest = latest_done(u["id"])
    review = one("SELECT decision FROM admin_attempt_reviews WHERE attempt_id=?", (latest["id"],)) if latest else None
    import assessment_workflow as workflow
    verified = bool(latest and workflow.review_state(latest["id"])["ready"])
    review_status = review["decision"] if review else "pending_review"
    import enterprise as admin_data
    import graphrag as G
    admin_data._seed_question_bank()
    bank_rows = allr("SELECT * FROM question_bank WHERE status='active' AND subcategory != 'Legacy curated'")
    coverage = G.skill_coverage(bank_rows)

    def decorate(row):
        row["verified"] = bool(verified and row.get("score") is not None)
        row["review_status"] = review_status if row.get("score") is not None else None
        row["coverage_status"] = ("ready_to_verify"
                                  if coverage.get(row["skill"], {}).get("covered")
                                  else "question_bank_pending")
        return row

    rows = [decorate(r) for r in E.gap_map(topic_scores(u["id"]))]
    for r in rows: r["claimed"] = r["skill"] in claimed
    # Include profile-only skills so the legacy gap view cannot hide a candidate's
    # confirmed skills just because the mock job advertises a fixed four topics.
    profile_row = one("SELECT skills FROM candidate_profiles WHERE user_id=?", (u["id"],))
    profile_entries = profile_skill_entries(
        {"skills": json.loads(profile_row["skills"] or "[]")}
    ) if profile_row else []
    prof_skill_ids = list(dict.fromkeys(
        skill_id for entry in profile_entries
        for skill_id in (entry.get("taxonomy_ids") or [])
    ))
    # Legacy CV-only confirmations have no profile skill rows; keep them visible.
    for skill_id in sorted(claimed):
        if skill_id not in prof_skill_ids and skill_id in TAXONOMY:
            prof_skill_ids.append(skill_id)
    job_skills = {r["skill"] for r in rows}
    for skill_id in prof_skill_ids:
        if skill_id in job_skills or skill_id not in TAXONOMY:
            continue
        rows.append(decorate({
            "skill": skill_id, "name": TAXONOMY[skill_id]["name"], "threshold": 60,
            "score": None, "status": "unverified", "claimed": skill_id in claimed,
            "source": "profile",
        }))
    return {"job": {"id": JOB["id"], "title": JOB["title"], "company": JOB["company"], "mock": True,
                    "preferred": [{"skill": s, "name": TAXONOMY[s]["name"], "claimed": s in claimed} for s in JOB["preferred"]]},
            "gap": rows, "approved": verified, "review_status": review_status}


# ------------------------------------------------------------------ assessment
# Attempts whose questions the candidate has seen. A quit attempt showed its
# questions just like a finished one, so quitting must not unlock fresh ones.
SEEN_ATTEMPT_STATUSES = ("done", "quit")
# Honest-path allowance: this many quit attempts per rolling 90 days do not
# count toward the attempt cap / cooldown (a genuine technical failure on a
# first try). Their questions are still excluded from the next exam.
QUIT_ALLOWANCE_90D = max(0, int(os.getenv("QUIT_ALLOWANCE_90D", "1")))


def seen_before(uid):
    s = set()
    for a in allr("SELECT state FROM attempts WHERE user_id=? AND status IN ('done','quit')", (uid,)):
        try:
            s |= set((json.loads(a["state"]) or {}).get("used", []))
        except (TypeError, ValueError, AttributeError):
            continue
    return s


def asked_question_ids(uid):
    """Retake filter: every question a candidate has already been shown (ASKED_QUESTION).

    Covers finished AND quit attempts. Reads the graph edge table (the source of
    truth for GraphRAG attempts) and also parses stored attempt state, so legacy
    attempts without edges are still respected.
    """
    ids: set[str] = set()
    for row in allr("SELECT question_id FROM attempt_questions WHERE attempt_id IN "
                    "(SELECT id FROM attempts WHERE user_id=? AND status IN ('done','quit'))", (uid,)):
        ids.add(str(row["question_id"]))
    for a in allr("SELECT state FROM attempts WHERE user_id=? AND status IN ('done','quit')", (uid,)):
        try:
            for q in (json.loads(a["state"]).get("selected_questions") or []):
                if q.get("id"):
                    ids.add(str(q["id"]))
        except Exception:
            continue
    return ids


def sync_skill_question_edges():
    """Materialise Skill -> Question (HAS_QUESTION) graph edges from the approved bank.

    Deterministic alias matching only (same matcher as GraphRAG retrieval). Excludes
    legacy curated rows (subcategory 'Legacy curated') which predate the GraphRAG
    taxonomy. Returns the number of edges written, so the admin reindex can report
    graph coverage.
    """
    import graphrag as G
    rows = allr("SELECT * FROM question_bank WHERE status='active' AND subcategory != 'Legacy curated'")
    edges = []
    for r in rows:
        q = dict(r)
        text = " ".join([str(q.get("question_text", "")), str(q.get("subcategory", "")),
                         str(q.get("grading_rubric", ""))]).lower()
        for sid, aliases in G.SKILL_INDEX_ALIASES.items():
            hit = any(re.search(r"(?<![a-z0-9])" + re.escape(alias.lower()) + r"(?![a-z0-9])", text)
                      for alias in aliases)
            if hit:
                edges.append((sid, str(q["id"])))
    with db() as conn:
        for sid, qid in edges:
            conn.execute("INSERT INTO skill_question_edges(skill_id,question_id) VALUES (?,?) ON CONFLICT DO NOTHING",
                         (sid, qid))
    return len(edges)


def _unlimited_exam_emails() -> set[str]:
    # Never honoured in production: a timer bypass there is an integrity hole.
    return set() if IS_PRODUCTION else set(UNLIMITED_EXAM_EMAILS)


def unlimited_exam_user(uid, state=None):
    # New Initial exams always use the fixed budget, including demo accounts.
    # Existing saved exams keep their previous timing behavior.
    if state and state.get("mode") == "initial_cv_fundamentals":
        return False
    emails = _unlimited_exam_emails()
    if not emails:
        return False
    user = one("SELECT email FROM users WHERE id=?", (uid,))
    return bool(user and (user["email"] or "").strip().lower() in emails)


def attempt_timed_out(att, st=None) -> bool:
    """One rule for every endpoint, the state read and the sweeper:
    the server-side deadline passed and the (non-production) demo bypass does not apply."""
    att = dict(att)
    if st is None:
        try:
            st = json.loads(att.get("state") or "{}")
        except (TypeError, ValueError):
            st = {}
    return attempt_expired(att) and not unlimited_exam_user(att["user_id"], st)


def _answered_count(answers) -> int:
    """Only non-blank answers count as answered (blank saves are not answers)."""
    if isinstance(answers, dict):
        return sum(1 for value in answers.values() if str(value if value is not None else "").strip())
    count = 0
    for item in answers or []:
        value = item.get("answer", item.get("choice")) if isinstance(item, dict) else item
        if value is None and isinstance(item, dict):
            count += 1  # legacy adaptive rows without a text field were real submissions
        elif str(value if value is not None else "").strip():
            count += 1
    return count


def attempt_seconds(att_or_state) -> int:
    """Time budget for one attempt (SB-007).

    Every attempt stores the budget it was generated with in
    ``state.duration_seconds``. Standard adaptive attempts omit it and use the
    engine default. Reading it here keeps resume, answer, navigate, submit and
    quit on the same clock.
    """
    if isinstance(att_or_state, dict) and "state" in att_or_state:
        raw = att_or_state["state"]
        try:
            state = json.loads(raw) if isinstance(raw, (str, bytes)) else (raw or {})
        except (TypeError, ValueError):
            state = {}
    else:
        state = att_or_state or {}
    try:
        seconds = int(state.get("duration_seconds") or E.TEST_SECONDS)
    except (TypeError, ValueError):
        seconds = E.TEST_SECONDS
    return max(60, seconds)


def attempt_deadline(att) -> float:
    return float(att["started"] or 0) + attempt_seconds(att) + E.GRACE


def attempt_expired(att) -> bool:
    return time.time() > attempt_deadline(att)


def view(att, include_session=False):
    st = json.loads(att["state"])
    unlimited_time = unlimited_exam_user(att["user_id"], st)
    session = {"session_id": att.get("session_id") if include_session else None,
               "last_event_seq": int(att.get("last_event_seq") or 0),
               "proctoring": st.get("proctoring", {"mode": "legacy_unproctored"})}
    if st.get("graphrag"):
        import graphrag as G
        questions = st["selected_questions"]
        duration = attempt_seconds(st)
        remaining = 0 if unlimited_time else max(0, int(att["started"] + duration - time.time()))
        index = int(st.get("question_index", 0))
        current = questions[index] if questions else None
        page = G.question_page(questions, index // G.QUESTION_PAGE_SIZE, st.get("answers", {}))

        def _public(item, position):
            data = {k: item.get(k) for k in ("id", "assessment_section", "assessment_topic",
                "skill_id", "question_type", "difficulty_level", "marks", "time_allocation")}
            data["prompt"] = item.get("question_text", "")
            data["options"] = item.get("options", [])
            if "sql" in str(item.get("question_type", "")).lower():
                data["schema"] = E.SQL_SCHEMA
            data["index"] = position
            data["total"] = len(questions)
            return data

        # The whole public question set ships with the attempt view so the client
        # can switch questions instantly and persist the previous answer in the
        # background. Answer keys are never included.
        all_questions = [_public(item, position) for position, item in enumerate(questions)]
        public = all_questions[index] if all_questions else None
        return {"attempt_id": att["id"], "kind": att["kind"], "status": att["status"],
            "remaining": remaining, "answered": _answered_count(st.get("answers", {})), "total": len(questions),
            "graphrag": True, "blueprint_id": st["blueprint_id"], "question": public,
            "all_questions": all_questions, "answers": st.get("answers", {}),
            "page": page, "question_index": index, "duration_seconds": duration,
            "mode": st.get("mode"), "department": st.get("department"),
            "navigator": [
                {
                    "number": position + 1,
                    "id": item["id"],
                    "answered": bool(str(st.get("answers", {}).get(item["id"], "")).strip()),
                    "section": item.get("assessment_section", ""),
                    "topic": item.get("assessment_topic", ""),
                    "difficulty": item.get("difficulty_level", ""),
                    "type": item.get("question_type", ""),
                }
                for position, item in enumerate(questions)
            ],
            "unlimited_time": unlimited_time, **session,
            "manual_review_count": sum(1 for q in questions if not (
                str(q.get("question_type", "")).lower() in ("mcq", "multiple choice") or
                ("sql" in str(q.get("question_type", "")).lower() and bool(str(q.get("reference_answer", "")).strip()))))}
    remaining = 0 if unlimited_time else max(0, int(attempt_deadline(att) - E.GRACE - time.time()))
    out = {"attempt_id": att["id"], "kind": att["kind"], "status": att["status"], "remaining": remaining, "unlimited_time": unlimited_time, "answered": _answered_count(st["answers"]), "total": len(E.SLOTS), **session}
    if att["status"] == "active" and st["current"]:
        out["question"] = E.public_question(QBYID[st["current"]], st)
    return out


def save(att_id, st, **kw):
    """Write an in-progress attempt's state. Refuses (409) once the attempt left
    'active', so a late answer/goto can never overwrite a finalized attempt."""
    sets, args = ["state=?"], [json.dumps(st)]
    for k, v in kw.items(): sets.append(f"{k}=?"); args.append(v)
    conn = db()
    try:
        cur = conn.execute(f"UPDATE attempts SET {', '.join(sets)} WHERE id=? AND status='active'", (*args, att_id))
        changed = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    if changed != 1:
        raise HTTPException(409, "attempt_not_active")


# ------------------------------------------------------------------ answer evaluations
def _json_field(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def evaluation_view(row):
    """Serialize an answer_evaluations row for the admin console."""
    if not row:
        return None
    data = dict(row)
    data["components"] = _json_field(data.get("components"), {})
    data["keywords"] = _json_field(data.get("keywords"), {})
    data["flags"] = _json_field(data.get("flags"), [])
    data["requires_admin_approval"] = data.get("status") == "pending_approval"
    return data


def attempt_evaluations(attempt_id):
    rows = allr("SELECT * FROM answer_evaluations WHERE attempt_id=? ORDER BY question_id", (attempt_id,))
    return [evaluation_view(r) for r in rows]


def upsert_answer_evaluation(attempt_id, question_id, evaluation, *, status="pending_approval",
                             final_marks=None, admin_note=None, additional_info=None,
                             reviewer_id=None):
    """Persist one AI-assisted evaluation draft.

    A draft can be refreshed repeatedly, but an evaluation an administrator has
    already approved/edited is never silently overwritten by a new AI run.
    """
    existing = one("SELECT * FROM answer_evaluations WHERE attempt_id=? AND question_id=?",
                   (attempt_id, question_id))
    if existing and existing["status"] != "pending_approval" and status == "pending_approval":
        return evaluation_view(existing)
    now = time.time()
    max_marks = float(evaluation.get("max_marks", 1) or 1)
    ai_marks = float(evaluation.get("ai_marks", 0) or 0)
    ai_marks = max(0.0, min(max_marks, ai_marks))
    if final_marks is not None:
        final_marks = max(0.0, min(max_marks, float(final_marks)))
    if status == "pending_approval":
        # A re-run replaces the draft but keeps any administrator annotation.
        final_marks = existing["final_marks"] if existing else None
        admin_note = admin_note if admin_note is not None else (existing["admin_note"] if existing else "")
        additional_info = (additional_info if additional_info is not None
                           else (existing["additional_info"] if existing else ""))
        reviewer_id = existing["reviewed_by"] if existing else None
    llm = evaluation.get("llm") or {
        "provider": evaluation.get("llm_provider", ""),
        "model": evaluation.get("llm_model", ""),
    }
    run("""INSERT INTO answer_evaluations(
              attempt_id,question_id,status,max_marks,ai_marks,final_marks,method,
              components,keywords,rationale,confidence,llm_provider,llm_model,flags,
              admin_note,additional_info,evaluated_at,reviewed_by,reviewed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(attempt_id,question_id) DO UPDATE SET
              status=excluded.status,max_marks=excluded.max_marks,ai_marks=excluded.ai_marks,
              final_marks=excluded.final_marks,method=excluded.method,
              components=excluded.components,keywords=excluded.keywords,
              rationale=excluded.rationale,confidence=excluded.confidence,
              llm_provider=excluded.llm_provider,llm_model=excluded.llm_model,
              flags=excluded.flags,admin_note=excluded.admin_note,
              additional_info=excluded.additional_info,evaluated_at=excluded.evaluated_at,
              reviewed_by=excluded.reviewed_by,reviewed_at=excluded.reviewed_at""",
        (attempt_id, question_id, status, max_marks, ai_marks, final_marks,
         evaluation.get("method", ""), json.dumps(evaluation.get("components", {})),
         json.dumps(evaluation.get("keywords", {})), evaluation.get("rationale", ""),
         evaluation.get("confidence"), llm.get("provider", ""), llm.get("model", ""),
         json.dumps(evaluation.get("flags", [])), admin_note or "", additional_info or "",
         now, reviewer_id, now if status != "pending_approval" else None))
    return evaluation_view(one("SELECT * FROM answer_evaluations WHERE attempt_id=? AND question_id=?",
                               (attempt_id, question_id)))


def _question_is_objective(question_result):
    qtype = str(question_result.get("question_type", "")).lower()
    if qtype in ("mcq", "multiple choice"):
        return True
    return "sql" in qtype and bool(question_result.get("correct_answer"))


def recompute_attempt_scores(result, evaluations):
    """Recompute scores using only objective answers and human-approved marks.

    Pending AI drafts are attached for the admin console but excluded from the
    score denominators, so a draft can never change a candidate's result.
    """
    if not isinstance(result, dict):
        return result
    eval_map = {e.get("question_id"): e for e in (evaluations or [])}
    rows, pending = [], 0
    for question_result in result.get("question_results", []) or []:
        qid = question_result.get("question_id")
        marks = float(question_result.get("max_marks") or 1)
        section = question_result.get("section") or (
            "fundamental" if question_result.get("topic_key") == "sql" else "cv")
        objective = question_result.get("objective")
        if objective is None:
            objective = _question_is_objective(question_result)
        if objective:
            evaluation = eval_map.get(qid) or {}
            awarded = (evaluation["final_marks"] if evaluation.get("status") == "approved" and evaluation.get("final_marks") is not None
                       else question_result.get("awarded_marks"))
            if awarded is None:
                status = str(question_result.get("review_status", "")).lower()
                awarded = marks if status == "correct" else 0.0 if status == "incorrect" else None
        else:
            evaluation = eval_map.get(qid) or {}
            if evaluation.get("status") == "approved" and evaluation.get("final_marks") is not None:
                awarded = float(evaluation["final_marks"])
            else:
                awarded = None
                pending += 1
        question_result["awarded_marks"] = awarded
        if evaluation.get("status") == "approved":
            question_result["evaluation_status"] = "approved"
            question_result["review_status"] = "human_approved"
        rows.append({
            "topic_key": question_result.get("topic_key"),
            "topic": question_result.get("topic"),
            "section": section,
            "marks": marks,
            "awarded_marks": awarded,
        })
    existing_summary = result.get("evaluation_summary") if isinstance(result.get("evaluation_summary"), dict) else {}
    scored = E.compute_result_scores(rows)
    result.update(scored)
    objective_rows = [row for row, question in zip(rows, result.get("question_results", [])) if question.get("objective", _question_is_objective(question))]
    mcq_rows = [row for row, question in zip(rows, result.get("question_results", [])) if str(question.get("question_type", "")).lower() in ("mcq", "multiple choice")]
    result["objective_summary"] = {"score": E.compute_result_scores(objective_rows)["overall"], "questions": len(objective_rows),
                                   "mcq_score": E.compute_result_scores(mcq_rows)["overall"], "mcq_questions": len(mcq_rows),
                                   "provisional": True, "note": "Objective questions only. Not a final skill score."}
    result["manual_review_required"] = pending > 0
    result["evaluation_summary"] = {
        "subjective_questions": sum(1 for q in result.get("question_results", []) if not q.get("objective", _question_is_objective(q))),
        "pending_admin_approval": pending,
        "approved_evaluations": sum(1 for e in (evaluations or []) if e.get("status") == "approved"),
        "proposed_marks": round(sum(float(e.get("ai_marks") or 0) for e in (evaluations or [])), 2),
        "max_subjective_marks": round(sum(float(e.get("max_marks") or 0) for e in (evaluations or [])), 2),
        "awarded_marks": round(sum(float(e.get("final_marks") or 0) for e in (evaluations or [])
                                   if e.get("status") == "approved"), 2),
        "llm_configured": existing_summary.get("llm_configured"),
        "note": ("AI-assisted partial-mark drafts are advisory. Only administrator-approved "
                 "marks are counted in the candidate score."),
    }
    return result


def candidate_result(result):
    """Strip grading-key detail that must not be shown to candidates."""
    if not isinstance(result, dict):
        return result
    clean = json.loads(json.dumps(result))
    for item in clean.get("question_results", []) or []:
        if _question_is_objective(item):
            continue
        item.pop("ai_marks", None)
        item.pop("ai_confidence", None)
        item.pop("ai_method", None)
        item.pop("evaluation", None)
    summary = clean.get("evaluation_summary")
    if isinstance(summary, dict):
        clean["evaluation_summary"] = {
            key: summary.get(key) for key in
            ("subjective_questions", "pending_admin_approval", "approved_evaluations", "note")
            if key in summary
        }
    return clean


def finalize(att, st):
    """Grade an active attempt exactly once. Returns True when this call graded it.

    A double submit (or an expiry race between endpoints, the state read and the
    sweeper) grades once: the losing call sees the attempt is no longer active
    and returns False so the caller serves the existing result.
    """
    current = one("SELECT status FROM attempts WHERE id=?", (att["id"],))
    if not current or current["status"] != "active":
        return False
    event_rows = allr("SELECT type, ts FROM events WHERE attempt_id=? ORDER BY ts, id", (att["id"],))
    ev = [{"type": r["type"], "server_ts": r["ts"]} for r in event_rows]
    exam_seconds = int(st.get("duration_seconds") or E.TEST_SECONDS)
    if st.get("graphrag"):
        now = time.time()
        current_id = st.get("current")
        if current_id:
            elapsed = max(0, now - float(st.get("question_viewed_at") or now))
            times = st.setdefault("question_time_seconds", {})
            times[current_id] = round(float(times.get(current_id, 0)) + elapsed, 1)
        answers = st.get("answers", {})
        review_rows, trust_answers = [], []
        evaluations = []
        llm_ready = False  # External model scoring is disabled by project policy.
        for q in st["selected_questions"]:
            raw_answer = answers.get(q["id"], "")
            qtype = str(q.get("question_type", "")).lower()
            is_mcq = qtype in ("mcq", "multiple choice")
            is_sql_auto = "sql" in qtype and bool(str(q.get("reference_answer", "")).strip())
            objective = is_mcq or is_sql_auto
            if is_mcq:
                correct = (str(raw_answer).strip().casefold() == str(q.get("correct_answer", "")).strip().casefold()) if raw_answer != "" else False
            elif is_sql_auto:
                correct = E.grade_sql(st["seed"], {"ref": q["reference_answer"]}, str(raw_answer or ""))
            else:
                correct = None
            topic_label = q.get("assessment_topic") or "General"
            # Store topic scores under the same canonical id used by the profile,
            # skill journey, learning dashboard and company view. Legacy engine
            # results already use taxonomy ids, so this keeps both pipelines aligned.
            topic = q.get("assessment_topic_key") or re.sub(r"[^a-z0-9]+", "_", topic_label.lower()).strip("_")
            # SQL is a core fundamental skill even though its questions live in the
            # CV-technology bank. It is counted in the 60% fundamental section.
            in_fundamental = q.get("assessment_section") == "fundamental" or topic == "sql"
            marks = float(q.get("marks") or 1)
            row = {"question_id": q["id"], "topic": topic_label, "topic_key": topic,
                "section": "fundamental" if in_fundamental else "cv",
                "question_type": q.get("question_type"), "question": str(q.get("question_text") or ""), "answer": raw_answer,
                "objective": objective, "max_marks": marks,
                "correct_answer": (q.get("correct_answer") if is_mcq else q.get("reference_answer")) if objective else None,
                "explanation": q.get("explanation") if objective else None,
                "review_status": ("correct" if correct else "incorrect") if objective else "pending_human_review",
                "awarded_marks": (marks if correct else 0.0) if objective else None,
                "time_seconds": st.get("question_time_seconds", {}).get(q["id"], 0)}
            if not objective:
                # Deterministic draft now; the optional LLM opinion is added later
                # from the admin console. Either way the draft waits for a human.
                draft = E.evaluate_descriptive_answer(
                    raw_answer,
                    reference=str(q.get("correct_answer") or ""),
                    rubric=" ".join(part for part in (q.get("grading_rubric"), q.get("reference_answer")) if part),
                    question=str(q.get("question_text") or ""),
                    max_marks=marks,
                    llm=None,
                )
                draft["llm_configured"] = llm_ready
                evaluations.append(upsert_answer_evaluation(att["id"], q["id"], draft))
                row["evaluation_status"] = "pending_admin_approval"
                row["ai_marks"] = draft["ai_marks"]
                row["ai_confidence"] = draft["confidence"]
                row["ai_method"] = draft["method"]
            else:
                row["evaluation_status"] = row["review_status"]
            review_rows.append(row)
            trust_answers.append({"qid": q["id"], "type": "mcq" if is_mcq else ("sql" if is_sql_auto else "subjective"), "correct": bool(correct),
                "difficulty": {"Easy": 1, "Medium": 2, "Hard": 3}.get(q.get("difficulty_level"), 2),
                "seconds": st.get("question_time_seconds", {}).get(q["id"], 0)})
        integrity = E.trust_label(ev, trust_answers, exam_seconds=exam_seconds)
        manual = any(x["review_status"] == "pending_human_review" for x in review_rows)
        res = {
            "scoring_version": "r1-60-40",
            "evaluation_version": "hybrid-v1",
            "trust": integrity["label"], "trust_points": integrity["points"],
            "trust_rule_version": integrity["rule_version"], "trust_reasons": integrity["reasons"],
            "trust_hard_flags": integrity["hard_flags"], "percentile": None,
            "kind": att["kind"], "date": time.strftime("%Y-%m-%d"),
            "review_status": "pending_human_review" if manual else "auto_graded",
            "manual_review_required": manual, "question_results": review_rows,
            "blueprint_id": st["blueprint_id"], "total_questions": len(st["selected_questions"]),
            "answered_questions": _answered_count(answers),
            "evaluation_summary": {
                "subjective_questions": len(evaluations),
                "pending_admin_approval": len(evaluations),
                "approved_evaluations": 0,
                "proposed_marks": round(sum(float(e["ai_marks"] or 0) for e in evaluations), 2),
                "max_subjective_marks": round(sum(float(e["max_marks"] or 0) for e in evaluations), 2),
                "awarded_marks": 0,
                "llm_configured": llm_ready,
                "note": ("AI-assisted partial-mark drafts are advisory. Only administrator-approved "
                         "marks are counted in the candidate score."),
            },
        }
        recompute_attempt_scores(res, evaluations)
    else:
        res = E.score(st["answers"])
        integrity = E.trust_label(ev, st["answers"], exam_seconds=exam_seconds)
        res.update({"trust": integrity["label"], "trust_points": integrity["points"],
            "trust_rule_version": integrity["rule_version"], "trust_reasons": integrity["reasons"],
            "trust_hard_flags": integrity["hard_flags"], "percentile": None,
            "kind": att["kind"], "date": time.strftime("%Y-%m-%d"),
            "scoring_version": "legacy-adaptive"})
    with transaction() as conn:
        locked = conn.execute("SELECT status FROM attempts WHERE id=?" + _for_update(), (att["id"],)).fetchone()
        if not locked or locked["status"] != "active":
            return False
        cur = conn.execute("UPDATE attempts SET status='done', finished=?, result=?, state=? WHERE id=? AND status='active'",
                           (time.time(), json.dumps(res), json.dumps(st), att["id"]))
        if cur.rowcount != 1:
            return False
    audit(att["user_id"], "attempt_done", att["id"])
    return True


def get_att(att_id, uid):
    a = one("SELECT * FROM attempts WHERE id=? AND user_id=?", (att_id, uid))
    if not a: raise HTTPException(404, "Attempt not found")
    return dict(a)


def require_screen_share(att_id, session_id=None):
    attempt = one("SELECT state,session_id FROM attempts WHERE id=?", (att_id,))
    policy = json.loads(attempt["state"]).get("proctoring", {}) if attempt else {}
    if PROCTOR.is_proctored(policy):
        _check_exam_session(dict(attempt), session_id)
        pairs = {
            "screen_share_started": ("screen_share_started", "screen_share_stopped", "screen_share_unavailable"),
            "fullscreen_enter": ("fullscreen_enter", "fullscreen_exit"),
            "camera_started": ("camera_started", "camera_stopped"),
            "microphone_started": ("microphone_started", "microphone_stopped"),
        }
        for required, types in pairs.items():
            placeholders = ",".join("?" for _ in types)
            signal = one(f"SELECT type,metadata FROM events WHERE attempt_id=? AND ts>=? AND type IN ({placeholders}) ORDER BY ts DESC,id DESC LIMIT 1",
                         (att_id, policy.get("session_started_at", 0), *types))
            if not signal or signal["type"] != required:
                raise HTTPException(409, "monitoring_restore_required:" + required)
            if required == "screen_share_started" and json.loads(signal["metadata"] or "{}").get("surface") != "monitor":
                raise HTTPException(409, "entire_screen_required")
    latest = one(
        "SELECT type FROM events WHERE attempt_id=? AND type IN ('screen_share_started','screen_share_stopped','screen_share_unavailable') ORDER BY ts DESC, id DESC LIMIT 1",
        (att_id,),
    )
    if not latest or latest["type"] != "screen_share_started":
        raise HTTPException(409, "screen_share_required")


class StartAttempt(BaseModel):
    blueprint_id: Optional[str] = None
    resume_attempt_id: Optional[str] = None
    proctoring_consent: Optional[str] = Field(default=None, max_length=100)
    proctoring_ready: dict[str, bool] = Field(default_factory=dict)
    identity_status: Optional[str] = Field(default=None, max_length=30)


@app.post("/api/attempts")
def start_attempt(b: Optional[StartAttempt] = None, u=Depends(current_user)):
    need_consent(u)
    if b and b.resume_attempt_id:
        requested = get_att(b.resume_attempt_id, u["id"])
        if requested["status"] != "active":
            return view(requested)
    act = one("SELECT * FROM attempts WHERE user_id=? AND status='active'", (u["id"],))
    if b and b.resume_attempt_id and (not act or act["id"] != b.resume_attempt_id):
        raise HTTPException(409, "The saved attempt is no longer active. Refresh your assessment status.")
    if act:
        if attempt_timed_out(act):
            finalize(dict(act), json.loads(act["state"]))
            if b and b.resume_attempt_id:
                return view(get_att(act["id"], u["id"]))
        else:
            # A fresh page/session takes ownership; the previous tab is rejected from this point.
            sid = secrets.token_urlsafe(32)
            now = time.time()
            saved = json.loads(act["state"])
            required_policy = saved.get("proctoring", {"mode": "legacy_unproctored"})
            if PROCTOR.is_proctored(required_policy):
                updated_policy = PROCTOR.validate_start(b, required_policy, now)
                updated_policy["consented_at"] = required_policy["consented_at"]
                saved["proctoring"] = updated_policy
            run("UPDATE attempts SET session_id=?,last_event_seq=0,last_heartbeat=?,state=? WHERE id=?", (sid, now, json.dumps(saved), act["id"]))
            act = get_att(act["id"], u["id"])
            return view(dict(act), include_session=True)  # resume while invalidating any older tab
    seed = secrets.randbelow(10**9)
    if b and b.blueprint_id:
        blueprint = one("SELECT status,payload FROM assessment_blueprints WHERE id=? AND user_id=?",
                        (b.blueprint_id, u["id"]))
        if not blueprint:
            raise HTTPException(404, "Assessment blueprint not found")
        if blueprint["status"] != "ready":
            raise HTTPException(409, "The approved question bank is incomplete for this assessment")
        payload = json.loads(blueprint["payload"])
        selected = payload.get("questions") or []
        if not selected or len(selected) != payload.get("total_questions"):
            raise HTTPException(409, "Assessment blueprint validation failed")
        initial_mode = payload.get("mode") in ("initial_cv_fundamentals", "job_specific")
        import exam_policy
        if initial_mode and len(selected) != exam_policy.TOTAL_QUESTIONS:
            raise HTTPException(409, "Initial exam requires exactly 40 approved questions")
        st = {"graphrag": True, "blueprint_id": b.blueprint_id, "selected_questions": selected,
              "mode": payload.get("mode", "profile_retake"), "department": payload.get("department"),
              "sections": payload.get("sections", {}), "policy": payload.get("policy", {}),
              "question_index": 0, "answers": {}, "duration_seconds": exam_policy.TIME_BUDGET_SECONDS if initial_mode else int(payload["estimated_duration_seconds"]),
              "served_at": time.time(), "question_viewed_at": time.time(), "question_time_seconds": {}, "seed": seed}
        st["current"] = selected[0]["id"]
        # A blueprint generated before a finished or quit attempt may contain
        # questions the candidate has now seen; never re-serve them.
        if asked_question_ids(u["id"]) & {str(q.get("id")) for q in selected}:
            raise HTTPException(409, "blueprint_contains_seen_questions")
    else:
        # Every exam is proctored and built from an approved question blueprint.
        raise HTTPException(409, "assessment_blueprint_required")
    aid = uuid.uuid4().hex[:12]
    session_id = secrets.token_urlsafe(32)
    now = time.time()
    st["proctoring"] = PROCTOR.validate_start(b, PROCTOR.policy(), now)
    # Serialize attempt creation per candidate. This prevents double-clicks or
    # parallel requests from opening two active exams or spending one credit twice.
    # transaction() issues BEGIN on PostgreSQL too, so the FOR UPDATE user-row
    # lock is held until the attempt row and credit debit are committed.
    with transaction() as conn:
        if DATABASE_URL:
            conn.execute("SELECT id FROM users WHERE id=? FOR UPDATE", (u["id"],)).fetchone()
        active_now = conn.execute("SELECT * FROM attempts WHERE user_id=? AND status='active'", (u["id"],)).fetchone()
        if active_now:
            raise HTTPException(409, "active_attempt_exists")
        done = conn.execute("SELECT id,finished FROM attempts WHERE user_id=? AND status='done' ORDER BY finished DESC", (u["id"],)).fetchall()
        recent = [d for d in done if d["finished"] and d["finished"] > now - 90 * 86400]
        # Quit attempts showed their questions too. Beyond a small honest-path
        # allowance (oldest quits in the window) they count like a sitting.
        quits = conn.execute("SELECT id,finished FROM attempts WHERE user_id=? AND status='quit' AND finished>? "
                             "ORDER BY finished ASC", (u["id"], now - 90 * 86400)).fetchall()
        counted_quits = list(quits)[QUIT_ALLOWANCE_90D:]
        last_counted = max([d["finished"] for d in done[:1] if d["finished"]] +
                           [q["finished"] for q in counted_quits if q["finished"]], default=None)
        # Retakes are unlocked only after the current result has a human-review
        # decision. This keeps Verify, Gap, Learn and Passport on one result.
        if done:
            latest_review = conn.execute(
                "SELECT decision FROM admin_attempt_reviews WHERE attempt_id=?",
                (done[0]["id"],),
            ).fetchone()
            if not latest_review:
                raise HTTPException(409, "result_awaiting_review")
            import assessment_workflow as workflow
            latest_state = workflow.review_state(done[0]["id"])
            # A rejected honesty review is terminal (like an invalidated result):
            # the candidate may appeal and/or retake instead of waiting forever.
            if (latest_review["decision"] == "approved" and not latest_state["ready"]
                    and latest_state["stage"] != "honesty_rejected"):
                raise HTTPException(409, "result_awaiting_honesty_review")
        kind = "post" if done else "pre"
        policy = conn.execute("SELECT cooldown_hours,max_attempts_90d,credits_per_attempt FROM learning_retake_policy WHERE id=1").fetchone()
        cooldown_hours = int(policy["cooldown_hours"]) if policy else int(COOLDOWN_HOURS)
        max_attempts = int(policy["max_attempts_90d"]) if policy else int(MAX_ATTEMPTS_90D)
        credit_cost = int(policy["credits_per_attempt"]) if policy else 1
        if len(recent) + len(counted_quits) >= max_attempts:
            raise HTTPException(429, "attempt_cap")
        if last_counted and cooldown_hours > 0 and now < last_counted + cooldown_hours * 3600:
            raise HTTPException(429, "cooldown")
        if kind == "post":
            balance_row = conn.execute("SELECT COALESCE(SUM(delta),0) AS balance FROM billing_credit_ledger WHERE user_id=?", (u["id"],)).fetchone()
            balance = int(balance_row["balance"] or 0)
            if balance < credit_cost:
                raise HTTPException(402, "retake_credit_required")
        conn.execute("INSERT INTO attempts(id,user_id,kind,seed,status,state,started,session_id,last_heartbeat,session_ip,session_ua) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (aid, u["id"], kind, seed, "active", json.dumps(st), now, session_id, now, "", ""))
        # Record ASKED_QUESTION graph edges for the retake filter (GraphRAG knows the
        # full question set up-front; the adaptive flow records its questions on answer).
        if st.get("graphrag"):
            for q in st["selected_questions"]:
                conn.execute(
                    "INSERT INTO attempt_questions(attempt_id,question_id) VALUES (?,?) ON CONFLICT DO NOTHING",
                    (aid, str(q["id"])),
                )
        if kind == "post":
            conn.execute("INSERT INTO billing_credit_ledger(id,user_id,delta,entry_type,source_ref,reason,actor_id,created) VALUES (?,?,?,?,?,?,?,?)",
                         (uuid.uuid4().hex, u["id"], -credit_cost, "retake_consumption", aid,
                          "Retake credit consumed for official assessment attempt", u["id"], now))
    audit(u["id"], "attempt_start", aid)
    return view(get_att(aid, u["id"]), include_session=True)

@app.get("/api/attempts/{aid}")
def get_attempt(aid: str, u=Depends(current_user)): return view(get_att(aid, u["id"]))


class Ans(BaseModel):
    question_id: str
    answer: Optional[str] = None
    session_id: Optional[str] = None

class QuitAttempt(BaseModel):
    session_id: str = Field(min_length=20, max_length=100)


def _record_answer_event(aid, question_id, answer_value: str) -> None:
    revision = one("SELECT COUNT(*) AS n FROM assessment_answer_events WHERE attempt_id=? AND question_id=?",
                   (aid, question_id))["n"] + 1
    run("INSERT INTO assessment_answer_events(id,attempt_id,question_id,revision,answer_hash,answer_length,created) VALUES (?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, aid, question_id, revision,
         hashlib.sha256(answer_value.encode("utf-8")).hexdigest(), len(answer_value), time.time()))


@app.post("/api/attempts/{aid}/answer")
def answer(aid: str, b: Ans, request: Request, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    if att["status"] != "active": raise HTTPException(409, "Attempt already finished")
    require_screen_share(aid, request.headers.get("x-exam-session"))
    st = json.loads(att["state"])
    if attempt_timed_out(att, st):      # server owns the timer
        finalize(att, st); return view(get_att(aid, u["id"]))
    if st.get("graphrag"):
        question = next((q for q in st["selected_questions"] if q["id"] == b.question_id), None)
        if not question:
            raise HTTPException(404, "Question is not part of this assessment")
        if b.question_id != st.get("current"):
            raise HTTPException(409, "Navigate to this question before saving its answer")
        answer_value = str(b.answer or "")
        st.setdefault("answers", {})[b.question_id] = answer_value
        st["current"] = b.question_id
        save(aid, st)   # 409 attempt_not_active if it was finalized meanwhile
        _record_answer_event(aid, b.question_id, answer_value)
        return view(get_att(aid, u["id"]))
    _check_exam_session(att, b.session_id)
    if b.question_id != st["current"]: raise HTTPException(409, "Question mismatch")
    q = QBYID[st["current"]]
    submitted_at = time.time()
    served_at = float(st.get("served_at") or submitted_at)
    E.record_answer(st, q, b.answer, submitted_at - served_at, answer_text=b.answer,
                    started_at=served_at, submitted_at=submitted_at)
    if st["index"] >= len(E.SLOTS):
        finalize(att, st)
    else:
        nq = E.pick_question(st, seen_before(u["id"]))
        st["current"], st["served_at"] = nq["id"], time.time()
        save(aid, st)
    return view(get_att(aid, u["id"]))                      # never reveals correctness during the exam


class NavigateQuestion(BaseModel):
    index: int = Field(ge=0)


@app.post("/api/attempts/{aid}/navigate")
def navigate_question(aid: str, b: NavigateQuestion, request: Request, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    st = json.loads(att["state"])
    if att["status"] != "active" or not st.get("graphrag"):
        raise HTTPException(409, "Question navigation is unavailable")
    require_screen_share(aid, request.headers.get("x-exam-session"))
    if attempt_timed_out(att, st):
        finalize(att, st)
        return view(get_att(aid, u["id"]))
    if b.index >= len(st["selected_questions"]):
        raise HTTPException(422, "Question index is outside this assessment")
    now = time.time()
    previous_id = st.get("current")
    if previous_id:
        elapsed = max(0, now - float(st.get("question_viewed_at") or now))
        times = st.setdefault("question_time_seconds", {})
        times[previous_id] = round(float(times.get(previous_id, 0)) + elapsed, 1)
    st["question_index"] = b.index
    st["current"] = st["selected_questions"][b.index]["id"]
    st["question_viewed_at"] = now
    save(aid, st)   # 409 attempt_not_active if it was finalized meanwhile
    run("INSERT INTO events(attempt_id,type,ts) VALUES (?,?,?)", (aid, "question_navigate", now))
    return view(get_att(aid, u["id"]))


class GotoQuestion(BaseModel):
    index: int = Field(ge=0)
    question_id: Optional[str] = None
    answer: Optional[str] = None


@app.post("/api/attempts/{aid}/goto")
def goto_question(aid: str, b: GotoQuestion, request: Request, u=Depends(current_user)):
    """Save the current answer and move to another question in one round trip.

    The exam UI previously called /answer and /navigate back-to-back, which made
    every question switch wait for two database round trips. This endpoint keeps
    the same integrity checks but does both writes once.
    """
    att = get_att(aid, u["id"])
    if att["status"] != "active":
        raise HTTPException(409, "Attempt already finished")
    st = json.loads(att["state"])
    if not st.get("graphrag"):
        raise HTTPException(409, "Question navigation is unavailable")
    require_screen_share(aid, request.headers.get("x-exam-session"))
    if attempt_timed_out(att, st):
        finalize(att, st)
        return view(get_att(aid, u["id"]))
    if b.index >= len(st["selected_questions"]):
        raise HTTPException(422, "Question index is outside this assessment")
    current_id = st.get("current")
    if b.question_id and b.question_id != current_id:
        raise HTTPException(409, "Question mismatch")
    answer_value = None
    if current_id and b.answer is not None:
        answer_value = str(b.answer or "")
        st.setdefault("answers", {})[current_id] = answer_value
    now = time.time()
    if current_id:
        elapsed = max(0, now - float(st.get("question_viewed_at") or now))
        times = st.setdefault("question_time_seconds", {})
        times[current_id] = round(float(times.get(current_id, 0)) + elapsed, 1)
    st["question_index"] = b.index
    st["current"] = st["selected_questions"][b.index]["id"]
    st["question_viewed_at"] = now
    save(aid, st)   # 409 attempt_not_active if it was finalized meanwhile
    if answer_value is not None:
        _record_answer_event(aid, current_id, answer_value)
    run("INSERT INTO events(attempt_id,type,ts) VALUES (?,?,?)", (aid, "question_navigate", now))
    return view(get_att(aid, u["id"]))


@app.post("/api/attempts/{aid}/submit")
def submit_graphrag_attempt(aid: str, request: Request, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    st = json.loads(att["state"])
    if att["status"] == "done" and st.get("graphrag"):
        return view(att)   # a repeated submit returns the existing (single) result
    if att["status"] != "active" or not st.get("graphrag"):
        raise HTTPException(409, "This is not an active GraphRAG assessment")
    require_screen_share(aid, request.headers.get("x-exam-session"))
    if attempt_timed_out(att, st):
        finalize(att, st)
        return view(get_att(aid, u["id"]))
    # Skipped questions are allowed: the confirmation happens in the UI. Nothing
    # is invented for an unanswered question; it is simply scored as unanswered.
    finalize(att, st)
    return view(get_att(aid, u["id"]))


class SqlRun(BaseModel):
    sql: str = Field(max_length=12000)
    session_id: Optional[str] = None


@app.post("/api/attempts/{aid}/quit")
def quit_attempt(aid: str, b: QuitAttempt, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    if att["status"] != "active":
        raise HTTPException(409, "attempt_not_active")
    _check_exam_session(att, b.session_id)
    st = json.loads(att["state"])
    if attempt_timed_out(att, st):
        # Time is already up: the answers are submitted, not abandoned.
        finalize(att, st)
        return view(get_att(aid, u["id"]))
    now = time.time()
    conn = db()
    try:
        changed = conn.execute("UPDATE attempts SET status='quit', finished=? WHERE id=? AND status='active'",
                               (now, aid)).rowcount
        conn.commit()
    finally:
        conn.close()
    if changed != 1:
        raise HTTPException(409, "attempt_not_active")
    audit(u["id"], "attempt_quit", aid)
    recent_quits = one("SELECT COUNT(*) AS n FROM attempts WHERE user_id=? AND status='quit' AND finished>?",
                       (u["id"], now - 90 * 86400))["n"]
    # The questions shown stay excluded from later exams either way. Beyond the
    # honest-path allowance a quit counts toward the attempt cap and cooldown.
    return {"status": "quit", "counts_toward_attempt_cap": int(recent_quits) > QUIT_ALLOWANCE_90D,
            "quit_allowance_90d": QUIT_ALLOWANCE_90D}


@app.post("/api/attempts/{aid}/sql-run")
def sql_run(aid: str, b: SqlRun, request: Request, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    st = json.loads(att["state"])
    require_screen_share(aid, request.headers.get("x-exam-session"))
    if st.get("graphrag"):
        q = next((x for x in st["selected_questions"] if x["id"] == st.get("current")), None)
        if att["status"] != "active" or not q or "sql" not in str(q.get("question_type", "")).lower():
            raise HTTPException(409, "No SQL question active")
        return E.run_query(att["seed"], b.sql)
    if att["status"] != "active" or not st["current"] or QBYID[st["current"]]["type"] != "sql": raise HTTPException(409, "No SQL question active")
    _check_exam_session(att, b.session_id)
    require_screen_share(aid)
    return E.run_query(att["seed"], b.sql)                  # visible dataset only; scoring uses hidden datasets


EVENT_TYPES = {
    "copy", "cut", "paste", "blur", "tab_hidden", "tab_visible", "fullscreen_exit",
    "screen_share_started", "screen_share_stopped", "screen_share_unavailable",
    "fullscreen_enter", "focus", "wrong_share_surface", "camera_stopped", "ai_gaze_away", "ai_multiple_faces", "ai_no_face", "ai_phone_detected", "ai_audio_level", "ai_model_unavailable",
    "identity_verified", "identity_mismatch", "identity_skipped", "microphone_stopped",
    "context_menu", "drag_start"
}
EVENT_TYPES.update({"camera_started", "microphone_started"})
EVENT_META_KEYS = {"surface", "editor", "reason", "visibility", "supported", "confidence", "model", "duration_ms", "local_only", "similarity", "distance", "faces", "threshold", "level"}


class Ev(BaseModel):
    type: str = Field(min_length=1, max_length=40)
    session_id: str = Field(min_length=20, max_length=100)
    seq: int = Field(ge=1)
    client_ts: Optional[float] = None
    metadata: dict = Field(default_factory=dict)


class Heartbeat(BaseModel):
    session_id: str = Field(min_length=20, max_length=100)
    seq: int = Field(ge=1)
    client_ts: Optional[float] = None

class BeaconEv(Ev):
    authorization: str = Field(min_length=20, max_length=4096)


def _request_fingerprint(request):
    return (request.client.host if request.client else "", request.headers.get("user-agent", "")[:300])


def _check_exam_session(att, session_id):
    if not att.get("session_id") or not hmac.compare_digest(str(att["session_id"]), str(session_id or "")):
        raise HTTPException(409, "exam_session_replaced")


def _accept_sequence(att, seq, aid, request, event_type, client_ts=None, metadata=None):
    now = time.time()
    _check_exam_session(att, att.get("_provided_session"))
    last = int(att.get("last_event_seq") or 0)
    if seq <= last:
        raise HTTPException(409, "event_sequence_replayed")
    if seq > last + 100:
        raise HTTPException(409, "event_sequence_gap")
    recent = one("SELECT COUNT(*) AS n FROM events WHERE attempt_id=? AND ts>?", (aid, now - 60))
    if recent and recent["n"] >= 180:
        raise HTTPException(429, "event_rate_limited")
    ip, ua = _request_fingerprint(request)
    prior_ip = att.get("session_ip") or ""
    if prior_ip and ip and prior_ip != ip:
        run("INSERT INTO events(attempt_id,type,ts,question_id,question_index,seq,client_ts,metadata) VALUES (?,?,?,?,?,?,?,?)",
            (aid, "network_ip_changed", now, None, None, None, None, json.dumps({"previous_ip_changed": True})))
    st = json.loads(att["state"])
    safe_meta = {k: (v[:100] if isinstance(v, str) else v) for k, v in list((metadata or {}).items())[:8]
                  if k in EVENT_META_KEYS and isinstance(v, (str, int, float, bool))}
    if PROCTOR.is_proctored(st.get("proctoring")):
        safe_meta["review_note"] = PROCTOR.observation(event_type)["summary"]
    run("INSERT INTO events(attempt_id,type,ts,question_id,question_index,seq,client_ts,metadata) VALUES (?,?,?,?,?,?,?,?)",
        (aid, event_type, now, st.get("current"), st.get("index"), seq,
         float(client_ts) if client_ts is not None else None, json.dumps(safe_meta)))
    run("UPDATE attempts SET last_event_seq=?,session_ip=?,session_ua=? WHERE id=?", (seq, ip, ua, aid))
    return now


@app.post("/api/attempts/{aid}/event")
def event(aid: str, b: Ev, request: Request, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    if att["status"] != "active":
        raise HTTPException(409, "attempt_not_active")
    if b.type not in EVENT_TYPES:
        raise HTTPException(422, "unsupported_event_type")
    att["_provided_session"] = b.session_id
    now = _accept_sequence(att, b.seq, aid, request, b.type, b.client_ts, b.metadata)
    return {"ok": True, "server_ts": now, "seq": b.seq}


@app.post("/api/attempts/{aid}/event/beacon")
def event_beacon(aid: str, b: BeaconEv, request: Request):
    # sendBeacon cannot set Authorization headers; accept the same signed bearer token in its JSON body.
    u = current_user("Bearer " + b.authorization)
    att = get_att(aid, u["id"])
    if att["status"] != "active":
        raise HTTPException(409, "attempt_not_active")
    if b.type not in EVENT_TYPES:
        raise HTTPException(422, "unsupported_event_type")
    att["_provided_session"] = b.session_id
    now = _accept_sequence(att, b.seq, aid, request, b.type, b.client_ts, b.metadata)
    return {"ok": True, "server_ts": now, "seq": b.seq}


@app.post("/api/attempts/{aid}/evidence")
def upload_exam_evidence(aid: str, request: Request,
                              session_id: str = Form(...), event_seq: int = Form(...),
                              event_type: str = Form(...), confidence: float = Form(...),
                              source: str = Form(...),
                              image: UploadFile = File(...), u=Depends(current_user)):
    att = get_att(aid, u["id"])
    if att["status"] != "active":
        raise HTTPException(409, "attempt_not_active")
    _check_exam_session(att, session_id)
    policy = json.loads(att["state"]).get("proctoring", {})
    if not PROCTOR.is_proctored(policy) or not PROCTOR.consent_ok(policy.get("consent_version")) or not policy.get("consented_at"):
        raise HTTPException(403, "evidence_consent_required")
    if event_type not in PROCTOR.EVIDENCE_EVENTS or source not in ("camera", "screen"):
        raise HTTPException(422, "unsupported_evidence_event")
    if not 0 <= confidence <= 1:
        raise HTTPException(422, "invalid_confidence")
    if image.content_type != "image/jpeg":
        raise HTTPException(415, "jpeg_evidence_required")
    payload = _read_bounded(image, MAX_EVIDENCE_BYTES, "evidence_too_large")
    if not payload:
        raise HTTPException(413, "evidence_too_large")
    if not payload.startswith(bytes([255, 216, 255])):
        raise HTTPException(415, "invalid_jpeg")
    # Decode and re-encode: reject malformed/oversized images and strip EXIF.
    from PIL import Image
    try:
        with Image.open(io.BytesIO(payload)) as frame:
            if frame.format != "JPEG" or frame.width * frame.height > 4096 * 4096:
                raise ValueError("invalid image dimensions")
            clean = io.BytesIO()
            frame.convert("RGB").save(clean, format="JPEG", quality=65)
            payload = clean.getvalue()
    except Exception:
        raise HTTPException(415, "invalid_jpeg")
    if len(payload) > MAX_EVIDENCE_BYTES:
        raise HTTPException(413, "evidence_too_large")
    event_row = one("SELECT id,metadata FROM events WHERE attempt_id=? AND seq=? AND type=? AND ts>=? ORDER BY id DESC LIMIT 1",
                    (aid, event_seq, event_type, policy.get("session_started_at", 0)))
    if not event_row:
        raise HTTPException(409, "save_the_linked_proctoring_event_first")
    server_ts = time.time()
    evidence_id = uuid.uuid4().hex
    expires = server_ts + int(policy["retention_days"]) * 86400
    note = PROCTOR.observation(event_type, source, json.loads(event_row["metadata"] or "{}"))
    with transaction() as conn:
        current = conn.execute("SELECT session_id,status FROM attempts WHERE id=?" + _for_update(), (aid,)).fetchone()
        _check_exam_session(dict(current), session_id)
        if current["status"] != "active":
            raise HTTPException(409, "attempt_not_active")
        for existing in conn.execute("SELECT vision_json FROM exam_evidence WHERE attempt_id=? AND event_id=?", (aid, event_row["id"])).fetchall():
            if json.loads(existing["vision_json"] or "{}").get("source") == source:
                raise HTTPException(409, "evidence_already_saved")
        count = conn.execute("SELECT COUNT(*) AS n FROM exam_evidence WHERE attempt_id=?", (aid,)).fetchone()
        if count["n"] >= policy.get("max_snapshots", 40):
            raise HTTPException(429, "evidence_limit_reached")
        conn.execute("INSERT INTO exam_evidence(id,attempt_id,event_id,captured_at,mime_type,image_data,size_bytes,expires_at,vision_json,vision_model,vision_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (evidence_id, aid, event_row["id"], server_ts, "image/jpeg", payload, len(payload), expires,
             json.dumps(note), "on-device observation + factual review note", server_ts))
    # Raw screen/camera frames never leave this application's protected storage
    # for a remote vision/LLM provider. The AI runs in the candidate's browser.
    run("DELETE FROM exam_evidence WHERE expires_at<?", (server_ts,))
    return {"ok": True, "evidence_id": evidence_id, "server_ts": server_ts, "size_bytes": len(payload), "retention_days": policy["retention_days"]}


@app.get("/api/attempts/{aid}/evidence/{evidence_id}")
def get_own_exam_evidence(aid: str, evidence_id: str, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    row = one("SELECT mime_type,image_data,expires_at FROM exam_evidence WHERE id=? AND attempt_id=?", (evidence_id, aid))
    if not row or row["expires_at"] < time.time():
        raise HTTPException(404, "evidence_not_found")
    return Response(content=bytes(row["image_data"]), media_type=row["mime_type"], headers={"Cache-Control": "no-store"})


@app.post("/api/attempts/{aid}/heartbeat")
def heartbeat(aid: str, b: Heartbeat, request: Request, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    if att["status"] != "active":
        raise HTTPException(409, "attempt_not_active")
    _check_exam_session(att, b.session_id)
    now = time.time()
    previous = float(att.get("last_heartbeat") or att["started"])
    gap = now - previous
    att["_provided_session"] = b.session_id
    _accept_sequence(att, b.seq, aid, request, "heartbeat", b.client_ts, {})
    if gap > 30:
        st = json.loads(att["state"])
        run("INSERT INTO events(attempt_id,type,ts,question_id,question_index,seq,client_ts,metadata) VALUES (?,?,?,?,?,?,?,?)",
            (aid, "heartbeat_gap", now, st.get("current"), st.get("index"), None, None,
             json.dumps({"gap_seconds": round(gap, 1), "classification": "monitoring_gap_not_misconduct"})))
    run("UPDATE attempts SET last_heartbeat=? WHERE id=?", (now, aid))
    return {"ok": True, "server_ts": now, "gap_seconds": round(gap, 1) if gap > 30 else 0}


@app.get("/api/attempts/{aid}/result")
def result(aid: str, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    if att["status"] != "done": raise HTTPException(409, "Attempt not finished")
    import assessment_workflow as workflow
    r = workflow.candidate_summary(aid, candidate_result(json.loads(att["result"])))
    review = one("SELECT decision,reason,reviewed_at FROM admin_attempt_reviews WHERE attempt_id=?", (aid,))
    appeal_review = one("SELECT decision,reason,decided_at FROM admin_appeal_decisions WHERE attempt_id=?", (aid,))
    r.update({
        "appeal": att["appeal"], "attempt_id": aid,
        "review_decision": review["decision"] if review else None,
        "review_reason": review["reason"] if review else None,
        "reviewed_at": review["reviewed_at"] if review else None,
        "appeal_decision": appeal_review["decision"] if appeal_review else None,
        "appeal_reason": appeal_review["reason"] if appeal_review else None,
    })
    return r


class Appeal(BaseModel):
    note: str = Field(min_length=3, max_length=1000)


class ReviewResponse(BaseModel):
    note: str = Field(min_length=3, max_length=2000)


def latest_review_responses(attempt_ids) -> dict:
    """attempt_id -> {note, created} of the newest candidate reply to a reviewer."""
    ids = [aid for aid in attempt_ids if aid]
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    out = {}
    for row in allr(f"SELECT attempt_id,note,created FROM attempt_review_responses WHERE attempt_id IN ({marks}) "
                    "ORDER BY created", tuple(ids)):
        out[row["attempt_id"]] = {"note": row["note"], "created": row["created"]}
    return out


def attempt_review_response(attempt_id):
    """Admin helper: the newest candidate reply for one attempt, or None."""
    return latest_review_responses([attempt_id]).get(attempt_id)


def review_response_allowed(attempt_row, response) -> bool:
    """A reply is possible while the reviewer asks for more information and no
    reply has been sent since that request."""
    if not attempt_row or attempt_row["review_decision"] != "needs_more_info":
        return False
    if response and float(response["created"] or 0) >= float(attempt_row["reviewed_at"] or 0):
        return False
    return True


@app.post("/api/attempts/{aid}/review-response")
def review_response(aid: str, b: ReviewResponse, u=Depends(current_user)):
    """Candidate reply to an academic reviewer's "needs more information" decision.

    It is stored for the human reviewer only; it never changes a score.
    """
    att = get_att(aid, u["id"])   # owner only (404 otherwise)
    review = one("SELECT decision,reviewed_at FROM admin_attempt_reviews WHERE attempt_id=?", (aid,))
    if not review or review["decision"] != "needs_more_info":
        raise HTTPException(409, "review_response_not_requested")
    note = b.note.strip()
    if len(note) < 3:
        raise HTTPException(422, "review_response_too_short")
    row = {"review_decision": review["decision"], "reviewed_at": review["reviewed_at"]}
    if not review_response_allowed(row, attempt_review_response(aid)):
        raise HTTPException(409, "review_response_already_submitted")
    created = time.time()
    run("INSERT INTO attempt_review_responses(id,attempt_id,user_id,note,created) VALUES (?,?,?,?,?)",
        (uuid.uuid4().hex, aid, att["user_id"], note[:2000], created))
    audit(u["id"], "review_response_submitted", aid)
    return {"ok": True, "review_response": {"note": note[:2000], "created": created}}


@app.post("/api/attempts/{aid}/appeal")
def appeal(aid: str, b: Appeal, u=Depends(current_user)):
    att = get_att(aid, u["id"])
    if att["status"] != "done":
        raise HTTPException(409, "attempt_not_finished")
    review = one("SELECT decision FROM admin_attempt_reviews WHERE attempt_id=?", (aid,))
    honesty = one("SELECT status FROM attempt_honesty_reviews WHERE attempt_id=?", (aid,))
    invalidated = bool(review and review["decision"] == "invalidated")
    honesty_rejected = bool(honesty and honesty["status"] == "rejected")
    if not invalidated and not honesty_rejected:
        raise HTTPException(409, "appeal_only_available_for_invalidated_results")
    decision = one("SELECT decision FROM admin_appeal_decisions WHERE attempt_id=?", (aid,))
    if att.get("appeal"):
        if not decision or decision["decision"] != "needs_more_info":
            raise HTTPException(409, "appeal_already_submitted")
        # The reviewer requested more information. Keep the original note and
        # reopen the appeal so the same or another reviewer can decide it again.
        combined = (att["appeal"].rstrip() + "\n\nAdditional information: " + b.note.strip())[:4000]
        run("UPDATE attempts SET appeal=? WHERE id=?", (combined, aid))
        run("DELETE FROM admin_appeal_decisions WHERE attempt_id=?", (aid,))
        audit(u["id"], "appeal_resubmitted", aid)
        return {"ok": True, "resubmitted": True}
    run("UPDATE attempts SET appeal=? WHERE id=?", (b.note, aid))     # queued for human review; never changes score automatically
    audit(u["id"], "appeal", aid)
    return {"ok": True}


# ------------------------------------------------------------------ learning path + uplift
@app.get("/api/learning-path")
def learning_path(u=Depends(current_user)):
    a = latest_done(u["id"])
    if not a: raise HTTPException(409, "Take the assessment first")
    import assessment_workflow as workflow
    release = workflow.current_release(a["id"])
    if not release:
        raise HTTPException(409, "learning_requires_academic_and_honesty_approval")
    plan = workflow.ensure_learning_plan(release["id"])
    return {"based_on": a["id"], "release_id": release["id"], "gaps": [gap["skill"] for gap in plan["gaps"]], "items": plan["resources"]}


@app.get("/api/uplift")
def uplift(u=Depends(current_user)):
    pre = one("SELECT result FROM attempts WHERE user_id=? AND status='done' AND kind='pre' ORDER BY finished LIMIT 1", (u["id"],))
    post = latest_done(u["id"], "post")
    if not pre or not post: return {"available": False}
    import assessment_workflow as workflow
    approved_pre = one("SELECT id FROM attempts WHERE user_id=? AND status='done' AND kind='pre' ORDER BY finished LIMIT 1", (u["id"],))
    if not workflow.review_state(approved_pre["id"])["ready"] or not workflow.review_state(post["id"])["ready"]:
        return {"available": False, "reason": "Both assessments require academic and honesty approval."}
    a, b = json.loads(pre["result"]), json.loads(post["result"])
    def _num(value):
        return value if isinstance(value, (int, float)) else None
    def _delta(x, y):
        return (y - x) if _num(x) is not None and _num(y) is not None else None
    topics = {
        t: {
            "pre": _num(a["topics"][t].get("score")) if isinstance(a["topics"][t], dict) else None,
            "post": _num(b["topics"][t].get("score")) if isinstance(b["topics"][t], dict) else None,
            "delta": _delta(
                a["topics"][t].get("score") if isinstance(a["topics"][t], dict) else None,
                b["topics"][t].get("score") if isinstance(b["topics"][t], dict) else None,
            ),
            "label": (b["topics"][t].get("label") if isinstance(b["topics"][t], dict) else None)
                     or TAXONOMY.get(t, {}).get("name", t.replace("_", " ").title()),
        }
        for t in a["topics"] if t in b["topics"]
    }
    return {"available": True, "overall": {"pre": _num(a.get("overall")), "post": _num(b.get("overall")),
            "delta": _delta(a.get("overall"), b.get("overall"))}, "topics": topics,
            "note": "Single-user result from a prototype question pool; not a validated learning-effect estimate."}


# ------------------------------------------------------------------ Skill Passport
def backfill_passport_holders():
    """Replace the retired anonymous holder label on existing credentials.

    The payload is re-signed so public verification stays valid. Runs at startup
    and is idempotent; new passports store the account holder's name directly.
    """
    for row in allr("SELECT p.id,p.payload,u.name FROM passports p JOIN users u ON u.id=p.user_id"):
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("holder") != "Anonymous candidate":
            continue
        payload["holder"] = row["name"] or "TalentForge candidate"
        run("UPDATE passports SET payload=?,signature=? WHERE id=?",
            (json.dumps(payload), E.sign_payload(payload, SECRET), row["id"]))


def create_passport_for_attempt(user_id, attempt_id, *, issued_by="admin_approved", release_id=None):
    """Create (or reuse) a passport for a human-approved assessment attempt.

    The score is copied from the stored deterministic result; this helper never
    changes marks. It is idempotent so re-approving a result does not duplicate
    the passport.
    """
    import assessment_workflow as workflow
    release = workflow.current_release(attempt_id)
    if not release or (release_id and release["id"] != release_id):
        return None
    release_id = release["id"]
    row = one("""SELECT a.result,a.finished,a.kind,u.name
                 FROM attempts a JOIN users u ON u.id=a.user_id
                 WHERE a.id=? AND a.user_id=? AND a.status='done'""",
              (attempt_id, user_id))
    if not row or not row["result"]:
        return None
    result = json.loads(row["result"])
    topics = result.get("topics", {}) if isinstance(result, dict) else {}
    skills = []
    for topic, entry in topics.items():
        if not isinstance(entry, dict) or entry.get("score") is None:
            continue
        skills.append({
            "skill": topic,
            "name": TAXONOMY.get(topic, {}).get("name", entry.get("label") or topic.replace("_", " ").title()),
            "score": entry["score"],
            "level": entry.get("level"),
            "questions": entry.get("total_questions", entry.get("n", 0)),
            "section": entry.get("section"),
            "trust": result.get("trust"),
            "date": result.get("date"),
        })
    if not skills:
        return None
    for existing in allr("SELECT id,payload,revoked FROM passports WHERE user_id=? AND source_attempt=? ORDER BY revoked,created DESC", (user_id, attempt_id)):
        if _json_field(existing["payload"], {}).get("release_id") == release_id:
            if not existing["revoked"]:
                return existing["id"]
            if existing["revoked"] == 1:
                return None  # Respect a holder's deliberate revocation.
    pid = secrets.token_urlsafe(9)
    now = time.time()
    payload = {
        "pid": pid,
        "issued": time.strftime("%Y-%m-%d", time.localtime(now)),
        "expires": time.strftime("%Y-%m-%d", time.localtime(now + 365 * 86400)),
        "holder": row["name"] or "TalentForge candidate",
        "skills": skills,
        "overall": result.get("overall"),
        "level": result.get("level"),
        "trust": result.get("trust"),
        "section_scores": result.get("section_scores"),
        "scoring_version": result.get("scoring_version"),
        "attempt_id": attempt_id,
        "release_id": release_id, "credential_version": "skill-passport-v2",
        "honesty": workflow.review_state(attempt_id)["honesty"],
        "assessment": {"overall": result.get("overall"), "review_decision": "approved",
                       "reviewed_at": workflow.review_state(attempt_id)["academic_reviewed_at"], "kind": row["kind"]},
        "verification": issued_by,
        "verified_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "issuer": "TalentForge Global R0 prototype",
    }
    run("""INSERT INTO passports(id,user_id,payload,signature,created,source_attempt)
           VALUES (?,?,?,?,?,?)""",
        (pid, user_id, json.dumps(payload), E.sign_payload(payload, SECRET), now, attempt_id))
    audit(user_id, "passport_auto_created", pid + ":" + attempt_id)
    return pid


@app.delete("/api/passport/{pid}")
def revoke_passport(pid: str, u=Depends(current_user)):
    p = one("SELECT 1 FROM passports WHERE id=? AND user_id=?", (pid, u["id"]))
    if not p: raise HTTPException(404, "Not found")
    run("UPDATE passports SET revoked=1 WHERE id=?", (pid,))
    audit(u["id"], "passport_revoke", pid)
    return {"revoked": True}


@app.get("/api/public/passport/{pid}")
def public_passport(pid: str):
    p = one("SELECT * FROM passports WHERE id=?", (pid,))
    if not p: raise HTTPException(404, "Passport not found")
    payload = json.loads(p["payload"])
    valid = hmac.compare_digest(p["signature"], E.sign_payload(payload, SECRET))
    if p["revoked"]: return {"revoked": True, "review_required": p["revoked"] == 2, "signature_valid": valid}
    assessment = payload.get("assessment", {})
    attempt_id = assessment.get("attempt_id") or payload.get("attempt_id") or p.get("source_attempt")
    current_review = one("""SELECT 1 FROM attempts a JOIN admin_attempt_reviews r ON r.attempt_id=a.id
                            WHERE a.id=? AND a.user_id=? AND a.status='done' AND r.decision='approved'""",
                         (attempt_id, p["user_id"])) if attempt_id else None
    if not current_review:
        return {"revoked": True, "review_required": True, "signature_valid": valid}
    import assessment_workflow as workflow
    release = workflow.current_release(attempt_id)
    if not release or payload.get("release_id") != release["id"]:
        return {"revoked": True, "review_required": True, "signature_valid": valid}
    public_payload = payload
    if isinstance(assessment, dict):
        public_payload = {**payload, "assessment": {key: value for key, value in assessment.items() if key != "attempt_id"}}
    return {"revoked": False, "expired": payload["expires"] < time.strftime("%Y-%m-%d"), "signature_valid": valid, "signature": p["signature"][:16], "passport": public_payload}


# Initialise the base schema before enterprise/admin modules create their extension tables.
init_db()

# PRD expansion: company, job and recruiter/admin APIs.
from enterprise import router as enterprise_router
app.include_router(enterprise_router)

# ------------------------------------------------------------------ MCP (additive, flag-guarded)
# The REST bridge that powers the in-app MCP console is always registered; the
# real MCP transport (stdio + Streamable HTTP) is mounted only when MCP_ENABLED
# is on. Imports are lazy and guarded so an optional dependency can never stop
# the app from booting.
from mcp_api import router as mcp_router
app.include_router(mcp_router)

if os.getenv("MCP_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}:
    try:
        from mcp_server import mount_mcp
        mount_mcp(app)
    except Exception:  # pragma: no cover - MCP must never break boot
        log.exception("MCP transport could not be mounted; the REST bridge stays available")

# ------------------------------------------------------------------ Agent features (additive, flag-guarded)
# F-A integrity analyst + F-B question assist. Routes are always registered and
# return 503 when their flag is off; no existing route or table is touched.
from agent_api import router as agent_router
app.include_router(agent_router)

# ------------------------------------------------------------------ Agent platform (additive)
# One orchestrator for the candidate/company/admin copilots. Draft-only writes
# go to the new agent_artifacts queue; no existing route or table is touched.
from agent_console_api import router as agent_console_router
app.include_router(agent_console_router)

# ------------------------------------------------------------------ Voice AI interview (additive)
# Invites, sessions, turns and the admin human-review gate. The AI only asks
# questions; audio lives in object storage, never in the database.
from ai_interview import router as ai_interview_router
app.include_router(ai_interview_router)

# ------------------------------------------------------------------ Notification center (all roles)
import notification_center as _notification_center
app.include_router(_notification_center.bind(current_user))


# ------------------------------------------------------------------ PostgreSQL timestamp precision
def promote_real_columns_to_double() -> list:
    """PostgreSQL REAL is a 4-byte float: Unix timestamps (~1.7e9) only keep
    ~128 s resolution, which breaks login lockouts, review ordering and
    expiry checks. Widen every remaining REAL column to DOUBLE PRECISION once.
    Lossless and idempotent. Tables that hold file bytes (BYTEA) are skipped so
    start-up never rewrites large blobs; their timestamps only drive coarse
    retention. SQLite already stores REAL as an 8-byte float."""
    if not DATABASE_URL:
        return []
    promoted = []
    rows = allr("SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema=current_schema()")
    blob_tables = {r["table_name"] for r in rows if r["data_type"] == "bytea"}
    for r in rows:
        table, column = r["table_name"], r["column_name"]
        if r["data_type"] != "real" or table in blob_tables:
            continue
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", table) or not re.fullmatch(r"[a-z_][a-z0-9_]*", column):
            continue
        try:
            run(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE DOUBLE PRECISION USING {column}::double precision")
            promoted.append(f"{table}.{column}")
        except Exception as exc:  # never block start-up on a single column
            log.warning("Could not widen %s.%s to DOUBLE PRECISION: %s", table, column, type(exc).__name__)
    if promoted:
        log.info("Widened %d REAL timestamp columns to DOUBLE PRECISION", len(promoted))
    return promoted


# Create the lazily-initialised agent/AI tables now, so their timestamp
# columns are widened in the same start-up pass.
for _lazy_schema in ("agent_platform", "ai_routing", "agent_questions"):
    try:
        __import__(_lazy_schema).ensure_schema()
    except Exception as _exc:  # optional modules must never block start-up
        log.warning("Schema init for %s skipped: %s", _lazy_schema, type(_exc).__name__)
promote_real_columns_to_double()
