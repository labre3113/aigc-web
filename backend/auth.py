"""单人账号认证、PBKDF2 密码哈希、会话管理、CSRF 校验与登录限流。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import sqlite3
from dataclasses import dataclass
from http.cookies import SimpleCookie

from backend.config import AppConfig
from backend.database import unix_now, utc_now_iso

SESSION_COOKIE_NAME = "aigc_sid"
GUEST_USERNAME_PREFIX = "guest_"
PBKDF2_ITERATIONS = 260_000
MAX_LOGIN_FAILURES = 5
LOCKOUT_SECONDS = 300


def is_guest_username(username: str) -> bool:
    return str(username or "").startswith(GUEST_USERNAME_PREFIX)


@dataclass
class AuthSession:
    session_id: str
    user_id: int
    username: str
    csrf_token: str
    expires_at: float


def hash_password(password: str, salt: bytes | None = None) -> str:
    actual_salt = salt if salt is not None else secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        actual_salt,
        PBKDF2_ITERATIONS,
    )
    salt_b64 = base64.b64encode(actual_salt).decode("ascii")
    hash_b64 = base64.b64encode(derived).decode("ascii")
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iter_str, salt_b64, expected_b64 = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(expected_b64.encode("ascii"))
    except (ValueError, TypeError):
        return False
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(derived, expected)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def check_rate_limit(conn: sqlite3.Connection, key: str) -> tuple[bool, int]:
    now = unix_now()
    row = conn.execute(
        "SELECT fail_count, locked_until FROM login_attempts WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return True, 0
    locked_until = float(row["locked_until"])
    if locked_until > now:
        return False, max(1, int(locked_until - now))
    return True, 0


def record_login_failure(conn: sqlite3.Connection, key: str) -> tuple[int, int]:
    now = unix_now()
    row = conn.execute(
        "SELECT fail_count, locked_until, updated_at FROM login_attempts WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None or (now - float(row["updated_at"]) > LOCKOUT_SECONDS and float(row["locked_until"]) <= now):
        fail_count = 1
    else:
        fail_count = int(row["fail_count"]) + 1

    locked_until = now + LOCKOUT_SECONDS if fail_count >= MAX_LOGIN_FAILURES else 0.0
    conn.execute(
        """
        INSERT INTO login_attempts (key, fail_count, locked_until, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            fail_count = excluded.fail_count,
            locked_until = excluded.locked_until,
            updated_at = excluded.updated_at
        """,
        (key, fail_count, locked_until, now),
    )
    retry_after = int(locked_until - now) if locked_until > now else 0
    return fail_count, retry_after


def clear_login_failures(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM login_attempts WHERE key = ?", (key,))


def create_session(conn: sqlite3.Connection, user_id: int, config: AppConfig) -> tuple[str, AuthSession]:
    now_iso = utc_now_iso()
    now_ts = unix_now()
    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_token(raw_token)
    session_id = secrets.token_hex(12)
    csrf_token = secrets.token_urlsafe(24)
    expires_at = now_ts + config.session_ttl_seconds

    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now_ts,))
    conn.execute(
        """
        INSERT INTO sessions (id, user_id, token_hash, csrf_token, expires_at, created_at, last_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (session_id, user_id, token_hash, csrf_token, expires_at, now_iso, now_iso),
    )
    user = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    username = str(user["username"]) if user else "admin"
    return raw_token, AuthSession(
        session_id=session_id,
        user_id=user_id,
        username=username,
        csrf_token=csrf_token,
        expires_at=expires_at,
    )


def create_guest_session(conn: sqlite3.Connection, config: AppConfig) -> tuple[str, AuthSession]:
    now_iso = utc_now_iso()
    guest_username = f"{GUEST_USERNAME_PREFIX}{secrets.token_hex(6)}"
    cur = conn.execute(
        """
        INSERT INTO users (username, password_hash, created_at, updated_at)
        VALUES (?, 'disabled$guest', ?, ?)
        """,
        (guest_username, now_iso, now_iso),
    )
    guest_user_id = int(cur.lastrowid)
    return create_session(conn, guest_user_id, config)


def get_session_from_cookie(
    conn: sqlite3.Connection,
    cookie_header: str,
    config: AppConfig,
) -> AuthSession | None:
    if not cookie_header:
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:
        return None
    morsel = jar.get(SESSION_COOKIE_NAME)
    if morsel is None or not morsel.value:
        return None

    token_hash = _hash_token(morsel.value)
    now_ts = unix_now()
    row = conn.execute(
        """
        SELECT s.id, s.user_id, s.csrf_token, s.expires_at, u.username
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = ?
        """,
        (token_hash,),
    ).fetchone()
    if row is None:
        return None
    if float(row["expires_at"]) <= now_ts:
        conn.execute("DELETE FROM sessions WHERE id = ?", (row["id"],))
        return None

    new_expires = now_ts + config.session_ttl_seconds
    conn.execute(
        "UPDATE sessions SET expires_at = ?, last_seen_at = ? WHERE id = ?",
        (new_expires, utc_now_iso(), row["id"]),
    )
    return AuthSession(
        session_id=str(row["id"]),
        user_id=int(row["user_id"]),
        username=str(row["username"]),
        csrf_token=str(row["csrf_token"]),
        expires_at=new_expires,
    )


def delete_session(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


def verify_csrf(session: AuthSession, provided_token: str) -> bool:
    if not provided_token:
        return False
    return hmac.compare_digest(session.csrf_token, provided_token.strip())


def build_session_cookie(raw_token: str, config: AppConfig, max_age: int | None = None) -> str:
    age = config.session_ttl_seconds if max_age is None else max_age
    parts = [
        f"{SESSION_COOKIE_NAME}={raw_token}",
        "Path=/",
        "HttpOnly",
        "SameSite=Lax",
        f"Max-Age={age}",
    ]
    if config.cookie_secure:
        parts.append("Secure")
    return "; ".join(parts)


def build_clear_cookie(config: AppConfig) -> str:
    return build_session_cookie("", config, max_age=0)


def update_user_password(
    conn: sqlite3.Connection,
    user_id: int,
    new_password: str,
    keep_session_id: str | None = None,
) -> None:
    now_iso = utc_now_iso()
    conn.execute(
        "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
        (hash_password(new_password), now_iso, user_id),
    )
    if keep_session_id:
        conn.execute("DELETE FROM sessions WHERE user_id = ? AND id != ?", (user_id, keep_session_id))
    else:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
