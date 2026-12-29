"""控制策展请求的 JSON 大小。按签发观点和整项草案切分，永不裁掉数字或引用目标。"""
from __future__ import annotations

from . import knowledge
from .library import RequestError


def checked(payload, limit):
    if knowledge._payload_size(payload) > limit:
        raise RequestError("knowledge_scope_too_large")
    return payload


def _article_parts(article, limit):
    """保留文章身份、开头和缺页提示。单条观点及其所有证据编号是不可拆的单元。"""
    header = {k: v for k, v in article.items() if k not in ("viewpoints", "fallback_cards")}
    skeleton = {**header, "viewpoints": [], "fallback_cards": []}
    pieces = []
    base = knowledge._payload_size([skeleton]) + 80  # 分段序号和总段数
    current = {**header, "viewpoints": [], "fallback_cards": []}
    size = base
    for field in ("viewpoints", "fallback_cards"):
        for record in article.get(field, ()):
            cost = knowledge._payload_size(record) + 2
            if base + cost > limit:
                raise RequestError("knowledge_scope_too_large")
            if size + cost > limit:
                pieces.append(current)
                current = {**header, "viewpoints": [], "fallback_cards": []}
                size = base
            current[field].append(record)
            size += cost
    pieces.append(current)
    for i, item in enumerate(pieces, 1):
        if not item["fallback_cards"]:
            del item["fallback_cards"]
        item.update(article_part=i, article_parts=len(pieces))
        yield checked([item], limit)


def source_pages(articles, limit):
    if knowledge._payload_size(articles) <= limit:
        return [articles]
    pages, pending = [], []
    for article in articles:
        if pending and knowledge._payload_size([*pending, article]) > limit:
            pages.append(pending)
            pending = []
        if knowledge._payload_size([article]) > limit:
            pages.extend(_article_parts(article, limit))
        else:
            pending.append(article)
    if pending:
        pages.append(pending)
    return pages


def _prefix(items, budget):
    selected = []
    for item in items:
        cost = knowledge._payload_size(item) + (2 if selected else 0)
        if cost > budget:
            break
        budget -= cost
        selected.append(item)
    return selected


def proposal(articles, headers, total, preloaded, history, remaining, limit):
    """始终保留本页新证据和刚请求的查询结果，再按相关度分配目录与预读空间。"""
    payload = {
        "new_articles": articles,
        "candidate_existing_topics": headers,
        "total_authorized_topics": total,
        "tool_history": list(history),
        "remaining_tool_rounds": remaining,
    }
    if preloaded:
        payload["preloaded_topics"] = preloaded
    if knowledge._payload_size(payload) <= limit:
        return payload
    payload["context_limited"] = True
    payload["candidate_existing_topics"] = []
    payload["preloaded_topics"] = []
    # 明确请求过的资料比自动预读优先。前轮查询实在放不下时说明省略了哪几轮。
    while len(payload["tool_history"]) > 1 and knowledge._payload_size(payload) > limit:
        removed = payload["tool_history"].pop(0)
        payload.setdefault("omitted_tool_rounds", []).append(removed["round"])
    free = limit - knowledge._payload_size(payload)
    # 目录和预读都从高相关项开始，预读剩余空间可还给目录。
    payload["preloaded_topics"] = _prefix(preloaded, free // 2 if headers else free)
    payload["candidate_existing_topics"] = _prefix(headers, limit - knowledge._payload_size(payload))
    if not payload["preloaded_topics"]:
        del payload["preloaded_topics"]
    return checked(payload, limit)


def _cited_articles(articles, events):
    known = {vp["id"] for article in articles for vp in article["viewpoints"]}
    cards = {(e.get("sha256"), e.get("topic_id")) for e in events if e.get("viewpoint_id") not in known}
    viewpoints = {e.get("viewpoint_id") for e in events}
    result = []
    for article in articles:
        sha = article["sha256"]
        keep = [vp for vp in article["viewpoints"]
                if vp["id"] in viewpoints or (sha, vp["card_id"]) in cards]
        fallback = [row for row in article.get("fallback_cards", ()) if (sha, row["id"]) in cards]
        if keep or fallback:
            result.append({**article, "viewpoints": keep, "fallback_cards": fallback})
    return result


def _event_cut(events, left, right):
    """优先不切断关系。整组都指向一条起始事件时，改为在相关段附只读对照。"""
    if right - left < 2:
        raise RequestError("knowledge_scope_too_large")
    cuts = set(range(left + 1, right))
    refs = {ev["ref"]: i for i, ev in enumerate(events) if ev.get("ref")}
    for i, event in enumerate(events):
        for key in ("supersedes", "related_event"):
            target = refs.get(event.get(key))
            if target is not None:
                cuts.difference_update(range(min(i, target) + 1, max(i, target) + 1))
    if not cuts:
        return (left + right) // 2
    return min(cuts, key=lambda i: (abs(2 * i - left - right), i))


def _dependencies(events, span):
    """闭包按原草案排序。引用事件只供对照，不能混入本段的差量裁决。"""
    refs = {event["ref"]: i for i, event in enumerate(events) if event.get("ref")}
    original = set(range(*span))
    needed = original.copy()
    pending = list(original)
    while pending:
        entry = events[pending.pop()]
        for field in ("related_event", "supersedes"):
            index = refs.get(entry.get(field))
            if index is not None and index not in needed:
                pending.append(index)
                needed.add(index)
    return [events[i] for i in sorted(needed - original)]


def with_dependencies(section, linked):
    if not linked or not section["topics"]:
        return section
    topic, = section["topics"]
    return {"topics": [{**topic, "events": [*topic["events"], *linked]}]}


def _event_slice(topic, left, right):
    part = {**topic, "events": topic["events"][left:right]}
    numbers = {n + 1: n + 1 - left for n in range(left, right)}
    branches = knowledge._remap_reading_branches(topic.get("reading_branches", []), numbers)
    part["reading_branches"] = [b for b in branches if isinstance(b, dict) and b.get("arguments")]
    return part


def review_pages(draft, articles, issues, related_for, conflict_ids, limit):
    """先按母题拆分。单个母题仍超限时才按独立的事件组拆分，编号换成本段内位置。"""
    topics = draft["topics"]

    def split(start, end, span=None):
        section = {"topics": topics[start:end] if span is None else [_event_slice(topics[start], *span)]}
        rows = [{"topic_number": i, **topic} for i, topic in enumerate(section["topics"], 1)]
        linked = _dependencies(topics[start]["events"], span) if span is not None else []
        history = related_for(with_dependencies(section, linked))
        payload = {
            "new_articles": articles,
            "draft_topic_count": len(rows),
            "expected_topic_numbers": list(range(1, len(rows) + 1)),
            "draft": {"topics": rows},
            "related_existing_topics": history,
        }
        if len(rows) != len(topics):
            payload["review_scope"] = {"offset": start, "total": len(topics)}
        local = [{**issue, "topic_index": issue["topic_index"] - start}
                 for issue in issues if start < issue["topic_index"] <= end]
        if span is not None:
            left, right = span
            payload["event_scope"] = {"topic_number": start + 1, "offset": left,
                                      "total": len(topics[start]["events"])}
            if linked:
                payload["linked_draft_events"] = linked
            local = [{**issue, "event_index": issue["event_index"] - left} if "event_index" in issue else issue
                     for issue in local if "event_index" not in issue or left < issue["event_index"] <= right]
        if local:
            payload["draft_validation_issues"] = local
        if conflict_ids:
            payload["concurrent_updated_topic_ids"] = list(conflict_ids)
        if knowledge._payload_size(payload) <= limit:
            yield section, payload
            return

        # 保留被明确引用的旧记录和各相关主题的最新记录。并发修订须始终可见。
        needed = {knowledge._review_identity(t) for t in section["topics"]} | set(conflict_ids)
        payload["related_existing_topics"] = [
            {**item, "events": [ev for ev in item["events"]
                                if ev.get("referenced") or ev is item["events"][-1]]}
            for item in history if item["topic_id"] in needed
        ]
        payload["context_limited"] = True
        if knowledge._payload_size(payload) > limit:
            if end - start > 1:
                middle = (start + end) // 2
                yield from split(start, middle)
                yield from split(middle, end)
                return
            if rows:
                cited = _cited_articles(articles, [*rows[0]["events"], *linked])
                if cited:
                    payload["new_articles"] = cited
                    payload["cited_cards_only"] = True
                if knowledge._payload_size(payload) > limit:
                    events = topics[start]["events"]
                    if len(events) > knowledge.MAX_EVENTS:
                        raise RequestError("knowledge_scope_too_large")
                    left, right = span or (0, len(events))
                    middle = _event_cut(events, left, right)
                    yield from split(start, end, (left, middle))
                    yield from split(start, end, (middle, right))
                    return
        yield section, checked(payload, limit)

    return list(split(0, len(topics)))


def _source_key(item):
    if (not isinstance(item, dict) or not isinstance(item.get("sha256"), str)
            or type(item.get("topic_id")) is not int or type(item.get("evidence_number")) is not int
            or not isinstance(item.get("viewpoint_id", ""), str)):
        raise RequestError("invalid_knowledge_summary")
    return item["sha256"], item["topic_id"], item["evidence_number"], item.get("viewpoint_id", "")


def validate_segment(original, reviewed):
    """每一段只允许修改本段的证据。提前拒绝，避免把不兼容的决定写入续跑回执。"""
    if not reviewed:
        return
    if len(reviewed) != 1 or not isinstance(reviewed[0].get("events"), list) or not reviewed[0]["events"]:
        raise RequestError("invalid_knowledge_summary")
    topic = reviewed[0]
    keys = ("topic_id", "object", "dimension", "category", *knowledge.TOPIC_ANCHOR_FIELDS)
    if any(topic.get(k, "") != original.get(k, "") for k in keys):
        raise RequestError("invalid_knowledge_summary")
    sources = {_source_key(item) for item in original["events"]}
    if any(_source_key(item) not in sources for item in topic["events"]):
        raise RequestError("invalid_knowledge_summary")


def _join_event_segments(sections):
    """校读后按原始顺序还原母题。部分剔除时不继承整组的综合判断。"""
    accepted = [(source, reviewed[0]) for source, reviewed in sections if reviewed]
    if not accepted:
        return []
    merged = {**accepted[0][1], "events": [], "reading_branches": []}
    unchanged = (len(accepted) == len(sections)
                 and all(source["events"] == topic["events"] for source, topic in accepted))
    for key in knowledge.TOPIC_CARD_FIELDS:
        if not unchanged or any(t.get(key) != merged.get(key) for _, t in accepted):
            merged.pop(key, None)
    branches = {}
    for source, topic in accepted:
        offset = len(merged["events"])
        numbers = {i: offset + i for i in range(1, len(topic["events"]) + 1)}
        merged["events"].extend(topic["events"])
        raw = topic.get("reading_branches")
        if not isinstance(raw, list):
            continue
        if raw == source.get("reading_branches") and topic["events"] != source["events"]:
            # 事件被剔除而原论述分支照抄时，按未改动的证据重新定位，不能指向后一条记录。
            numbers = {i: offset + topic["events"].index(item) + 1
                       for i, item in enumerate(source["events"], 1) if topic["events"].count(item) == 1}
        for branch in knowledge._remap_reading_branches(raw, numbers):
            if not isinstance(branch, dict) or not isinstance(branch.get("arguments"), list):
                continue
            key = (branch.get("title"), branch.get("reason"))
            if all(isinstance(value, str) for value in key):
                item = branches.setdefault(key, {**branch, "arguments": []})
                item["arguments"].extend(branch["arguments"])
    merged["reading_branches"] = list(branches.values())
    return [merged]


def reviewed_topics(pages, decisions):
    result = []
    fragments = []
    for (section, payload), updates in zip(pages, decisions, strict=True):
        scope = payload.get("event_scope")
        if scope is None:
            result.extend(updates["topics"])
            continue
        topic, = section["topics"]
        fragments.append((topic, updates["topics"]))
        if scope["offset"] + len(topic["events"]) == scope["total"]:
            result.extend(_join_event_segments(fragments))
            fragments = []
    if fragments:
        raise RequestError("invalid_knowledge_summary")
    return {"topics": result}
