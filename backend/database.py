"""SQLite WAL 数据层与初始化逻辑。"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from backend.config import AppConfig

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    csrf_token TEXT NOT NULL,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS login_attempts (
    key TEXT PRIMARY KEY,
    fail_count INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS prompts (
    profile_id TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    name TEXT NOT NULL,
    content TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, round_no)
);

CREATE TABLE IF NOT EXISTS model_configs (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    provider TEXT NOT NULL DEFAULT 'mock',
    base_url TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT 'mock-rewriter-v1',
    connect_timeout INTEGER NOT NULL DEFAULT 15,
    response_timeout INTEGER NOT NULL DEFAULT 150,
    max_retries INTEGER NOT NULL DEFAULT 3,
    concurrency INTEGER NOT NULL DEFAULT 1,
    profile_params_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE,
    title TEXT NOT NULL,
    source_type TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    rounds_planned INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL,
    current_stage TEXT NOT NULL DEFAULT 'queued',
    pause_requested INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_expires_at REAL,
    total_chunks INTEGER NOT NULL DEFAULT 0,
    completed_chunks INTEGER NOT NULL DEFAULT 0,
    warning_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    input_text TEXT NOT NULL,
    output_text TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL DEFAULT '{}',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(lease_expires_at);

CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    file_type TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_documents_job ON documents(job_id);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    chunk_key TEXT NOT NULL,
    para_index INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL,
    lang TEXT NOT NULL DEFAULT 'zh',
    is_editable INTEGER NOT NULL DEFAULT 1,
    original_text TEXT NOT NULL,
    prev_context TEXT NOT NULL DEFAULT '',
    next_context TEXT NOT NULL DEFAULT '',
    round1_text TEXT NOT NULL DEFAULT '',
    round2_text TEXT NOT NULL DEFAULT '',
    final_text TEXT NOT NULL DEFAULT '',
    manual_text TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    error_message TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE (job_id, chunk_key),
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_chunks_job_order ON chunks(job_id, para_index, chunk_index);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    chunk_id INTEGER NOT NULL,
    round_no INTEGER NOT NULL,
    attempt_no INTEGER NOT NULL,
    provider TEXT NOT NULL,
    model_name TEXT NOT NULL,
    prompt_version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE,
    FOREIGN KEY (chunk_id) REFERENCES chunks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_attempts_job ON attempts(job_id, created_at);

CREATE TABLE IF NOT EXISTS revisions (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    chunk_id INTEGER NOT NULL,
    instruction TEXT NOT NULL,
    round_mode TEXT NOT NULL DEFAULT 'current_round_revision',
    status TEXT NOT NULL DEFAULT 'queued',
    before_text TEXT NOT NULL,
    after_text TEXT NOT NULL DEFAULT '',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    error_message TEXT NOT NULL DEFAULT '',
    lease_owner TEXT,
    lease_expires_at REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE,
    FOREIGN KEY (chunk_id) REFERENCES chunks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_revisions_status ON revisions(status, created_at);

CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    chunk_id INTEGER,
    provider TEXT NOT NULL,
    model_name TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_usage_created ON usage(created_at);

CREATE TABLE IF NOT EXISTS guest_ip_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_ip TEXT NOT NULL,
    chars INTEGER NOT NULL DEFAULT 0,
    event_type TEXT NOT NULL DEFAULT 'job',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_guest_ip_usage_lookup ON guest_ip_usage(client_ip, event_type, created_at);

CREATE TABLE IF NOT EXISTS quota_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    client_ip TEXT NOT NULL,
    is_guest INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'job',
    chars INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quota_ledger_time ON quota_ledger(created_at);
CREATE INDEX IF NOT EXISTS idx_quota_ledger_user ON quota_ledger(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_quota_ledger_ip ON quota_ledger(client_ip, is_guest, created_at);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unix_now() -> float:
    return time.time()


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def db_session(db_path: Path, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        if immediate:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(config: AppConfig) -> None:
    from backend.auth import hash_password
    from backend.services.profiles import DEFAULT_PROFILE_PARAMS, PROFILE_DEFS, load_disk_prompt

    config.ensure_dirs()
    now = utc_now_iso()
    with db_session(config.db_path) as conn:
        conn.executescript(SCHEMA_SQL)

        admin_username = (config.init_username or "admin").strip() or "admin"
        user_row = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            (admin_username,),
        ).fetchone()
        if user_row is None:
            if config.env == "prod" and config.init_password == "change-me-before-prod":
                raise RuntimeError("生产环境禁止使用默认初始密码，请通过 AIGC_INIT_PASSWORD 设置强密码")
            conn.execute(
                "INSERT INTO users (username, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (admin_username, hash_password(config.init_password), now, now),
            )

        cfg_row = conn.execute("SELECT id FROM model_configs WHERE id = 1").fetchone()
        if cfg_row is None:
            default_model = "mock-rewriter-v1" if config.default_provider == "mock" else "gpt-4o-mini"
            conn.execute(
                """
                INSERT INTO model_configs (
                    id, provider, base_url, model_name,
                    connect_timeout, response_timeout, max_retries, concurrency,
                    profile_params_json, updated_at
                ) VALUES (1, ?, '', ?, 15, 150, 3, 1, ?, ?)
                """,
                (
                    config.default_provider,
                    default_model,
                    json.dumps(DEFAULT_PROFILE_PARAMS, ensure_ascii=False),
                    now,
                ),
            )

        for profile_id, meta in PROFILE_DEFS.items():
            for round_no in (1, 2):
                existing = conn.execute(
                    "SELECT 1 FROM prompts WHERE profile_id = ? AND round_no = ?",
                    (profile_id, round_no),
                ).fetchone()
                if existing is None:
                    content = load_disk_prompt(config.prompts_dir, profile_id, round_no)
                    conn.execute(
                        """
                        INSERT INTO prompts (profile_id, round_no, name, content, version, updated_at)
                        VALUES (?, ?, ?, ?, 1, ?)
                        """,
                        (profile_id, round_no, f"{meta['label']} · 第 {round_no} 轮", content, now),
                    )
