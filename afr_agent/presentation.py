"""发表可回源的白板，保留初读页与用户编辑。"""
from collections import defaultdict
import colorsys
import contextlib
import fcntl
import math
from itertools import islice
import os
import sqlite3
import json
from pathlib import Path
import re
import unicodedata

from . import locations, material_quality, reading_store, storage
from .board_style import ROOT_COLOR, branch_color as pastel_branch_color
from .intake import _file_stamp, digest, inside, plain, exclusive_json, source_bytes, source_digest
from .library import RequestError
from .evidence_quality import excerpt as source_excerpt

ARCHIVE_BOARD_LAYOUT = "archive_columns_v1"
PASTEL_ARCHIVE_BOARD_LAYOUT = "archive_columns_v2"
CHAPTER_READING_LAYOUT = "chapters_v1"
CHAPTER_READING_MARKER = "<!-- AFR:READING:chapters_v1 -->"
PREVIEW_FILENAME = "快速预览.md"
MAX_READING_CHAPTERS = 7
ORIGINAL_ARGUMENT = "该组保留完整固定原文。"
OLD_CARD_PLACEHOLDER = "打开本话题阅读对应的完整固定原文。"

COLORS = ["#97b0c0","#a1b99e","#d0b397","#b7a5c5","#9cbdb6","#c3acba","#b6bd8e","#b1accc"]


def text_width(value):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in value)


def branch_color(index):
    if index < len(COLORS):
        return COLORS[index]
    hue = ((index - len(COLORS)) * 0.61803398875 + 0.12) % 1
    rgb = colorsys.hls_to_rgb(hue, 0.70, 0.27)
    return "#" + "".join(f"{round(component * 255):02x}" for component in rgb)


def card_body(evidence, group, *, preview=False):
    """老签发卡缺正文时，以同组固定原文补足可读内容。"""
    numbered = [(number, evidence["parts"][number - 1])
                for number in range(group["start"], group["end"] + 1)]
    body = [(number, " ".join(part["text"].split())) for number, part in numbered
            if part.get("kind") not in {"heading", "title"} and part["text"].strip()]
    first = body[0][0] if body else group["start"]
    summary = group["summary"]
    if not preview and group.get("viewpoints"):
        first = group["viewpoints"][0]["evidence"][0]["number"]
    if preview or not body or summary.strip() != OLD_CARD_PLACEHOLDER:
        return summary, first
    title = re.sub(r"[^\w]", "", group["title"])
    phrases = {title[index:index + 2] for index in range(len(title) - 1)}
    candidates = []
    for number, part in body:
        for sentence in re.split(r"(?<=[。！？])", part):
            sentence = sentence.strip()
            if len(sentence) >= 15:
                candidates.append((sum(word in sentence for word in phrases), number, sentence))
    if not candidates:
        candidates = [(0, number, text) for number, text in body]
    _, number, excerpt = max(candidates, key=lambda item: (item[0], min(len(item[2]), 120), -item[1]))
    if len(excerpt) > 195:
        excerpt = excerpt[:195].rstrip() + "…"
    return "固定原文摘录\n\n" + excerpt, number


def supplement_card_text(text, evidence, group, supplement, *, archive=False, escape=plain):
    """替换旧签发卡的摘录正文与回源位置，保留原有标题和分组。"""
    previous, prior_number = card_body(evidence, group)
    summary = supplement["summary"]
    if archive and len(summary) > 105 and "\n" not in summary:
        summary = re.sub(r"^(.+?[。！？]+[”’」』）】]*)(?=\S)", r"\1\n\n", summary, count=1)
    old_source = f"[[{evidence['folder']}/固定原文.md#^e{prior_number}|查看原文]]"
    new_source = f"[[{evidence['folder']}/固定原文.md#^e{supplement['evidence_number']}|查看原文]]"
    if text.count(escape(previous)) != 1 or text.count(old_source) != 1:
        raise RequestError("article_publication_changed")
    return text.replace(escape(previous), escape(summary), 1).replace(old_source, new_source, 1)


def board(evidence, groups, preview=False, *, layout=None, escape=plain):
    if layout in (ARCHIVE_BOARD_LAYOUT, PASTEL_ARCHIVE_BOARD_LAYOUT):
        pastel = layout == PASTEL_ARCHIVE_BOARD_LAYOUT
        return _archive_columns_board(evidence, groups, preview,
                                      palette=pastel_branch_color if pastel else branch_color,
                                      root_color=ROOT_COLOR if pastel else COLORS[0], escape=escape)

    relative = evidence["folder"]
    caption = "原文结构 · 可先阅读" if preview else "文章思维导图"
    root_text = f"### {escape(evidence['title'])}\n\n{caption}"
    root_text += f"\n\n[[{relative}/固定原文.md|固定原文]] · [[{relative}/原件{evidence['suffix']}|原件]]"
    if evidence["gaps"]:
        root_text += "\n\n保留读取缺口，详见固定原文。"

    nodes, edges = [], []

    def card(key, text, x, y, width, height, color):
        nodes.append(dict(id=key, type="text", text=text, x=x, y=y, width=width, height=height, color=color))

    def connect(parent, child, color):
        edges.append(dict(id=parent + "-" + child, fromNode=parent, fromSide="right",
                          toNode=child, toSide="left", toEnd="none", color=color))

    branches = defaultdict(list)
    for number, group in enumerate(groups, 1):
        branches[group["branch"]].append((number, group))
    y = 0
    for index, (branch, children) in enumerate(branches.items()):
        color = branch_color(index)
        key = f"b{index}"
        start_y = y
        for number, group in children:
            summary, cite = card_body(evidence, group, preview=preview)
            source = f"{relative}/固定原文.md#^e{cite}"
            reading = source if preview else f"{relative}/完整阅读.md#^topic-{number}"
            label = group["title"].replace("|", "｜").replace("[", "［").replace("]", "］")
            text = f"### [[{reading}|{escape(label)}]]\n\n{escape(summary)}\n\n[[{source}|查看原文]]"
            lines = math.ceil(text_width(label) / 30) + math.ceil(text_width(summary) / 37)
            height = max(215, 145 + (lines + summary.count("\n")) * 38)
            child = f"t{number}"
            card(child, text, 920, y, 520, height, color)
            connect(key, child, color)
            y += height + 50
        branch_height = max(125, 70 + math.ceil(text_width(branch) / 15) * 36)
        card(key, "### " + escape(branch), 530, (start_y + y - branch_height - 50) // 2, 280, branch_height, color)
        connect("article", key, color)
        y += 60
    root_height = max(285, 200 + math.ceil(text_width(evidence["title"]) / 24) * 38)
    card("article", root_text, 0, max(0, (y - root_height) // 2), 425, root_height, COLORS[0])
    return {"nodes": nodes, "edges": edges}


def _wrapped_lines(value, width):
    return sum(max(1, math.ceil(text_width(line) / width)) for line in value.split("\n"))


def article_card_height(title, summary, width, *, chapter_label=""):
    # Canvas 的实际换行受正文内边距影响，再留出标题与回原文入口的空间。
    columns = max(14, (width - 52) // 10)
    height = 118 + 37 * _wrapped_lines(title, columns) + 32 * _wrapped_lines(summary, columns)
    if chapter_label:
        height += 18 + 30 * _wrapped_lines(chapter_label, columns)
    return max(220, height)


def _archive_columns_board(evidence, groups, preview, *, palette, root_color, escape=plain):
    # 章节按初次出现排列，同一章节的卡片保持原稿顺序。
    topics_by_branch = defaultdict(list)
    for number, group in enumerate(groups, 1):
        topics_by_branch[" ".join(group["branch"].split())].append((number, group))
    # 同一主线下的独立判断可并排阅读，背景和承上启下的卡仍随原序排列。
    fanout = {}
    lanes = []
    cards_per_lane = 4
    for index, (branch, topics) in enumerate(topics_by_branch.items()):
        judgments = [frozenset(" ".join(record["judgment"].split()) for record in group.get("viewpoints", []))
                     for _, group in topics]
        if not preview and 2 <= len(topics) <= 4 and all(judgments) and len(set(judgments)) == len(topics):
            fanout[index] = len(topics)
            lanes.extend((branch, [topic], index, False) for topic in topics)
        else:
            for start in range(0, len(topics), cards_per_lane):
                lanes.append((branch, topics[start:start + cards_per_lane], index, bool(start)))

    relative = evidence["folder"]
    fixed_source = f"{relative}/固定原文.md"
    full_reading = f"{relative}/完整阅读.md"
    card_width, column_gap, card_gap, row_gap, columns = 520, 70, 55, 100, 4
    nodes, edges = [], []
    rows = []
    row = []
    for lane in lanes:
        branch_index = lane[2]
        required = fanout.get(branch_index, 1) if not row or row[-1][2] != branch_index else 1
        if len(row) + required > columns:
            rows.append(row)
            row = []
        row.append(lane)
    if row:
        rows.append(row)

    def card(key, text, x, y, width, height, color):
        nodes.append(dict(id=key, type="text", text=text, x=x, y=y, width=width, height=height, color=color))

    def connect(parent, child, color):
        edges.append(dict(id=parent + "-" + child, fromNode=parent, fromSide="bottom",
                          toNode=child, toSide="top", toEnd="none", color=color))

    def route(row):
        return " · ".join(dict.fromkeys(escape(branch) for branch, _, _, _ in row))

    first = evidence["parts"][0] if evidence["parts"] else None
    title = evidence["title"]
    if first and (first["kind"] == "title" or (first["kind"] == "heading" and first["text"].startswith("# "))):
        title = " ".join(first["text"].lstrip("# ").split()) or title
    title = escape(title)
    caption = "原文结构 · 可先阅读" if preview else "文章思维导图"
    links = f"[[{fixed_source}|固定原文]] · [[{relative}/原件{evidence['suffix']}|原件]]"
    if not preview:
        links += f" · [[{full_reading}|完整阅读]]"
    root_text = f"### {title}\n\n{caption}\n\n{links}"
    root_height = 154 + 34 * _wrapped_lines(title, 47)
    if rows:
        first_route = route(rows[0])
        if len(rows) > 1:
            first_route = "第 1 行：" + first_route
        root_text += f"\n\n**阅读地图** · 从左向右选主题\n\n{first_route}"
        root_height += 47 + 28 * _wrapped_lines(first_route, 58)
        if len(rows) > 1:
            root_text += f"\n\n共 {len(rows)} 行章节，向下查看后续章节。每列从上往下读。"
            root_height += 58
    if evidence["gaps"]:
        root_text += "\n\n保留读取缺口，详见固定原文。"
        root_height += 44
    card("article", root_text, 0, 0, 560, root_height, root_color)

    row_top = 0
    for row_number, row in enumerate(rows, 1):
        guide = "article"
        guide_height = root_height
        if row_number > 1:
            guide = f"row{row_number}"
            row_route = route(row)
            guide_height = 82 + 28 * _wrapped_lines(row_route, 54)
            card(guide, f"### 阅读地图 · 第 {row_number} 行\n\n{row_route}", 0, row_top, card_width,
                 guide_height, root_color)
        first_top = row_top + guide_height + row_gap
        row_bottom = first_top
        branch_nodes = {}
        for column, (branch, _, branch_index, _) in enumerate(row):
            if branch_index not in fanout or branch_index in branch_nodes:
                continue
            lane_count = fanout[branch_index]
            x = column * (card_width + column_gap)
            width = lane_count * card_width + (lane_count - 1) * column_gap
            branch_key = f"branch-{branch_index}"
            height = 48 + 34 * _wrapped_lines(branch, (width - 52) // 10)
            card(branch_key, f"### {escape(branch)}", x, first_top, width, height, palette(branch_index))
            connect(guide, branch_key, palette(branch_index))
            branch_nodes[branch_index] = (branch_key, first_top + height + card_gap)
        for column, (branch, topics, branch_index, continued) in enumerate(row):
            x = column * (card_width + column_gap)
            color = palette(branch_index)
            parent, y = branch_nodes.get(branch_index, (guide, first_top))
            for number, group in topics:
                summary, cite = card_body(evidence, group, preview=preview)
                source = f"{fixed_source}#^e{cite}"
                reading = source if preview else f"{full_reading}#^topic-{number}"
                label = escape(group["title"].replace("|", "｜").replace("[", "［").replace("]", "］"))
                # 较长摘要把第一句单独成段，保留其余原句与模型已有的段落。
                if len(summary) > 105 and "\n" not in summary:
                    summary = re.sub(r"^(.+?[。！？]+[”’」』）】]*)(?=\S)", r"\1\n\n", summary, count=1)
                topic_text = f"### [[{reading}|{label}]]\n\n{escape(summary)}\n\n[[{source}|查看原文]]"
                chapter = ""
                if parent == guide and (continued or escape(branch).strip() != label.strip()):
                    chapter = escape(branch) + ("（续）" if continued else "")
                    topic_text = f"**{chapter}**\n\n{topic_text}"
                key = f"t{number}"
                height = article_card_height(group["title"], summary, card_width, chapter_label=chapter)
                card(key, topic_text, x, y, card_width, height, color)
                connect(parent, key, color)
                parent = key
                row_bottom = max(row_bottom, y + height)
                y += height + card_gap
        row_top = row_bottom + row_gap
    return {"nodes": nodes, "edges": edges}


_SOURCE_ROWS = "FROM articles a LEFT JOIN receipts r ON r.sha=a.sha WHERE a.sha"


class EvidenceBatch:
    """只在一次跨文档查询内复用数据库回执。读取正文前结束只读事务，不阻塞写入。"""
    def __init__(self, vault, identifiers):
        self.vault = vault
        self.mapping = locations.load(vault)
        self._rows = {}
        with reading_store.reader(vault, ".afr/intake.sqlite") as db:
            if db is None:
                return
            for index in range(0, len(identifiers), 256):
                part = identifiers[index:index+256]
                marks = ",".join("?" for _ in part)
                sql = f"SELECT a.sha,a.folder,r.evidence,r.reading {_SOURCE_ROWS} IN ({marks})"
                for sha, folder, evidence, reading in db.execute(sql, part):
                    self._rows[sha] = folder, evidence, reading

    def read(self, identifier):
        return _check_evidence(self.vault, identifier, self._rows.get(identifier), self.mapping)


def evidence_for(vault, identifier, *, mapping=None):
    if not re.fullmatch(r"[0-9a-f]{64}", identifier):
        raise RequestError("invalid_request")
    db = inside(vault, ".afr/intake.sqlite")
    if not db.exists():
        raise RequestError("not_found")
    with contextlib.closing(storage.connect(db, readonly=True)) as conn:
        sql = f"SELECT a.folder,r.evidence,r.reading {_SOURCE_ROWS}=?"
        row = conn.execute(sql, (identifier,)).fetchone()
    return _check_evidence(vault, identifier, row, mapping)


def _check_evidence(vault, identifier, row, mapping):
    if not row:
        raise RequestError("not_found")
    if row[1] is None or row[2] is None:
        raise RequestError("evidence_changed")
    moved = locations.load(vault) if mapping is None else mapping
    actual = locations.resolve(row[0], moved)
    path = inside(vault, actual)
    raw = source_bytes(inside(vault, actual + "/证据索引.json"))
    if digest(raw) != row[1]:
        raise RequestError("evidence_changed")
    evidence = json.loads(raw)
    original = evidence["folder"]
    if evidence["sha256"] != identifier or locations.resolve(original, moved) != actual:
        raise RequestError("version_conflict")
    fixed = source_bytes(inside(vault, actual + "/固定原文.md"))
    if original != actual:
        mapping = {original: actual}
        try:
            normalized = locations.rewrite(fixed.decode("utf-8"), mapping, reverse=True)
        except UnicodeDecodeError:
            raise RequestError("evidence_changed") from None
        if locations.rewrite(normalized, mapping).encode() != fixed:
            raise RequestError("evidence_changed")
        fixed = normalized.encode()
    if digest(fixed) != row[2]:
        raise RequestError("evidence_changed")
    if source_digest(inside(vault, actual + "/原件" + evidence["suffix"])) != identifier:
        raise RequestError("evidence_changed")
    return path, evidence


def publish(vault, identifier, plan):
    """外部计划作为本地草稿留存，正式页由独立校读流程签发。"""
    _, evidence = evidence_for(vault, identifier)
    from .semantic import fingerprint, receipt, validate

    if not isinstance(plan, dict) or plan.get("sha256") != identifier:
        raise RequestError("invalid_plan")
    groups = plan.get("groups")
    validate(groups, 1, len(evidence["parts"]))
    draft = {"sha256": identifier, "groups": groups}
    draft_sha = fingerprint(draft)
    path = receipt(vault, identifier, f"draft-{draft_sha}")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        exclusive_json(path, draft)
    except FileExistsError:
        if json.loads(source_bytes(path)) != draft:
            raise RequestError("invalid_plan") from None
    return {"sha256": identifier, "state": "draft", "draft_sha256": draft_sha, "topics": len(groups)}


def topic_section(evidence, number, group, *, include_source_text=False, escape=plain):
    lines = [f"## {escape(group['title'])}", escape(group["argument"]), f"^topic-{number}", "### 原文依据"]
    for index in range(group["start"], group["end"] + 1):
        lines.append(f"[[{evidence['folder']}/固定原文.md#^e{index}|原文第 {index} 段]]")
        if include_source_text:
            original = escape(evidence["parts"][index - 1]["text"])
            lines.append("\n".join("> " + line for line in original.splitlines()))
    return "\n\n".join(lines)


def _source_heading(text):
    return " ".join(re.sub(r"^#{1,6}\s+", "", text.strip()).split())


def _reading_title(evidence):
    title = evidence["title"]
    first = next(iter(evidence["parts"]), None)
    if first and (first["kind"] == "title" or (first["kind"] == "heading" and (
            first["text"].startswith("# ") or re.fullmatch(r"export[_-]\d+", title, re.I)))):
        return _source_heading(first["text"]) or title
    return title


def reading_chapters(evidence, groups):
    """用白板主线组织章节，保留原文与各张卡片的顺序。"""
    branches = {}
    previous = None
    for number, group in enumerate(groups, 1):
        branch = " ".join(group["branch"].split())
        if branch != previous:
            branches[number] = branch
            previous = branch
    if len(branches) <= MAX_READING_CHAPTERS:
        return branches

    # 卡片主题过密时，沿用作者的章节边界。段内的小标题仍随正文阅读。
    outline = {}
    article_title = _source_heading(_reading_title(evidence))
    for number, group in enumerate(groups, 1):
        for part in evidence["parts"][group["start"] - 1:group["end"]]:
            if part["kind"] != "heading":
                continue
            title = _source_heading(part["text"])
            if title and title != article_title:
                outline[number] = title
                break
    if len(outline) < 2:
        outline = branches
    if 1 not in outline:
        outline = {1: branches[1], **outline}
    if len(outline) <= MAX_READING_CHAPTERS:
        return outline

    starts = list(outline)
    return {number: outline[number] for number in
            (starts[index * len(starts) // MAX_READING_CHAPTERS] for index in range(MAX_READING_CHAPTERS))}


def chapter_topic_section(evidence, number, group, *, chapter=None, canvas_path=None, escape=plain):
    if group["argument"] == ORIGINAL_ARGUMENT:
        parts = evidence["parts"][group["start"] - 1:group["end"]]
        body = []
        article_title = _source_heading(_reading_title(evidence))
        for part in parts:
            text = part["text"].strip()
            if part["kind"] in {"heading", "title"}:
                text = _source_heading(text)
                if not body and text in {chapter, article_title}:
                    continue
            if text:
                body.append(text)
        prose = "\n\n".join(body) or group["title"]
    else:
        prose = group["argument"].strip()
    prose = prose.replace("\r\n", "\n").replace("\r", "\n")
    first, separation, remaining = escape(prose).partition("\n\n")
    anchored = f"{first.rstrip()} ^topic-{number}{separation}{remaining}"
    if group.get("viewpoints"):
        source = f"{evidence['folder']}/固定原文.md"
        canvas = canvas_path or f"{evidence['folder']}/文章白板.canvas"
        for record in group["viewpoints"]:
            origin = {"reported_fact": "来源陈述", "interpretation": "解释", "forecast": "预测",
                      "recommendation": "建议", "uncertainty": "不确定性"}[record["kind"]]
            anchored += f"\n\n**{escape(record['judgment'])}** · {escape(record['speaker'])}（{origin}）"
            for label, field in (("依据", "grounds"), ("适用条件", "conditions")):
                if record[field]:
                    items = "；".join(escape(item) for item in record[field])
                    anchored += f"\n\n**{label}**　{items}"
            for citation in record["evidence"]:
                anchor = citation["number"]
                quote = escape(" ".join(citation["quote"].split()))
                anchored += f"\n\n> {quote} · [[{source}#^e{anchor}|原文第 {anchor} 段]]"
        anchored += f"\n\n[[{canvas}|返回文章白板]]"
    return f"<!-- AFR:TOPIC:{number} -->\n\n{anchored}\n\n<!-- /AFR:TOPIC:{number} -->"


def reading_markdown(evidence, groups, *, canvas_path=None, include_source_text=False, layout=None):
    folder = evidence["folder"]
    canvas_path = canvas_path or f"{folder}/文章白板.canvas"
    title = _reading_title(evidence) if layout == CHAPTER_READING_LAYOUT else evidence["title"]
    body = [f"# {plain(title)}", f"[[{canvas_path}|文章白板]]"]
    if layout != CHAPTER_READING_LAYOUT:
        body.extend(topic_section(evidence, number, group, include_source_text=include_source_text)
                    for number, group in enumerate(groups, 1))
        return "\n\n".join(body) + "\n"

    body.insert(0, CHAPTER_READING_MARKER)
    body[2] += f" · [[{folder}/固定原文.md|固定原文]]"
    chapters = reading_chapters(evidence, groups)
    for number, group in enumerate(groups, 1):
        chapter = chapters.get(number)
        if chapter:
            body.append(f"## {plain(chapter)}")
        body.append(chapter_topic_section(evidence, number, group, chapter=chapter, canvas_path=canvas_path))
        if number == len(groups) or number + 1 in chapters:
            first = max(start for start in chapters if start <= number)
            source = groups[first - 1]["start"]
            body.append(f"[[{folder}/固定原文.md#^e{source}|本节原文]]")
    return "\n\n".join(body) + "\n"


def write_fast_preview(vault, identifier):
    """用已核验的固定原文生成草稿。只有成功新建的草稿才能登记归属。"""
    try:
        folder, evidence = evidence_for(vault, identifier)
        signature = preview_on_intake(vault, folder, evidence)
    except (RequestError, OSError):
        return None
    if not signature:
        return None
    try:
        path = reading_store.local_path(vault, ".afr/intake.sqlite")
        with contextlib.closing(storage.connect(path)) as db, db:
            material_quality.mark_preview(db, identifier, signature)
    except (OSError, RequestError, sqlite3.Error):
        # 无法确定归属时，签发阶段按用户文件保留。
        pass
    return (folder / PREVIEW_FILENAME).relative_to(vault).as_posix()


def resume_previews(conn, vault, moved):
    """只重试明确失败的投影，不能把用户主动删除的草稿重新生成。"""
    import time

    due = conn.execute("SELECT sha,attempts FROM pending_previews WHERE retry_at<=? "
                       "ORDER BY retry_at,rowid LIMIT 8", (time.time(),)).fetchall()
    for sha, attempts in due:
        try:
            folder, evidence = evidence_for(vault, sha, mapping=moved)
            signature = preview_on_intake(vault, folder, evidence)
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError):
            material_quality.defer_preview(conn, sha, attempts)
            continue
        if signature:
            material_quality.mark_preview(conn, sha, signature)
        conn.execute("DELETE FROM pending_previews WHERE sha=?", (sha,))


def preview_on_intake(vault, folder, evidence, *, stage=None):
    """新档案随整个临时目录一起发布。补写旧档案时仍走独占写入，保留未知归属的预览。"""
    if stage is None and any((folder / name).is_file() for name in
                             ("文章白板.canvas", "完整阅读.md", PREVIEW_FILENAME)):
        return None
    content = _preview_bytes(folder.relative_to(vault).as_posix(), folder.name, evidence)
    if stage is None:
        storage.write_projection(folder / PREVIEW_FILENAME, None, content)
    else:
        target = stage / PREVIEW_FILENAME
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    return digest(content)


def _preview_bytes(rel_folder, fallback_title, evidence):
    from . import entities, rotation_genre

    parts = evidence.get("parts") or []
    title = evidence.get("title") or fallback_title
    body_sample = "\n".join(str(p.get("text") or "") for p in parts[:25])
    genre_info = rotation_genre.detect_document_genre(title, body_sample)
    genre_labels = {
        "market_rotation": "市场节奏与板块轮动",
        "theory_canon": "交易方法论原典",
        "industrial_report": "产业与公司研究",
    }
    genre_label = genre_labels.get(genre_info.get("genre"), "研究材料")
    matched_sector = entities.match_chain_node(f"{title} {body_sample[:3000]}")
    companies = entities.extract_company_claims(body_sample[:8000], limit=6)
    headings = list(islice((
        (idx, re.sub(r"^#{1,6}\s+", "", str(p.get("text") or "")).strip())
        for idx, p in enumerate(parts, 1)
        if p.get("kind") in {"heading", "title"} and str(p.get("text") or "").strip()
    ), 12))
    leads = list(islice((
        (idx, source_excerpt(str(p.get("text") or ""), 220))
        for idx, p in enumerate(parts, 1)
        if p.get("kind") != "heading" and len(str(p.get("text") or "").strip()) >= 18
    ), 5))

    lines = [
        f"# {plain(title)}（快速预览）",
        "",
        "> [!WARNING] 快速预览（未校读草稿 · 不会进入正式知识账本）",
        "> 这是本机提取的文字。研读和校读进度见阅读首页。签发后会保留你改写过的预览。",
        "",
        f"- {plain(genre_label)} · 共 {len(parts)} 段固定原文" if parts else "- 未提取到正文，请核对原件或补充可搜索的文字版。",
        f"- [[{rel_folder}/固定原文.md|查看固定原文]] · [[{rel_folder}/原件{evidence.get('suffix', '')}|打开原件]]",
    ]
    notices = material_quality.warnings(evidence)
    if notices:
        lines.extend(["", f"## 需要核对的内容（{len(notices)} 项）", ""])
        for notice in notices[:8]:
            lines.append(f"- {plain(notice)}" + material_quality.page_link(evidence, rel_folder, notice))
        if len(notices) > 8:
            lines.append(f"- [[{rel_folder}/固定原文.md|查看全部读取缺口]]")
    if matched_sector or companies:
        lines.extend(["", "## 初步识别", ""])
    if matched_sector:
        lines.append(f"- 产业链匹配为{plain(matched_sector)}")
    if companies:
        comp_str = "、".join(
            f"{plain(c['company'])}（{c['ts_code']}）" if c.get("ts_code") else plain(c["company"])
            for c in companies
        )
        lines.append(f"- 可能涉及的 A 股公司有{comp_str}")
    if headings:
        lines.extend(["", "## 文档结构速览", ""])
        for idx, h in headings:
            lines.append(f"- [[{rel_folder}/固定原文.md#^e{idx}|{plain(source_excerpt(h, 90))}]]")
    if leads:
        lines.extend(["", "## 开头段落摘录", ""])
        for idx, snippet in leads:
            lines.append(f"- {plain(snippet)} · [[{rel_folder}/固定原文.md#^e{idx}|第 {idx} 段]]")

    return ("\n".join(lines) + "\n").encode("utf-8")


def _retire_preview(vault, folder, identifier):
    """未知归属、手写增补或签发时正被保存的草稿原样保留。"""
    target = folder / PREVIEW_FILENAME
    try:
        before = _file_stamp(target.lstat())
        with reading_store.reader(vault, ".afr/intake.sqlite") as db:
            if db is None:
                return
            row = db.execute("SELECT preview_digest FROM material_quality WHERE sha=?", (identifier,)).fetchone()
        if row and row[0] and source_digest(target) == row[0] and before == _file_stamp(target.lstat()):
            target.unlink()
        else:
            path = reading_store.local_path(vault, ".afr/intake.sqlite")
            with contextlib.closing(storage.connect(path)) as db, db:
                db.execute("UPDATE material_quality SET preview_protected=1 WHERE sha=?", (identifier,))
    except (OSError, RequestError, sqlite3.Error):
        # 草稿缺失、旧库没有归属记录或无法确认时，仍以已落盘的签发为准。
        return


def _publish_reviewed(vault, identifier):
    from .semantic import handoff_publication, missing_card_bodies, receipt, signed_plan

    folder, evidence = evidence_for(vault, identifier)
    proof = {}
    plan = signed_plan(vault, identifier, evidence, proof=proof)
    groups = plan["groups"]
    if list(missing_card_bodies(groups)):
        raise RequestError("review_requires_human")
    display_evidence = {**evidence, "folder": folder.relative_to(vault).as_posix()}
    text = reading_markdown(display_evidence, groups, include_source_text=plan.get("includes_source_text", False),
                            layout=plan.get("reading_layout"))
    if plan.get("human_approved"):
        issues = plan.get("human_review_issues") or []
        note = str(plan.get("human_approval_note") or "").strip()
        banner = [
            f"> [!WARNING] 人工确认签发（保留 {len(issues)} 条校读提示，请结合固定原文审慎使用）",
        ]
        if note:
            banner.append(f"> **确认说明**：{plain(note)}")
        for item in issues[:6]:
            if isinstance(item, dict):
                banner.append(
                    f"> - 第 {item.get('source', '?')} 段（{plain(str(item.get('kind', 'other')))}）："
                    f"{plain(str(item.get('detail', ''))[:140])}"
                )
        text = "\n".join(banner) + "\n\n" + text
    # 只新建；部分发布可用同一计划安全重试。人工改动通过冲突回执保留。
    with inside(vault,".afr/publish.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        reading=inside(vault,display_evidence["folder"]+"/完整阅读.md")
        canvas=inside(vault,display_evidence["folder"]+"/文章白板.canvas")
        content=board(display_evidence, groups, layout=plan.get("board_layout"))
        if plan.get("human_approved") and content.get("nodes"):
            issues = plan.get("human_review_issues") or []
            content["nodes"][0]["text"] = (
                f"⚠️ **人工确认签发**（保留 {len(issues)} 条待核校读提示）\n\n"
                + content["nodes"][0]["text"]
            )
        from .article_argument_boards import linked_text, project
        from .questions import _write_projection

        if reading.exists():
            try:
                saved_reading = source_bytes(reading).decode("utf-8")
            except UnicodeError:
                raise RequestError("user_edit_conflict") from None
            if saved_reading != text:
                raise RequestError("user_edit_conflict")
        saved_canvas = canvas_bytes = None
        if canvas.exists():
            try:
                canvas_bytes = source_bytes(canvas)
                saved_canvas = json.loads(canvas_bytes)
            except (ValueError, UnicodeError):
                raise RequestError("user_edit_conflict") from None
            linked_nodes = [{**node, "text": linked_text(node["text"])} if "text" in node else node
                            for node in content["nodes"]]
            if saved_canvas not in (content, {**content, "nodes": linked_nodes}):
                raise RequestError("user_edit_conflict")
        project(vault, canvas, content, {reading.relative_to(vault).as_posix(): text})
        if not reading.exists():
            storage.write_projection(reading, None, text.encode("utf-8"))
        if canvas_bytes is None:
            exclusive_json(canvas,content)
        elif saved_canvas != content:
            # 旧进程可能在主板写入后、发布回执前退出。已核对旧主板完整一致。
            _write_projection(canvas, canvas_bytes, json.dumps(content, ensure_ascii=False, indent=2).encode())
        exclusive_json(receipt(vault, identifier, "publication"),
                       {"sha256": identifier, "plan_sha256": plan["plan_sha256"], "state": "published"})
        handoff_publication(vault, identifier, evidence, plan, proof)
        _retire_preview(vault, folder, identifier)
    return {"sha256": identifier, "state": "published", "review": "human_approved" if plan.get("human_approved") else "passed",
            "board": canvas.relative_to(vault).as_posix(), "topics": len(groups)}
