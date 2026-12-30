"""跨篇事实身份与篇内数字校验。只在原文有明确依据时阻止自动签发。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
import re
import unicodedata


# 引文定位要保留字符偏移。全半角转换必须等长，不能在这里对全文做 NFKC。
_ASCII = str.maketrans("０１２３４５６７８９．，＋－％＜＞＝～／−﹣﹢", "0123456789.,+-%<>=~/--+")
_MARKS = str.maketrans({"−": "-", "–": "-", "—": "-", "﹣": "-", "〜": "~"})
# 明确列出单位，避免把版本号、产品代号和标题序号当作缺失数据。
_UNITS = (
    "个百分点", "万亿元", "亿美元", "万美元", "亿元", "万元", "美元", "人民币", "基点",
    "亿", "万", "元", "%", "‰", "台", "套", "条", "家", "倍", "吨", "公里", "千瓦时",
    "GWh", "MWh", "kWh", "GW", "MW", "kW", "TB", "GB", "MB", "nm", "bps", "bp",
)
_MULTIPLIERS = {"万亿": 12, "千万": 7, "百万": 6, "十万": 5, "亿": 8, "万": 4, "千": 3, "百": 2}
_MEASURES = "千瓦时|千瓦|千克|平方米|立方米|公里|台|套|条|家|辆|吨|股|片|件|个|户|人"
# “个百分点”先于“个”，带倍数的计量单位先于单独的“万、亿”。
_COMPOUND = rf"(?:{'|'.join(_MULTIPLIERS)})\s*(?:{_MEASURES})"
_UNIT = "|".join((_COMPOUND, *map(re.escape, _UNITS), _MEASURES))
_NUMBER_PREFIX = (
    r"(?P<op><=|>=|[<>≤≥≈])?(?(op)\s*)(?P<sign>[+±-])?(?(sign)\s*)"
    r"(?P<number>\d{1,3}(?:,\d{3})+(?!\d)|\d+)(?P<decimal>\.\d+)?"
)
_NUMBER = re.compile(_NUMBER_PREFIX + rf"(?P<unit>\s*(?:{_UNIT}))?")
# 逐字引文的切点还要保留复合单位与上标。识别切点不等于支持该数量的换算。
_SUPERSCRIPT = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾"
_UNIT_ENDINGS = frozenset("".join(_UNITS) + _MEASURES + _SUPERSCRIPT + "千百.,，．")
_QUANTITY = re.compile(
    _NUMBER_PREFIX + rf"[{_SUPERSCRIPT}]*(?:\s*(?:{_UNIT})(?:\s*/\s*(?:{_MEASURES}))?)?"
)
_UP = re.compile(r"(?:上升|增长|增加|增幅为|提高|上调|上涨|提升|涨幅为|升幅为|上行)(?:了|约|近)?\s*$")
_DOWN = re.compile(r"(?:下降|降低|减少|降幅为|下调|下跌|下滑|跌幅为|下行)(?:了|约|近)?\s*$")
_NEGATED = re.compile(r"(?:没有|并非|并未|不再|未|非|不)$")


def valid_date(value):
    if value == "":
        return True
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value):
        return False
    try:
        date.fromisoformat(value + {4: "-01-01", 7: "-01", 10: ""}[len(value)])
    except ValueError:
        return False
    return True


def fact_key(text: str) -> str:
    """检索可忽略标点，事实的身份必须区分方向、量纲、分数、区间与小数点。"""
    # 先区分指数和下标，再做全半角归一化，以免把 10² 合成 102。
    text = re.sub(r"[⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾]+", lambda m: "上标" + m[0] + "止", text)
    text = re.sub(r"[₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎]+", lambda m: "下标" + m[0] + "止", text)
    text = unicodedata.normalize("NFKC", text).casefold().translate(_MARKS)
    if not any(c.isdecimal() for c in text):
        return "".join(c for c in text if c.isalnum())
    text = text.replace("≤", "<=").replace("≥", ">=")
    # 用数字专属前缀避开历史“去掉所有符号”的 ID。重放按完整证据比对并沿用旧 ID。
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    text = re.sub(r"(?<=\d)\s+(?=\d)", "·", text)
    text = re.sub(r"\.(?!\d)|:(?!\d)", "", text)
    return "n:" + "".join(c for c in text if c.isalnum() or c in "+-±%‰/><=≈~$¥€£×÷:·.")


def _token(match: re.Match) -> str:
    return "".join(match[0].split()).replace(",", "").replace("≤", "<=").replace("≥", ">=")[:64]


def _numbers(text: str):
    return _NUMBER.finditer(text.translate(_ASCII))


def _quantities(text: str):
    return _QUANTITY.finditer(text.translate(_ASCII))


def quantity_cut(text: str, offset: int) -> int:
    """切点落在数量中时退到数量前。只扫描切点附近，不再次处理整段。"""
    start = max(0, offset - 256)
    local = offset - start
    for match in _quantities(text[start:offset + 256]):
        if match.start() >= local:
            break
        if match.end() > local:
            return start + match.start()
    return offset


def whole_quote(source: str, quote: str) -> bool:
    """输入已按签发合同折叠空白。任一连续命中有完整数字边界即可。"""
    first = source.find(quote)
    if not quote or first < 0:
        return False
    if quote == source or not any(c.isdecimal() or c in _SUPERSCRIPT for c in quote):
        return True
    # 切点都在普通文字处时，不必解析整段。只标记可能被切开的数字，内存与段长成正比。
    if (not quote[0].isdecimal() and quote[0] not in "+-±−－＋.．" + _SUPERSCRIPT
            and not quote[-1].isdecimal() and quote[-1] not in _UNIT_ENDINGS):
        return True
    boundaries = bytearray(len(source) + 1)
    for m in _quantities(source):
        left = m.start()
        # 日期、编号和区间中的连接号不作为末项的负号。
        if m["sign"] == "-" and left and (source[left-1].isascii() and source[left-1].isalnum()
                                         or source[left-1] in "%％‰"):
            left = m.start("number")
        boundaries[left + 1:m.end()] = b"\x01" * (m.end() - left - 1)
    while first >= 0:
        if not boundaries[first] and not boundaries[first + len(quote)]:
            return True
        first = source.find(quote, first + 1)
    return False


_STOP = re.compile(r"[。；！？!?;]|\.(?=\s|$)")


def _focus_span(source, focus, limit):
    focus = " ".join(focus.split())
    if not focus:
        return None
    start = source.find(focus)
    if start >= 0 and len(focus) <= limit:
        return start, start + len(focus)
    tokens = {_token(m) for m in _numbers(focus) if m["unit"]}
    if tokens:
        for match in _numbers(source):
            if match["unit"] and _token(match) in tokens:
                return match.span()
    return None


def excerpt(text: str, limit: int, *, focus="", start=0) -> str:
    """只返回连续原句或片段。不拼接首尾，不把截断标记写入引文，不切断数量。"""
    source = " ".join(text.split())
    if len(source) <= limit:
        return source
    focus_span = _focus_span(source, focus, limit)
    if focus_span:
        left, right = focus_span
        first = max((m.end() for m in _STOP.finditer(source, max(0, left - limit), left)), default=0)
        last = next((m.end() for m in _STOP.finditer(source, left) if m.end() >= right), len(source))
        if 4 <= last - first <= limit:
            return source[first:last].strip()
        start = (left + right - limit) // 2
    start = min(max(0, start), len(source) - limit)
    end = start + limit
    # 较短的开头预览优先在完整句末停下。
    if not focus_span and start == 0:
        end = max((m.end() for m in _STOP.finditer(source, limit // 2, limit + 1) if m.end() <= limit),
                  default=end)
    for match in _quantities(source):
        if match.start() >= end:
            break
        if match.start() < start < match.end():
            start = match.end()
        if match.start() < end < match.end():
            end = match.start()
    return source[start:end].strip()


def hit_excerpt(text: str, folded: str, offset: int) -> str:
    """从大小写折叠后的命中位置回到原字，保留换行，不把边界的半个数字当作摘录。"""
    if len(text) != len(folded):
        seen = 0
        for index, char in enumerate(text):
            seen += len(char.casefold())
            if seen > offset:
                offset = index
                break
    start, end = max(0, offset - 40), min(len(text), offset + 160)
    if not start and end == len(text):
        return text
    for match in _quantities(text):
        if match.start() >= end:
            break
        left, right = match.span()
        if left < start < right or left < end < right:
            if left <= offset < right:
                # 命中数量本身时取完整数量，超长编号只提供原文定位。
                return text[left:right] if right - left <= 200 else ""
            if right <= offset:
                start = right
            else:
                end = left
    return text[start:end]


def _direction(match: re.Match) -> int:
    if match["op"] or match["sign"] == "±":
        return 0
    if match["sign"]:
        if re.search(r"[\da-zA-Z%‰~]$", match.string[max(0, match.start()-8):match.start()].rstrip()):
            return 0
        return 1 if match["sign"] == "+" else -1
    before = match.string[max(0, match.start() - 12):match.start()]
    for pattern, sign in ((_UP, 1), (_DOWN, -1)):
        hit = pattern.search(before)
        if hit and not _NEGATED.search(before[:hit.start()]):
            return sign
    return 0


# 等值写法用于发现歧义，换算结果自身不作确证。只平移十进制小数点，不引入浮点误差。
_SCALES = {
    "万亿元": ("元", 12), "亿元": ("元", 8), "万元": ("元", 4),
    "亿美元": ("美元", 8), "万美元": ("美元", 4),
    "亿": ("个", 8), "万": ("个", 4),
    "GW": ("kW", 6), "MW": ("kW", 3), "GWh": ("kWh", 6), "MWh": ("kWh", 3),
    "‰": ("%", -1), "个百分点": ("%", 0), "基点": ("%", -2),
    "bp": ("%", -2), "bps": ("%", -2),
}
for multiplier, exponent in _MULTIPLIERS.items():
    for measure in _MEASURES.split("|"):
        _SCALES[multiplier + measure] = measure, exponent
_VERBAL = re.compile(rf"(?:百分之|千分之|万分之)|[零一二三四五六七八九十两百千万亿点]{{1,20}}\s*({_UNIT})")


def _amount(match: re.Match):
    unit = "".join(match["unit"].split())
    unit, shift = _SCALES.get(unit, (unit, 0))
    integer = match["number"].replace(",", "")
    fraction = (match["decimal"] or "")[1:]
    digits = (integer + fraction).lstrip("0")
    base = digits.rstrip("0")
    return unit, base, shift - len(fraction) + len(digits) - len(base) if base else 0


def _alternate_units(text):
    for match in _VERBAL.finditer(text):
        unit = match[1] or "%"
        yield _SCALES.get(unit, (unit,))[0]


def _metric(match):
    lead = match.string[max(0, match.start() - 36):match.start()]
    clause = re.split(r"[，,；;。！!?？\n]", lead)[-1]
    clause = re.sub(r"(?:变动|变化|变为|增长|上升|增加|上涨|上调|提高|提升|下跌|下降|下滑|下调|降低|减少)"
                    r"(?:率|幅度)?(?:为|了|约|近)?\s*$", "", clause)
    return "".join(c for c in clause if c.isalnum())


def _signed_values(text):
    amounts, metrics = defaultdict(set), defaultdict(set)
    for match in _numbers(text):
        if match["unit"]:
            amount, direction, metric = _amount(match), _direction(match), _metric(match)
            amounts[amount].add((direction, metric))
            if metric:
                metrics[amount[0], metric].add(direction)
    return amounts, metrics


def opposing_values(first, second):
    """同口径指标的方向相反时，即使报告的幅度不同，也不能当作佐证。"""
    left, left_metrics = _signed_values(first)
    right, right_metrics = _signed_values(second)
    for key in left_metrics.keys() & right_metrics.keys():
        if (left_metrics[key], right_metrics[key]) in (({1}, {-1}), ({-1}, {1})):
            return True
    # 短表述可能没有重复指标名。这时仍要求数量和量纲相同、方向各自唯一。
    for amount in left.keys() & right.keys():
        if len(left[amount]) != 1 or len(right[amount]) != 1:
            continue
        (a, first_metric), = left[amount]
        (b, second_metric), = right[amount]
        if a and a == -b and not (first_metric or second_metric):
            return True
    return False


_DATES = re.compile(
    r"(?<!\d)((?:19|20)\d{2})(?:年(?:(\d{1,2})月(?:(\d{1,2})[日号])?)?|-(\d{2})(?:-(\d{2}))?)"
)
_COMPLETION = re.compile(
    r"(?:已(?:经|于)?[^，。；！？]{0,14}|正式|实际|全面)(?:投产|量产|交付|投运|上线|投用|完工|达产|落地|签约|完成|获批|试点|试产|部署|验证)"
)
_LIMITED = re.compile(r"(?<!不)仅|只限|只有|只覆盖|只含|只在|暂限|单一|试验组")
_WIDE_SCOPE = re.compile(r"(?:两|[二三四五六七八九十多]|[2-9]|\d{2,})条(?:生产|产)?线|全线|全厂|全行业|全覆盖")
_ALL_ITEMS = re.compile(r"全部|所有|全面|均已|都已")
_GROUP = re.compile(r"(?:[一二三四五六七八九十\d]+号(?:生产|产)?线|试验组|实验组|样本组|\d+\s*(?:台|套|家|组|个))")
_EXCLUDED = re.compile(r"(?:不代表|并非|不意味着|不等于|未覆盖|不含|不涉及|尚未|能否|是否)\s*$")
_PENDING = re.compile(r"预计|可能|或将|尚未|计划|拟于|有望|预期|若|假如|能否|待核|仍需|不等于|并非|未能")
_LINE = re.compile(r"(?<![〇零一二三四五六七八九十百\d])([〇零一二三四五六七八九十\d]{1,3})\s*号\s*(?:生产|产)?线")
_DIGITS = str.maketrans("〇零一二三四五六七八九", "00123456789")


def _named_lines(text):
    """只比较明确指明的生产线编号。排除对象不构成对该对象的正面陈述。"""
    lines = set()
    for match in _LINE.finditer(text.translate(_ASCII)):
        before, after = text[:match.start()], text[match.end():].lstrip()
        if (_EXCLUDED.search(before) or after.startswith(("无关", "除外", "不在范围", "未纳入"))
                or re.search(r"(?:排除|不包括|除去)\s*$", before)):
            continue
        number = match[1].translate(_DIGITS)
        if re.fullmatch(r"\d?十\d?", number):
            tens, ones = number.split("十")
            number = (tens or "1") + (ones or "0")
        if number.isdecimal():
            lines.add(int(number))
    return lines


def _dates(text):
    for y, m, d, iso_m, iso_d in _DATES.findall(text.translate(_ASCII)):
        yield tuple(int(value) for value in (y, m or iso_m, d or iso_d) if value)


def _compatible_date(a, b):
    precision = min(len(a), len(b))
    return a[:precision] == b[:precision]


_MILESTONE = re.compile(r"投产|量产|交付|投运|上线|投用|完工|达产|落地|签约|获批|试点|试产|部署")
_AT_EVENT = re.compile(r"\s*(?:已(?:经)?|才|方可|将|正式|首次|完成|开始|实现|进入|有望|预计|启动|批量|全面|\s){0,5}$")


def _milestone(event):
    text = event.get("claim", "").translate(_ASCII)
    marks = list(_MILESTONE.finditer(text))
    if len(marks) != 1:
        return None
    mark = marks[0]
    prefix = text[:mark.start()]
    clause = re.split(r"[。！？；]", prefix)[-1]
    future = event.get("kind") == "预期" or bool(_PENDING.search(clause))
    occurred = not future and bool(_COMPLETION.search(clause + mark[0]))
    # 报告日、复核日不等于事件日。仅取直接修饰同一个动作的时间。
    dates = [next(_dates(d[0])) for d in _DATES.finditer(clause) if _AT_EVENT.fullmatch(clause[d.end():])]
    return mark[0], future, occurred, dates[0] if len(dates) == 1 else ()


def conflicting_milestone(first, second):
    """同一动作的相反状态、冲突日期不能当作佐证或转载。多动作句交独立校读。"""
    left, right = _milestone(first), _milestone(second)
    if not left or not right or left[0] != right[0]:
        return False
    if left[1] and right[2] or left[2] and right[1]:
        return True
    return bool(left[3] and right[3] and not _compatible_date(left[3], right[3]))


def _wider_scope(judgment, headline):
    """预计与否不能改变样本范围。组内的「全部」也不必然指整个厂区。"""
    if not _LIMITED.search(judgment):
        return False
    lines = _named_lines(judgment)
    if lines and _named_lines(headline) - lines:
        return True
    for pattern in (_WIDE_SCOPE, _ALL_ITEMS):
        for match in pattern.finditer(headline):
            if _EXCLUDED.search(headline[:match.start()]) or match[0] in judgment:
                continue
            if pattern is _ALL_ITEMS:
                if _ALL_ITEMS.search(judgment):
                    continue
                groups = set(_GROUP.findall(headline))
                if groups and groups.issubset(_GROUP.findall(judgment)):
                    continue
            return True
    return False


def display_mismatch(event, record):
    """卡面可以简写。只拦截与签发口径明确冲突的日期、状态和同指标方向。"""
    judgment = record["judgment"]
    headline = event.get("headline", "")
    if headline and headline != judgment:
        dates = set(_dates(judgment)) | set(_dates(record.get("event_date", "")))
        for stamp in _dates(headline):
            if dates and not any(_compatible_date(stamp, source) for source in dates):
                return "viewpoint_headline_mismatch"
        if _wider_scope(judgment, headline):
            return "viewpoint_headline_mismatch"
        if (record["kind"] in {"forecast", "uncertainty"} or record.get("stage") in {"意向", "试点", "样件"}):
            if (_COMPLETION.search(headline) and not _PENDING.search(headline)
                    and not (_COMPLETION.search(judgment) and not _PENDING.search(judgment))):
                return "viewpoint_headline_mismatch"
    for field in ("headline", "context", "estimate"):
        text = event.get(field, "")
        if text and text != judgment and opposing_values(judgment, text):
            return f"viewpoint_{field}_mismatch"
    return None


def _fields(group):
    yield "title", group["title"]
    yield "summary", group["summary"]
    yield "argument", group["argument"]
    for vp in group.get("viewpoints", ()):
        yield "judgment", vp["judgment"]
        yield from (("grounds", text) for text in vp["grounds"])
        yield from (("conditions", text) for text in vp["conditions"])


def audit_numbers(groups, items):
    """单次提取数值供提示与返工使用。遗漏或换算只提示，不推测语义和计算方法。"""
    sources = {item["n"]: " ".join(item["text"].split()) for item in items}
    hints, issues = [], []
    for group in groups:
        start = group["start"]
        seen = {}
        signed = defaultdict(set)
        ambiguous = set()
        quantities = defaultdict(set)
        for n in range(start, group["end"] + 1):
            source_text = sources.get(n, "")
            ambiguous.update(_alternate_units(source_text))
            for match in _numbers(source_text):
                if not match["unit"]:
                    continue
                token = _token(match)
                seen.setdefault(token, n)
                # 只以原文显式正负号为判据。区间、日期与带条件的不等式只供校读。
                direction = _direction(match) if match["sign"] else 0
                amount = _amount(match)
                quantities[amount[0]].add(amount)
                metric = _metric(match) if direction else ""
                signed[amount].add((direction, n, token, match["unit"].strip(), metric))
        present, conflicts = {}, set()
        for field, text in _fields(group):
            for match in _numbers(text):
                if not match["unit"]:
                    continue
                token = _token(match)
                present[token] = None
                direction = _direction(match)
                if not direction:
                    continue
                amount = _amount(match)
                candidates = signed.get(amount, ())
                # 同组有多个同量纲数值时，另一个主体可能按前后值推算出相同变化幅度。
                # 只有指标也一致时才硬性退回，其余仍给独立校读者核对。
                # 另一对象的「上期的 1.08 倍」也可能是增长 8% 的来源。
                # 涉及倍数与百分比的换算时，必须匹配指标才能硬性退回。
                ratio = amount[0] == "%" and ("倍" in quantities or "倍" in ambiguous)
                unique = len(quantities[amount[0]]) == 1 and not ratio
                metric = _metric(match)
                if (candidates and amount[0] not in ambiguous and amount not in conflicts
                        and all(d == -direction and unit == match["unit"].strip()
                                and (unique or metric and metric == label)
                                for d, _, _, unit, label in candidates)):
                    _, n, original, _, _ = min(candidates)
                    conflicts.add(amount)
                    issues.append({"start": start, "source": n, "kind": "unsupported",
                                   "detail": f"{field} 的数值方向与第 {n} 段的 {original} 相反，请核对符号和口径。"})
        for vp in group.get("viewpoints", ()):
            # 已签发的历史回执沿用原合同，仅对要签发的新稿提出日期问题。
            if not valid_date(vp.get("event_date", "").strip()):
                n = vp["evidence"][0]["number"]
                issues.append({"start": start, "source": n, "kind": "unsupported",
                               "detail": f"第 {n} 段对应的事件日期不存在。请按原文核对，无法确认时留空。"})
            for citation in vp["evidence"]:
                n = citation["number"]
                quote = " ".join(citation["quote"].split())
                source = sources.get(n, "")
                if quote and quote in source and not whole_quote(source, quote):
                    issues.append({"start": start, "source": n, "kind": "unsupported",
                                   "detail": f"第 {n} 段引文截断了数字、符号或单位。请引用完整数值及其上下文。"})
        missing = [token for token in seen if token not in present]
        extra = [token for token in present if token not in seen]
        if (missing or extra) and len(hints) < 32:
            hint = {"start": start, "source_numbers_missing_from_card": missing[:6]}
            if extra:
                hint["card_numbers_to_verify"] = extra[:6]
            hints.append(hint)
    return hints, issues
