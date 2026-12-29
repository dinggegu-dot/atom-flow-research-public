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
    cards = {(e.get("sha256"), e.get("topic_id")) for e in events}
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


def review_pages(draft, articles, issues, related_for, conflict_ids, limit):
    """普通稿只校读一次。超长稿按整母题拆开，编号和问题位置都换成本段内的位置。"""
    topics = draft["topics"]

    def split(start, end):
        section = {"topics": topics[start:end]}
        rows = [{"topic_number": i, **topic} for i, topic in enumerate(section["topics"], 1)]
        history = related_for(section)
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
                cited = _cited_articles(articles, rows[0]["events"])
                if cited:
                    payload["new_articles"] = cited
                    payload["cited_cards_only"] = True
        yield section, checked(payload, limit)

    return list(split(0, len(topics)))
