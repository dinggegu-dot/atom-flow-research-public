"""同一授权范围下，目录、检索与策展使用同一套母题可见性判断。"""


def visible_events(topic, versions):
    """返回本机可用的事件及是否获准查看跨来源概述。部分授权时仅能输出原句。"""
    events = topic.get("events", ())
    approved = [event for event in events if event.get("sha256") in versions]
    complete = len(approved) == len(events) and all(
        link.get("sha256") in versions for event in events for link in event.get("evidence_links", ())
    )
    return approved, complete


def quote_only(event, versions=()):
    """来源范围不完整时，只保留已经逐字校验的原文摘引与定位信息。"""
    fields = ("id", "sha256", "topic_id", "evidence_number", "date", "source_date", "source_path",
              "article_title", "viewpoint_id", "kind", "stage", "independence", "relation", "related_event", "supersedes")
    data = {k: event[k] for k in fields if k in event}
    # 已许可的补证只可透露身份和关系，署名可能来自跨来源综合稿。
    links = [{"sha256": proof["sha256"], "relation": proof.get("relation", ""), "origin": ""}
             for proof in event.get("evidence_links", ()) if proof.get("sha256") in versions]
    if links:
        data["evidence_links"] = links
    quote = event.get("quote", "")
    return dict(data, quote=quote, claim=quote, headline=quote, origin="")

def validation_events(catalog_entry, local_topic):
    """校验署名和是否转载只用本机记录。允许比较的事件和补证仍须在本次授权目录内。"""
    permitted = {event["id"]: event for event in catalog_entry.get("recent_events", ())}
    if catalog_entry.get("partial_scope") and local_topic:
        for raw in local_topic["events"]:
            if raw["id"] not in permitted:
                continue
            event = permitted[raw["id"]]
            allowed_proofs = {link["sha256"] for link in event.get("evidence_links", ())}
            permitted[raw["id"]] = {
                **event, "origin": raw.get("origin", ""),
                "independence": raw.get("independence", ""),
                "evidence_links": [proof for proof in raw.get("evidence_links", ())
                                   if proof["sha256"] in allowed_proofs],
            }
    return permitted
