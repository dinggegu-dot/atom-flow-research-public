"""母题底座（anchor-tree-v1）视图投影：短名目录、免点开简报、Obsidian Bases 看板与倒序时间线。"""

from collections import defaultdict
from datetime import datetime, timezone
import json
from math import ceil
import re
from zoneinfo import ZoneInfo

from . import locations, reading_canvas
from .board_style import ROOT_COLOR, branch_color
from .intake import plain, source_day

VIEW_MODE = "anchor-tree-v1"
BRIEF_PATH = "00_知识动态简报.md"
ROOT = "知识总结"
BASE_PATH = f"{ROOT}/知识全局看板.base"
OBSERVATION_DIR = f"{ROOT}/_新兴观察与个案池"
OBSERVATION_NOTE = f"{OBSERVATION_DIR}/新兴观察与个案池.md"
LEGACY_ARCHIVE_DIR = f"{ROOT}/_历史归档"
LEGACY_ARCHIVE_NOTE = f"{LEGACY_ARCHIVE_DIR}/早期材料进展归档索引.md"

CHINA = ZoneInfo("Asia/Shanghai")
RECENT_EVENT_LIMIT = 8
BRIEF_DISPUTE_LIMIT = 15
BRIEF_EXTENSION_LIMIT = 20
BRIEF_ACTIVE_TOPICS_LIMIT = 30
DISPUTE_RELATIONS = frozenset({"分歧"})
DISPUTE_KINDS = frozenset({"更正", "撤回"})
TIER_LABELS = {
    "anchor": "核心母题",
    "spinoff": "深化子专题",
    "observation": "单篇观察",
}


def is_anchor_mode(state):
    return isinstance(state, dict) and state.get("view_mode") == VIEW_MODE


def topic_tier(topic):
    tier = (topic.get("tier") or "anchor").strip()
    return tier if tier in TIER_LABELS else "anchor"


def is_observation(topic):
    return topic_tier(topic) == "observation"


def short_title(topic, *, knowledge_mod):
    """返回 10–18 字短母题名，用于 Obsidian 侧边栏文件名与看板标题。"""
    explicit = (topic.get("short_title") or "").strip()
    if explicit:
        return explicit
    obj = (topic.get("object") or "").strip()
    dim = (topic.get("dimension") or "").strip()
    if obj and len(obj) <= 18:
        return obj
    if obj:
        return knowledge_mod._short(obj, 18)
    return knowledge_mod._short(dim or "知识主题", 18)


def _event_day_iso(event):
    """提取事件的北京时间 YYYY-MM-DD（优先投放原件修改时间，其次入账时间）。"""
    stamp = event.get("source_modified_ns")
    if isinstance(stamp, int) and stamp > 0:
        return source_day(stamp).isoformat()
    for field in ("recorded_at", "admitted_at"):
        raw = str(event.get(field) or "").strip()
        m = re.match(r"^(\d{4}-\d{2}-\d{2})", raw)
        if m:
            return m.group(1)
    return ""


def _event_sort_key_desc(event):
    """倒序键：最新事件排在最前（原件修改时间优先，其次知识更新时间戳，最后 ID）。"""
    stamp = event.get("source_modified_ns")
    has_stamp = 1 if isinstance(stamp, int) and stamp > 0 else 0
    recorded = str(event.get("recorded_at") or "")
    return (has_stamp, stamp or 0, recorded, event.get("id", ""))


def topic_latest_dates(topic):
    """返回 (latest_material_day, latest_recorded_day, latest_sort_tuple)。"""
    events = topic.get("events") or ()
    if not events:
        return ("", "", (0, 0, "", ""))
    newest_by_source = max(events, key=_event_sort_key_desc)
    latest_day = _event_day_iso(newest_by_source)
    recorded_days = [
        m.group(1)
        for ev in events
        if (m := re.match(r"^(\d{4}-\d{2}-\d{2})", str(ev.get("recorded_at") or "")))
    ]
    updated_day = max(recorded_days) if recorded_days else latest_day
    return (latest_day, updated_day, _event_sort_key_desc(newest_by_source))


def topic_has_dispute(topic):
    for ev in topic.get("events") or ():
        if ev.get("relation") in DISPUTE_RELATIONS or ev.get("kind") in DISPUTE_KINDS:
            return True
    return False


def topic_extensions(topic):
    """汇总母题已挂载的产业链延伸分支（合并显式 extensions 与事件级 extension_label）。"""
    out = []
    seen = set()
    for item in topic.get("extensions") or ():
        if not isinstance(item, dict):
            continue
        label = (item.get("label") or "").strip()
        if not label or label in seen:
            continue
        seen.add(label)
        out.append({
            "label": label,
            "summary": (item.get("summary") or "").strip(),
            "event_ids": list(item.get("event_ids") or ()),
            "updated_at": (item.get("updated_at") or "").strip(),
        })
    by_label = defaultdict(list)
    for ev in topic.get("events") or ():
        label = (ev.get("extension_label") or "").strip()
        if label:
            by_label[label].append(ev)
    for label, evs in by_label.items():
        if label in seen:
            continue
        seen.add(label)
        newest = max(evs, key=_event_sort_key_desc)
        out.append({
            "label": label,
            "summary": (newest.get("headline") or newest.get("claim") or "")[:90],
            "event_ids": [e["id"] for e in evs],
            "updated_at": _event_day_iso(newest),
        })
    return out


def topic_stems(topics, *, knowledge_mod):
    """为所有非观察池母题生成稳定、唯一的短文件名 stem（不含后缀）。"""
    reserved = {
        knowledge_mod._topic_name_key(name)
        for name in ("分类", "知识总结索引", "知识总结总白板", "知识全局看板", "_白板", "_新兴观察与个案池", "_历史归档")
    }
    stems = {}
    used = set(reserved)
    ordered = sorted(topics.items(), key=lambda entry: (entry[1].get("color_index", 0), entry[0]))
    for identifier, topic in ordered:
        if is_observation(topic):
            continue
        base = knowledge_mod._filename(short_title(topic, knowledge_mod=knowledge_mod))
        stem, number = base, 2
        while knowledge_mod._topic_name_key(stem) in used:
            stem = f"{base}（{number}）"
            number += 1
        stems[identifier] = stem
        used.add(knowledge_mod._topic_name_key(stem))
    return stems


def topic_path_map(topics, *, knowledge_mod):
    """返回 {topic_id: '分类名/短名'}（观察池返回统一观察池路径标记）。"""
    stems = topic_stems(topics, knowledge_mod=knowledge_mod)
    paths = {}
    for identifier, topic in topics.items():
        if is_observation(topic):
            paths[identifier] = "__OBSERVATION__"
        else:
            cat_label = knowledge_mod.CATEGORIES[knowledge_mod._category(topic)]
            paths[identifier] = f"{cat_label}/{stems[identifier]}"
    return paths


def topic_paths(identifier, path_map):
    """返回 (markdown_rel_path, canvas_rel_path)。"""
    folder = path_map.get(identifier)
    if folder == "__OBSERVATION__":
        return OBSERVATION_NOTE, OBSERVATION_NOTE
    if not folder or "/" not in folder:
        stem = f"{ROOT}/{identifier}"
        return f"{stem}.md", f"{stem}.canvas"
    cat_label, stem = folder.rsplit("/", 1)
    return f"{ROOT}/{cat_label}/{stem}.md", f"{ROOT}/{cat_label}/_白板/{stem}.canvas"


def category_summary_path(key, *, knowledge_mod):
    label = knowledge_mod.CATEGORIES[key]
    return f"{ROOT}/{label}/_{label}结论总表.md"


def category_canvas_path(key, *, knowledge_mod):
    label = knowledge_mod.CATEGORIES[key]
    return f"{ROOT}/{label}/_白板/{label}总览.canvas"


def _yaml_str(value):
    text = " ".join(str(value or "").split())
    return json.dumps(text, ensure_ascii=False)


def _table_cell(value, *, limit=90):
    text = " ".join(plain(str(value or "")).split())
    text = text.replace("|", "｜").replace("\n", " ")
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text or "—"


def _domain_for_category(cat_key, *, knowledge_mod):
    for _, domain_name, _, entries in knowledge_mod.DOMAINS:
        for key, _ in entries:
            if key == cat_key:
                return domain_name
    return "待归类"


def _render_event_block(event, mapping, *, knowledge_mod, topic_note_path, replaced, heading_level="###"):
    """渲染单条事件 Markdown 块（保留全部出处链接、引文与独立 ^e-... 块锚点）。"""
    ev_id = event["id"]
    heading = plain(knowledge_mod._headline(event))
    stage = event.get("stage") or "其他"
    kind = (f"{stage} · " if stage not in ("其他", "未知") else "") + str(event.get("kind") or "观点")
    ext_label = (event.get("extension_label") or "").strip()
    ext_badge = f"　`🌱 {plain(ext_label)}`" if ext_label else ""
    relation = event.get("relation") or ""
    rel_badge = f" · `{plain(relation)}`" if relation in ("分歧", "进展", "更正", "撤回") else ""
    source_date = knowledge_mod._source_label(event)
    origin = plain(event.get("origin") or event.get("article_title") or "未知来源")
    meta = f"**{source_date}**　{origin} · {plain(kind)}{rel_badge}{ext_badge}"
    details = knowledge_mod._record_details(event)
    links = knowledge_mod._event_links(event, mapping)

    lines = [
        f"{heading_level} {heading}",
        "",
        meta,
        "",
    ]
    for detail in details:
        lines.extend([detail, ""])
    lines.extend([
        f"> {plain(event['quote'])}",
        "",
        f"- {plain(event['article_title'])} · {links}",
        f"- 来源发表 {plain(event.get('published_at') or '未知')} · "
        f"收录 {plain(event.get('admitted_at') or '未知')} · 知识更新 {plain(event.get('recorded_at') or '未知')}",
    ])
    if event.get("date"):
        lines.append(f"- 材料中提到的事件时间 {plain(event['date'])}")
    related_id = event.get("related_event")
    if related_id and relation in ("进展", "分歧"):
        rel_label = "此前记录" if relation == "进展" else "对照另一判断"
        lines.append(f"- [[{topic_note_path}#^{related_id}|{rel_label}]]")
    if event.get("supersedes"):
        lines.append(f"- [[{topic_note_path}#^{event['supersedes']}|被修订的记录]]")
    if replaced.get(ev_id):
        lines.append(f"- [[{topic_note_path}#^{replaced[ev_id]}|查看后续修订]]")
    lines.extend(["", f"^{ev_id}"])
    return lines


def _render_topic_canvas(identifier, topic, note_path, canvas_path, mapping, *, knowledge_mod):
    """生成精简脉络白板：卡片直接链接母题 .md#^e-... 与固定原文，不再生成单句碎白板。"""
    title = short_title(topic, knowledge_mod=knowledge_mod)
    events_asc = sorted(topic["events"], key=knowledge_mod._source_order)
    hierarchy = topic.get("reading_hierarchy")
    colors = {}
    if hierarchy:
        for index, branch in enumerate(hierarchy.get("branches", ())):
            for arg in branch.get("arguments", ()):
                colors.setdefault(arg["event"], knowledge_mod.READING_BRANCH_COLORS[index % len(knowledge_mod.READING_BRANCH_COLORS)])

    cat_key = knowledge_mod._category(topic)
    cat_summary = category_summary_path(cat_key, knowledge_mod=knowledge_mod)
    intro_parts = [
        f"# {plain(title)}",
        plain(knowledge_mod._topic_overview(topic)),
    ]
    if topic.get("main_judgment"):
        intro_parts.append(f"**当前核心判断**：{plain(topic['main_judgment'])}")
    intro_parts.append(
        f"[[{note_path}|阅读图文详情页]] · [[{cat_summary}|分类结论总表]] · [[{BASE_PATH}|全局看板]] · [[{knowledge_mod.OVERVIEW}|总白板]]"
    )
    root = knowledge_mod._text_node("root", "\n\n".join(intro_parts), ROOT_COLOR, 0, 0, 540, 0)
    color = branch_color(topic.get("color_index", 0))
    paths_to_anchor = {ev["id"]: f"{note_path}#^{ev['id']}" for ev in events_asc}

    cards = []
    for event in events_asc:
        ev_id = event["id"]
        heading = plain(knowledge_mod._headline(event))
        stage = event.get("stage") or "其他"
        kind = (f"{stage} · " if stage not in ("其他", "未知") else "") + str(event.get("kind") or "观点")
        ext_label = (event.get("extension_label") or "").strip()
        ext_txt = f" · 🌱 {plain(ext_label)}" if ext_label else ""
        label = f"**{knowledge_mod._source_label(event)}**　{plain(event.get('origin') or event['article_title'])} · {plain(kind)}{ext_txt}"
        source = knowledge_mod._timeline_source(event, mapping)
        lead = event.get("context") or (
            event["claim"]
            if knowledge_mod._normalized(event["claim"]) != knowledge_mod._normalized(knowledge_mod._headline(event))
            else event["quote"]
        )
        link = f"[[{paths_to_anchor[ev_id]}|{heading}]]"
        refs = f"[[{paths_to_anchor[ev_id]}|定位详情]] · [[{source}|固定原文]]"
        text = "\n\n".join([f"## {link}", plain(knowledge_mod._short(lead, 185)), label, refs])
        cards.append(knowledge_mod._text_node(ev_id, text, colors.get(ev_id, color), 0, 0, 540, 0))

    # 兼容 _continuous_timeline 的按月选读链接（指向母题 .md#^e-...）
    branch_cards = ()
    if hierarchy and hierarchy.get("branches"):
        branch_cards = knowledge_mod._question_branches(hierarchy, paths_to_anchor)
    return knowledge_mod._continuous_timeline(
        root, events_asc, cards, paths_to_anchor, mapping, topic.get("timeline_minimum_heights", {}), branch_cards
    )


def render_anchor_topic(identifier, topic, topics, path_map, mapping, *, knowledge_mod):
    """渲染单个核心母题或分蘖子专题的 .md 主阅读页与 _白板/*.canvas。"""
    note_path, canvas_path = topic_paths(identifier, path_map)
    cat_key = knowledge_mod._category(topic)
    cat_label = knowledge_mod.CATEGORIES[cat_key]
    domain_label = _domain_for_category(cat_key, knowledge_mod=knowledge_mod)
    title = short_title(topic, knowledge_mod=knowledge_mod)
    tier = topic_tier(topic)
    events_desc = sorted(topic["events"], key=_event_sort_key_desc, reverse=True)
    replaced = {ev["supersedes"]: ev["id"] for ev in topic["events"] if ev.get("supersedes")}
    latest_day, updated_day, _ = topic_latest_dates(topic)
    has_dispute = topic_has_dispute(topic)
    exts = topic_extensions(topic)
    sources = {ev.get("sha256") for ev in topic["events"] if ev.get("sha256")}
    latest_ext = exts[0]["label"] if exts else ""
    parent_id = (topic.get("parent_topic_id") or "").strip()
    parent_title = ""
    parent_link = ""
    if parent_id and parent_id in topics:
        p_note, _ = topic_paths(parent_id, path_map)
        parent_title = short_title(topics[parent_id], knowledge_mod=knowledge_mod)
        parent_link = f"[[{p_note}|{plain(parent_title)}]]"

    children_links = []
    for cid, child in sorted(topics.items(), key=lambda e: topic_latest_dates(e[1])[2], reverse=True):
        if (child.get("parent_topic_id") or "").strip() == identifier and not is_observation(child):
            c_note, _ = topic_paths(cid, path_map)
            c_title = short_title(child, knowledge_mod=knowledge_mod)
            children_links.append(f"[[{c_note}|{plain(c_title)}]]（{len(child.get('events', ()))}条）")

    main_judgment = (topic.get("main_judgment") or "").strip()
    if not main_judgment and events_desc:
        main_judgment = knowledge_mod._headline(events_desc[0])
    change_summary = (topic.get("change_summary") or "").strip()
    if not change_summary and events_desc:
        change_summary = f"最新记录（{latest_day or '待核'}）：{knowledge_mod._headline(events_desc[0])}"
    follow_up = (topic.get("follow_up") or "").strip()
    overview = knowledge_mod._topic_overview(topic)

    fm_lines = [
        "---",
        'afr_type: "knowledge-topic"',
        f"topic_id: {_yaml_str(identifier)}",
        f"short_title: {_yaml_str(title)}",
        f"domain: {_yaml_str(domain_label)}",
        f"category: {_yaml_str(cat_label)}",
        f"tier: {_yaml_str(tier)}",
        f"parent_topic: {_yaml_str(parent_title)}",
        f"event_count: {len(events_desc)}",
        f"source_count: {len(sources)}",
        f"latest_date: {_yaml_str(latest_day)}",
        f"updated_at: {_yaml_str(updated_day)}",
        f"has_dispute: {'true' if has_dispute else 'false'}",
        f"has_extension: {'true' if exts else 'false'}",
        f"extension_count: {len(exts)}",
        f"latest_extension: {_yaml_str(latest_ext)}",
        f"main_judgment: {_yaml_str(main_judgment)}",
        f"change_summary: {_yaml_str(change_summary)}",
        f"follow_up: {_yaml_str(follow_up)}",
        "tags:",
        f"  - {_yaml_str('afr/' + tier)}",
        f"  - {_yaml_str('afr/' + cat_label)}",
        "---",
    ]

    cat_summary = category_summary_path(cat_key, knowledge_mod=knowledge_mod)
    nav_links = [
        f"[[{BRIEF_PATH}|动态简报]]",
        f"[[{BASE_PATH}|全局看板]]",
        f"[[{cat_summary}|{cat_label}结论总表]]",
        f"[[{canvas_path}|脉络白板]]",
    ]
    lines = [
        *fm_lines,
        "",
        f"# {plain(title)}",
        "",
        f"*{plain(knowledge_mod._title(topic))}*　|　{TIER_LABELS[tier]} · {len(events_desc)} 条证据 · {len(sources)} 份来源 · 最新 {latest_day or '待核'}",
        "",
        " · ".join(nav_links),
    ]
    if parent_link or children_links:
        lineage = []
        if parent_link:
            lineage.append(f"↖ 延伸自母题：{parent_link}")
        if children_links:
            lineage.append("↘ 深化子专题：" + " · ".join(children_links))
        lines.extend(["", "　|　".join(lineage)])

    lines.extend([
        "",
        f"> [!summary] 30 秒核心研判（最新：{latest_day or '待核'} · 共 {len(events_desc)} 条）",
        f"> - **当前核心判断**：{plain(main_judgment)}",
        f"> - **跟踪范围**：{plain(overview)}",
    ])
    if change_summary:
        lines.append(f"> - **最近新增变化**：{plain(change_summary)}")
    if follow_up:
        lines.append(f"> - **🎯 待核验路标**：{plain(follow_up)}")

    chain_nodes = [str(x).strip() for x in (topic.get("chain_nodes") or ()) if str(x).strip()]
    if exts or chain_nodes:
        lines.extend(["", "> [!tip] 🌱 产业链覆盖边界与已延伸细分脉络"])
        if chain_nodes:
            lines.append("> - **覆盖环节槽位**：" + " / ".join(plain(node) for node in chain_nodes))
        for ext in exts:
            ev_cnt = len(ext["event_ids"])
            first_anchor = f"[[{note_path}#^{ext['event_ids'][0]}|{plain(ext['label'])}]]" if ext["event_ids"] else plain(ext["label"])
            tail = f"：{plain(ext['summary'])}" if ext["summary"] else ""
            cnt_txt = f"（{ev_cnt} 条）" if ev_cnt else ""
            lines.append(f"> - **🌱 {first_anchor}**{cnt_txt}{tail}")

    recent = events_desc[:RECENT_EVENT_LIMIT]
    older = events_desc[RECENT_EVENT_LIMIT:]
    lines.extend(["", f"## 最新进展（按时间倒序，共展示最近 {len(recent)} 条）"])
    for event in recent:
        lines.append("")
        lines.extend(_render_event_block(event, mapping, knowledge_mod=knowledge_mod, topic_note_path=note_path, replaced=replaced))

    if older:
        lines.extend(["", f"## 历史归档时间线（共 {len(older)} 条，按月倒序，可点击月份标题折叠）"])
        by_month = defaultdict(list)
        month_order = []
        for event in older:
            stamp = event.get("source_modified_ns")
            month = source_day(stamp).strftime("%Y年%m月") if isinstance(stamp, int) and stamp > 0 else "材料时间待核"
            if month not in by_month:
                month_order.append(month)
            by_month[month].append(event)
        for month in month_order:
            items = by_month[month]
            lines.extend(["", f"### {month}（{len(items)} 条）"])
            for event in items:
                lines.append("")
                lines.extend(
                    _render_event_block(
                        event, mapping, knowledge_mod=knowledge_mod, topic_note_path=note_path,
                        replaced=replaced, heading_level="####",
                    )
                )

    note_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    canvas_bytes = _render_topic_canvas(identifier, topic, note_path, canvas_path, mapping, knowledge_mod=knowledge_mod)
    return {note_path: note_bytes, canvas_path: canvas_bytes}


def _render_category_summary(cat_key, members, path_map, *, knowledge_mod):
    """生成分类免点开结论总表（按最近更新倒序，一屏看完本类所有母题结论）。"""
    label = knowledge_mod.CATEGORIES[cat_key]
    domain_label = _domain_for_category(cat_key, knowledge_mod=knowledge_mod)
    canvas_path = category_canvas_path(cat_key, knowledge_mod=knowledge_mod)
    ordered = sorted(members, key=lambda item: topic_latest_dates(item[1])[2], reverse=True)
    total_events = sum(len(t.get("events", ())) for _, t in ordered)

    lines = [
        "---",
        'afr_type: "category-summary"',
        f"domain: {_yaml_str(domain_label)}",
        f"category: {_yaml_str(label)}",
        f"topic_count: {len(ordered)}",
        f"event_count: {total_events}",
        "---",
        "",
        f"# {label} · 免点开结论总表",
        "",
        f"领域：**{domain_label}** · 共 **{len(ordered)} 个母题** · **{total_events} 条证据**（按最近更新倒序）",
        "",
        f"[[{BRIEF_PATH}|动态简报]] · [[{BASE_PATH}|全局看板]] · [[{knowledge_mod.INDEX}|全库总览]] · [[{canvas_path}|本类白板总览]]",
        "",
        "## 一屏速览",
        "",
        "| 母题（点击才深究） | 最近更新 | 热度 | 当前一句话核心判断 | 待核路标 |",
        "| :--- | :---: | :---: | :--- | :--- |",
    ]
    for tid, topic in ordered:
        note_path, _ = topic_paths(tid, path_map)
        title = short_title(topic, knowledge_mod=knowledge_mod)
        latest_day, _, _ = topic_latest_dates(topic)
        exts = topic_extensions(topic)
        badge = " 🌱" if exts else ""
        if topic_has_dispute(topic):
            badge += " ⚡"
        mj = topic.get("main_judgment") or (knowledge_mod._headline(max(topic["events"], key=_event_sort_key_desc)) if topic.get("events") else "")
        fu = topic.get("follow_up") or ""
        lines.append(
            f"| [[{note_path}|{plain(title)}]]{badge} | {latest_day or '待核'} | {len(topic.get('events', ()))}条 | "
            f"{_table_cell(mj, limit=95)} | {_table_cell(fu, limit=65)} |"
        )

    lines.extend(["", "## 各母题深度速读（无需点开子文件）"])
    for tid, topic in ordered:
        note_path, topic_canvas = topic_paths(tid, path_map)
        title = short_title(topic, knowledge_mod=knowledge_mod)
        latest_day, _, _ = topic_latest_dates(topic)
        exts = topic_extensions(topic)
        events_desc = sorted(topic.get("events", ()), key=_event_sort_key_desc, reverse=True)
        mj = topic.get("main_judgment") or (knowledge_mod._headline(events_desc[0]) if events_desc else "")
        cs = topic.get("change_summary") or ""
        fu = topic.get("follow_up") or ""
        lines.extend([
            "",
            f"### [[{note_path}|{plain(title)}]]　`{latest_day or '待核'}` · `{len(events_desc)} 条`",
            "",
            f"- **核心判断**：{plain(mj)}",
        ])
        if cs:
            lines.append(f"- **最近变化**：{plain(cs)}")
        if exts:
            lines.append("- **🌱 产业链延伸**：" + "；".join(plain(e["label"]) for e in exts[:4]))
        if fu:
            lines.append(f"- **🎯 待核路标**：{plain(fu)}")
        if events_desc:
            top_links = [
                f"[[{note_path}#^{ev['id']}|{plain(knowledge_mod._short(knowledge_mod._headline(ev), 56))}]]（{_event_day_iso(ev) or '待核'}）"
                for ev in events_desc[:2]
            ]
            lines.append("- **最新代表记录**：" + " ｜ ".join(top_links) + f" · [[{topic_canvas}|白板]]")

    return ("\n".join(lines) + "\n").encode("utf-8")


def _render_category_canvas(cat_key, members, path_map, color, *, knowledge_mod):
    """分类白板总览：按最近更新时间倒序排列，卡片链接母题 .md 与锚点。"""
    label = knowledge_mod.CATEGORIES[cat_key]
    summary_md = category_summary_path(cat_key, knowledge_mod=knowledge_mod)
    ordered = sorted(members, key=lambda item: topic_latest_dates(item[1])[2], reverse=True)
    nodes = [
        knowledge_mod._text_node(
            "root",
            f"# {label}总览\n\n{len(ordered)} 个母题（按最新更新排序） · [[{summary_md}|免点开结论总表]] · [[{knowledge_mod.OVERVIEW}|返回总白板]]",
            color, 0, 0, 1100, 138,
        )
    ]
    card_y = 208
    for offset in range(0, len(ordered), 2):
        row = []
        for slot, (tid, topic) in enumerate(ordered[offset : offset + 2]):
            note_path, topic_canvas = topic_paths(tid, path_map)
            title = short_title(topic, knowledge_mod=knowledge_mod)
            latest_day, _, _ = topic_latest_dates(topic)
            events_desc = sorted(topic.get("events", ()), key=_event_sort_key_desc, reverse=True)
            mj = topic.get("main_judgment") or knowledge_mod._topic_overview(topic)
            exts = topic_extensions(topic)
            card_lines = [f"## [[{note_path}|{plain(title)}]]", plain(knowledge_mod._short(mj, 110))]
            if exts:
                card_lines.append("🌱 " + " / ".join(plain(e["label"]) for e in exts[:2]))
            if events_desc:
                picks = [
                    f"- [[{note_path}#^{ev['id']}|{plain(knowledge_mod._short(knowledge_mod._headline(ev), 72))}]]"
                    for ev in events_desc[:2]
                ]
                card_lines.append("\n".join(picks))
            card_lines.append(f"[[{topic_canvas}|脉络白板]] · {len(events_desc)} 条 · 最新 {latest_day or '待核'}")
            text = "\n\n".join(card_lines)
            row.append(
                knowledge_mod._text_node(
                    tid, text, branch_color(topic.get("color_index", 0)), 576 * slot, card_y, 524,
                    max(310, ceil(knowledge_mod._card_height(text) * 1.15) + 42),
                )
            )
        row_h = max(c["height"] for c in row)
        nodes.extend({**c, "height": row_h} for c in row)
        card_y += row_h + 42
    return knowledge_mod._json_bytes({"nodes": nodes, "edges": []})


def _render_daily_brief(topics, path_map, mapping, *, knowledge_mod):
    """生成库根目录 `00_知识动态简报.md`：每天 2 分钟零点击读懂分歧、新延伸与近期推进。"""
    anchor_items = [(tid, t) for tid, t in topics.items() if not is_observation(t)]
    obs_items = [(tid, t) for tid, t in topics.items() if is_observation(t)]
    spinoff_count = sum(1 for _, t in anchor_items if topic_tier(t) == "spinoff")
    anchor_count = len(anchor_items) - spinoff_count
    total_events = sum(len(t.get("events", ())) for t in topics.values())

    all_events = []
    for tid, topic in anchor_items:
        note_path, _ = topic_paths(tid, path_map)
        title = short_title(topic, knowledge_mod=knowledge_mod)
        cat_label = knowledge_mod.CATEGORIES[knowledge_mod._category(topic)]
        for ev in topic.get("events", ()):
            all_events.append((_event_sort_key_desc(ev), tid, topic, title, cat_label, note_path, ev))
    all_events.sort(key=lambda item: item[0], reverse=True)

    disputes = [item for item in all_events if item[6].get("relation") in DISPUTE_RELATIONS or item[6].get("kind") in DISPUTE_KINDS][:BRIEF_DISPUTE_LIMIT]
    extensions = [item for item in all_events if (item[6].get("extension_label") or "").strip()][:BRIEF_EXTENSION_LIMIT]
    active_topics = sorted(anchor_items, key=lambda item: topic_latest_dates(item[1])[2], reverse=True)[:BRIEF_ACTIVE_TOPICS_LIMIT]

    latest_rec = max(
        (str(ev.get("recorded_at") or "") for _, t in topics.items() for ev in t.get("events", ())),
        default="",
    )
    now_str = latest_rec[:16].replace("T", " ") if len(latest_rec) >= 16 else (
        max((topic_latest_dates(t)[0] for t in topics.values()), default="") or "待核"
    )
    lines = [
        "---",
        'afr_type: "knowledge-brief"',
        f"updated_at: {_yaml_str(now_str)}",
        f"anchor_count: {anchor_count}",
        f"spinoff_count: {spinoff_count}",
        f"observation_count: {len(obs_items)}",
        f"event_count: {total_events}",
        "---",
        "",
        "# 00 · AFR 知识动态简报（免点开速览）",
        "",
        f"[[{reading_canvas.HOME}|阅读首页]] · [[{BASE_PATH}|知识全局看板 (.base)]] · [[{knowledge_mod.INDEX}|全库母题总览]] · [[{knowledge_mod.OVERVIEW}|总白板]] · [[{OBSERVATION_NOTE}|单篇观察池]]",
        "",
        f"> [!info] 知识底座状态（刷新于 {now_str}）",
        f"> 全库收敛为 **{anchor_count} 个核心母题底座**"
        + (f" + **{spinoff_count} 个深化子专题**" if spinoff_count else "")
        + f" + **{len(obs_items)} 个单篇观察个案**，沉淀 **{total_events} 条可回源证据**。",
        "> **每天只看本页**：先扫「分歧与修正」，再看「老产业链新延伸」，最后扫「近期主线推进」；存疑再点击直达原文。",
        "",
        "## ⚡ 重要分歧与判断修正",
        "",
    ]
    if disputes:
        for _, _, _, title, cat_label, note_path, ev in disputes:
            day = _event_day_iso(ev) or "待核"
            tag = ev.get("kind") if ev.get("kind") in DISPUTE_KINDS else ev.get("relation")
            source = locations.resolve(ev["source_path"], mapping)
            origin = plain(ev.get("origin") or ev.get("article_title") or "")
            lines.append(
                f"- **{day}** · `{plain(tag)}` · **[[{note_path}#^{ev['id']}|{plain(title)}]]**（{cat_label}）"
                f"：{plain(knowledge_mod._headline(ev))}　*{origin}* · [[{source}|原文]]"
            )
    else:
        lines.append("- 近期暂无新增观点分歧或更正记录。")

    lines.extend(["", "## 🌱 既有产业链新延伸（顺藤摸瓜）", ""])
    if extensions:
        seen_ext = set()
        for _, tid, _, title, cat_label, note_path, ev in extensions:
            ext_label = (ev.get("extension_label") or "").strip()
            dedup_key = (tid, ext_label)
            if dedup_key in seen_ext:
                continue
            seen_ext.add(dedup_key)
            day = _event_day_iso(ev) or "待核"
            source = locations.resolve(ev["source_path"], mapping)
            lines.append(
                f"- **{day}** · **[[{note_path}|{plain(title)}]] → `🌱 {plain(ext_label)}`**（{cat_label}）"
            )
            lines.append(
                f"  - {plain(knowledge_mod._headline(ev))} · [[{note_path}#^{ev['id']}|详情]] · [[{source}|原文]]"
            )
    else:
        lines.append("- 暂无标记为产业链延伸的新记录；后续新材料挂入既有母题延伸槽位时将自动汇总于此。")

    lines.extend(["", f"## 📈 近期活跃核心母题（最新 {len(active_topics)} 个，按更新倒序）", ""])
    lines.extend([
        "| 最近更新 | 分类 | 核心母题 | 当前一句话核心判断 | 最近增量变化 |",
        "| :---: | :--- | :--- | :--- | :--- |",
    ])
    for tid, topic in active_topics:
        note_path, _ = topic_paths(tid, path_map)
        title = short_title(topic, knowledge_mod=knowledge_mod)
        cat_label = knowledge_mod.CATEGORIES[knowledge_mod._category(topic)]
        latest_day, _, _ = topic_latest_dates(topic)
        mj = topic.get("main_judgment") or (knowledge_mod._headline(max(topic["events"], key=_event_sort_key_desc)) if topic.get("events") else "")
        cs = topic.get("change_summary") or ""
        lines.append(
            f"| {latest_day or '待核'} | {cat_label} | [[{note_path}|{plain(title)}]]（{len(topic.get('events', ()))}） | "
            f"{_table_cell(mj, limit=82)} | {_table_cell(cs, limit=68)} |"
        )

    if obs_items:
        lines.extend(["", f"## 🔎 单篇观察与个案池速览（共 {len(obs_items)} 项，不占主目录）", ""])
        for tid, topic in sorted(obs_items, key=lambda item: topic_latest_dates(item[1])[2], reverse=True)[:10]:
            title = short_title(topic, knowledge_mod=knowledge_mod)
            latest_day, _, _ = topic_latest_dates(topic)
            mj = topic.get("main_judgment") or (knowledge_mod._headline(topic["events"][-1]) if topic.get("events") else "")
            anchor = f"{OBSERVATION_NOTE}#^{topic['events'][-1]['id']}" if topic.get("events") else OBSERVATION_NOTE
            lines.append(f"- **{latest_day or '待核'}** · [[{anchor}|{plain(title)}]]：{plain(knowledge_mod._short(mj, 90))}")
        lines.append(f"- 👉 [[{OBSERVATION_NOTE}|展开全部 {len(obs_items)} 项单篇观察与原文链接]]")

    return ("\n".join(lines) + "\n").encode("utf-8")


def _render_base_view():
    """生成严格符合 Obsidian Bases 规范的交互式看板 `知识总结/知识全局看板.base`。"""
    yaml_text = """filters:
  and:
    - 'file.inFolder("知识总结")'
    - 'afr_type == "knowledge-topic"'

properties:
  file.name:
    displayName: "核心母题"
  note.domain:
    displayName: "领域"
  note.category:
    displayName: "分类"
  note.tier:
    displayName: "层级"
  note.latest_date:
    displayName: "最新材料日"
  note.event_count:
    displayName: "证据条数"
  note.source_count:
    displayName: "来源篇数"
  note.has_dispute:
    displayName: "有分歧"
  note.has_extension:
    displayName: "有延伸"
  note.latest_extension:
    displayName: "最新产业链延伸"
  note.main_judgment:
    displayName: "当前核心判断"
  note.change_summary:
    displayName: "最近变化"
  note.follow_up:
    displayName: "待核路标"

views:
  - type: table
    name: "🔥 最新动态（按日期倒序）"
    sort:
      - property: latest_date
        direction: DESC
      - property: event_count
        direction: DESC
    order:
      - file.name
      - category
      - latest_date
      - event_count
      - main_judgment
      - change_summary
      - follow_up

  - type: table
    name: "🌱 产业链新延伸"
    filters:
      and:
        - 'has_extension == true'
    sort:
      - property: latest_date
        direction: DESC
    order:
      - file.name
      - category
      - latest_extension
      - main_judgment
      - follow_up

  - type: table
    name: "⚡ 存在分歧待核"
    filters:
      and:
        - 'has_dispute == true'
    sort:
      - property: latest_date
        direction: DESC
    order:
      - file.name
      - category
      - latest_date
      - main_judgment
      - follow_up

  - type: table
    name: "🏛️ 按六大领域总览"
    groupBy:
      property: domain
      direction: ASC
    sort:
      - property: event_count
        direction: DESC
    order:
      - file.name
      - category
      - event_count
      - latest_date
      - main_judgment

  - type: cards
    name: "📇 结论卡片墙"
    sort:
      - property: latest_date
        direction: DESC
    order:
      - file.name
      - category
      - latest_date
      - main_judgment
      - latest_extension
"""
    return yaml_text.encode("utf-8")


def _render_observation_pool(obs_items, mapping, *, knowledge_mod):
    """把全部单篇跨界个案集中汇总到单页 Markdown，保留完整事件与 ^e-... 锚点。"""
    ordered = sorted(obs_items, key=lambda item: topic_latest_dates(item[1])[2], reverse=True)
    lines = [
        "---",
        'afr_type: "observation-pool"',
        f"topic_count: {len(ordered)}",
        "---",
        "",
        "# 新兴观察与单篇个案池",
        "",
        f"[[{BRIEF_PATH}|动态简报]] · [[{BASE_PATH}|全局看板]] · [[{knowledge_mod.INDEX}|全库母题总览]]",
        "",
        "> [!note] 收录说明",
        "> 本页收纳尚属单篇独立个案或暂未归入 62 个核心产业链底座的话题。所有原文锚点完整保留；未来若出现 ≥2 篇独立材料跟进并形成持续主线，将自动升格入对应分类主目录。",
        "",
    ]
    if not ordered:
        lines.append("当前观察池为空。")
        return ("\n".join(lines) + "\n").encode("utf-8")

    lines.extend([
        "| 个案观察 | 所属分类 | 日期 | 条数 | 一句话核心判断 |",
        "| :--- | :--- | :---: | :---: | :--- |",
    ])
    for _, topic in ordered:
        title = short_title(topic, knowledge_mod=knowledge_mod)
        cat_label = knowledge_mod.CATEGORIES[knowledge_mod._category(topic)]
        latest_day, _, _ = topic_latest_dates(topic)
        mj = topic.get("main_judgment") or (knowledge_mod._headline(topic["events"][-1]) if topic.get("events") else "")
        lines.append(
            f"| {plain(title)} | {cat_label} | {latest_day or '待核'} | {len(topic.get('events', ()))}条 | {_table_cell(mj, limit=90)} |"
        )

    for _, topic in ordered:
        title = short_title(topic, knowledge_mod=knowledge_mod)
        cat_label = knowledge_mod.CATEGORIES[knowledge_mod._category(topic)]
        events_desc = sorted(topic.get("events", ()), key=_event_sort_key_desc, reverse=True)
        replaced = {ev["supersedes"]: ev["id"] for ev in topic.get("events", ()) if ev.get("supersedes")}
        lines.extend([
            "",
            f"## {plain(title)}　`{cat_label}`",
            "",
            f"*{plain(knowledge_mod._title(topic))}*",
        ])
        if topic.get("main_judgment"):
            lines.extend(["", f"> **核心判断**：{plain(topic['main_judgment'])}"])
        for ev in events_desc:
            lines.append("")
            lines.extend(
                _render_event_block(
                    ev, mapping, knowledge_mod=knowledge_mod, topic_note_path=OBSERVATION_NOTE,
                    replaced=replaced, heading_level="###",
                )
            )
    return ("\n".join(lines) + "\n").encode("utf-8")


def _render_legacy_archive(archived_topics, topics, path_map, *, knowledge_mod):
    """为退出的历史 `· 材料进展` 壳子生成单页留档追溯表。"""
    entries = sorted(archived_topics.items(), key=lambda e: (e[1].get("category", ""), e[1].get("title", "")))
    lines = [
        "---",
        'afr_type: "legacy-archive-index"',
        f"archived_count: {len(entries)}",
        "---",
        "",
        "# 早期「材料进展」历史归档索引",
        "",
        f"[[{BRIEF_PATH}|动态简报]] · [[{BASE_PATH}|全局看板]] · [[{knowledge_mod.INDEX}|全库母题总览]]",
        "",
        "> [!info] 归档说明",
        f"> 以下 {len(entries)} 个早期迁移遗留的 `· 材料进展` 壳子已退出活跃分类主目录。其中有价值的证据已无损并入对应核心母题，原始完整快照保存在库外本机恢复点中。",
        "",
        "| 原历史标题 | 原分类 | 原记录数 | 处置去向 |",
        "| :--- | :--- | :---: | :--- |",
    ]
    for tid, info in entries:
        old_title = plain(info.get("title") or tid)
        cat_label = knowledge_mod.CATEGORIES.get(info.get("category", "unclassified"), "待归类")
        ev_cnt = info.get("event_count", 0)
        target_id = info.get("merged_into") or ""
        if target_id and target_id in topics:
            t_note, _ = topic_paths(target_id, path_map)
            t_title = short_title(topics[target_id], knowledge_mod=knowledge_mod)
            dest = f"有效证据并入 [[{t_note}|{plain(t_title)}]]"
        else:
            dest = plain(info.get("disposition") or "早期杂糅壳子归档（原件见资料档案）")
        lines.append(f"| {old_title} | {cat_label} | {ev_cnt} | {dest} |")
    return ("\n".join(lines) + "\n").encode("utf-8")


def projections(vault, state, selected=None, categories=(), *, knowledge_mod):
    """生成 anchor-tree-v1 全套 Obsidian 投影（零碎白板、短名扁平目录、三大免点开视图）。"""
    topics = state.get("topics") or {}
    if not topics or (selected is not None and not selected):
        return {}
    mapping = locations.load(vault)
    path_map = topic_path_map(topics, knowledge_mod=knowledge_mod)
    generated = {}
    groups = defaultdict(list)
    obs_items = []
    category_filter = None if selected is None else set(categories)
    obs_dirty = selected is None

    for identifier, topic in topics.items():
        if is_observation(topic):
            obs_items.append((identifier, topic))
            if selected is not None and identifier in selected:
                obs_dirty = True
            continue
        category = knowledge_mod._category(topic)
        groups[category].append((identifier, topic))
        if selected is None or identifier in selected:
            generated.update(render_anchor_topic(identifier, topic, topics, path_map, mapping, knowledge_mod=knowledge_mod))
            if category_filter is not None:
                category_filter.add(category)

    anchor_total = sum(len(v) for v in groups.values())
    index_lines = [
        "---",
        'afr_type: "knowledge-index"',
        f"anchor_count: {anchor_total}",
        f"observation_count: {len(obs_items)}",
        "---",
        "",
        f"# 知识总结总览（{anchor_total} 核心母题底座）",
        "",
        f"[[{BRIEF_PATH}|00_知识动态简报]] · [[{BASE_PATH}|知识全局看板 (.base)]] · [[{knowledge_mod.OVERVIEW}|知识总结总白板]] · [[{OBSERVATION_NOTE}|单篇观察池（{len(obs_items)}）]]",
        "",
    ]

    overview_nodes = [
        knowledge_mod._text_node(
            "root",
            f"# 知识总结底座\n\n{anchor_total} 个核心母题 · {len(obs_items)} 个观察池个案\n\n"
            f"[[{BRIEF_PATH}|每日动态简报]] · [[{BASE_PATH}|全局看板]] · [[{reading_canvas.HOME}|阅读首页]]",
            ROOT_COLOR, 0, 0, 480, 160,
        )
    ]
    column_tops = [230, 230, 230]
    entry_height, entry_step = 88, 106

    for position, (domain, name, color, entries) in enumerate(knowledge_mod.DOMAINS):
        keys = [key for key, _ in entries if key in groups]
        if not keys:
            continue
        column = position % 3
        x = column * 504
        y = column_tops[column]
        height = 46 + entry_step * len(keys)
        overview_nodes.append({
            "id": "domain-" + domain, "type": "group", "label": name,
            "color": color, "x": x, "y": y, "width": 450, "height": height,
        })
        index_lines.extend([f"## {name}", ""])
        for index, key in enumerate(keys):
            label = knowledge_mod.CATEGORIES[key]
            cat_canvas = category_canvas_path(key, knowledge_mod=knowledge_mod)
            cat_md = category_summary_path(key, knowledge_mod=knowledge_mod)
            members = sorted(groups[key], key=lambda item: topic_latest_dates(item[1])[2], reverse=True)
            overview_nodes.append(
                knowledge_mod._text_node(
                    "category-" + key,
                    f"[[{cat_md}|{label}结论总表]]　·　{len(members)} 题\n[[{cat_canvas}|白板总览]]",
                    color, x + 22, y + 24 + entry_step * index, 406, entry_height,
                )
            )
            index_lines.extend([f"### [[{cat_md}|{label}]]（{len(members)} 题）", ""])
            if category_filter is None or key in category_filter:
                generated[cat_md] = _render_category_summary(key, members, path_map, knowledge_mod=knowledge_mod)
                generated[cat_canvas] = _render_category_canvas(key, members, path_map, color, knowledge_mod=knowledge_mod)
            for tid, topic in members:
                note_path, _ = topic_paths(tid, path_map)
                title = short_title(topic, knowledge_mod=knowledge_mod)
                latest_day, _, _ = topic_latest_dates(topic)
                mj = topic.get("main_judgment") or (knowledge_mod._headline(max(topic["events"], key=_event_sort_key_desc)) if topic.get("events") else "")
                exts = topic_extensions(topic)
                ext_tag = f" `🌱 {plain(exts[0]['label'])}`" if exts else ""
                index_lines.append(
                    f"- **[[{note_path}|{plain(title)}]]**（{latest_day or '待核'} · {len(topic.get('events', ()))}条）{ext_tag}：{plain(knowledge_mod._short(mj, 78))}"
                )
            index_lines.append("")
        column_tops[column] += height + 78

    generated[knowledge_mod.OVERVIEW] = knowledge_mod._json_bytes({"nodes": overview_nodes, "edges": []})
    generated[knowledge_mod.INDEX] = ("\n".join(index_lines) + "\n").encode("utf-8")
    generated[BRIEF_PATH] = _render_daily_brief(topics, path_map, mapping, knowledge_mod=knowledge_mod)
    generated[BASE_PATH] = _render_base_view()
    if obs_dirty or obs_items:
        generated[OBSERVATION_NOTE] = _render_observation_pool(obs_items, mapping, knowledge_mod=knowledge_mod)
    archived = state.get("archived_topics") or {}
    if archived and (selected is None or LEGACY_ARCHIVE_NOTE not in state.get("projections", {})):
        generated[LEGACY_ARCHIVE_NOTE] = _render_legacy_archive(archived, topics, path_map, knowledge_mod=knowledge_mod)
    return generated
