"""通过 MCP stdio 入口向 Codex 或 Antigravity 暴露已获准的固定来源与知识总结。"""

import argparse
import contextlib
import json
from itertools import islice
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import quote

from . import anchor_views, entities, fast_index, knowledge, legacy_mcp, locations, questions, runtime, semantic, storage
from .intake import check_inbox_identity, inside
from .knowledge_access import quote_only, visible_events
from .library import RequestError
from .presentation import evidence_for
from .semantic import approved_versions, reviewed_plan


PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SHA_PATTERN = r"[0-9a-f]{64}"
SHA = {"type": "string", "pattern": f"^{SHA_PATTERN}$"}
DISCUSSION_ID = {"type": "string", "pattern": r"^d-[0-9a-f]{32}$"}
KNOWLEDGE_TOPIC_ID = {"type": "string", "pattern": r"^k-[0-9a-f]{24}$"}
CATEGORY = {"type": "string", "pattern": r"^[a-z0-9-]{1,64}$"}
ARTICLE_SEARCH_SCOPE = {"type": "string", "enum": ["all", "viewpoints", "cards", "source"]}
TEXT = {"type": "string", "minLength": 1}
REVISION = {"type": "integer", "minimum": 1, "maximum": (1 << 63) - 1}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 100}
TOPIC_LIST_LIMIT = {"type": "integer", "minimum": 1, "maximum": 500}
OFFSET = {"type": "integer", "minimum": 0}
BOOL = {"type": "boolean"}
ARTICLE_TEXT_BYTES = 12_000
TOPIC_CITATION_LIMIT = 100
DATA_ERRORS = (OSError, ValueError, TypeError, KeyError, sqlite3.Error)


def tool(name, description, properties, required, *, read_only=True):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": read_only, "openWorldHint": False},
    }


TOOLS = {
    spec["name"]: spec for spec in (
        tool("list_articles", "列出当前会话获准使用的固定文章版本及其已校读的论述。", {}, []),
        tool("search_articles", "按关键词与中英文实体别名跨篇检索已获准研报。all/source 包含获准的迁移固定原文。",
             {"query": TEXT, "limit": LIMIT, "scope": ARTICLE_SEARCH_SCOPE}, ["query"]),
        tool("read_article", "分页读取获准固定原文。start 为从 1 开始的段号，offset 为段内字符位置；继续时使用 next。",
             {"article_sha": SHA, "start": REVISION, "limit": LIMIT, "offset": OFFSET},
             ["article_sha", "start", "limit"]),
        tool("search_questions", "检索可用于当前会话的研究问题。",
             {"query": TEXT, "limit": LIMIT}, ["query", "limit"]),
        tool("read_question", "按 ID 和可选版本读取研究问题及其固定来源引用。",
             {"id": TEXT, "revision": REVISION}, ["id"]),
        tool("read_discussion", "分页读取已授权的讨论。revision 是研究问题版本，使用 next 继续。",
             {"id": TEXT, "discussion_id": DISCUSSION_ID, "revision": REVISION, "offset": OFFSET},
             ["id", "discussion_id", "revision"]),
        tool("read_topic", "分页读取已获批准的固定论述及其摘要、签发观点和引文。使用 next 继续，过长引文用 read_article 回读。",
             {"article_sha": SHA, "topic_id": REVISION, "offset": OFFSET, "citation_start": REVISION},
             ["article_sha", "topic_id"]),
        tool("list_knowledge_topics", "列出当前会话获准来源覆盖的知识总结主题及分类。",
             {"category": CATEGORY, "limit": TOPIC_LIST_LIMIT, "offset": OFFSET}, []),
        tool("search_knowledge", "按关键词与中英文实体别名检索当前会话获准来源的知识总结主题与时间线事件。",
             {"query": TEXT, "limit": LIMIT, "category": CATEGORY}, ["query", "limit"]),
        tool("read_knowledge_topic", "分页读取知识总结主题的已授权时间线事件、出处、关系与固定原文定位。",
             {"topic_id": KNOWLEDGE_TOPIC_ID, "offset": OFFSET, "limit": LIMIT, "newest_first": BOOL}, ["topic_id"]),
        tool("get_workflow_status", "查看 AFR 知识库当前已签发文章数、排队状态与知识策展实时进度（仅返回脱敏计数与阶段）。",
             {}, []),
        tool("build_research_pack", "毫秒级复合研究包：一次返回已获准来源相关的知识时间线、分歧与待核查点、签发观点、来源胜率、★我的已核验研判、提及实体/阶段及固定原文片段；可选联动本机金融中枢快照。",
             {"query": TEXT, "category": CATEGORY, "limit_topics": LIMIT, "limit_articles": LIMIT, "limit_passages": LIMIT, "include_finance_context": BOOL},
             ["query"]),
        tool("list_logic_signals", "读取 AFR 知识入账生成的脱敏逻辑变化信号（仅含主题、脱敏关键词与来源引用，不含原文正文），供下游政策/新闻与产业链 Agent 消费。",
             {"category": CATEGORY, "limit": LIMIT}, []),
        tool("list_rotation_signals", "读取 AFR 从获准市场轮动/策略周报中提炼的结构化轮动信号（大盘阶段、仓位纪律、板块角色、触发与失效条件、半衰期状态，不含原文正文）。",
             {"limit": LIMIT}, []),
        tool("list_verifiable_claims", "读取 AFR 从获准研报中提炼的可核验时间窗预测主张（命题、来源机构、到期核查日、验证口径与原文锚点），供卖方记分卡与复盘核查。",
             {"theme": TEXT, "limit": LIMIT}, []),
        tool("list_tech_insights", "读取 AFR 从获准研报与市场观察中自动捕获的技术指标与盘面细节假设（均线/布林/MACD/筹码/冰点抗跌等），供技术指标研发实验室回测验证。",
             {"category": CATEGORY, "limit": LIMIT}, []),
        tool("list_human_reviews", "列出当前会话获准范围内停在需人工确认状态的文章及最近一轮具体校读问题，便于决定定向修复或人工确认签发。",
             {}, []),
        tool("update_question", "用户确认保存后，把本次讨论的 Markdown 追加到指定版本的研究问题笔记，保留此前内容。",
             {"id": TEXT, "expected_revision": REVISION, "body": TEXT},
             ["id", "expected_revision", "body"], read_only=False),
        tool("revise_discussion", "用户确认修改后，修订指定的一条讨论并保留历史版本和其他笔记。"
             "先用 read_question 获取 discussion_id。",
             {"id": TEXT, "discussion_id": DISCUSSION_ID, "expected_revision": REVISION, "replacement": TEXT},
             ["id", "discussion_id", "expected_revision", "replacement"], read_only=False),
    )
}


def utf8_prefix(text, size):
    return text.encode("utf-8")[:size].decode("utf-8", errors="ignore")


def validate_arguments(schema, args):
    if not isinstance(args, dict):
        raise RequestError("invalid_request")
    properties = schema["properties"]
    if set(args) - properties.keys() or set(schema["required"]) - args.keys():
        raise RequestError("invalid_request")
    for key, value in args.items():
        field = properties[key]
        if field["type"] == "integer":
            if type(value) is not int or not field["minimum"] <= value <= field.get("maximum", value):
                raise RequestError("invalid_request")
        elif field["type"] == "boolean":
            if type(value) is not bool:
                raise RequestError("invalid_request")
        elif (not isinstance(value, str) or len(value) < field.get("minLength", 0)
              or ("pattern" in field and not re.fullmatch(field["pattern"], value))
              or ("enum" in field and value not in field["enum"])):
            raise RequestError("invalid_request")


class ResearchTools:
    def __init__(self, vault, approvals, allow_write=False, *, allow_discussion_read=False,
                 destination="OpenAI Codex", allow_signed=False, allow_new=False,
                 allow_finance_context=False, knowledge_snapshot=None):
        self.vault = vault
        self.approvals = approvals
        self.allow_write = allow_write
        self.allow_discussion_read = allow_discussion_read
        self.destination = destination
        self.allow_signed = bool(allow_signed)
        self.allow_new = bool(allow_new)
        self.allow_finance_context = bool(allow_finance_context)
        # 仅供一次策展使用，内容快照不含许可。独立 MCP 请求仍按调用时的文件读取。
        self._snapshot = knowledge_snapshot

    def _finance_context_allowed(self):
        """仅当命令行显式开启 --allow-finance-context 且 0600 策略显式授权时才开放金融反馈与行业快照。"""
        if not self.allow_finance_context:
            return False
        if isinstance(self.approvals, semantic.WatchApprovals) or self.approvals is None:
            return False
        policy = semantic.read_approval_policy(self.approvals, destination=self.destination, mode=0o600)
        return policy.get("allow_finance_context") is True

    def _authorized_versions(self):
        """解析当前 MCP 会话获准访问的版本集合；动态模式需命令行参数与 0600 策略文件双重显式放行。"""
        if (isinstance(self.approvals, semantic.WatchApprovals) or self.approvals is None
                or not (self.allow_signed or self.allow_new)):
            return approved_versions(self.approvals, destination=self.destination)
        # 显式版本与动态许可必须来自同一次文件读取，避免拼接撤回前后的两个范围。
        policy = semantic.read_approval_policy(self.approvals, destination=self.destination, mode=0o600)
        if not policy:
            return frozenset()
        versions = set(semantic.approved_hashes(policy, "sha256"))
        db_path = inside(self.vault, ".afr/workflow.sqlite")
        if not db_path.is_file():
            return frozenset(versions)
        try:
            with contextlib.closing(storage.connect(db_path, readonly=True)) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if self.allow_signed and policy.get("allow_signed_articles") is True and "workflow" in tables:
                    for (sha,) in db.execute("SELECT sha256 FROM workflow WHERE phase='ready'"):
                        if isinstance(sha, str) and re.fullmatch(SHA_PATTERN, sha):
                            versions.add(sha)
                if self.allow_new and policy.get("allow_new_articles") is True and "automatic_admission" in tables:
                    from . import workflow as wf
                    state, historical = wf.read_baseline(inside(self.vault, ".afr/automatic-baseline.json"))
                    inbox_path, _, inbox_inode = state["inbox"]
                    check_inbox_identity(Path(inbox_path), state["inbox"])
                    for (sha,) in db.execute(
                        "SELECT sha256 FROM automatic_admission WHERE inbox_path=? AND inbox_inode=?",
                        (inbox_path, inbox_inode),
                    ):
                        if isinstance(sha, str) and re.fullmatch(SHA_PATTERN, sha) and sha not in historical:
                            versions.add(sha)
        except (OSError, ValueError, sqlite3.Error, RequestError):
            pass
        return frozenset(versions)

    def _obsidian_uri(self, relative_path):
        return (
            "obsidian://open?vault="
            + quote(Path(self.vault).name, safe="")
            + "&file="
            + quote(relative_path, safe="")
        )

    def _legacy_articles(self):
        # 历史快照的读取授权仅用于文章工具，不加入问题、知识总结或写入的签发许可。
        if not self.allow_signed or isinstance(self.approvals, semantic.WatchApprovals):
            return None
        policy = semantic.read_approval_policy(self.approvals, destination=self.destination, mode=0o600)
        if policy.get("allow_signed_articles") is not True:
            return None
        return legacy_mcp.load(self.vault)

    def available_tools(self):
        return [spec for name, spec in TOOLS.items()
                if (spec["annotations"]["readOnlyHint"] or self.allow_write)
                and (name != "read_discussion" or self.allow_discussion_read)]

    @staticmethod
    def question_allowed(record, versions):
        links = record["links"]
        return bool(links) and all(link["sha256"] in versions for link in links)

    @staticmethod
    def discussion_allowed(discussion, versions):
        sources = discussion["sources"]
        return bool(sources) and all(source["sha256"] in versions for source in sources)

    @staticmethod
    def discussion_sources(discussion):
        return [{key: source[key] for key in ("sha256", "topic_id", "topic_revision")}
                for source in discussion["sources"]]

    def question_result(self, record, *, versions=None):
        result = {key: record[key] for key in ("id", "revision", "title")}
        if versions is not None:
            result["links"] = [
                {key: link[key] for key in ("sha256", "topic_id", "relation")}
                for link in record["links"]
            ]
            result["discussions"] = [
                {**{key: entry[key] for key in ("id", "revision", "created_at", "updated_at")},
                 "sources": self.discussion_sources(entry)}
                for entry in record.get("discussions", []) if self.discussion_allowed(entry, versions)
            ]
        return result

    def list_articles(self, versions):
        articles = []
        unavailable = []
        for sha in sorted(versions):
            try:
                article = self.article_summary(sha)
            except DATA_ERRORS:
                unavailable.append(sha)
            else:
                if article is not None:
                    articles.append(article)
        result = {"articles": articles}
        if unavailable:
            result["unavailable"] = unavailable
        return result

    def article_summary(self, sha):
        try:
            folder, evidence = evidence_for(self.vault, sha)
        except RequestError as exc:
            if str(exc) == "not_found":
                return None
            raise
        topics = []
        state = "review_pending" if evidence["parts"] else "requires_ocr"
        try:
            plan = reviewed_plan(self.vault, sha)
        except RequestError as exc:
            if str(exc) != "review_required":
                raise
        else:
            state = "reviewed"
            topics = [{"topic_id": number, "title": group["title"]}
                      for number, group in enumerate(plan["groups"], 1)]
        title = evidence["title"]
        if folder.relative_to(self.vault).as_posix() != evidence["folder"]:
            title = folder.name.rsplit(" · ", 1)[0]
        return {"sha256": sha, "title": title, "state": state, "topics": topics}

    def read_article(self, sha, start, limit, offset=0):
        folder, evidence = evidence_for(self.vault, sha)
        source_path = f"{folder.relative_to(self.vault).as_posix()}/固定原文.md"
        return self._read_parts(sha, source_path, evidence["parts"], start, limit, offset)

    @staticmethod
    def _read_parts(sha, source_path, parts, start, limit, offset):
        if not parts:
            raise RequestError("requires_ocr")
        if start > len(parts) or (offset and offset >= len(parts[start - 1]["text"])):
            raise RequestError("invalid_request")
        remaining = ARTICLE_TEXT_BYTES
        page = []
        cursor = None
        for number in range(start, min(start + limit, len(parts) + 1)):
            part = parts[number - 1]
            suffix = part["text"][offset:]
            raw = suffix.encode("utf-8")
            fragment = raw[:remaining].decode("utf-8", errors="ignore")
            if not fragment and raw:
                cursor = {"start": number, "offset": offset}
                break
            page.append({
                "number": number,
                "offset": offset,
                "text": fragment,
                "path": f"{source_path}#^e{number}",
                "locator": part["locator"],
            })
            if len(fragment) < len(suffix):
                cursor = {"start": number, "offset": offset + len(fragment)}
                break
            remaining -= len(raw)
            offset = 0
        else:
            if number < len(parts):
                cursor = {"start": number + 1, "offset": 0}
        return {"sha256": sha, "parts": page, "total_parts": len(parts), "next": cursor}

    def read_topic(self, sha, topic_id, offset=0, citation_start=1):
        topic = questions.read_topic(self.vault, sha, topic_id)
        argument = topic["text"]
        citations = topic["citations"]
        if offset > len(argument) or citation_start > len(citations) + 1:
            raise RequestError("invalid_request")
        page = {key: topic[key] for key in ("sha256", "topic_id", "revision", "title", "path")}
        text = utf8_prefix(argument[offset:], ARTICLE_TEXT_BYTES)
        page.update(text=text, citations=[], next=None)
        if offset == 0 and citation_start == 1:
            if isinstance(topic.get("summary"), str) and topic["summary"]:
                page["summary"] = utf8_prefix(topic["summary"], 2_000)
            if isinstance(topic.get("viewpoints"), list) and topic["viewpoints"]:
                packed = []
                budget = 4_000
                for record in topic["viewpoints"]:
                    size = len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
                    if size > budget:
                        break
                    packed.append(record)
                    budget -= size
                if packed:
                    page["viewpoints"] = packed
        next_offset = offset + len(text)
        if next_offset < len(argument):
            page["next"] = {"offset": next_offset, "citation_start": citation_start}
            return page

        remaining = ARTICLE_TEXT_BYTES - len(text.encode("utf-8"))
        start = citation_start - 1
        stop = min(start + TOPIC_CITATION_LIMIT, len(citations))
        for index in range(start, stop):
            citation = citations[index]
            size = len(citation["text"].encode("utf-8"))
            if size > ARTICLE_TEXT_BYTES:
                citation = {key: value for key, value in citation.items() if key != "text"}
                citation["read_article"] = {"article_sha": sha, "start": citation["number"], "limit": 1}
            elif size > remaining:
                stop = index
                break
            else:
                remaining -= size
            page["citations"].append(citation)
        if stop < len(citations):
            page["next"] = {"offset": next_offset, "citation_start": stop + 1}
        return page

    def _knowledge_ledger(self):
        if self._snapshot is not None:
            return self._snapshot
        ledger_path = inside(self.vault, f"{knowledge.STATE}/ledger.json")
        if not ledger_path.is_file():
            return {"topics": {}}
        return knowledge._state(ledger_path)

    @staticmethod
    def _authorized_topic_events(topic, versions, mapping):
        approved, complete = visible_events(topic, versions)
        approved.sort(key=knowledge._source_order)
        return ResearchTools._event_details(approved, complete, versions, mapping), complete

    @staticmethod
    def _event_details(approved, complete, versions, mapping, *, page=None):
        approved_ids = {event["id"] for event in approved}
        sanitized = []
        selected = approved if page is None else page
        for event in selected:
            raw = event
            if not complete:
                event = quote_only(event)
            item = {
                "id": event["id"],
                "sha256": event["sha256"],
                "topic_id": event["topic_id"],
                "evidence_number": event["evidence_number"],
                "date": event.get("date", ""),
                "source_date": knowledge._source_label(raw),
                "stage": event.get("stage", ""),
                "kind": event.get("kind", ""),
                "origin": event.get("origin", ""),
                "independence": event.get("independence", ""),
                "headline": knowledge._headline(event),
                "claim": event["claim"],
                "quote": event["quote"],
                "source_path": locations.resolve(event["source_path"], mapping),
            }
            for optional in ("context", "estimate", "to_verify", "viewpoint_id", "article_title"):
                if event.get(optional):
                    item[optional] = event[optional]
            if event.get("supersedes") in approved_ids:
                item["supersedes"] = event["supersedes"]
            if event.get("related_event") in approved_ids:
                item["relation"] = event.get("relation", "")
                item["related_event"] = event["related_event"]
            links = [
                {
                    "sha256": link["sha256"],
                    "relation": link["relation"],
                    "origin": link.get("origin", "") if complete else "",
                    "quote": link["quote"],
                    "source_path": locations.resolve(link["source_path"], mapping),
                }
                for link in raw.get("evidence_links", ())
                if link.get("sha256") in versions
            ]
            if links:
                item["evidence_links"] = links
            sanitized.append(item)
        return sanitized

    @staticmethod
    def _knowledge_topic_summary(identifier, topic, approved_events, all_approved):
        category = knowledge._category(topic)
        result = {
            "topic_id": identifier,
            "object": topic["object"] if all_approved else "",
            "dimension": topic["dimension"] if all_approved else "",
            "category": category,
            "category_label": knowledge.CATEGORIES[category],
            "approved_events": len(approved_events),
            "partial_scope": not all_approved,
        }
        if not all_approved:
            return result
        if topic.get("short_title"):
            result["short_title"] = topic["short_title"]
        if topic.get("tier"):
            result["tier"] = topic["tier"]
        if topic.get("parent_topic_id"):
            result["parent_topic_id"] = topic["parent_topic_id"]
        if topic.get("chain_nodes"):
            result["chain_nodes"] = list(topic["chain_nodes"])
        # 仅当该主题的全部历史来源均获本会话授权时，才暴露跨事件综合文案，防止间接泄漏未授权材料。
        if all_approved:
            for field in ("main_judgment", "overview", "follow_up", "change_summary"):
                if topic.get(field):
                    result[field] = topic[field]
            if topic.get("extensions"):
                result["extensions"] = [
                    {"label": e.get("label", ""), "summary": e.get("summary", "")}
                    for e in topic["extensions"]
                    if isinstance(e, dict) and e.get("label")
                ]
        return result

    def _topic_summaries(self, versions, category=None):
        if category is not None and category not in knowledge.CATEGORIES:
            raise RequestError("invalid_request")
        topics = self._knowledge_ledger().get("topics", {})
        for identifier, topic in sorted(topics.items(), key=lambda pair: (pair[1].get("color_index", 0), pair[0])):
            if category is not None and knowledge._category(topic) != category:
                continue
            approved, complete = visible_events(topic, versions)
            if approved:
                yield self._knowledge_topic_summary(identifier, topic, approved, complete)

    def ranking_candidates(self):
        """在本机遍历授权目录。只有本轮筛出的限量摘要能进入模型输入。"""
        return self._topic_summaries(self._authorized_versions())

    def list_knowledge_topics(self, versions, *, category=None, limit=50, offset=0):
        rows = self._topic_summaries(versions, category)
        if offset > sys.maxsize - limit - 1:
            raise RequestError("invalid_request")
        items = list(islice(rows, offset, offset + limit + 1))
        return {"topics": items[:limit], "next": {"offset": offset + limit} if len(items) > limit else None}

    def search_knowledge(self, versions, query, limit, *, category=None):
        groups = entities.query_groups(query)
        if not groups or (category is not None and category not in knowledge.CATEGORIES):
            raise RequestError("invalid_request")
        ledger = self._knowledge_ledger()
        mapping = locations.load(self.vault)
        ranked = []
        for identifier, topic in ledger.get("topics", {}).items():
            if category is not None and knowledge._category(topic) != category:
                continue
            approved, all_approved = self._authorized_topic_events(topic, versions, mapping)
            if not approved:
                continue
            header = f"{topic.get('short_title', '')} {topic['object']} {topic['dimension']} " + " ".join(
                str(x) for x in (topic.get("chain_nodes") or ())
            )
            if not all_approved:
                header = ""
            else:
                ext_text = " ".join(
                    f"{e.get('label', '')} {e.get('summary', '')}"
                    for e in (topic.get("extensions") or ()) if isinstance(e, dict)
                )
                header += " " + " ".join(topic.get(field, "") for field in ("main_judgment", "overview")) + " " + ext_text
            header_folded = header.casefold()
            matched_events = []
            for event in approved:
                haystack = " ".join((header, event["headline"], event["claim"], event["origin"], event["quote"])).casefold()
                if entities.matches_query(haystack, groups):
                    matched_events.append({
                        "id": event["id"],
                        "source_date": event["source_date"],
                        "kind": event["kind"],
                        "headline": event["headline"],
                        "origin": event["origin"],
                        "source_path": event["source_path"],
                    })
            if not matched_events and not entities.matches_query(header_folded, groups):
                continue
            score = sum(3 for group in groups if any(alias in header_folded for alias in group)) + len(matched_events)
            summary = self._knowledge_topic_summary(identifier, topic, approved, all_approved)
            summary["matched_events"] = matched_events[:5]
            ranked.append((-score, identifier, summary))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return {"hits": [item[2] for item in ranked[:limit]]}

    def read_knowledge_topic(self, versions, topic_id, *, offset=0, limit=20, newest_first=False):
        ledger = self._knowledge_ledger()
        resolved_from = None
        topic = ledger.get("topics", {}).get(topic_id)
        if topic is None:
            merged_into = (ledger.get("merged_into") or {}).get(topic_id)
            if merged_into and merged_into in ledger.get("topics", {}):
                resolved_from = topic_id
                topic_id = merged_into
                topic = ledger["topics"][topic_id]
        if topic is None:
            raise RequestError("not_found")
        approved, all_approved = visible_events(topic, versions)
        if not approved:
            raise RequestError("local_only")
        if offset > len(approved):
            raise RequestError("invalid_request")
        if newest_first:
            approved.sort(key=anchor_views._event_sort_key_desc, reverse=True)
        else:
            approved.sort(key=knowledge._source_order)
        page_events = []
        remaining = ARTICLE_TEXT_BYTES
        index = offset
        page = approved[offset:offset + limit]
        for event in self._event_details(approved, all_approved, versions, locations.load(self.vault), page=page):
            size = len(json.dumps(event, ensure_ascii=False).encode("utf-8"))
            if page_events and size > remaining:
                break
            page_events.append(event)
            remaining -= size
            index += 1
        result = self._knowledge_topic_summary(topic_id, topic, approved, all_approved)
        if resolved_from:
            result["resolved_from"] = resolved_from
        result["events"] = page_events
        result["total_approved_events"] = len(approved)
        cursor = {"offset": index, **({"newest_first": True} if newest_first else {})}
        result["next"] = cursor if index < len(approved) else None
        return result

    def _match_sources(self, parts, source_path, groups):
        matches = []
        for number, text in enumerate(parts, 1):
            folded = text.casefold()
            if entities.matches_query(folded, groups):
                pos = min(folded.index(alias) for group in groups for alias in group if alias in folded)
                path = f"{source_path}#^e{number}"
                matches.append({
                    "evidence_number": number,
                    "snippet": text[max(0, pos - 40):pos + 160].replace("\n", " "),
                    "source_path": path,
                    "obsidian_uri": self._obsidian_uri(path),
                })
                if len(matches) >= 3:
                    break
        return matches

    def search_articles(self, versions, query, limit=10, *, scope="all"):
        """按关键词与中英文实体别名跨篇检索已获准研报的标题、签发观点、卡片摘要与固定原文。"""
        groups = entities.query_groups(query)
        if not groups or not 1 <= limit <= 100 or scope not in ("all", "viewpoints", "cards", "source"):
            raise RequestError("invalid_request")
        ranked = []
        for sha in sorted(versions):
            try:
                folder, evidence = evidence_for(self.vault, sha)
            except DATA_ERRORS:
                continue
            rel_folder = folder.relative_to(self.vault).as_posix()
            title = evidence["title"]
            if rel_folder != evidence["folder"]:
                title = folder.name.rsplit(" · ", 1)[0]
            title_folded = title.casefold()
            title_hit = entities.matches_query(title_folded, groups)
            plan = None
            try:
                plan = reviewed_plan(self.vault, sha, source=(folder, evidence))
            except RequestError:
                plan = None

            matched_vps = []
            matched_cards = []

            if plan is not None and scope in ("all", "viewpoints"):
                for vp in semantic.article_viewpoints(plan):
                    hay = " ".join((
                        title, vp.get("judgment", ""), vp.get("speaker", ""),
                        " ".join(vp.get("grounds", ())), " ".join(vp.get("conditions", ())),
                        " ".join(vp.get("entities", ())),
                        " ".join(item.get("quote", "") for item in vp.get("evidence", ())),
                    )).casefold()
                    if entities.matches_query(hay, groups):
                        ev_list = vp.get("evidence") or []
                        matched_vps.append({
                            "viewpoint_id": vp["id"],
                            "card_id": vp["topic_id"],
                            "judgment": knowledge._short(vp["judgment"], 180),
                            "speaker": vp["speaker"],
                            "kind": vp["kind"],
                            "evidence_numbers": [item["number"] for item in ev_list],
                            "quote_preview": knowledge._short(ev_list[0]["quote"], 120) if ev_list else "",
                        })
                        if len(matched_vps) >= 3:
                            break

            if plan is not None and scope in ("all", "cards"):
                for card_id, group in enumerate(plan["groups"], 1):
                    hay = " ".join((title, group["title"], group["branch"], group["summary"])).casefold()
                    if entities.matches_query(hay, groups):
                        matched_cards.append({
                            "card_id": card_id,
                            "title": group["title"],
                            "branch": group["branch"],
                            "summary": knowledge._short(group["summary"], 220),
                        })
                        if len(matched_cards) >= 3:
                            break

            matched_parts = self._match_sources(
                (part["text"] for part in evidence["parts"]), f"{rel_folder}/固定原文.md", groups,
            ) if scope in ("all", "source") else []

            if not (title_hit or matched_vps or matched_cards or matched_parts):
                continue
            score = (4 if title_hit else 0) + len(matched_vps) * 3 + len(matched_cards) * 2 + len(matched_parts)
            board_rel = f"{rel_folder}/文章白板.canvas"
            entry = {
                "sha256": sha,
                "title": title,
                "folder": rel_folder,
                "article_board_path": board_rel,
                "obsidian_uri": self._obsidian_uri(board_rel),
            }
            if matched_vps:
                entry["matched_viewpoints"] = matched_vps
            if matched_cards:
                entry["matched_cards"] = matched_cards
            if matched_parts:
                entry["matched_sources"] = matched_parts
            ranked.append((-score, sha, entry))

        legacy = (self._legacy_articles() or {}) if scope in ("all", "source") else {}
        for article in legacy.values():
            sources = self._match_sources(article.parts, article.path, groups)
            title_hit = entities.matches_query(article.title.casefold(), groups)
            if not (title_hit or sources):
                continue
            entry = {"sha256": article.sha, "title": article.title, "legacy": True,
                     "folder": article.path.rpartition("/")[0], "source_path": article.path,
                     "obsidian_uri": self._obsidian_uri(article.path)}
            if sources:
                entry["matched_sources"] = sources
            ranked.append((-(4 * title_hit + len(sources)), article.sha, entry))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return {"hits": [item[2] for item in ranked[:limit]], "searched_articles": len(versions) + len(legacy)}

    def get_workflow_status(self, versions):
        """返回脱敏的 AFR 处理进度与知识策展状态计数（不泄漏未授权文件名或内容）。"""
        from . import dashboard
        workflow_counts = {}
        batch_counts = {}
        db_path = inside(self.vault, ".afr/workflow.sqlite")
        if db_path.is_file():
            try:
                with contextlib.closing(storage.connect(db_path, readonly=True)) as db:
                    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if "workflow" in tables:
                        for phase, count in db.execute("SELECT phase, COUNT(*) FROM workflow GROUP BY phase"):
                            workflow_counts[str(phase)] = count
                    if "knowledge_batches" in tables:
                        for state, count in db.execute("SELECT state, COUNT(*) FROM knowledge_batches GROUP BY state"):
                            batch_counts[str(state)] = count
            except (OSError, sqlite3.Error):
                pass
        authorized_topics = sum(
            any(event.get("sha256") in versions for event in topic.get("events", ()))
            for topic in self._knowledge_ledger().get("topics", {}).values()
        )
        curator_detail = dashboard._knowledge_progress_detail(self.vault)
        result = {
            "authorized_articles": len(versions),
            "authorized_knowledge_topics": authorized_topics,
            "workflow_phases": workflow_counts,
            "knowledge_batches": batch_counts,
            "active_curator": curator_detail or "空闲",
        }
        legacy = self._legacy_articles()
        if legacy is not None:
            result["legacy_articles"] = len(legacy)
            result["authorized_articles"] += len(legacy)
        return result

    def call(self, name, args):
        if name not in TOOLS:
            raise RequestError("unknown_tool")
        validate_arguments(TOOLS[name]["inputSchema"], args)
        versions = self._authorized_versions()
        if name == "list_articles":
            result = self.list_articles(versions)
            legacy = self._legacy_articles() or {}
            result["articles"].extend(
                {"sha256": article.sha, "title": article.title, "state": "legacy", "topics": []}
                for article in legacy.values()
            )
            return result
        if name == "search_articles":
            return self.search_articles(versions, args["query"], args.get("limit", 10),
                                        scope=args.get("scope", "all"))
        if name == "get_workflow_status":
            return self.get_workflow_status(versions)
        if name == "build_research_pack":
            fin_allowed = self._finance_context_allowed()
            return fast_index.build_research_pack(
                self.vault,
                versions,
                args["query"],
                legacy_articles=self._legacy_articles(),
                category=args.get("category"),
                limit_topics=min(args.get("limit_topics", 6), 30),
                limit_articles=min(args.get("limit_articles", 8), 30),
                limit_passages=min(args.get("limit_passages", 10), 40),
                include_finance_feedback=fin_allowed,
                include_finance_context=bool(args.get("include_finance_context", False)) and fin_allowed,
            )
        if name == "list_human_reviews":
            from . import workflow as wf
            all_hr = wf.list_human_reviews(self.vault)
            # 严格按当前会话获准版本过滤，禁止以 allow_signed 旁路透出未授权待复核条目
            filtered = [
                {
                    **item,
                    "obsidian_uri": self._obsidian_uri(item["source_path"]) if item.get("source_path") else "",
                }
                for item in all_hr.get("items", ())
                if item["sha256"] in versions
            ]
            return {"items": filtered, "count": len(filtered)}
        if name == "list_logic_signals":
            return fast_index.list_logic_signals(
                self.vault,
                versions,
                category=args.get("category"),
                limit=args.get("limit", 30),
            )
        if name == "list_rotation_signals":
            return fast_index.list_rotation_signals(
                self.vault,
                versions,
                limit=args.get("limit", 30),
            )
        if name == "list_verifiable_claims":
            return fast_index.list_verifiable_claims(
                self.vault,
                versions,
                theme=args.get("theme"),
                limit=args.get("limit", 40),
            )
        if name == "list_tech_insights":
            return fast_index.list_tech_insights(
                self.vault,
                versions,
                category=args.get("category"),
                limit=args.get("limit", 40),
            )
        if name == "list_knowledge_topics":
            return self.list_knowledge_topics(versions, category=args.get("category"), limit=args.get("limit", 50),
                                              offset=args.get("offset", 0))
        if name == "search_knowledge":
            return self.search_knowledge(versions, args["query"], args["limit"], category=args.get("category"))
        if name == "read_knowledge_topic":
            return self.read_knowledge_topic(versions, args["topic_id"], offset=args.get("offset", 0),
                                             limit=args.get("limit", 20), newest_first=args.get("newest_first", False))
        if name == "search_questions":
            result = questions.search(self.vault, args["query"], args["limit"],
                                      visible=lambda record: self.question_allowed(record, versions))
            return {"hits": [self.question_result(record) for record in result["hits"]]}
        if name in ("read_article", "read_topic"):
            sha = args["article_sha"]
            if sha not in versions:
                article = (self._legacy_articles() or {}).get(sha) if name == "read_article" else None
                if article is None:
                    raise RequestError("local_only")
                parts = [{"text": text, "locator": {"kind": "markdown", "anchor": f"^e{number}"}}
                         for number, text in enumerate(article.parts, 1)]
                result = self._read_parts(sha, article.path, parts, args["start"], args["limit"],
                                          args.get("offset", 0))
                result["legacy"] = True
                return result
            if name == "read_article":
                return self.read_article(sha, args["start"], args["limit"], args.get("offset", 0))
            return self.read_topic(sha, args["topic_id"], args.get("offset", 0),
                                   args.get("citation_start", 1))
        if name in ("read_question", "read_discussion"):
            if name == "read_discussion" and not self.allow_discussion_read:
                raise RequestError("discussion_read_disabled")
            record = questions.read(self.vault, args["id"], args.get("revision"))
            if not self.question_allowed(record, versions):
                raise RequestError("local_only")
            if name == "read_question":
                return self.question_result(record, versions=versions)
            discussion = next((item for item in record.get("discussions", [])
                               if item["id"] == args["discussion_id"]), None)
            if discussion is None:
                raise RequestError("not_found")
            if not self.discussion_allowed(discussion, versions):
                raise RequestError("local_only")
            offset = args.get("offset", 0)
            body = discussion["body"]
            if offset > len(body):
                raise RequestError("invalid_request")
            fragment = utf8_prefix(body[offset:], ARTICLE_TEXT_BYTES)
            next_offset = offset + len(fragment)
            return {
                "id": record["id"], "revision": record["revision"],
                "discussion_id": discussion["id"], "discussion_revision": discussion["revision"],
                "body": fragment,
                "sources": self.discussion_sources(discussion),
                "next": {"offset": next_offset} if next_offset < len(body) else None,
            }
        if not self.allow_write:
            raise RequestError("write_disabled")
        body = args["body"] if name == "update_question" else args["replacement"]
        if not body.strip():
            raise RequestError("invalid_request")
        # 确认该固定研究问题版本的全部来源，保存时由存储层检查版本是否变化。
        record = questions.read(self.vault, args["id"], args["expected_revision"])
        if not self.question_allowed(record, versions):
            raise RequestError("local_only")
        return questions.save_discussion(
            self.vault, args["id"], args["expected_revision"], body,
            discussion_id=args.get("discussion_id"),
        )


SAFE_ERRORS = {
    "unknown_tool", "invalid_request", "local_only", "write_disabled", "not_found",
    "revision_changed", "revision_conflict", "invalid_vault", "review_required",
    "article_publication_changed", "requires_ocr", "user_edit_conflict", "discussion_read_disabled",
}


def tool_result(research, params):
    try:
        if not isinstance(params.get("name"), str):
            raise RequestError("invalid_request")
        data = research.call(params["name"], params.get("arguments", {}))
        payload = json.dumps(data, ensure_ascii=False)
    except RequestError as exc:
        code = str(exc)
        message = code if code in SAFE_ERRORS else "research_data_unavailable"
        return {"content": [{"type": "text", "text": message}], "isError": True}
    except DATA_ERRORS:
        return {"content": [{"type": "text", "text": "research_data_unavailable"}], "isError": True}
    return {"content": [{"type": "text", "text": payload}]}


def rpc_error(identifier, code, message):
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


class Session:
    def __init__(self, research):
        self.research = research
        self.version = None
        self.ready = False

    def dispatch(self, request):
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return rpc_error(None, -32600, "Invalid request")
        identifier = request.get("id")
        method = request.get("method")
        if not isinstance(method, str) or ("id" in request and type(identifier) not in (int, str)):
            return rpc_error(None, -32600, "Invalid request")
        if "id" not in request:
            if method == "notifications/initialized" and self.version:
                self.ready = True
            return None

        params = request.get("params", {})
        if not isinstance(params, dict):
            return rpc_error(identifier, -32602, "Invalid params")
        if method == "ping":
            result = {}
        elif method == "initialize" and self.version is None:
            version = params.get("protocolVersion")
            if not isinstance(version, str):
                return rpc_error(identifier, -32602, "Invalid params")
            self.version = version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            result = {
                "protocolVersion": self.version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "afr", "version": "1.0.0"},
            }
        elif not self.ready:
            return rpc_error(identifier, -32002, "Server not initialized")
        elif method == "tools/list":
            result = {"tools": self.research.available_tools()}
        elif method == "tools/call":
            result = tool_result(self.research, params)
        else:
            return rpc_error(identifier, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": identifier, "result": result}

    def receive(self, request):
        if not isinstance(request, list):
            return self.dispatch(request)
        if not request:
            return rpc_error(None, -32600, "Invalid request")
        # MCP 2025-03-26 and 2024-11-05 support JSON-RPC batches.
        replies = [reply for item in request if (reply := self.dispatch(item)) is not None]
        return replies or None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument("--approvals", type=Path)
    parser.add_argument("--allow-write", action="store_true")
    parser.add_argument("--allow-discussion-read", action="store_true")
    parser.add_argument("--allow-signed", action="store_true",
                        help="当 0600 许可文件显式开启 allow_signed_articles=true 时，自动开放库内全部已签发文章供检索")
    parser.add_argument("--new-articles", action="store_true",
                        help="当 0600 许可文件显式开启 allow_new_articles=true 时，自动跟随基线之后新投放的文章")
    parser.add_argument("--allow-finance-context", action="store_true",
                        help="当 0600 许可文件显式开启 allow_finance_context=true 时，允许研究包合并本机金融反馈与行业快照")
    parser.add_argument("--runtime", choices=runtime.RUNTIMES, default=None,
                        help="指定 MCP 对应的模型运行时（codex 或 antigravity），用于核对对应出站许可")
    parser.add_argument("--destination", choices=sorted(runtime.ALLOWED_DESTINATIONS), default=None,
                        help="显式指定许可文件须匹配的出站目的地")
    args = parser.parse_args()
    if args.runtime and args.destination and runtime.DESTINATIONS[args.runtime] != args.destination:
        parser.error("--runtime and --destination disagree")
    destination = args.destination or (runtime.DESTINATIONS[args.runtime] if args.runtime else "OpenAI Codex")
    session = Session(ResearchTools(args.vault.resolve(), args.approvals, args.allow_write,
                                    allow_discussion_read=args.allow_discussion_read,
                                    destination=destination,
                                    allow_signed=args.allow_signed,
                                    allow_new=args.new_articles,
                                    allow_finance_context=args.allow_finance_context))
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line.decode("utf-8"))
        except (UnicodeError, ValueError):
            response = rpc_error(None, -32700, "Parse error")
        else:
            response = session.receive(request)
        if response is not None:
            sys.stdout.buffer.write(json.dumps(response, ensure_ascii=True).encode("ascii") + b"\n")
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
