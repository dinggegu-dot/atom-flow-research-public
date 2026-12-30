"""超过一页的知识库、近期事件与混合授权。只使用本机合成数据。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from afr_agent import curator, knowledge, mcp
from afr_agent.library import RequestError


PUBLIC, PRIVATE = "a" * 64, "b" * 64
SECRET = "未许可的合成对照"


def identifier(n):
    return f"k-{n:024x}"


def event(n, sha=PUBLIC):
    return {
        "id": f"e-{n:024x}", "sha256": sha, "topic_id": 1, "evidence_number": 1,
        "claim": f"第{n}批复核完成。", "quote": f"第{n}批复核完成。",
        "source_path": f"合成稿{n}/固定原文.md#^e1", "origin": "样本组",
        "source_modified_ns": 1700000000000000000 + n * 86400000000000,
        "stage": "试点", "kind": "事实", "independence": "独立",
    }


def topic(n):
    return {
        "object": "沉降观测" if n == 501 else f"模拟实验{n}",
        "dimension": "取样范围", "category": "research-method", "color_index": n,
        "events": [event(n)],
    }


class TopicGrowth(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.vault, self.policy = root / "vault", root / "policy"
        self.path = self.vault / knowledge.STATE / "ledger.json"
        self.path.parent.mkdir(parents=True)
        self.policy.touch(mode=0o600)
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [PUBLIC]}))
        self.tools = mcp.ResearchTools(self.vault, self.policy)

    def test_topic_501_is_ranked_before_cutoff_and_only_one_ledger_read_is_needed(self):
        state = knowledge._state(self.path)
        state["topics"] = {identifier(n): topic(n) for n in range(1, 502)}
        latest = state["topics"][identifier(501)]
        latest["events"] = [event(501 + i) for i in reversed(range(18))]
        state["topics"][identifier(502)] = {**topic(502), "object": SECRET, "events": [event(0, PRIVATE)]}
        knowledge._save(self.path, state)
        with patch.object(mcp.ResearchTools, "_event_details", side_effect=AssertionError):
            self.assertEqual(self.tools.call("get_workflow_status", {})["authorized_knowledge_topics"], 501)
            page = self.tools.call("list_knowledge_topics", {"limit": 500})
            self.assertEqual(len(page["topics"]), 500)
            self.assertEqual(page["next"], {"offset": 500})
            last = self.tools.call("list_knowledge_topics", page["next"])
            self.assertEqual([i["topic_id"] for i in last["topics"]], [identifier(501)])
            self.assertIsNone(last["next"])
        newest = self.tools.call("read_knowledge_topic", {"topic_id": identifier(501), "limit": 2,
                                                           "newest_first": True})
        self.assertEqual(newest["events"][0]["id"], event(518)["id"])
        following = self.tools.call("read_knowledge_topic", {"topic_id": identifier(501), **newest["next"]})
        self.assertEqual(following["events"][0]["id"], event(516)["id"])
        with patch.object(knowledge, "_state", wraps=knowledge._state) as read:
            headers, count, preloaded = curator._candidate_topic_headers(
                self.vault, self.policy, "OpenAI Codex", {"沉降", "取样"}, anchor_mode=True)
            read.assert_called_once()
        self.assertEqual(count, 501)
        self.assertEqual(headers[0]["topic_id"], identifier(501))
        self.assertEqual(len(headers), 120)
        self.assertEqual(preloaded[0]["topic_id"], identifier(501))
        self.assertEqual([e["id"] for e in preloaded[0]["events"]], [event(i)["id"] for i in range(514, 519)])
        self.assertNotIn(SECRET, json.dumps([headers, preloaded], ensure_ascii=False))

    def test_curation_follows_actual_pages_when_query_results_exceed_byte_limit(self):
        items = {identifier(n): topic(n) for n in range(1, 50)}
        items[identifier(1)]["events"] = [event(n) for n in range(1, 31)]
        for tool, field, expected in (
            ("list_knowledge_topics", "topics", list(items)),
            ("read_knowledge_topic", "events", [event(i)["id"] for i in range(30, 0, -1)]),
        ):
            call = {"tool": tool, "limit": 20, "topic_id": identifier(1)}
            actual = []
            for _ in range(50):
                with patch.object(curator, "MAX_TOOL_RESULT_BYTES", 2200):
                    results, _ = curator._execute_tool_calls(
                        self.vault, self.policy, "OpenAI Codex", [call], {}, snapshot={"topics": items},
                    )
                body = results[0]["result"]
                actual += [item.get("id", item.get("topic_id")) for item in body[field]]
                if not body["next"]:
                    break
                self.assertEqual(body["next"]["start"], len(actual) + 1)
                call["start"] = body["next"]["start"]
            self.assertEqual(actual, expected)

    def test_review_keeps_old_evidence_for_every_proposed_topic_beyond_ten(self):
        items = {identifier(n): topic(n) for n in range(1, 21)}
        first = {**event(1), "claim": "试验边界" * 60 + "仅一号线，下降8%。"}
        items[identifier(12)]["events"] = [event(n) for n in range(25, 1, -1)] + [first]
        draft = {"topics": [{"topic_id": identifier(i), "events": []} for i in range(1, 13)]}
        draft["topics"][-1]["events"] = [{"supersedes": first["id"]}, {"related_event": event(2)["id"]}]
        selected = curator._referenced_topics(draft["topics"], {})
        items[identifier(20)] = None  # 未被本批触及的条目不应在核对阶段再次展开。
        catalog = curator._authorized_catalog({"topics": items}, {PUBLIC}, selected=selected)
        self.assertEqual(len(catalog), 12)
        old = curator._related_existing_for_review(draft, catalog, set(), [])
        self.assertEqual(len(old), 12)
        records = old[-1]["events"]
        self.assertEqual(records[0]["claim"], first["claim"])
        self.assertEqual([r["id"] for r in records if r.get("referenced")], [first["id"], event(2)["id"]])
        self.assertEqual([r["id"] for r in records[-8:]], [event(n)["id"] for n in range(18, 26)])

    def test_unreviewed_overflow_is_never_silently_published(self):
        draft = {"topics": [{}] * knowledge.MAX_TOPICS}
        verdict = {"approved_topic_numbers": list(range(1, knowledge.MAX_TOPICS + 1)),
                   "dropped_topic_numbers": [], "patched_topics": [], "added_topics": [{}]}
        with self.assertRaisesRegex(RequestError, "knowledge_scope_too_large"):
            curator._merge_delta_review(draft, verdict)

    def test_snapshot_keeps_content_but_never_grants_access_to_unapproved_sources(self):
        mixed = {**topic(1), "main_judgment": SECRET, "object": SECRET, "dimension": SECRET,
                 "events": [{**event(1), "origin": SECRET, "claim": SECRET, "related_event": event(3)["id"],
                             "evidence_links": [{**event(2, PRIVATE), "quote": SECRET, "relation": "佐证"}]}]}
        state = {"topics": {identifier(1): mixed}}
        tools = mcp.ResearchTools(self.vault, self.policy, knowledge_snapshot=state)
        for output in (list(tools.ranking_candidates()),
                       tools.call("read_knowledge_topic", {"topic_id": identifier(1)}),
                       curator._authorized_catalog(state, {PUBLIC})):
            rendered = json.dumps(output, ensure_ascii=False)
            self.assertNotIn(SECRET, rendered)
            self.assertNotIn(event(3)["id"], rendered)
        self.policy.chmod(0o644)
        self.assertEqual(list(tools.ranking_candidates()), [])
        with self.assertRaisesRegex(RequestError, "local_only"):
            tools.call("read_knowledge_topic", {"topic_id": identifier(1)})
        self.policy.chmod(0o600)
        self.policy.write_text(json.dumps({"destination": "Google Antigravity", "sha256": [PUBLIC]}))
        self.assertEqual(list(tools.ranking_candidates()), [])
