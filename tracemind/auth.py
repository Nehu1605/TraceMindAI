"""Authentication, RBAC, optional TOTP, per-workspace ingestion keys, rate limiting, audit and workspace isolation.

Standard library only. Disabled by default (AUTH_ENABLED=false): the dashboard/API then behave exactly as before
(single optional X-API-Key). When enabled:

  * users have a role - admin | engineer | viewer - and belong to ONE workspace;
  * each workspace has its OWN SQLite telemetry store and its own graph (hard isolation: a request can only ever be
    served by the pipeline of the workspace in its credentials - there is no workspace id in the URL to tamper with);
  * telemetry sources authenticate with per-workspace ingestion keys (shown once, stored hashed, rotatable/revocable);
  * passwords use PBKDF2-HMAC-SHA256; sessions are HMAC-signed, expiring and revocable; failed logins lock the account;
  * every mutating action and every denial is written to an audit log.
TLS is NOT terminated here - run behind a reverse proxy (see docs/DEPLOYMENT.md).
"""
from __future__ import annotations
import base64
import contextvars
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import struct
import threading
import time
from dataclasses import dataclass
from typing import Mapping

ROLES = {"admin": {"read", "write", "approve", "manage"},
         "engineer": {"read", "write", "approve"},
         "viewer": {"read"}}
MIN_PASSWORD = 10
MAX_FAILED, LOCK_S = 5, 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces(id TEXT PRIMARY KEY, name TEXT NOT NULL, created_ns INTEGER);
CREATE TABLE IF NOT EXISTS users(
  id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL, role TEXT NOT NULL, workspace_id TEXT NOT NULL,
  totp_secret TEXT, totp_enabled INTEGER DEFAULT 0, disabled INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
  locked_until REAL DEFAULT 0, created_ns INTEGER);
CREATE TABLE IF NOT EXISTS sessions(jti TEXT PRIMARY KEY, user_id TEXT, exp REAL, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS ingest_keys(
  id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, name TEXT, prefix TEXT, key_hash TEXT UNIQUE NOT NULL,
  created_ns INTEGER, expires_ns INTEGER, revoked_ns INTEGER, last_used_ns INTEGER);
CREATE TABLE IF NOT EXISTS control_audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ns INTEGER, actor TEXT, action TEXT, workspace_id TEXT, detail TEXT);
"""


class AuthError(Exception):
    def __init__(self, msg: str, status: int = 401):
        super().__init__(msg); self.status = status


@dataclass
class Principal:
    kind: str                 # user | ingest
    workspace_id: str
    role: str = "viewer"
    user_id: str = ""
    username: str = ""
    key_id: str = ""

    @property
    def name(self) -> str:
        return self.username or f"ingest-key:{self.key_id}"


# ---------------------------------------------------------------- helpers
def hash_password(pw: str, salt: bytes | None = None, iters: int = 200_000) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iters)
    return f"pbkdf2${iters}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, iters, salt, dk = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(iters))
        return hmac.compare_digest(calc, base64.b64decode(dk))
    except Exception:  # noqa: BLE001
        return False


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def totp_code(secret_b32: str, t: float | None = None, step: int = 30, digits: int = 6) -> str:
    """RFC 6238 (HMAC-SHA1)."""
    key = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8), casefold=True)
    counter = int((t if t is not None else time.time()) // step)
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = h[-1] & 0x0F
    code = (struct.unpack(">I", h[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def totp_verify(secret_b32: str, code: str, t: float | None = None, window: int = 1) -> bool:
    now = t if t is not None else time.time()
    return any(hmac.compare_digest(totp_code(secret_b32, now + d * 30), str(code).strip()) for d in range(-window, window + 1))


# ---------------------------------------------------------------- rate limiting (token bucket, in memory)
class RateLimiter:
    def __init__(self):
        self._b: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, per_min: int, now: float | None = None) -> tuple[bool, float]:
        """Returns (allowed, retry_after_seconds). per_min<=0 disables limiting."""
        if per_min <= 0:
            return True, 0.0
        now = now if now is not None else time.monotonic()
        rate = per_min / 60.0
        with self._lock:
            tokens, last = self._b.get(key, (float(per_min), now))
            tokens = min(float(per_min), tokens + (now - last) * rate)
            if tokens >= 1.0:
                self._b[key] = (tokens - 1.0, now)
                return True, 0.0
            self._b[key] = (tokens, now)
            if len(self._b) > 50_000:                      # bound memory
                self._b.clear()
            return False, round((1.0 - tokens) / rate, 2)


# ---------------------------------------------------------------- service
class AuthService:
    def __init__(self, db_path: str, secret: str = "", session_ttl_s: float = 8 * 3600):
        self.secret = (secret or secrets.token_hex(32)).encode()
        self.random_secret = not secret            # sessions will not survive a restart if no AUTH_SECRET is configured
        self.ttl = session_ttl_s
        self._lock = threading.RLock()
        self._c = sqlite3.connect(db_path, check_same_thread=False)
        self._c.row_factory = sqlite3.Row
        self._c.executescript(SCHEMA); self._c.commit()

    def _q(self, sql, p=()):
        with self._lock:
            return [dict(r) for r in self._c.execute(sql, p).fetchall()]

    def _x(self, sql, p=()):
        with self._lock:
            cur = self._c.execute(sql, p); self._c.commit(); return cur.rowcount

    def audit(self, actor: str, action: str, workspace_id: str = "", detail: dict | str = ""):
        self._x("INSERT INTO control_audit(ts_ns,actor,action,workspace_id,detail) VALUES(?,?,?,?,?)",
                (time.time_ns(), actor, action, workspace_id, detail if isinstance(detail, str) else json.dumps(detail, default=str)))

    def list_audit(self, workspace_id: str | None = None, limit: int = 200) -> list[dict]:
        if workspace_id:
            return self._q("SELECT * FROM control_audit WHERE workspace_id=? ORDER BY id DESC LIMIT ?", (workspace_id, limit))
        return self._q("SELECT * FROM control_audit ORDER BY id DESC LIMIT ?", (limit,))

    # ---- workspaces / users
    def create_workspace(self, name: str, ws_id: str | None = None) -> dict:
        wid = ws_id or re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or f"ws-{secrets.token_hex(3)}"
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", wid):
            raise AuthError("invalid workspace id", 422)
        self._x("INSERT OR IGNORE INTO workspaces VALUES(?,?,?)", (wid, name, time.time_ns()))
        return {"id": wid, "name": name}

    def workspaces(self) -> list[dict]:
        return self._q("SELECT id,name,created_ns FROM workspaces ORDER BY id")

    def workspace_exists(self, wid: str) -> bool:
        return bool(self._q("SELECT 1 FROM workspaces WHERE id=?", (wid,)))

    def create_user(self, username: str, password: str, role: str, workspace_id: str, actor: str = "system") -> dict:
        if role not in ROLES:
            raise AuthError(f"role must be one of {sorted(ROLES)}", 422)
        if len(password) < MIN_PASSWORD:
            raise AuthError(f"password must be at least {MIN_PASSWORD} characters", 422)
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{3,64}", username):
            raise AuthError("invalid username", 422)
        if not self.workspace_exists(workspace_id):
            raise AuthError("unknown workspace", 404)
        uid = f"u-{secrets.token_hex(5)}"
        try:
            self._x("INSERT INTO users(id,username,pw_hash,role,workspace_id,created_ns) VALUES(?,?,?,?,?,?)",
                    (uid, username, hash_password(password), role, workspace_id, time.time_ns()))
        except sqlite3.IntegrityError:
            raise AuthError("username already exists", 409)
        self.audit(actor, "user_created", workspace_id, {"username": username, "role": role})
        return {"id": uid, "username": username, "role": role, "workspace_id": workspace_id}

    def users(self, workspace_id: str | None = None) -> list[dict]:
        sql = "SELECT id,username,role,workspace_id,totp_enabled,disabled,created_ns FROM users"
        return self._q(sql + (" WHERE workspace_id=?" if workspace_id else "") + " ORDER BY username", (workspace_id,) if workspace_id else ())

    def set_disabled(self, user_id: str, disabled: bool, actor: str):
        self._x("UPDATE users SET disabled=? WHERE id=?", (int(disabled), user_id))
        if disabled:
            self._x("UPDATE sessions SET revoked=1 WHERE user_id=?", (user_id,))
        self.audit(actor, "user_disabled" if disabled else "user_enabled", detail={"user_id": user_id})

    def bootstrap_admin(self, username: str, password: str, default_ws: str = "default") -> bool:
        """Create the default workspace and first admin when no user exists. Returns True if created."""
        if not username or not password or self._q("SELECT 1 FROM users LIMIT 1"):
            self.create_workspace("Default", default_ws)
            return False
        self.create_workspace("Default", default_ws)
        self.create_user(username, password, "admin", default_ws, actor="bootstrap")
        return True

    # ---- sessions / login
    def login(self, username: str, password: str, totp: str | None = None) -> dict:
        rows = self._q("SELECT * FROM users WHERE username=?", (username,))
        u = rows[0] if rows else None
        if u and u["locked_until"] > time.time():
            self.audit(username, "login_locked", u["workspace_id"])
            raise AuthError("account temporarily locked after repeated failures", 429)
        if not u or u["disabled"] or not verify_password(password, u["pw_hash"]):
            if u:
                f = u["failed"] + 1
                self._x("UPDATE users SET failed=?, locked_until=? WHERE id=?", (0 if f >= MAX_FAILED else f, time.time() + LOCK_S if f >= MAX_FAILED else 0, u["id"]))
            self.audit(username, "login_failed", u["workspace_id"] if u else "")
            raise AuthError("invalid credentials")
        if u["totp_enabled"]:
            if not totp or not totp_verify(u["totp_secret"], totp):
                self.audit(username, "login_failed_totp", u["workspace_id"])
                raise AuthError("a valid authenticator code is required", 401)
        self._x("UPDATE users SET failed=0, locked_until=0 WHERE id=?", (u["id"],))
        jti, exp = secrets.token_hex(12), time.time() + self.ttl
        self._x("INSERT INTO sessions VALUES(?,?,?,0)", (jti, u["id"], exp))
        body = base64.urlsafe_b64encode(json.dumps({"j": jti, "u": u["id"], "e": exp}).encode()).decode().rstrip("=")
        sig = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()
        self.audit(username, "login", u["workspace_id"])
        return {"token": f"tms.{body}.{sig}", "expires_in_s": self.ttl, "username": username, "role": u["role"], "workspace_id": u["workspace_id"]}

    def logout(self, token: str):
        p = self._parse(token)
        if p:
            self._x("UPDATE sessions SET revoked=1 WHERE jti=?", (p["j"],))

    def _parse(self, token: str) -> dict | None:
        try:
            tag, body, sig = token.split(".")
            if tag != "tms" or not hmac.compare_digest(sig, hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()):
                return None
            d = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            return d if d["e"] > time.time() else None
        except Exception:  # noqa: BLE001
            return None

    def verify_token(self, token: str) -> Principal | None:
        d = self._parse(token)
        if not d:
            return None
        s = self._q("SELECT revoked FROM sessions WHERE jti=?", (d["j"],))
        u = self._q("SELECT * FROM users WHERE id=?", (d["u"],))
        if not s or s[0]["revoked"] or not u or u[0]["disabled"]:
            return None
        return Principal("user", u[0]["workspace_id"], u[0]["role"], u[0]["id"], u[0]["username"])

    # ---- TOTP (optional second factor)
    def totp_setup(self, user_id: str) -> dict:
        secret = base64.b32encode(os.urandom(20)).decode().rstrip("=")
        self._x("UPDATE users SET totp_secret=?, totp_enabled=0 WHERE id=?", (secret, user_id))
        u = self._q("SELECT username FROM users WHERE id=?", (user_id,))[0]
        return {"secret": secret, "otpauth_uri": f"otpauth://totp/TraceMind:{u['username']}?secret={secret}&issuer=TraceMind",
                "note": "Add to an authenticator app, then confirm with a code via /api/auth/totp/enable. Shown once."}

    def totp_enable(self, user_id: str, code: str) -> bool:
        u = self._q("SELECT totp_secret FROM users WHERE id=?", (user_id,))
        if not u or not u[0]["totp_secret"] or not totp_verify(u[0]["totp_secret"], code):
            return False
        self._x("UPDATE users SET totp_enabled=1 WHERE id=?", (user_id,))
        self.audit(user_id, "totp_enabled")
        return True

    # ---- ingestion keys
    def create_ingest_key(self, workspace_id: str, name: str, ttl_days: float | None = None, actor: str = "system") -> dict:
        if not self.workspace_exists(workspace_id):
            raise AuthError("unknown workspace", 404)
        raw = f"tmk_{secrets.token_urlsafe(30)}"
        kid = f"k-{secrets.token_hex(4)}"
        exp = int(time.time_ns() + ttl_days * 86400e9) if ttl_days else None
        self._x("INSERT INTO ingest_keys(id,workspace_id,name,prefix,key_hash,created_ns,expires_ns) VALUES(?,?,?,?,?,?,?)",
                (kid, workspace_id, name, raw[:10], _sha(raw), time.time_ns(), exp))
        self.audit(actor, "ingest_key_created", workspace_id, {"key_id": kid, "name": name})
        return {"id": kid, "key": raw, "workspace_id": workspace_id, "name": name,
                "note": "This is the only time the key is shown; only its hash is stored."}

    def rotate_ingest_key(self, key_id: str, grace_s: float = 3600, actor: str = "system") -> dict:
        old = self._q("SELECT * FROM ingest_keys WHERE id=? AND revoked_ns IS NULL", (key_id,))
        if not old:
            raise AuthError("key not found or revoked", 404)
        new = self.create_ingest_key(old[0]["workspace_id"], old[0]["name"], actor=actor)
        self._x("UPDATE ingest_keys SET expires_ns=? WHERE id=?", (int(time.time_ns() + grace_s * 1e9), key_id))
        self.audit(actor, "ingest_key_rotated", old[0]["workspace_id"], {"old": key_id, "new": new["id"], "grace_s": grace_s})
        return {**new, "old_key_valid_for_s": grace_s}

    def revoke_ingest_key(self, key_id: str, actor: str = "system"):
        n = self._x("UPDATE ingest_keys SET revoked_ns=? WHERE id=? AND revoked_ns IS NULL", (time.time_ns(), key_id))
        self.audit(actor, "ingest_key_revoked", detail={"key_id": key_id, "found": bool(n)})

    def ingest_keys(self, workspace_id: str) -> list[dict]:
        return self._q("SELECT id,name,prefix,created_ns,expires_ns,revoked_ns,last_used_ns FROM ingest_keys WHERE workspace_id=?", (workspace_id,))

    def verify_ingest_key(self, raw: str) -> Principal | None:
        r = self._q("SELECT * FROM ingest_keys WHERE key_hash=?", (_sha(raw),))
        if not r:
            return None
        k = r[0]
        now = time.time_ns()
        if k["revoked_ns"] or (k["expires_ns"] and k["expires_ns"] < now):
            return None
        self._x("UPDATE ingest_keys SET last_used_ns=? WHERE id=?", (now, k["id"]))
        return Principal("ingest", k["workspace_id"], "ingest", key_id=k["id"])


# ---------------------------------------------------------------- request decisions (framework independent, unit-testable)
def authenticate(svc: AuthService, headers: Mapping[str, str]) -> Principal | None:
    h = {k.lower(): v for k, v in headers.items()}
    auth = h.get("authorization", "")
    cand = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    key = h.get("x-api-key", "").strip()
    for tok in (cand, key):
        if tok.startswith("tms."):
            p = svc.verify_token(tok)
            if p:
                return p
        elif tok.startswith("tmk_"):
            p = svc.verify_ingest_key(tok)
            if p:
                return p
    return None


def required_permission(method: str, path: str) -> str | None:
    """None = public. Otherwise the permission a USER role needs ('ingest' is for ingestion keys)."""
    if path in ("/", "/api/health", "/api/auth/login") or path.startswith("/static/"):
        return None
    if path.startswith("/v1/"):
        return "ingest"
    if path.startswith("/api/auth/") or path.startswith("/api/audit") or path.startswith("/api/admin"):
        return "manage" if not path.endswith(("/me", "/logout")) else "read"
    if "/remediations/" in path and path.endswith(("/approve", "/reject", "/execute")):
        return "approve"
    return "read" if method in ("GET", "HEAD", "OPTIONS") else "write"


def decide(p: Principal | None, method: str, path: str) -> tuple[bool, int, str]:
    need = required_permission(method, path)
    if need is None:
        return True, 200, ""
    if p is None:
        return False, 401, "authentication required (Authorization: Bearer <session token> or X-API-Key: <ingestion key>)"
    if need == "ingest":
        return (True, 200, "") if p.kind == "ingest" or "write" in ROLES.get(p.role, set()) else (False, 403, "role may not ingest telemetry")
    if p.kind == "ingest":
        return False, 403, "ingestion keys can only write telemetry to /v1/*"
    if need in ROLES.get(p.role, set()):
        return True, 200, ""
    return False, 403, f"role '{p.role}' lacks the '{need}' permission"


# ---------------------------------------------------------------- workspace isolation
current_workspace: contextvars.ContextVar[str] = contextvars.ContextVar("tracemind_workspace", default="default")


class WorkspaceManager:
    """One Pipeline (own SQLite file + own graph) per workspace, created lazily from `factory(workspace_id)`."""

    def __init__(self, factory, default_ws: str = "default"):
        self._factory, self.default_ws = factory, default_ws
        self._p: dict[str, object] = {}
        self._lock = threading.Lock()

    def get(self, wid: str):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", wid or ""):
            raise AuthError("invalid workspace", 400)
        with self._lock:
            if wid not in self._p:
                self._p[wid] = self._factory(wid)
            return self._p[wid]

    def ids(self) -> list[str]:
        return sorted(self._p)


class WorkspaceProxy:
    """Looks like a Pipeline; every attribute access is routed to the pipeline of the CURRENT request's workspace."""

    def __init__(self, manager: WorkspaceManager):
        object.__setattr__(self, "_m", manager)

    def __getattr__(self, name):
        return getattr(self._m.get(current_workspace.get()), name)
