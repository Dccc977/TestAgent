"""飞书用户授权与本机令牌续期；令牌只存于忽略提交的本地数据库。"""

from __future__ import annotations

import argparse
import secrets
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from config import Settings, get_settings
from tools.common import ToolFailure


TOKEN_PATH = Path(__file__).resolve().parents[1] / "results" / "feishu_oauth.sqlite3"
REDIRECT_URI = "http://localhost:3000/callback"
SCOPES = "docx:document:readonly wiki:node:read wiki:wiki:readonly docs:document.media:download offline_access"
TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"


def authorization_url(settings: Settings, state: str) -> str:
    return "https://accounts.feishu.cn/open-apis/authen/v1/authorize?" + urlencode({
        "client_id": settings.FEISHU_APP_ID,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": state,
    })


def _connect() -> sqlite3.Connection:
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(TOKEN_PATH, timeout=30)
    connection.execute("CREATE TABLE IF NOT EXISTS feishu_oauth (id INTEGER PRIMARY KEY CHECK(id=1), "
                       "access_token TEXT NOT NULL, refresh_token TEXT NOT NULL, "
                       "access_expires_at REAL NOT NULL, refresh_expires_at REAL NOT NULL)")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(feishu_oauth)")}
    if "app_id" not in columns:
        connection.execute("ALTER TABLE feishu_oauth ADD COLUMN app_id TEXT NOT NULL DEFAULT ''")
    return connection


def _request_token(settings: Settings, values: dict) -> dict:
    with httpx.Client(timeout=settings.HTTP_TIMEOUT_SECONDS, trust_env=settings.HTTP_TRUST_ENV) as client:
        response = client.post(TOKEN_URL, json={
            **values, "client_id": settings.FEISHU_APP_ID,
            "client_secret": settings.FEISHU_APP_SECRET,
        })
        payload = response.json()
        if response.is_error or payload.get("code") != 0:
            raise ToolFailure("FEISHU_OAUTH_ERROR", f"飞书用户授权失败（code={payload.get('code')}）")
        if not payload.get("access_token") or not payload.get("refresh_token"):
            raise ToolFailure("FEISHU_OAUTH_ERROR", "飞书未返回可续期令牌；请检查 offline_access 权限")
        return payload


def _save(connection: sqlite3.Connection, payload: dict, settings: Settings) -> None:
    now = time.time()
    connection.execute(
        "INSERT INTO feishu_oauth (id, access_token, refresh_token, access_expires_at, "
        "refresh_expires_at, app_id) VALUES (1, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET access_token=excluded.access_token, "
        "refresh_token=excluded.refresh_token, access_expires_at=excluded.access_expires_at, "
        "refresh_expires_at=excluded.refresh_expires_at, app_id=excluded.app_id",
        (payload["access_token"], payload["refresh_token"],
         now + int(payload["expires_in"]), now + int(payload["refresh_token_expires_in"]),
         settings.FEISHU_APP_ID),
    )


def exchange_code(settings: Settings, code: str) -> None:
    payload = _request_token(settings, {"grant_type": "authorization_code", "code": code,
                                        "redirect_uri": REDIRECT_URI})
    with _connect() as connection:
        _save(connection, payload, settings)


def user_token(settings: Settings) -> str | None:
    """无授权时返回 None；已授权时串行刷新，避免一次性令牌被并发消费。"""
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT access_token, refresh_token, access_expires_at, refresh_expires_at, app_id "
            "FROM feishu_oauth WHERE id=1").fetchone()
        if row is None or row[4] != settings.FEISHU_APP_ID:
            connection.commit()
            return None
        if row[2] > time.time() + 60:
            connection.commit()
            return row[0]
        if row[3] <= time.time() + 60:
            raise ToolFailure("FEISHU_REAUTHORIZE", "飞书授权已过期；请重新授权")
        payload = _request_token(settings, {"grant_type": "refresh_token", "refresh_token": row[1]})
        _save(connection, payload, settings)
        connection.commit()
        return payload["access_token"]
    finally:
        connection.close()


def authorize(settings: Settings) -> None:
    state = secrets.token_urlsafe(32)
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if parsed.path != "/callback" or query.get("state", [""])[0] != state:
                self.send_error(400, "invalid OAuth callback")
                return
            result["code"] = query.get("code", [""])[0]
            result["error"] = query.get("error", [""])[0]
            body = "飞书授权已收到，可关闭此页。" if result["code"] else "飞书授权未完成。"
            encoded = body.encode("utf-8")
            self.send_response(200 if result["code"] else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            pass  # 不记录包含一次性授权码的 URL

    server = HTTPServer(("127.0.0.1", 3000), Handler)
    server.timeout = 1
    print(authorization_url(settings, state), flush=True)
    try:
        deadline = time.monotonic() + 900
        while not result and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if not result.get("code"):
        raise ToolFailure("FEISHU_OAUTH_ERROR", "飞书授权未完成")
    exchange_code(settings, result["code"])
    print("飞书用户授权已保存，可自动续期。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["authorize"])
    parser.parse_args()
    authorize(get_settings())
