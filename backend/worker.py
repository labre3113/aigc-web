"""独立任务 Worker：租约抢占、心跳续租、断点续跑、崩溃恢复与局部定向改写。"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sqlite3
import threading
import time
from typing import Any, Callable

from backend.config import AppConfig, SecretsStore, load_config
from backend.database import db_session, init_db, unix_now, utc_now_iso
from backend.services.model import ModelAdapter, build_model_adapter
from backend.services.perturber import apply_micro_perturbation
from backend.services.profiles import (
    DEFAULT_PROFILE_ID,
    DEFAULT_PROFILE_PARAMS,
    get_model_config,
    get_prompts_map,
    normalize_profile_id,
)
from backend.services.rewrite import execute_chunk_round, recompute_job_output_and_stats
from backend.services.validator import check_fact_preservation, check_output_contract

AdapterFactory = Callable[[dict[str, Any], str], ModelAdapter]


class RewriteWorker:
    def __init__(
        self,
        config: AppConfig,
        *,
        worker_id: str | None = None,
        adapter_factory: AdapterFactory | None = None,
        poll_interval: float = 0.5,
    ):
        self.config = config
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}"
        self.adapter_factory = adapter_factory or build_model_adapter
        self.poll_interval = poll_interval
        self.secrets = SecretsStore(config.secrets_path)
        self._stop_event = threading.Event()
        self._prefer_job = False

    def stop(self) -> None:
        self._stop_event.set()

    def run_forever(self) -> None:
        while not self._stop_event.is_set():
            did_work = self.run_once()
            if not did_work:
                self._stop_event.wait(self.poll_interval)

    def run_once(self) -> bool:
        if self._prefer_job:
            self._prefer_job = False
            job_id = self._claim_next_job()
            if job_id is not None:
                self._process_job(job_id)
                return True
            rev_id = self._claim_next_revision()
            if rev_id is not None:
                self._process_revision(rev_id)
                return True
            return False

        rev_id = self._claim_next_revision()
        if rev_id is not None:
            self._prefer_job = True
            self._process_revision(rev_id)
            return True

        job_id = self._claim_next_job()
        if job_id is not None:
            self._process_job(job_id)
            return True

        return False

    def _claim_next_revision(self) -> str | None:
        now_ts = unix_now()
        lease_until = now_ts + self.config.lease_ttl_seconds
        now_iso = utc_now_iso()
        with db_session(self.config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT id FROM revisions
                WHERE status = 'queued'
                   OR (status = 'running' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (now_ts,),
            ).fetchone()
            if row is None:
                return None
            rev_id = str(row["id"])
            conn.execute(
                """
                UPDATE revisions
                SET status = 'running', lease_owner = ?, lease_expires_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (self.worker_id, lease_until, now_iso, rev_id),
            )
            return rev_id

    def _claim_next_job(self) -> str | None:
        now_ts = unix_now()
        lease_until = now_ts + self.config.lease_ttl_seconds
        now_iso = utc_now_iso()
        with db_session(self.config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT id, status, started_at FROM jobs
                WHERE status = 'queued'
                   OR (status IN ('round1', 'round2', 'validating', 'pausing')
                       AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (now_ts,),
            ).fetchone()
            if row is None:
                return None
            job_id = str(row["id"])
            next_status = "round1" if row["status"] == "queued" else str(row["status"])
            started_at = row["started_at"] or now_iso
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, current_stage = ?, lease_owner = ?, lease_expires_at = ?,
                    started_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_status, next_status, self.worker_id, lease_until, started_at, now_iso, job_id),
            )
            return job_id

    def _renew_job_lease(self, conn: sqlite3.Connection, job_id: str) -> None:
        conn.execute(
            "UPDATE jobs SET lease_expires_at = ?, updated_at = ? WHERE id = ?",
            (unix_now() + self.config.lease_ttl_seconds, utc_now_iso(), job_id),
        )

    def _check_control_flags(self, conn: sqlite3.Connection, job_id: str) -> str | None:
        row = conn.execute(
            "SELECT pause_requested, cancel_requested, status FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            return "missing"
        if int(row["cancel_requested"]) == 1 or row["status"] == "cancelled":
            conn.execute(
                """
                UPDATE jobs
                SET status = 'cancelled', current_stage = 'cancelled',
                    lease_owner = NULL, lease_expires_at = NULL,
                    finished_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (utc_now_iso(), utc_now_iso(), job_id),
            )
            recompute_job_output_and_stats(conn, job_id)
            return "cancelled"
        if int(row["pause_requested"]) == 1 or row["status"] == "pausing":
            conn.execute(
                """
                UPDATE jobs
                SET status = 'paused', current_stage = 'paused',
                    pause_requested = 0, lease_owner = NULL, lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (utc_now_iso(), job_id),
            )
            recompute_job_output_and_stats(conn, job_id)
            return "paused"
        return None

    def _update_progress(self, conn: sqlite3.Connection, job_id: str, rounds_planned: int) -> None:
        editable_rows = conn.execute(
            "SELECT round1_text, round2_text, status FROM chunks WHERE job_id = ? AND is_editable = 1",
            (job_id,),
        ).fetchall()
        completed = 0
        for row in editable_rows:
            if rounds_planned <= 1:
                if row["round1_text"] or row["status"] in ("round1_done", "completed"):
                    completed += 1
            else:
                if row["round2_text"] or row["status"] == "completed":
                    completed += 1
        conn.execute(
            "UPDATE jobs SET completed_chunks = ?, updated_at = ? WHERE id = ?",
            (completed, utc_now_iso(), job_id),
        )

    def _process_job(self, job_id: str) -> None:
        with db_session(self.config.db_path) as conn:
            job_row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job_row is None:
                return
            profile_id = normalize_profile_id(job_row["profile_id"])
            rounds_planned = 1 if int(job_row["rounds_planned"]) <= 1 else 2
            model_cfg = get_model_config(conn)
            prompts_map = get_prompts_map(conn)
            try:
                job_params = json.loads(job_row["params_json"] or "{}")
            except json.JSONDecodeError:
                job_params = {}

        default_p = model_cfg["profile_params"].get(
            profile_id,
            DEFAULT_PROFILE_PARAMS[DEFAULT_PROFILE_ID],
        )
        r1_temp = float(job_params.get("round1_temperature", default_p["round1_temperature"]))
        r2_temp = float(job_params.get("round2_temperature", default_p["round2_temperature"]))
        top_p = float(job_params.get("top_p", default_p["top_p"]))
        adapter = self.adapter_factory(model_cfg, self.secrets.get_api_key())

        try:
            for round_no in range(1, rounds_planned + 1):
                stage_name = f"round{round_no}"
                prompt_info = (prompts_map.get(profile_id) or {}).get(round_no) or {
                    "content": f"请执行第 {round_no} 轮改写，只输出纯正文。",
                    "version": 1,
                }
                temperature = r1_temp if round_no == 1 else r2_temp

                with db_session(self.config.db_path) as conn:
                    stopped = self._check_control_flags(conn, job_id)
                    if stopped:
                        return
                    conn.execute(
                        "UPDATE jobs SET status = ?, current_stage = ?, updated_at = ? WHERE id = ?",
                        (stage_name, stage_name, utc_now_iso(), job_id),
                    )
                    self._renew_job_lease(conn, job_id)
                    chunk_ids = [
                        int(item["id"])
                        for item in conn.execute(
                            "SELECT id FROM chunks WHERE job_id = ? AND is_editable = 1 ORDER BY para_index, chunk_index",
                            (job_id,),
                        ).fetchall()
                    ]

                for chunk_id in chunk_ids:
                    with db_session(self.config.db_path) as conn:
                        stopped = self._check_control_flags(conn, job_id)
                        if stopped:
                            return
                        self._renew_job_lease(conn, job_id)
                        chunk = conn.execute(
                            "SELECT * FROM chunks WHERE id = ?",
                            (chunk_id,),
                        ).fetchone()
                        if chunk is None:
                            continue
                        if round_no == 1 and chunk["round1_text"] and chunk["status"] in ("round1_done", "completed"):
                            continue
                        if round_no == 2 and chunk["round2_text"] and chunk["status"] == "completed":
                            continue

                        source_text = str(chunk["original_text"]) if round_no == 1 else str(chunk["round1_text"] or chunk["original_text"])
                        original_text = str(chunk["original_text"])
                        lang = str(chunk["lang"] or "zh")
                        prev_ctx = str(chunk["prev_context"] or "")
                        next_ctx = str(chunk["next_context"] or "")
                        conn.execute(
                            "UPDATE chunks SET status = ?, updated_at = ? WHERE id = ?",
                            (f"running_r{round_no}", utc_now_iso(), chunk_id),
                        )

                    with db_session(self.config.db_path) as conn:
                        outcome = execute_chunk_round(
                            conn,
                            adapter=adapter,
                            job_id=job_id,
                            chunk_id=chunk_id,
                            profile_id=profile_id,
                            round_no=round_no,
                            prompt_content=str(prompt_info["content"]),
                            prompt_version=int(prompt_info.get("version") or 1),
                            original_text=original_text,
                            source_text=source_text,
                            lang=lang,
                            prev_context=prev_ctx,
                            next_context=next_ctx,
                            temperature=temperature,
                            top_p=top_p,
                        )
                        now_iso = utc_now_iso()
                        final_candidate = outcome.text
                        if outcome.ok and round_no == rounds_planned and lang == "zh":
                            perturbed = apply_micro_perturbation(final_candidate, lang=lang)
                            if perturbed != final_candidate and check_output_contract(original_text, perturbed).ok:
                                final_candidate = perturbed
                        if round_no == 1:
                            next_chunk_status = "completed" if rounds_planned == 1 else "round1_done"
                            if not outcome.ok:
                                next_chunk_status = "warning" if outcome.warnings else "failed"
                            conn.execute(
                                """
                                UPDATE chunks
                                SET round1_text = ?, final_text = ?, status = ?,
                                    warnings_json = ?, error_message = ?, updated_at = ?
                                WHERE id = ?
                                """,
                                (
                                    final_candidate,
                                    final_candidate,
                                    next_chunk_status,
                                    json.dumps(outcome.warnings, ensure_ascii=False),
                                    outcome.error,
                                    now_iso,
                                    chunk_id,
                                ),
                            )
                        else:
                            next_chunk_status = "completed" if outcome.ok else ("warning" if outcome.warnings else "failed")
                            conn.execute(
                                """
                                UPDATE chunks
                                SET round2_text = ?, final_text = ?, status = ?,
                                    warnings_json = ?, error_message = ?, updated_at = ?
                                WHERE id = ?
                                """,
                                (
                                    final_candidate,
                                    final_candidate,
                                    next_chunk_status,
                                    json.dumps(outcome.warnings, ensure_ascii=False),
                                    outcome.error,
                                    now_iso,
                                    chunk_id,
                                ),
                            )
                        self._update_progress(conn, job_id, rounds_planned)
                        recompute_job_output_and_stats(conn, job_id)
                        self._renew_job_lease(conn, job_id)

            with db_session(self.config.db_path) as conn:
                stopped = self._check_control_flags(conn, job_id)
                if stopped:
                    return
                conn.execute(
                    "UPDATE jobs SET status = 'validating', current_stage = 'validating', updated_at = ? WHERE id = ?",
                    (utc_now_iso(), job_id),
                )
                chunks = conn.execute(
                    "SELECT id, original_text, final_text, manual_text, warnings_json, status, is_editable FROM chunks WHERE job_id = ?",
                    (job_id,),
                ).fetchall()
                failed_chunks = 0
                for item in chunks:
                    if int(item["is_editable"]) != 1:
                        continue
                    if item["status"] == "failed":
                        failed_chunks += 1
                    active_text = item["manual_text"] if item["manual_text"] is not None else (item["final_text"] or item["original_text"])
                    existing_warnings = []
                    try:
                        parsed_w = json.loads(item["warnings_json"] or "[]")
                        if isinstance(parsed_w, list):
                            existing_warnings = [w for w in parsed_w if w.get("code") == "contract_fallback"]
                    except json.JSONDecodeError:
                        existing_warnings = []
                    fact_warnings = check_fact_preservation(str(item["original_text"]), str(active_text))
                    all_warnings = existing_warnings + fact_warnings
                    final_chunk_status = "failed" if item["status"] == "failed" else ("warning" if all_warnings else "completed")
                    conn.execute(
                        "UPDATE chunks SET warnings_json = ?, status = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(all_warnings, ensure_ascii=False), final_chunk_status, utc_now_iso(), item["id"]),
                    )

                self._update_progress(conn, job_id, rounds_planned)
                recompute_job_output_and_stats(conn, job_id)
                end_iso = utc_now_iso()
                if failed_chunks > 0 and failed_chunks == sum(1 for c in chunks if int(c["is_editable"]) == 1):
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'failed', current_stage = 'failed',
                            error_message = '所有分块均改写失败，请检查模型配置或错误信息',
                            lease_owner = NULL, lease_expires_at = NULL,
                            finished_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (end_iso, end_iso, job_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'completed', current_stage = 'completed',
                            error_message = '',
                            lease_owner = NULL, lease_expires_at = NULL,
                            finished_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (end_iso, end_iso, job_id),
                    )
        except Exception as exc:
            with db_session(self.config.db_path) as conn:
                now_iso = utc_now_iso()
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed', current_stage = 'failed',
                        error_message = ?, lease_owner = NULL, lease_expires_at = NULL,
                        finished_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (f"Worker 执行异常：{exc}", now_iso, now_iso, job_id),
                )

    def _process_revision(self, rev_id: str) -> None:
        with db_session(self.config.db_path) as conn:
            rev = conn.execute("SELECT * FROM revisions WHERE id = ?", (rev_id,)).fetchone()
            if rev is None:
                return
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (rev["job_id"],)).fetchone()
            chunk = conn.execute("SELECT * FROM chunks WHERE id = ?", (rev["chunk_id"],)).fetchone()
            if job is None or chunk is None:
                conn.execute(
                    "UPDATE revisions SET status = 'failed', error_message = '关联任务或分块不存在', finished_at = ?, updated_at = ? WHERE id = ?",
                    (utc_now_iso(), utc_now_iso(), rev_id),
                )
                return
            model_cfg = get_model_config(conn)
            prompts_map = get_prompts_map(conn)
            profile_id = normalize_profile_id(job["profile_id"])
            prompt_info = (prompts_map.get(profile_id) or {}).get(2) or (prompts_map.get(profile_id) or {}).get(1) or {
                "content": "请按用户要求对该段正文进行局部定向润色，保持事实、数字、日期与引语完全不变，只输出纯正文。",
                "version": 1,
            }
            default_p = model_cfg["profile_params"].get(
                profile_id,
                DEFAULT_PROFILE_PARAMS[DEFAULT_PROFILE_ID],
            )
            temperature = float(default_p["round2_temperature"])
            top_p = float(default_p["top_p"])
            source_text = str(rev["before_text"])
            original_text = str(chunk["original_text"])
            lang = str(chunk["lang"] or "zh")
            prev_ctx = str(chunk["prev_context"] or "")
            next_ctx = str(chunk["next_context"] or "")
            instruction = str(rev["instruction"])
            job_id = str(job["id"])
            chunk_id = int(chunk["id"])

        adapter = self.adapter_factory(model_cfg, self.secrets.get_api_key())
        with db_session(self.config.db_path) as conn:
            outcome = execute_chunk_round(
                conn,
                adapter=adapter,
                job_id=job_id,
                chunk_id=chunk_id,
                profile_id=profile_id,
                round_no=3,
                prompt_content=str(prompt_info["content"]),
                prompt_version=int(prompt_info.get("version") or 1),
                original_text=original_text,
                source_text=source_text,
                lang=lang,
                prev_context=prev_ctx,
                next_context=next_ctx,
                temperature=temperature,
                top_p=top_p,
                instruction=instruction,
            )
            now_iso = utc_now_iso()
            if outcome.ok:
                chunk_status = "warning" if outcome.warnings else "completed"
                conn.execute(
                    """
                    UPDATE chunks
                    SET final_text = ?, manual_text = NULL, status = ?,
                        warnings_json = ?, error_message = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        outcome.text,
                        chunk_status,
                        json.dumps(outcome.warnings, ensure_ascii=False),
                        now_iso,
                        chunk_id,
                    ),
                )
                recompute_job_output_and_stats(conn, job_id)
                conn.execute(
                    """
                    UPDATE revisions
                    SET status = 'completed', after_text = ?, warnings_json = ?,
                        error_message = '', lease_owner = NULL, lease_expires_at = NULL,
                        finished_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        outcome.text,
                        json.dumps(outcome.warnings, ensure_ascii=False),
                        now_iso,
                        now_iso,
                        rev_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE revisions
                    SET status = 'failed', after_text = ?, warnings_json = ?,
                        error_message = ?, lease_owner = NULL, lease_expires_at = NULL,
                        finished_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        source_text,
                        json.dumps(outcome.warnings, ensure_ascii=False),
                        outcome.error,
                        now_iso,
                        now_iso,
                        rev_id,
                    ),
                )


def main() -> None:
    parser = argparse.ArgumentParser(description="AIGC 文本改写独立队列 Worker")
    parser.add_argument("--data-dir", default=None, help="数据目录路径")
    parser.add_argument("--poll-interval", type=float, default=0.5, help="空队列轮询间隔（秒）")
    args = parser.parse_args()

    config = load_config(data_dir=args.data_dir)
    init_db(config)
    worker = RewriteWorker(config, poll_interval=args.poll_interval)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        worker.stop()

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    print(f"[aigc-worker] started id={worker.worker_id} db={config.db_path}", flush=True)
    worker.run_forever()
    print("[aigc-worker] stopped cleanly", flush=True)


if __name__ == "__main__":
    main()
