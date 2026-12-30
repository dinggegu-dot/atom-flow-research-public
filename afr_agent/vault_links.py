"""Obsidian 内链的统一定位规则，供投影归并与发布检查共用。"""
from collections import defaultdict
from functools import lru_cache
import json
from pathlib import PurePosixPath
import posixpath
import re
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit

from .intake import inside, source_bytes


WIKI = re.compile(r"(?<!\\)\[\[([^\[\]\n]+)\]\]")
OPEN_URI = re.compile(r"obsidian://open\?[^\s<)>\]]+")
# 限于能被知识归并移除的文档，兼容带空格的尖括号写法和引用式链接定义。
MARKDOWN = re.compile(
    r"(?m)(?:\]\([ \t]*|^[ \t]{0,3}\[[^\]\n]+\]:[ \t]+)"
    r"(?:<([^<>\n]+)>|((?:[^()\s\\<>]|\\[() ]|\([^()\s]*\))+))(?=[ \t\r\n)]|$)"
)
BLOCK = re.compile(r"(?m)(?:^|[ \t])\^([\w-]+)[ \t]*$")
HEADING = re.compile(r"(?m)^ {0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")


def normalized(value):
    return unicodedata.normalize("NFC", value).casefold()


def target(value):
    return value.split("|", 1)[0].removesuffix("\\").strip()


def refs(text):
    for match in WIKI.finditer(text):
        yield target(match[1])
    for match in OPEN_URI.finditer(text):
        yield match[0]
    for match in MARKDOWN.finditer(text):
        raw = re.sub(r"\\([() ])", r"\1", match[1] or match[2])
        path = unquote(raw.partition("#")[0])
        if (not path.startswith("//") and not re.match(r"^[\w+.-]+:", path)
                and path.casefold().endswith((".md", ".canvas", ".base"))):
            yield raw


def split_ref(value):
    path, _, fragment = value.partition("#")
    return path, fragment


class Vault:
    def __init__(self, root, aliases=(), *, cache=True):
        # 只读发布检查会反复核验同一文档的锚点。归并仅顺序扫描引用，不常驻缓存整库内容。
        if cache:
            self.content = lru_cache(maxsize=None)(self.content)
            self.canvas = lru_cache(maxsize=None)(self.canvas)
            self.fragments = lru_cache(maxsize=None)(self.fragments)
        self.root = root
        self.aliases = (root, *aliases)
        self.files = {}
        self.interrupted_writes = []
        self.names = defaultdict(list)
        for path in root.rglob("*"):
            relative = path.relative_to(root).as_posix()
            # 隐藏的临时文件不参与链接解析。中断时它可能是刚交换下来的手改稿。
            if re.fullmatch(r"\.afr-write-[0-9a-f]{24}", path.name):
                self.interrupted_writes.append(relative)
                continue
            if path.is_symlink() or any(part.startswith(".") for part in PurePosixPath(relative).parts):
                continue
            if path.is_file():
                self.files[normalized(relative)] = relative
                names = {path.name, path.stem} if path.suffix == ".md" else {path.name}
                for name in names:
                    self.names[normalized(name)].append(relative)
        self.documents = sorted(path for path in self.files.values()
                                if PurePosixPath(path).suffix in {".md", ".canvas", ".base"})

    def content(self, relative):
        return source_bytes(inside(self.root, relative)).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")

    def canvas(self, relative):
        data = json.loads(self.content(relative))
        if not isinstance(data.get("nodes"), list) or not isinstance(data.get("edges"), list):
            raise ValueError(f"{relative} 缺少 Canvas 节点或连线")
        return data

    def fragments(self, relative):
        path = PurePosixPath(relative)
        if path.suffix == ".md":
            text = self.content(relative)
            return (frozenset(BLOCK.findall(text)), frozenset(
                normalized(unquote(heading.strip())) for heading in HEADING.findall(text)))
        if path.suffix == ".canvas":
            return frozenset(node["id"] for node in self.canvas(relative)["nodes"]), frozenset()
        return frozenset(), frozenset()

    def locate(self, source, raw):
        encoded = not raw.startswith("obsidian://")
        uri_fragment = ""
        if not encoded:
            uri = urlsplit(raw)
            query = parse_qs(uri.query)
            raw = query.get("path", query.get("file", [""]))[0]
            uri_fragment = unquote(uri.fragment)
            if not raw:
                return None, "", "Obsidian URL 无目标"
        path, fragment = split_ref(raw)
        if encoded:
            path, fragment = unquote(path), unquote(fragment)
        fragment = fragment or uri_fragment
        path = path.replace("\\ ", " ")
        if path.startswith("/"):
            for alias in self.aliases:
                if path.startswith(str(alias) + "/"):
                    path = path[len(str(alias)) + 1:]
                    break
            else:
                path = path.lstrip("/")
        parent = posixpath.dirname(source)
        if not path:
            candidates = [source]
        elif path.startswith(("./", "../")):
            candidates = [posixpath.normpath(posixpath.join(parent, path))]
        elif "/" in path:
            candidates = [posixpath.normpath(path), posixpath.normpath(posixpath.join(parent, path))]
        else:
            candidates = [posixpath.join(parent, path), path]

        for candidate in candidates:
            for spelling in (candidate, candidate + ".md"):
                if real := self.files.get(normalized(spelling)):
                    return real, fragment, None
        if path and not path.startswith(("./", "../")):
            matches = self.names[normalized(posixpath.basename(path))]
            if "/" in path:
                endings = (normalized("/" + path), normalized("/" + path + ".md"))
                matches = [item for item in matches if normalized("/" + item).endswith(endings)]
            if len(matches) == 1:
                return matches[0], fragment, None
            if len(matches) > 1:
                return None, fragment, "简称指向多份文件"
        return None, fragment, "缺文件"

    def check(self, source, raw):
        relative, fragment, error = self.locate(source, raw)
        if error or not fragment:
            return error
        suffix = PurePosixPath(relative).suffix
        if suffix == ".pdf" and re.fullmatch(r"page=[1-9]\d*(?:&.*)?", fragment):
            return None
        if suffix in {".md", ".canvas"}:
            blocks, headings = self.fragments(relative)
            if fragment.startswith("^"):
                if fragment[1:] in blocks:
                    return None
            elif normalized(fragment) in headings or fragment in blocks:
                return None
            return "缺锚点"
        return None

    def document_refs(self, relative):
        if relative.endswith(".canvas"):
            for node in self.canvas(relative)["nodes"]:
                yield from refs(node.get("text", ""))
                if node.get("type") == "file":
                    yield node["file"] + node.get("subpath", "")
        else:
            yield from refs(self.content(relative))
