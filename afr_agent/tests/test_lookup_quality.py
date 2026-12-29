"""本机按路径回读与 MCP 命中应回到同一段。无需真实资料或供应商。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from afr_agent import evidence_quality, library, locations, mcp, semantic
from afr_agent.tests import test_questions


class LocalLookupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.vault = self.root / "合成目录"
        self.vault.mkdir()

    def note(self, path, text):
        target = self.vault / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(text)
        return target

    def test_cli_verified_read_rejects_stale_and_mismatched_path(self):
        def cli(*args):
            result = subprocess.run([sys.executable, "-B", "-m", "afr_agent", *args, "--vault", str(self.vault)],
                                    capture_output=True, text=True, timeout=20)
            return result.returncode, json.loads(result.stdout)

        content = "## 同名\n\n第一段。\n\n^a\n\n## 同名\n\n第二段的证据。\n\n^b"
        note = self.note("笔记.md", content)
        self.note("其他.md", content.replace("证据", "批次"))
        code, data = cli("search", "--query", "证据")
        self.assertEqual(code, 0)
        hit, = data["hits"]
        self.assertTrue(parse_qs(urlparse(hit["uri"]).query)["file"][0].endswith("#^b"))
        args = ("read", "--ref", hit["ref"], "--revision", hit["revision"])
        self.assertEqual(cli(*args), cli(*args, "--path", hit["path"]))
        self.assertEqual(cli(*args, "--path", "其他.md")[1]["error"], "not_found")
        note.write_text(content.replace("证据", "不同原文"))
        self.assertEqual(cli(*args, "--path", hit["path"])[1]["error"], "revision_changed")

    def test_scopes_filter_whole_files_but_never_join_terms_across_sections(self):
        content = "## 背景\n\n试验甲。\n\n## 产能\n\n试验乙。\n\n## 产能\n\n试验丙。"
        paths = {"资料档案/条目/固定原文.md": "source", "资料库/既有/完整阅读（本轮校读）.md": "article",
                 "研究话题/检查.md": "topic", "其他/固定原文.md": "note"}
        for path in paths:
            self.note(path, content)
        self.note("资料档案/另一条/固定原文.md", "").write_bytes(b"\xff")
        self.note(".隐藏/隐藏.md", content)
        self.assertEqual(library.search(self.vault, "甲 乙", 10)["hits"], [])
        self.assertEqual(library.search(self.vault, "完整阅读 试验乙", 10)["hits"][0]["kind"], "article")
        all_hits = library.search(self.vault, "试验丙", 10)
        self.assertEqual(len(all_hits["hits"]), len(paths))
        for path, kind in paths.items():
            matches = library.search(self.vault, "试验丙", 10, scope=kind)
            self.assertEqual(matches["skipped_notes"], int(kind == "source"))
            hit, = matches["hits"]
            self.assertEqual((hit["path"], hit["kind"]), (path, kind))
            self.assertIn(hit, all_hits["hits"])
            with patch.object(library, "notes", side_effect=AssertionError):
                direct = library.read(self.vault, hit["ref"], hit["revision"], path=path)
            self.assertIn("试验丙", direct["text"])
            self.assertNotIn("试验乙", direct["text"])

    def test_direct_read_follows_validated_archive_moves_and_preserves_ref(self):
        old = "资料库/新收研报/临时 · 0123456789abcdef"
        new = "资料档案/科技与产业/签发 · 0123456789abcdef"
        path = self.note(old + "/固定原文.md", "\ufeff## 记录\r\n批次一。\r\n^e1\r\n")
        hit, = library.search(self.vault, "批次一", 2)["hits"]
        (self.vault / new).parent.mkdir(parents=True)
        path.parent.rename(self.vault / new)
        self.note(".afr/article-locations.json", json.dumps(dict(version=1, folders={old: new})))
        direct = library.read(self.vault, hit["ref"], hit["revision"], path=hit["path"])
        self.assertEqual(direct["path"], new + "/固定原文.md")
        self.assertEqual(direct["text"], "## 记录\n批次一。\n^e1")
        self.assertEqual(library.read(self.vault, hit["ref"], hit["revision"]), direct)

    def test_large_manifest_keeps_all_versions_and_rejects_ambiguous_or_invalid_moves(self):
        folders = {f"资料档案/早期收录原始标题 · {n:016x}": f"资料档案/科技与产业/新版标题 · {n:016x}"
                   for n in range(10000)}
        manifest = self.note(locations.MANIFEST,
                             json.dumps(dict(version=1, folders=folders), ensure_ascii=False))
        self.assertGreater(manifest.stat().st_size, 1024**2)
        self.assertEqual(locations.load(self.vault), folders)
        original, target = next(iter(folders.items()))
        for invalid in ({original: target + "e"}, {original: "../" + target},
                        {original: target, original.replace("早期", "另一个"): target}):
            manifest.write_text(json.dumps(dict(version=1, folders=invalid)))
            with self.assertRaisesRegex(library.RequestError, "invalid_article_locations"):
                locations.load(self.vault)
        with manifest.open("wb") as output:
            output.truncate(locations._LIMIT + 1)
        with self.assertRaisesRegex(library.RequestError, "invalid_article_locations"):
            locations.load(self.vault)

    def test_paths_outside_searchable_notes_fail_even_with_correct_reference(self):
        text = "不应读到。"
        revision = hashlib.sha256(text.encode()).hexdigest()
        hidden = self.note(".afr/私有.md", text)
        outside = self.root / "库外.md"
        outside.write_text(text)
        (self.vault / "别名.md").symlink_to(hidden)
        (self.vault / "别名目录").symlink_to(self.root, target_is_directory=True)
        self.note("正文.txt", text)
        os.mkfifo(self.vault / "管道.md")
        for path in ("../库外.md", ".afr/私有.md", str(outside), "正文.txt", "别名.md", "别名目录/库外.md",
                     "管道.md", "./正文.md", "路径//正文.md", "路径/../正文.md", "路径\0/正文.md"):
            ref = hashlib.sha256(f"{path}\0\0{0}".encode()).hexdigest()
            with self.subTest(path=path), self.assertRaisesRegex(library.RequestError, "invalid_path|not_found"):
                library.read(self.vault, ref, revision, path=path)
        self.assertEqual(library.search(self.vault, "不应读到", 10)["hits"], [])

    def test_hit_excerpt_retains_the_right_text_after_unicode_expansion_and_preserves_numbers(self):
        self.note("样例.md", "ß" * 130 + "目标段落" + "丙" * 250)
        match, = library.search(self.vault, "目标段落", 1)["hits"]
        self.assertIn("目标段落", match["excerpt"])
        for source in ("甲" * 15 + "−1234.56%" + "乙" * 36 + "命中" + "丙" * 155 + "−1234.56%" + "尾",
                       "甲" * 12 + "−1234.56%" + "乙" * 37 + "命中"):
            excerpt = evidence_quality.hit_excerpt(source, source.casefold(), source.index("命中"))
            self.assertIn("命中", excerpt)
            self.assertIn(excerpt, source)
            self.assertTrue(evidence_quality.whole_quote(source, excerpt))
            self.assertLessEqual(len(excerpt), 200)


class ArticleLinkTests(unittest.TestCase):
    def test_republished_board_and_unsigned_source_use_only_real_targets(self):
        fixture = test_questions.QuestionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        vault = fixture.vault
        sha, folder = fixture.article("测试批次", "本次试验的样本组共十台。")
        relative = folder.relative_to(vault).as_posix()
        receipt = semantic.receipt(vault, sha, "publication")
        paths = {"canvas": f"{relative}/文章白板（本轮校读）.canvas", "reading": f"{relative}/完整阅读（本轮校读）.md"}
        (folder / "文章白板.canvas").rename(vault / paths["canvas"])
        (folder / "完整阅读.md").rename(vault / paths["reading"])
        receipt.write_text(json.dumps({**json.loads(receipt.read_bytes()), "paths": paths}))
        tool = mcp.ResearchTools(vault, fixture.policy)

        def hit(scope):
            entry, = tool.call("search_articles", {"query": "样本组", "scope": scope})["hits"]
            location, = parse_qs(urlparse(entry["obsidian_uri"]).query)["file"]
            self.assertTrue((vault / location.partition("#")[0]).is_file())
            return entry, location

        entry, target = hit("all")
        self.assertEqual(entry["article_board_path"], target)
        self.assertEqual(target, paths["canvas"])
        with patch.object(semantic, "reviewed_article", side_effect=AssertionError):
            entry, target = hit("source")
        self.assertEqual(target, entry["source_path"] + "#^e1")
        (vault / paths["canvas"]).rename(folder / "另存.canvas")
        entry, target = hit("all")
        self.assertNotIn("article_board_path", entry)
        self.assertEqual(target, entry["source_path"] + "#^e1")
