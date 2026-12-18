"""安全的 TXT / MD / DOCX / PDF 文档解析与防护校验。"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from docx import Document
from pypdf import PdfReader

from backend.services.chunker import ParagraphInput, split_plain_text_to_paragraphs

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_ZIP_ENTRIES = 1000
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100.0
MAX_PDF_PAGES = 200
MAX_PDF_EXTRACTED_CHARS = 1_000_000

BINARY_MAGIC_PREFIXES = (
    b"%PDF-",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"MZ",
    b"\x7fELF",
)

COMPLEX_XML_TAGS = (
    "drawing",
    "pict",
    "object",
    "oMath",
    "oMathPara",
    "fldSimple",
    "fldChar",
    "instrText",
    "hyperlink",
    "footnoteReference",
    "endnoteReference",
)

PAGE_NUM_LINE_RE = re.compile(
    r"^\s*(?:[-—–·•]*\s*\d{1,4}\s*[-—–·•]*|第\s*\d{1,4}\s*页(?:\s*/\s*共\s*\d{1,4}\s*页)?|Page\s*\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?|\d{1,4}\s*/\s*\d{1,4})\s*$",
    re.IGNORECASE,
)
HEADING_LINE_RE = re.compile(
    r"^(?:"
    r"第[一二三四五六七八九十百零\d]+[章节部分篇]|"
    r"[一二三四五六七八九十]+[、.．]|"
    r"（[一二三四五六七八九十\d]+）|\([一二三四五六七八九十\d]+\)|"
    r"\d+(?:\.\d+){0,3}[、.．\s]|"
    r"(?:摘要|摘\s*要|关键词|关键字|引言|绪论|前言|结语|结论|总结|参考文献|致谢|Abstract|Keywords|Introduction|Conclusion|References)\s*[:：]?"
    r")"
)
SENTENCE_END_CHARS = ("。", "！", "？", "!", "?", "；", ";", "：", ":", "”", "」", '"')


class DocumentValidationError(ValueError):
    """上传文件未通过安全或格式校验。"""


@dataclass
class ParsedDocument:
    file_type: str
    filename: str
    size_bytes: int
    sha256: str
    paragraphs: list[ParagraphInput]
    plain_text: str
    meta: dict[str, Any]


def _safe_filename(filename: str) -> str:
    base = Path(filename or "upload.txt").name
    cleaned = "".join(ch for ch in base if ch not in '\\/:*?"<>|\r\n\t')
    return cleaned[:120] or "upload.txt"


def parse_txt_bytes(filename: str, data: bytes) -> ParsedDocument:
    if not data:
        raise DocumentValidationError("上传的 TXT 文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise DocumentValidationError("TXT 文件大小超过 20 MB 上限")
    if any(data.startswith(sig) for sig in BINARY_MAGIC_PREFIXES):
        raise DocumentValidationError("检测到二进制文件头，无法作为纯文本（TXT/MD）导入")

    decoded = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            decoded = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if decoded is None:
        raise DocumentValidationError("TXT 文件编码无法识别，请另存为 UTF-8 后重试")

    if "\x00" in decoded:
        raise DocumentValidationError("文件内容包含非法空字节，不支持作为文本导入")

    paragraphs = split_plain_text_to_paragraphs(decoded)
    editable_count = sum(1 for item in paragraphs if item.is_editable)
    if editable_count == 0:
        raise DocumentValidationError("TXT 文件中未检测到可改写的正文内容")

    return ParsedDocument(
        file_type="txt",
        filename=_safe_filename(filename),
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        paragraphs=paragraphs,
        plain_text="\n".join(item.text for item in paragraphs),
        meta={
            "total_paragraphs": len(paragraphs),
            "editable_paragraphs": editable_count,
            "skipped_complex_paragraphs": 0,
        },
    )


def _validate_docx_archive(data: bytes) -> None:
    if not data:
        raise DocumentValidationError("上传的 DOCX 文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise DocumentValidationError("DOCX 文件大小超过 20 MB 上限")

    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise DocumentValidationError("不支持加密的 DOCX 或旧版 .doc 二进制文档，请解密并另存为 .docx")
    if data[:4] != b"PK\x03\x04":
        raise DocumentValidationError("文件头部魔数不是有效的 DOCX（ZIP）格式，已拒绝解析")

    try:
        zf = zipfile.ZipFile(io.BytesIO(data), "r")
    except zipfile.BadZipFile as exc:
        raise DocumentValidationError("DOCX 文件结构损坏或不是有效的压缩包") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise DocumentValidationError(f"DOCX 内部条目过多（超过 {MAX_ZIP_ENTRIES} 个），已拒绝解析")

        total_uncompressed = 0
        has_document_xml = False
        for info in infos:
            lower_name = info.filename.lower()
            if ".." in info.filename or lower_name.startswith("/") or lower_name.startswith("\\"):
                raise DocumentValidationError("DOCX 包含非法路径条目，已拒绝解析")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise DocumentValidationError("DOCX 包含符号链接条目，已拒绝解析")
            if info.flag_bits & 0x1:
                raise DocumentValidationError("不支持带密码保护的加密 DOCX 文档")
            if "vbaproject.bin" in lower_name or (lower_name.endswith(".bin") and "vba" in lower_name):
                raise DocumentValidationError("检测到 DOCX 含宏代码（vbaProject.bin），出于安全原因已拒绝")
            if lower_name == "word/document.xml":
                has_document_xml = True

            total_uncompressed += info.file_size
            if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                raise DocumentValidationError("DOCX 解压后体积超过 50 MB 安全限制，已拒绝解析")
            if info.compress_size > 0 and (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO:
                raise DocumentValidationError("检测到 DOCX 异常高压缩比（疑似压缩炸弹），已拒绝解析")
            if lower_name.endswith(".xml") or lower_name.endswith(".rels"):
                with zf.open(info, "r") as xml_fp:
                    sample_bytes = xml_fp.read(65536).lower()
                if b"<!doctype" in sample_bytes or b"<!entity" in sample_bytes:
                    raise DocumentValidationError("检测到 DOCX 含高风险 XML 实体/DTD 声明，已拒绝解析")

        if not has_document_xml:
            raise DocumentValidationError("DOCX 缺少 word/document.xml，不是有效的 Word 正文文档")


def _paragraph_has_complex_xml(paragraph: Any) -> bool:
    element = paragraph._element
    for node in element.iter():
        tag = node.tag.rsplit("}", 1)[-1] if "}" in node.tag else node.tag
        if tag in COMPLEX_XML_TAGS:
            return True
    return False


def parse_docx_bytes(filename: str, data: bytes) -> ParsedDocument:
    _validate_docx_archive(data)
    try:
        doc = Document(io.BytesIO(data))
    except Exception as exc:
        raise DocumentValidationError(f"解析 DOCX 正文失败：{exc}") from exc

    paragraphs: list[ParagraphInput] = []
    skipped_complex = 0
    for idx, para in enumerate(doc.paragraphs):
        text = para.text or ""
        if not text.strip():
            paragraphs.append(ParagraphInput(para_index=idx, text=text, is_editable=False))
            continue
        if _paragraph_has_complex_xml(para):
            skipped_complex += 1
            paragraphs.append(ParagraphInput(para_index=idx, text=text, is_editable=False))
            continue
        paragraphs.append(ParagraphInput(para_index=idx, text=text, is_editable=True))

    editable_count = sum(1 for item in paragraphs if item.is_editable)
    if editable_count == 0:
        raise DocumentValidationError("DOCX 中未找到可安全改写的普通文本段落")

    return ParsedDocument(
        file_type="docx",
        filename=_safe_filename(filename),
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        paragraphs=paragraphs,
        plain_text="\n".join(item.text for item in paragraphs),
        meta={
            "total_paragraphs": len(paragraphs),
            "editable_paragraphs": editable_count,
            "skipped_complex_paragraphs": skipped_complex,
            "table_count": len(doc.tables),
        },
    )


def _join_pdf_line(existing: str, incoming: str) -> str:
    if not existing:
        return incoming
    if existing.endswith("-") and len(existing) >= 2 and existing[-2].isascii() and incoming and incoming[0].isascii():
        return existing[:-1] + incoming
    last_ch = existing[-1]
    first_ch = incoming[0]
    if last_ch.isascii() and first_ch.isascii() and (last_ch.isalnum() or last_ch in ",.;:!?)]}") and first_ch.isalnum():
        return f"{existing} {incoming}"
    return f"{existing}{incoming}"


def _merge_pdf_lines_to_text(raw_pages: list[str]) -> str:
    raw_lines: list[str] = []
    for page_text in raw_pages:
        cleaned_page = (page_text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
        page_lines = cleaned_page.split("\n")
        for line in page_lines:
            stripped = re.sub(r"[ \t\u3000]+", " ", line).strip()
            if stripped and PAGE_NUM_LINE_RE.match(stripped):
                continue
            raw_lines.append(stripped)
        raw_lines.append("")

    non_empty_lens = sorted(len(line) for line in raw_lines if len(line) >= 12)
    typical_len = non_empty_lens[int(len(non_empty_lens) * 0.7)] if non_empty_lens else 36
    short_threshold = max(14, int(typical_len * 0.74))

    merged_paragraphs: list[str] = []
    current = ""
    prev_line_len = 0

    def _flush() -> None:
        nonlocal current, prev_line_len
        if current.strip():
            merged_paragraphs.append(current.strip())
        current = ""
        prev_line_len = 0

    for line in raw_lines:
        if not line:
            _flush()
            continue

        is_heading = bool(HEADING_LINE_RE.match(line)) and len(line) <= max(42, typical_len)
        if is_heading:
            _flush()
            merged_paragraphs.append(line)
            continue

        if current:
            prev_ended_sentence = current.endswith(SENTENCE_END_CHARS)
            if prev_ended_sentence and prev_line_len <= short_threshold:
                _flush()

        current = _join_pdf_line(current, line)
        prev_line_len = len(line)

    _flush()
    return "\n".join(merged_paragraphs)


def parse_pdf_bytes(filename: str, data: bytes) -> ParsedDocument:
    if not data:
        raise DocumentValidationError("上传的 PDF 文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise DocumentValidationError("PDF 文件大小超过 20 MB 上限")
    head = data[:32].lstrip(b"\xef\xbb\xbf \t\r\n")
    if not head.startswith(b"%PDF-"):
        raise DocumentValidationError("文件头部魔数不是有效的 PDF 格式（%PDF-），请确认文件未损坏")

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
    except Exception as exc:
        raise DocumentValidationError(f"解析 PDF 结构失败：{exc}") from exc

    if reader.is_encrypted:
        raise DocumentValidationError("不支持带密码保护的加密 PDF 文件，请先解除加密后重试")

    try:
        total_pages = len(reader.pages)
    except Exception as exc:
        raise DocumentValidationError(f"读取 PDF 页数失败：{exc}") from exc

    if total_pages == 0:
        raise DocumentValidationError("PDF 文件不包含任何页面")
    if total_pages > MAX_PDF_PAGES:
        raise DocumentValidationError(f"PDF 页数过多（共 {total_pages} 页，上限 {MAX_PDF_PAGES} 页），请拆分后导入")

    raw_pages: list[str] = []
    extracted_pages = 0
    total_extracted_chars = 0
    for page in reader.pages:
        try:
            txt = page.extract_text() or ""
        except Exception:
            txt = ""
        if txt.strip():
            total_extracted_chars += len(txt)
            if total_extracted_chars > MAX_PDF_EXTRACTED_CHARS:
                raise DocumentValidationError("PDF 提取文本量超过安全上限（100 万字），已拒绝解析")
            extracted_pages += 1
            raw_pages.append(txt)

    reconstructed = _merge_pdf_lines_to_text(raw_pages)
    paragraphs = split_plain_text_to_paragraphs(reconstructed)
    editable_count = sum(1 for item in paragraphs if item.is_editable)
    if editable_count == 0:
        raise DocumentValidationError(
            "PDF 中未提取到可编辑正文（可能是纯图片扫描版 PDF），请先 OCR 转为文字或 DOCX 后再导入"
        )

    return ParsedDocument(
        file_type="pdf",
        filename=_safe_filename(filename),
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        paragraphs=paragraphs,
        plain_text="\n".join(item.text for item in paragraphs),
        meta={
            "page_count": total_pages,
            "extracted_pages": extracted_pages,
            "total_paragraphs": len(paragraphs),
            "editable_paragraphs": editable_count,
            "skipped_complex_paragraphs": 0,
        },
    )


def parse_uploaded_file(filename: str, data: bytes) -> ParsedDocument:
    ext = Path(filename or "").suffix.lower()
    if ext == ".docx":
        return parse_docx_bytes(filename, data)
    if ext == ".pdf":
        return parse_pdf_bytes(filename, data)
    if ext in (".txt", ".md", ""):
        return parse_txt_bytes(filename, data)
    raise DocumentValidationError(f"暂不支持的文件类型 {ext}，仅支持 .docx、.pdf、.txt 和 .md")
