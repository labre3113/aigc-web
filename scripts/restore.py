"""校验并恢复由 scripts/backup.py 生成的备份归档。"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import shutil
import sqlite3
import tarfile
from pathlib import Path

from backend.config import load_config


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    dest_resolved = dest.resolve()
    for member in tar.getmembers():
        if member.issym() or member.islnk():
            raise ValueError(f"备份包含非法符号链接：{member.name}")
        target = (dest / member.name).resolve()
        try:
            target.relative_to(dest_resolved)
        except ValueError as exc:
            raise ValueError(f"备份包含越权路径：{member.name}") from exc
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
        elif member.isfile():
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            if src is not None:
                with src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)


def restore_backup(archive_path: Path, data_dir: Path) -> dict[str, object]:
    archive_path = archive_path.resolve()
    data_dir = data_dir.resolve()
    if not archive_path.is_file():
        raise FileNotFoundError(f"备份文件不存在：{archive_path}")

    data_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = data_dir.parent / f".restore_{secrets.token_hex(6)}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            _safe_extract(tar, tmp_dir)

        manifest_path = tmp_dir / "manifest.json"
        db_src = tmp_dir / "aigc_web.db"
        if not manifest_path.is_file() or not db_src.is_file():
            raise ValueError("备份归档缺少 manifest.json 或 aigc_web.db")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        actual_sha = _sha256_file(db_src)
        if manifest.get("db_sha256") != actual_sha:
            raise ValueError("数据库 SHA-256 校验失败，备份文件可能已损坏")

        check_conn = sqlite3.connect(str(db_src))
        try:
            res = check_conn.execute("PRAGMA integrity_check").fetchone()
            if not res or str(res[0]).lower() != "ok":
                raise ValueError(f"SQLite 完整性校验未通过：{res}")
        finally:
            check_conn.close()

        data_dir.mkdir(parents=True, exist_ok=True)
        target_db = data_dir / "aigc_web.db"
        for sidecar in (data_dir / "aigc_web.db-wal", data_dir / "aigc_web.db-shm"):
            if sidecar.exists():
                sidecar.unlink()
        shutil.copy2(db_src, target_db)

        uploads_src = tmp_dir / "uploads"
        uploads_dst = data_dir / "uploads"
        if uploads_src.is_dir():
            if uploads_dst.exists():
                shutil.rmtree(uploads_dst)
            shutil.copytree(uploads_src, uploads_dst)
        else:
            uploads_dst.mkdir(parents=True, exist_ok=True)

        return manifest
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="校验并恢复 AIGC 工作台备份")
    parser.add_argument("archive", help="备份 .tar.gz 文件路径")
    parser.add_argument("--data-dir", default=None, help="恢复目标数据目录")
    args = parser.parse_args()

    cfg = load_config(data_dir=args.data_dir)
    manifest = restore_backup(Path(args.archive), cfg.data_dir)
    print(f"[restore] ok -> {cfg.data_dir} (backup created_at={manifest.get('created_at')})")


if __name__ == "__main__":
    main()
