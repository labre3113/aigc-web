"""PaperYY AIGC 检测报告批量解析与语言学特征归因分析脚本。

用法：
  把任意数量的 PaperYY 报告（.zip 压缩包或 contrast.html / AIGC检测报告.html）
  放入 `research/reports/` 目录，然后运行：
    python research/analyze_paperyy.py

输出：
  - research/dataset.jsonl         结构化标注片段数据集
  - research/attribution_report.md 特征相关性排行、低分绿段范例与高分红段失败诊断
"""

from __future__ import annotations

import json
import math
import re
import zipfile
from collections import Counter
from dataclasses import asdict, dataclass
from html import unescape
from pathlib import Path

RESEARCH_DIR = Path(__file__).resolve().parent
REPORTS_DIR = RESEARCH_DIR / "reports"
DATASET_PATH = RESEARCH_DIR / "dataset.jsonl"
REPORT_MD_PATH = RESEARCH_DIR / "attribution_report.md"

AI_TEMPLATE_WORDS = (
    "综上所述", "值得注意的是", "不可否认", "此外", "与此同时", "因此", "从而", "进而",
    "不仅", "而且", "既要", "也要", "一方面", "另一方面", "显著", "有效", "重要意义",
    "有力支撑", "核心", "关键", "体系", "机制", "路径", "层面", "维度", "背景",
    "相关主体", "相关方面", "切实", "妥善", "统筹", "协同", "依托", "聚焦", "围绕", "赋能",
)
BUREAU_FILLERS = (
    "过程当中", "阶段当中", "推进", "开展", "落实", "相关", "逐一地", "进一步地",
    "切实地", "妥善地", "里面去", "体系当中", "所具备的", "所涉及到的",
)
NATURAL_REASONING = (
    "但是", "不过", "其实", "比如", "或者", "如果", "要是", "虽然", "只是", "还是",
    "就是", "并不是", "并不", "未必", "很难", "往往", "一般", "通常", "有时", "甚至",
    "光靠", "单靠", "也有类似",
)
OLD_EM_PATTERN = re.compile(
    r"<em\s+class=['\"](low|medium|high)['\"][^>]*>(.*?)</em>\s*"
    r"<div class=\"aigc-detection-chance-popover\">.*?(\d+(?:\.\d+)?)%",
    re.S,
)


@dataclass
class SegmentRecord:
    report_file: str
    title: str
    overall_score: float | None
    level: str
    score: float
    text: str
    features: dict[str, float]


def extract_features(txt: str) -> dict[str, float]:
    n = max(1, len(txt))
    sents = [s.strip() for s in re.split(r"[。！？!?；;]", txt) if len(s.strip()) >= 3]
    scnt = max(1, len(sents))
    slens = [len(s) for s in sents]
    avg_sl = sum(slens) / scnt
    std_sl = math.sqrt(sum((x - avg_sl) ** 2 for x in slens) / scnt) if scnt > 1 else 0.0
    clauses = [c.strip() for c in re.split(r"[，,、。！？!?；;：:]", txt) if len(c.strip()) >= 1]
    avg_cl = sum(len(c) for c in clauses) / max(1, len(clauses))

    cjk = re.findall(r"[\u4e00-\u9fff]", txt)
    ttr = len(set(cjk)) / max(1, len(cjk))

    k = 100.0 / n
    return {
        "seg_len": round(float(n), 2),
        "avg_sent_len": round(avg_sl, 2),
        "std_sent_len": round(std_sl, 2),
        "avg_clause_len": round(avg_cl, 2),
        "gt70_sent_ratio": round(sum(1 for x in slens if x > 70) / scnt, 4),
        "mid_20_50_ratio": round(sum(1 for x in slens if 20 <= x <= 50) / scnt, 4),
        "lt18_sent_ratio": round(sum(1 for x in slens if x < 18) / scnt, 4),
        "cjk_ttr": round(ttr, 4),
        "commas_100": round(txt.count("，") * k, 3),
        "dunhao_100": round(txt.count("、") * k, 3),
        "de_pos_100": round(txt.count("的") * k, 3),
        "ba_100": round(txt.count("把") * k, 3),
        "de_adv_100": round(txt.count("地") * k, 3),
        "suo_100": round(txt.count("所") * k, 3),
        "buju_100": round(sum(txt.count(x) for x in ("起来", "出来", "上去", "下去", "下来", "过来", "过去")) * k, 3),
        "jinxing_100": round(txt.count("进行") * k, 3),
        "dangzhong_100": round(txt.count("当中") * k, 3),
        "ai_template_100": round(sum(txt.count(w) for w in AI_TEMPLATE_WORDS) * k, 3),
        "bureau_filler_100": round(sum(txt.count(w) for w in BUREAU_FILLERS) * k, 3),
        "natural_reason_100": round(sum(txt.count(w) for w in NATURAL_REASONING) * k, 3),
        "has_cite_quote": 1.0 if re.search(r"\[\d+\]|《[^》]+》|“[^”]+”", txt) else 0.0,
        "has_num_en": 1.0 if re.search(r"\d+|[A-Za-z]{3,}", txt) else 0.0,
    }


def _parse_contrast_html(html: str, report_file: str) -> list[SegmentRecord]:
    data = None
    for script in re.findall(r"<script[^>]*>(.*?)</script>", html, re.S):
        if "wordCount" in script and "paragraphs" in script:
            i, j = script.find("{"), script.rfind("}")
            if i != -1 and j > i:
                try:
                    data = json.loads(script[i : j + 1])
                    break
                except json.JSONDecodeError:
                    continue
    if not data:
        return []
    title = str(data.get("title") or report_file)
    overall = float(data["score"]) if data.get("score") is not None else None
    out: list[SegmentRecord] = []
    for para in data.get("paragraphs", []):
        for part in para.get("parts", []):
            lvl = str(part.get("level") or "")
            if lvl in ("low", "medium", "high") and "score" in part:
                txt = str(part.get("text") or "").strip()
                if len(txt) >= 25:
                    out.append(
                        SegmentRecord(
                            report_file=report_file,
                            title=title,
                            overall_score=overall,
                            level=lvl,
                            score=float(part["score"]),
                            text=txt,
                            features=extract_features(txt),
                        )
                    )
    return out


def _parse_classic_html(html: str, report_file: str) -> list[SegmentRecord]:
    m_title = re.search(r'class="aigc-box-info-l-li-xbt"[^>]*>([^<]+)<', html)
    title = unescape(m_title.group(1)).strip() if m_title else report_file
    pcts = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)%", html)]
    overall = next((p for p in pcts if 0 < p < 100), None)
    out: list[SegmentRecord] = []
    for m in OLD_EM_PATTERN.finditer(html):
        lvl, raw_txt, sc = m.group(1), m.group(2), float(m.group(3))
        txt = unescape(re.sub(r"<[^>]+>", "", raw_txt)).strip()
        if len(txt) >= 25:
            out.append(
                SegmentRecord(
                    report_file=report_file,
                    title=title,
                    overall_score=overall,
                    level=lvl,
                    score=sc,
                    text=txt,
                    features=extract_features(txt),
                )
            )
    return out


def parse_report_file(path: Path) -> list[SegmentRecord]:
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            html_names = [n for n in zf.namelist() if n.lower().endswith(".html")]
            records: list[SegmentRecord] = []
            for hname in html_names:
                html = zf.read(hname).decode("utf-8", errors="replace")
                recs = _parse_contrast_html(html, path.name) or _parse_classic_html(html, path.name)
                records.extend(recs)
            return records
    if path.suffix.lower() in (".html", ".htm"):
        html = path.read_text(encoding="utf-8", errors="replace")
        return _parse_contrast_html(html, path.name) or _parse_classic_html(html, path.name)
    return []


def pearson(xs: list[float], ys: list[float]) -> float:
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    return num / den if den > 1e-9 else 0.0


def main() -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    all_records: list[SegmentRecord] = []
    for fp in sorted(REPORTS_DIR.iterdir()):
        if fp.is_file() and fp.suffix.lower() in (".zip", ".html", ".htm"):
            recs = parse_report_file(fp)
            all_records.extend(recs)
            print(f"[parsed] {fp.name}: {len(recs)} segments")

    if not all_records:
        print("No PaperYY reports found in", REPORTS_DIR)
        return

    with DATASET_PATH.open("w", encoding="utf-8") as fh:
        for rec in all_records:
            fh.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")

    ys = [r.score for r in all_records]
    keys = list(all_records[0].features.keys())
    corrs: list[tuple[float, str, float, float]] = []
    lows = [r for r in all_records if r.level == "low"]
    highs = [r for r in all_records if r.level == "high"]

    for key in keys:
        xs = [r.features[key] for r in all_records]
        r_val = pearson(xs, ys)
        lv = sum(r.features[key] for r in lows) / max(1, len(lows))
        hv = sum(r.features[key] for r in highs) / max(1, len(highs))
        corrs.append((r_val, key, lv, hv))
    corrs.sort(key=lambda item: item[0])

    by_report = Counter(f"{r.report_file} ({r.title})" for r in all_records)
    lines = [
        "# PaperYY AIGC 报告特征归因分析报告",
        "",
        f"- 总标注片段数：**{len(all_records)}**（低疑似 `low`: {len(lows)}，中疑似 `medium`: {sum(1 for r in all_records if r.level == 'medium')}，高疑似 `high`: {len(highs)}）",
        "- 覆盖报告：",
        *[f"  - `{name}`：{cnt} 段" for name, cnt in by_report.items()],
        "",
        "## 特征与 PaperYY AI 率皮尔逊相关系数排行",
        "（负相关越强越有利于降低 AI 率；正相关越强越容易触发高 AI 标红）",
        "",
        "| 特征 | 相关系数 `r` | 低疑似绿段均值 (`low`) | 高疑似红段均值 (`high`) |",
        "|---|---:|---:|---:|",
        *[f"| `{k}` | `{rv:+.3f}` | {lv:.2f} | {hv:.2f} |" for rv, k, lv, hv in corrs],
        "",
        "## 代表性低疑似绿段范例（可直接作为 Few-Shot 正样本）",
        "",
    ]
    for rec in sorted(lows, key=lambda x: x.score)[:6]:
        lines.append(
            f"- **[{rec.title} · {rec.score:.1f}% · 平均句长 {rec.features['avg_sent_len']} 字 · TTR {rec.features['cjk_ttr']:.3f}]**：{rec.text}"
        )

    lines.extend(["", "## 代表性顽固高疑似红段（重点攻坚负样本）", ""])
    for rec in sorted(highs, key=lambda x: -x.score)[:6]:
        lines.append(
            f"- **[{rec.title} · {rec.score:.1f}% · 平均句长 {rec.features['avg_sent_len']} 字 · 官腔词 {rec.features['bureau_filler_100']:.2f}]**：{rec.text}"
        )

    REPORT_MD_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[done] dataset -> {DATASET_PATH} ({len(all_records)} rows)")
    print(f"[done] report  -> {REPORT_MD_PATH}")


if __name__ == "__main__":
    main()
