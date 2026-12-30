"""无损存量知识主题归并迁移器：将平铺碎片主题收敛为核心产业链母题底座（anchor-tree-v1）。"""

from collections import defaultdict
from copy import copy
import fcntl
import os
import stat
import tempfile
from pathlib import Path

from . import anchor_views, dashboard, fast_index, knowledge, legacy_mcp, semantic, storage, vault_links
from .intake import digest, inside, source_bytes
from .native_files import rename_exclusive as _rename_exclusive
from .library import RequestError


_FREE_NOTE = "\n## 自由笔记\n".encode()


def _projection_path(vault, relative):
    # 即使旧账本的路径有误，清理范围也不能越出知识总结目录。
    if relative == anchor_views.BRIEF_PATH:
        return inside(vault, relative)
    path = Path(relative)
    if (not relative.startswith(knowledge.ROOT + "/") or ".." in path.parts
            or path.as_posix() != relative or path.suffix not in {".md", ".canvas", ".base"}):
        raise RequestError("invalid_path")
    return inside(vault, relative)


def _plan_migration(vault, state, destinations, topic_notes):
    """核对整批来源与目标。任一旧文件有无法交接的手改时，连同它引用的旧文件一起保留。"""
    tracked = state["projections"]
    ready, notes, protected = {}, {}, []
    for rel in sorted(set(tracked) | destinations | topic_notes.keys()):
        if rel not in destinations and not rel.startswith(knowledge.ROOT + "/"):
            continue
        try:
            path = _projection_path(vault, rel)
            if rel not in tracked:
                if path.exists():
                    protected.append(rel)
                continue
            try:
                raw = source_bytes(path)
            except FileNotFoundError:
                if rel in destinations:
                    protected.append(rel)
                continue
            actual = digest(raw)
            if rel.endswith(".md"):
                prefix, _, suffix = knowledge._checked_markdown(raw, state, rel)
                if rel not in destinations:
                    if prefix or (suffix and not suffix.startswith(_FREE_NOTE)):
                        raise RequestError("user_edit_conflict")
                    body = suffix[len(_FREE_NOTE):]
                    if body:
                        if rel not in topic_notes:
                            raise RequestError("user_edit_conflict")
                        notes[rel] = len(body)
            elif actual != tracked[rel]:
                # 结构合法并不能证明白板内容、坐标与生成时一致。
                raise RequestError("user_edit_conflict")
            if rel not in destinations:
                ready[rel] = actual
        except (OSError, RequestError):
            protected.append(rel)
    return ready, notes, protected


def _referenced_old_paths(vault, candidates, *, previous=None, moves=None):
    """首遍只查保留的手写区与外部引用。新视图发布后，再按实际文档核验一次。"""
    if not candidates:
        return []
    lookup = vault_links.Vault(vault, cache=False)
    retiring = {vault_links.normalized(rel): rel for rel in candidates}
    managed = {vault_links.normalized(rel): rel for rel in previous["projections"]} if previous else {}
    blocked = set()
    for rel in lookup.documents:
        key = vault_links.normalized(rel)
        try:
            if key in managed:
                if not rel.endswith(".md"):
                    continue
                prefix, _, suffix = knowledge._checked_markdown(
                    source_bytes(_projection_path(vault, rel)), previous, managed[key])
                links = vault_links.refs((prefix + b"\n" + suffix).decode("utf-8"))
            elif key in retiring:
                continue
            else:
                links = lookup.document_refs(rel)
            for raw in links:
                target, _, error = lookup.locate(rel, raw)
                if error:
                    continue
                retiring_path = retiring.get(vault_links.normalized(target))
                if retiring_path:
                    blocked.add(retiring_path)
                elif moves and managed.get(key) in moves:
                    # 自由笔记原样搬迁后，相对链接仍需指向原件，不能改写用户的链接。
                    if lookup.locate(moves[managed[key]], raw)[0] != target:
                        blocked.add(rel)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # 文件不可读时无法证明引用安全，不自动移除它可能依赖的旧入口。
            blocked.add(rel)
    return sorted(blocked)


def _link_identity(link):
    required = {"sha256", "topic_id", "evidence_number", "quote", "origin"}
    if not isinstance(link, dict) or not required <= link.keys():
        # 旧格式可能不含完整的签发指针。逐字相同才能去重，不能猜测缺失来源。
        return ("legacy", semantic.fingerprint(link))
    return knowledge._evidence_identity(link), link.get("relation")


def _dedupe_events(raw_events):
    """按事件 ID 与核心语义指针去重合并事件，保留全部原 ID、出处与证据链。"""
    by_id = {}
    by_sig = {}
    signatures = {}
    aliases = {}
    ordered = sorted(
        raw_events,
        key=lambda e: (
            e.get("source_modified_ns") is None,
            e.get("source_modified_ns") or 0,
            str(e.get("recorded_at") or ""),
            str(e.get("id") or ""),
        ),
    )
    for raw in ordered:
        ev = dict(raw)
        eid = ev.get("id", "")
        sig = knowledge.event_signature(ev)
        # 旧 ID 去掉过数字符号，不能据此吞掉相反的结论。预检失败时原账本和手写区尚未写入。
        if not eid or signatures.setdefault(eid, sig) != sig:
            raise RequestError("conflicting_event_identity")
        existing_id = None
        if eid in by_id:
            existing_id = eid
        elif sig[0] and sig in by_sig:
            existing_id = by_sig[sig]

        if existing_id is not None:
            aliases[eid] = existing_id
            prev = by_id[existing_id] = knowledge.preserve_quotes(by_id[existing_id], ev)
            # 若合并来源带有 extension_label 或额外佐证链接，保留补全。
            if ev.get("extension_label") and not prev.get("extension_label"):
                prev["extension_label"] = ev["extension_label"]
            if ev.get("evidence_links"):
                seen_links = {_link_identity(link) for link in (prev.get("evidence_links") or ())}
                merged_links = list(prev.get("evidence_links") or ())
                for lnk in ev["evidence_links"]:
                    key = _link_identity(lnk)
                    if key not in seen_links:
                        seen_links.add(key)
                        merged_links.append(lnk)
                prev["evidence_links"] = merged_links
            continue

        by_id[eid] = ev
        if sig[0]:
            by_sig[sig] = eid

    # 修正内部引用指针
    for ev in by_id.values():
        for field in ("related_event", "supersedes"):
            ref = ev.get(field)
            if ref and ref in aliases and aliases[ref] != ev["id"]:
                ev[field] = aliases[ref]
    return list(by_id.values())


def _pick_summary_fields(member_topics, anchor_spec, merged_events):
    """基于成员主题已核验的摘要字段合成母题核心研判、跟踪范围、近期变化与待核路标。"""
    ranked = sorted(
        member_topics,
        key=lambda t: (anchor_views.topic_latest_dates(t)[2], len(t.get("events", ()))),
        reverse=True,
    )
    main_judgment = (anchor_spec.get("main_judgment") or "").strip()
    if not main_judgment:
        for t in ranked:
            mj = (t.get("main_judgment") or "").strip()
            if mj:
                main_judgment = mj
                break
    if not main_judgment and merged_events:
        newest = max(merged_events, key=anchor_views._event_sort_key_desc)
        main_judgment = knowledge._headline(newest)

    overview = (anchor_spec.get("overview") or "").strip()
    if not overview:
        parts = []
        for t in ranked:
            ov = (t.get("overview") or "").strip()
            if ov and ov not in parts:
                parts.append(ov)
            if len(parts) >= 2:
                break
        overview = "；".join(parts) if parts else f"跟踪{anchor_spec['object']}的{anchor_spec['dimension']}。"

    change_summary = (anchor_spec.get("change_summary") or "").strip()
    if not change_summary:
        for t in ranked:
            cs = (t.get("change_summary") or "").strip()
            if cs:
                change_summary = cs
                break

    follow_up = (anchor_spec.get("follow_up") or "").strip()
    if not follow_up:
        fparts = []
        for t in ranked:
            fu = (t.get("follow_up") or "").strip()
            if fu and fu not in fparts:
                fparts.append(fu)
            if len(fparts) >= 2:
                break
        follow_up = "；".join(fparts)

    return {
        "main_judgment": knowledge._short(main_judgment, knowledge.TOPIC_CARD_FIELDS["main_judgment"]),
        "overview": knowledge._short(overview, knowledge.TOPIC_CARD_FIELDS["overview"]),
        "change_summary": knowledge._short(change_summary, knowledge.TOPIC_CARD_FIELDS["change_summary"]),
        "follow_up": knowledge._short(follow_up, knowledge.TOPIC_CARD_FIELDS["follow_up"]),
    }


def validate_plan(ledger_topics: dict, plan: dict):
    """严格核对归并方案：确保原账本每一个主题均有且仅有一个明确去向，杜绝遗漏或重复归属。"""
    if not isinstance(plan, dict) or plan.get("version") != 1:
        raise RequestError("invalid_consolidation_plan")
    anchors = plan.get("anchors") or []
    observations = plan.get("observations") or []
    legacy_archive = plan.get("legacy_archive") or []
    anchor_keys = set()
    assigned = {}

    def claim_tid(tid, role):
        if tid not in ledger_topics:
            raise RequestError(f"unknown_topic_in_plan:{tid}")
        if tid in assigned:
            raise RequestError(f"duplicate_topic_in_plan:{tid}:{assigned[tid]}->{role}")
        assigned[tid] = role

    for anchor in anchors:
        key = anchor.get("key")
        if not key or key in anchor_keys:
            raise RequestError(f"invalid_anchor_key:{key}")
        anchor_keys.add(key)
        cat = anchor.get("category")
        if cat not in knowledge.CATEGORIES:
            raise RequestError(f"invalid_anchor_category:{key}:{cat}")
        if not (anchor.get("short_title") or "").strip():
            raise RequestError(f"missing_short_title:{key}")
        claim_tid(anchor["primary_topic_id"], f"anchor_primary:{key}")
        for mid in anchor.get("merge_topic_ids") or ():
            claim_tid(mid, f"anchor_merge:{key}")
        for ext in anchor.get("extensions") or ():
            claim_tid(ext["topic_id"], f"anchor_ext:{key}")

    for obs in observations:
        claim_tid(obs["topic_id"], "observation")

    for leg in legacy_archive:
        claim_tid(leg["topic_id"], "legacy_archive")
        target_key = (leg.get("merge_into_key") or "").strip()
        if target_key and target_key not in anchor_keys:
            raise RequestError(f"unknown_legacy_merge_target:{leg['topic_id']}:{target_key}")

    missing = sorted(set(ledger_topics) - set(assigned))
    if missing:
        raise RequestError(f"unassigned_topics:{len(missing)}:{missing[0]}")
    return True


def _retiring_name(rel, expected):
    return ".afr-retiring-" + digest((rel + "\n" + expected).encode())


def _retire(target, rel, expected, *, recover=False, destination=None):
    """只清理实际移出的旧件。核验失败时不覆盖原路径上的新保存版本。"""
    name, staged = target.name, _retiring_name(rel, expected)
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if recover:
            # 按原计划续跑时，先还原中断前尚未核验的文件，再走整批预检。
            _rename_exclusive(staged, name, directory)
            return
        _rename_exclusive(name, staged, directory)
        try:
            before = os.stat(staged, dir_fd=directory, follow_symlinks=False)
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or digest(source_bytes(staged, dir_fd=directory)) != expected):
                raise RequestError("user_edit_conflict")
            after = os.stat(staged, dir_fd=directory, follow_symlinks=False)
            if (before != after or before.st_ctime_ns != after.st_ctime_ns
                    or before.st_mtime_ns != after.st_mtime_ns):
                raise RequestError("user_edit_conflict")
            try:
                os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                # 保留原 inode。编辑器晚到的写入也落到库外旧件，不能用复制后删除代替。
                destination.mkdir(parents=True, exist_ok=True, mode=0o700)
                archive = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    _rename_exclusive(staged, name, directory, destination_fd=archive)
                finally:
                    os.close(archive)
                return
            raise RequestError("user_edit_conflict")
        except BaseException:
            # 原路径已被重建时保留两份，下一轮仍会报告冲突。
            try:
                _rename_exclusive(staged, name, directory)
            except OSError:
                pass
            raise
    finally:
        os.close(directory)


def _cleanup_old_projections(vault: Path, old_projections: dict, state: dict, *, recovery=None):
    """仅清理已交接且与预检时逐字节一致的旧文件。先全批复核，移除前再次检查。"""
    root = inside(vault, knowledge.ROOT)
    targets, skipped = {}, []
    for rel, expected in old_projections.items():
        if rel in (knowledge.INDEX, knowledge.OVERVIEW) or not rel.startswith(knowledge.ROOT + "/"):
            continue
        try:
            target = _projection_path(vault, rel)
            if rel in state["projections"]:
                skipped.append(rel)
                continue
            staged = target.with_name(_retiring_name(rel, expected))
            if staged.exists() or staged.is_symlink():
                if staged.is_symlink() or not staged.is_file():
                    skipped.append(rel)
                    continue
                _retire(target, rel, expected, recover=True)
            if digest(source_bytes(target)) != expected:
                skipped.append(rel)
            else:
                targets[rel] = target
        except FileNotFoundError:
            # 上一次清理可能已移走该份，仍需检查剩余文件。
            continue
        except (OSError, RequestError):
            skipped.append(rel)
    if skipped or not targets:
        return 0, skipped

    # 临时换名只用于捕获并发保存。已交接的原件永久留在库外，不在库内生成备份。
    if vault == vault.parent:
        return 0, list(targets)
    try:
        retired = Path(tempfile.mkdtemp(prefix=".afr-retired-", dir=vault.parent))
    except OSError:
        return 0, list(targets)
    if recovery is not None:
        recovery["retired_directory"] = str(retired)
    removed = 0
    for rel, target in targets.items():
        try:
            if digest(source_bytes(_projection_path(vault, rel))) != old_projections[rel]:
                skipped.append(rel)
                continue
            _retire(target, rel, old_projections[rel], destination=retired / Path(rel).parent)
            removed += 1
        except (OSError, RequestError):
            skipped.append(rel)
            continue
        for folder in target.parents:
            if folder == root:
                break
            try:
                folder.rmdir()
            except OSError:
                break
    return removed, skipped


def _prepare_consolidation(vault, state, plan):
    old_topics = state.get("topics") or {}
    validate_plan(old_topics, plan)

    # 1. 记录原笔记去向，手写区内容在核验正文边界后按字节读取。
    old_path_map = knowledge._topic_path_map(old_topics, state=state)
    old_notes = {knowledge._topic_paths(tid, old_path_map, state=state)[0]: tid for tid in old_topics}

    # 2. 按方案构建新的 topics、merged_into、archived_topics。
    new_topics = {}
    merged_into = dict(state.get("merged_into") or {})
    archived_topics = dict(state.get("archived_topics") or {})
    legacy_by_anchor_key = defaultdict(list)

    for leg in plan.get("legacy_archive") or ():
        target_key = (leg.get("merge_into_key") or "").strip()
        if target_key:
            legacy_by_anchor_key[target_key].append(leg)

    color_cursor = 0
    for anchor in plan.get("anchors") or ():
        key = anchor["key"]
        primary_id = anchor["primary_topic_id"]
        primary = old_topics[primary_id]
        member_ids = [primary_id, *(anchor.get("merge_topic_ids") or ())]
        ext_specs = list(anchor.get("extensions") or ())
        legacy_legs = legacy_by_anchor_key.get(key, [])

        raw_events = []
        member_topics = []
        for tid in member_ids:
            t = old_topics[tid]
            member_topics.append(t)
            raw_events.extend(t.get("events") or ())
            if tid != primary_id:
                merged_into[tid] = primary_id

        extensions_meta = []
        for ext in ext_specs:
            etid = ext["topic_id"]
            elabel = ext["label"].strip()
            et = old_topics[etid]
            member_topics.append(et)
            merged_into[etid] = primary_id
            tagged_evs = []
            for ev in et.get("events") or ():
                ev_copy = dict(ev)
                if not (ev_copy.get("extension_label") or "").strip():
                    ev_copy["extension_label"] = elabel
                tagged_evs.append(ev_copy)
            raw_events.extend(tagged_evs)
            newest_day = anchor_views.topic_latest_dates(et)[0]
            ext_summary = (et.get("main_judgment") or "").strip()
            if not ext_summary and tagged_evs:
                ext_summary = knowledge._headline(max(tagged_evs, key=anchor_views._event_sort_key_desc))
            extensions_meta.append({
                "id": "ext-" + semantic.fingerprint([primary_id, elabel])[:12],
                "label": elabel,
                "summary": knowledge._short(ext_summary, 110),
                "event_ids": [e["id"] for e in tagged_evs],
                "source_topic_ids": [etid],
                "updated_at": newest_day,
            })

        for leg in legacy_legs:
            ltid = leg["topic_id"]
            lt = old_topics[ltid]
            raw_events.extend(lt.get("events") or ())
            merged_into[ltid] = primary_id
            archived_topics[ltid] = {
                "title": knowledge._title(lt),
                "category": knowledge._category(lt),
                "event_count": len(lt.get("events") or ()),
                "merged_into": primary_id,
                "disposition": leg.get("disposition") or "有效证据并入对应核心母题",
            }

        deduped_events = _dedupe_events(raw_events)
        # 清理 extensions_meta 中因去重消失的事件 ID
        valid_ids = {e["id"] for e in deduped_events}
        for em in extensions_meta:
            em["event_ids"] = [eid for eid in em["event_ids"] if eid in valid_ids]

        summary_fields = _pick_summary_fields(member_topics, anchor, deduped_events)
        new_topic = {
            "object": anchor["object"].strip(),
            "dimension": anchor["dimension"].strip(),
            "short_title": anchor["short_title"].strip(),
            "category": anchor["category"],
            "tier": anchor.get("tier") or "anchor",
            "color_index": color_cursor,
            "native_reading": True,
            "events": deduped_events,
            **summary_fields,
        }
        if anchor.get("chain_nodes"):
            new_topic["chain_nodes"] = list(anchor["chain_nodes"])
        if extensions_meta:
            new_topic["extensions"] = extensions_meta
        if anchor.get("parent_topic_id"):
            new_topic["parent_topic_id"] = anchor["parent_topic_id"]
        new_topics[primary_id] = new_topic
        color_cursor += 1

    # 处理单篇观察池个案
    for obs in plan.get("observations") or ():
        otid = obs["topic_id"]
        ot = dict(old_topics[otid])
        ot["short_title"] = (obs.get("short_title") or anchor_views.short_title(ot, knowledge_mod=knowledge)).strip()
        ot["tier"] = "observation"
        ot["color_index"] = color_cursor
        ot["events"] = _dedupe_events(ot.get("events") or ())
        if obs.get("category") in knowledge.CATEGORIES:
            ot["category"] = obs["category"]
        new_topics[otid] = ot
        color_cursor += 1

    # 处理纯归档（无合并目标）的旧版「· 材料进展」壳子
    for leg in plan.get("legacy_archive") or ():
        if (leg.get("merge_into_key") or "").strip():
            continue
        ltid = leg["topic_id"]
        lt = old_topics[ltid]
        archived_topics[ltid] = {
            "title": knowledge._title(lt),
            "category": knowledge._category(lt),
            "event_count": len(lt.get("events") or ()),
            "merged_into": "",
            "disposition": leg.get("disposition") or "早期杂糅壳子归档（原件保留在资料档案）",
        }

    # 传递闭包：确保历史 merged_into 全部指向当前活跃主题 ID
    for old_id in list(merged_into):
        cur = merged_into[old_id]
        visited = {old_id}
        while cur in merged_into and cur not in visited:
            visited.add(cur)
            cur = merged_into[cur]
        merged_into[old_id] = cur

    # 3. 在内存核对全部新旧去向。共享路径沿用原来的手写区和白板摘要。
    old_projections = state["projections"]
    old_bounds = state.get("markdown_boundaries", {})
    # 保留读取时的账本代次，防止规划归并期间外部替换账本后被旧计划覆盖。
    updated = copy(state)
    updated.update(view_mode=anchor_views.VIEW_MODE, view_revision=knowledge.VIEW_REVISION,
                   topics=new_topics, merged_into=merged_into, archived_topics=archived_topics)
    destinations = set(knowledge._projections(vault, new_topics, state=updated))
    if old_topics and not destinations:
        return None, [knowledge.INDEX]
    destinations.update({knowledge.INDEX, knowledge.OVERVIEW} & old_projections.keys())
    ready, notes, conflicts = _plan_migration(vault, state, destinations, old_notes)

    new_path_map = knowledge._topic_path_map(new_topics, state=updated)
    transfers = defaultdict(list)
    for rel, size in notes.items():
        tid = old_notes[rel]
        target_id = merged_into.get(tid, tid)
        if target_id in new_topics:
            dest, _ = knowledge._topic_paths(target_id, new_path_map, state=updated)
        else:
            dest = anchor_views.LEGACY_ARCHIVE_NOTE
        if dest not in destinations:
            conflicts.append(rel)
        else:
            transfers[dest].append((rel, knowledge._title(old_topics[tid]), size))
    moves = {src: dest for dest, entries in transfers.items() for src, _, _ in entries}
    conflicts = conflicts or _referenced_old_paths(vault, ready, previous=state, moves=moves)
    if conflicts:
        return None, conflicts

    # 清理前的检查点只记原件摘要、路径与字节长度，不把手写正文写进知识账本。
    updated["projections"] = {k: v for k, v in old_projections.items() if k in destinations}
    updated["markdown_boundaries"] = {k: v for k, v in old_bounds.items() if k in destinations}
    updated.pop("topic_view_pending", None)
    updated.pop("pending_topic_moves", None)
    updated["pending_consolidation"] = {
        "plan": semantic.fingerprint(plan), "before": len(old_topics), "ready": ready,
        "destinations": sorted(destinations), "transfers": dict(transfers),
    }
    return updated, []


def _transfer_notes(vault, state, pending):
    delivered = {}
    for rel, entries in pending["transfers"].items():
        target = _projection_path(vault, rel)
        current = source_bytes(target)
        _, _, suffix = knowledge._checked_markdown(current, state, rel)
        if not suffix.startswith(_FREE_NOTE):
            return [rel]
        parts = []
        for source, title, size in entries:
            raw = source_bytes(_projection_path(vault, source))
            if digest(raw) != pending["ready"][source] or not 0 < size <= len(raw):
                return [source]
            parts.append(f"\n### 迁移自：{title}\n\n".encode() + raw[-size:] + b"\n")
        # 原子替换后、确认前中断，重试时复用上次已成功写入的完整片段。
        extra = b"".join(parts)
        result = current if extra in suffix else current + extra
        storage.write_projection(target, current, result)
        if source_bytes(target) != result:
            return [rel]
        delivered[rel] = {"bytes": len(extra), "sha256": digest(extra)}
    pending["delivered"] = delivered
    return []


def _confirmed(vault, state, rel, receipt):
    """只核对已交接的手写片段，允许读者在中断后前后续写。"""
    try:
        raw = source_bytes(_projection_path(vault, rel))
        _, _, suffix = knowledge._checked_markdown(raw, state, rel)
    except (OSError, RequestError):
        return False
    marker = "\n### 迁移自：".encode()
    start = suffix.find(marker)
    while start >= 0:
        if digest(suffix[start:start + receipt["bytes"]]) == receipt["sha256"]:
            return True
        start = suffix.find(marker, start + len(marker))
    return False


def _protected(before, state, paths, removed=0):
    pending = state.get("pending_consolidation", {})
    restored = sum(map(len, pending["transfers"].values())) if "delivered" in pending else 0
    return {"state": "protected", "before_topics": before, "after_topics": len(state["topics"]),
            "pending": bool(pending), "removed_old_files": removed,
            "skipped_old_files": paths, "restored_free_notes": restored, "protected_paths": paths,
            "dashboard": None, "outputs": None}


def run(vault: Path, plan: dict, *, rebuild_outputs: bool = True, refresh_home: bool = True) -> dict:
    """先核对原件与去向，再发布、复制手写区并清理旧文件。中断后用原方案接续。"""
    vault = Path(vault).resolve()
    ledger_path = inside(vault, f"{knowledge.STATE}/ledger.json")
    lock_path = inside(vault, f"{knowledge.STATE}/lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = knowledge._state(ledger_path)
        if "pending_consolidation" not in state:
            updated, conflicts = _prepare_consolidation(vault, state, plan)
            if conflicts:
                return _protected(len(state["topics"]), state, conflicts)
            state = updated
            knowledge._save(ledger_path, state)
        pending = state["pending_consolidation"]
        if pending["plan"] != semantic.fingerprint(plan):
            raise RequestError("consolidation_plan_mismatch")
        before, ready = pending["before"], pending["ready"]

        # 4. 发布并交接手写区。原件在目标确认前一直保留，允许用原方案续跑。
        if "delivered" not in pending:
            protected = knowledge._publish(vault, ledger_path, state)
            missing = set(pending["destinations"]) - state["projections"].keys()
            conflicts = sorted(set(protected) | missing) or _transfer_notes(vault, state, pending)
            if conflicts:
                return _protected(before, state, conflicts)
            knowledge._save(ledger_path, state)

        # 5. 按新视图与已确认的目标文件检查所有引用，再逐份核对旧件摘要。
        conflicts = _referenced_old_paths(vault, ready)
        for rel, receipt in pending["delivered"].items():
            if not _confirmed(vault, state, rel, receipt):
                conflicts.append(rel)
        if conflicts:
            return _protected(before, state, conflicts)
        recovery = {}
        removed_files, skipped_files = _cleanup_old_projections(vault, ready, state, recovery=recovery)
        if skipped_files:
            return {**_protected(before, state, skipped_files, removed_files), **recovery}
        restored_notes = sum(len(entries) for entries in pending["transfers"].values())
        del state["pending_consolidation"]
        knowledge._save(ledger_path, state)
        new_topics = state["topics"]

    # 6. 释放知识锁后，联动刷新阅读首页白板与 FTS5 / 六路金融出箱。
    dashboard_result = None
    if refresh_home:
        try:
            dashboard_result = dashboard.refresh_canvas(vault)
        except (OSError, ValueError, RequestError) as exc:
            dashboard_result = {"error": str(exc)}

    outputs_result = None
    if rebuild_outputs:
        try:
            legacy = legacy_mcp.load(vault)
            outputs_result = fast_index.refresh_all_outputs(vault, legacy_articles=legacy)
        except (OSError, ValueError, RequestError) as exc:
            outputs_result = {"error": str(exc)}

    anchor_count = sum(1 for t in new_topics.values() if not anchor_views.is_observation(t))
    obs_count = sum(1 for t in new_topics.values() if anchor_views.is_observation(t))
    total_events = sum(len(t.get("events", ())) for t in new_topics.values())
    return {
        "state": "consolidated",
        **recovery,
        "before_topics": before,
        "after_topics": len(new_topics),
        "anchor_topics": anchor_count,
        "observation_topics": obs_count,
        "archived_legacy_topics": len(state["archived_topics"]),
        "merged_aliases": len(state["merged_into"]),
        "total_events_preserved": total_events,
        "removed_old_files": removed_files,
        "skipped_old_files": skipped_files,
        "restored_free_notes": restored_notes,
        "protected_paths": [],
        "dashboard": dashboard_result,
        "outputs": outputs_result,
    }
