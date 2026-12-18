"""应用配置与受限密钥存储。"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _load_dotenv(env_path: Path) -> None:
    """读取 .env 文件中的键值对，不覆盖已存在的进程环境变量。"""
    if not env_path.is_file():
        return
    try:
        raw = env_path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in raw.splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class AppConfig:
    base_dir: Path
    data_dir: Path
    db_path: Path
    secrets_path: Path
    uploads_dir: Path
    exports_dir: Path
    prompts_dir: Path
    frontend_dir: Path
    env: str
    host: str
    port: int
    init_username: str
    init_password: str
    cookie_secure: bool
    default_provider: str
    trust_cf_ip: bool = False
    session_ttl_seconds: int = 12 * 3600
    lease_ttl_seconds: int = 60

    def ensure_dirs(self) -> None:
        for directory in (self.data_dir, self.uploads_dir, self.exports_dir):
            directory.mkdir(parents=True, exist_ok=True)


def load_config(
    base_dir: Path | None = None,
    data_dir: Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> AppConfig:
    resolved_base = (base_dir or Path(__file__).resolve().parent.parent).resolve()
    _load_dotenv(resolved_base / ".env")

    ov = overrides or {}
    env = str(ov.get("env") or os.environ.get("AIGC_ENV", "dev")).strip()
    host = str(ov.get("host") or os.environ.get("AIGC_HOST", "127.0.0.1")).strip()
    port = int(ov.get("port") or os.environ.get("AIGC_PORT", "8080"))

    if data_dir is not None:
        resolved_data = Path(data_dir).resolve()
    else:
        raw_data = str(ov.get("data_dir") or os.environ.get("AIGC_DATA_DIR", "./data")).strip()
        candidate = Path(raw_data)
        resolved_data = candidate.resolve() if candidate.is_absolute() else (resolved_base / candidate).resolve()

    init_username = str(
        ov.get("init_username")
        or os.environ.get("AIGC_INIT_USERNAME", "admin")
    ).strip() or "admin"
    init_password = str(
        ov.get("init_password")
        or os.environ.get("AIGC_INIT_PASSWORD", "change-me-before-prod")
    )
    cookie_secure_raw = ov.get("cookie_secure")
    if cookie_secure_raw is None:
        cookie_secure = os.environ.get("AIGC_COOKIE_SECURE", "0").strip() in ("1", "true", "True")
    else:
        cookie_secure = bool(cookie_secure_raw)

    trust_cf_raw = ov.get("trust_cf_ip")
    if trust_cf_raw is None:
        trust_cf_ip = os.environ.get("AIGC_TRUST_CF_IP", "0").strip() in ("1", "true", "True")
    else:
        trust_cf_ip = bool(trust_cf_raw)

    default_provider = str(
        ov.get("default_provider") or os.environ.get("AIGC_DEFAULT_PROVIDER", "mock")
    ).strip()
    if default_provider not in ("mock", "openai_compatible"):
        default_provider = "mock"

    cfg = AppConfig(
        base_dir=resolved_base,
        data_dir=resolved_data,
        db_path=resolved_data / "aigc_web.db",
        secrets_path=resolved_data / "secrets.json",
        uploads_dir=resolved_data / "uploads",
        exports_dir=resolved_data / "exports",
        prompts_dir=resolved_base / "prompts",
        frontend_dir=resolved_base / "frontend",
        env=env,
        host=host,
        port=port,
        init_username=init_username,
        init_password=init_password,
        cookie_secure=cookie_secure,
        default_provider=default_provider,
        trust_cf_ip=trust_cf_ip,
    )
    cfg.ensure_dirs()
    return cfg


class SecretsStore:
    """独立保存外部模型 API Key，默认不纳入普通备份且永不通过 API 明文回传。"""

    def __init__(self, path: Path):
        self.path = path

    def _read_all(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_all(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        tmp_path.replace(self.path)
        try:
            os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    def get_api_key(self) -> str:
        return str(self._read_all().get("api_key") or "")

    def set_api_key(self, api_key: str) -> None:
        data = self._read_all()
        cleaned = api_key.strip()
        if cleaned:
            data["api_key"] = cleaned
        else:
            data.pop("api_key", None)
        self._write_all(data)

    def has_api_key(self) -> bool:
        return bool(self.get_api_key())

    def masked_api_key(self) -> str:
        key = self.get_api_key()
        if not key:
            return ""
        if len(key) <= 8:
            return "*" * len(key)
        return f"{key[:4]}{'*' * (len(key) - 8)}{key[-4:]}"
