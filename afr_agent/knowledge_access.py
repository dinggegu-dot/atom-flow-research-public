"""同一授权范围下，目录、检索与策展使用同一套母题可见性判断。"""


def visible_events(topic, versions):
    """返回本机可用的事件及是否获准查看跨来源概述。部分授权时仅能输出原句。"""
    events = topic.get("events", ())
    approved = [event for event in events if event.get("sha256") in versions]
    complete = len(approved) == len(events) and all(
        link.get("sha256") in versions for event in events for link in event.get("evidence_links", ())
    )
    return approved, complete


def quote_only(event):
    """来源范围不完整时，只保留已经逐字校验的原文摘引与定位信息。"""
    fields = ("id", "sha256", "topic_id", "evidence_number", "date", "source_date", "source_path",
              "article_title", "viewpoint_id", "kind", "stage", "relation", "related_event", "supersedes")
    data = {k: event[k] for k in fields if k in event}
    quote = event.get("quote", "")
    return dict(data, quote=quote, claim=quote, headline=quote, origin="")
