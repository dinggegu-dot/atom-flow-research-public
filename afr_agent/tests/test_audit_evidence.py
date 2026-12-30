"""独立审计中复现的原文定位与跨篇证据反例。"""
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from afr_agent import evidence_quality, intake, knowledge, material_text, presentation, semantic


class NumericEvidenceTests(unittest.TestCase):
    def test_citation_and_excerpt_keep_compound_units_and_exponents(self):
        for source, partial, complete in (
            ("合成货运年产量12万吨，同口径复核。", "产量12万", "产量12万吨"),
            ("合成队列容量2.4亿条，包含回放。", "容量2.4亿", "容量2.4亿条"),
            ("检出限约10⁻⁶，按实验室口径。", "检出限约10", "检出限约10⁻⁶"),
            ("同比提高3个百分点，按原口径计算。", "提高3个", "提高3个百分点"),
            ("产出12万 吨，计量口径不变。", "产出12万", "产出12万 吨"),
            ("合成装机容量12万千瓦，按同口径。", "容量12万", "容量12万千瓦"),
            ("合成耗电量12万千瓦时，按同口径。", "耗电量12万千瓦", "耗电量12万千瓦时"),
            ("合成晶圆产量12万片，按同口径。", "产量12万", "产量12万片"),
            ("合成原料报价12万元/吨，按同口径。", "报价12万元", "报价12万元/吨"),
            ("该机制可容纳10²台样机。", "可容纳10²", "可容纳10²台"),
        ):
            with self.subTest(source=source):
                self.assertFalse(evidence_quality.whole_quote(source, partial))
                self.assertTrue(evidence_quality.whole_quote(source, complete))
                cutoff = source.index(partial) + len(partial)
                clipped = evidence_quality.excerpt(source, cutoff)
                self.assertNotIn(partial, clipped)
                self.assertTrue(evidence_quality.whole_quote(source, clipped))
        self.assertTrue(evidence_quality.whole_quote("旧账口径12万台；新账合计12万。", "12万"))

    def test_opposite_directions_of_same_metric_cannot_be_corroboration(self):
        first = "虚构北坡站出货量同比增长8%"
        contrary = "虚构北坡站出货量同比下降6%"
        prior = self.event(first, "a", "虚构北坡调查一组")
        prior = knowledge._validated_event(prior, {(prior["sha256"], 1, 1): ("合成数据", first)}, {})
        second = self.event(contrary, "b", "虚构北坡调查二组",
                            relation="佐证", related_event=prior["id"])
        kept, issues = knowledge._related_events_isolated(
            [second], {(second["sha256"], 1, 1): ("合成数据", contrary)}, {prior["id"]: prior},
        )
        self.assertEqual(kept, [])
        self.assertEqual(issues, [{"event_index": 1, "reason": "conflicting_numeric_evidence"}])
        self.assertFalse(evidence_quality.opposing_values("站点增长8万吨", "站点下降6万台"))
        self.assertTrue(evidence_quality.opposing_values("站点增长8万吨", "站点下降6吨"))
        self.assertFalse(evidence_quality.opposing_values(first, "虚构南坡站出货量同比下降6%"))
        self.assertFalse(evidence_quality.opposing_values("三月出货同比增长8%", "四月出货同比下降6%"))
        self.assertFalse(evidence_quality.opposing_values(
            "虚构北坡站出货量同比增长8%；虚构北坡站出货量同比下降9%", contrary,
        ))
        self.assertTrue(evidence_quality.opposing_values("虚构站同比增长8%", "虚构站同比下降6%"))

    def test_green_review_cannot_publish_a_truncated_unit(self):
        text = "合成货运试验年产量12万吨，同口径复核，不含返运。"

        def group(quote):
            return {
                "title": "合成货运试验", "branch": "产量与口径", "start": 1, "end": 1,
                "summary": text, "argument": text,
                "viewpoints": [{"speaker": "虚构观测组", "kind": "reported_fact", "judgment": text,
                                "grounds": [], "conditions": [], "evidence": [{"number": 1, "quote": quote}]}],
            }

        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            vault, inbox, policy = root / "库", root / "投放", root / "许可.json"
            vault.mkdir()
            inbox.mkdir()
            (inbox / "合成数据.md").write_text(text)
            entry, = intake.scan(vault, inbox)["added"]
            sha = entry["sha256"]
            policy.touch(mode=0o600)
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
            passed = {"passed": True, "issues": []}
            fixed = group("年产量12万吨，同口径复核")
            with patch.object(semantic.codex, "run_structured", side_effect=[
                {"groups": [group("年产量12万")]}, passed, {"groups": [fixed]}, passed,
            ]) as model:
                result = semantic.process(vault, sha, policy, preserve_original=True)
            self.assertEqual(result["state"], "published")
            self.assertEqual(model.call_count, 4)
            issues = model.call_args_list[2].args[1]["issues"]
            self.assertTrue(any("截断了数字、符号或单位" in issue["detail"] for issue in issues))
            self.assertEqual(semantic.reviewed_plan(vault, sha)["groups"][0]["viewpoints"], fixed["viewpoints"])

    @staticmethod
    def event(claim, sha_char, origin, **extra):
        return dict(sha256=sha_char * 64, topic_id=1, evidence_number=1, quote=claim, claim=claim,
                    origin=origin, independence="独立", stage="试点", kind="事实",
                    date="2026-04", supersedes="", **extra)


class MaterialLocatorTests(unittest.TestCase):
    def test_long_unpunctuated_part_does_not_split_compound_quantity(self):
        text = "甲" * 34_996 + "12万吨" + "乙" * 34_999
        parts = material_text.split_long_parts([{"kind": "paragraph", "text": text, "locator": {}}])
        self.assertEqual("".join(part["text"] for part in parts), text)
        self.assertEqual(sum("12万吨" in part["text"] for part in parts), 1)
        self.assertTrue(all(len(part["text"]) <= material_text.MAX_PART_CHARS for part in parts))

    def test_missing_pptx_slide_does_not_renumber_later_source(self):
        presentation_ns = "http://schemas.openxmlformats.org/presentationml/2006/main"
        office_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        package_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
        drawing_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
        data = BytesIO()
        with ZipFile(data, "w") as archive:
            identifiers = "".join(f'<p:sldId id="{255 + n}" r:id="rId{n}"/>' for n in range(1, 4))
            archive.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{presentation_ns}" '
                             f'xmlns:r="{office_ns}"><p:sldIdLst>{identifiers}</p:sldIdLst></p:presentation>')
            links = "".join(f'<Relationship Id="rId{n}" Type="{office_ns}/slide" '
                            f'Target="slides/slide{n}.xml"/>' for n in range(1, 4))
            archive.writestr("ppt/_rels/presentation.xml.rels", f'<Relationships xmlns="{package_ns}">'
                             f'{links}</Relationships>')
            for number, text in ((1, "首张没有基线"), (3, "第三张同批复核为11%")):
                archive.writestr(f"ppt/slides/slide{number}.xml",
                                 f'<p:sld xmlns:p="{presentation_ns}" xmlns:a="{drawing_ns}"><p:cSld>'
                                 f'<p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p>'
                                 '</p:txBody></p:sp></p:spTree></p:cSld></p:sld>')

        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            vault, inbox = root / "库", root / "投放"
            vault.mkdir()
            inbox.mkdir()
            (inbox / "合成缺页.pptx").write_bytes(data.getvalue())
            result = intake.scan(vault, inbox)
            entry, = result["added"]
            archived, evidence = presentation.evidence_for(vault, entry["sha256"])
            last = evidence["parts"][-1]
            self.assertEqual(last["text"], "第三张同批复核为11%")
            self.assertEqual(last["locator"]["slide"], 3)
            fixed = (archived / "固定原文.md").read_text()
            self.assertIn("第 2 页缺少幻灯片", fixed)
            self.assertIn("第 3 页", fixed)
            self.assertEqual((archived / "原件.pptx").read_bytes(), data.getvalue())
