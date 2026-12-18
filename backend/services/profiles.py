"""单一 PaperYY 专项降 AI 方案定义、默认工程参数与提示词加载。"""

from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path
from typing import Any

DEFAULT_PROFILE_ID = "paperyy_standard"
LEGACY_PROFILE_IDS = frozenset({"deep_reshape", "natural_polish", "academic_plain"})

PROFILE_DEFS: dict[str, dict[str, Any]] = {
    DEFAULT_PROFILE_ID: {
        "id": DEFAULT_PROFILE_ID,
        "label": "PaperYY 专项降AI",
        "tagline": "正式书面过程化展开 + 把字句/趋向补语/虚词重塑，两轮专项降 AI 率",
        "default_rounds": 2,
        "recommended_for": "中文学术论文、课程报告、调研报告与正式文稿",
    },
}

DEFAULT_PROFILE_PARAMS: dict[str, dict[str, Any]] = {
    DEFAULT_PROFILE_ID: {
        "round1_temperature": 0.65,
        "round2_temperature": 0.45,
        "top_p": 0.90,
        "zh_chunk_chars": 700,
        "en_chunk_words": 500,
        "context_chars": 60,
        "default_rounds": 2,
    },
}


def normalize_profile_id(profile_id: str | None) -> str:
    cleaned = str(profile_id or "").strip()
    if not cleaned or cleaned in PROFILE_DEFS or cleaned in LEGACY_PROFILE_IDS:
        return DEFAULT_PROFILE_ID
    return cleaned


def load_disk_prompt(prompts_dir: Path, profile_id: str, round_no: int) -> str:
    pid = normalize_profile_id(profile_id)
    prompt_path = prompts_dir / pid / f"round{round_no}.md"
    if prompt_path.is_file():
        return prompt_path.read_text(encoding="utf-8").strip()
    return (
        f"请对给定段落执行第 {round_no} 轮改写，保持原有事实、数字、日期、引语与段落结构不变，"
        "不要输出任何额外说明或 Markdown 标记。"
    )


def merge_profile_params(raw_json: str | dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    merged = copy.deepcopy(DEFAULT_PROFILE_PARAMS)
    if not raw_json:
        return merged
    if isinstance(raw_json, str):
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            return merged
    else:
        parsed = raw_json
    if not isinstance(parsed, dict):
        return merged
    for profile_id, defaults in merged.items():
        incoming = parsed.get(profile_id)
        if not isinstance(incoming, dict):
            continue
        for key, default_val in defaults.items():
            if key not in incoming:
                continue
            val = incoming[key]
            try:
                if isinstance(default_val, float):
                    fval = float(val)
                    if key.endswith("temperature"):
                        defaults[key] = round(min(1.2, max(0.0, fval)), 2)
                    elif key == "top_p":
                        defaults[key] = round(min(1.0, max(0.1, fval)), 2)
                elif isinstance(default_val, int):
                    ival = int(val)
                    if key == "zh_chunk_chars":
                        defaults[key] = min(2000, max(200, ival))
                    elif key == "en_chunk_words":
                        defaults[key] = min(1500, max(150, ival))
                    elif key == "context_chars":
                        defaults[key] = min(200, max(0, ival))
                    elif key == "default_rounds":
                        defaults[key] = 1 if ival <= 1 else 2
            except (TypeError, ValueError):
                continue
    return merged


def get_model_config(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM model_configs WHERE id = 1").fetchone()
    if row is None:
        return {
            "provider": "mock",
            "base_url": "",
            "model_name": "mock-rewriter-v1",
            "connect_timeout": 15,
            "response_timeout": 150,
            "max_retries": 3,
            "concurrency": 1,
            "profile_params": copy.deepcopy(DEFAULT_PROFILE_PARAMS),
        }
    return {
        "provider": str(row["provider"]),
        "base_url": str(row["base_url"]),
        "model_name": str(row["model_name"]),
        "connect_timeout": int(row["connect_timeout"]),
        "response_timeout": int(row["response_timeout"]),
        "max_retries": int(row["max_retries"]),
        "concurrency": int(row["concurrency"]),
        "profile_params": merge_profile_params(row["profile_params_json"]),
        "updated_at": str(row["updated_at"]),
    }


def get_prompts_map(conn: sqlite3.Connection) -> dict[str, dict[int, dict[str, Any]]]:
    rows = conn.execute(
        "SELECT profile_id, round_no, name, content, version, updated_at FROM prompts WHERE profile_id = ? ORDER BY round_no",
        (DEFAULT_PROFILE_ID,),
    ).fetchall()
    result: dict[str, dict[int, dict[str, Any]]] = {}
    for row in rows:
        pid = str(row["profile_id"])
        rno = int(row["round_no"])
        result.setdefault(pid, {})[rno] = {
            "profile_id": pid,
            "round_no": rno,
            "name": str(row["name"]),
            "content": str(row["content"]),
            "version": int(row["version"]),
            "updated_at": str(row["updated_at"]),
        }
    return result


def list_profiles_payload(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for _profile_id, meta in PROFILE_DEFS.items():
        payload.append(
            {
                "id": meta["id"],
                "label": meta["label"],
                "tagline": meta["tagline"],
                "default_rounds": meta["default_rounds"],
                "recommended_for": meta["recommended_for"],
            }
        )
    return payload
