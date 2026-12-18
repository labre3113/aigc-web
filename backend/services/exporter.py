"""TXT 导出与保守保留格式的 DOCX 导出。"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Iterable

from docx import Document

from backend.services.chunker import restore_full_text, restore_paragraphs
from backend.services.parser import _paragraph_has_complex_xml


def export_txt_bytes(chunk_rows: Iterable[dict[str, object]]) -> bytes:
    text = restore_full_text(chunk_rows)
    return text.encode("utf-8")


def export_docx_bytes(
    chunk_rows: list[dict[str, object]],
    source_docx_path: Path | None = None,
) -> tuple[bytes, dict[str, int]]:
    restored = dict(restore_paragraphs(chunk_rows))
    editable_para_indices = {
        int(row["para_index"]) for row in chunk_rows if int(row.get("is_editable", 1)) == 1
    }

    updated_count = 0
    preserved_count = 0

    if source_docx_path is not None and source_docx_path.is_file():
        doc = Document(str(source_docx_path))
        for idx, para in enumerate(doc.paragraphs):
            if idx not in editable_para_indices or idx not in restored:
                preserved_count += 1
                continue
            if _paragraph_has_complex_xml(para):
                preserved_count += 1
                continue
            new_text = restored[idx]
            if para.runs:
                para.runs[0].text = new_text
                for extra_run in para.runs[1:]:
                    extra_run.text = ""
            else:
                para.text = new_text
            updated_count += 1
    else:
        doc = Document()
        for para_idx in sorted(restored.keys()):
            doc.add_paragraph(restored[para_idx])
            updated_count += 1

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue(), {
        "updated_paragraphs": updated_count,
        "preserved_paragraphs": preserved_count,
    }
