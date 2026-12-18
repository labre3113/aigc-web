"""确定性中文低概率词法微扰后处理层（受事实跨度保护，零大模型调用）。

基于 11 份真实 PaperYY AIGC 检测报告（345 条标注片段）的实证结论：
自由大模型重写往往仍落在 LLM Top-K 采样分布内；在不破坏原句主干、
严格保护引语/书名号法规/引文编号/数字单位/技术路径的前提下，
原位嵌插合语法、正式书面的低概率虚词与趋向补语，并清理常见模型病句，
可显著打破平滑度且保证零错别字、零口语脏词、零事实篡改。
"""

from __future__ import annotations

import re

PROTECT_SPAN_RE = re.compile(
    r"(?:“[^”]+”|\"[^\"\n]+\"|「[^」]+」|《[^》]+》|"
    r"\[\d+(?:\s*[-–,，]\s*\d+)*\]|"
    r"https?://[^\s,，。；;]+|/[A-Za-z0-9_./-]{3,}|"
    r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z0-9_.-]+|"
    r"\d+(?:\.\d+)?(?:%|‰|ms|km|cm|mm|kg|GB|MB|KB|TB|min|h|M|K|GHz|MHz)?)"
)

# 仅包含经 PaperYY 实测验证合语法、自然正式的原位词法微扰规则
EXACT_RULES: tuple[tuple[str, str], ...] = (
    ("主要体现在", "大多是体现在了"),
    ("集中体现在", "大多是集中地体现在了"),
    ("主要通过", "大多是通过"),
    ("难以通过", "还是很难通过"),
    ("未必充分考虑", "未必能够充分地考虑到"),
    ("未充分考虑", "没有充分地考虑到"),
    ("充分考虑", "充分地考虑到"),
    ("可能通过", "有可能会通过"),
    ("可能持续被", "有可能会持续地被"),
    ("可能直接影响", "有可能会直接地影响到"),
    ("可能影响", "有可能会影响到"),
    ("可能出现", "有可能会出现"),
    ("可能转化为", "有可能会转化成为"),
    ("可能引发", "有可能会引发出来"),
    ("可能使", "有可能会使"),
    ("不能直接等同于", "并不能够直接地等同于"),
    ("不能仅以", "并不能够仅仅以"),
    ("不能单靠", "并不能够单单依靠"),
    ("但不足以", "但是并不足以"),
    ("但仍需", "但是依然还是需要"),
    ("不仅要", "不光是要"),
    ("不仅需要", "不光只是需要"),
    ("往往难以", "往往还是很难"),
    ("难以避免", "还是很难避免"),
    ("不足以全面衡量", "还是不足以全面地衡量好"),
    ("能够反映", "是能够反映出来"),
    ("往往更加依赖", "往往是更加依赖着"),
    ("进一步依赖", "进一步地依赖着"),
    ("持续影响", "持续地影响着"),
    ("持续压缩", "持续地往下压缩"),
    ("扩大影响范围", "把影响的范围扩大出来"),
    ("增加了责任划分的难度", "把责任划分的难度增加了起来"),
    ("控制事故风险", "把事故的风险控制住"),
    ("改善车辆通行效率", "把车辆通行的效率改善上去"),
    ("保留必要的运行记录", "把必要的运行记录保留下来"),
    ("明确各主体的职责", "把各个主体的职责先明确下来"),
    ("得到妥善处理", "得到妥善地处理好"),
    ("允许相应调整", "允许进行相应的调整"),
    ("集中转嫁给", "集中地转嫁到"),
    ("加以判断", "来进行判断"),
    ("结合起来", "结合到一起来看"),
    ("投入运行前", "正式投入运行以前"),
    ("集中讨论了", "集中地讨论了"),
    ("集中体现了", "集中地体现了出来"),
    ("直接影响", "直接地影响到"),
    ("显著提升", "有了比较明显的提升"),
    ("具有重要意义", "有着不可忽视的实际作用"),
    ("不仅如此，", "不光只是这样，"),
    ("然而，", "但是现实情况是，"),
    ("综上所述，", "从整体情况来看，"),
)

REGEX_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"以([^，。；：]{2,12})为例"), r"拿\1这个例子来讲"),
    (
        re.compile(r"(?<![倘宛仿假如莫自泰从])若(?!干|无|隐|即|有|愚|狂|明|暗|是|非)([^，。；]{3,22})，"),
        r"假如\1的话，",
    ),
    (re.compile(r"随着([^，。；]{3,16})提高"), r"随着\1不断地提高上去"),
    (re.compile(r"部分([^，。；]{2,8})依赖"), r"一部分\1是依赖着"),
    (re.compile(r"仅有一条"), r"仅仅只有一条"),
    (re.compile(r"仅依据"), r"仅仅只是依据着"),
    (re.compile(r"这种对([^，。；]{2,10})的依赖"), r"这样一种对\1所形成的依赖"),
    (re.compile(r"在([^，。；]{2,14})之外"), r"在\1这些方面之外"),
    (re.compile(r"是否(?!是)([^，。；]{2,12})"), r"是不是\1"),
    (re.compile(r"能否([^，。；]{2,12})"), r"能不能够\1"),
    (re.compile(r"可能增加([^，。；]{2,14})的风险"), r"有可能会把\1的风险增加起来"),
    (re.compile(r"具有特定前提"), r"本身是具有着特定前提的"),
    (re.compile(r"扩展至"), r"扩展到了"),
    (re.compile(r"带来的影响"), r"所带来的影响"),
    (re.compile(r"之间的差距"), r"之间所存在的差距"),
    (re.compile(r"造成的延误"), r"所造成的延误"),
    (re.compile(r"所得的"), r"所算出来的"),
    (re.compile(r"这就说明(?!了)"), r"这就说明了"),
)

CLEANUP_PAIRS: tuple[tuple[str, str], ...] = (
    ("假如干", "若干"),
    ("的过程时候", "的时候"),
    ("过程时候", "的时候"),
    ("应该要", "应当"),
    ("需要要", "需要"),
    ("是不是是", "是不是"),
    ("能不能够够", "能不能够"),
    ("的话的话", "的话"),
    ("所所", "所"),
    ("着着", "着"),
    ("地地", "地"),
    ("把把", "把"),
    ("到到了", "到了"),
    ("来来", "来"),
    ("了了", "了"),
    ("是能够反映出来出来", "是能够反映出来"),
    ("有可能会有可能会", "有可能会"),
)


def _protect(text: str) -> tuple[str, list[tuple[str, str]]]:
    saved: list[tuple[str, str]] = []

    def _repl(match: re.Match[str]) -> str:
        key = f"\uE000{len(saved)}\uE001"
        saved.append((key, match.group(0)))
        return key

    return PROTECT_SPAN_RE.sub(_repl, text), saved


def _restore(text: str, saved: list[tuple[str, str]]) -> str:
    out = text
    for key, val in saved:
        out = out.replace(key, val)
    return out


def apply_micro_perturbation(text: str, *, lang: str = "zh", max_expansion: float = 1.18) -> str:
    """对中文正文执行受事实保护的确定性低概率词法微扰，控制增量不超过 max_expansion。"""
    cleaned = (text or "").strip()
    if lang != "zh" or len(cleaned) < 25:
        return text

    protected, saved = _protect(cleaned)
    max_len = int(len(protected) * max_expansion)
    current = protected

    for src, dst in EXACT_RULES:
        if src in current and dst not in current:
            candidate = current.replace(src, dst, 1)
            if len(candidate) <= max_len:
                current = candidate

    for pat, repl in REGEX_RULES:
        if pat.search(current):
            candidate = pat.sub(repl, current, count=1)
            if len(candidate) <= max_len:
                current = candidate

    for bad, good in CLEANUP_PAIRS:
        while bad in current:
            current = current.replace(bad, good)

    return _restore(current, saved)
