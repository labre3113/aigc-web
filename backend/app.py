"""纯 Python 标准库 WSGI Web 应用：认证、任务管理、导出、设置与静态前端。"""

from __future__ import annotations

import argparse
import email.parser
import email.policy
import json
import mimetypes
import re
import secrets
import threading
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, quote
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from socketserver import ThreadingMixIn

from backend.auth import (
    AuthSession,
    build_clear_cookie,
    build_session_cookie,
    check_rate_limit,
    clear_login_failures,
    create_guest_session,
    create_session,
    delete_session,
    get_session_from_cookie,
    is_guest_username,
    record_login_failure,
    update_user_password,
    verify_csrf,
    verify_password,
)
from backend.config import AppConfig, SecretsStore, load_config
from backend.database import db_session, init_db, utc_now_iso
from backend.services.chunker import build_chunks, split_plain_text_to_paragraphs
from backend.services.exporter import export_docx_bytes, export_txt_bytes
from backend.services.model import build_model_adapter
from backend.services.parser import DocumentValidationError, MAX_UPLOAD_BYTES, parse_uploaded_file
from backend.services.profiles import (
    DEFAULT_PROFILE_ID,
    DEFAULT_PROFILE_PARAMS,
    PROFILE_DEFS,
    get_model_config,
    get_prompts_map,
    list_profiles_payload,
    merge_profile_params,
    normalize_profile_id,
)
from backend.services.rewrite import recompute_job_output_and_stats
from backend.services.validator import check_fact_preservation, validate_base_url
from backend.worker import RewriteWorker

SECURITY_HEADERS = [
    (
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self'; style-src-elem 'self'; style-src-attr 'unsafe-inline'; script-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()"),
]

JOB_ID_RE = re.compile(r"^/api/jobs/([A-Za-z0-9_-]+)$")
JOB_ACTION_RE = re.compile(r"^/api/jobs/([A-Za-z0-9_-]+)/(pause|resume|cancel|revise|export)$")
JOB_CHUNK_RE = re.compile(r"^/api/jobs/([A-Za-z0-9_-]+)/chunks/(\d+)$")

MAX_CHUNK_MANUAL_CHARS = 3000
MAX_REVISION_INSTRUCTION_CHARS = 500
MAX_PENDING_REVISIONS_PER_JOB = 5
MAX_GUEST_ACTIVE_JOBS = 2


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class QuietWSGIRequestHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return


class RequestContext:
    def __init__(self, environ: dict[str, Any], trust_cf_ip: bool = False):
        self.environ = environ
        self.method = str(environ.get("REQUEST_METHOD", "GET")).upper()
        self.path = str(environ.get("PATH_INFO", "/"))
        self.query = parse_qs(str(environ.get("QUERY_STRING", "")), keep_blank_values=False)
        self.content_type = str(environ.get("CONTENT_TYPE", ""))
        self.cookie = str(environ.get("HTTP_COOKIE", ""))
        self.csrf_header = str(environ.get("HTTP_X_CSRF_TOKEN", ""))
        self.idempotency_key = str(environ.get("HTTP_IDEMPOTENCY_KEY", "")).strip()
        remote_addr = str(environ.get("REMOTE_ADDR", "127.0.0.1")).strip() or "127.0.0.1"
        if remote_addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            cf_ip = str(environ.get("HTTP_CF_CONNECTING_IP", "")).strip() if trust_cf_ip else ""
            real_ip = str(environ.get("HTTP_X_REAL_IP", "")).strip()
            xff_parts = [p.strip() for p in str(environ.get("HTTP_X_FORWARDED_FOR", "")).split(",") if p.strip()]
            rightmost_xff = xff_parts[-1] if xff_parts else ""
            self.client_ip = cf_ip or real_ip or rightmost_xff or remote_addr
        else:
            self.client_ip = remote_addr
        self._raw_body: bytes | None = None

    def read_body(self, max_bytes: int = MAX_UPLOAD_BYTES + 1024 * 1024) -> bytes:
        if self._raw_body is not None:
            return self._raw_body
        try:
            length = int(self.environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > max_bytes:
            raise ValueError("请求体超过允许上限")
        stream = self.environ.get("wsgi.input")
        if stream is None or length <= 0:
            self._raw_body = b""
            return self._raw_body
        self._raw_body = stream.read(length)
        return self._raw_body

    def read_json(self) -> dict[str, Any]:
        raw = self.read_body(2 * 1024 * 1024)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON 请求体必须是对象")
        return data

    def read_multipart(self) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
        raw = self.read_body()
        header_bytes = f"Content-Type: {self.content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        message = email.parser.BytesParser(policy=email.policy.default).parsebytes(header_bytes + raw)
        if not message.is_multipart():
            raise ValueError("无效的 multipart/form-data 请求")
        fields: dict[str, str] = {}
        files: dict[str, tuple[str, bytes]] = {}
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if not name:
                continue
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if filename is not None:
                files[str(name)] = (str(filename), payload)
            else:
                fields[str(name)] = payload.decode("utf-8", errors="replace")
        return fields, files


def _status_line(code: int) -> str:
    try:
        phrase = HTTPStatus(code).phrase
    except ValueError:
        phrase = "OK"
    return f"{code} {phrase}"


def _build_security_headers(cookie_secure: bool = False) -> list[tuple[str, str]]:
    headers = list(SECURITY_HEADERS)
    if cookie_secure:
        headers.append(("Strict-Transport-Security", "max-age=31536000; includeSubDomains"))
    return headers


def _json_response(
    start_response: Callable[..., Any],
    status_code: int,
    payload: dict[str, Any],
    extra_headers: list[tuple[str, str]] | None = None,
    cookie_secure: bool = False,
) -> list[bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        *_build_security_headers(cookie_secure),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    start_response(_status_line(status_code), headers)
    return [body]


def _bytes_response(
    start_response: Callable[..., Any],
    status_code: int,
    content_type: str,
    body: bytes,
    extra_headers: list[tuple[str, str]] | None = None,
    cache_control: str = "no-store",
    cookie_secure: bool = False,
) -> list[bytes]:
    headers = [
        ("Content-Type", content_type),
        ("Content-Length", str(len(body))),
        ("Cache-Control", cache_control),
        *_build_security_headers(cookie_secure),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    start_response(_status_line(status_code), headers)
    return [body]


def _make_preview(text: str, limit: int = 120) -> str:
    compact = re.sub(r"\s+", " ", (text or "").strip())
    if len(compact) <= limit:
        return compact
    return compact[:limit] + "…"


def _serialize_job_summary(row: Any) -> dict[str, Any]:
    try:
        meta = json.loads(row["meta_json"] or "{}")
    except json.JSONDecodeError:
        meta = {}
    try:
        params = json.loads(row["params_json"] or "{}")
    except json.JSONDecodeError:
        params = {}
    normalized_pid = normalize_profile_id(str(row["profile_id"]))
    profile_meta = PROFILE_DEFS.get(normalized_pid, PROFILE_DEFS[DEFAULT_PROFILE_ID])
    input_text = str(row["input_text"] or "")
    output_text = str(row["output_text"] or "")
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "source_type": str(row["source_type"]),
        "profile_id": str(row["profile_id"]),
        "profile_label": str(profile_meta.get("label") or row["profile_id"]),
        "rounds_planned": int(row["rounds_planned"]),
        "status": str(row["status"]),
        "current_stage": str(row["current_stage"]),
        "total_chunks": int(row["total_chunks"]),
        "completed_chunks": int(row["completed_chunks"]),
        "warning_count": int(row["warning_count"]),
        "error_message": str(row["error_message"] or ""),
        "input_preview": _make_preview(input_text),
        "output_preview": _make_preview(output_text),
        "input_chars": len(input_text),
        "output_chars": len(output_text),
        "params": params,
        "meta": meta,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def create_app(config: AppConfig | None = None) -> Callable[[dict[str, Any], Callable[..., Any]], Iterable[bytes]]:
    cfg = config or load_config()
    init_db(cfg)
    secrets_store = SecretsStore(cfg.secrets_path)

    def _require_auth(
        req: RequestContext,
        mutate: bool = False,
        admin_only: bool = False,
    ) -> tuple[AuthSession | None, tuple[int, dict[str, Any]] | None]:
        with db_session(cfg.db_path) as conn:
            session = get_session_from_cookie(conn, req.cookie, cfg)
        if session is None:
            return None, (401, {"error": "未登录或会话已过期，请重新登录"})
        if admin_only and is_guest_username(session.username):
            return None, (403, {"error": "该操作仅限管理员使用，请先登录管理员账号"})
        if mutate and not verify_csrf(session, req.csrf_header):
            return None, (403, {"error": "CSRF 令牌缺失或校验失败，请刷新页面后重试"})
        return session, None

    def _compute_quota(conn: Any, session: AuthSession, client_ip: str = "") -> dict[str, Any]:
        from datetime import datetime, timedelta, timezone

        now_utc = datetime.now(timezone.utc)
        hour_ago_iso = (now_utc - timedelta(hours=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        day_start_iso = now_utc.replace(hour=0, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z")

        session_hour_used = int(
            conn.execute(
                "SELECT COALESCE(SUM(chars), 0) AS total FROM quota_ledger WHERE user_id = ? AND created_at >= ?",
                (session.user_id, hour_ago_iso),
            ).fetchone()["total"]
        )
        is_guest = is_guest_username(session.username)
        ip_hour_used = 0
        if is_guest and client_ip:
            ip_hour_used = int(
                conn.execute(
                    """
                    SELECT COALESCE(SUM(chars), 0) AS total
                    FROM quota_ledger
                    WHERE client_ip = ? AND is_guest = 1 AND created_at >= ?
                    """,
                    (client_ip, hour_ago_iso),
                ).fetchone()["total"]
            )
        user_hour_used = max(session_hour_used, ip_hour_used) if is_guest else session_hour_used
        site_hour_used = int(
            conn.execute(
                "SELECT COALESCE(SUM(chars), 0) AS total FROM quota_ledger WHERE created_at >= ?",
                (hour_ago_iso,),
            ).fetchone()["total"]
        )
        site_day_used = int(
            conn.execute(
                "SELECT COALESCE(SUM(chars), 0) AS total FROM quota_ledger WHERE created_at >= ?",
                (day_start_iso,),
            ).fetchone()["total"]
        )
        user_hour_limit = 10000
        site_hour_limit = 300000
        site_day_limit = 5432100
        return {
            "is_guest": is_guest,
            "user_hour_used": user_hour_used,
            "user_hour_limit": user_hour_limit,
            "user_hour_remaining": max(0, user_hour_limit - user_hour_used),
            "site_hour_used": site_hour_used,
            "site_hour_limit": site_hour_limit,
            "site_hour_remaining": max(0, site_hour_limit - site_hour_used),
            "site_day_used": site_day_used,
            "site_day_limit": site_day_limit,
            "site_day_remaining": max(0, site_day_limit - site_day_used),
        }

    def _handle_healthz(start_response: Callable[..., Any]) -> list[bytes]:
        try:
            with db_session(cfg.db_path) as conn:
                conn.execute("SELECT 1").fetchone()
            return _json_response(start_response, 200, {"ok": True})
        except Exception:
            return _json_response(start_response, 503, {"ok": False})

    def _handle_admin_status(start_response: Callable[..., Any]) -> list[bytes]:
        try:
            with db_session(cfg.db_path) as conn:
                queued = int(
                    conn.execute(
                        "SELECT COUNT(*) AS cnt FROM jobs WHERE status IN ('queued', 'round1', 'round2', 'validating')"
                    ).fetchone()["cnt"]
                )
                revs = int(
                    conn.execute(
                        "SELECT COUNT(*) AS cnt FROM revisions WHERE status IN ('queued', 'running')"
                    ).fetchone()["cnt"]
                )
                model_cfg = get_model_config(conn)
            return _json_response(
                start_response,
                200,
                {
                    "ok": True,
                    "env": cfg.env,
                    "provider": model_cfg["provider"],
                    "active_jobs": queued,
                    "active_revisions": revs,
                    "time": utc_now_iso(),
                },
            )
        except Exception:
            return _json_response(start_response, 503, {"ok": False})

    def _handle_static(path: str, start_response: Callable[..., Any]) -> list[bytes]:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        candidate = (cfg.frontend_dir / rel).resolve()
        try:
            candidate.relative_to(cfg.frontend_dir.resolve())
        except ValueError:
            return _json_response(start_response, 403, {"error": "禁止访问路径"})
        if not candidate.is_file():
            if not path.startswith("/api/"):
                index_file = cfg.frontend_dir / "index.html"
                if index_file.is_file():
                    return _bytes_response(
                        start_response,
                        200,
                        "text/html; charset=utf-8",
                        index_file.read_bytes(),
                        cache_control="no-cache",
                    )
            return _json_response(start_response, 404, {"error": "资源不存在"})
        ctype, _ = mimetypes.guess_type(str(candidate))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        return _bytes_response(
            start_response,
            200,
            ctype,
            candidate.read_bytes(),
            cache_control="no-cache",
        )

    def _handle_login(req: RequestContext, start_response: Callable[..., Any]) -> list[bytes]:
        try:
            body = req.read_json()
        except Exception:
            return _json_response(start_response, 400, {"error": "请求格式错误，需要合法 JSON"})

        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        if not username or is_guest_username(username):
            return _json_response(start_response, 401, {"error": "账号或密码错误"})
        rate_key = f"{req.client_ip}:{username}"
        ip_rate_key = f"ip:{req.client_ip}"

        with db_session(cfg.db_path) as conn:
            allowed_u, retry_u = check_rate_limit(conn, rate_key)
            allowed_ip, retry_ip = check_rate_limit(conn, ip_rate_key)
            if not allowed_u or not allowed_ip:
                retry_after = max(retry_u, retry_ip)
                return _json_response(
                    start_response,
                    429,
                    {"error": f"连续登录失败过多，请 {retry_after} 秒后再试", "retry_after": retry_after},
                )
            user = conn.execute("SELECT id, username, password_hash FROM users WHERE username = ?", (username,)).fetchone()
            if user is None or not verify_password(password, str(user["password_hash"])):
                fails, lock_sec = record_login_failure(conn, rate_key)
                record_login_failure(conn, ip_rate_key)
                msg = "账号或密码错误"
                if lock_sec > 0:
                    msg = f"连续输错 {fails} 次，已临时锁定 {lock_sec} 秒"
                return _json_response(start_response, 401, {"error": msg})

            clear_login_failures(conn, rate_key)
            clear_login_failures(conn, ip_rate_key)
            raw_token, session = create_session(conn, int(user["id"]), cfg)

        return _json_response(
            start_response,
            200,
            {
                "authenticated": True,
                "user": {"id": session.user_id, "username": session.username},
                "csrf_token": session.csrf_token,
            },
            extra_headers=[("Set-Cookie", build_session_cookie(raw_token, cfg))],
        )

    def _handle_create_job(req: RequestContext, session: AuthSession, start_response: Callable[..., Any]) -> list[bytes]:
        idem_key = req.idempotency_key or None
        if idem_key:
            with db_session(cfg.db_path) as conn:
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ? AND user_id = ?",
                    (idem_key, session.user_id),
                ).fetchone()
                if existing is not None:
                    return _json_response(
                        start_response,
                        200,
                        {"job": _serialize_job_summary(existing), "deduplicated": True},
                    )

        source_type = "text"
        uploaded_doc = None
        raw_upload_bytes = b""

        try:
            if req.content_type.lower().startswith("multipart/form-data"):
                fields, files = req.read_multipart()
                title = str(fields.get("title") or "").strip()
                profile_id = normalize_profile_id(fields.get("profile_id"))
                rounds_raw = fields.get("rounds") or "2"
                text_input = str(fields.get("text") or "")
                if "file" in files:
                    fname, fbytes = files["file"]
                    uploaded_doc = parse_uploaded_file(fname, fbytes)
                    raw_upload_bytes = fbytes
                    source_type = uploaded_doc.file_type
                    if not title:
                        title = Path(uploaded_doc.filename).stem
                    paragraphs = uploaded_doc.paragraphs
                    plain_text = uploaded_doc.plain_text
                    doc_meta = uploaded_doc.meta
                else:
                    if not text_input.strip():
                        return _json_response(start_response, 400, {"error": "请输入正文文本或导入 .docx / .pdf / .txt 文档"})
                    paragraphs = split_plain_text_to_paragraphs(text_input)
                    plain_text = "\n".join(item.text for item in paragraphs)
                    doc_meta = {
                        "total_paragraphs": len(paragraphs),
                        "editable_paragraphs": sum(1 for item in paragraphs if item.is_editable),
                        "skipped_complex_paragraphs": 0,
                    }
            else:
                body = req.read_json()
                title = str(body.get("title") or "").strip()
                profile_id = normalize_profile_id(body.get("profile_id"))
                rounds_raw = str(body.get("rounds") or "2")
                text_input = str(body.get("text") or "")
                if not text_input.strip():
                    return _json_response(start_response, 400, {"error": "请输入需要改写的正文内容"})
                if len(text_input.encode("utf-8")) > MAX_UPLOAD_BYTES:
                    return _json_response(start_response, 400, {"error": "文本长度超过上限"})
                paragraphs = split_plain_text_to_paragraphs(text_input)
                plain_text = "\n".join(item.text for item in paragraphs)
                doc_meta = {
                    "total_paragraphs": len(paragraphs),
                    "editable_paragraphs": sum(1 for item in paragraphs if item.is_editable),
                    "skipped_complex_paragraphs": 0,
                }
        except DocumentValidationError as exc:
            return _json_response(start_response, 400, {"error": str(exc)})
        except Exception as exc:
            return _json_response(start_response, 400, {"error": f"解析请求失败：{exc}"})

        if profile_id not in PROFILE_DEFS:
            return _json_response(start_response, 400, {"error": f"未知改写模式：{profile_id}"})
        try:
            rounds_planned = 1 if int(rounds_raw) <= 1 else 2
        except ValueError:
            rounds_planned = 2

        if not title:
            first_line = next((p.text.strip() for p in paragraphs if p.text.strip()), "未命名文稿")
            title = first_line[:24] + ("…" if len(first_line) > 24 else "")

        with db_session(cfg.db_path, immediate=True) as conn:
            guest_flag = is_guest_username(session.username)
            if guest_flag:
                quota = _compute_quota(conn, session, req.client_ip)
                if quota["user_hour_used"] + len(plain_text) > quota["user_hour_limit"]:
                    return _json_response(
                        start_response,
                        429,
                        {
                            "error": f"游客本小时剩余额度不足（剩余 {quota['user_hour_remaining']} 字，本次 {len(plain_text)} 字），请稍后再试或登录管理员账号"
                        },
                    )
                if quota["site_hour_used"] + len(plain_text) > quota["site_hour_limit"]:
                    return _json_response(start_response, 429, {"error": "全站本小时处理额度已满，请稍后再试"})
                if quota["site_day_used"] + len(plain_text) > quota["site_day_limit"]:
                    return _json_response(start_response, 429, {"error": "全站今日处理额度已满，请明日再试"})
                active_guest_jobs = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM jobs
                        WHERE user_id = ? AND status IN ('queued', 'round1', 'round2', 'validating', 'pausing')
                        """,
                        (session.user_id,),
                    ).fetchone()["cnt"]
                )
                if active_guest_jobs >= MAX_GUEST_ACTIVE_JOBS:
                    return _json_response(
                        start_response,
                        429,
                        {"error": f"当前排队/处理中的任务已达上限（最多 {MAX_GUEST_ACTIVE_JOBS} 个），请等待完成后再提交"},
                    )
            model_cfg = get_model_config(conn)
            p_params = model_cfg["profile_params"].get(profile_id, DEFAULT_PROFILE_PARAMS[profile_id])
            chunks = build_chunks(
                paragraphs,
                zh_chunk_chars=int(p_params["zh_chunk_chars"]),
                en_chunk_words=int(p_params["en_chunk_words"]),
                context_chars=int(p_params["context_chars"]),
            )
            editable_chunks = sum(1 for c in chunks if c.is_editable)
            if editable_chunks == 0:
                return _json_response(start_response, 400, {"error": "文档中没有可改写的正文分块"})

            job_id = f"job_{secrets.token_hex(8)}"
            now_iso = utc_now_iso()
            doc_meta["provider"] = model_cfg["provider"]
            doc_meta["model_name"] = model_cfg["model_name"]
            if uploaded_doc is not None:
                doc_meta["filename"] = uploaded_doc.filename

            conn.execute(
                """
                INSERT INTO jobs (
                    id, user_id, idempotency_key, title, source_type, profile_id,
                    rounds_planned, status, current_stage, total_chunks, completed_chunks,
                    warning_count, error_message, input_text, output_text, params_json,
                    meta_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 'queued', ?, 0, 0, '', ?, '', ?, ?, ?, ?)
                """,
                (
                    job_id,
                    session.user_id,
                    idem_key,
                    title,
                    source_type,
                    profile_id,
                    rounds_planned,
                    editable_chunks,
                    plain_text,
                    json.dumps(p_params, ensure_ascii=False),
                    json.dumps(doc_meta, ensure_ascii=False),
                    now_iso,
                    now_iso,
                ),
            )

            if uploaded_doc is not None:
                doc_id = f"doc_{secrets.token_hex(8)}"
                stored_path_str = ""
                if uploaded_doc.file_type == "docx":
                    stored_path = cfg.uploads_dir / f"{doc_id}.docx"
                    stored_path.write_bytes(raw_upload_bytes)
                    try:
                        stored_path.chmod(0o600)
                    except OSError:
                        pass
                    stored_path_str = str(stored_path)
                conn.execute(
                    """
                    INSERT INTO documents (
                        id, job_id, filename, file_type, storage_path, size_bytes,
                        sha256, meta_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        job_id,
                        uploaded_doc.filename,
                        uploaded_doc.file_type,
                        stored_path_str,
                        uploaded_doc.size_bytes,
                        uploaded_doc.sha256,
                        json.dumps(uploaded_doc.meta, ensure_ascii=False),
                        now_iso,
                    ),
                )

            for spec in chunks:
                init_status = "pending" if spec.is_editable else "preserved"
                init_final = "" if spec.is_editable else spec.original_text
                conn.execute(
                    """
                    INSERT INTO chunks (
                        job_id, chunk_key, para_index, chunk_index, lang, is_editable,
                        original_text, prev_context, next_context, final_text, status,
                        warnings_json, error_message, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', '', ?)
                    """,
                    (
                        job_id,
                        spec.chunk_key,
                        spec.para_index,
                        spec.chunk_index,
                        spec.lang,
                        1 if spec.is_editable else 0,
                        spec.original_text,
                        spec.prev_context,
                        spec.next_context,
                        init_final,
                        init_status,
                        now_iso,
                    ),
                )

            conn.execute(
                "INSERT INTO quota_ledger (user_id, client_ip, is_guest, kind, chars, created_at) VALUES (?, ?, ?, 'job', ?, ?)",
                (session.user_id, req.client_ip, 1 if guest_flag else 0, len(plain_text), now_iso),
            )
            if guest_flag:
                conn.execute(
                    "INSERT INTO guest_ip_usage (client_ip, chars, event_type, created_at) VALUES (?, ?, 'job', ?)",
                    (req.client_ip, len(plain_text), now_iso),
                )

            created = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

        return _json_response(
            start_response,
            201,
            {"job": _serialize_job_summary(created), "deduplicated": False},
        )

    def _handle_get_job(job_id: str, session: AuthSession, start_response: Callable[..., Any]) -> list[bytes]:
        is_admin = not is_guest_username(session.username)
        with db_session(cfg.db_path) as conn:
            if is_admin:
                job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            else:
                job = conn.execute(
                    "SELECT * FROM jobs WHERE id = ? AND user_id = ?",
                    (job_id, session.user_id),
                ).fetchone()
            if job is None:
                return _json_response(start_response, 404, {"error": "任务不存在"})
            chunks_rows = conn.execute(
                "SELECT * FROM chunks WHERE job_id = ? ORDER BY para_index, chunk_index",
                (job_id,),
            ).fetchall()
            revisions_rows = conn.execute(
                "SELECT * FROM revisions WHERE job_id = ? ORDER BY created_at DESC LIMIT 30",
                (job_id,),
            ).fetchall()
            usage_row = conn.execute(
                """
                SELECT COALESCE(SUM(input_tokens), 0) AS in_tok,
                       COALESCE(SUM(output_tokens), 0) AS out_tok,
                       COALESCE(SUM(latency_ms), 0) AS total_ms,
                       COUNT(*) AS calls
                FROM usage WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()

        chunks_payload = []
        for row in chunks_rows:
            try:
                warnings = json.loads(row["warnings_json"] or "[]")
            except json.JSONDecodeError:
                warnings = []
            chunks_payload.append(
                {
                    "id": int(row["id"]),
                    "chunk_key": str(row["chunk_key"]),
                    "para_index": int(row["para_index"]),
                    "chunk_index": int(row["chunk_index"]),
                    "lang": str(row["lang"]),
                    "is_editable": bool(row["is_editable"]),
                    "original_text": str(row["original_text"]),
                    "round1_text": str(row["round1_text"]),
                    "round2_text": str(row["round2_text"]),
                    "final_text": str(row["final_text"]),
                    "manual_text": row["manual_text"],
                    "active_text": row["manual_text"] if row["manual_text"] is not None else (row["final_text"] or row["original_text"]),
                    "status": str(row["status"]),
                    "warnings": warnings,
                    "error_message": str(row["error_message"] or ""),
                    "updated_at": str(row["updated_at"]),
                }
            )

        revisions_payload = []
        for row in revisions_rows:
            try:
                warnings = json.loads(row["warnings_json"] or "[]")
            except json.JSONDecodeError:
                warnings = []
            revisions_payload.append(
                {
                    "id": str(row["id"]),
                    "chunk_id": int(row["chunk_id"]),
                    "instruction": str(row["instruction"]),
                    "status": str(row["status"]),
                    "before_text": str(row["before_text"]),
                    "after_text": str(row["after_text"]),
                    "warnings": warnings,
                    "error_message": str(row["error_message"] or ""),
                    "created_at": str(row["created_at"]),
                    "finished_at": row["finished_at"],
                }
            )

        summary = _serialize_job_summary(job)
        summary["input_text"] = str(job["input_text"])
        summary["output_text"] = str(job["output_text"])
        summary["usage"] = {
            "input_tokens": int(usage_row["in_tok"]),
            "output_tokens": int(usage_row["out_tok"]),
            "latency_ms": int(usage_row["total_ms"]),
            "calls": int(usage_row["calls"]),
        }
        return _json_response(
            start_response,
            200,
            {"job": summary, "chunks": chunks_payload, "revisions": revisions_payload},
        )

    def _handle_job_action(
        req: RequestContext,
        job_id: str,
        action: str,
        session: AuthSession,
        start_response: Callable[..., Any],
    ) -> list[bytes]:
        is_admin = not is_guest_username(session.username)
        if action == "export":
            fmt = (req.query.get("format") or ["txt"])[0].lower()
            if fmt not in ("txt", "docx"):
                return _json_response(start_response, 400, {"error": "导出格式仅支持 txt 或 docx"})
            with db_session(cfg.db_path) as conn:
                if is_admin:
                    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                else:
                    job = conn.execute(
                        "SELECT * FROM jobs WHERE id = ? AND user_id = ?",
                        (job_id, session.user_id),
                    ).fetchone()
                if job is None:
                    return _json_response(start_response, 404, {"error": "任务不存在"})
                chunk_rows = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT * FROM chunks WHERE job_id = ? ORDER BY para_index, chunk_index",
                        (job_id,),
                    ).fetchall()
                ]
                doc_row = conn.execute(
                    "SELECT storage_path, file_type FROM documents WHERE job_id = ? ORDER BY created_at DESC LIMIT 1",
                    (job_id,),
                ).fetchone()

            safe_base = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(job["title"])).strip("_")[:48] or job_id
            if fmt == "txt":
                payload = export_txt_bytes(chunk_rows)
                fname = f"{safe_base}_rewritten.txt"
                return _bytes_response(
                    start_response,
                    200,
                    "text/plain; charset=utf-8",
                    payload,
                    extra_headers=[
                        ("Content-Disposition", f"attachment; filename*=UTF-8''{quote(fname)}"),
                    ],
                )

            source_path = None
            if doc_row is not None and doc_row["file_type"] == "docx":
                candidate = Path(str(doc_row["storage_path"]))
                if candidate.is_file():
                    source_path = candidate
            try:
                payload, stats = export_docx_bytes(chunk_rows, source_docx_path=source_path)
            except Exception as exc:
                return _json_response(
                    start_response,
                    500,
                    {"error": f"DOCX 保留格式导出失败（请尝试导出 TXT 兜底）：{exc}"},
                )
            fname = f"{safe_base}_rewritten.docx"
            return _bytes_response(
                start_response,
                200,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                payload,
                extra_headers=[
                    ("Content-Disposition", f"attachment; filename*=UTF-8''{quote(fname)}"),
                    ("X-Export-Updated", str(stats["updated_paragraphs"])),
                    ("X-Export-Preserved", str(stats["preserved_paragraphs"])),
                ],
            )

        if req.method != "POST":
            return _json_response(start_response, 405, {"error": "方法不允许"})

        now_iso = utc_now_iso()
        with db_session(cfg.db_path, immediate=(action == "revise")) as conn:
            if is_admin:
                job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            else:
                job = conn.execute(
                    "SELECT * FROM jobs WHERE id = ? AND user_id = ?",
                    (job_id, session.user_id),
                ).fetchone()
            if job is None:
                return _json_response(start_response, 404, {"error": "任务不存在"})

            if action == "pause":
                if job["status"] == "queued":
                    conn.execute(
                        "UPDATE jobs SET status = 'paused', current_stage = 'paused', pause_requested = 0, updated_at = ? WHERE id = ?",
                        (now_iso, job_id),
                    )
                elif job["status"] in ("round1", "round2", "validating"):
                    conn.execute(
                        "UPDATE jobs SET status = 'pausing', pause_requested = 1, updated_at = ? WHERE id = ?",
                        (now_iso, job_id),
                    )
                else:
                    return _json_response(start_response, 400, {"error": f"当前状态 {job['status']} 不支持暂停"})
                updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                return _json_response(start_response, 200, {"job": _serialize_job_summary(updated)})

            if action == "resume":
                if job["status"] not in ("paused", "failed"):
                    return _json_response(start_response, 400, {"error": f"当前状态 {job['status']} 不支持继续执行"})
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'queued', current_stage = 'queued',
                        pause_requested = 0, cancel_requested = 0,
                        error_message = '', lease_owner = NULL, lease_expires_at = NULL,
                        finished_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, job_id),
                )
                updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                return _json_response(start_response, 200, {"job": _serialize_job_summary(updated)})

            if action == "cancel":
                if job["status"] in ("completed", "cancelled"):
                    return _json_response(start_response, 400, {"error": f"任务已处于终态 {job['status']}"})
                if job["status"] in ("queued", "paused", "failed"):
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'cancelled', current_stage = 'cancelled',
                            cancel_requested = 1, lease_owner = NULL, lease_expires_at = NULL,
                            finished_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (now_iso, now_iso, job_id),
                    )
                else:
                    conn.execute(
                        "UPDATE jobs SET cancel_requested = 1, updated_at = ? WHERE id = ?",
                        (now_iso, job_id),
                    )
                updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                return _json_response(start_response, 200, {"job": _serialize_job_summary(updated)})

            if action == "revise":
                if not is_admin:
                    return _json_response(start_response, 403, {"error": "局部定向改写仅限管理员使用"})
                try:
                    body = req.read_json()
                except Exception:
                    return _json_response(start_response, 400, {"error": "请求格式错误"})
                chunk_id = body.get("chunk_id")
                instruction = str(body.get("instruction") or "").strip()
                if not chunk_id or not instruction:
                    return _json_response(start_response, 400, {"error": "请指定 chunk_id 与局部修改说明"})
                if len(instruction) > MAX_REVISION_INSTRUCTION_CHARS:
                    return _json_response(
                        start_response,
                        400,
                        {"error": f"局部修改说明长度不能超过 {MAX_REVISION_INSTRUCTION_CHARS} 字"},
                    )
                chunk = conn.execute(
                    "SELECT * FROM chunks WHERE id = ? AND job_id = ?",
                    (int(chunk_id), job_id),
                ).fetchone()
                if chunk is None or int(chunk["is_editable"]) != 1:
                    return _json_response(start_response, 404, {"error": "目标分块不存在或为受保护段落"})
                existing_rev = conn.execute(
                    "SELECT id FROM revisions WHERE chunk_id = ? AND status IN ('queued', 'running') LIMIT 1",
                    (int(chunk_id),),
                ).fetchone()
                if existing_rev is not None:
                    return _json_response(start_response, 409, {"error": "该分块已有正在排队或执行的局部改写，请勿重复提交"})
                pending_revs = int(
                    conn.execute(
                        "SELECT COUNT(*) AS cnt FROM revisions WHERE job_id = ? AND status IN ('queued', 'running')",
                        (job_id,),
                    ).fetchone()["cnt"]
                )
                if pending_revs >= MAX_PENDING_REVISIONS_PER_JOB:
                    return _json_response(
                        start_response,
                        429,
                        {"error": f"当前任务待处理的局部改写已达上限（最多 {MAX_PENDING_REVISIONS_PER_JOB} 条）"},
                    )
                before_text = (
                    str(chunk["manual_text"])
                    if chunk["manual_text"] is not None
                    else str(chunk["final_text"] or chunk["original_text"])
                )
                if len(before_text) > MAX_CHUNK_MANUAL_CHARS:
                    return _json_response(
                        start_response,
                        400,
                        {"error": f"目标分块正文超过长度上限（{MAX_CHUNK_MANUAL_CHARS} 字），无法局部重写"},
                    )
                rev_id = f"rev_{secrets.token_hex(8)}"
                conn.execute(
                    """
                    INSERT INTO revisions (
                        id, job_id, chunk_id, instruction, round_mode, status,
                        before_text, after_text, warnings_json, error_message,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'current_round_revision', 'queued', ?, '', '[]', '', ?, ?)
                    """,
                    (rev_id, job_id, int(chunk_id), instruction, before_text, now_iso, now_iso),
                )
                conn.execute(
                    "INSERT INTO quota_ledger (user_id, client_ip, is_guest, kind, chars, created_at) VALUES (?, ?, 0, 'revise', ?, ?)",
                    (session.user_id, req.client_ip, len(before_text), now_iso),
                )
                return _json_response(
                    start_response,
                    202,
                    {
                        "revision": {
                            "id": rev_id,
                            "job_id": job_id,
                            "chunk_id": int(chunk_id),
                            "instruction": instruction,
                            "status": "queued",
                            "before_text": before_text,
                            "created_at": now_iso,
                        }
                    },
                )

        return _json_response(start_response, 404, {"error": "未知任务操作"})

    def _handle_update_chunk(
        req: RequestContext,
        job_id: str,
        chunk_id: int,
        session: AuthSession,
        start_response: Callable[..., Any],
    ) -> list[bytes]:
        try:
            body = req.read_json()
        except Exception:
            return _json_response(start_response, 400, {"error": "请求格式错误"})
        if "text" not in body:
            return _json_response(start_response, 400, {"error": "缺少 text 字段"})
        new_text = str(body.get("text") or "")
        if len(new_text) > MAX_CHUNK_MANUAL_CHARS:
            return _json_response(
                start_response,
                400,
                {"error": f"单分块正文长度不能超过 {MAX_CHUNK_MANUAL_CHARS} 字"},
            )

        with db_session(cfg.db_path) as conn:
            job = conn.execute(
                "SELECT id FROM jobs WHERE id = ? AND user_id = ?",
                (job_id, session.user_id),
            ).fetchone()
            if job is None:
                return _json_response(start_response, 404, {"error": "任务不存在"})
            chunk = conn.execute(
                "SELECT * FROM chunks WHERE id = ? AND job_id = ?",
                (chunk_id, job_id),
            ).fetchone()
            if chunk is None or int(chunk["is_editable"]) != 1:
                return _json_response(start_response, 404, {"error": "目标分块不存在或不可编辑"})
            warnings = check_fact_preservation(str(chunk["original_text"]), new_text)
            next_status = "warning" if warnings else "completed"
            now_iso = utc_now_iso()
            conn.execute(
                """
                UPDATE chunks
                SET manual_text = ?, warnings_json = ?, status = ?, error_message = '', updated_at = ?
                WHERE id = ?
                """,
                (new_text, json.dumps(warnings, ensure_ascii=False), next_status, now_iso, chunk_id),
            )
            full_text, warning_count = recompute_job_output_and_stats(conn, job_id)

        return _json_response(
            start_response,
            200,
            {
                "chunk_id": chunk_id,
                "active_text": new_text,
                "warnings": warnings,
                "status": next_status,
                "job_warning_count": warning_count,
                "output_text": full_text,
            },
        )

    def _handle_get_settings(start_response: Callable[..., Any]) -> list[bytes]:
        with db_session(cfg.db_path) as conn:
            model_cfg = get_model_config(conn)
            prompts_map = get_prompts_map(conn)
        return _json_response(
            start_response,
            200,
            {
                "model": {
                    **model_cfg,
                    "has_api_key": secrets_store.has_api_key(),
                    "masked_api_key": secrets_store.masked_api_key(),
                },
                "prompts": prompts_map,
            },
        )

    def _handle_put_settings(req: RequestContext, start_response: Callable[..., Any]) -> list[bytes]:
        try:
            body = req.read_json()
        except Exception:
            return _json_response(start_response, 400, {"error": "请求格式错误"})

        provider = str(body.get("provider") or "mock").strip()
        if provider not in ("mock", "openai_compatible"):
            return _json_response(start_response, 400, {"error": "不支持的模型 Provider"})

        base_url = str(body.get("base_url") or "").strip()
        if provider == "openai_compatible":
            ok, err = validate_base_url(base_url, resolve_dns=False)
            if not ok:
                return _json_response(start_response, 400, {"error": err})
        elif base_url:
            ok, err = validate_base_url(base_url, resolve_dns=False)
            if not ok:
                return _json_response(start_response, 400, {"error": err})

        model_name = str(body.get("model_name") or "").strip() or (
            "mock-rewriter-v1" if provider == "mock" else "gpt-4o-mini"
        )
        try:
            connect_timeout = max(5, min(60, int(body.get("connect_timeout", 15))))
            response_timeout = max(15, min(180, int(body.get("response_timeout", 150))))
            max_retries = max(0, min(5, int(body.get("max_retries", 3))))
            concurrency = max(1, min(3, int(body.get("concurrency", 1))))
        except (TypeError, ValueError):
            return _json_response(start_response, 400, {"error": "超时、重试或并发参数必须为整数"})

        if "api_key" in body:
            raw_key = str(body.get("api_key") or "").strip()
            if raw_key:
                secrets_store.set_api_key(raw_key)
        if body.get("clear_api_key") is True:
            secrets_store.set_api_key("")

        with db_session(cfg.db_path) as conn:
            current = get_model_config(conn)
            merged_params = merge_profile_params(
                body.get("profile_params") if "profile_params" in body else current["profile_params"]
            )
            conn.execute(
                """
                UPDATE model_configs
                SET provider = ?, base_url = ?, model_name = ?,
                    connect_timeout = ?, response_timeout = ?, max_retries = ?,
                    concurrency = ?, profile_params_json = ?, updated_at = ?
                WHERE id = 1
                """,
                (
                    provider,
                    base_url,
                    model_name,
                    connect_timeout,
                    response_timeout,
                    max_retries,
                    concurrency,
                    json.dumps(merged_params, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )
        return _handle_get_settings(start_response)

    def _handle_put_prompts(req: RequestContext, start_response: Callable[..., Any]) -> list[bytes]:
        try:
            body = req.read_json()
        except Exception:
            return _json_response(start_response, 400, {"error": "请求格式错误"})
        profile_id = normalize_profile_id(body.get("profile_id"))
        round_no = body.get("round_no")
        content = str(body.get("content") or "").strip()
        if profile_id not in PROFILE_DEFS or round_no not in (1, 2):
            return _json_response(start_response, 400, {"error": "请指定有效的轮次（1 或 2）"})
        if len(content) < 20:
            return _json_response(start_response, 400, {"error": "提示词内容过短，请至少保留 20 个字符"})

        now_iso = utc_now_iso()
        with db_session(cfg.db_path) as conn:
            row = conn.execute(
                "SELECT version FROM prompts WHERE profile_id = ? AND round_no = ?",
                (profile_id, int(round_no)),
            ).fetchone()
            next_ver = int(row["version"]) + 1 if row else 1
            conn.execute(
                """
                UPDATE prompts
                SET content = ?, version = ?, updated_at = ?
                WHERE profile_id = ? AND round_no = ?
                """,
                (content, next_ver, now_iso, profile_id, int(round_no)),
            )
        return _json_response(
            start_response,
            200,
            {"ok": True, "profile_id": profile_id, "round_no": int(round_no), "version": next_ver, "updated_at": now_iso},
        )

    def _handle_usage(session: AuthSession, start_response: Callable[..., Any]) -> list[bytes]:
        with db_session(cfg.db_path) as conn:
            totals = conn.execute(
                """
                SELECT COALESCE(SUM(u.input_tokens), 0) AS in_tok,
                       COALESCE(SUM(u.output_tokens), 0) AS out_tok,
                       COALESCE(SUM(u.latency_ms), 0) AS total_ms,
                       COUNT(*) AS calls
                FROM usage u
                JOIN jobs j ON j.id = u.job_id
                WHERE j.user_id = ?
                """,
                (session.user_id,),
            ).fetchone()
            job_counts = conn.execute(
                """
                SELECT status, COUNT(*) AS cnt
                FROM jobs WHERE user_id = ?
                GROUP BY status
                """,
                (session.user_id,),
            ).fetchall()
        return _json_response(
            start_response,
            200,
            {
                "input_tokens": int(totals["in_tok"]),
                "output_tokens": int(totals["out_tok"]),
                "total_tokens": int(totals["in_tok"]) + int(totals["out_tok"]),
                "total_latency_ms": int(totals["total_ms"]),
                "calls": int(totals["calls"]),
                "jobs_by_status": {str(row["status"]): int(row["cnt"]) for row in job_counts},
            },
        )

    def wsgi_app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        raw_start_response = start_response

        def _secure_start_response(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> Any:
            if cfg.cookie_secure and not any(k.lower() == "strict-transport-security" for k, _ in headers):
                headers = [*headers, ("Strict-Transport-Security", "max-age=31536000; includeSubDomains")]
            return raw_start_response(status, headers, exc_info)

        start_response = _secure_start_response
        req = RequestContext(environ, trust_cf_ip=cfg.trust_cf_ip)
        path = req.path
        method = req.method

        if path == "/healthz" and method == "GET":
            return _handle_healthz(start_response)

        if path == "/api/status" and method == "GET":
            session, err = _require_auth(req, mutate=False, admin_only=True)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            return _handle_admin_status(start_response)

        if not path.startswith("/api/"):
            if method != "GET":
                return _json_response(start_response, 405, {"error": "方法不允许"})
            return _handle_static(path, start_response)

        if path == "/api/auth/login" and method == "POST":
            return _handle_login(req, start_response)

        if path == "/api/auth/me" and method == "GET":
            from datetime import datetime, timedelta, timezone

            new_cookie_headers: list[tuple[str, str]] = []
            with db_session(cfg.db_path) as conn:
                session = get_session_from_cookie(conn, req.cookie, cfg)
                if session is None:
                    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                    sess_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) AS cnt FROM guest_ip_usage WHERE client_ip = ? AND event_type = 'session' AND created_at >= ?",
                            (req.client_ip, hour_ago),
                        ).fetchone()["cnt"]
                    )
                    if sess_cnt >= 30:
                        return _json_response(start_response, 429, {"error": "当前 IP 创建访客会话过于频繁，请稍后再试"})
                    raw_token, session = create_guest_session(conn, cfg)
                    conn.execute(
                        "INSERT INTO guest_ip_usage (client_ip, chars, event_type, created_at) VALUES (?, 0, 'session', ?)",
                        (req.client_ip, utc_now_iso()),
                    )
                    new_cookie_headers.append(("Set-Cookie", build_session_cookie(raw_token, cfg)))
            guest_flag = is_guest_username(session.username)
            return _json_response(
                start_response,
                200,
                {
                    "authenticated": not guest_flag,
                    "is_admin": not guest_flag,
                    "is_guest": guest_flag,
                    "user": {
                        "id": session.user_id,
                        "username": session.username,
                        "role": "guest" if guest_flag else "admin",
                    },
                    "csrf_token": session.csrf_token,
                },
                extra_headers=new_cookie_headers,
            )

        if path == "/api/quota" and method == "GET":
            session, err = _require_auth(req, mutate=False)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            assert session is not None
            with db_session(cfg.db_path) as conn:
                quota = _compute_quota(conn, session, req.client_ip)
            return _json_response(start_response, 200, quota)

        if path == "/api/auth/logout" and method == "POST":
            session, err = _require_auth(req, mutate=True)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            assert session is not None
            with db_session(cfg.db_path) as conn:
                delete_session(conn, session.session_id)
            return _json_response(
                start_response,
                200,
                {"ok": True},
                extra_headers=[("Set-Cookie", build_clear_cookie(cfg))],
            )

        if path == "/api/auth/password" and method == "POST":
            session, err = _require_auth(req, mutate=True, admin_only=True)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            assert session is not None
            try:
                body = req.read_json()
            except Exception:
                return _json_response(start_response, 400, {"error": "请求格式错误"})
            old_pw = str(body.get("current_password") or "")
            new_pw = str(body.get("new_password") or "")
            if len(new_pw) < 8:
                return _json_response(start_response, 400, {"error": "新密码长度至少需要 8 位"})
            with db_session(cfg.db_path) as conn:
                user = conn.execute("SELECT password_hash FROM users WHERE id = ?", (session.user_id,)).fetchone()
                if user is None or not verify_password(old_pw, str(user["password_hash"])):
                    return _json_response(start_response, 400, {"error": "当前密码不正确"})
                update_user_password(conn, session.user_id, new_pw, keep_session_id=session.session_id)
            return _json_response(start_response, 200, {"ok": True})

        if path == "/api/profiles" and method == "GET":
            session, err = _require_auth(req, mutate=False)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            with db_session(cfg.db_path) as conn:
                profiles = list_profiles_payload(conn)
            return _json_response(start_response, 200, {"profiles": profiles})

        if path == "/api/jobs":
            if method == "GET":
                session, err = _require_auth(req, mutate=False)
                if err is not None:
                    return _json_response(start_response, err[0], err[1])
                assert session is not None
                is_admin = not is_guest_username(session.username)
                status_filter = (req.query.get("status") or [""])[0].strip()
                keyword = (req.query.get("q") or [""])[0].strip()
                with db_session(cfg.db_path) as conn:
                    if is_admin:
                        sql = "SELECT * FROM jobs WHERE 1 = 1"
                        params: list[Any] = []
                    else:
                        sql = "SELECT * FROM jobs WHERE user_id = ?"
                        params = [session.user_id]
                    if status_filter and status_filter != "all":
                        sql += " AND status = ?"
                        params.append(status_filter)
                    if keyword:
                        like_kw = f"%{keyword}%"
                        sql += " AND (title LIKE ? OR input_text LIKE ? OR output_text LIKE ?)"
                        params.extend([like_kw, like_kw, like_kw])
                    sql += " ORDER BY created_at DESC LIMIT 100"
                    rows = conn.execute(sql, params).fetchall()
                return _json_response(
                    start_response,
                    200,
                    {"jobs": [_serialize_job_summary(row) for row in rows]},
                )
            if method == "POST":
                session, err = _require_auth(req, mutate=True)
                if err is not None:
                    return _json_response(start_response, err[0], err[1])
                assert session is not None
                return _handle_create_job(req, session, start_response)

        job_match = JOB_ID_RE.match(path)
        if job_match:
            job_id = job_match.group(1)
            if method == "GET":
                session, err = _require_auth(req, mutate=False)
                if err is not None:
                    return _json_response(start_response, err[0], err[1])
                assert session is not None
                return _handle_get_job(job_id, session, start_response)
            if method == "DELETE":
                session, err = _require_auth(req, mutate=True)
                if err is not None:
                    return _json_response(start_response, err[0], err[1])
                assert session is not None
                is_admin = not is_guest_username(session.username)
                with db_session(cfg.db_path) as conn:
                    if is_admin:
                        row = conn.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT id FROM jobs WHERE id = ? AND user_id = ?",
                            (job_id, session.user_id),
                        ).fetchone()
                    if row is None:
                        return _json_response(start_response, 404, {"error": "任务不存在"})
                    docs = conn.execute("SELECT storage_path FROM documents WHERE job_id = ?", (job_id,)).fetchall()
                    conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
                for doc in docs:
                    raw_path = str(doc["storage_path"] or "").strip()
                    if not raw_path:
                        continue
                    try:
                        p = Path(raw_path)
                        if p.is_file():
                            p.unlink()
                    except OSError:
                        pass
                return _json_response(start_response, 200, {"ok": True})

        action_match = JOB_ACTION_RE.match(path)
        if action_match:
            job_id, action = action_match.group(1), action_match.group(2)
            is_mutating = action != "export"
            session, err = _require_auth(req, mutate=is_mutating)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            assert session is not None
            return _handle_job_action(req, job_id, action, session, start_response)

        chunk_match = JOB_CHUNK_RE.match(path)
        if chunk_match and method == "PATCH":
            job_id = chunk_match.group(1)
            chunk_id = int(chunk_match.group(2))
            session, err = _require_auth(req, mutate=True, admin_only=True)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            assert session is not None
            return _handle_update_chunk(req, job_id, chunk_id, session, start_response)

        if path == "/api/settings":
            if method == "GET":
                session, err = _require_auth(req, mutate=False, admin_only=True)
                if err is not None:
                    return _json_response(start_response, err[0], err[1])
                return _handle_get_settings(start_response)
            if method == "PUT":
                session, err = _require_auth(req, mutate=True, admin_only=True)
                if err is not None:
                    return _json_response(start_response, err[0], err[1])
                return _handle_put_settings(req, start_response)

        if path == "/api/settings/test-model" and method == "POST":
            session, err = _require_auth(req, mutate=True, admin_only=True)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            with db_session(cfg.db_path) as conn:
                model_cfg = get_model_config(conn)
            adapter = build_model_adapter(model_cfg, secrets_store.get_api_key())
            ok, message = adapter.health_check()
            return _json_response(start_response, 200 if ok else 400, {"ok": ok, "message": message})

        if path == "/api/settings/prompts" and method == "PUT":
            session, err = _require_auth(req, mutate=True, admin_only=True)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            return _handle_put_prompts(req, start_response)

        if path == "/api/usage" and method == "GET":
            session, err = _require_auth(req, mutate=False, admin_only=True)
            if err is not None:
                return _json_response(start_response, err[0], err[1])
            assert session is not None
            return _handle_usage(session, start_response)

        return _json_response(start_response, 404, {"error": "接口不存在"})

    return wsgi_app


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="AIGC 文本改写工作台本地 WSGI 服务")
    parser.add_argument("--host", default=None, help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认 8080）")
    parser.add_argument("--data-dir", default=None, help="数据目录路径")
    parser.add_argument("--with-worker", action="store_true", help="同时在后台线程启动本地开发 Worker")
    args = parser.parse_args()

    overrides: dict[str, Any] = {}
    if args.host:
        overrides["host"] = args.host
    if args.port:
        overrides["port"] = args.port

    cfg = load_config(data_dir=args.data_dir, overrides=overrides)
    wsgi = create_app(cfg)

    worker = None
    if args.with_worker:
        worker = RewriteWorker(cfg, poll_interval=0.4)
        worker_thread = threading.Thread(target=worker.run_forever, daemon=True)
        worker_thread.start()
        print(f"[aigc-web] embedded dev worker started ({worker.worker_id})", flush=True)

    server = make_server(
        cfg.host,
        cfg.port,
        wsgi,
        server_class=ThreadingWSGIServer,
        handler_class=QuietWSGIRequestHandler,
    )
    print(f"[aigc-web] listening on http://{cfg.host}:{cfg.port} (env={cfg.env})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if worker is not None:
            worker.stop()
        server.server_close()
        print("[aigc-web] shutdown complete", flush=True)


if __name__ == "__main__":
    main()
