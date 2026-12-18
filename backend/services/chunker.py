"""段落级分块、只读前后文提取与无损还原。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Sequence

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")
TIER1_RE = re.compile(r"[^。！？；!?;]+[。！？；!?;]+|[^。！？；!?;]+$")
TIER2_RE = re.compile(r"[^，、,]+[，、,]+|[^，、,]+$")
KEYWORDS_LINE_RE = re.compile(r"^(?:关键词|关键字|Keywords)\s*[:：]", re.IGNORECASE)
REFERENCE_ENTRY_RE = re.compile(r"^\[\d{1,3}\]\s*\S")
COVER_META_RE = re.compile(
    r"(?:_{3,}|—{4,}|^(?:班级|学号|姓名|作者|院系|学院|专业|指导教师|导师|日期|提交日期|课程名称|学校)\s*[:：_\s])",
    re.IGNORECASE,
)
SECTION_HEADING_RE = re.compile(
    r"^(?:"
    r"\d+(?:\.\d+){0,3}\s+\S|"
    r"[一二三四五六七八九十]+[、.．]\s*\S|"
    r"[（(][一二三四五六七八九十\d]+[）)]\s*\S|"
    r"第[一二三四五六七八九十百零\d]+[章节部分篇]\s*\S|"
    r"(?:参考文献|致谢|附录|目录|引言|绪论|结论|结语|摘\s*要|Abstract|References|Acknowledgments)\s*$"
    r")",
    re.IGNORECASE,
)
ABSTRACT_PREFIX_RE = re.compile(r"^(?:摘\s*要|Abstract)\s*[:：]", re.IGNORECASE)


def is_non_body_structural_line(text: str, *, is_leading_line: bool = False) -> bool:
    """识别主标题、封面信息行、章节标题、关键词行与参考文献条目，避免被误当正文改写。"""
    stripped = (text or "").strip()
    if not stripped:
        return True
    if KEYWORDS_LINE_RE.match(stripped):
        return True
    if REFERENCE_ENTRY_RE.match(stripped) and len(stripped) <= 280:
        return True
    if len(stripped) <= 100 and COVER_META_RE.search(stripped):
        return True
    if len(stripped) <= 45 and not stripped.endswith(("。", "！", "？", "!", "?", "；", ";")):
        if SECTION_HEADING_RE.match(stripped):
            return True
        if (
            is_leading_line
            and not ABSTRACT_PREFIX_RE.match(stripped)
            and not any(p in stripped for p in ("。", "！", "？", "!", "?", "；", ";", "，"))
        ):
            return True
    return False


@dataclass(frozen=True)
class ParagraphInput:
    para_index: int
    text: str
    is_editable: bool = True


@dataclass(frozen=True)
class ChunkSpec:
    chunk_key: str
    para_index: int
    chunk_index: int
    lang: str
    is_editable: bool
    original_text: str
    prev_context: str
    next_context: str


def detect_language(text: str) -> str:
    cjk_count = len(CJK_RE.findall(text))
    en_words = len(WORD_RE.findall(text))
    if cjk_count >= 12 or cjk_count >= en_words:
        return "zh"
    return "en"


def _measure(text: str, lang: str) -> int:
    if lang == "en":
        return len(WORD_RE.findall(text))
    return len(text)


def _hard_split(text: str, limit: int, lang: str) -> list[str]:
    if lang == "en":
        tokens = re.findall(r"\S+\s*", text)
        parts: list[str] = []
        buf: list[str] = []
        count = 0
        for tok in tokens:
            word_count = max(1, len(WORD_RE.findall(tok)))
            if buf and count + word_count > limit:
                parts.append("".join(buf))
                buf = [tok]
                count = word_count
            else:
                buf.append(tok)
                count += word_count
        if buf:
            parts.append("".join(buf))
        return parts or [text]
    return [text[idx : idx + limit] for idx in range(0, len(text), limit)]


def _pack_units(units: Sequence[str], limit: int, lang: str) -> list[str]:
    chunks: list[str] = []
    current = ""
    for unit in units:
        if not unit:
            continue
        if not current:
            current = unit
            continue
        if _measure(current + unit, lang) <= limit:
            current += unit
        else:
            chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    return chunks


def split_paragraph_text(
    text: str,
    lang: str,
    zh_limit: int = 850,
    en_limit: int = 550,
) -> list[str]:
    limit = en_limit if lang == "en" else zh_limit
    if not text or _measure(text, lang) <= limit:
        return [text]

    tier1_units = [match.group(0) for match in TIER1_RE.finditer(text)]
    expanded_units: list[str] = []
    for unit in tier1_units:
        if _measure(unit, lang) <= limit:
            expanded_units.append(unit)
            continue
        tier2_units = [match.group(0) for match in TIER2_RE.finditer(unit)]
        for sub_unit in tier2_units:
            if _measure(sub_unit, lang) <= limit:
                expanded_units.append(sub_unit)
            else:
                expanded_units.extend(_hard_split(sub_unit, limit, lang))

    return _pack_units(expanded_units, limit, lang)


def split_plain_text_to_paragraphs(raw_text: str) -> list[ParagraphInput]:
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    paragraphs: list[ParagraphInput] = []
    for idx, line in enumerate(lines):
        paragraphs.append(
            ParagraphInput(
                para_index=idx,
                text=line,
                is_editable=bool(line.strip()),
            )
        )
    return paragraphs


def build_chunks(
    paragraphs: Sequence[ParagraphInput],
    zh_chunk_chars: int = 850,
    en_chunk_words: int = 550,
    context_chars: int = 60,
) -> list[ChunkSpec]:
    nonempty_total = sum(1 for p in paragraphs if (p.text or "").strip())
    nonempty_seen = 0
    raw_items: list[tuple[int, int, str, bool, str]] = []
    for para in paragraphs:
        text = para.text
        stripped = (text or "").strip()
        is_leading = False
        if stripped:
            nonempty_seen += 1
            is_leading = nonempty_total >= 2 and nonempty_seen <= 3
        if not para.is_editable or not stripped or is_non_body_structural_line(text, is_leading_line=is_leading):
            raw_items.append((para.para_index, 0, "zh", False, text))
            continue
        lang = detect_language(text)
        parts = split_paragraph_text(
            text,
            lang=lang,
            zh_limit=zh_chunk_chars,
            en_limit=en_chunk_words,
        )
        for chunk_idx, part in enumerate(parts):
            raw_items.append((para.para_index, chunk_idx, lang, True, part))

    specs: list[ChunkSpec] = []
    total = len(raw_items)
    for pos, (para_idx, chunk_idx, lang, is_editable, content) in enumerate(raw_items):
        prev_ctx = ""
        next_ctx = ""
        if is_editable and context_chars > 0:
            back = pos - 1
            while back >= 0:
                candidate = raw_items[back][4].strip()
                if candidate:
                    prev_ctx = candidate[-context_chars:]
                    break
                back -= 1
            fwd = pos + 1
            while fwd < total:
                candidate = raw_items[fwd][4].strip()
                if candidate:
                    next_ctx = candidate[:context_chars]
                    break
                fwd += 1
        specs.append(
            ChunkSpec(
                chunk_key=f"p{para_idx}_c{chunk_idx}",
                para_index=para_idx,
                chunk_index=chunk_idx,
                lang=lang,
                is_editable=is_editable,
                original_text=content,
                prev_context=prev_ctx,
                next_context=next_ctx,
            )
        )
    return specs


def restore_paragraphs(chunk_rows: Iterable[dict[str, object]]) -> list[tuple[int, str]]:
    grouped: dict[int, list[tuple[int, str]]] = {}
    for row in chunk_rows:
        para_idx = int(row["para_index"])
        chunk_idx = int(row["chunk_index"])
        manual = row.get("manual_text")
        final = row.get("final_text")
        original = row.get("original_text")
        if manual is not None:
            text = str(manual)
        elif final:
            text = str(final)
        else:
            text = str(original or "")
        grouped.setdefault(para_idx, []).append((chunk_idx, text))

    ordered: list[tuple[int, str]] = []
    for para_idx in sorted(grouped.keys()):
        parts = [text for _, text in sorted(grouped[para_idx], key=lambda item: item[0])]
        ordered.append((para_idx, "".join(parts)))
    return ordered


def restore_full_text(chunk_rows: Iterable[dict[str, object]]) -> str:
    return "\n".join(text for _, text in restore_paragraphs(chunk_rows))
