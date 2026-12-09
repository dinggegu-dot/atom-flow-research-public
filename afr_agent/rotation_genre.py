"""AFR 双体裁识别与市场板块轮动结构化提取模块（Python 3.9+ 纯标准库）。

遵循 `MARKET-ROTATION-STANDARD.md`：
1. 自动识别文档体裁：`market_rotation`（大盘节奏与板块轮动）、`theory_canon`（交易方法论原典）、`industrial_report`（常规产业研报）。
2. 对 `market_rotation` 材料执行确定性结构化提取（大盘定性、仓位倾向、板块角色、触发与失效条件），自动 NFKC 归一化修复 PDF/OCR 康熙部首字符。
3. 提供独立的 `.afr/rotation-signals.sqlite` 出箱读写接口，与既有 `signals-outbox.sqlite` 完全隔离、零侵入。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import storage


ROTATION_TITLE_CUES = (
    "mistery", "mi姐", "板块轮动", "高低切", "大盘", "反弹", "仓位", "筹码",
    "策略周报", "策略月报", "市场节奏", "主升", "震仓", "逃顶", "抄底", "右侧",
    "趋势三浪", "盘后复盘", "收评", "策略观点", "风格切换", "配置策略", "投资策略",
)
ROTATION_BODY_CUES = (
    "高低切", "板块轮动", "主升浪", "大三浪", "五日线", "5日线", "20日线", "布林带",
    "筹码", "震仓", "吸筹", "建仓", "仓位", "止损", "逃顶", "回踩", "大盘", "右侧",
    "左侧", "超跌反弹", "主线", "切低", "高位兑现", "获利盘", "风格切换", "沪深300",
    "上证指数", "创业板指", "成交额", "宽基", "轮动节奏",
)
THEORY_CANON_CUES = (
    "趋势交易论", "交易体系", "理论原典", "交易哲学", "第一部分", "第二部分", "完整方法论",
)
INDUSTRIAL_CUES = (
    "产能", "良率", "定点", "出货量", "毛利率", "招股", "临床", "晶圆厂", "主机厂",
    "公司纪要", "电话会", "产业链调研", "业绩预告", "营收同比",
)

# 过滤口语填充短句、否定式“无风险”及历史轶事类噪声
_INVALIDATION_NEGATION_RE = re.compile(
    r"(?:没有|没啥|没什么|哪有|哪有什么|不存在|不算|谈不上|无明显|基本无|并不存在|无太大|不太有)\s*(?:什么)?(?:大)?风险"
    r"|风险(?:很小|不大|极低|可控|有限|基本出清|偏好)"
)
_SPOKEN_FILLER_RE = re.compile(
    r"^(?:嗯+|啊+|哦+|呃+|就是说?|你看|你知道吗|知道吗|对吧|是不是|听懂了吗|明白吗|其实|那么|然后|所以说?)[\s，,。！？!?]*$"
)
_ACTIONABLE_COND_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:点|%|％|日线|均线|亿|元)|5日|五日|10日|20日|60日|均线|支撑|压力|阻力|止损|减仓|清仓|离场|破位|跌破|站稳|站上|突破|金叉|死叉|缩量|放量|回踩|企稳|不追高|别追|半仓|轻仓|底仓|防守)"
)
_HISTORICAL_ANECDOTE_RE = re.compile(
    r"(?:19\d{2}|200\d|201\d)\s*年|(?:当年|十年前|十几年前|(?<![日月年底节前])以前|那时候|过去十几年|打个比方|举个例子|比如说|我朋友|买房的时候)"
)

# 板块关键词表（与工作台 rotation_engine 对齐，并动态融合 shared-taxonomy.json）
SECTOR_KEYWORDS: List[Tuple[str, Tuple[str, ...]]] = [
    ("算力/光模块/AI硬件", ("算力", "光模块", "CPO", "AI硬件", "服务器", "PCB", "铜连接", "液冷", "数据中心", "硬科技")),
    ("电网/电力设备", ("电网", "电力设备", "特高压", "变压器", "算电协同", "电气设备")),
    ("机器人/具身智能", ("机器人", "具身智能", "人形机器人", "灵巧手", "丝杠", "减速器", "物理AI")),
    ("半导体/国产芯片", ("半导体", "芯片", "光刻机", "晶圆", "存储", "国产替代", "集成电路", "自主可控")),
    ("通信/海缆", ("通信", "海缆", "光纤", "卫星通信", "运营商")),
    ("新能源/锂电/光伏", ("新能源", "锂电", "固态电池", "光伏", "风电", "储能", "电池")),
    ("汽车/智能驾驶", ("汽车", "智驾", "智能驾驶", "新能源车", "整车", "汽配")),
    ("医药/创新药", ("医药", "创新药", "CXO", "医疗器械", "生物制品", "中药", "医疗")),
    ("大消费/食品饮料", ("消费", "白酒", "食品", "饮料", "家电", "零售", "旅游", "内需")),
    ("有色/贵金属/资源", ("有色", "黄金", "贵金属", "铜价", "电解铜", "铜矿", "铝价", "电解铝", "氧化铝", "稀土", "小金属", "资源品", "大宗商品")),
    ("化工/顺周期", ("化工", "化纤", "农化", "涨价", "顺周期")),
    ("红利/银行/高股息", ("红利", "高股息", "银行", "煤炭", "石油", "公用事业", "水电", "防御")),
    ("非银/券商/金融", ("券商", "证券", "非银", "保险", "大金融", "牛市旗手")),
    ("军工/商业航天", ("军工", "国防", "商业航天", "低空经济", "航天", "航空", "船舶")),
    ("AI应用/计算机/传媒", ("AI应用", "软件", "计算机", "传媒", "游戏", "影视", "大模型", "信创")),
    ("基建/建材/地下管网", ("管网", "地下管网", "水网", "水利", "基建", "建材", "地产", "房地产", "化债")),
    ("交运/物流/航运", ("物流", "交运", "航运", "港口", "快递")),
    ("农林牧渔/养殖", ("农林牧渔", "生猪", "养猪", "猪周期", "种业", "转基因", "饲料", "动保")),
    ("品牌出海/制造业出海", ("品牌出海", "企业出海", "工程机械", "白电", "黑电", "跨境")),
]

ROLE_CUES: Dict[str, Tuple[str, ...]] = {
    "diverging": ("高位兑现", "获利兑现", "兑现离场", "兑现利润", "兑现筹码", "出货", "高位分歧", "获利了结", "派发", "减仓", "落袋", "见顶", "逃顶", "透支", "高潮", "太高"),
    "avoid": ("规避", "不做", "别碰", "远离", "放弃", "回避", "走弱", "让路", "下跌趋势", "别追"),
    "lurking": ("低位", "潜伏", "高低切", "切低", "轮动", "建仓", "底部", "试盘", "蓄势", "补涨", "接力", "抗跌"),
    "pullback": ("回踩", "低吸", "洗盘", "震仓", "缩量回调", "二买", "分歧低吸"),
    "rebound": ("反抽", "超跌反弹", "B浪", "b浪", "短线修复"),
    "leading": ("主升", "主线", "领涨", "发力", "进攻", "突破", "强势", "持有", "拿住", "核心", "大涨", "多头", "主仓"),
}


def normalize_text(text: str) -> str:
    """NFKC 规范化，自动修复 PDF/OCR 拷贝产生的康熙部首（如 ⼤->大、银⾏->银行）。"""
    return unicodedata.normalize("NFKC", text or "").strip()


def content_hash(text: str) -> str:
    norm = re.sub(r"\s+", " ", normalize_text(text))
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def detect_document_genre(title: str, text: str) -> Dict[str, Any]:
    """自动识别材料体裁：market_rotation / theory_canon / industrial_report。"""
    t_norm = normalize_text(title).casefold()
    b_norm = normalize_text(text[:8000]).casefold()

    rot_title_hits = [k for k in ROTATION_TITLE_CUES if k in t_norm]
    rot_body_hits = [k for k in ROTATION_BODY_CUES if k in b_norm]
    canon_hits = [k for k in THEORY_CANON_CUES if k in t_norm or k in b_norm]
    ind_hits = [k for k in INDUSTRIAL_CUES if k in t_norm or k in b_norm]

    rot_score = len(rot_title_hits) * 4 + min(10, len(rot_body_hits))
    canon_score = len(canon_hits) * 5 + (4 if len(text or "") > 120000 else 0)
    ind_score = len(ind_hits) * 2

    speaker = ""
    if any(k in t_norm or k in b_norm for k in ("mistery", "mi姐")):
        speaker = "Mistery"
        rot_score += 5

    if canon_score >= 10 and canon_score >= rot_score:
        genre = "theory_canon"
        confidence = min(0.98, 0.65 + canon_score * 0.02)
    elif rot_score >= 6 and rot_score >= ind_score:
        genre = "market_rotation"
        confidence = min(0.98, 0.55 + rot_score * 0.03)
    else:
        genre = "industrial_report"
        confidence = min(0.95, 0.55 + ind_score * 0.03)

    return {
        "genre": genre,
        "confidence": round(confidence, 2),
        "speaker": speaker or ("策略/市场观点" if genre == "market_rotation" else ""),
        "scores": {"market_rotation": rot_score, "theory_canon": canon_score, "industrial_report": ind_score},
        "matched_cues": (rot_title_hits + rot_body_hits)[:8],
    }


def _split_sentences(text: str) -> List[str]:
    norm = normalize_text(text)
    # 同时兼容 OCR 中将逗号/句号错转为 ) / ｡ / ° 的情形
    parts = re.split(r"[\n。！？!?｡]+", norm)
    return [p.strip() for p in parts if len(p.strip()) >= 6]


def _infer_market_stance(norm_text: str) -> Tuple[str, str]:
    """返回 (大盘定性中文标签, tone: up/warn/down/info)。"""
    sample = norm_text[:4500]
    caution_hits = sum(sample.count(w) for w in ("逃顶", "高位分歧", "风险", "防守", "控制回撤", "减仓", "破位", "不要追高", "别追高", "跌破"))
    offense_hits = sum(sample.count(w) for w in ("大三浪", "主升", "进攻", "突破", "放量上涨", "百股涨停", "牛市"))
    rebound_hits = sum(sample.count(w) for w in ("B浪", "b浪", "反弹", "抄底", "震仓", "吸筹", "建仓", "右侧", "底部"))
    rotation_hits = sum(sample.count(w) for w in ("轮动", "高低切", "切低", "分化", "震荡", "结构性"))

    if offense_hits >= 5 and caution_hits <= 3 and rebound_hits < offense_hits:
        return "主升进攻/顺势持有", "up"
    if caution_hits >= 6 and caution_hits > rebound_hits + 2 and offense_hits < 4:
        return "高位谨慎/防守控仓", "down"
    if rotation_hits >= 3 and (caution_hits >= 2 or rebound_hits >= 2):
        return "震荡轮动/高低切", "warn"
    if rebound_hits >= 3:
        return "底部反弹/右侧观察", "info"
    if caution_hits >= 3:
        return "谨慎观察/控制节奏", "warn"
    return "中性观察/结构轮动", "info"


def _extract_position_bias(sentences: List[str]) -> str:
    pos_cues = ("仓位", "半仓", "轻仓", "重仓", "满仓", "空仓", "底仓", "加仓", "减仓", "不追高", "滚动", "分批", "拿住")
    hits = [s for s in sentences if any(c in s for c in pos_cues)]
    if not hits:
        return "按大盘结构与均线纪律控制仓位，买回踩不追高。"
    best = sorted(hits, key=lambda s: (sum(1 for c in pos_cues if c in s), -abs(len(s) - 45)), reverse=True)[0]
    return best[:120]


def _active_sector_keywords() -> List[Tuple[str, Tuple[str, ...]]]:
    """合并内置轮动板块表与共享动态词表中的新增板块。"""
    merged: List[Tuple[str, Tuple[str, ...]]] = list(SECTOR_KEYWORDS)
    try:
        from . import entities
        existing_names = {name for name, _ in merged}
        existing_kws = {kw.casefold() for _, kws in merged for kw in kws}
        for name, kws in entities.shared_sector_keywords():
            if name in existing_names:
                continue
            fresh = tuple(k for k in kws if k.casefold() not in existing_kws)
            if fresh:
                merged.append((name, kws))
                existing_names.add(name)
    except Exception:
        pass
    return merged


def _extract_sector_roles(sentences: List[str]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    # 过滤历史回溯/举例子类轶事句，防止历史买房等类比被误标为当前主升板块
    active_sents = [s for s in sentences if not _HISTORICAL_ANECDOTE_RE.search(s)]
    scan_sents = active_sents if active_sents else sentences
    for canonical, keywords in _active_sector_keywords():
        matched_sents = [s for s in scan_sents if any(kw.casefold() in s.casefold() for kw in keywords)]
        if not matched_sents:
            continue
        local_scores: Dict[str, int] = {k: 0 for k in ROLE_CUES}
        full_scores: Dict[str, int] = {k: 0 for k in ROLE_CUES}
        local_clauses: List[str] = []
        for s in matched_sents[:10]:
            clauses = [cl.strip() for cl in re.split(r"[，,；;]+", s) if cl.strip()]
            hit_clauses = [cl for cl in clauses if any(kw.casefold() in cl.casefold() for kw in keywords)] or [s]
            local_clauses.extend(hit_clauses)
            for role, cues in ROLE_CUES.items():
                for c in cues:
                    local_scores[role] += sum(1 for cl in hit_clauses if c in cl)
                    if c in s:
                        full_scores[role] += 1
        scores = local_scores if max(local_scores.values()) > 0 else full_scores
        best_role, best_score = max(scores.items(), key=lambda x: x[1])
        role = best_role if best_score > 0 else "watch"
        # 选择信息量最高的代表分句/句
        rep_pool = [cl for cl in local_clauses if len(cl) >= 8] or matched_sents[:8]
        rep = sorted(
            rep_pool,
            key=lambda s: (sum(1 for c in ROLE_CUES.get(role, ()) if c in s), -abs(len(s) - 48)),
            reverse=True,
        )[0]
        found.append(
            {
                "sector": canonical,
                "role": role,
                "mentions": len(matched_sents),
                "note": rep[:110],
            }
        )
    found.sort(key=lambda x: (x["mentions"], x["role"] != "watch"), reverse=True)
    return found[:8]


def _extract_conditions(
    sentences: List[str],
    cues: Tuple[str, ...],
    limit: int = 3,
    *,
    is_invalidation: bool = False,
) -> List[str]:
    out: List[str] = []
    for s in sentences:
        text = s.strip()
        if not text or _SPOKEN_FILLER_RE.match(text):
            continue
        if is_invalidation and _INVALIDATION_NEGATION_RE.search(text):
            # 排除“没有风险知道吗 / 风险可控”等口语否定句，但保留同时包含明确止损/跌破动作的复合句
            if not any(hard in text for hard in ("跌破", "止损", "破位", "离场", "失效", "别追", "不要追")):
                continue
        if not any(c in text for c in cues):
            continue
        # 过短且缺乏具体操作/点位/均线词汇的口语碎片跳过
        if len(text) < 12 and not _ACTIONABLE_COND_RE.search(text):
            continue
        cleaned = text[:110]
        if cleaned not in out:
            out.append(cleaned)
            if len(out) >= limit:
                break
    return out


def extract_rotation_signal(
    title: str,
    text: str,
    *,
    asof_date: str = "",
    speaker: str = "",
    source_path: str = "",
    sha256: str = "",
) -> Dict[str, Any]:
    """从原始轮动分析文本提取符合 MARKET-ROTATION-STANDARD 的结构化信号对象。"""
    norm_title = normalize_text(title) or "市场与板块轮动研判"
    norm_text = normalize_text(text)
    sentences = _split_sentences(norm_text)
    genre_info = detect_document_genre(norm_title, norm_text)
    stance, stance_tone = _infer_market_stance(norm_text)
    position_bias = _extract_position_bias(sentences)
    sectors = _extract_sector_roles(sentences)
    triggers = _extract_conditions(
        sentences, ("站稳", "站上", "突破", "金叉", "放量", "回踩不破", "右侧", "企稳"), limit=3,
    )
    invalidations = _extract_conditions(
        sentences,
        ("跌破", "止损", "失效", "破位", "不要追", "别追", "放弃", "离场", "风险"),
        limit=3,
        is_invalidation=True,
    )
    takeaways = [s[:110] for s in sentences if len(s) >= 10][:4] or [s[:110] for s in sentences[:4]]

    if not asof_date:
        parsed_date = ""
        for pat in (
            r"(?<!\d)(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)",
            r"(?<!\d)(20\d{2})年(\d{1,2})月(\d{1,2})[日号]?",
            r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)",
        ):
            m = re.search(pat, norm_title)
            if m:
                try:
                    parsed_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
                    break
                except ValueError:
                    pass
        asof_date = parsed_date or datetime.now().strftime("%Y-%m-%d")

    digest = sha256 or content_hash(norm_text)
    return {
        "signal_id": f"rot_{asof_date.replace('-', '')}_{digest[:10]}",
        "event_type": "rotation_update",
        "genre": genre_info["genre"],
        "genre_confidence": genre_info["confidence"],
        "asof_date": asof_date,
        "speaker": speaker or genre_info["speaker"] or "策略/市场观点",
        "title": norm_title,
        "market_stance": stance,
        "stance_tone": stance_tone,
        "position_bias": position_bias,
        "sectors": sectors,
        "triggers": triggers,
        "invalidations": invalidations,
        "key_takeaways": takeaways,
        "source_path": source_path,
        "content_sha256": digest,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _ensure_outbox(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(storage.connect(db_path, readonly=False)) as con:
        con.execute("PRAGMA journal_mode = WAL")
        con.execute(
            """CREATE TABLE IF NOT EXISTS rotation_signals (
                signal_id TEXT PRIMARY KEY,
                content_sha256 TEXT UNIQUE NOT NULL,
                asof_date TEXT NOT NULL,
                speaker TEXT NOT NULL,
                title TEXT NOT NULL,
                market_stance TEXT NOT NULL,
                stance_tone TEXT NOT NULL,
                position_bias TEXT NOT NULL,
                sectors_json TEXT NOT NULL,
                triggers_json TEXT NOT NULL,
                invalidations_json TEXT NOT NULL,
                source_path TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )"""
        )
        con.commit()


def write_rotation_signal_outbox(vault_path: Path, signal: Dict[str, Any]) -> Dict[str, Any]:
    """将结构化轮动信号幂等写入 Vault `.afr/rotation-signals.sqlite`。"""
    db_path = Path(vault_path) / ".afr" / "rotation-signals.sqlite"
    _ensure_outbox(db_path)
    with closing(storage.connect(db_path, readonly=False)) as con:
        existing = con.execute(
            "SELECT signal_id FROM rotation_signals WHERE content_sha256 = ?",
            (signal["content_sha256"],),
        ).fetchone()
        if existing:
            return {"inserted": False, "signal_id": existing[0]}
        con.execute(
            """INSERT INTO rotation_signals
               (signal_id, content_sha256, asof_date, speaker, title, market_stance, stance_tone,
                position_bias, sectors_json, triggers_json, invalidations_json, source_path, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                signal["signal_id"],
                signal["content_sha256"],
                signal["asof_date"],
                signal["speaker"],
                signal["title"],
                signal["market_stance"],
                signal["stance_tone"],
                signal["position_bias"],
                json.dumps(signal.get("sectors") or [], ensure_ascii=False),
                json.dumps(signal.get("triggers") or [], ensure_ascii=False),
                json.dumps(signal.get("invalidations") or [], ensure_ascii=False),
                signal.get("source_path") or "",
                signal.get("created_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        con.commit()
    return {"inserted": True, "signal_id": signal["signal_id"]}


def read_rotation_signal_outbox(vault_path: Path, limit: int = 50) -> List[Dict[str, Any]]:
    """只读读取 Vault `.afr/rotation-signals.sqlite` 中的轮动信号列表。"""
    db_path = Path(vault_path) / ".afr" / "rotation-signals.sqlite"
    if not db_path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    with closing(storage.connect(db_path, readonly=True)) as con:
        con.row_factory = sqlite3.Row
        for row in con.execute(
            "SELECT * FROM rotation_signals ORDER BY asof_date DESC, created_at DESC LIMIT ?",
            (limit,),
        ):
            d = dict(row)
            d["sectors"] = json.loads(d.pop("sectors_json", "[]") or "[]")
            d["triggers"] = json.loads(d.pop("triggers_json", "[]") or "[]")
            d["invalidations"] = json.loads(d.pop("invalidations_json", "[]") or "[]")
            out.append(d)
    return out
