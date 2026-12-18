"""使用 SQLite Online Backup API 执行一致性热备（默认排除 secrets.json）。"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import shutil
import sqlite3
import tarfile
from datetime import datetime, timezone
from pathlib import Path

from backend.config import load_config


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_backup(data_dir: Path, output_dir: Path) -> Path:
    data_dir = data_dir.resolve()
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    db_path = data_dir / "aigc_web.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"数据库文件不存在：{db_path}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    archive_path = output_dir / f"aigc_backup_{stamp}.tar.gz"

    tmp_dir = output_dir / f".staging_{secrets.token_hex(6)}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        backup_db = tmp_dir / "aigc_web.db"
        src_conn = sqlite3.connect(str(db_path), timeout=15.0)
        dst_conn = sqlite3.connect(str(backup_db))
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
            src_conn.close()

        uploads_src = data_dir / "uploads"
        uploads_dst = tmp_dir / "uploads"
        uploaded_files: list[str] = []
        if uploads_src.is_dir():
            shutil.copytree(uploads_src, uploads_dst)
            uploaded_files = sorted(
                str(path.relative_to(uploads_dst)).replace("\\", "/")
                for path in uploads_dst.rglob("*")
                if path.is_file()
            )

        manifest = {
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "db_sha256": _sha256_file(backup_db),
            "includes_secrets": False,
            "uploads_count": len(uploaded_files),
            "uploads": uploaded_files,
        }
        manifest_path = tmp_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        with tarfile.open(archive_path, "w:gz") as tar:
            tar.add(backup_db, arcname="aigc_web.db")
            tar.add(manifest_path, arcname="manifest.json")
            if uploads_dst.is_dir():
                tar.add(uploads_dst, arcname="uploads")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return archive_path


def main() -> None:
    parser = argparse.ArgumentParser(description="执行 AIGC 工作台一致性备份")
    parser.add_argument("--data-dir", default=None, help="数据目录（默认读取 AIGC_DATA_DIR）")
    parser.add_argument("--output-dir", default="./backups", help="备份归档输出目录")
    args = parser.parse_args()

    cfg = load_config(data_dir=args.data_dir)
    archive = create_backup(cfg.data_dir, Path(args.output_dir))
    print(f"[backup] ok -> {archive}")


if __name__ == "__main__":
    main()
