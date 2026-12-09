"""研究领域常见中英文实体、动态共享词表与简称归一，用于跨篇召回、A股映射与知识检索增强。"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import threading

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

_BASE_TOKEN_TO_GROUP: dict[str, set[str]] = {}
for _group in ALIAS_GROUPS:
    _folded = tuple(term.casefold() for term in _group)
    for _term in _folded:
        _BASE_TOKEN_TO_GROUP.setdefault(_term, set()).update(_folded)

_BASE_CJK_ALIASES = tuple(
    (term, frozenset(group))
    for term, group in _BASE_TOKEN_TO_GROUP.items()
    if any("\u4e00" <= ch <= "\u9fff" for ch in term)
)

# 兼容既有调用方直接访问模块级 _TOKEN_TO_GROUP / _CJK_ALIASES
_TOKEN_TO_GROUP = {k: set(v) for k, v in _BASE_TOKEN_TO_GROUP.items()}
_CJK_ALIASES = _BASE_CJK_ALIASES


@dataclass(frozen=True)
class _TaxonomySnapshot:
    sig: tuple
    path: Path
    data: dict | None
    token_to_group: dict[str, frozenset[str]]
    cjk_aliases: tuple[tuple[str, frozenset[str]], ...]
    stock_name_to_code: dict[str, str]
    code_to_stock_name: dict[str, str]
    stock_names_sorted: tuple[str, ...]
    sector_keywords: tuple[tuple[str, tuple[str, ...]], ...]


_TAXONOMY_LOCK = threading.Lock()
_TAXONOMY_SNAPSHOTS: dict[str, _TaxonomySnapshot] = {}

_TS_CODE_RE = re.compile(r"\b([036]\d{5}\.(?:SH|SZ|BJ))\b", re.IGNORECASE)


def shared_taxonomy_path(explicit: Path | str | None = None) -> Path:
    """定位 AFR 与下游金融研究中枢共享的只读脱敏词表路径（绝不落入 Vault 或投放目录）。"""
    if explicit is not None:
        return Path(explicit).expanduser()
    env = os.environ.get("AFR_SHARED_TAXONOMY_PATH", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / "Library" / "Application Support" / "AFR" / "Production" / "shared-taxonomy.json"


def _build_dynamic_tables(data: dict | None):
    token_to_group: dict[str, set[str]] = {k: set(v) for k, v in _BASE_TOKEN_TO_GROUP.items()}
    stock_map: dict[str, str] = {}
    code_map: dict[str, str] = {}
    sector_keywords: list[tuple[str, tuple[str, ...]]] = []

    if isinstance(data, dict):
        for raw_group in data.get("alias_groups") or ():
            if not isinstance(raw_group, (list, tuple)):
                continue
            folded = tuple(
                str(t).strip().casefold()
                for t in raw_group
                if isinstance(t, str) and len(t.strip()) >= 2
            )
            if len(folded) >= 2:
                for term in folded:
                    token_to_group.setdefault(term, set()).update(folded)

        seen_sec: set[str] = set()
        for sec in data.get("sectors") or ():
            if not isinstance(sec, dict):
                continue
            name = str(sec.get("name") or "").strip()
            kws = tuple(
                dict.fromkeys(
                    str(k).strip()
                    for k in (sec.get("keywords") or ())
                    if isinstance(k, str) and len(k.strip()) >= 2
                )
            )
            if name and kws and name not in seen_sec:
                seen_sec.add(name)
                sector_keywords.append((name, kws))
            if name and len(kws) >= 1:
                sec_cluster = tuple(
                    dict.fromkeys(x.casefold() for x in (name, *kws[:6]) if len(x) >= 2)
                )
                if len(sec_cluster) >= 2:
                    token_to_group.setdefault(name.casefold(), set()).update(sec_cluster)

        for arch in data.get("archetypes") or ():
            if not isinstance(arch, dict):
                continue
            label = str(arch.get("short_label") or arch.get("label") or "").strip()
            kws = tuple(
                dict.fromkeys(
                    str(k).strip()
                    for k in (arch.get("keywords") or ())
                    if isinstance(k, str) and len(k.strip()) >= 2
                )
            )
            if label and kws and label not in seen_sec:
                seen_sec.add(label)
                sector_keywords.append((label, kws))

        raw_stocks = data.get("stock_name_to_code")
        if isinstance(raw_stocks, dict):
            for name, code in raw_stocks.items():
                if not isinstance(name, str) or not isinstance(code, str):
                    continue
                nm = name.strip()
                cd = code.strip().upper()
                if len(nm) >= 2 and _TS_CODE_RE.fullmatch(cd):
                    stock_map[nm] = cd
                    code_map[cd] = nm

    frozen_t2g = {k: frozenset(v) for k, v in token_to_group.items()}
    cjk_aliases = tuple(
        (term, group)
        for term, group in frozen_t2g.items()
        if any("\u4e00" <= ch <= "\u9fff" for ch in term) and len(term) >= 2
    )
    # 过滤单字或常见泛称，仅保留长度 >= 3 的中文简称，避免短简称误匹配正文
    stock_names_sorted = tuple(
        sorted((nm for nm in stock_map if len(nm) >= 3), key=len, reverse=True)
    )
    return frozen_t2g, cjk_aliases, stock_map, code_map, stock_names_sorted, tuple(sector_keywords)


def _load_snapshot(path: Path | str | None = None, *, force: bool = False) -> _TaxonomySnapshot:
    """按解析后路径独立缓存不可变快照（线程安全，显式 path= 不会污染默认缓存）。"""
    target = shared_taxonomy_path(path).resolve(strict=False)
    cache_key = str(target)
    try:
        st = target.stat()
        sig = (cache_key, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (cache_key, None, None)

    with _TAXONOMY_LOCK:
        cached = _TAXONOMY_SNAPSHOTS.get(cache_key)
        if not force and cached is not None and cached.sig == sig:
            return cached
        data = None
        if sig[1] is not None and (sig[2] or 0) <= 8 * 1024 * 1024:
            try:
                parsed = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    data = parsed
            except (OSError, ValueError):
                data = None
        t2g, cjk, smap, cmap, snames, skws = _build_dynamic_tables(data)
        snap = _TaxonomySnapshot(
            sig=sig,
            path=target,
            data=data,
            token_to_group=t2g,
            cjk_aliases=cjk,
            stock_name_to_code=smap,
            code_to_stock_name=cmap,
            stock_names_sorted=snames,
            sector_keywords=skws,
        )
        # 控制多路径缓存体积，避免测试或临时路径无限增长
        if len(_TAXONOMY_SNAPSHOTS) >= 16 and cache_key not in _TAXONOMY_SNAPSHOTS:
            _TAXONOMY_SNAPSHOTS.clear()
        _TAXONOMY_SNAPSHOTS[cache_key] = snap
        return snap


def load_shared_taxonomy(path: Path | str | None = None, *, force: bool = False) -> dict | None:
    """按文件 mtime+size 轻量热加载 shared-taxonomy.json；缺失或损坏时静默回退内置词表。"""
    return _load_snapshot(path, force=force).data


def _current_tables():
    snap = _load_snapshot()
    return snap.token_to_group, snap.cjk_aliases


def shared_sector_keywords(path: Path | str | None = None) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """返回共享词表中的动态板块/原型关键词列表（供轮动与主张主题分类复用）。"""
    return _load_snapshot(path).sector_keywords


def lookup_stock_code(name_or_code: str, *, path: Path | str | None = None) -> str:
    """将 A 股简称或代码映射为标准 ts_code（如 002050.SZ）；未命中返回空字符串。"""
    snap = _load_snapshot(path)
    raw = (name_or_code or "").strip()
    if not raw:
        return ""
    m = _TS_CODE_RE.search(raw)
    if m:
        return m.group(1).upper()
    smap = snap.stock_name_to_code
    if raw in smap:
        return smap[raw]
    # 去掉末尾“股份/科技/集团”等尝试精确匹配
    for suffix in ("股份有限公司", "有限公司", "集团"):
        if raw.endswith(suffix) and len(raw) > len(suffix) + 1:
            trimmed = raw[: -len(suffix)]
            if trimmed in smap:
                return smap[trimmed]
    return ""


def extract_company_claims(
    text: str,
    entities_list: list[str] | tuple[str, ...] = (),
    *,
    stage_level: str = "",
    path: Path | str | None = None,
    limit: int = 8,
) -> list[dict[str, str]]:
    """确定性从观点文本与实体清单中提取 A 股公司级映射（含标准 ts_code），零模型开销。"""
    snap = _load_snapshot(path)
    smap = snap.stock_name_to_code
    cmap = snap.code_to_stock_name
    snames = snap.stock_names_sorted
    found: list[dict[str, str]] = []
    seen_codes: set[str] = set()

    def _add(company: str, code: str) -> None:
        key = code or company
        if not key or key in seen_codes or len(found) >= limit:
            return
        seen_codes.add(key)
        item = {"company": company}
        if code:
            item["ts_code"] = code
        if stage_level:
            item["stage"] = stage_level
        found.append(item)

    # 1. 优先解析文本中的显式 ts_code
    for m in _TS_CODE_RE.finditer(text or ""):
        code = m.group(1).upper()
        _add(cmap.get(code, code), code)

    # 2. 解析 entities 列表中的 A 股简称
    for ent in entities_list or ():
        if not isinstance(ent, str):
            continue
        code = lookup_stock_code(ent, path=path)
        if code:
            _add(cmap.get(code, ent.strip()), code)

    # 3. 当词表已加载且仍有余量时，在正文里扫描 >=3 字的精确股票简称
    if smap and text and len(found) < limit:
        for nm in snames:
            if nm in text:
                code = smap[nm]
                _add(nm, code)
                if len(found) >= limit:
                    break
    return found


def match_chain_node(text: str, *, path: Path | str | None = None) -> str:
    """依据共享板块词表为文本匹配最佳产业链节点/板块标签（用于补齐空的 chain_node）。"""
    if not text:
        return ""
    folded = text.casefold()
    best_name, best_score = "", 0
    for sec_name, kws in shared_sector_keywords(path):
        score = sum(len(kw) for kw in kws if kw.casefold() in folded)
        if score > best_score:
            best_score, best_name = score, sec_name
    return best_name if best_score >= 2 else ""


def synonyms_for(term):
    """返回单个检索词对应的全部等价别名（含自身，均小写化）；支持 O(1) A 股简称与代码互查。"""
    folded = term.casefold().strip()
    if not folded:
        return frozenset()
    snap = _load_snapshot()
    related = set(snap.token_to_group.get(folded, (folded,)))
    related.add(folded)
    code_up = folded.upper()
    if code_up in snap.code_to_stock_name:
        related.add(snap.code_to_stock_name[code_up].casefold())
    elif term.strip() in snap.stock_name_to_code:
        related.add(snap.stock_name_to_code[term.strip()].casefold())
    return frozenset(related)


def expand_terms(terms):
    """将词项集合扩展包含等价中英文实体别名，支持中文复合短语中的实体识别。"""
    token_to_group, cjk_aliases = _current_tables()
    expanded = set()
    for term in terms:
        if not isinstance(term, str):
            continue
        folded = term.casefold().strip()
        if not folded:
            continue
        expanded.add(folded)
        if folded in token_to_group:
            expanded.update(token_to_group[folded])
        if any("\u4e00" <= ch <= "\u9fff" for ch in folded):
            for alias, group in cjk_aliases:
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
