"""测试 AFR 双体裁路由与市场板块轮动结构化提取。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from afr_agent import rotation_genre


class RotationGenreTests(unittest.TestCase):
    def test_detect_market_rotation_with_kangxi_radicals(self) -> None:
        # 模拟 PDF/OCR 拷贝出的康熙部首（⼤盘、银⾏、⻛险、⼀）
        title = "反弹⾏情中的筹码博弈与板块轮动"
        body = (
            "今天⼤盘放量反弹，昨天银⾏下跌为硬科技与算力让路。"
            "当前仍是底部反弹阶段，不是⼤三浪主升，半仓滚动高低切，"
            "消费和电网处于低位潜伏试盘，跌破5日线控制⻛险。"
        )
        info = rotation_genre.detect_document_genre(title, body)
        self.assertEqual(info["genre"], "market_rotation")
        sig = rotation_genre.extract_rotation_signal(title, body, asof_date="2026-12-04", speaker="Mistery")
        self.assertEqual(sig["asof_date"], "2026-12-04")
        sectors = {s["sector"]: s["role"] for s in sig["sectors"]}
        self.assertIn("算力/光模块/AI硬件", sectors)
        self.assertIn("红利/银行/高股息", sectors)
        self.assertIn("电网/电力设备", sectors)
        self.assertTrue(len(sig["invalidations"]) >= 1)

    def test_detect_industrial_and_theory_canon(self) -> None:
        ind = rotation_genre.detect_document_genre(
            "人形机器人行星滚柱丝杠产业链调研纪要",
            "主机厂定点推进，2026年出货量预期提升，毛利率维持35%，良率爬坡与产能扩建是主要瓶颈。",
        )
        self.assertEqual(ind["genre"], "industrial_report")

        canon = rotation_genre.detect_document_genre(
            "Mistery趋势交易论（710页完整方法论原典）",
            "第一部分 交易哲学与理论原典。第二部分 交易体系与完整方法论总纲。",
        )
        self.assertEqual(canon["genre"], "theory_canon")

    def test_outbox_idempotent_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            sig = rotation_genre.extract_rotation_signal(
                "2026-12-04 Mistery 盘后轮动复盘",
                "今日算力光模块高位分歧兑现，大消费与银行红利逆势抗跌，半仓应对、不追高。",
                asof_date="2026-12-04",
            )
            r1 = rotation_genre.write_rotation_signal_outbox(vault, sig)
            r2 = rotation_genre.write_rotation_signal_outbox(vault, sig)
            self.assertTrue(r1["inserted"])
            self.assertFalse(r2["inserted"])
            rows = rotation_genre.read_rotation_signal_outbox(vault)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["asof_date"], "2026-12-04")


if __name__ == "__main__":
    unittest.main()
