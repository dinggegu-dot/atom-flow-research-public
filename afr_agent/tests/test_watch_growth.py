"""持续监听、原件投放和无模型日期补录的确定性负载与恢复测试。"""
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch
import weakref

from afr_agent import anchor_views, intake, knowledge, storage, watch_inventory, workflow
from afr_agent.library import RequestError


class LiveInventoryTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.vault, self.inbox, self.policy = (self.root / p for p in ("vault", "inbox", "policy"))
        self.vault.mkdir()
        self.inbox.mkdir()
        self.jobs = self.enterContext(workflow.WatchJobs())
        self.policy.touch(mode=0o600)
        self.permit()

    def permit(self, *shas):
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": shas}))

    def add(self, n, text=None):
        path = self.inbox / f"{n:04}.md"
        path.write_text(text or f"虚构实验第 {n} 组。")
        return path

    def test_directory_enumeration_releases_prior_inventory_without_cyclic_gc(self):
        class Prior(dict):
            pass

        self.add(1)
        prior = Prior()
        reference = weakref.ref(prior)
        intake.scan(self.vault, self.inbox, observations={}, previous_scan=prior)
        del prior
        self.assertIsNone(reference())

    def cycle(self, **kwargs):
        return workflow.cycle(self.vault, self.inbox, self.policy, jobs=self.jobs,
                              settle_seconds=kwargs.pop("settle_seconds", 0), **kwargs)

    def test_append_duplicate_and_explicit_scan_contract(self):
        for i in range(24):
            self.add(i)
        self.assertEqual(self.cycle()["collected"], 24)
        self.cycle()
        new = self.add(25)
        with patch.object(intake, "initial_state", wraps=intake.initial_state) as initial, \
                patch.object(intake, "source_bytes", wraps=intake.source_bytes) as read:
            result = self.cycle()
        self.assertEqual(result["collected"], 1)
        self.assertLessEqual(initial.call_count, 2)
        self.assertEqual(sum(call.args[0] == new.name for call in read.call_args_list), 1)
        self.add(26, new.read_text())
        replay = self.cycle()
        self.assertEqual((replay["collected"], len(replay["articles"])), (0, 25))
        with patch.object(intake, "initial_state", wraps=intake.initial_state) as initial:
            full = intake.scan(self.vault, self.inbox)
        self.assertEqual(initial.call_count, 25)
        self.assertEqual(len(full["versions"]), 25)
        self.assertEqual(len(full["pending"]), 25)

    def test_legacy_manifest_keeps_work_bounded_and_rechecks_exclusions(self):
        old = []
        for i in range(48):
            path = self.vault / f"历史{i}.md"
            path.write_text(f"第 {i} 条旧材料。")
            old.append(path.name)
        (self.vault / "资料导入清单.json").write_text(json.dumps([{"originals": old}]))
        self.add(0, (self.vault / old[0]).read_text())
        self.assertFalse(self.cycle()["articles"])
        self.add(1, "新投放内容")
        with patch.object(intake, "remember", wraps=intake.remember) as lookups:
            self.assertEqual(self.cycle()["collected"], 1)
            self.assertLessEqual(lookups.call_count, 2)
        self.cycle()
        (self.vault / old[0]).write_text("修正后的旧材料。")
        self.assertEqual(sum(self.cycle()["collected"] for _ in range(7)), 1)
        self.add(2, "修正后的旧材料。")
        self.assertEqual(self.cycle()["collected"], 0)

    def test_identical_size_and_timestamp_are_not_enough_to_reuse_bytes(self):
        path = self.add(1, "合成试验甲")
        original = path.stat()
        self.cycle()
        self.cycle()
        replacement = self.root / "replacement"
        replacement.write_text("合成试验乙")
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(replacement, path)
        self.assertEqual(self.cycle()["collected"], 1)
        path.unlink()
        self.cycle()
        path.write_text("合成试验甲")
        result = self.cycle()
        self.assertEqual(len(result["articles"]), 2)
        self.assertEqual(result["collected"], 0)

    def test_queue_replacement_and_approval_revocation(self):
        for i in range(6):
            self.add(i)
        self.cycle()
        self.cycle()
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("DELETE FROM workflow")
        self.assertEqual(len(self.cycle()["articles"]), 6)
        self.policy.chmod(0o644)
        with patch.object(workflow, "process_article", side_effect=AssertionError) as model:
            result = self.cycle()
        model.assert_not_called()
        self.assertEqual({row["error"] for row in result["articles"]}, {"local_only"})

    def test_peer_commits_in_wal_wake_status_without_reopening_every_archive(self):
        workflow.seed_baseline(self.vault, self.inbox)
        for i in range(32):
            self.add(i)
        self.cycle(new_articles=True, compact=True)
        self.cycle(new_articles=True, compact=True)
        with closing(workflow.database(self.vault)) as peer, \
                patch.object(intake, "initial_state", wraps=intake.initial_state) as initial:
            version = watch_inventory.admission_revision(peer)
            with peer:
                workflow._event(peer, "sample", "knowledge_finished")
            self.assertEqual(watch_inventory.admission_revision(peer), version)
            with patch.object(workflow, "status", wraps=workflow.status) as status:
                self.cycle(new_articles=True, compact=True)
            self.assertTrue(status.called)
            self.assertLessEqual(initial.call_count, 2)
            # 数量保持不变，但某条绑定换成了错误的目录，必须从收件箱重新确认。
            with peer:
                peer.execute("UPDATE automatic_admission SET inbox_inode=inbox_inode+1 WHERE rowid=1")
            self.assertNotEqual(watch_inventory.admission_revision(peer), version)
            self.cycle(new_articles=True, compact=True)
            self.assertGreaterEqual(initial.call_count, 32)
            self.assertEqual(peer.execute("SELECT count(*) FROM automatic_admission WHERE inbox_inode=?",
                                          (self.inbox.stat().st_ino,)).fetchone()[0], 32)

    def test_mid_cycle_commit_never_reuses_response_or_discards_unaffected_inventory(self):
        for i in range(12):
            self.add(i)
        self.cycle()
        self.add(13)
        normal = workflow.status

        def finish(vault, **options):
            response = normal(vault, **options)
            with closing(workflow.database(vault)) as other, other:
                workflow._event(other, "sample", "knowledge_finished")
            return response

        with patch.object(workflow, "status", side_effect=finish):
            self.assertEqual(self.cycle()["collected"], 1)
        self.assertIsNone(self.jobs.idle)
        self.assertIsNotNone(self.jobs.inventory)
        with patch.object(intake, "initial_state", wraps=intake.initial_state) as initial:
            self.assertEqual(len(self.cycle()["articles"]), 13)
            self.assertLessEqual(initial.call_count, 2)

    def test_unchanged_inventory_rechecks_admission_after_external_restore(self):
        for i in range(12):
            self.add(i)
        self.cycle(compact=True)
        prior = self.jobs.inventory
        self.cycle(compact=True)
        self.assertIs(self.jobs.inventory, prior)
        self.jobs.idle = None
        normal = workflow.status

        def replace_one(vault, **options):
            result = normal(vault, **options)
            with closing(workflow.database(vault)) as peer, peer:
                peer.execute("DELETE FROM workflow WHERE rowid=1")
            return result

        with patch.object(workflow, "status", side_effect=replace_one):
            self.cycle(compact=True)
        self.assertIsNone(self.jobs.inventory)
        self.assertIsNone(self.jobs.idle)
        self.assertEqual(self.cycle(compact=True)["article_totals"]["total"], 12)

    def test_knowledge_commit_between_final_database_stamps_only_invalidates_status(self):
        for i in range(24):
            self.add(i)
        self.cycle()
        saved = workflow._watch_outputs
        with closing(workflow.database(self.vault)) as peer:
            def after_commit(vault):
                with peer:
                    workflow._event(peer, "sample", "knowledge_finished")
                return saved(vault)

            with patch.object(workflow, "_watch_outputs", side_effect=after_commit), \
                    patch.object(intake, "initial_state", wraps=intake.initial_state) as opened:
                for _ in range(5):
                    self.cycle()
                    self.assertIsNone(self.jobs.idle)
                    self.assertIsNotNone(self.jobs.inventory)
                self.assertEqual(opened.call_count, 0)

    def test_admission_migration_releases_write_lock_and_rollbacks_do_not_invalidate(self):
        with closing(workflow.database(self.vault)) as db:
            self.assertFalse(db.in_transaction)
            before = watch_inventory.admission_revision(db)
            self.assertIsNotNone(before)
            with closing(workflow.database(self.vault)) as peer:
                peer.execute("PRAGMA busy_timeout=100")
                peer.execute("INSERT INTO workflow(sha256,folder,admitted) VALUES('synthetic','sample',0)")
                self.assertNotEqual(before, watch_inventory.admission_revision(peer))
                peer.rollback()
                self.assertEqual(before, watch_inventory.admission_revision(peer))
                self.assertEqual(before, watch_inventory.admission_revision(db))

    def test_restoring_only_the_binding_table_cannot_freeze_missing_admission(self):
        workflow.seed_baseline(self.vault, self.inbox)
        path = self.add(1)
        normal = workflow.watch_inventory.queue_files
        reset = []

        def restore(vault):
            if not reset:
                with closing(workflow.database(vault)) as db, db:
                    if db.execute("SELECT 1 FROM automatic_admission").fetchone():
                        db.execute("DELETE FROM automatic_admission")
                        reset.append(True)
            return normal(vault)

        with patch.object(workflow, "process_article", side_effect=RequestError("local_only")):
            with patch.object(workflow.watch_inventory, "queue_files", new=restore):
                first = self.cycle(new_articles=True)
            self.assertTrue(reset)
            self.assertEqual(len(first["articles"]), 1)
            self.assertIsNone(self.jobs.inventory)
            self.cycle(new_articles=True)
        with closing(workflow.database(self.vault)) as db:
            self.assertEqual(db.execute("SELECT sha256 FROM automatic_admission").fetchone()[0],
                             intake.digest(path.read_bytes()))

    def test_date_slot_claimed_between_listings_is_retried_without_overwrite(self):
        generic = self.inbox / "export_9.md"
        generic.write_text("后到副本")
        normal = intake.dated_names
        claimed = []

        def occupy(*args, **kwargs):
            targets = normal(*args, **kwargs)
            target = self.inbox / targets[generic][0]
            target.write_text("先到合成样本")
            claimed.append(target)
            return targets

        with patch.object(intake, "dated_names", new=occupy):
            self.assertEqual(self.cycle(rename_generic=True)["collected"], 2)
        second = self.cycle(rename_generic=True)
        self.assertEqual(second["renamed"], 1)
        self.assertFalse(generic.exists())
        self.assertEqual(claimed[0].read_text(), "先到合成样本")
        self.assertEqual(claimed[0].with_stem(claimed[0].stem + "-02").read_text(), "后到副本")
        self.assertEqual(len(self.cycle(rename_generic=True)["articles"]), 2)

    def test_named_date_history_does_not_require_one_stat_per_file(self):
        for n in range(2, 242):
            (self.inbox / f"2026年08月01日-{n:02}.md").write_text("同一份合成样本")
        self.cycle(rename_generic=True)
        self.cycle(rename_generic=True)
        path = self.inbox / "export_9.md"
        path.write_text("热追加")
        os.utime(path, (1785553200, 1785553200))
        with patch.object(os, "stat", wraps=os.stat) as probe:
            result = self.cycle(rename_generic=True)
        self.assertEqual((result["collected"], result["renamed"]), (1, 1))
        self.assertTrue((self.inbox / "2026年08月01日-242.md").is_file())
        calls = [c for c in probe.call_args_list if "dir_fd" in c.kwargs and str(c.args[0]).endswith(".md")]
        self.assertLess(len(calls), 85)

    def test_restore_between_queue_commit_and_snapshot_capture_gets_repaired(self):
        self.add(1)
        normal = workflow._maybe_refresh_fast_outputs

        def restore(vault, db, errors):
            with closing(workflow.database(vault)) as other, other:
                other.execute("DELETE FROM workflow")
            return normal(vault, db, errors)

        with patch.object(workflow, "_maybe_refresh_fast_outputs", side_effect=restore):
            self.assertFalse(self.cycle()["articles"])
        self.assertIsNone(self.jobs.inventory)
        self.assertIsNone(self.jobs.idle)
        self.assertEqual(len(self.cycle()["articles"]), 1)
        self.assertEqual(len(self.cycle()["articles"]), 1)

    def test_rollback_in_workflow_after_admission_with_same_inbox_is_not_cached(self):
        self.add(1)
        self.cycle()
        self.cycle()
        self.add(2)
        normal = workflow.status

        def restore(vault, **options):
            with closing(workflow.database(vault)) as other, other:
                other.execute("DELETE FROM workflow WHERE rowid=1")
            return normal(vault, **options)

        with patch.object(workflow, "status", side_effect=restore):
            self.assertEqual(len(self.cycle()["articles"]), 1)
        self.assertIsNone(self.jobs.inventory)
        self.assertIsNone(self.jobs.idle)
        self.assertEqual(len(self.cycle()["articles"]), 2)

    def test_changed_archive_is_preserved_and_a_failed_admission_is_rechecked(self):
        self.add(1)
        row, = self.cycle()["articles"]
        fixed = self.vault / row["folder"] / "固定原文.md"
        original = fixed.read_bytes()
        fixed.write_text("用户留下的改动")
        self.add(2)
        result = self.cycle()
        self.assertEqual(result["collected"], 1)
        self.assertEqual(result["errors"][0]["error"], "evidence_changed")
        self.assertEqual(self.cycle()["errors"][0]["error"], "evidence_changed")
        self.assertEqual(fixed.read_text(), "用户留下的改动")
        fixed.write_bytes(original)
        self.assertFalse(self.cycle()["errors"])

    def test_in_place_change_beyond_first_probe_is_eventually_seen(self):
        for i in range(72):
            self.add(i)
        self.cycle()
        self.cycle()
        path, _ = self.jobs.idle["files"][-1]
        path.write_text("原地修改，目录时间不一定变化。")
        added = sum(self.cycle()["collected"] for _ in range(3))
        self.assertEqual(added, 1)

    def test_steady_arrivals_do_not_starve_a_distant_in_place_edit(self):
        for n in range(172):
            self.add(n, "重复的合成样本")
        self.cycle()
        self.cycle()
        target, _ = self.jobs.idle["files"][160]
        target.write_text("同时原地换掉的合成内容。")
        collected = 0
        for n in range(4):
            # 名称排在最前，不能因此让轮转队列回到起点。
            (self.inbox / f"000-新增{n}.md").write_text(f"本轮另一个样本{n}")
            collected += self.cycle()["collected"]
        self.assertEqual(collected, 5)
        self.assertEqual(self.jobs.inventory.observed["confirmed"][target][1], intake.digest(target.read_bytes()))

    def test_incremental_stat_budget_and_replaced_directory(self):
        folder = self.inbox / "子目录"
        folder.mkdir()
        for n in range(512):
            (folder / f"{n}.md").write_text("同一份旧样本")
        self.cycle()
        self.cycle()
        self.add(900)
        original_stat = os.stat
        checked = []

        def stat_probe(name, *args, **kwargs):
            if "dir_fd" in kwargs and str(name).endswith(".md"):
                checked.append(name)
            return original_stat(name, *args, **kwargs)

        with patch.object(intake.os, "stat", new=stat_probe):
            self.assertEqual(self.cycle()["collected"], 1)
        self.assertLessEqual(len(checked), 72)
        folder.rename(self.root / "旧目录")
        folder.mkdir()
        (folder / "400.md").write_text("替换目录中的新内容")
        self.assertEqual(self.cycle()["collected"], 1)
        self.assertEqual(len(self.jobs.inventory.observed["files"]), 2)

    def test_arrival_after_listing_before_directory_stat_is_not_lost(self):
        for folder in (self.inbox, self.inbox / "内层"):
            folder.mkdir(exist_ok=True)
            target = folder / ("列表生成后" + folder.name + ".md")
            identity = folder.stat().st_ino
            enumerate_directory = os.scandir

            class Entries(list):
                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    pass

            def arriving(fd):
                with enumerate_directory(fd) as entries:
                    result = Entries(entries)
                if isinstance(fd, int) and os.fstat(fd).st_ino == identity and not target.exists():
                    target.write_text(f"新到合成样本 {folder.name}")
                return result

            with self.subTest(folder=folder.name):
                with patch.object(intake.os, "scandir", new=arriving):
                    first = self.cycle()
                self.assertTrue(target.exists())
                self.assertEqual(first["collected"] + self.cycle()["collected"], 1)
                self.assertEqual(self.cycle()["collected"], 0)

    def test_busy_cycle_does_not_sweep_or_launch_empty_knowledge_jobs(self):
        path = self.add(1)
        sha = intake.digest(path.read_bytes())
        self.permit(sha)
        started, release = Event(), Event()

        def blocked(*args, **kwargs):
            started.set()
            release.wait(5)
            raise RequestError("local_only")

        with patch.object(workflow, "process_article", new=blocked), \
                patch.object(workflow, "_knowledge_worker", side_effect=AssertionError) as knowledge_worker:
            try:
                self.cycle()
                self.assertTrue(started.wait(2))
                with patch.object(workflow, "scan", side_effect=AssertionError):
                    self.cycle()
                second = self.add(2)
                self.assertEqual(self.cycle()["collected"], 1)
                second.write_text("原地写入，同一个目录。")
                self.assertEqual(self.cycle()["collected"], 1)
                knowledge_worker.assert_not_called()
            finally:
                release.set()

    def test_waiting_for_long_article_never_spins_up_empty_knowledge_workers(self):
        fast, slow = "a" * 64, "b" * 64
        self.permit(fast, slow)
        now = time.time()
        with closing(workflow.database(self.vault)) as db:
            with db:
                db.executemany("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES(?,?,?,?)",
                               ((fast, "已签发", int(now) - 180, "ready"), (slow, "长文", int(now), "admitted")))
                db.execute("INSERT INTO workflow_events(scope,kind,at) VALUES(?, 'article_signed', ?)",
                           (fast, now))
            for mode, seconds in (("curator", 30), ("batch", 120)):
                with self.subTest(mode=mode), workflow.WatchJobs(knowledge_workers=1) as jobs, \
                        patch.object(jobs._knowledge_pool, "submit") as submit:
                    for _ in range(10):
                        jobs.schedule_knowledge(self.vault, self.policy, knowledge_mode=mode, db=db)
                    self.assertEqual(jobs._next_retry, now + seconds)
                    submit.assert_not_called()
                    with patch.object(workflow.time, "time", return_value=now + seconds), \
                            patch.object(workflow, "_in_final_review", return_value=True):
                        jobs._next_retry = None
                        jobs.schedule_knowledge(self.vault, self.policy, knowledge_mode=mode, db=db)
                        self.assertEqual(jobs._next_retry, now + seconds + 5)
                        submit.assert_not_called()
                    with patch.object(workflow.time, "time", return_value=now + seconds + 5):
                        jobs.schedule_knowledge(self.vault, self.policy, knowledge_mode=mode, db=db)
                    submit.assert_called_once()

    def test_full_slots_and_retry_delay_do_not_probe_quota_or_leave_an_old_local_only_label(self):
        shas = [intake.digest(self.add(n).read_bytes()) for n in range(5)]
        self.cycle()
        self.permit(*shas[:4])
        with closing(workflow.database(self.vault)) as db, workflow.WatchJobs(article_workers=1) as jobs, \
                patch.object(jobs, "_effective_article_limit", return_value=1) as quota, \
                patch.object(jobs._article_pool, "submit") as submit:
            with db:
                db.execute("UPDATE workflow SET next_at=?,error='codex_timeout' WHERE sha256=?",
                           (time.time() + 600, shas[0]))
            for _ in range(4):
                jobs.schedule_articles(self.vault, db, self.policy, True)
            quota.assert_called_once()
            submit.assert_called_once()
            self.assertEqual(submit.call_args.args[2], shas[1])
            self.assertEqual(dict(db.execute("SELECT sha256,error FROM workflow")),
                             dict(zip(shas, ["codex_timeout", None, None, None, "local_only"])))
            jobs.articles.clear()
            self.permit(shas[0])
            jobs.schedule_articles(self.vault, db, self.policy, True)
            quota.assert_called_once()
            self.assertGreater(jobs._next_retry, time.time())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM workflow WHERE error='local_only'").fetchone()[0], 4)

    def test_knowledge_grace_uses_only_the_last_eligible_source(self):
        shas = [f"{n:064x}" for n in range(8)]
        allowed = set(shas[:-1])
        with closing(workflow.database(self.vault)) as db, \
                patch.object(workflow, "_in_final_review", return_value=True) as reviewer:
            with db:
                db.executemany("INSERT INTO workflow(sha256,folder,admitted,error) VALUES(?,'',1,?)",
                               zip(shas, (None, None, None, 'requires_ocr', 'review_requires_human',
                                          'codex_timeout', 'invalid_request', None)))
                db.execute("UPDATE workflow SET next_at=90 WHERE sha256=?", (shas[5],))
                db.execute("UPDATE workflow SET attempts=99 WHERE sha256=?", (shas[6],))
            self.assertFalse(workflow._knowledge_rows(db, allowed))
            with db:
                db.execute("UPDATE workflow SET phase='ready' WHERE sha256=?", (shas[0],))
            ready = workflow._knowledge_rows(db, allowed)
            self.assertEqual(len(ready), 1)
            def release_at(now):
                return workflow._new_knowledge_at(self.vault, db, allowed, ready, "curator", now)
            self.assertEqual(release_at(31), 31)
            reviewer.assert_not_called()
            allowed.remove(shas[2])
            self.assertEqual(release_at(31), 36)
            reviewer.assert_called_once_with(self.vault, shas[1])
            allowed.remove(shas[1])
            self.assertEqual(release_at(15), 15)

    def test_bound_listener_does_not_sleep_on_a_second_file_still_being_written(self):
        workflow.seed_baseline(self.vault, self.inbox)
        self.add(1)
        self.add(2)
        original = intake.scan

        def simulate_partial(*args, **kwargs):
            result = original(*args, **kwargs)
            result["settling"] = 1
            return result

        with patch.object(workflow, "scan", side_effect=simulate_partial), \
                patch.object(workflow.time, "sleep", side_effect=AssertionError), \
                patch.object(workflow, "process_article", side_effect=RequestError("local_only")):
            result = self.cycle(new_articles=True)
        self.assertEqual((result["settling"], result["collected"]), (1, 2))
        self.assertFalse(self.jobs.inventory.complete)

    def test_listing_failure_retries_the_subtree_without_losing_the_sibling(self):
        folder = self.inbox / "慢目录"
        folder.mkdir()
        (folder / "新内容.md").write_text("内层新稿")
        self.add(9)
        normal = os.scandir

        def flaky(fd):
            if isinstance(fd, int) and os.fstat(fd).st_ino == folder.stat().st_ino:
                raise OSError("simulated EIO")
            return normal(fd)

        with patch.object(intake.os, "scandir", new=flaky):
            first = self.cycle()
        self.assertEqual(first["collected"], 1)
        self.assertEqual(first["errors"], [dict(file="慢目录", error="directory_unreadable")])
        self.assertEqual(self.cycle()["collected"], 1)
        self.assertFalse(self.cycle()["errors"])

    def test_temporarily_inaccessible_subfolder_wakes_without_a_new_parent_entry(self):
        child = self.inbox / "暂不可读"
        child.mkdir()
        self.cycle()
        (child / "新稿.md").write_text("恢复后应当可读。")
        self.add(7)
        real_open = os.open

        def deny(name, *args, **kwargs):
            if name == child.name:
                raise PermissionError("synthetic")
            return real_open(name, *args, **kwargs)

        with patch.object(intake.os, "open", new=deny):
            state = self.cycle()
            self.assertEqual(state["errors"], [{"file": child.name, "error": "directory_unreadable"}])
            self.assertEqual(state["collected"], 1)
        state = self.cycle()
        self.assertEqual(state["collected"], 1)
        self.assertFalse(state["errors"])
        self.assertEqual(len(self.cycle()["articles"]), 2)

    def test_failed_or_unstable_paths_and_symlinks_do_not_augment_a_snapshot(self):
        path = self.add(1)
        self.assertEqual(self.cycle(settle_seconds=3600)["settling"], 1)
        self.assertNotIn(path, self.jobs.inventory.observed["confirmed"])
        self.assertIsNotNone(self.jobs._settle_at)
        self.assertEqual(self.cycle()["collected"], 1)
        alias = self.inbox / "alias.md"
        alias.symlink_to(path)
        self.assertEqual(self.cycle()["collected"], 0)
        self.assertNotIn(alias, self.jobs.inventory.observed["confirmed"])
        (self.vault / "指向投放").symlink_to(self.inbox)
        (self.vault / "指向库内").symlink_to(self.vault / ".afr")
        for name in ("../inbox/0001.md", "指向投放/0001.md", "指向库内/intake.sqlite",
                     str(self.inbox / "0001.md"), "invalid\x00path", "不存在/../../越界"):
            with self.subTest(name=name), self.assertRaisesRegex(RequestError, "invalid_path"):
                intake.inside(self.vault, name)

    def test_streaming_hash_limits_and_mid_read_changes(self):
        path = self.add(1, "段" * 250000)
        self.assertEqual(intake.source_digest(path), intake.digest(path.read_bytes()))
        with patch.object(intake, "MAX_BYTES", 100), self.assertRaisesRegex(RequestError, "unsupported_file"):
            intake.source_digest(path)
        with self.assertRaisesRegex(RequestError, "file_in_progress"), intake._stable_file(path, None) as (file, size):
            file.read(size)
            path.write_text("写入中的文件")


class SourceDates(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.vault, inbox = root / "vault", root / "inbox"
        self.vault.mkdir()
        inbox.mkdir()
        sample = inbox / "合成.md"
        sample.write_text("仅供合成测试。")
        self.inbox = inbox
        self.sha = intake.scan(self.vault, inbox)["added"][0]["sha256"]
        self.path = self.vault / knowledge.STATE / "ledger.json"
        self.path.parent.mkdir(parents=True)
        state = knowledge._state(self.path)
        state["view_mode"] = anchor_views.VIEW_MODE
        self.modified = sample.stat().st_mtime_ns
        state["topics"]["k-test"] = {"events": [{"sha256": self.sha, "source_modified_ns": self.modified,
                                                "published_at": "2026-01-01"}]}
        knowledge._save(self.path, state)
        self.index = knowledge.SourceDateIndex()

    def sync(self, changed):
        knowledge.refresh_views(self.vault, source_dates_changed=True, date_index=self.index, changed_sources=changed)

    def test_no_layout_or_reread_on_unrelated_arrival_and_replace_invalidates_cache(self):
        with patch.object(knowledge, "_projections", side_effect=AssertionError):
            self.sync({"b" * 64})
            with patch.object(knowledge, "_state", side_effect=AssertionError):
                self.sync({"c" * 64})
        state = knowledge._state(self.path)
        del state["topics"]["k-test"]["events"][0]["source_modified_ns"]
        knowledge._save(self.path, state)

        def previous(vault, topics, *args, **kwargs):
            self.assertNotIn("source_modified_ns", topics["k-test"]["events"][0])
            return {"previous": b"protected"}

        with patch.object(knowledge, "_projections", side_effect=previous), \
                patch.object(knowledge, "_publish", return_value=[]) as publish:
            self.sync({"d" * 64})
            self.assertEqual(publish.call_args.args[3], {"previous": b"protected"})
            self.assertEqual(publish.call_args.kwargs["selected"], {"k-test"})
            event = publish.call_args.args[2]["topics"]["k-test"]["events"][0]
            self.assertEqual(event["source_modified_ns"], self.modified)

    def test_external_database_date_repair_is_seen_in_live_watch(self):
        with workflow.WatchJobs() as jobs:
            def cycle():
                return workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)

            (self.inbox / "追加.md").write_text("无关样本")
            cycle()
            cycle()
            self.assertIn(self.sha, jobs.dates.sources)
            with closing(storage.connect(self.vault / ".afr/intake.sqlite")) as db, db:
                db.execute("UPDATE source_times SET modified_ns=1 WHERE sha=?", (self.sha,))
            (self.inbox / "再次追加.md").write_text("另一份无关样本")
            with patch.object(knowledge, "_projections", return_value={}), \
                    patch.object(knowledge, "_publish", return_value=[]) as publish:
                self.assertEqual(cycle()["collected"], 1)
                self.assertEqual(publish.call_args.kwargs["selected"], {"k-test"})
                self.assertEqual(publish.call_args.args[2]["topics"]["k-test"]["events"][0]["source_modified_ns"], 1)

    def test_unrelated_intake_writes_do_not_trigger_date_rebuilds(self):
        with workflow.WatchJobs() as jobs:
            def cycle():
                return workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)

            cycle()
            with closing(storage.connect(self.vault / ".afr/intake.sqlite")) as db, db:
                db.execute("CREATE TABLE unrelated(id INTEGER PRIMARY KEY)")
            with patch.object(knowledge, "refresh_views", side_effect=AssertionError):
                cycle()
                cycle()

    def test_first_date_check_keeps_inbox_inventory_for_the_next_tick(self):
        with workflow.WatchJobs() as jobs:
            def cycle():
                return workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)

            cycle()
            (self.inbox / "追加.md").write_text("旧事件不变")
            self.assertEqual(cycle()["collected"], 1)
            self.assertIsNotNone(jobs.inventory)
            # 旧版只读连接会留下长度为零的 WAL，不含新增页。
            wal = self.vault / ".afr/intake.sqlite-wal"
            wal.touch()
            self.assertEqual(wal.stat().st_size, 0)
            with patch.object(workflow, "scan", side_effect=AssertionError):
                self.assertFalse(cycle()["collected"])
            before = watch_inventory.queue_files(self.vault)
            with closing(storage.connect(self.vault / ".afr/intake.sqlite")) as writer:
                with writer:
                    writer.execute("UPDATE source_times SET modified_ns=5 WHERE sha=?", (self.sha,))
                self.assertGreater(wal.stat().st_size, 0)
                self.assertNotEqual(watch_inventory.queue_files(self.vault), before)
                with patch.object(knowledge, "_projections", return_value={}), \
                        patch.object(knowledge, "_publish", return_value=[]) as publish:
                    cycle()
                    self.assertEqual(publish.call_args.args[2]["topics"]["k-test"]["events"][0]["source_modified_ns"], 5)

    def test_clock_observes_delete_and_reinsert_even_when_row_count_is_constant(self):
        with workflow.WatchJobs() as jobs:
            def cycle():
                return workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)

            cycle()
            with closing(storage.connect(self.vault / ".afr/intake.sqlite")) as db, db:
                db.execute("DELETE FROM source_times WHERE sha=?", (self.sha,))
                db.execute("INSERT INTO source_times VALUES(?,42)", (self.sha,))
            with patch.object(knowledge, "_projections", return_value={}), \
                    patch.object(knowledge, "_publish", return_value=[]) as publish:
                cycle()
                event = publish.call_args.args[2]["topics"]["k-test"]["events"][0]
                self.assertEqual(event["source_modified_ns"], 42)

    def test_late_date_update_is_not_remembered_as_already_applied(self):
        with workflow.WatchJobs() as jobs:
            def cycle():
                return workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0)

            (self.inbox / "追加.md").write_text("首篇无关样本")
            cycle()
            cycle()
            normal = workflow._maybe_refresh_fast_outputs

            def restore(vault, db, errors):
                with closing(storage.connect(self.vault / ".afr/intake.sqlite")) as other, other:
                    other.execute("UPDATE source_times SET modified_ns=2 WHERE sha=?", (self.sha,))
                return normal(vault, db, errors)

            (self.inbox / "再次追加.md").write_text("又有一份独立样本")
            with patch.object(workflow, "_maybe_refresh_fast_outputs", side_effect=restore):
                cycle()
            self.assertIsNone(jobs.idle)
            with patch.object(knowledge, "_projections", return_value={}), \
                    patch.object(knowledge, "_publish", return_value=[]) as publish:
                self.assertEqual(cycle()["collected"], 0)
                self.assertEqual(publish.call_args.args[2]["topics"]["k-test"]["events"][0]["source_modified_ns"], 2)

    def test_concurrent_writer_cannot_lose_dirty_mark(self):
        with (self.path.parent / "lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.sync({self.sha})
        self.assertTrue((self.vault / knowledge.VIEWS_DIRTY).exists())
