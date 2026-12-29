"""合成高密度长文、超限差量校读、分段中断与重放。"""
import unittest
from unittest.mock import patch

from afr_agent import curator, curator_context, dashboard, knowledge
from afr_agent.library import RequestError
from afr_agent.tests import test_questions


def accept(payload):
    return {"approved_topic_numbers": payload["expected_topic_numbers"], "dropped_topic_numbers": [],
            "patched_topics": [], "added_topics": []}


def update(vid, dimension="散热试验", tid=""):
    return {
        "topic_id": tid, "object": "机柜样本", "dimension": dimension, "category": "computing",
        "links": [{"viewpoint_id": vid, "kind": "事实", "independence": "独立", "relation": "新增"}],
    }


class CuratorContextTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_questions.QuestionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.vault = self.fixture.vault
        self.policy = self.fixture.policy

    def test_split_article_covers_every_signed_claim_once_and_resumes_after_interrupt(self):
        paragraphs = [f"机柜样本第{i}批散热试验完成，实测温度为{i + 10}摄氏度。" for i in range(1, 26)]
        sha, _ = self.fixture.article("机柜样本散热试验", "\n\n".join(paragraphs), viewpoints=True)
        briefs, _, _, _ = curator._build_source_manifest(self.vault, [sha])
        signed = briefs[0]["viewpoints"]
        self.assertEqual(len(signed), len(paragraphs))
        proposed, reviewed, completed = [], [], []
        limit = 4200

        def reply(_instructions, payload, schema):
            self.assertLessEqual(knowledge._payload_size(payload), limit)
            entry, = payload["new_articles"]
            claims = [vp["id"] for vp in entry["viewpoints"]]
            if schema == curator.CURATOR_TURN_SCHEMA:
                proposed.extend(claims)
                tid = "" if entry["article_part"] == 1 else knowledge._topic_id("机柜样本", "散热试验")
                return {"action": "commit", "tool_calls": [], "updates": [update(claims[-1], tid=tid)]}
            reviewed.append(entry["article_part"])
            if len(reviewed) == 2:
                raise OSError("synthetic review interruption")
            completed.append(claims[-1])
            return accept(payload)

        with patch.object(curator, "MAX_PAYLOAD_CHARS", limit):
            with self.assertRaisesRegex(OSError, "interruption"):
                curator.run(self.vault, [sha], self.policy, reply)
            self.assertEqual(len(completed), 1)
            resumed = curator.run(self.vault, [sha], self.policy, reply)
            replay = curator.run(self.vault, [sha], self.policy, lambda *_: self.fail("已签发片段不能重发"))
        self.assertEqual(proposed, [vp["id"] for vp in signed])
        self.assertEqual(reviewed[:3], [1, 2, 2])
        self.assertEqual(resumed["added_events"], len(completed) - 1)
        self.assertEqual(replay["added_events"], 0)
        self.assertEqual(replay["event_ids"], resumed["event_ids"])
        self.assertEqual(len(resumed["model_receipts"]), len(completed))
        self.assertIn(f"{len(completed)} 段整理与校读", dashboard._receipt_line(self.vault, resumed))
        topic, = knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"].values()
        self.assertEqual([e["viewpoint_id"] for e in topic["events"]], completed)
        self.assertEqual(topic["events"][-1]["quote"], paragraphs[-1])

    def test_delta_review_reuses_finished_segment_and_covers_all_topics(self):
        sha, _ = self.fixture.article("机柜样本", "机柜样本散热试验完成，样本温度为32摄氏度。", viewpoints=True)
        proposed, completed, reviewed = [], [], []
        dimensions = [f"试验口径{i}" for i in range(8)]
        limit = 3600

        def reply(_instructions, payload, schema):
            self.assertLessEqual(knowledge._payload_size(payload), limit)
            if schema == curator.CURATOR_TURN_SCHEMA:
                proposed.append(True)
                vid = payload["new_articles"][0]["viewpoints"][0]["id"]
                return {"action": "commit", "tool_calls": [], "updates": [update(vid, d) for d in dimensions]}
            rows = payload["draft"]["topics"]
            self.assertEqual(payload["expected_topic_numbers"], list(range(1, len(rows) + 1)))
            self.assertEqual(payload["review_scope"]["total"], 8)
            reviewed.append(rows[0]["dimension"])
            if len(reviewed) == 2:
                raise OSError("synthetic segment interruption")
            completed.extend(row["dimension"] for row in rows)
            return accept(payload)

        with patch.object(curator, "MAX_PAYLOAD_CHARS", limit):
            with self.assertRaisesRegex(OSError, "interruption"):
                curator.run(self.vault, [sha], self.policy, reply)
            self.assertFalse(knowledge._state(self.vault / knowledge.STATE / "ledger.json")["topics"])
            result = curator.run(self.vault, [sha], self.policy, reply)
        self.assertEqual(len(proposed), 1)
        self.assertEqual(reviewed[1], reviewed[2])
        self.assertEqual(completed, dimensions)
        self.assertEqual(result["topics"], len(dimensions))

    def test_oversized_query_prefers_latest_and_keeps_evidence_intact(self):
        briefs = [{"viewpoints": [{"id": "v-signed", "quote_preview": "样本同比变动为−8.5%。"}]}]
        headers = [{"topic_id": i, "object": "示例" * 32} for i in range(100)]
        preloads = [{"id": i, "quote": "历史" * 70} for i in range(10)]
        history = [{"round": i, "results": ["查询" * 270]} for i in range(3)]
        payload = curator_context.proposal(briefs, headers, len(headers), preloads, history, 0, 1300)
        self.assertLessEqual(knowledge._payload_size(payload), 1300)
        self.assertEqual(payload["new_articles"], briefs)
        self.assertEqual(payload["tool_history"], history[-1:])
        self.assertEqual(payload["omitted_tool_rounds"], [0, 1])
        self.assertEqual(len(history), 3)
        self.assertEqual(payload["candidate_existing_topics"][0], headers[0])
        self.assertEqual(payload["preloaded_topics"][0], preloads[0])
        with self.assertRaisesRegex(RequestError, "knowledge_scope_too_large"):
            curator_context.source_pages([{"viewpoints": [{"quote": "硬上限" * 80}]}], 160)

    def test_six_figure_input_preserves_card_order_and_limits(self):
        cards = [{"id": i, "evidence": [{"number": i, "text": "原文" * 450}]} for i in range(260)]
        source = {"title": "样本", "reading_limits": {"missing_pages": [6]}, "fallback_cards": cards}
        pages = curator_context.source_pages([source], 68000)
        self.assertGreaterEqual(len(pages), 4)
        self.assertEqual([row for page in pages for row in page[0]["fallback_cards"]], cards)
        for page in pages:
            self.assertLessEqual(knowledge._payload_size(page), 68000)
            self.assertEqual(page[0]["reading_limits"], source["reading_limits"])
