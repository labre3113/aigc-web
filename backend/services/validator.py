"""输出契约校验、确定性事实守卫与 Base URL SSRF 防护。"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections import Counter
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

CHAT_PREFIX_RE = re.compile(
    r"^\s*(?:修改后|改写后|润色后|优化后|重构后|以下是改写(?:后的)?(?:文本|正文|内容)?|好的[，,。！!]?\s*以下是|当然[，,。！!]?|说明|注|Here is the rewritten|Rewritten text)\s*[:：]",
    re.IGNORECASE,
)
CHAT_SUFFIX_PATTERNS = (
    "如果你愿意",
    "如需进一步",
    "如需调整",
    "希望这能帮到你",
    "以上为改写结果",
    "修改说明：",
    "改写说明：",
    "Let me know if you",
)
UNEXPECTED_MD_PATTERNS = (
    ("**", "加粗 Markdown 标记"),
    ("### ", "三级标题 Markdown 标记"),
    ("## ", "二级标题 Markdown 标记"),
    ("- **", "Markdown 列表加粗项"),
    ("> ", "Markdown 引用标记"),
    ("```", "Markdown 代码围栏"),
)
MALFORMED_COLLOCATIONS = (
    "过程时候",
    "假如干",
    "应该要",
    "的话的话",
    "是不是是",
    "能不能够够",
    "基于着",
    "阶段里面",
    "整个过程里面",
    "推进过程当中",
)

DATE_RE = re.compile(
    r"(?:\b(?:19|20)\d{2}[-/年]\d{1,2}(?:[-/月]\d{1,2}日?)?|\b(?:19|20)\d{2}年?)"
)
NUMBER_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:\d+(?:\.\d+)?(?:%|‰|℃|°C|万元|亿元|万|亿|千|百|个|项|次|年|月|日|天|小时|分钟|秒|GB|MB|KB|TB|ms|km|cm|mm|kg|g|m|s|Hz|kHz|MHz|GHz)?)(?![A-Za-z0-9_])"
)
CITATION_RE = re.compile(r"\[\d+(?:\s*[-–,，]\s*\d+)*\]")
QUOTE_RE = re.compile(r"“([^”]{2,80})”|\"([^\"\n]{2,80})\"|「([^」]{2,80})」")
CODE_IDENT_RE = re.compile(
    r"(?:https?://[^\s,，。；;]+|/[A-Za-z0-9_./-]{3,}|[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z0-9_.-]+|[A-Za-z]+_[A-Za-z0-9_]+)"
)


@dataclass
class ContractCheckResult:
    ok: bool
    reasons: list[str]
    cleaned_text: str


def check_output_contract(original_text: str, candidate_text: str) -> ContractCheckResult:
    reasons: list[str] = []
    cleaned = (candidate_text or "").strip()
    if not cleaned:
        return ContractCheckResult(ok=False, reasons=["模型返回了空内容"], cleaned_text="")

    if CHAT_PREFIX_RE.search(cleaned):
        reasons.append("检测到对话式前缀包装（如“修改后：”或“以下是…”）")

    tail = cleaned[-160:]
    for phrase in CHAT_SUFFIX_PATTERNS:
        if phrase in tail and phrase not in original_text:
            reasons.append(f"检测到对话式结尾说明（{phrase}）")
            break

    for marker, label in UNEXPECTED_MD_PATTERNS:
        if marker in cleaned and marker not in original_text:
            reasons.append(f"检测到原文不存在的 {label}")

    if ("~" in cleaned or "～" in cleaned) and ("~" not in original_text and "～" not in original_text):
        reasons.append("检测到原文不存在的口语波浪号（~）")

    orig_excl = original_text.count("!") + original_text.count("！")
    cand_excl = cleaned.count("!") + cleaned.count("！")
    if orig_excl == 0 and cand_excl >= 2:
        reasons.append(f"检测到原文不存在的情绪感叹号堆砌（{cand_excl} 处）")

    for bad_phrase in MALFORMED_COLLOCATIONS:
        if bad_phrase in cleaned and bad_phrase not in original_text:
            reasons.append(f"检测到不自然病句或高 AI 官腔搭配（{bad_phrase}）")
            break

    orig_len = max(1, len(original_text.strip()))
    cand_len = len(cleaned)
    if orig_len >= 40 and cand_len > int(orig_len * 1.45):
        reasons.append(f"输出长度过度膨胀（{cand_len} 字，超过原文 1.45 倍）")
    elif orig_len >= 20 and cand_len > orig_len * 2:
        reasons.append(f"输出长度过度膨胀（{cand_len} 字，超过原文 2 倍）")

    if orig_len >= 35:
        orig_sents = [s.strip() for s in re.split(r"[。！？!?]", original_text) if s.strip()]
        cand_sents = [s.strip() for s in re.split(r"[。！？!?]", cleaned) if s.strip()]
        orig_max_s = max((len(s) for s in orig_sents), default=0)
        cand_max_s = max((len(s) for s in cand_sents), default=0)
        if orig_len >= 60 and cand_max_s > 105 and orig_max_s <= 80:
            reasons.append(f"检测到超长蛇形句（单句达 {cand_max_s} 字），需拆分为 25–55 字自然句")
        if len(orig_sents) >= 3 and len(cand_sents) <= max(1, int(len(orig_sents) * 0.55)):
            reasons.append(f"检测到句末句号缺失或异常合并（原文 {len(orig_sents)} 句 -> 当前 {len(cand_sents)} 句）")

    return ContractCheckResult(ok=not reasons, reasons=reasons, cleaned_text=cleaned)


def _diff_multisets(orig_items: list[str], cand_items: list[str]) -> tuple[list[str], list[str]]:
    orig_counter = Counter(orig_items)
    cand_counter = Counter(cand_items)
    missing = list((orig_counter - cand_counter).elements())
    added = list((cand_counter - orig_counter).elements())
    return missing, added


def check_fact_preservation(
    original_text: str,
    candidate_text: str,
    length_tolerance: float = 0.30,
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    orig = original_text.strip()
    cand = candidate_text.strip()
    if not orig or not cand:
        return warnings

    orig_dates = DATE_RE.findall(orig)
    cand_dates = DATE_RE.findall(cand)
    miss_dates, add_dates = _diff_multisets(orig_dates, cand_dates)
    if miss_dates or add_dates:
        warnings.append(
            {
                "code": "date_mismatch",
                "severity": "high",
                "message": "日期或年份发生变动",
                "missing": miss_dates[:8],
                "added": add_dates[:8],
            }
        )

    orig_nums = NUMBER_UNIT_RE.findall(orig)
    cand_nums = NUMBER_UNIT_RE.findall(cand)
    miss_nums, add_nums = _diff_multisets(orig_nums, cand_nums)
    if miss_nums or add_nums:
        warnings.append(
            {
                "code": "number_mismatch",
                "severity": "high",
                "message": "数字或带单位数值与原文不一致",
                "missing": miss_nums[:10],
                "added": add_nums[:10],
            }
        )

    orig_cites = CITATION_RE.findall(orig)
    cand_cites = CITATION_RE.findall(cand)
    miss_cites, add_cites = _diff_multisets(orig_cites, cand_cites)
    if miss_cites or add_cites:
        warnings.append(
            {
                "code": "citation_mismatch",
                "severity": "high",
                "message": "引文编号发生遗漏或新增",
                "missing": miss_cites[:8],
                "added": add_cites[:8],
            }
        )

    orig_quotes = [next(item for item in groups if item) for groups in QUOTE_RE.findall(orig)]
    cand_quotes = [next(item for item in groups if item) for groups in QUOTE_RE.findall(cand)]
    miss_quotes = [item for item in orig_quotes if item not in cand]
    if miss_quotes:
        warnings.append(
            {
                "code": "quote_changed",
                "severity": "medium",
                "message": "直接引语内容与原文不完全一致",
                "missing": miss_quotes[:5],
                "added": [item for item in cand_quotes if item not in orig][:5],
            }
        )

    orig_idents = CODE_IDENT_RE.findall(orig)
    cand_idents = CODE_IDENT_RE.findall(cand)
    miss_idents = [item for item in orig_idents if item not in cand_idents and item not in cand]
    if miss_idents:
        warnings.append(
            {
                "code": "identifier_missing",
                "severity": "medium",
                "message": "技术标识、文件名或路径可能丢失",
                "missing": miss_idents[:8],
                "added": [],
            }
        )

    orig_len = len(orig)
    cand_len = len(cand)
    if orig_len >= 30:
        ratio = (cand_len - orig_len) / orig_len
        if abs(ratio) > length_tolerance:
            pct = round(ratio * 100, 1)
            sign = "+" if pct > 0 else ""
            warnings.append(
                {
                    "code": "length_drift",
                    "severity": "low",
                    "message": f"长度波动超出 ±{int(length_tolerance * 100)}%（原文 {orig_len} 字 -> 当前 {cand_len} 字，{sign}{pct}%）",
                    "missing": [],
                    "added": [],
                }
            )

    return warnings


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(
        (
            ip_obj.is_private,
            ip_obj.is_loopback,
            ip_obj.is_link_local,
            ip_obj.is_multicast,
            ip_obj.is_reserved,
            ip_obj.is_unspecified,
        )
    )


def validate_base_url(url: str, resolve_dns: bool = False) -> tuple[bool, str]:
    raw = (url or "").strip()
    if not raw:
        return False, "Base URL 不能为空"
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https":
        return False, "Base URL 必须使用 https:// 协议"
    if parsed.username or parsed.password:
        return False, "Base URL 不允许包含内嵌凭据"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "Base URL 缺少有效主机名"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
        return False, "禁止访问本机或内网保留域名"

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_forbidden_ip(ip_obj):
            return False, "禁止访问回环、私有或保留 IP 地址"
        return True, ""

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            return False, f"主机域名解析失败：{exc}"
        for info in infos:
            sock_ip = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(sock_ip)
            except ValueError:
                continue
            if _is_forbidden_ip(resolved_ip):
                return False, "目标域名解析到受限内网或回环地址，已拒绝访问"

    return True, ""
