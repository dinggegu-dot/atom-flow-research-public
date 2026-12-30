"""新收录文本的解码与分段。已冻结的原文和段落从旧回执原样读取。"""
import re

from .evidence_quality import excerpt, quantity_cut


PARTITION_BUDGET = 50_000
PART_OVERHEAD = 40
MAX_PART_CHARS = PARTITION_BUDGET - PART_OVERHEAD
CONTEXT_RESERVE = 1024
CONTINUATION_GUIDE = (
    "source_context 是同一材料相邻片段的定位和口径提示，只用于辨认表头、单位和上下文。"
    "只能引用本段 text 中确实存在的连续原文。不能把相邻文字或重复表头当成新增的样本或证据。"
    "表头不全或指向不清时请保留不确定性。"
)
# 末项只在极端长行没有句读时使用，保留小数、正负号和单位。
_BOUNDARY = re.compile(r"[\s。！？；，、!?;]|[^\d.,，．+＋\-−%％‰±≤≥<>=~～](?=[^\d.,，．+＋\-−%％‰±≤≥<>=~～])")


def decode_text(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    else:
        encodings = ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            return data.decode(encoding), []
        except UnicodeError:
            continue
    return data.decode(encodings[0], errors="replace"), ["部分字节无法解码，替代字符附近的原文需要核对"]


def _cuts(text):
    start = 0
    target = MAX_PART_CHARS - CONTEXT_RESERVE
    while len(text) - start > target:
        # 给小标题留出位置。均分最后几段，避免只剩几个字也要单独研读和校读。
        remaining = len(text) - start
        count = (remaining + target - 1) // target
        stop = start + (remaining + count - 1) // count
        lower = start + (stop - start) * 3 // 4
        for marks in ("\n", "。！？；!?;", "，、"):
            end = max(text.rfind(mark, lower, stop) for mark in marks) + 1
            if end and not (text[end - 1] == "，" and text[end - 2].isdecimal() and text[end].isdecimal()):
                break
        else:
            # 只查切口附近。异常的无分隔长串仍需保证每个分区都能研读。
            end = max((m.end() for m in _BOUNDARY.finditer(text, stop - 256, stop)), default=stop)
        end = quantity_cut(text, end)
        if text[end - 1:end + 1] == "\r\n":
            end -= 1
        yield start, end
        start = end
    yield start, len(text)


def split_long_parts(parts):
    """新原文优先按行或句拆分，记录半开字符区间。拼接后须逐字还原提取结果。"""
    result = []
    for index, part in enumerate(parts, 1):
        text = part["text"]
        if len(text) <= MAX_PART_CHARS:
            result.append(part)
            continue
        cuts = list(_cuts(text))
        for fragment, (start, end) in enumerate(cuts, 1):
            locator = dict(part["locator"], source_part=index, fragment=fragment, fragments=len(cuts),
                           source_start=start, source_end=end, context_version=1)
            if type(locator.get("offset")) is int:
                locator["offset"] += start
            if fragment > 1:
                # 表格的完整合并格索引只保留在该表首段。
                locator.pop("spans", None)
            result.append(dict(part, text=text[start:end], locator=locator))
    return result


def _header(table):
    """表题可能占一行。保留表头的列分隔，不能在数值行里猜列名。"""
    sample = table[:2048].splitlines()
    for index, line in enumerate(sample[:6]):
        if index and "|" in line and re.fullmatch(r"[\s:|\-]+", line):
            return "\n".join(sample[:index])
    return ""


def context_for(parts, number):
    part = parts[number - 1]
    loc = part.get("locator", {})
    if loc.get("context_version") != 1:
        return None
    first = number - loc["fragment"] + 1
    context = {"first_number": first, "fragment": loc["fragment"], "fragments": loc["fragments"],
               "source_start": loc["source_start"], "source_end": loc["source_end"]}
    for key in ("page", "slide", "table", "html_table"):
        if loc.get(key) is not None:
            context[key] = loc[key]
    if part["kind"] == "table":
        raw = _header(parts[first - 1]["text"])
        if raw:
            context["table_header"] = excerpt(raw, 480)
        if not raw or len(raw) > 480:
            context["incomplete_header"] = True
    if number > first:
        previous = " ".join(parts[number - 2]["text"].split())
        context["before"] = excerpt(previous, 96, start=max(0, len(previous) - 96))
    if loc["fragment"] < loc["fragments"]:
        context["after"] = excerpt(parts[number]["text"], 96)
    return context


def part_cost(part):
    continuation = part.get("locator", {}).get("context_version") == 1 or "source_context" in part
    return len(part["text"]) + PART_OVERHEAD + (CONTEXT_RESERVE if continuation else 0)
