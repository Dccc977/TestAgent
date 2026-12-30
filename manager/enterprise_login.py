"""Feishu identity, workbench sessions, and operator audit."""

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

import httpx


SESSION_COOKIE = "qa_session"
STATE_COOKIE = "qa_login_state"
SESSION_SECONDS = 8 * 3600
ROLE_LEVEL = {"viewer": 0, "qa": 1, "admin": 2}
AUTHORIZE_URL = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
USER_INFO_URL = "https://open.feishu.cn/open-apis/authen/v1/user_info"


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class EnterpriseLogin:
    def __init__(self, settings, path):
        self.settings = settings
        self.path = path
        self.redirect_uri = settings.MANAGER_FEISHU_REDIRECT_URI
        url = urlsplit(self.redirect_uri)
        self.secure = url.scheme == "https"
        self.origin = f"{url.scheme}://{url.netloc}"
        self.identity_scope = f"{settings.FEISHU_APP_ID}:{settings.MANAGER_FEISHU_TENANT_KEY}"
        self.ready = bool(
            settings.FEISHU_APP_ID and settings.FEISHU_APP_SECRET
            and settings.MANAGER_FEISHU_TENANT_KEY and url.hostname
            and url.path == "/auth/feishu/callback" and not (url.query or url.fragment or url.username)
            and (self.secure or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))
        )
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS members (
                    open_id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY, open_id TEXT NOT NULL, expires INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS login_states (
                    token TEXT PRIMARY KEY, expires INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operator_audit (
                    id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL, actor TEXT NOT NULL,
                    action TEXT NOT NULL, status TEXT NOT NULL, target TEXT NOT NULL
                );
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def begin(self):
        state = secrets.token_urlsafe(32)
        with self.db() as db:
            db.execute("DELETE FROM login_states WHERE expires <= ?", (time.time(),))
            db.execute("INSERT INTO login_states VALUES (?, ?)", (token_hash(state), time.time() + 300))
        query = urlencode({"client_id": self.settings.FEISHU_APP_ID, "response_type": "code",
                           "redirect_uri": self.redirect_uri, "state": state})
        return state, f"{AUTHORIZE_URL}?{query}"

    def consume_state(self, state):
        with self.db() as db:
            cursor = db.execute("DELETE FROM login_states WHERE token = ? AND expires > ?",
                                (token_hash(state), time.time()))
            return cursor.rowcount == 1

    def fetch_identity(self, code):
        with httpx.Client(timeout=20, trust_env=self.settings.HTTP_TRUST_ENV) as client:
            response = client.post(TOKEN_URL, json={
                "grant_type": "authorization_code", "client_id": self.settings.FEISHU_APP_ID,
                "client_secret": self.settings.FEISHU_APP_SECRET, "redirect_uri": self.redirect_uri, "code": code,
            })
            response.raise_for_status()
            token = response.json()["access_token"]
            response = client.get(USER_INFO_URL, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
            body = response.json()
            if body.get("code") != 0:
                raise ValueError("Feishu user info failed")
            return body["data"]

    def issue(self, identity):
        open_id = identity.get("open_id")
        if (identity.get("tenant_key") != self.settings.MANAGER_FEISHU_TENANT_KEY
                or not isinstance(open_id, str) or not open_id or len(open_id) > 100):
            raise PermissionError("此飞书账号不属于已配置企业")
        name = str(identity.get("name") or "飞书用户")[:100]
        token = secrets.token_urlsafe(32)
        with self.db() as db:
            db.execute("INSERT INTO members VALUES (?, ?, 'viewer') ON CONFLICT(open_id) DO UPDATE SET name=excluded.name",
                       (open_id, name))
            db.execute("DELETE FROM sessions WHERE expires <= ?", (time.time(),))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                       (self.session_hash(token), open_id, time.time() + SESSION_SECONDS))
        return token

    def session_hash(self, token):
        return token_hash(f"{self.identity_scope}:{token}")

    def effective_member(self, row):
        member = dict(row)
        if member["open_id"] in self.settings.MANAGER_FEISHU_ADMIN_OPEN_IDS:
            member["role"] = "admin"
        return member

    def session(self, token):
        if not self.ready or not token:
            return None
        with self.db() as db:
            row = db.execute("""SELECT m.* FROM sessions s JOIN members m USING(open_id)
                                WHERE s.token = ? AND s.expires > ?""", (self.session_hash(token), time.time())).fetchone()
        return self.effective_member(row) if row else None

    def logout(self, token):
        if token:
            with self.db() as db:
                db.execute("DELETE FROM sessions WHERE token = ?", (self.session_hash(token),))

    def members(self):
        with self.db() as db:
            return [self.effective_member(row) for row in db.execute("SELECT * FROM members ORDER BY name, open_id")]

    def set_role(self, open_id, role):
        if open_id in self.settings.MANAGER_FEISHU_ADMIN_OPEN_IDS:
            return False
        with self.db() as db:
            return db.execute("UPDATE members SET role = ? WHERE open_id = ?", (role, open_id)).rowcount == 1

    def audit(self, actor, action, status, target):
        with self.db() as db:
            db.execute("INSERT INTO operator_audit(timestamp,actor,action,status,target) VALUES (?,?,?,?,?)", (
                datetime.now(timezone.utc).isoformat(), actor, action, status,
                json.dumps(target, ensure_ascii=False),
            ))

    def recent_audit(self):
        with self.db() as db:
            rows = db.execute("SELECT * FROM operator_audit ORDER BY id DESC LIMIT 100").fetchall()
            names = {row["open_id"]: row["name"] for row in db.execute("SELECT open_id,name FROM members")}
        return [{**dict(row), "name": names.get(row["actor"].removeprefix("feishu:"), row["actor"]),
                 "target": json.loads(row["target"])} for row in rows]
