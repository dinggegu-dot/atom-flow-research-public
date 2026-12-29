"""新收录文本的解码与分段。已冻结的原文和段落从旧回执原样读取。"""
import re


PARTITION_BUDGET = 50_000
PART_OVERHEAD = 40
MAX_PART_CHARS = PARTITION_BUDGET - PART_OVERHEAD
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
    while len(text) - start > MAX_PART_CHARS:
        # 给小标题留出位置。均分最后几段，避免只剩几个字也要单独研读和校读。
        remaining = len(text) - start
        target = MAX_PART_CHARS - 1024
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
                           source_start=start, source_end=end)
            if type(locator.get("offset")) is int:
                locator["offset"] += start
            if fragment > 1:
                # 表格的完整合并格索引只保留在该表首段。
                locator.pop("spans", None)
            result.append(dict(part, text=text[start:end], locator=locator))
    return result
