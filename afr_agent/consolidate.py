"""无损存量知识主题归并迁移器：将平铺碎片主题收敛为核心产业链母题底座（anchor-tree-v1）。"""

from collections import defaultdict
import fcntl
import json
from pathlib import Path

from . import anchor_views, dashboard, fast_index, knowledge, legacy_mcp, semantic
from .intake import digest, inside, source_bytes
from .library import RequestError


def _extract_free_note(path: Path) -> str:
    """提取现有知识主题 Markdown 文件中 `## 自由笔记` 后的手写正文。"""
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    marker = "## 自由笔记"
    if marker not in text:
        return ""
    tail = text.split(marker, 1)[1].strip()
    return tail


def _dedupe_events(raw_events):
    """按事件 ID 与核心语义指针去重合并事件，保留全部原 ID、出处与证据链。"""
    by_id = {}
    by_sig = {}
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
        sig = (
            ev.get("sha256", ""),
            ev.get("topic_id", 0),
            ev.get("evidence_number", 0),
            knowledge._normalized(ev.get("claim", "")),
        )
        existing_id = None
        if eid in by_id:
            existing_id = eid
        elif sig[0] and sig in by_sig:
            existing_id = by_sig[sig]

        if existing_id is not None:
            aliases[eid] = existing_id
            prev = by_id[existing_id]
            # 若合并来源带有 extension_label 或额外佐证链接，保留补全。
            if ev.get("extension_label") and not prev.get("extension_label"):
                prev["extension_label"] = ev["extension_label"]
            if ev.get("evidence_links"):
                seen_links = {
                    (l.get("sha256"), l.get("evidence_number"), l.get("relation"), l.get("origin"))
                    for l in (prev.get("evidence_links") or ())
                    if isinstance(l, dict)
                }
                merged_links = list(prev.get("evidence_links") or ())
                for lnk in ev["evidence_links"]:
                    if not isinstance(lnk, dict):
                        continue
                    key = (lnk.get("sha256"), lnk.get("evidence_number"), lnk.get("relation"), lnk.get("origin"))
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


def _cleanup_old_projections(vault: Path, old_projections: dict, state: dict):
    """安全移除由 AFR 登记生成的旧版知识投影文件（跳过正文被用户改动的受保护文件），并清理空目录。"""
    removed = 0
    skipped = []
    keep_root_files = {knowledge.INDEX, knowledge.OVERVIEW}
    knowledge_root = inside(vault, knowledge.ROOT)

    for rel, expected_sha in list(old_projections.items()):
        if rel in keep_root_files or not rel.startswith(f"{knowledge.ROOT}/"):
            continue
        target = inside(vault, rel)
        if not target.is_file():
            continue
        try:
            raw = source_bytes(target)
        except (OSError, RequestError):
            skipped.append(rel)
            continue
        is_tracked_match = digest(raw) == expected_sha
        if not is_tracked_match and rel.endswith(".md"):
            try:
                knowledge._checked_markdown(raw, state, rel)
                is_tracked_match = True
            except RequestError:
                if not _extract_free_note(target):
                    is_tracked_match = True
        elif not is_tracked_match and rel.endswith(".canvas"):
            if knowledge._canvas_by_id(raw) is not None:
                is_tracked_match = True
        if not is_tracked_match:
            skipped.append(rel)
            continue
        try:
            target.unlink()
            removed += 1
        except OSError:
            skipped.append(rel)

    # 清理知识总结下的空旧文件夹
    if knowledge_root.is_dir():
        dirs = sorted((p for p in knowledge_root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True)
        for d in dirs:
            try:
                d.rmdir()
            except OSError:
                pass
    return removed, skipped


def run(vault: Path, plan: dict, *, rebuild_outputs: bool = True, refresh_home: bool = True) -> dict:
    """按校验后的蓝图执行无损账本归并、旧投影清理、新视图重绘与手写自由笔记无损迁移。"""
    vault = Path(vault).resolve()
    ledger_path = inside(vault, f"{knowledge.STATE}/ledger.json")
    lock_path = inside(vault, f"{knowledge.STATE}/lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = knowledge._state(ledger_path)
        old_topics = state.get("topics") or {}
        validate_plan(old_topics, plan)

        # 1. 在改动任何文件前，收集所有现有主题 Markdown 的手写「自由笔记」内容。
        old_path_map = knowledge._topic_path_map(old_topics, state=state)
        old_free_notes = {}
        for tid in old_topics:
            note_rel, _ = knowledge._topic_paths(tid, old_path_map, state=state)
            note_text = _extract_free_note(inside(vault, note_rel))
            if note_text:
                old_free_notes[tid] = (knowledge._title(old_topics[tid]), note_text)

        # 2. 按方案构建新的 topics、merged_into、archived_topics。
        anchor_by_key = {}
        new_topics = {}
        merged_into = dict(state.get("merged_into") or {})
        archived_topics = dict(state.get("archived_topics") or {})
        legacy_by_anchor_key = defaultdict(list)
        migrated_free_notes = defaultdict(list)

        for leg in plan.get("legacy_archive") or ():
            target_key = (leg.get("merge_into_key") or "").strip()
            if target_key:
                legacy_by_anchor_key[target_key].append(leg)

        color_cursor = 0
        for anchor in plan.get("anchors") or ():
            key = anchor["key"]
            primary_id = anchor["primary_topic_id"]
            anchor_by_key[key] = primary_id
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
                if tid in old_free_notes:
                    migrated_free_notes[primary_id].append(old_free_notes[tid])

            extensions_meta = []
            for ext in ext_specs:
                etid = ext["topic_id"]
                elabel = ext["label"].strip()
                et = old_topics[etid]
                member_topics.append(et)
                merged_into[etid] = primary_id
                if etid in old_free_notes:
                    migrated_free_notes[primary_id].append(old_free_notes[etid])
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
                if ltid in old_free_notes:
                    migrated_free_notes[primary_id].append(old_free_notes[ltid])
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
            if otid in old_free_notes:
                migrated_free_notes["__OBSERVATION__"].append(old_free_notes[otid])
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
            if ltid in old_free_notes:
                migrated_free_notes["__LEGACY__"].append(old_free_notes[ltid])

        # 传递闭包：确保历史 merged_into 全部指向当前活跃主题 ID
        for old_id in list(merged_into):
            cur = merged_into[old_id]
            visited = {old_id}
            while cur in merged_into and cur not in visited:
                visited.add(cur)
                cur = merged_into[cur]
            merged_into[old_id] = cur

        # 3. 安全清理旧版套娃投影与数千张碎白板，保留 INDEX/OVERVIEW 跟踪以便无缝平滑升级。
        old_projections = dict(state.get("projections") or {})
        removed_files, skipped_files = _cleanup_old_projections(vault, old_projections, state)

        state["view_mode"] = anchor_views.VIEW_MODE
        state["view_revision"] = knowledge.VIEW_REVISION
        state["topics"] = new_topics
        state["merged_into"] = merged_into
        state["archived_topics"] = archived_topics
        state["projections"] = {
            k: v for k, v in old_projections.items()
            if k in (knowledge.INDEX, knowledge.OVERVIEW)
        }
        old_bounds = state.get("markdown_boundaries") or {}
        state["markdown_boundaries"] = {
            k: v for k, v in old_bounds.items()
            if k == knowledge.INDEX
        }
        state.pop("topic_view_pending", None)
        state.pop("pending_topic_moves", None)
        knowledge._save(ledger_path, state)

        # 4. 全量重绘新视图（母题短名 .md + _白板/*.canvas + 分类总表 + 00_知识动态简报 + .base 看板）。
        protected = knowledge._publish(vault, ledger_path, state)

        # 5. 无损回填迁移过来的手写自由笔记（写在 `## 自由笔记` 之后，永久受边界保护）。
        new_path_map = knowledge._topic_path_map(state["topics"], state=state)
        restored_notes = 0
        for dest_key, entries in migrated_free_notes.items():
            if dest_key == "__OBSERVATION__":
                rel_dest = anchor_views.OBSERVATION_NOTE
            elif dest_key == "__LEGACY__":
                rel_dest = anchor_views.LEGACY_ARCHIVE_NOTE
            else:
                rel_dest, _ = knowledge._topic_paths(dest_key, new_path_map, state=state)
            target = inside(vault, rel_dest)
            if not target.is_file():
                continue
            current_txt = target.read_text(encoding="utf-8")
            appended = []
            for src_title, body in entries:
                if body not in current_txt:
                    appended.append(f"\n### 迁移自：{src_title}\n\n{body}\n")
            if appended:
                target.write_text(current_txt.rstrip() + "\n" + "".join(appended), encoding="utf-8")
                restored_notes += len(appended)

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
        "before_topics": len(old_topics),
        "after_topics": len(new_topics),
        "anchor_topics": anchor_count,
        "observation_topics": obs_count,
        "archived_legacy_topics": len(archived_topics),
        "merged_aliases": len(merged_into),
        "total_events_preserved": total_events,
        "removed_old_files": removed_files,
        "skipped_old_files": skipped_files,
        "restored_free_notes": restored_notes,
        "protected_paths": protected,
        "dashboard": dashboard_result,
        "outputs": outputs_result,
    }
