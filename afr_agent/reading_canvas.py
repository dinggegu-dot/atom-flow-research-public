"""正式阅读白板共用的布局、证据和库内入口。"""
import html
import os
import stat
from collections import Counter
from itertools import accumulate
from math import ceil
from pathlib import PurePosixPath
import re

from . import locations, reading_store, semantic
from .board_style import ROOT_COLOR, branch_color
from .intake import _file_stamp, inside, plain, source_bytes
from .library import RequestError
from .presentation import text_width
from .watch_inventory import stamp as path_stamp

HOME = "AFR 阅读首页.canvas"
ARCHIVE = "资料档案/资料档案.canvas"
AREAS = ("科技与产业", "宏观与金融", "企业与投资", "治理与地缘", "社会与劳动", "认知与方法", "综合研究")
PARAGRAPHS = re.compile(r"(?ms)^##[ \t]+(?:第[ \t]*(\d+)[ \t]*段|e(\d+))[ \t]*\n(.*?)\n[ \t]*\^e(\d+)[ \t]*$")
_UNESCAPE_MARKDOWN = re.compile(r"\\([\\`*_{}\[\]()#+!|^~=\->$])")


def _unescape_fixed_block(text):
    """还原固定原文中的 Markdown/HTML 转义，避免论述白板二次转义或引文定位偏移。"""
    return html.unescape(_UNESCAPE_MARKDOWN.sub(r"\1", text))


_HEADING = re.compile(r"##[ \t]+(?:第[ \t]*([1-9]\d{0,8})[ \t]*段|e([1-9]\d{0,8}))[ \t]*")
_ANCHOR = re.compile(r"(?:^|[ \t])\^e([1-9]\d{0,8})[ \t]*$")


def _verified_blocks(body):
    # 单次顺扫。缺锚时不能吞入下一段，孤立的重复锚也会使原跳转失去唯一性。
    blocks, seen = {}, set()
    current, lines = None, []
    for line in body.splitlines():
        heading = _HEADING.fullmatch(line)
        if heading:
            current, lines = int(heading[1] or heading[2]), []
            continue
        anchor = _ANCHOR.search(line)
        if anchor:
            number = int(anchor[1])
            if number in seen:
                blocks.pop(number, None)
            elif current == number and not line[:anchor.start()].strip():
                blocks[number] = " ".join(_unescape_fixed_block("\n".join(lines)).split())
            seen.add(number)
            current, lines = None, []
        elif current is not None:
            lines.append(line)
    return blocks


def fixed_blocks(vault, path, cache):
    if vault is None:
        return {}
    if path not in cache:
        try:
            body = source_bytes(inside(vault, path)).decode("utf-8")
            cache[path] = _verified_blocks(body)
        except (OSError, UnicodeError, RequestError):
            cache[path] = {}
    return cache[path]


def _excerpt(text, quote="", limit=300):
    if len(text) <= limit:
        return text
    offset = text.find(quote) if 0 < len(quote) <= limit else -1
    start = min(max(0, offset - 45), len(text) - limit)
    if start:
        boundary = max(text.rfind(mark, 0, start + 1) for mark in "。！？")
        if 0 <= start - boundary < 45:
            start = boundary + 1
    end = min(len(text), start + limit)
    if end < len(text):
        boundary = max(text.rfind(mark, start + limit // 2, end) for mark in "。！？")
        if boundary >= 0:
            end = boundary + 1
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _explicit_reason(headline, claim, candidates):
    """选择原文已经说出的解释，保留原句和所在段。"""
    def phrases(text):
        parts = re.findall(r"[一-鿿]{3,}|[A-Za-z]{3,}\d*", text)
        return {part[i:i+3].casefold() for part in parts for i in range(len(part) - 2)}

    keywords = phrases(headline) | phrases(claim)
    marker = re.compile(r"因为|由于|原因|理由|所以|因此|才会|导致|取决于|源于|带动|从而|使得|用来说明|解释为")
    best = None
    for text, target in candidates:
        if not text or len(text) < 24:
            continue
        for sentence in re.findall(r"[^。！？]+[。！？]?", text):
            sentence = sentence.strip(" •")
            overlap = len(phrases(sentence) & keywords)
            if overlap < 3 or not marker.search(sentence) or len(sentence) < 22:
                continue
            score = (overlap, min(len(sentence), 160))
            if best is None or best[0] < score:
                best = (score, _excerpt(sentence, limit=220), target)
    return best[1:] if best else None


def _regular(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def _directories(root):
    with os.scandir(root) as entries:
        return sorted((e for e in entries if e.is_dir(follow_symlinks=False)), key=lambda e: e.name)


def _registered_versions(vault, mapping):
    """只取登记表的两列。无登记的历史资料也可以按实际路径阅读。"""
    with reading_store.reader(vault, ".afr/intake.sqlite") as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='articles'").fetchone():
            return {}
        return {locations.resolve(folder, mapping): sha for folder, sha in db.execute("SELECT folder,sha FROM articles")
                if isinstance(folder, str)}


def archive_entries(vault, categories, signed_boards, *, cache=None, dirty=None, containers=None, mapping=None):
    """新目录、签发、路径或分类变化立即重查。热监听另行轮询外部改动，手动刷新全查。"""
    catalog, current = {}, {}
    mapping = locations.load(vault) if mapping is None else mapping
    versions = _registered_versions(vault, mapping)
    for top in ("资料档案", "资料库"):
        root = inside(vault, top)
        if containers is not None:
            containers[root] = path_stamp(root)
        if not root.is_dir():
            continue
        for item in _directories(root):
            direct = _regular(f"{item.path}/固定原文.md")
            if not direct and containers is not None:
                containers[item.path] = path_stamp(item.path)
            folders = (item,) if direct else _directories(item.path)
            for folder in folders:
                relative = f"{top}/{item.name}" if direct else f"{top}/{item.name}/{folder.name}"
                area = item.name if item.name in AREAS else categories.get(relative, "综合研究")
                # 同名、同编号甚至同一短摘要都不能证明是同一份原文。只折叠明确迁移的两个位置。
                identity = locations.resolve(relative, mapping) if relative in mapping else relative
                version = versions.get(identity)
                signed = signed_boards.get(relative)
                previous = cache.get(folder.path) if cache is not None else None
                metadata = (signed, area, version)
                if (previous and dirty is not None and folder.path not in dirty
                        and folder.inode() == previous[0][0][1] and previous[0][1:] == metadata):
                    key, entry = previous
                else:
                    try:
                        key = (_file_stamp(folder.stat(follow_symlinks=False)), *metadata)
                    except FileNotFoundError:
                        continue
                    entry = None
                    if direct or _regular(f"{folder.path}/固定原文.md"):
                        board = signed or f"{relative}/文章白板.canvas"
                        entry = (area, relative, locations.article_title(relative, version),
                                 board if _regular(inside(vault, board)) else None)
                current[folder.path] = key, entry
                if entry is None:
                    continue
                if identity not in catalog or identity == relative:
                    catalog[identity] = entry
    if cache is not None:
        cache.clear()
        cache.update(current)
    return tuple(catalog.values())


def empty_area_page(area, index, node, dump):
    text = f"# {area}\n\n这个分类暂时没有材料。\n\n[[{ARCHIVE}|返回资料档案]]"
    card = node("root", text, branch_color(index), 0, 0, 1080, 202)
    return dump({"nodes": [card], "edges": []})


COMPACT_AFTER = 120
ARTICLES_PER_CARD = 12
CATALOG_PAGE_SIZE = 360


def _catalog_rows(group, color, node, heights, sizes, *, offset=0, top=180):
    """大分类按行浏览。每一篇保留白板和固定原文入口，避免 Obsidian 创建上千个独立节点。"""
    y = top
    for start in range(0, len(group), ARTICLES_PER_CARD):
        rows = []
        pixels = 104
        chunk = group[start:start + ARTICLES_PER_CARD]
        for entry in chunk:
            _, folder, title, board = entry
            cached = heights.get(entry) if heights is not None else None
            if not isinstance(cached, tuple):
                label = plain(title)
                fixed = f"[[{folder}/固定原文.md|固定原文]]"
                links = f"[[{board}|文章白板]] · {fixed}" if board else fixed
                line = f"- {label}　{links}"
                units = text_width(title) + (26 if board else 14)
                cached = (line, 34 * ceil(units / 90))
            sizes[entry] = cached
            rows.append(cached[0])
            pixels += cached[1]
        number = offset + start
        # 分页边界可能往前移。页内编号不受其他页的条数影响，节点 id 按原页码与位置保留。
        where = "本页第" if offset else "第"
        end = f" 至 {start + len(chunk)}" if len(chunk) > 1 else ""
        title = f"## {where} {start + 1}{end} 篇"
        yield node(f"catalog-{number}", title + "\n\n" + "\n".join(rows), color, 0, y, 1080, pixels)
        y += pixels + 32


def catalog_path(area, page=1):
    suffix = f" · 第 {page} 页" if page > 1 else ""
    return f"资料档案/{area}/{area}{suffix}.canvas"


def catalog_area(relative):
    match = re.fullmatch(r"资料档案/([^/]+)/\1 · 第 ([1-9][0-9]{0,7}) 页\.canvas", relative)
    if match and match[1] in AREAS and int(match[2]) > 1:
        return match[1]
    return None


def retired_catalog_page(area, node, dump, *, has_index):
    link = f"[[{catalog_path(area)}|返回分类首页]] · " if has_index else ""
    text = f"# {area}\n\n资料已重新分页。{link}[[{ARCHIVE}|资料档案]]"
    return dump({"nodes": [node("root", text, ROOT_COLOR, 0, 0, 1080, 182)], "edges": []})


def _range_titles(group, bounds):
    """长系列标题常只差期次。先保留首尾，仍然重名时再显示中间有差异的部分。"""
    titles = {group[index][2] for a, b in zip(bounds, bounds[1:]) for index in (a, b - 1)}
    short = {}
    similar = {}
    for title in titles:
        label = title if len(title) <= 18 else title[:7] + "…" + title[-10:]
        short[title] = label
        if len(title) > 18:
            similar.setdefault(label, []).append(title)
    for series in similar.values():
        if len(series) < 2:
            continue
        # 另一小组可能在很早的位置就不同。用排序后最相近的邻居找出本组期次。
        series.sort()
        for i, title in enumerate(series):
            neighbors = series[max(0, i - 1):i] + series[i + 1:i + 2]
            common = max(len(os.path.commonprefix((title, other))) for other in neighbors)
            start = max(7, common - 3)
            short[title] = title[:7] + "…" + title[start:start + 9] + ("…" if len(title) > start + 9 else "")
    # 多个不同系列仍可能恰好截出同一段。宁可显示完整标题，也不让不同期次难以辨别。
    duplicates = {label for label, count in Counter(short.values()).items() if count > 1}
    return {title: title if label in duplicates else label for title, label in short.items()}


def full_catalog(area, group, node, dump, heights, sizes):
    color = branch_color(AREAS.index(area))
    cards = [node("root", f"# {area}\n\n[[{ARCHIVE}|返回资料档案]]", color, 0, 0, 1080, 134)]
    cards.extend(_catalog_rows(group, color, node, heights, sizes))
    return dump({"nodes": cards, "edges": []})


def include_protected_areas(archive, groups, node, dump):
    """不触碰手改分类页。总目录另列当前有效入口，避免缩页后材料无法打开。"""
    import json

    canvas = json.loads(archive)
    cards = canvas["nodes"]
    top = max(card["y"] + card["height"] for card in cards) + 48
    for area, (group, available) in groups.items():
        index = AREAS.index(area)
        color = branch_color(index)
        header = next(card for card in cards if card["id"] == f"area-{index}")
        title = f"[[{catalog_path(area)}|{area}]]" if available else area
        header["text"] = f"## {title}\n\n{len(group)} 篇 · 完整目录见下方"
        cards.append(node(f"fallback-{index}", f"## {area}\n\n原分类页已保留，以下为当前档案。", color,
                          0, top, 1080, 134))
        for card in _catalog_rows(group, color, node, None, {}, top=top+166):
            card["id"] = f"fallback-{index}-{card['id']}"
            cards.append(card)
        top = cards[-1]["y"] + cards[-1]["height"] + 48
    return dump(canvas)


def page_bounds(group, prior=()):
    """先按标题完整排序。旧分册起点只是分界提示，不参与定位、去重或授权。"""
    size = CATALOG_PAGE_SIZE
    total = len(group)
    packed = [*range(0, total, size), total]
    count = len(packed) - 1
    if (count < 2 or not isinstance(prior, list) or len(prior) != count - 1
            or not all(isinstance(item, str) for item in prior)):
        return packed
    positions = {entry[1]: index for index, entry in enumerate(group)}
    bounds = [0, *(positions.get(head, -1) for head in prior), total]
    lengths = [right - left for left, right in zip(bounds, bounds[1:])]
    if min(lengths) < 1:
        return packed
    if max(lengths) <= size:
        return bounds

    # 满页连续前插会让其余每一页都移动一条。一次重排时为插入最集中的页和另一端留空。
    focus = lengths.index(max(lengths))
    other = count - 1 if focus != count - 1 else 0
    room = count * size - total
    lengths = [size] * count
    lengths[focus] -= (room + 1) // 2
    lengths[other] -= room // 2
    return list(accumulate(lengths, initial=0))


def _catalog_pages(group, area, color, node, dump, heights, sizes, publication):
    bounds = publication.bounds(area, group) if publication else page_bounds(group)
    count = len(bounds) - 1
    paths = [catalog_path(area, i + 1) for i in range(count)]
    if len(paths) == 1:
        yield paths[0], full_catalog(area, group, node, dump, heights, sizes)
        return
    ranges = []
    titles = _range_titles(group, bounds)
    for i, path in enumerate(paths):
        start, end = bounds[i:i + 2]
        page_label = f"第 {i + 1} 页" if i else "第 1 页（本页）"
        label = f"[[{path}|{page_label}]]" if i else page_label
        first, last = titles[group[start][2]], titles[group[end - 1][2]]
        span = first if first == last else f"{first} 至 {last}"
        numbers = f"第 {start + 1} 至 {end} 篇" if end > start + 1 else f"第 {end} 篇"
        visible = f"{page_label}　{numbers}　{span}"
        ranges.append((f"- {label}　{numbers}　{plain(span)}", 36 * ceil((text_width(visible) + 4) / 90)))
    # 先写分册，再让首页提供入口。首篇签发与原文定位路径均不受分页影响。
    for i in reversed(range(count)):
        offset = i * CATALOG_PAGE_SIZE
        page = group[bounds[i]:bounds[i+1]]
        links = [f"[[{ARCHIVE}|资料档案]]"]
        if i:
            links.append(f"[[{paths[0]}|分类首页]]")
        if i > 1:
            links.append(f"[[{paths[i-1]}|上一页]]")
        if i + 1 < count:
            links.append(f"[[{paths[i+1]}|下一页]]")
        heading = f"# {area}　{i+1} / {count}\n\n{' · '.join(links)}"
        if i and publication and publication.reuse_child(paths[i], (heading, color, offset, tuple(page))):
            if heights is not None:
                sizes.update((entry, heights[entry]) for entry in page if entry in heights)
            yield paths[i], None
            continue
        cards = [node("root", heading, color, 0, 0, 1080, 134)]
        top = 180
        if not i:
            for j in range(0, count, 12):
                batch = ranges[j:j+12]
                text = f"## 按标题查找 · 共 {len(group)} 篇\n\n" + "\n".join(line for line, _ in batch)
                pixels = 104 + sum(height for _, height in batch)
                cards.append(node(f"pages-{j}", text, color, 0, top, 1080, pixels))
                top += pixels + 32
        cards.extend(_catalog_rows(page, color, node, heights, sizes,
                                   offset=offset, top=top))
        yield paths[i], dump({"nodes": cards, "edges": []})


def archive_pages(vault, categories, node, dump, height, *, signed_boards=None, entry_cache=None,
                  heights=None, dirty=None, containers=None, groups=None, publication=None, mapping=None):
    entries = archive_entries(vault, categories, signed_boards or {}, cache=entry_cache, dirty=dirty,
                              containers=containers, mapping=mapping)
    cards = [node("root", f"# 资料档案\n\n[[{HOME}|返回阅读首页]]", ROOT_COLOR, 0, 0, 1080, 134)]
    pages, sizes = {}, {}
    for index, area in enumerate(AREAS):
        group = sorted((entry for entry in entries if entry[0] == area), key=lambda item: item[2])
        if not group:
            continue
        if groups is not None:
            groups[area] = group
        relative = catalog_path(area)
        color = branch_color(index)
        position = len(cards) - 1
        cards.append(node(f"area-{index}", f"## [[{relative}|{area}]]\n\n{len(group)} 篇材料",
                          color, position % 2 * 554, 176 + position // 2 * 152, 526, 116))
        if len(group) > COMPACT_AFTER:
            pages.update(_catalog_pages(group, area, color, node, dump, heights, sizes, publication))
            continue
        group_cards = [node("root", f"# {area}\n\n[[{ARCHIVE}|返回资料档案]]", color, 0, 0, 1080, 134)]
        y = 180
        for start in range(0, len(group), 2):
            row = []
            for column, entry in enumerate(group[start:start + 2]):
                _, folder, title, board = entry
                links = f"[[{folder}/固定原文.md|固定原文]]"
                if board:
                    links = f"[[{board}|文章白板]] · {links}"
                text = f"## {plain(title)}\n\n{links}"
                pixels = heights.get(entry) if heights is not None else None
                if not isinstance(pixels, int):
                    pixels = max(128, ceil(height(text) * 0.86) + 26)
                sizes[entry] = pixels
                row.append(node(f"article-{start+column}", text, color, column * 554, y, 526, pixels))
            group_cards.extend(row)
            y += max(card["height"] for card in row) + 36
        pages[relative] = dump({"nodes": group_cards, "edges": []})
    checks = "资料档案/读取核验/读取核验.canvas"
    if (vault / checks).is_file():
        cards[0]["text"] += f"\n\n[[{checks}|读取核验]]"
        cards[0]["height"] += 32
    pages[ARCHIVE] = dump({"nodes": cards, "edges": []})
    if heights is not None:
        heights.clear()
        heights.update(sizes)
    return pages


def home_page(sections, node, dump, height, *, links):
    links = "　·　".join(links)
    cards = [node("root", f"# AFR 阅读首页\n\n{links}", ROOT_COLOR, 0, 0, 1080, 152)]
    y = 194
    for index, (title, lines) in enumerate(sections):
        if not lines:
            continue
        text = f"## {title}\n\n" + "\n".join(lines)
        card_height = max(146, ceil(height(text) * 0.85) + 48)
        cards.append(node(f"section-{index}", text, branch_color(index), 0, y, 1080, card_height))
        y += card_height + 46
    return dump({"nodes": cards, "edges": []})


def argument(event, overview, timeline, color, mapping, contexts, history, source_context,
             headline, date, node, height, vault, cache):
    """同一条纵线展示作者的理由以及紧邻的固定原文。"""
    source = locations.resolve(event["source_path"], mapping)
    filename, _, _ = source.partition("#")
    paragraphs = fixed_blocks(vault, filename, cache)
    number = event.get("evidence_number")
    identifier = event["id"]
    nodes, y = [], 0

    def add(part, blocks, shade=color):
        nonlocal y
        text = "\n\n".join(blocks)
        card_height = max(112, ceil(height(text) * 0.82) + 44)
        node_id = semantic.fingerprint([identifier, part])[:16]
        nodes.append(node(node_id, text, shade, 0, y, 740, card_height))
        y += card_height + 24

    def paragraph_link(n):
        return f"[[{filename}#^e{n}|原文第 {n} 段]]"

    material = plain(event["article_title"])
    origin = plain(event["origin"] or event["article_title"])
    metadata = f"{origin} · {date} · {plain(event['kind'])}"
    header = [f"## {plain(headline)}", f"*{metadata}*"]
    if event["article_title"] != event["origin"]:
        header.append(f"材料　{material}")
    if event.get("date"):
        header.append(f"材料提到的时间　{plain(event['date'])}")
    add("argument", header)

    support_blocks = []
    for path in event.get("support_paths", ()):
        target = locations.resolve(path, mapping)
        support_file, _, anchor = target.partition("#^e")
        if anchor.isdecimal():
            text = fixed_blocks(vault, support_file, cache).get(int(anchor), "")
            support_blocks.append((text, target, anchor))
    primary = paragraphs.get(number) or source_context or event["quote"]

    curated = event.get("reading_reason", {})
    if curated.get("steps"):
        for index, step in enumerate(curated["steps"]):
            cited = [paragraph_link(n) for n in step["anchors"] if n in paragraphs]
            add(f"reason-{index}", [f"### {plain(step['title'])}", plain(step["body"]),
                                    " · ".join(cited) or f"[[{source}|固定原文]]"])
        if curated.get("limit"):
            add("condition", ["### 判断适用到哪里", plain(curated["limit"])])

    elif event.get("context") or contexts:
        if event.get("context"):
            add("why", ["### 作者给出的理由", plain(event["context"]), f"[[{source}|依据原文]]"])
        for index, (_, branch, item) in enumerate(contexts):
            anchor = item.get("anchor")
            link = filename + "#^" + anchor if anchor else source
            details = [f"### {plain(branch)}", plain(item["reason"]), f"[[{link}|依据原文]]"]
            if item.get("scope"):
                details.append(plain(item["scope"]))
            add(f"branch-reason-{index}", details)
    else:
        if " ".join(event["claim"].split()) != " ".join(headline.split()):
            add("signed-claim", ["### 材料中的论述", plain(event["claim"]), f"[[{source}|定位原文]]"])
        candidates = [(primary, source), *((text, target) for text, target, _ in support_blocks)]
        if reason := _explicit_reason(headline, event["claim"], candidates):
            text, target = reason
            add("reason-excerpt", ["### 作者的解释摘录", f"> {plain(text)}", f"[[{target}|定位这一段]]"])

    if not curated.get("steps"):
        if event.get("estimate"):
            add("estimate", ["### 测算与假设", plain(event["estimate"]), f"[[{source}|依据原文]]"])
        if event.get("to_verify"):
            add("scope", ["### 判断边界", plain(event["to_verify"])])

    evidence = ["### 固定原文依据", f"> {plain(_excerpt(primary, event['quote']))}",
                f"[[{source}|原文第 {number} 段]]" if number else f"[[{source}|固定原文]]"]
    if not curated.get("steps"):
        raw_parts = 0
        duplicate_text = {primary}
        for support, evidence_path, anchor in support_blocks:
            if len(support) < 18 or support in duplicate_text or support.startswith(("发言人", "说话人", "（保留元素位置）")):
                continue
            duplicate_text.add(support)
            if raw_parts < 3:
                evidence.extend([f"> {plain(_excerpt(support))}", f"[[{evidence_path}|原文第 {anchor} 段]]"])
                raw_parts += 1
        if raw_parts == 0 and len(primary) < 25 and not event.get("context") and not contexts:
            evidence.append("这段材料给出的解释有限。可打开固定原文继续核对。")
    remaining = [f"[[{locations.resolve(path, mapping)}|原文 {path.rsplit('#^', 1)[-1]}]]"
                 for path in event.get("support_paths", ())]
    if remaining:
        evidence.append(" · ".join(remaining))
    add("sources", evidence, ROOT_COLOR)

    for index, link in enumerate(event.get("evidence_links", ())):
        target = locations.resolve(link["source_path"], mapping)
        add(f"extra-source-{index}", [f"### {plain(link['relation'])} · {plain(link['origin'] or link['article_title'])}",
                                     f"> {plain(link['quote'])}", f"[[{target}|原文第 {link['evidence_number']} 段]]"],
            ROOT_COLOR)

    nav = [f"[[{timeline}|回到问题白板]]"]
    if overview != timeline:
        nav.append(f"[[{overview}|回到主题论证]]")
    nav.extend(f"[[{path}|回到{plain(title)}]]" for path, title, _ in contexts if path not in (overview, timeline))
    links = [f"[[{filename}|完整固定原文]]"]
    article = str(PurePosixPath(filename).with_name("文章白板.canvas"))
    if vault is not None and (vault / article).is_file():
        links.append(f"[[{article}|文章白板]]")
    add("navigation", [" · ".join(links), " · ".join([*nav, *filter(None, history)])], ROOT_COLOR)
    return {"nodes": nodes, "edges": []}
