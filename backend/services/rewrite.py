"""单块改写执行、输出契约自动重试与局部单段定向改写。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from backend.database import utc_now_iso
from backend.services.model import ModelAdapter, ModelAdapterError
from backend.services.validator import check_fact_preservation, check_output_contract

RETRY_CONTRACT_NOTE = (
    "[RETRY OUTPUT CONTRACT]\n"
    "上一次输出违反了正文输出契约。请严格只返回改写后的纯正文，不得包含“修改后：”“说明：”"
    "等对话前后缀，不得新增任何 Markdown 标题、加粗或列表标记，不得插入情绪感叹号（！）或波浪号（~），"
    "字数严控在原文 1.0–1.2 倍内，且单句不得超过 70 字。"
)


@dataclass
class RewriteOutcome:
    ok: bool
    text: str
    warnings: list[dict[str, Any]]
    error: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


def build_user_prompt(
    *,
    source_text: str,
    prev_context: str,
    next_context: str,
    retry_note: str = "",
    instruction: str = "",
) -> str:
    sections: list[str] = []
    if prev_context or next_context:
        ctx_lines = ["[NEARBY ORIGINAL CONTEXT - READ ONLY, DO NOT OUTPUT]"]
        if prev_context:
            ctx_lines.append(f"前文衔接：{prev_context}")
        if next_context:
            ctx_lines.append(f"后文衔接：{next_context}")
        sections.append("\n".join(ctx_lines))

    if instruction:
        sections.append(f"[PARTIAL REVISION INSTRUCTION]\n{instruction.strip()}")

    if retry_note:
        sections.append(retry_note)

    sections.append(f"[TARGET TEXT TO REWRITE]\n{source_text}")
    return "\n\n".join(sections)


def _compute_max_tokens(source_text: str, lang: str) -> int:
    if lang == "en":
        words = max(40, len(source_text.split()))
        return min(4096, max(512, int(words * 2.6)))
    return min(4096, max(512, int(len(source_text) * 2.8)))


def _record_attempt_and_usage(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    chunk_id: int,
    round_no: int,
    attempt_no: int,
    provider: str,
    model_name: str,
    prompt_version: int,
    status: str,
    input_tokens: int,
    output_tokens: int,
    latency_ms: int,
    error_message: str = "",
) -> None:
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO attempts (
            job_id, chunk_id, round_no, attempt_no, provider, model_name,
            prompt_version, status, input_tokens, output_tokens, latency_ms,
            error_message, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            chunk_id,
            round_no,
            attempt_no,
            provider,
            model_name,
            prompt_version,
            status,
            input_tokens,
            output_tokens,
            latency_ms,
            error_message,
            now,
        ),
    )
    if input_tokens > 0 or output_tokens > 0:
        conn.execute(
            """
            INSERT INTO usage (
                job_id, chunk_id, provider, model_name, round_no,
                input_tokens, output_tokens, latency_ms, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                chunk_id,
                provider,
                model_name,
                round_no,
                input_tokens,
                output_tokens,
                latency_ms,
                now,
            ),
        )


def execute_chunk_round(
    conn: sqlite3.Connection,
    *,
    adapter: ModelAdapter,
    job_id: str,
    chunk_id: int,
    profile_id: str,
    round_no: int,
    prompt_content: str,
    prompt_version: int,
    original_text: str,
    source_text: str,
    lang: str,
    prev_context: str,
    next_context: str,
    temperature: float,
    top_p: float,
    instruction: str = "",
) -> RewriteOutcome:
    max_tokens = _compute_max_tokens(source_text, lang)
    total_in = 0
    total_out = 0
    total_ms = 0
    retry_note = ""

    for attempt_no in (1, 2):
        user_prompt = build_user_prompt(
            source_text=source_text,
            prev_context=prev_context,
            next_context=next_context,
            retry_note=retry_note,
            instruction=instruction,
        )
        try:
            result = adapter.generate(
                system_prompt=prompt_content,
                user_prompt=user_prompt,
                temperature=temperature,
                top_p=top_p,
                max_tokens=max_tokens,
                profile_id=profile_id,
                round_no=round_no,
                original_text=source_text,
                instruction=instruction,
            )
        except ModelAdapterError as exc:
            _record_attempt_and_usage(
                conn,
                job_id=job_id,
                chunk_id=chunk_id,
                round_no=round_no,
                attempt_no=attempt_no,
                provider=adapter.provider,
                model_name=adapter.model_name,
                prompt_version=prompt_version,
                status="error",
                input_tokens=0,
                output_tokens=0,
                latency_ms=0,
                error_message=str(exc),
            )
            return RewriteOutcome(
                ok=False,
                text=source_text,
                warnings=[],
                error=str(exc),
                input_tokens=total_in,
                output_tokens=total_out,
                latency_ms=total_ms,
            )

        total_in += result.input_tokens
        total_out += result.output_tokens
        total_ms += result.latency_ms

        contract = check_output_contract(source_text, result.text)
        if contract.ok:
            warnings = check_fact_preservation(original_text, contract.cleaned_text)
            _record_attempt_and_usage(
                conn,
                job_id=job_id,
                chunk_id=chunk_id,
                round_no=round_no,
                attempt_no=attempt_no,
                provider=adapter.provider,
                model_name=adapter.model_name,
                prompt_version=prompt_version,
                status="ok",
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                latency_ms=result.latency_ms,
            )
            return RewriteOutcome(
                ok=True,
                text=contract.cleaned_text,
                warnings=warnings,
                error="",
                input_tokens=total_in,
                output_tokens=total_out,
                latency_ms=total_ms,
            )

        reason_str = "；".join(contract.reasons)
        _record_attempt_and_usage(
            conn,
            job_id=job_id,
            chunk_id=chunk_id,
            round_no=round_no,
            attempt_no=attempt_no,
            provider=adapter.provider,
            model_name=adapter.model_name,
            prompt_version=prompt_version,
            status="contract_failed",
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            latency_ms=result.latency_ms,
            error_message=reason_str,
        )
        if attempt_no == 1:
            retry_note = f"{RETRY_CONTRACT_NOTE}\n具体问题：{reason_str}"
            continue

        fallback_warning = {
            "code": "contract_fallback",
            "severity": "high",
            "message": f"输出两次未通过正文契约校验（{reason_str}），已保留上一版本文本未覆盖",
            "missing": [],
            "added": [],
        }
        return RewriteOutcome(
            ok=False,
            text=source_text,
            warnings=[fallback_warning],
            error=f"输出契约校验失败：{reason_str}",
            input_tokens=total_in,
            output_tokens=total_out,
            latency_ms=total_ms,
        )

    return RewriteOutcome(
        ok=False,
        text=source_text,
        warnings=[],
        error="未知改写状态",
        input_tokens=total_in,
        output_tokens=total_out,
        latency_ms=total_ms,
    )


def recompute_job_output_and_stats(conn: sqlite3.Connection, job_id: str) -> tuple[str, int]:
    from backend.services.chunker import restore_full_text

    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM chunks WHERE job_id = ? ORDER BY para_index, chunk_index",
            (job_id,),
        ).fetchall()
    ]
    full_text = restore_full_text(rows)
    warning_count = 0
    for row in rows:
        try:
            items = json.loads(row.get("warnings_json") or "[]")
            if isinstance(items, list):
                warning_count += len(items)
        except json.JSONDecodeError:
            continue
    conn.execute(
        "UPDATE jobs SET output_text = ?, warning_count = ?, updated_at = ? WHERE id = ?",
        (full_text, warning_count, utc_now_iso(), job_id),
    )
    return full_text, warning_count
