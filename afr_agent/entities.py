"""研究领域常见中英文实体与简称归一，用于跨篇召回与知识检索增强。"""

ALIAS_GROUPS = (
    ("英伟达", "nvidia", "nvda"),
    ("台积电", "tsmc"),
    ("长鑫", "长鑫存储", "cxmt"),
    ("长江存储", "ymtc"),
    ("海力士", "sk海力士", "sk hynix", "hynix"),
    ("三星", "三星电子", "samsung"),
    ("美光", "micron"),
    ("中芯", "中芯国际", "smic"),
    ("阿斯麦", "asml", "光刻机"),
    ("博通", "broadcom", "avgo"),
    ("超威", "amd"),
    ("英特尔", "intel"),
    ("华为", "huawei", "昇腾", "ascend"),
    ("字节", "字节跳动", "bytedance", "豆包"),
    ("腾讯", "tencent"),
    ("阿里", "阿里巴巴", "alibaba", "通义"),
    ("百度", "baidu"),
    ("谷歌", "google", "gemini"),
    ("微软", "microsoft"),
    ("苹果", "apple"),
    ("亚马逊", "amazon", "aws"),
    ("特斯拉", "tesla", "optimus"),
    ("宇树", "宇树科技", "unitree"),
    ("人形机器人", "具身智能", "具身ai", "物理ai", "physical ai", "embodied ai", "humanoid"),
    ("行星滚柱丝杠", "滚柱丝杠", "丝杠"),
    ("灵巧手", "dexterous hand"),
    ("六维力传感器", "六维力", "力传感器"),
    ("固态电池", "全固态电池", "半固态电池"),
    ("地下管网", "综合管廊", "城市管网"),
    ("先进封装", "cowos", "cowos-l", "cowos-s"),
    ("高带宽内存", "hbm", "hbm3", "hbm3e", "hbm4"),
    ("大模型", "llm", "大语言模型"),
    ("算力", "ai芯片", "gpu", "asic"),
    ("美联储", "fed", "federal reserve"),
    ("央行", "pboc", "人民银行"),
    ("宁德时代", "catl"),
    ("比亚迪", "byd"),
    ("openai", "chatgpt"),
    ("anthropic", "claude"),
)

_TOKEN_TO_GROUP = {}
for _index, _group in enumerate(ALIAS_GROUPS):
    _folded = tuple(term.casefold() for term in _group)
    for _term in _folded:
        _TOKEN_TO_GROUP.setdefault(_term, set()).update(_folded)


_CJK_ALIASES = tuple(
    (term, group)
    for term, group in _TOKEN_TO_GROUP.items()
    if any("\u4e00" <= ch <= "\u9fff" for ch in term)
)


def synonyms_for(term):
    """返回单个检索词对应的全部等价别名（含自身，均小写化）。"""
    folded = term.casefold().strip()
    if not folded:
        return frozenset()
    related = set(_TOKEN_TO_GROUP.get(folded, (folded,)))
    related.add(folded)
    return frozenset(related)


def expand_terms(terms):
    """将词项集合扩展包含等价中英文实体别名，支持中文复合短语中的实体识别。"""
    expanded = set()
    for term in terms:
        if not isinstance(term, str):
            continue
        folded = term.casefold().strip()
        if not folded:
            continue
        expanded.add(folded)
        if folded in _TOKEN_TO_GROUP:
            expanded.update(_TOKEN_TO_GROUP[folded])
        if any("\u4e00" <= ch <= "\u9fff" for ch in folded):
            for alias, group in _CJK_ALIASES:
                if alias in folded:
                    expanded.update(group)
    return expanded


def query_groups(query):
    """把查询字符串拆分为带别名备选的词组列表，每组命中任一别名即视为该词命中。"""
    words = [word for word in (query or "").casefold().split() if word]
    return [synonyms_for(word) for word in words]


def matches_query(haystack_folded, groups):
    """检查折叠后的文本是否满足全部查询词组（每组命中任一别名）。"""
    return bool(groups) and all(any(alias in haystack_folded for alias in group) for group in groups)
