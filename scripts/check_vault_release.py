#!/usr/bin/env python3
"""只读检查 AFR 上线副本及 Obsidian 内部链接。"""

import argparse
from collections import Counter
from functools import lru_cache
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys

# 口径沿用发布器的账本命名和 Markdown 转义，其余检查直接读取产物。
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from afr_agent import anchor_views, article_argument_boards as article, knowledge, ledger_io, locations
from afr_agent.vault_links import WIKI, Vault, normalized, refs, split_ref

CARD = re.compile(r"(?m)^#{1,6} \[\[([^\[\]|\n]*(?:/篇内论述|\./篇内论述)[^\[\]|\n]*\.canvas)\|([^\]\n]+)\]\]")
ARTICLE_DIRS = ("资料档案", "资料库", "新收研报")
OLD_ROOTS = ("研究话题", "待确认研究问题", "研究话题总览.canvas",
             "话题阅读入口.md", "文章与研究话题对照.md", "研究问题索引.md",
             "资料核验/待判断论述.md")


def scan(vault):
    broken = {}
    count = 0
    for relative in vault.documents:
        try:
            for raw in vault.document_refs(relative):
                count += 1
                if error := vault.check(relative, raw):
                    broken[(relative, raw)] = error
        except (OSError, ValueError, KeyError) as exc:
            broken[(relative, "")] = f"文件无法解析：{exc}"
    return count, broken


def _anchor_knowledge_checks(vault, args, ledger, errors, counts):
    topics = ledger["topics"]
    mapping = locations.load(vault.root)
    names = anchor_views.topic_path_map(topics, knowledge_mod=knowledge)
    counts["view_mode"] = anchor_views.VIEW_MODE
    counts["topics"] = len(topics)
    counts["events"] = sum(len(topic["events"]) for topic in topics.values())
    if args.expected_topics is not None and counts["topics"] != args.expected_topics:
        errors.append(f"知识账本应有 {args.expected_topics} 个主题，实际 {counts['topics']}")
    if args.expected_events is not None and counts["events"] != args.expected_events:
        errors.append(f"知识账本应有 {args.expected_events} 条事件，实际 {counts['events']}")

    for required in (anchor_views.BRIEF_PATH, anchor_views.BASE_PATH, knowledge.INDEX, knowledge.OVERVIEW):
        if not (vault.root / required).is_file():
            errors.append(f"缺少 anchor-tree-v1 核心入口：{required}")

    # 禁止遗留旧版碎论述白板
    stale_args = sorted(
        path for path in vault.documents
        if path.startswith(f"{knowledge.ROOT}/") and PurePosixPath(path).parent.name == "论述" and path.endswith(".canvas")
    )
    for path in stale_args:
        errors.append(f"anchor-tree-v1 不应遗留知识碎论述白板：{path}")

    # 禁止库内残留恢复点或备份目录（污染 Obsidian 搜索与双链）
    for child in sorted(vault.root.iterdir()):
        if child.is_dir() and not child.name.startswith(".") and ("恢复点" in child.name or child.name.endswith(".bak")):
            errors.append(f"Obsidian 库根目录残留备份目录：{child.name}")

    index_text = vault.content(knowledge.INDEX) if (vault.root / knowledge.INDEX).is_file() else ""
    indexed = set(refs(index_text))
    categories = {
        knowledge._category(record)
        for record in topics.values()
        if not anchor_views.is_observation(record)
    }
    counts["categories"] = len(categories)
    for category in sorted(categories):
        cat_md = anchor_views.category_summary_path(category, knowledge_mod=knowledge)
        cat_canvas = anchor_views.category_canvas_path(category, knowledge_mod=knowledge)
        if not (vault.root / cat_md).is_file() or cat_md not in indexed:
            errors.append(f"缺少分类结论总表或未入索引：{cat_md}")
        if not (vault.root / cat_canvas).is_file():
            errors.append(f"缺少分类总览白板：{cat_canvas}")
            continue
        cat_refs = set(vault.document_refs(cat_canvas))
        for tid, record in topics.items():
            if anchor_views.is_observation(record) or knowledge._category(record) != category:
                continue
            note_path, board_path = anchor_views.topic_paths(tid, names)
            if not any(target == board_path for target in cat_refs):
                errors.append(f"分类总览白板缺母题白板入口：{cat_canvas} -> {board_path}")
            if note_path not in indexed:
                errors.append(f"知识总结索引缺母题笔记入口：{tid} · {note_path}")

    arg_dir_cache = {}
    linked_article_boards = set()
    proof_boards = set()
    for tid, topic in topics.items():
        proof_note = (anchor_views.OBSERVATION_NOTE if anchor_views.is_observation(topic)
                      else anchor_views.topic_paths(tid, names)[0])
        note_refs = None
        for event in topic["events"]:
            for proof in event.get("evidence_links", ()):
                if note_refs is None:
                    note_refs = (set(vault.document_refs(proof_note))
                                 if (vault.root / proof_note).is_file() else set())
                source = locations.resolve(proof["source_path"], mapping)
                if source not in note_refs or not split_ref(source)[1].startswith("^e") or vault.check(proof_note, source):
                    errors.append(f"母题笔记缺少佐证或转载的原文锚点：{tid} · {source}")
                else:
                    counts["linked_evidence_sources"] += 1
                path = locations.resolve(proof.get("card_path") or source, mapping).partition("#")[0]
                board = f"{PurePosixPath(path).parent}/文章白板.canvas"
                if (vault.root / board).is_file():
                    linked_article_boards.add(board)
                    proof_boards.add(board)
        if anchor_views.is_observation(topic):
            obs_path = anchor_views.OBSERVATION_NOTE
            if not (vault.root / obs_path).is_file():
                errors.append(f"缺少单篇观察池笔记：{obs_path}")
                continue
            obs_blocks, _ = vault.fragments(obs_path)
            for event in topic["events"]:
                if event["id"] not in obs_blocks:
                    errors.append(f"观察池缺事件锚点：{tid} / {event['id']}")
            continue

        note_path, board_path = anchor_views.topic_paths(tid, names)
        if not (vault.root / note_path).is_file():
            errors.append(f"缺少母题笔记：{note_path}")
            continue
        note_blocks, _ = vault.fragments(note_path)
        try:
            chronology = vault.canvas(board_path)
        except (OSError, ValueError, KeyError) as exc:
            errors.append(f"母题脉络白板不可读：{tid} · {board_path} · {exc}")
            continue
        nodes_by_id = {node["id"]: node for node in chronology["nodes"]}

        for event in topic["events"]:
            ev_id = event["id"]
            label = f"{tid} / {ev_id} ({board_path})"
            if ev_id not in note_blocks:
                errors.append(f"母题笔记缺事件块锚点：{note_path}#^{ev_id}")
            node = nodes_by_id.get(ev_id)
            if not node:
                errors.append(f"母题脉络白板缺事件卡：{label}")
                continue
            card_text = node.get("text", "")
            card_blocks = [b.strip() for b in card_text.split("\n\n") if b.strip()]
            if not card_blocks or not card_blocks[0].startswith("## "):
                errors.append(f"事件卡缺 H2 主张标题：{label}")
            elif len(card_blocks) < 3:
                errors.append(f"事件卡结构不完整（少于 标题+正文/元数据+直连底栏）：{label}")
            else:
                h2_match = re.match(r"^## \[\[[^|\]]+\|([^\]]+)\]\]$", card_blocks[0])
                h2_title = h2_match.group(1) if h2_match else card_blocks[0].removeprefix("## ").strip()
                h2_clean = re.sub(r"^(?:🔄 (?:更正|撤回)：|⚡ 分歧：|🌱 )", "", h2_title).strip()
                body_norm = knowledge._normalized(card_blocks[1])
                if not card_blocks[1].startswith("*") and body_norm and body_norm == knowledge._normalized(h2_clean):
                    errors.append(f"事件卡正文与标题同句复读：{label}")

            card_refs = set(refs(card_text))
            art_links = anchor_views._resolve_article_links(
                vault.root, event, mapping, arg_dir_cache, knowledge_mod=knowledge
            )
            source = art_links["source"]
            _, source_fragment = split_ref(source)
            if source not in card_refs or not source_fragment.startswith("^") or vault.check(board_path, source):
                errors.append(f"事件卡未直连固定原文锚点：{label} · {source}")
            else:
                counts["knowledge_events_with_source"] += 1

            expected_primary = art_links["primary_link"]
            if expected_primary and expected_primary not in card_refs:
                errors.append(f"事件卡未直连原文章论述或完整阅读：{label} · {expected_primary}")
            else:
                counts["knowledge_events_with_article_link"] += 1

            if art_links["article_board"]:
                linked_article_boards.add(art_links["article_board"])
                if art_links["article_board"] not in card_refs:
                    errors.append(f"事件卡未直连文章白板：{label} · {art_links['article_board']}")

            note_anchor = f"{note_path}#^{ev_id}"
            if note_anchor not in card_refs:
                errors.append(f"事件卡未回链母题笔记锚点：{label} · {note_anchor}")
            for relation in ("佐证", "转载"):
                items = [p for p in event.get("evidence_links", ()) if p.get("relation") == relation]
                if items:
                    target = locations.resolve(items[0]["source_path"], mapping) if len(items) == 1 else note_anchor
                    if f"[[{target}|+{len(items)} 份{relation}]]" not in card_text:
                        errors.append(f"事件卡{relation}数量或入口不符：{label}")

    # 反向卡允许手改。存在性不能依赖发布器是否曾经记住这张白板。
    for ab_rel in sorted(linked_article_boards):
        try:
            ab_data = vault.canvas(ab_rel)
        except (OSError, ValueError, KeyError):
            continue
        has_backlink = any(n.get("id") == anchor_views.BACKLINKS_NODE_ID for n in ab_data.get("nodes", []))
        if has_backlink:
            counts["article_boards_with_backlinks"] += 1
            if ab_rel in proof_boards:
                counts["evidence_boards_with_backlinks"] += 1
        else:
            errors.append(f"文章白板反向母题卡缺失：{ab_rel}")


def knowledge_checks(vault, args, errors, counts):
    ledger = ledger_io.read(vault.root / knowledge.STATE / "ledger.json")
    if "pending_consolidation" in ledger:
        errors.append("知识归并尚未完成，请先核对受保护文件并用原方案续跑")
    if anchor_views.is_anchor_mode(ledger):
        _anchor_knowledge_checks(vault, args, ledger, errors, counts)
        return
    topics = ledger["topics"]
    mapping = locations.load(vault.root)
    names = knowledge._topic_path_map(topics)
    index_path = f"{knowledge.ROOT}/知识总结索引.md"
    index = vault.content(index_path)
    indexed = set(refs(index))
    expected_paths = set()
    counts["topics"] = len(topics)
    counts["events"] = sum(len(topic["events"]) for topic in topics.values())
    if args.expected_topics is not None and counts["topics"] != args.expected_topics:
        errors.append(f"知识账本应有 {args.expected_topics} 个主题，实际 {counts['topics']}")
    if args.expected_events is not None and counts["events"] != args.expected_events:
        errors.append(f"知识账本应有 {args.expected_events} 条事件，实际 {counts['events']}")

    category_paths = {key: knowledge._category_path(key)
                      for key in {knowledge._category(topic) for topic in topics.values()}}
    counts["categories"] = len(category_paths)
    for category, relative in category_paths.items():
        if not (vault.root / relative).is_file() or relative not in indexed:
            errors.append(f"知识总结缺少分类总览：{relative}")
            continue
        for topic in (identifier for identifier, record in topics.items() if knowledge._category(record) == category):
            _, board = knowledge._topic_paths(topic, names)
            if not any(target == board for target in vault.document_refs(relative)):
                errors.append(f"分类总览缺主白板入口：{board}")
    for identifier, topic in topics.items():
        _, canvas = knowledge._topic_paths(identifier, names)
        arguments = knowledge._argument_paths(canvas, topic["events"])
        expected_paths.update(arguments.values())
        if canvas not in indexed:
            errors.append(f"主题索引缺少主白板：{identifier} · {canvas}")
        try:
            chronology = vault.canvas(canvas)
        except (OSError, ValueError, KeyError) as exc:
            errors.append(f"主题主白板不可读：{identifier} · {exc}")
            continue
        timeline_nodes = {node["id"]: node for node in chronology["nodes"]}
        for event in topic["events"]:
            event_id = event["id"]
            detail = arguments[event_id]
            title = knowledge.plain(knowledge._headline(event))
            source = locations.resolve(event["source_path"], mapping)
            source_path, source_fragment = split_ref(source)
            label = f"{identifier} / {event_id} ({detail})"
            card = timeline_nodes.get(event_id, {}).get("text", "")
            if f"[[{detail}|{title}]]" not in card:
                errors.append(f"时间线该事件没有具体标题和对应入口：{label}")
            try:
                texts = [node.get("text", "") for node in vault.canvas(detail)["nodes"]]
                body = "\n\n".join(texts)
            except (OSError, ValueError, KeyError) as exc:
                errors.append(f"论述白板不可读：{label} · {exc}")
                continue
            if not title.strip() or not event["claim"].strip() or not event["quote"].strip():
                errors.append(f"账本事件缺标题、判断或引段：{label}")
            if not any(text.startswith(f"## {title}\n") for text in texts) or canvas not in set(refs(body)):
                errors.append(f"论述白板缺具体标题或问题主白板回链：{label}")
            if source not in set(refs(body)) or not source_fragment.startswith("^") or vault.check(detail, source):
                errors.append(f"论述白板未指向固定原文锚点：{label} · {source_path}#{source_fragment}")
            else:
                counts["knowledge_events_with_source"] += 1

    actual = {path for path in vault.documents if path.startswith(f"{knowledge.ROOT}/")
              and PurePosixPath(path).parent.name == "论述" and path.endswith(".canvas")}
    for path in sorted(actual - expected_paths):
        errors.append(f"知识论述白板无账本事件：{path}")


def baseline_nodes(baseline, board):
    if not baseline or board not in baseline.files.values():
        return {}
    return {node["id"]: article.TITLE.search(node.get("text", "")) for node in baseline.canvas(board)["nodes"]}


def article_checks(vault, baseline, errors, counts):
    for board in vault.documents:
        path = PurePosixPath(board)
        if not (path.parts[0] in ARTICLE_DIRS and path.name.startswith("文章白板") and path.suffix == ".canvas"):
            continue
        counts["article_boards"] += 1
        old_nodes = baseline_nodes(baseline, board)
        data = vault.canvas(board)
        nodes = {node["id"]: node for node in data["nodes"]}
        for node_id in sorted(set(old_nodes) - set(nodes)):
            if old_nodes[node_id]:
                errors.append(f"文章白板原有论点卡消失：{board} · {node_id}")
        for node_id, node in nodes.items():
            text = node.get("text", "")
            old = old_nodes.get(node_id)
            card = CARD.search(text)
            if not (old or card or article.TITLE.search(text)):
                continue
            counts["article_argument_cards"] += 1
            label = f"{board} · {node_id}"
            if not card:
                errors.append(f"篇内论点标题仍未打开论述白板：{label}")
                continue
            pointer, title = card.groups()
            detail, _, error = vault.locate(board, pointer)
            if error or PurePosixPath(detail).parent.parent != path.parent:
                errors.append(f"篇内论述未落在同篇文章：{label} · {pointer}")
                continue
            try:
                details = [node.get("text", "") for node in vault.canvas(detail)["nodes"]]
            except (OSError, ValueError, KeyError):
                errors.append(f"篇内论述白板不可读：{label} · {detail}")
                continue
            if not details or not details[0].startswith(f"## {title}\n") or len(details) < 2:
                errors.append(f"篇内论述缺标题或正文：{label} · {detail}")
                continue
            joined = "\n\n".join(details)
            back = [raw for raw in refs(joined) if vault.locate(detail, raw)[:2] == (board, "")]
            exact = [(p, anchor) for raw in refs(details[0]) for p, anchor, err in [vault.locate(detail, raw)]
                     if not err and PurePosixPath(p).parent == path.parent
                     and PurePosixPath(p).name.startswith("完整阅读") and anchor.startswith("^topic-")]
            if len(set(exact)) != 1 or not back:
                errors.append(f"篇内论述缺唯一的阅读锚点或返回主板入口：{label} · {detail}")
                continue
            reading, anchor = exact[0]
            if old and (reading, anchor, title) != (old[2], "^" + old[3], old[4]):
                errors.append(f"篇内论述跳回的原阅读段与迁移前不一致：{label}")
                continue
            if not detail.endswith(f" · {anchor.removeprefix('^topic-')}.canvas"):
                errors.append(f"篇内论述文件对应的锚点与实际阅读段不同：{label}")
            prose = article_sections(vault, reading).get(anchor[1:], "")
            # 归档后链接可能用同篇相对地址或库内完整地址。比较解析后的目标、锚点和别名。
            expected = normalized_body(vault, reading, prose)
            actual = normalized_body(vault, detail, "\n\n".join(details[1:]).removeprefix("### 具体论述\n\n"))
            if not expected or expected != actual or vault.check(detail, f"../{PurePosixPath(reading).name}#{anchor}"):
                errors.append(f"篇内论述正文或锚点与完整阅读不一致：{label}")
            else:
                counts["article_arguments_with_reading"] += 1


def normalized_body(vault, source, text):
    def canonical(match):
        raw, separator, label = match[1].partition("|")
        file, fragment, error = vault.locate(source, raw)
        if error:
            return match[0]
        return "[[" + file + (f"#{fragment}" if fragment else "") + separator + label + "]]"

    return WIKI.sub(canonical, text).split()


@lru_cache(maxsize=None)
def article_sections(vault, reading):
    return article._sections(vault.content(reading))


def old_entry_checks(vault, errors):
    for old in OLD_ROOTS:
        if (vault.root / old).exists():
            errors.append(f"仍有旧入口：{old}")
    for path in vault.documents:
        if path.startswith("资料库/") and path.endswith("/AFR 自动归类.md"):
            if "依据完整话题关联已有研究问题。" in vault.content(path):
                errors.append(f"仍有旧自动归类入口：{path}")
    workspace = vault.root / ".obsidian/workspace.json"
    if workspace.is_file():
        found_refs = set(workspace_refs(json.loads(workspace.read_bytes())))
        for found in sorted(found_refs):
            if any(found == old or found.startswith(old + "/") for old in OLD_ROOTS):
                errors.append(f"Obsidian 工作区仍引用旧入口：{found}")
            elif re.match(r"^(?:知识总结/)?k-[a-z\d-]+(?:[./]|$)", found):
                errors.append(f"Obsidian 工作区仍引用旧知识主题文件名或标签：{found}")


def workspace_refs(value):
    if isinstance(value, dict):
        for child in value.values():
            if isinstance(child, str):
                yield child
            else:
                yield from workspace_refs(child)
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, str):
                yield child
            else:
                yield from workspace_refs(child)


def digest(vault, relative):
    return hashlib.sha256(vault.content(relative).encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--vault-alias", type=Path, action="append", default=[],
                        help="副本链接仍使用正式库绝对路径时，指定正式库根路径")
    parser.add_argument("--expected-topics", type=int)
    parser.add_argument("--expected-events", type=int)
    args = parser.parse_args()
    vault = Vault(args.vault.resolve(strict=True), args.vault_alias)
    baseline = Vault(args.baseline.resolve(strict=True), [vault.root, *args.vault_alias]) if args.baseline else None
    if baseline is not None:
        vault.aliases += (baseline.root,)
    errors = []
    counts = Counter()
    for pending in sorted(vault.interrupted_writes):
        errors.append(f"发现未完成写入，可能含手改内容，请停写并逐一核对临时文件：{pending}")
    old_entry_checks(vault, errors)
    for title, check in (("知识总结", lambda: knowledge_checks(vault, args, errors, counts)),
                         ("文章白板", lambda: article_checks(vault, baseline, errors, counts))):
        try:
            check()
        except (OSError, ValueError, KeyError) as exc:
            errors.append(f"{title}检查无法继续：{exc}")
    checked, broken = scan(vault)
    counts["links_checked"] = checked
    before_count, before = scan(baseline) if baseline else (0, {})
    result = {"counts": dict(counts), "checks_failed": errors}
    rows = lambda issues: [dict(file=path, target=raw, issue=issues[path, raw]) for path, raw in sorted(issues)]
    result["existing_link_issues"] = rows({key: error for key, error in broken.items() if before.get(key) == error})
    result["new_link_issues"] = rows({key: error for key, error in broken.items() if before.get(key) != error})
    if baseline:
        counts = result["counts"]
        counts["baseline_links_checked"] = before_count
        counts["baseline_link_issues"] = len(before)
        result["resolved_link_issues"] = rows({key: error for key, error in before.items()
                                               if key not in broken and normalized(key[0]) in vault.files})
        common = vault.files.keys() & baseline.files.keys()
        documents = {normalized(path) for path in vault.documents}
        result["added_documents"] = sorted(vault.files[key] for key in documents - baseline.files.keys())
        result["rewritten_documents"] = sorted(vault.files[key] for key in documents & common
                                               if digest(vault, vault.files[key]) != digest(baseline, baseline.files[key]))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if errors or result["new_link_issues"] else 0


if __name__ == "__main__":
    sys.exit(main())
