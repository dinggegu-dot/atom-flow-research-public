#!/usr/bin/env python3
"""用 AFR 原生收录与发布流程生成隔离的合成验收库。"""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from afr_agent import anchor_views, curator, dashboard, fast_index, intake, knowledge, runtime, semantic, workflow


@dataclass(frozen=True)
class Topic:
    subject: str
    dimension: str
    category: str
    title: str
    judgment: str
    next_check: str


TOPICS = {
    "cooling": Topic("霁湾液冷机柜", "交付与验收", "computing", "霁湾液冷机柜交付与验收",
                     "机柜交付与连续负载验收要分别计数。", "核对同批次机柜逐台验收清单。"),
    "robot": Topic("松尺装配机器人", "按运行小时计费", "business-model", "松尺机器人按时付费试点",
                   "试点合同把收费与有效运行时间挂钩。", "核对首月停机扣减后的实际账单。"),
    "rotation": Topic("栎桥模拟指数", "盘面轮动", "assets-market", "栎桥模拟指数轮动节奏",
                       "样本指数仍受箱体约束，板块成交集中度先于价格变化。", "核对模拟成交额是否连续扩大。"),
    "trade": Topic("芦岬试验港", "出口通关流程", "trade-policy", "芦岬试验港出口通关",
                   "单证前置缩短了同航线的小批次等待时间。", "追踪雨季到港队列是否改变比较结果。"),
    "water": Topic("杭藕试验渠", "工业取水量核验", "research-method", "杭藕试验渠取水核验口径",
                   "把停产厂区纳入样本会改变日均取水量。", "用同一口径复算换季后的取水量。"),
}


@dataclass(frozen=True)
class Source:
    topic: str
    date: str
    name: str
    speaker: str
    domain: str
    headline: str
    quote: str
    grounds: str
    condition: str
    stage: str
    company: str = ""
    viewpoint_kind: str = "reported_fact"
    event_kind: str = "事实"
    relation: str = "新增"

    @property
    def title(self):
        return f"合成验收 {self.date} {self.name}"

    def raw(self):
        return (
            f"# {self.title}\n\n"
            "机构、公司、地点和数据均为虚构，仅用于 AFR 本机验收。\n\n"
            f"{self.quote}\n\n{self.grounds}\n\n{self.condition}\n"
        ).encode("utf-8")


SOURCES = {
    "cooling": Source(
        "cooling", "2026-09-14", "霁湾液冷排产底稿", "虚构苇芒实验室", "科技与产业",
        "霁湾液冷首批预计验收18台",
        "虚构澄栈液冷公司预计霁湾液冷机柜将于2027年1月20日前交付24台，其中18台完成连续72小时验收。",
        "齿形散热板在室内数据中心先跑通了单廊试点，首批排产给温控复测留出了两个工位。",
        "验收按相同负载连续72小时合格的机柜数计，未上架的备件不计。",
        "试点", "虚构澄栈液冷公司", "forecast", "预期",
    ),
    "robot": Source(
        "robot", "2026-09-23", "松尺机器人按时计费试点合同", "虚构齿页经营组", "企业与投资",
        "松尺机器人试点按有效运行小时收费",
        "虚构脉禾机电公司为松尺装配机器人签下12台试点合同，每台按有效运行小时收费。",
        "现场控制器记录运行时间，承包商停机处理减速器故障的时间从账单扣除。",
        "首份合同只覆盖单班装配工位，连续双班后的设备维护成本尚未验证。",
        "签约", "虚构脉禾机电公司",
    ),
    "rotation": Source(
        "rotation", "2026-10-07", "栎桥大盘市场节奏与板块轮动周报", "虚构岑梁盘面组", "宏观与金融",
        "栎桥模拟指数回踩20日线后仍在箱体",
        "栎桥模拟指数缩量回踩20日线后企稳，预计到2027年2月15日前仍在980点至1030点之间震荡。",
        "假设盘面交易风格切换带来高低切，大盘成交额收窄，算力板块先回踩，电网板块轮动补涨。",
        "如果模拟成交额放大15%且指数站稳1030点，这项箱体判断失效。",
        "不适用", viewpoint_kind="forecast", event_kind="预期",
    ),
    "trade": Source(
        "trade", "2026-10-19", "芦岬试验港通关对照记录", "虚构岬湾政策组", "治理与地缘",
        "芦岬出口单证前置将等待缩到两天",
        "芦岬试验港12批出口设备先审单证后入港，通关等待中位数从四天缩到两天。",
        "该航线把单证补齐环节提前到货物抵港前，当批的两次登记可同时办理。",
        "两组使用同一航线和同一货类，尚未纳入雨季到港队列。",
        "试点",
    ),
    "water": Source(
        "water", "2026-11-04", "杭藕试验渠取水量核验记录", "虚构莓岭统计组", "认知与方法",
        "把停产厂区纳入样本会压低日均取水量",
        "虚构藻坪水务公司复核杭藕试验渠工业取水量时，把停产厂区纳入样本后，日均数由48吨降至36吨。",
        "两次使用同一个月的取水记录，改动发生在参与统计的厂区范围。",
        "同一厂区跨月比较还需控制季节差异，单月截面只能复核样本口径。",
        "不适用", "虚构藻坪水务公司", "interpretation", "观点",
    ),
    "support": Source(
        "cooling", "2026-11-18", "霁湾液冷验收独立复算", "虚构檐泉计量站", "科技与产业",
        "台时复算支持霁湾液冷机柜验收18台",
        "虚构檐泉计量站独立复算后预计，霁湾液冷机柜于2027年1月20日前可完成18台连续72小时验收。",
        "计量站以现场登记的检验工位可用台时为分母，重复温控复测占用次数也计入。",
        "计量站按首批同一批号和相同负载条件计算，未观察到未上架备件。",
        "试点", "虚构澄栈液冷公司", "forecast", "预期", "佐证",
    ),
    "dispute": Source(
        "cooling", "2026-12-22", "霁湾液冷备件排期异议", "虚构柴陉检验室", "科技与产业",
        "错期备件或使霁湾液冷只验收12台",
        "虚构柴陉检验室预计，霁湾液冷机柜于2027年1月20日前最多12台通过连续72小时验收。",
        "同批次有6台需要更换温控阀，补件排期跨过约定验收窗口。",
        "双方使用相同批号和连续72小时负载口径，补件若提前到站需重新估算。",
        "试点", "虚构澄栈液冷公司", "forecast", "预期", "分歧",
    ),
}
SEARCH = "霁湾液冷"
FIXTURE_MODEL = "afr-synthetic-fixture"
FREE_NOTE = "合成手写笔记：先核对首批样本和全部机柜是否用同一分母。"
BACKLINK_NOTE = "合成手写补充：先打开本文固定原文，再对照母题。"
BASE_BATCHES = (("cooling",), ("robot", "rotation"), ("trade", "water"))
EXTRA_BATCHES = {"baseline": (), "support": (("support",),), "full": (("support",), ("dispute",))}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def model_result(output):
    return runtime.codex.StructuredResult(output, usage=None, model=FIXTURE_MODEL, effort="low")


class FixtureReplies:
    """仅模拟语义回执，收录、校验、发布及索引使用真实实现。"""

    def __init__(self, vault):
        self.ledger = vault / knowledge.STATE / "ledger.json"
        self.by_sha = {intake.digest(source.raw()): source for source in SOURCES.values()}
        self.calls = Counter()
        self.retry_pending = True

    def article(self, _instructions, payload, schema):
        evidence = payload["evidence"]
        by_text = {part["text"]: part["n"] for part in evidence}
        source, = (sample for sample in SOURCES.values() if sample.quote in by_text)
        if schema == semantic.REVIEW_SCHEMA:
            self.calls["article_review"] += 1
            if source is SOURCES["robot"] and self.retry_pending:
                self.retry_pending = False
                raise semantic.RequestError("codex_timeout")
            return model_result({"passed": True, "issues": []})
        require(schema == semantic.EXTRACTION_SCHEMA, "夹具收到未知的文章输出契约")
        self.calls["article_extract"] += 1
        topic = TOPICS[source.topic]
        body = f"{source.quote}{source.grounds}{source.condition}"
        return model_result({"domain": source.domain, "groups": [{
            "start": evidence[0]["n"], "end": evidence[-1]["n"],
            "title": source.headline, "branch": topic.dimension, "summary": body, "argument": body,
            "viewpoints": [{
                "judgment": source.quote, "speaker": source.speaker, "kind": source.viewpoint_kind,
                "grounds": [source.grounds], "conditions": [source.condition],
                "entities": [name for name in (topic.subject, source.company) if name],
                "event_date": source.date, "stage": source.stage,
                "evidence": [{"number": by_text[source.quote], "quote": source.quote}],
            }],
        }]})

    def curate(self, _instructions, payload, schema):
        if schema == curator.ANCHOR_DELTA_REVIEW_SCHEMA:
            self.calls["knowledge_review"] += 1
            require(not payload.get("draft_validation_issues"), "合成策展草案没有通过本机校验")
            return model_result({
                "approved_topic_numbers": payload["expected_topic_numbers"],
                "dropped_topic_numbers": [], "patched_topics": [], "added_topics": [],
            })
        require(schema == curator.ANCHOR_CURATOR_TURN_SCHEMA, "夹具收到未知的知识策展契约")
        self.calls["knowledge_propose"] += 1
        history = knowledge._state(self.ledger)["topics"]
        links = defaultdict(list)
        for brief in payload["new_articles"]:
            source = self.by_sha[brief["sha256"]]
            viewpoint, = brief["viewpoints"]
            topic = TOPICS[source.topic]
            tid = knowledge._topic_id(topic.subject, topic.dimension)
            related = ""
            if source.relation != "新增":
                original, = (event for event in history[tid]["events"] if event["relation"] == "新增")
                related = original["id"]
            links[source.topic].append({
                "viewpoint_id": viewpoint["id"], "sha256": "", "card_id": 0,
                "evidence_number": viewpoint["evidence_numbers"][0], "quote": "", "origin": source.speaker,
                "independence": "独立", "stage": source.stage if source.stage in knowledge.STAGES else "其他",
                "date": source.date, "kind": source.event_kind, "claim": "",
                "supersedes": "", "related_event": related, "ref": "", "relation": source.relation,
                "headline": source.headline, "context": source.grounds, "estimate": "",
                "to_verify": source.condition, "extension_label": "",
            })
        updates = []
        for key, topic_links in links.items():
            topic = TOPICS[key]
            tid = knowledge._topic_id(topic.subject, topic.dimension)
            change = " ".join(link["headline"] for link in topic_links if link["relation"] != "佐证")
            updates.append({
                "topic_id": tid if tid in history else "", "object": topic.subject,
                "dimension": topic.dimension, "category": topic.category, "short_title": topic.title,
                "tier": "anchor", "parent_topic_id": "", "extension_label": "",
                "main_judgment": topic.judgment, "overview": f"跟踪{topic.subject}的{topic.dimension}。",
                "follow_up": topic.next_check, "change_summary": change, "reading_branches": [],
                "links": topic_links,
            })
        return model_result({"action": "commit", "tool_calls": [], "updates": updates})


def reject_external_call(*_args, **_kwargs):
    raise RuntimeError("合成验收禁止调用外部模型")


def protect_handwriting(vault, sha, folder, topics):
    paths = anchor_views.topic_path_map(topics, knowledge_mod=knowledge)
    tid, = topics
    note = vault / anchor_views.topic_paths(tid, paths)[0]
    with note.open("a", encoding="utf-8") as f:
        f.write(f"\n{FREE_NOTE}\n")
    board = vault / semantic.publication_paths(vault, sha, folder)["canvas"]
    canvas = json.loads(board.read_bytes())
    backlink, = (node for node in canvas["nodes"] if node["id"] == anchor_views.BACKLINKS_NODE_ID)
    backlink["text"] += f"\n\n{BACKLINK_NOTE}"
    manual_board = json.dumps(canvas, ensure_ascii=False, indent=2).encode("utf-8")
    board.write_bytes(manual_board)
    return note, board, manual_board


def build(output, stage):
    vault, inbox = output / "vault", output / "inbox"
    vault.mkdir()
    inbox.mkdir()
    taxonomy = output / "synthetic-taxonomy.json"
    # 虚构简称与无有效交易所归属的编码用于实测公司字段，词表与库隔离。
    taxonomy.write_text(json.dumps({
        "stock_name_to_code": {
            "虚构澄栈液冷公司": "000991.BJ", "虚构脉禾机电公司": "000992.BJ", "虚构藻坪水务公司": "000993.BJ",
        },
        "sectors": [
            {"name": "霁湾液冷", "keywords": ["霁湾液冷", "温控阀"]},
            {"name": "松尺机器人", "keywords": ["松尺装配机器人", "计费"]},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    workflow.seed_baseline(vault, inbox)
    replies = FixtureReplies(vault)
    empty_ledger = knowledge._state(replies.ledger)
    empty_ledger["view_mode"] = anchor_views.VIEW_MODE
    knowledge._save(replies.ledger, empty_ledger)

    shas = {}
    route = runtime.RuntimeConfig(default=runtime.Route(model=FIXTURE_MODEL, effort="low"))

    def cycle(policy):
        state = workflow.cycle(
            vault, inbox, policy, settle_seconds=0, new_articles=True, article_workers=2,
            knowledge_mode="curator", runtime_config=route,
        )
        require(not any(state.get(key) for key in ("errors", "unsupported", "warning", "settling")),
                f"合成工作流收录异常：{state}")
        summary = state["knowledge_summary"]
        require(summary is not None and summary["state"] == "ready", f"合成知识策展未发布：{summary}")
        return state

    with (
        TemporaryDirectory(prefix=".fixture-policy-", dir=output) as scratch,
        patch.dict(os.environ, {"AFR_SHARED_TAXONOMY_PATH": str(taxonomy)}),
        patch.object(runtime.codex, "run_structured", replies.article),
        patch.object(curator, "run_structured", replies.curate),
        patch.object(knowledge, "run_structured", reject_external_call),
        patch.object(runtime.antigravity, "run_structured", reject_external_call),
    ):
        policy = Path(scratch) / "approvals.json"
        policy.touch(mode=0o600)
        policy.chmod(0o600)
        for keys in (*BASE_BATCHES, *EXTRA_BATCHES[stage]):
            for key in keys:
                source = SOURCES[key]
                raw = source.raw()
                target = inbox / f"{source.title}.md"
                target.write_bytes(raw)
                stamp = datetime.fromisoformat(source.date).replace(tzinfo=timezone.utc).timestamp()
                os.utime(target, (stamp, stamp))
                shas[key] = intake.digest(raw)
            policy.write_text(json.dumps({"destination": route.default.destination, "sha256": list(shas.values())}),
                              encoding="utf-8")
            state = cycle(policy)
            states = {row["sha256"]: row for row in state["articles"]}
            if "robot" in keys:
                failed = states[shas["robot"]]
                require(failed["error"] == "codex_timeout" and failed["next_at"] > 0,
                        f"没有记录合成校读故障与退避：{failed}")
                require(states[shas["rotation"]]["phase"] == "ready", "其他文章没有独立签发")
                require(workflow.retry(vault, shas["robot"], include_knowledge=False)["state"] == "queued",
                        "合成失败文章没有通过原生入口重新入队")
                state = cycle(policy)
                states = {row["sha256"]: row for row in state["articles"]}
            require(set(states) == set(shas.values()) and all(row["phase"] == "ready" for row in states.values()),
                    f"合成文章尚未全部签发：{states}")
            if keys == ("cooling",):
                sha = shas["cooling"]
                topics = knowledge._state(replies.ledger)["topics"]
                note, board, handwritten_board = protect_handwriting(vault, sha, states[sha]["folder"], topics)

        topics = knowledge._state(replies.ledger)["topics"]
        before_replay = dict(replies.calls)
        require(before_replay["article_extract"] == len(shas) and before_replay["article_review"] == len(shas) + 1,
                "原生重试没有沿用已过校验的研读草稿")
        replay = cycle(policy)
        require(not replay["collected"] and dict(replies.calls) == before_replay
                and knowledge._state(replies.ledger)["topics"] == topics,
                "合成投放重放重复收录、触发模拟模型或改动知识记录")
        protected = knowledge.refresh_views(vault, force=True)
        require(board.relative_to(vault).as_posix() in protected and board.read_bytes() == handwritten_board,
                "真实投影刷新未保护手工修改的文章反向卡")
        require(note.read_text(encoding="utf-8").endswith(f"{FREE_NOTE}\n"), "真实投影刷新未保护母题自由笔记")
        dashboard.refresh(vault)
        dashboard.refresh_canvas(vault)
        pack = fast_index.build_research_pack(vault, frozenset(shas.values()), SEARCH)

    cooling_id = knowledge._topic_id(TOPICS["cooling"].subject, TOPICS["cooling"].dimension)
    cooling = topics[cooling_id]["events"]
    original, = (event for event in cooling if event["relation"] == "新增")
    expected_links = [shas["support"]] if "support" in shas else []
    expected_disputes = [shas["dispute"]] if "dispute" in shas else []
    require([link["sha256"] for link in original.get("evidence_links", []) if link["relation"] == "佐证"]
            == expected_links, "合成佐证未归到原判断")
    require([event["sha256"] for event in cooling if event["relation"] == "分歧"
             and event["related_event"] == original["id"]] == expected_disputes,
            "合成分歧未关联到原判断")
    require({topic["category"] for topic in topics.values()} == {topic.category for topic in TOPICS.values()}
            and all(topic["events"] for topic in topics.values()),
            "知识母题覆盖不足")
    require(pack["topics"] and pack["viewpoints"] and pack["passages"]
            and any(viewpoint["company_claims"] for viewpoint in pack["viewpoints"]),
            "FTS 综合研究包没有同时返回母题、观点、原文和公司字段")
    outputs = json.loads((vault / fast_index.OUTPUTS_STAMP_PATH).read_bytes())
    require(all(outputs[key] for key in ("rotation_signals", "verifiable_claims", "tech_insights", "finance_events")),
            f"原生出箱缺失合成样本：{outputs}")
    return {
        "vault": str(vault), "inbox": str(inbox), "synthetic_taxonomy": str(taxonomy), "stage": stage,
        "articles": shas, "topics": len(topics), "events": sum(len(item["events"]) for item in topics.values()),
        "corroborations": len(expected_links), "disputes": len(expected_disputes),
        "fixture_model_calls": before_replay, "real_model_calls": 0,
        "native_retry_verified": True, "replay_verified": True, "handwriting_verified": True,
        "search": {"query": SEARCH, **{key: len(pack[key]) for key in ("topics", "viewpoints", "passages")}},
        "native_outputs": outputs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="一个尚不存在的库外目录")
    parser.add_argument("--stage", choices=EXTRA_BATCHES, default="full",
                        help="指定基线、追加佐证或完整分歧场景")
    args = parser.parse_args()
    target = args.output.expanduser()
    if target.exists() or target.is_symlink():
        parser.error("输出目录必须尚不存在")
    output = target.resolve()
    if output.is_relative_to(REPO) or any(
        (parent / marker).exists() for parent in output.parents for marker in (".obsidian", ".afr")
    ):
        parser.error("请将输出目录放在源码仓和既有 Obsidian 知识库之外")
    try:
        output.mkdir()
    except OSError as exc:
        parser.error(f"无法创建输出目录：{exc}")
    print(json.dumps(build(output, args.stage), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
