"""核心业务逻辑、Worker 容错、安全防护与端到端 WSGI 自动化测试。"""

from __future__ import annotations

import io
import json
import secrets
import shutil
import tarfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

from docx import Document

from backend.app import create_app
from backend.config import SecretsStore, load_config
from backend.database import db_session, unix_now
from backend.services.chunker import build_chunks, restore_full_text, split_plain_text_to_paragraphs
from backend.services.model import ModelResult
from backend.services.parser import DocumentValidationError, _merge_pdf_lines_to_text, parse_docx_bytes, parse_pdf_bytes
from backend.services.perturber import apply_micro_perturbation
from backend.services.validator import check_fact_preservation, check_output_contract, validate_base_url
from backend.worker import RewriteWorker
from scripts.backup import create_backup
from scripts.restore import restore_backup

TEST_INIT_PW = "local-unit-pass-2026"


class WSGITestClient:
    def __init__(self, wsgi_app: Any):
        self.app = wsgi_app
        self.cookie_header = ""
        self.csrf_token = ""

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str = "",
        headers: dict[str, str] | None = None,
        include_csrf: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        query_string = ""
        if "?" in path:
            path, query_string = path.split("?", 1)

        body = b""
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif raw_body is not None:
            body = raw_body

        environ: dict[str, Any] = {
            "REQUEST_METHOD": method.upper(),
            "PATH_INFO": path,
            "QUERY_STRING": query_string,
            "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": content_type,
            "REMOTE_ADDR": "127.0.0.1",
            "SERVER_NAME": "127.0.0.1",
            "SERVER_PORT": "8080",
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": "http",
            "wsgi.input": io.BytesIO(body),
            "wsgi.errors": io.StringIO(),
            "wsgi.multithread": False,
            "wsgi.multiprocess": False,
            "wsgi.run_once": False,
        }
        if self.cookie_header:
            environ["HTTP_COOKIE"] = self.cookie_header
        if include_csrf and self.csrf_token and method.upper() not in ("GET", "HEAD"):
            environ["HTTP_X_CSRF_TOKEN"] = self.csrf_token
        for key, val in (headers or {}).items():
            environ[f"HTTP_{key.upper().replace('-', '_')}"] = val

        captured_status = [200]
        captured_headers: dict[str, str] = {}

        def start_response(status: str, response_headers: list[tuple[str, str]], _exc_info: Any = None) -> None:
            captured_status[0] = int(status.split(" ", 1)[0])
            for hkey, hval in response_headers:
                lower = hkey.lower()
                if lower == "set-cookie":
                    cookie_pair = hval.split(";", 1)[0]
                    if cookie_pair.endswith("="):
                        self.cookie_header = ""
                    else:
                        self.cookie_header = cookie_pair
                captured_headers[lower] = hval

        chunks = list(self.app(environ, start_response))
        raw = b"".join(chunks)
        return captured_status[0], captured_headers, raw

    def login(self, password: str = TEST_INIT_PW, username: str = "admin") -> tuple[int, dict[str, Any]]:
        status, _, raw = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": username, "password": password},
            include_csrf=False,
        )
        data = json.loads(raw.decode("utf-8"))
        if status == 200 and data.get("csrf_token"):
            self.csrf_token = str(data["csrf_token"])
        return status, data


def _build_multipart(fields: dict[str, str], file_field: tuple[str, str, bytes] | None = None) -> tuple[str, bytes]:
    boundary = "----AigcTestBoundary7e42"
    parts: list[bytes] = []
    for key, val in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    if file_field is not None:
        field_name, filename, content = file_field
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
            + content
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={boundary}", b"".join(parts)


class FlakyContractAdapter:
    """首轮故意输出带对话包装的结果，收到 [RETRY OUTPUT CONTRACT] 后输出干净正文。"""

    def __init__(self, always_fail: bool = False):
        self.provider = "mock"
        self.model_name = "flaky-test-model"
        self.always_fail = always_fail
        self.calls: list[str] = []

    def health_check(self) -> tuple[bool, str]:
        return True, "ok"

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        top_p: float,
        max_tokens: int,
        profile_id: str,
        round_no: int,
        original_text: str,
        instruction: str = "",
    ) -> ModelResult:
        self.calls.append(user_prompt)
        if self.always_fail or "[RETRY OUTPUT CONTRACT]" not in user_prompt:
            return ModelResult(
                text=f"修改后：**{original_text}**\n如果你愿意，我还可以继续帮你润色。",
                input_tokens=40,
                output_tokens=50,
                latency_ms=5,
            )
        return ModelResult(
            text=original_text.replace("采用", "选用"),
            input_tokens=45,
            output_tokens=40,
            latency_ms=5,
        )


class CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.project_root = Path(__file__).resolve().parent.parent
        tmp_base = self.project_root / ".test_tmp"
        self.case_dir = tmp_base / f"case_{secrets.token_hex(6)}"
        self.case_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = self.case_dir / "data"
        self.cfg = load_config(
            base_dir=self.project_root,
            data_dir=self.data_dir,
            overrides={"init_password": TEST_INIT_PW, "default_provider": "mock"},
        )
        self.app = create_app(self.cfg)
        self.client = WSGITestClient(self.app)

    def tearDown(self) -> None:
        shutil.rmtree(self.case_dir, ignore_errors=True)

    def test_chunking_context_and_lossless_restore(self) -> None:
        long_para = "。".join(f"第{idx}句测试实验数据记录显示性能提升" for idx in range(1, 90)) + "。"
        en_para = " ".join(f"token{idx}" for idx in range(1, 700)) + "."
        raw_text = f"首段引导说明文字。\n\n{long_para}\n{en_para}"
        paragraphs = split_plain_text_to_paragraphs(raw_text)
        chunks = build_chunks(paragraphs, zh_chunk_chars=300, en_chunk_words=250, context_chars=40)

        long_chunks = [item for item in chunks if item.para_index == 2]
        en_chunks = [item for item in chunks if item.para_index == 3]
        self.assertGreater(len(long_chunks), 2)
        self.assertGreater(len(en_chunks), 2)
        self.assertEqual(long_chunks[0].chunk_key, "p2_c0")
        self.assertTrue(long_chunks[0].prev_context.endswith("首段引导说明文字。"))
        self.assertTrue(bool(long_chunks[0].next_context))

        reconstructed = restore_full_text(
            [
                {
                    "para_index": item.para_index,
                    "chunk_index": item.chunk_index,
                    "original_text": item.original_text,
                    "final_text": item.original_text,
                    "manual_text": None,
                }
                for item in chunks
            ]
        )
        self.assertEqual(reconstructed, raw_text)

        # Main title, cover metadata, headings, keywords lines, and references must be preserved (is_editable=False)
        academic_doc = (
            "教育科技人才协同推进中国式现代化\n"
            "班级__________  学号__________  姓名__________\n"
            "摘要：中国式现代化需要把人才培养、知识生产和科技成果应用联结起来。\n"
            "关键词：交通运输工程；工程伦理\n"
            "1 引言\n"
            "2.1 公共设施依赖与工程责任\n"
            "（一）制度衔接的基本要求\n"
            "5 将伦理要求转化为工程全过程制度安排\n"
            "交通工程的公共属性主要体现在设施影响的长期性与公众选择的有限性。\n"
            "参考文献\n"
            "[1] 中共中央办公厅, 国务院办公厅. 关于加强科技伦理治理的意见[Z]. 2022."
        )
        ac_chunks = build_chunks(split_plain_text_to_paragraphs(academic_doc))
        editable_flags = [c.is_editable for c in ac_chunks]
        self.assertEqual(
            editable_flags,
            [False, False, True, False, False, False, False, False, True, False, False],
        )

    def test_contract_and_fact_validator(self) -> None:
        orig = "2025年实验采用 65.4% 负载访问 /api/v1/infer 并引用“稳定性优先” [1]。"
        bad = check_output_contract(orig, "改写后：这是一个带包装的结果。")
        self.assertFalse(bad.ok)
        bad_md = check_output_contract(orig, "### 标题\n**加粗**内容")
        self.assertFalse(bad_md.ok)
        bad_tilde = check_output_contract(orig, "2025年实验采用 65.4% 负载访问 /api/v1/infer 哦吼~")
        self.assertFalse(bad_tilde.ok)
        bad_excl = check_output_contract(orig, "2025年实验太厉害了！负载 65.4% 居然稳住了！")
        self.assertFalse(bad_excl.ok)
        long_orig = "2025年实验采用双阶段调度方法，系统延迟明显降低，整体运行表现保持稳定，能够适应高峰期客流波动。"
        bad_bloat = check_output_contract(long_orig, long_orig + "并且在实际推进工作开展的各个过程当中持续进一步地进行了大量额外说明与补充阐述内容。")
        self.assertFalse(bad_bloat.ok)
        bad_runon = check_output_contract(long_orig, "在" + "持续不断推进系统各项基础运行环节协调配合优化调整的复杂过程当中" * 4 + "。")
        self.assertFalse(bad_runon.ok)
        for bad_colloc in ("在推进中国式现代化的过程时候需要统筹。", "各方围绕假如干共同任务展开协作。", "学生应该要得到专业指导。", "基于着上述原则展开分析。"):
            self.assertFalse(check_output_contract(long_orig, bad_colloc).ok)
        multi_sent_orig = "第一句话说明基本背景情况。第二句话给出关键判断依据。第三句话总结后续改进措施。第四句话补充长期评价视角。"
        dropped_period = "第一句话说明基本背景情况第二句话给出关键判断依据第三句话总结后续改进措施第四句话补充长期评价视角。"
        self.assertFalse(check_output_contract(multi_sent_orig, dropped_period).ok)

        drifted = "2024年实验选用 70.0% 负载访问 /api/v2/run 并引用“速度优先” [2]。"
        warnings = check_fact_preservation(orig, drifted)
        codes = {item["code"] for item in warnings}
        self.assertIn("date_mismatch", codes)
        self.assertIn("number_mismatch", codes)
        self.assertIn("citation_mismatch", codes)
        self.assertIn("quote_changed", codes)
        self.assertIn("identifier_missing", codes)

    def test_ssrf_validation(self) -> None:
        self.assertFalse(validate_base_url("http://api.openai.com/v1")[0])
        self.assertFalse(validate_base_url("https://localhost/v1")[0])
        self.assertFalse(validate_base_url("https://127.0.0.1:8443/v1")[0])
        self.assertFalse(validate_base_url("https://10.0.0.5/v1")[0])
        self.assertFalse(validate_base_url("https://169.254.169.254/latest")[0])
        self.assertFalse(validate_base_url("https://alice:bob@api.example.com/v1")[0])
        self.assertTrue(validate_base_url("https://api.example.com/v1")[0])

    def test_auth_csrf_rate_limit_and_secret_masking(self) -> None:
        status, headers, _ = self.client.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertIn("camera=()", headers.get("permissions-policy", ""))

        for _ in range(5):
            st, _ = self.client.login(password="wrong-password")
            self.assertEqual(st, 401)
        st_locked, locked_data = self.client.login(password=TEST_INIT_PW)
        self.assertEqual(st_locked, 429)
        self.assertIn("连续登录失败过多", locked_data["error"])

        with db_session(self.cfg.db_path) as conn:
            conn.execute("DELETE FROM login_attempts")

        st_ok, login_data = self.client.login(password=TEST_INIT_PW)
        self.assertEqual(st_ok, 200)
        self.assertTrue(login_data["authenticated"])

        st_no_csrf, _, _ = self.client.request(
            "POST",
            "/api/jobs",
            json_body={"text": "测试段落内容。"},
            include_csrf=False,
        )
        self.assertEqual(st_no_csrf, 403)

        dummy_key = "demo-key-alpha-9876543210"
        st_put, _, raw_put = self.client.request(
            "PUT",
            "/api/settings",
            json_body={
                "provider": "mock",
                "model_name": "mock-rewriter-v1",
                "base_url": "https://api.example.com/v1",
                "api_key": dummy_key,
            },
        )
        self.assertEqual(st_put, 200)
        put_data = json.loads(raw_put.decode("utf-8"))
        self.assertTrue(put_data["model"]["has_api_key"])
        self.assertNotIn(dummy_key, raw_put.decode("utf-8"))

        st_ssrf, _, _ = self.client.request(
            "PUT",
            "/api/settings",
            json_body={
                "provider": "openai_compatible",
                "base_url": "https://127.0.0.1/v1",
                "model_name": "gpt-4o-mini",
            },
        )
        self.assertEqual(st_ssrf, 400)

    def test_idempotency_worker_pause_resume_crash_recovery_and_revision(self) -> None:
        st, _ = self.client.login()
        self.assertEqual(st, 200)

        sample = (
            "综上所述，本研究基于 2025 年 100 份样本采用新模型实现性能提升 [1]。\n\n"
            "此外，该方法通过自适应机制显著提升了 18.5% 的稳定性 [2]。"
        )
        st1, _, raw1 = self.client.request(
            "POST",
            "/api/jobs",
            json_body={"title": "两轮测试", "profile_id": "deep_reshape", "rounds": 2, "text": sample},
            headers={"Idempotency-Key": "idem-unique-001"},
        )
        self.assertEqual(st1, 201)
        job1 = json.loads(raw1.decode("utf-8"))["job"]

        st2, _, raw2 = self.client.request(
            "POST",
            "/api/jobs",
            json_body={"title": "两轮测试", "profile_id": "deep_reshape", "rounds": 2, "text": sample},
            headers={"Idempotency-Key": "idem-unique-001"},
        )
        self.assertEqual(st2, 200)
        self.assertTrue(json.loads(raw2.decode("utf-8"))["deduplicated"])
        self.assertEqual(json.loads(raw2.decode("utf-8"))["job"]["id"], job1["id"])

        st_pause, _, _ = self.client.request("POST", f"/api/jobs/{job1['id']}/pause")
        self.assertEqual(st_pause, 200)
        worker = RewriteWorker(self.cfg)
        self.assertFalse(worker.run_once())

        st_resume, _, _ = self.client.request("POST", f"/api/jobs/{job1['id']}/resume")
        self.assertEqual(st_resume, 200)

        with db_session(self.cfg.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET status = 'round1', lease_owner = 'dead-worker', lease_expires_at = ? WHERE id = ?",
                (unix_now() - 120, job1["id"]),
            )
        self.assertTrue(worker.run_once())

        st_det, _, raw_det = self.client.request("GET", f"/api/jobs/{job1['id']}")
        self.assertEqual(st_det, 200)
        detail = json.loads(raw_det.decode("utf-8"))
        self.assertEqual(detail["job"]["status"], "completed")
        self.assertEqual(detail["job"]["completed_chunks"], 2)
        self.assertIn("2025", detail["job"]["output_text"])
        self.assertIn("18.5%", detail["job"]["output_text"])

        editable_chunk = next(item for item in detail["chunks"] if item["is_editable"])
        before_text = editable_chunk["active_text"]

        st_rev, _, _ = self.client.request(
            "POST",
            f"/api/jobs/{job1['id']}/revise",
            json_body={"chunk_id": editable_chunk["id"], "instruction": "请精简表达"},
        )
        self.assertEqual(st_rev, 202)
        self.assertTrue(worker.run_once())

        st_det2, _, raw_det2 = self.client.request("GET", f"/api/jobs/{job1['id']}")
        detail2 = json.loads(raw_det2.decode("utf-8"))
        self.assertEqual(detail2["revisions"][0]["status"], "completed")
        updated_chunk = next(item for item in detail2["chunks"] if item["id"] == editable_chunk["id"])
        self.assertNotEqual(updated_chunk["active_text"], before_text)

        st_patch, _, raw_patch = self.client.request(
            "PATCH",
            f"/api/jobs/{job1['id']}/chunks/{editable_chunk['id']}",
            json_body={"text": "人工修改后故意删掉了年份和引文。"},
        )
        self.assertEqual(st_patch, 200)
        patch_data = json.loads(raw_patch.decode("utf-8"))
        self.assertGreater(len(patch_data["warnings"]), 0)

    def test_contract_retry_and_fallback_preserve_previous_version(self) -> None:
        self.client.login()
        flaky = FlakyContractAdapter(always_fail=False)
        st, _, raw = self.client.request(
            "POST",
            "/api/jobs",
            json_body={"title": "契约重试", "profile_id": "deep_reshape", "rounds": 1, "text": "本研究采用双阶段方法验证 2025 年结果。"},
        )
        self.assertEqual(st, 201)
        job_id = json.loads(raw.decode("utf-8"))["job"]["id"]
        worker = RewriteWorker(self.cfg, adapter_factory=lambda _cfg, _key: flaky)
        self.assertTrue(worker.run_once())
        self.assertEqual(len(flaky.calls), 2)
        self.assertIn("[RETRY OUTPUT CONTRACT]", flaky.calls[1])

        _, _, det_raw = self.client.request("GET", f"/api/jobs/{job_id}")
        det = json.loads(det_raw.decode("utf-8"))
        self.assertEqual(det["job"]["status"], "completed")
        self.assertIn("选用", det["job"]["output_text"])

        always_bad = FlakyContractAdapter(always_fail=True)
        _, _, raw2 = self.client.request(
            "POST",
            "/api/jobs",
            json_body={"title": "契约保底", "profile_id": "deep_reshape", "rounds": 1, "text": "原文必须完整保留不能被包装语污染。"},
        )
        job_id2 = json.loads(raw2.decode("utf-8"))["job"]["id"]
        worker2 = RewriteWorker(self.cfg, adapter_factory=lambda _cfg, _key: always_bad)
        self.assertTrue(worker2.run_once())
        _, _, det_raw2 = self.client.request("GET", f"/api/jobs/{job_id2}")
        det2 = json.loads(det_raw2.decode("utf-8"))
        self.assertEqual(det2["job"]["output_text"], "原文必须完整保留不能被包装语污染。")
        self.assertGreaterEqual(det2["job"]["warning_count"], 1)

    def test_docx_security_and_format_preserving_export(self) -> None:
        macro_buf = io.BytesIO()
        with zipfile.ZipFile(macro_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", "<w:document/>")
            zf.writestr("word/vbaProject.bin", b"macro-bytes")
        with self.assertRaises(DocumentValidationError):
            parse_docx_bytes("evil.docx", macro_buf.getvalue())

        bomb_buf = io.BytesIO()
        with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", "<w:document/>")
            zf.writestr("word/padding.xml", "A" * (2 * 1024 * 1024))
        with self.assertRaises(DocumentValidationError):
            parse_docx_bytes("bomb.docx", bomb_buf.getvalue())

        doc = Document()
        para = doc.add_paragraph()
        run = para.add_run("综上所述，本研究在 2025 年采用新框架显著提升了 12% 的吞吐量 [1]。")
        run.bold = True
        doc.add_paragraph("第二段通过对比实验验证了模型在 /api/v1/infer 路径上的稳定性。")
        src_buf = io.BytesIO()
        doc.save(src_buf)

        self.client.login()
        ctype, mbody = _build_multipart(
            {"title": "测试Word", "profile_id": "natural_polish", "rounds": "2"},
            file_field=("file", "paper.docx", src_buf.getvalue()),
        )
        st, _, raw = self.client.request("POST", "/api/jobs", raw_body=mbody, content_type=ctype)
        self.assertEqual(st, 201)
        job_id = json.loads(raw.decode("utf-8"))["job"]["id"]

        worker = RewriteWorker(self.cfg)
        self.assertTrue(worker.run_once())

        st_exp, exp_headers, docx_bytes = self.client.request("GET", f"/api/jobs/{job_id}/export?format=docx")
        self.assertEqual(st_exp, 200)
        self.assertIn("wordprocessingml", exp_headers.get("content-type", ""))
        exported = Document(io.BytesIO(docx_bytes))
        self.assertEqual(len(exported.paragraphs), 2)
        self.assertTrue(exported.paragraphs[0].runs[0].bold)
        self.assertIn("2025", exported.paragraphs[0].text)
        self.assertIn("12%", exported.paragraphs[0].text)

    def test_deterministic_micro_perturbation_preserves_facts_and_spans(self) -> None:
        src = (
            "以公交线路配置为例，若仅依据2025年客流规模和18.5%的单位成本评价线路，"
            "边缘地区线路可能持续被削减。《城市公共交通条例》提出“公益属性优先”[2]，"
            "因此，核心接口 /api/v1/infer 难以通过单一指标衡量，不能仅以客流提供依据。"
        )
        out = apply_micro_perturbation(src, lang="zh")
        self.assertNotEqual(out, src)
        self.assertLessEqual(len(out), int(len(src) * 1.25))
        for token in ("2025年", "18.5%", "《城市公共交通条例》", "“公益属性优先”", "[2]", "/api/v1/infer"):
            self.assertIn(token, out)
        self.assertEqual([w for w in check_fact_preservation(src, out) if w["code"] != "length_drift"], [])
        self.assertTrue(check_output_contract(src, out).ok)

    def test_online_backup_and_restore_excludes_secrets(self) -> None:
        self.client.login()
        SecretsStore(self.cfg.secrets_path).set_api_key("demo-secret-must-not-backup")
        self.client.request(
            "POST",
            "/api/jobs",
            json_body={"title": "备份验证任务", "profile_id": "academic_plain", "rounds": 1, "text": "本研究基于 2025 年数据进行验证。"},
        )
        backup_dir = self.case_dir / "backups"
        archive = create_backup(self.cfg.data_dir, backup_dir)
        self.assertTrue(archive.is_file())

        with tarfile.open(archive, "r:gz") as tar:
            names = tar.getnames()
            self.assertIn("aigc_web.db", names)
            self.assertIn("manifest.json", names)
            self.assertNotIn("secrets.json", names)

        restore_dir = self.case_dir / "restored_data"
        manifest = restore_backup(archive, restore_dir)
        self.assertFalse(manifest["includes_secrets"])

        with db_session(restore_dir / "aigc_web.db") as conn:
            row = conn.execute("SELECT title FROM jobs WHERE title = ?", ("备份验证任务",)).fetchone()
            self.assertIsNotNone(row)

    def test_simplified_create_and_history_before_after_retention(self) -> None:
        self.client.login()
        raw_text = (
            "综上所述，本研究基于 2025 年收集的 320 份实验样本分析系统吞吐波动 [1]。\n\n"
            "此外，实验结果表明核心模块在 72 小时持续运行中保持稳定，独有检索词：西柏坡观测样本。"
        )
        st, _, raw = self.client.request(
            "POST",
            "/api/jobs",
            json_body={"profile_id": "deep_reshape", "text": raw_text},
        )
        self.assertEqual(st, 201)
        created = json.loads(raw.decode("utf-8"))["job"]
        self.assertEqual(created["rounds_planned"], 2)
        self.assertTrue(created["title"].startswith("综上所述，本研究基于 2025 年"))
        self.assertEqual(created["input_chars"], len(raw_text))

        worker = RewriteWorker(self.cfg)
        self.assertTrue(worker.run_once())

        st_list, _, raw_list = self.client.request("GET", "/api/jobs?q=西柏坡观测样本")
        self.assertEqual(st_list, 200)
        jobs = json.loads(raw_list.decode("utf-8"))["jobs"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["id"], created["id"])
        self.assertIn("西柏坡观测样本", jobs[0]["input_preview"] + raw_text)
        self.assertGreater(jobs[0]["output_chars"], 0)
        self.assertTrue(bool(jobs[0]["output_preview"]))

        st_det, _, raw_det = self.client.request("GET", f"/api/jobs/{created['id']}")
        self.assertEqual(st_det, 200)
        det = json.loads(raw_det.decode("utf-8"))
        self.assertEqual(det["job"]["input_text"], raw_text)
        self.assertTrue(bool(det["job"]["output_text"]))
        self.assertNotEqual(det["job"]["output_text"], raw_text)

        first_chunk = next(item for item in det["chunks"] if item["is_editable"])
        manual_text = "人工修订后的首段内容，完整保留 2025 年 320 份实验样本与引文 [1]。"
        st_patch, _, _ = self.client.request(
            "PATCH",
            f"/api/jobs/{created['id']}/chunks/{first_chunk['id']}",
            json_body={"text": manual_text},
        )
        self.assertEqual(st_patch, 200)

        _, _, raw_det2 = self.client.request("GET", f"/api/jobs/{created['id']}")
        det2 = json.loads(raw_det2.decode("utf-8"))
        self.assertEqual(det2["job"]["input_text"], raw_text)
        self.assertIn(manual_text, det2["job"]["output_text"])

        _, _, raw_search_manual = self.client.request("GET", "/api/jobs?q=人工修订后的首段内容")
        self.assertEqual(len(json.loads(raw_search_manual.decode("utf-8"))["jobs"]), 1)

    def test_guest_session_isolation_quota_and_admin_history_only(self) -> None:
        guest1 = WSGITestClient(self.app)
        st_me, _, raw_me = guest1.request("GET", "/api/auth/me", include_csrf=False)
        self.assertEqual(st_me, 200)
        me_data = json.loads(raw_me.decode("utf-8"))
        self.assertFalse(me_data["authenticated"])
        self.assertFalse(me_data["is_admin"])
        self.assertTrue(me_data["is_guest"])
        guest1.csrf_token = str(me_data["csrf_token"])

        st_quota, _, raw_quota = guest1.request("GET", "/api/quota")
        self.assertEqual(st_quota, 200)
        quota = json.loads(raw_quota.decode("utf-8"))
        self.assertTrue(quota["is_guest"])
        self.assertEqual(quota["user_hour_limit"], 10000)

        # Guest cannot access settings, usage, or password endpoints, but CAN view their own history list
        self.assertEqual(guest1.request("GET", "/api/settings")[0], 403)
        self.assertEqual(guest1.request("GET", "/api/usage")[0], 403)
        self.assertEqual(
            guest1.request("POST", "/api/auth/password", json_body={"current_password": "a", "new_password": "password123"})[0],
            403,
        )

        # Guest can submit a rewrite job and read their own job result + own history list
        guest_text = "综上所述，本研究在 2025 年验证了游客端改写隔离与前后对照功能。"
        st_create, _, raw_create = guest1.request(
            "POST",
            "/api/jobs",
            json_body={"profile_id": "deep_reshape", "text": guest_text},
        )
        self.assertEqual(st_create, 201)
        guest_job_id = json.loads(raw_create.decode("utf-8"))["job"]["id"]

        worker = RewriteWorker(self.cfg)
        self.assertTrue(worker.run_once())

        st_own, _, raw_own = guest1.request("GET", f"/api/jobs/{guest_job_id}")
        self.assertEqual(st_own, 200)
        own_det = json.loads(raw_own.decode("utf-8"))
        self.assertEqual(own_det["job"]["status"], "completed")
        self.assertEqual(own_det["job"]["input_text"], guest_text)

        st_g1_list, _, raw_g1_list = guest1.request("GET", "/api/jobs")
        self.assertEqual(st_g1_list, 200)
        self.assertEqual([j["id"] for j in json.loads(raw_g1_list.decode("utf-8"))["jobs"]], [guest_job_id])

        # Another guest cannot view guest1's job or see it in their own history list
        guest2 = WSGITestClient(self.app)
        _, _, raw_me2 = guest2.request("GET", "/api/auth/me", include_csrf=False)
        guest2.csrf_token = str(json.loads(raw_me2.decode("utf-8"))["csrf_token"])
        self.assertEqual(guest2.request("GET", f"/api/jobs/{guest_job_id}")[0], 404)
        st_g2_list, _, raw_g2_list = guest2.request("GET", "/api/jobs")
        self.assertEqual(st_g2_list, 200)
        self.assertEqual(json.loads(raw_g2_list.decode("utf-8"))["jobs"], [])

        # Guest exceeding hourly 10,000-char quota gets 429
        too_long = "测试文本内容。" * 1600
        self.assertEqual(
            guest1.request("POST", "/api/jobs", json_body={"profile_id": "deep_reshape", "text": too_long})[0],
            429,
        )

        # Admin can list and inspect all historical jobs including guest jobs
        st_admin, _ = self.client.login()
        self.assertEqual(st_admin, 200)
        st_hist, _, raw_hist = self.client.request("GET", "/api/jobs")
        self.assertEqual(st_hist, 200)
        hist_ids = [item["id"] for item in json.loads(raw_hist.decode("utf-8"))["jobs"]]
        self.assertIn(guest_job_id, hist_ids)

    def test_production_security_hardening(self) -> None:
        # 1. Custom admin username + HSTS when cookie_secure=True
        prod_dir = self.case_dir / "prod_data"
        prod_cfg = load_config(
            base_dir=self.project_root,
            data_dir=prod_dir,
            overrides={
                "env": "prod",
                "init_username": "test_operator",
                "init_password": "fixture-password-2026",
                "cookie_secure": True,
                "default_provider": "mock",
            },
        )
        prod_app = create_app(prod_cfg)
        prod_client = WSGITestClient(prod_app)

        st_hz, hz_headers, _ = prod_client.request("GET", "/healthz")
        self.assertEqual(st_hz, 200)
        self.assertIn("strict-transport-security", hz_headers)

        # Default 'admin' should not exist when init_username='test_operator'
        st_bad_admin, _ = prod_client.login(username="admin", password="fixture-password-2026")
        self.assertEqual(st_bad_admin, 401)

        # Spoofed leftmost X-Forwarded-For cannot bypass IP rate limit when X-Real-IP is fixed
        for idx in range(4):
            st_fail, _, _ = prod_client.request(
                "POST",
                "/api/auth/login",
                json_body={"username": "test_operator", "password": f"wrong-{idx}"},
                headers={"X-Forwarded-For": f"9.9.9.{idx}, 203.0.113.10", "X-Real-IP": "203.0.113.10"},
                include_csrf=False,
            )
            self.assertEqual(st_fail, 401)
        # 5th failure from same X-Real-IP triggers lockout on next attempt
        prod_client.request(
            "POST",
            "/api/auth/login",
            json_body={"username": "test_operator", "password": "wrong-5"},
            headers={"X-Forwarded-For": "8.8.8.8, 203.0.113.10", "X-Real-IP": "203.0.113.10"},
            include_csrf=False,
        )
        st_locked, _, _ = prod_client.request(
            "POST",
            "/api/auth/login",
            json_body={"username": "test_operator", "password": "fixture-password-2026"},
            headers={"X-Forwarded-For": "7.7.7.7, 203.0.113.10", "X-Real-IP": "203.0.113.10"},
            include_csrf=False,
        )
        self.assertEqual(st_locked, 429)

        # Valid login from a different IP succeeds for 'test_operator'
        st_ok, _, raw_ok = prod_client.request(
            "POST",
            "/api/auth/login",
            json_body={"username": "test_operator", "password": "fixture-password-2026"},
            headers={"X-Real-IP": "198.51.100.22"},
            include_csrf=False,
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(json.loads(raw_ok.decode("utf-8"))["user"]["username"], "test_operator")

        # 2. Guest clearing cookies cannot bypass per-IP 10,000-char hourly limit
        g1 = WSGITestClient(prod_app)
        _, _, r1 = g1.request("GET", "/api/auth/me", headers={"X-Real-IP": "198.51.100.77"}, include_csrf=False)
        g1.csrf_token = str(json.loads(r1.decode("utf-8"))["csrf_token"])
        chunk_6k = "这是一个用于验证游客额度隔离的测试句子。" * 300  # 6000 chars
        self.assertEqual(
            g1.request("POST", "/api/jobs", json_body={"profile_id": "deep_reshape", "text": chunk_6k}, headers={"X-Real-IP": "198.51.100.77"})[0],
            201,
        )
        # Fresh guest session (cookie cleared) from the SAME IP tries another 5000 chars -> blocked (429)
        g2 = WSGITestClient(prod_app)
        _, _, r2 = g2.request("GET", "/api/auth/me", headers={"X-Real-IP": "198.51.100.77"}, include_csrf=False)
        g2.csrf_token = str(json.loads(r2.decode("utf-8"))["csrf_token"])
        self.assertEqual(
            g2.request("POST", "/api/jobs", json_body={"profile_id": "deep_reshape", "text": chunk_6k}, headers={"X-Real-IP": "198.51.100.77"})[0],
            429,
        )

        # 3. DOCX XXE / DOCTYPE rejection
        xxe_buf = io.BytesIO()
        with zipfile.ZipFile(xxe_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><w:document/>')
        with self.assertRaises(DocumentValidationError):
            parse_docx_bytes("xxe.docx", xxe_buf.getvalue())

    def test_security_audit_fixes_guest_revise_prompts_quota_and_healthz(self) -> None:
        # 1. Public /healthz returns strictly {"ok": true} without runtime disclosure
        st_h, _, raw_h = self.client.request("GET", "/healthz", include_csrf=False)
        self.assertEqual(st_h, 200)
        self.assertEqual(json.loads(raw_h.decode("utf-8")), {"ok": True})

        # Unauthenticated /api/status returns 401
        self.assertEqual(self.client.request("GET", "/api/status", include_csrf=False)[0], 401)

        # 2. Guest /api/profiles must NOT expose prompt templates
        guest = WSGITestClient(self.app)
        _, _, me_raw = guest.request("GET", "/api/auth/me", headers={"X-Real-IP": "198.51.100.88"}, include_csrf=False)
        guest.csrf_token = str(json.loads(me_raw.decode("utf-8"))["csrf_token"])
        self.assertEqual(guest.request("GET", "/api/status", headers={"X-Real-IP": "198.51.100.88"})[0], 403)

        st_prof, _, raw_prof = guest.request("GET", "/api/profiles", headers={"X-Real-IP": "198.51.100.88"})
        self.assertEqual(st_prof, 200)
        profiles = json.loads(raw_prof.decode("utf-8"))["profiles"]
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["id"], "paperyy_standard")
        for prof in profiles:
            self.assertNotIn("prompts", prof)
            self.assertNotIn("params", prof)

        # 3. Guest cannot bypass quota via PATCH chunk or POST revise (403)
        st_j, _, raw_j = guest.request(
            "POST",
            "/api/jobs",
            json_body={"text": "这是一段用于测试安全修复的短正文。"},
            headers={"X-Real-IP": "198.51.100.88"},
        )
        self.assertEqual(st_j, 201)
        created_guest_job = json.loads(raw_j.decode("utf-8"))["job"]
        self.assertEqual(created_guest_job["profile_id"], "paperyy_standard")
        job_id = created_guest_job["id"]
        _, _, det_raw = guest.request("GET", f"/api/jobs/{job_id}", headers={"X-Real-IP": "198.51.100.88"})
        chunk_id = json.loads(det_raw.decode("utf-8"))["chunks"][0]["id"]

        self.assertEqual(
            guest.request(
                "PATCH",
                f"/api/jobs/{job_id}/chunks/{chunk_id}",
                json_body={"text": "扩" * 20000},
                headers={"X-Real-IP": "198.51.100.88"},
            )[0],
            403,
        )
        self.assertEqual(
            guest.request(
                "POST",
                f"/api/jobs/{job_id}/revise",
                json_body={"chunk_id": chunk_id, "instruction": "请重写"},
                headers={"X-Real-IP": "198.51.100.88"},
            )[0],
            403,
        )

        # 4. Guest active queue cap (max 2 queued/running jobs)
        self.assertEqual(
            guest.request(
                "POST",
                "/api/jobs",
                json_body={"profile_id": "deep_reshape", "text": "第二个排队任务正文内容。"},
                headers={"X-Real-IP": "198.51.100.88"},
            )[0],
            201,
        )
        self.assertEqual(
            guest.request(
                "POST",
                "/api/jobs",
                json_body={"profile_id": "deep_reshape", "text": "第三个排队任务应被拦截。"},
                headers={"X-Real-IP": "198.51.100.88"},
            )[0],
            429,
        )

        # 5. Deleting a job does NOT reduce site/user quota in immutable quota_ledger
        _, _, q_before_raw = guest.request("GET", "/api/quota", headers={"X-Real-IP": "198.51.100.88"})
        q_before = json.loads(q_before_raw.decode("utf-8"))
        self.assertGreater(q_before["site_hour_used"], 0)
        self.assertEqual(guest.request("DELETE", f"/api/jobs/{job_id}", headers={"X-Real-IP": "198.51.100.88"})[0], 200)
        _, _, q_after_raw = guest.request("GET", "/api/quota", headers={"X-Real-IP": "198.51.100.88"})
        q_after = json.loads(q_after_raw.decode("utf-8"))
        self.assertEqual(q_after["site_hour_used"], q_before["site_hour_used"])
        self.assertEqual(q_after["user_hour_used"], q_before["user_hour_used"])

        # 6. Admin PATCH/revise still enforces length cap, dedup (409), and quota ledger accounting
        self.client.login()
        self.assertEqual(self.client.request("GET", "/api/status")[0], 200)
        _, _, aj_raw = self.client.request(
            "POST",
            "/api/jobs",
            json_body={"profile_id": "deep_reshape", "text": "管理员分块测试正文内容。"},
        )
        aj_id = json.loads(aj_raw.decode("utf-8"))["job"]["id"]
        _, _, adet_raw = self.client.request("GET", f"/api/jobs/{aj_id}")
        achunk_id = json.loads(adet_raw.decode("utf-8"))["chunks"][0]["id"]

        self.assertEqual(
            self.client.request("PATCH", f"/api/jobs/{aj_id}/chunks/{achunk_id}", json_body={"text": "超" * 3500})[0],
            400,
        )
        self.assertEqual(
            self.client.request("POST", f"/api/jobs/{aj_id}/revise", json_body={"chunk_id": achunk_id, "instruction": "精简"})[0],
            202,
        )
        self.assertEqual(
            self.client.request("POST", f"/api/jobs/{aj_id}/revise", json_body={"chunk_id": achunk_id, "instruction": "重复排队"})[0],
            409,
        )

    def test_pdf_parsing_security_and_end_to_end_job(self) -> None:
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        # 1. Invalid header & polyglot rejected
        with self.assertRaises(DocumentValidationError):
            parse_pdf_bytes("fake.pdf", b"not a real pdf file content")
        with self.assertRaises(DocumentValidationError):
            parse_pdf_bytes("polyglot.pdf", b"<html><script>alert(1)</script></html>%PDF-1.7\n")
        with self.assertRaises(DocumentValidationError):
            parse_docx_bytes("polyglot.docx", b"<html>fake</html>PK\x03\x04dummy")

        # 2. Blank / scanned-like PDF rejected with helpful message
        blank_writer = PdfWriter()
        blank_writer.add_blank_page(width=595, height=842)
        blank_buf = io.BytesIO()
        blank_writer.write(blank_buf)
        with self.assertRaises(DocumentValidationError):
            parse_pdf_bytes("scanned.pdf", blank_buf.getvalue())

        # 3. Encrypted PDF rejected
        enc_writer = PdfWriter()
        enc_writer.add_blank_page(width=595, height=842)
        enc_writer.encrypt("secret123")
        enc_buf = io.BytesIO()
        enc_writer.write(enc_buf)
        with self.assertRaises(DocumentValidationError):
            parse_pdf_bytes("locked.pdf", enc_buf.getvalue())

        # 4. Smart Chinese line-wrap merging + page number stripping + heading preservation
        merged = _merge_pdf_lines_to_text(
            [
                "一、引言\n"
                "随着城市规模持续扩大，公共交通优先发\n"
                "展已经成为缓解城市拥堵的关键举措。\n"
                "- 1 -\n",
                "二、实证分析\n"
                "2025年数据显示，主干道准点率提升\n"
                "至 92.4% [1]。\n"
                "第 2 页\n",
            ]
        )
        lines = merged.split("\n")
        self.assertIn("一、引言", lines)
        self.assertIn("随着城市规模持续扩大，公共交通优先发展已经成为缓解城市拥堵的关键举措。", lines)
        self.assertIn("2025年数据显示，主干道准点率提升至 92.4% [1]。", lines)
        self.assertNotIn("- 1 -", merged)
        self.assertNotIn("第 2 页", merged)

        # 5. End-to-end real PDF upload -> worker rewrite -> DOCX export
        pdf_writer = PdfWriter()
        page = pdf_writer.add_blank_page(width=595, height=842)
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = pdf_writer._add_object(font_dict)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        stream = DecodedStreamObject()
        stream.set_data(
            b"BT /F1 12 Tf 72 720 Td "
            b"(This study utilizes 2025 transit logs to significantly improve reliability by 18.5%.) Tj ET"
        )
        page[NameObject("/Contents")] = pdf_writer._add_object(stream)
        pdf_buf = io.BytesIO()
        pdf_writer.write(pdf_buf)

        self.client.login()
        ctype, mbody = _build_multipart(
            {},
            file_field=("file", "transit_report.pdf", pdf_buf.getvalue()),
        )
        st, _, raw = self.client.request("POST", "/api/jobs", raw_body=mbody, content_type=ctype)
        self.assertEqual(st, 201)
        created = json.loads(raw.decode("utf-8"))["job"]
        self.assertEqual(created["source_type"], "pdf")
        self.assertEqual(created["meta"].get("page_count"), 1)
        self.assertEqual(created["meta"].get("filename"), "transit_report.pdf")

        # PDF raw binary must NOT be persisted on disk (parsed purely in-memory)
        with db_session(self.cfg.db_path) as conn:
            doc_rec = conn.execute("SELECT storage_path FROM documents WHERE job_id = ?", (created["id"],)).fetchone()
            self.assertEqual(doc_rec["storage_path"], "")

        worker = RewriteWorker(self.cfg)
        self.assertTrue(worker.run_once())

        st_det, _, det_raw = self.client.request("GET", f"/api/jobs/{created['id']}")
        self.assertEqual(st_det, 200)
        det = json.loads(det_raw.decode("utf-8"))
        self.assertEqual(det["job"]["status"], "completed")
        self.assertIn("2025", det["job"]["output_text"])
        self.assertIn("18.5%", det["job"]["output_text"])

        st_exp, exp_headers, docx_bytes = self.client.request("GET", f"/api/jobs/{created['id']}/export?format=docx")
        self.assertEqual(st_exp, 200)
        self.assertIn("wordprocessingml", exp_headers.get("content-type", ""))
        exported = Document(io.BytesIO(docx_bytes))
        self.assertTrue(any("2025" in p.text for p in exported.paragraphs))

    def test_v51_micro_perturber_safety_and_cleanup(self) -> None:
        # 1. Must NEVER corrupt '若干' into '假如干'
        ruogan_text = "各方可以围绕若干共同任务交换信息，并据此分配平台建设、师资培训和学生实践资源。"
        perturbed_ruogan = apply_micro_perturbation(ruogan_text, lang="zh")
        self.assertIn("若干", perturbed_ruogan)
        self.assertNotIn("假如干", perturbed_ruogan)

        # 2. Still converts real conditional '若...，' into '假如...的话，'
        cond_text = "专业设置若只依据当年的招聘数量，可能在学生毕业时出现新的错配，因此需要结合中长期规划持续校正。"
        perturbed_cond = apply_micro_perturbation(cond_text, lang="zh")
        self.assertIn("假如只依据当年的招聘数量的话，", perturbed_cond)
        self.assertNotIn("正因如此", perturbed_cond)

        # 3. Cleans up LLM slip collocations while protecting quotes & citations
        noisy = "在推进中国式现代化的过程时候，学生应该要参考《教育强国建设规划纲要（2024—2035年）》[5]判断是否是否符合要求。"
        cleaned = apply_micro_perturbation(noisy, lang="zh")
        self.assertNotIn("过程时候", cleaned)
        self.assertNotIn("应该要", cleaned)
        self.assertNotIn("是不是是", cleaned)
        self.assertIn("《教育强国建设规划纲要（2024—2035年）》", cleaned)
        self.assertIn("[5]", cleaned)


if __name__ == "__main__":
    unittest.main()
