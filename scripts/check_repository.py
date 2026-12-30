"""公开仓门禁。检查工作树、暂存对象及可选 Git 历史，不回显正文或凭据。"""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.parse import unquote

# 已公开的插图逐一锁定字节，不能用换后缀或覆盖旧图绕过门禁。
ASSETS = {
    "afr-architecture.png": "0e91e79946c14f8ff7e57ea0214452fc4136605a94e9aff0b70c845a138c2c83",
    "afr-obsidian-compute-timeline.png": "c9e3c028f1a10d31535cbd4828991a21420a75eab0335f98b6a2d3e0df5841de",
    "afr-obsidian-hbm.png": "1e77f4e080c580943be92c4e109fa1eacc2cf1e64204a913973a4f80e6365c46",
    "afr-obsidian-vault-architecture.png": "6e85b9b87050acf7f2420321f4d21f969641099500a718b207f28a2c43f6cd5d",
    "afr-obsidian-workbench.png": "dba0fe7ad35c0163f5d5a424929394d5b0e509e95cd281f55d9c12f68eb26f8d",
    "afr-two-agents.png": "8b4b6b67cc97f130479ec8abeec687d17c743115dfb8f35269307d67512454f6",
    "afr-workflow.png": "c3be11bb6a1e5698c9fbb9a270cce350c1984cfe773319077074785f724d294e",
}
FORBIDDEN_FILE = re.compile(
    r"(?:^|/)(?:\.afr|\.obsidian|columns_content|markdown_exports|\.bak)(?:/|$)"
    r"|(?:^|/)(?:\.env(?:\..*)?|\.git-credentials|\.netrc|id_(?:rsa|dsa|ed25519|ecdsa)|workbench_bundle\.json|user_notes\.json|"
    r"(?:approvals?|mcp-search-policy|model-policy|model-secrets|credentials)(?:[-.].*)?\.json)$"
    r"|\.(?:sqlite3?|db|bak)(?:[-./]|$)|\.(?:pem|p12|key|pdf|docx|pptx|zip|pyc)$", re.I)
RULES = {
    "个人路径": re.compile(r"/(?:Users|home)/|/private/var/folders[/]|[a-z]:[/\\]Users[/\\]", re.I),
    "私人资料": re.compile(r"Obsidian\s*研究知[识識][库庫]|/Desktop/研[报報]|"
                           r"(?:固定原文|证据索引|审定阅读)\.(?:md|json).{0,8}[\"']?\s*:\s*[\[{].{100}"),
    "密钥": re.compile(r"gh[pousr]_[a-zA-Z0-9]{20,}|github_pat_[\w-]{22,}|sk-(?:proj-|svcacct-)?[\w-]{16,}"
                     r"|AKIA[A-Z0-9]{16}|AIza[0-9A-Za-z_-]{30,}|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
                     r"|eyJ[\w-]{12,}\.[\w-]{8,}\.[\w-]{8,}"),
    "凭据": re.compile(r"""\bbearer +[a-z0-9._~+/-]{13,}|\b(?:set-)?cookie["']?\s*[:=]\s*["']?(?:[\w.-]+=|[\w.+/~-]{10,})"""
                     r"""|\bauthorization["']?\s*[:=]\s*["']?(?:basic|token)\s+[\w./+~-]{8,}"""
                     r"""|(?:^|[\s"'])(?:(?:access|refresh|auth|api|client|github|openai|db|aws)[_-])?"""
                     r"""(?:token|password|api[_-]?key|secret|authorization)["']?\s*[:=]\s*"""
                     r"""["']?[\w./+~-]{10,}|https?://[^\s/:]+:[^/\s]+@""", re.I),
}
EXAMPLES = {
    "docs/examples/approvals-antigravity.example.json": "40e574fb5784889f8ccc75aa11704df9d6e5652f5ecffcfb950ffc646811142e",
    "docs/examples/approvals-multi-provider.example.json": "29a48d72f68eb84ce2a0988ad819aaed10b06e136617488de8d2946d439c2584",
    "docs/examples/mcp-search-policy.example.json": "d8a5d11ff6b4421a46943554f5e9e457c3b022492c6aa11cf3abedb58dfb0821",
}
UNICODE_ESCAPE = re.compile(r"\\+(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2}))")


def git(*args, data=None):
    return subprocess.run(["git", *args], input=data, stdout=subprocess.PIPE, check=True).stdout


def normalize(value):
    return unicodedata.normalize("NFKC", value).casefold()


def signatures(bundle, deny_list, ledger=None):
    """外部私有词表与 v2 基线仅驻内存，不将词、标题、路径或哈希写回仓库。"""
    terms = set()
    if deny_list:
        terms.update(line.strip() for line in Path(deny_list).read_text().splitlines() if line.strip())
    def collect(value):
        if isinstance(value, dict):
            if value.get("article_title"):
                terms.add(value["article_title"])
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)
        elif isinstance(value, str) and len(value) >= 24 and re.search(r"[\u4e00-\u9fff]", value):
            # 段落中间摘抄也要命中，跳过通用的路径、链接前缀。
            if not value.startswith(("obsidian:", "资料档案/", "知识总结/")):
                terms.update(value[i:i+24] for i in range(0, len(value)-23, 12))
                terms.add(value[-24:])

    if bundle:
        data = json.loads(Path(bundle).read_bytes())
        terms.add(data["meta"]["vault_name"])
        if not isinstance(data["evidence_store"], dict):
            raise ValueError("invalid bundle")
        for key in ("columns", "daily_edition", "evidence_store"):
            collect(data.get(key))
    if ledger:
        topics = json.loads(Path(ledger).read_bytes())["topics"]
        if not isinstance(topics, dict):
            raise ValueError("invalid ledger")
        collect(topics)
    result = defaultdict(set)
    n = min([6, *(len(normalize(s)) for s in terms if s)])
    for term in terms:
        if term:
            text = normalize(term)
            result[text[:n]].add(text)
    return n, result


def matches(line, terms):
    n, lookup = terms
    clean = unquote(line)
    if "\\" in clean:
        clean = UNICODE_ESCAPE.sub(lambda m: chr(int(m[1] or m[2], 16)), clean).replace(r"\/", "/")
    clean = unicodedata.normalize("NFKC", clean)
    for label, pattern in RULES.items():
        if pattern.search(clean):
            yield label
    if lookup:
        clean = normalize(clean)
        for i in range(len(clean)):
            if any(clean.startswith(term, i) for term in lookup.get(clean[i:i+n], ())):
                yield "本地私有特征"
                break


def scan(name, data, terms):
    file = Path(name)
    example = name in EXAMPLES and hashlib.sha256(data).hexdigest() == EXAMPLES[name]
    if not example and FORBIDDEN_FILE.search(unicodedata.normalize("NFKC", name)):
        yield 1, "禁止入库的文件"
    if file.parent == Path("docs/assets") and ASSETS.get(file.name) == hashlib.sha256(data).hexdigest():
        return
    try:
        text = data.decode("utf-8")
        if "\0" in text:
            raise ValueError
    except ValueError:
        yield 1, "未获准的二进制"
        return
    if file.suffix == ".py":
        try:
            compile(data, name, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as error:
            yield getattr(error, "lineno", None) or 1, "Python 语法错误"
    if file.suffix.lower() == ".json" and not example:
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and (
            {"evidence_store", "columns"} <= obj.keys()
            or ({"destination", "destinations"} & obj.keys()
                and {"allow_signed_articles", "allow_new_articles", "sha256"} & obj.keys())
        ):
            yield 1, "许可或私有数据包"
    for i, line in enumerate(text.splitlines(), 1):
        for reason in matches(line, terms):
            yield i, reason


def entries(revision):
    listing = git("ls-tree", "-rz", revision) if revision else git("ls-files", "--stage", "-z")
    for raw in listing.split(b"\0"):
        if raw:
            meta, name = raw.split(b"\t", 1)
            mode, second, third = meta.decode().split()
            if not revision and third != "0":
                raise ValueError("unmerged")
            yield name.decode(), mode, third if revision else second


def blobs(ids):
    if not ids:
        return
    output = git("cat-file", "--batch", data=("\n".join(ids) + "\n").encode())
    offset = 0
    for oid in ids:
        end = output.index(b"\n", offset)
        actual, kind, length = output[offset:end].decode().split()
        if actual != oid or kind != "blob":
            raise ValueError("invalid object")
        offset = end + 1 + int(length)
        yield oid, output[end+1:offset]
        offset += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", help="另查提交区间的全部历史快照和提交说明，例如 origin/main..HEAD")
    parser.add_argument("--private-bundle", default=os.getenv("AFR_PRIVACY_BUNDLE"), help="本机 v2 包，仅在内存生成匹配词")
    parser.add_argument("--private-ledger", default=os.getenv("AFR_PRIVACY_LEDGER"), help="本机知识账本，仅在内存核对标题和正文")
    parser.add_argument("--deny-list", default=os.getenv("AFR_PRIVACY_TERMS"), help="库外补充特征词，每行一条")
    args = parser.parse_args()
    os.chdir(git("rev-parse", "--show-toplevel").decode().strip())
    terms = signatures(args.private_bundle, args.deny_list, args.private_ledger)
    failures = set()
    seen = set()
    revisions = []
    if args.history:
        revisions = git("rev-list", "--reverse", "--end-of-options", args.history, "--").decode().splitlines()
    count = 0
    for rev in ["", *revisions]:
        if rev and rev == revisions[0] and ".." in args.history:
            # 历史只查本次区间引入的版本，完整扫描当前工作树和暂存区仍然独立执行。
            base = args.history.split("..", 1)[0]
            if base and not base.startswith("-"):
                seen.update(entries(base))
        source = rev[:10] or "暂存区"
        if rev:
            for lineno, reason in scan("commit", git("show", "-s", "--format=%B", rev), terms):
                failures.add((source, "commit", lineno, reason))
        pending = defaultdict(list)
        for name, mode, oid in entries(rev):
            if not rev:
                count += 1
            if (name, mode, oid) in seen:
                continue
            seen.add((name, mode, oid))
            if list(matches(name, terms)):
                failures.add((source, "<已隐去文件名>", 1, "敏感文件名"))
                continue
            if mode not in ("100644", "100755"):
                failures.add((source, name, 1, "链接或子模块"))
                continue
            pending[oid].append(name)
        for oid, data in blobs(pending):
            for name in pending[oid]:
                for line, reason in scan(name, data, terms):
                    failures.add((source, name, line, reason))
                if not rev:
                    file = Path(name)
                    if file.is_symlink() or any(p.is_symlink() for p in file.parents):
                        failures.add(("工作树", name, 1, "链接"))
                    elif file.exists():
                        current = file.read_bytes()
                        if current != data:
                            for line, reason in scan(name, current, terms):
                                failures.add(("工作树", name, line, reason))
    for source, name, line, reason in sorted(failures):
        print(f"{source} {name}:{line} {reason}", file=sys.stderr)
    print(f"tracked={count} commits={len(revisions)} private_terms={bool(terms[1])} violations={len(failures)}")
    return int(bool(failures))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        sys.exit("门禁未完整执行，拒绝放行 (" + type(exc).__name__ + ")")
