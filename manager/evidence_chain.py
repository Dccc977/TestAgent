"""Build a local, source-anchored requirement/design/code evidence chain.

Links are candidates until a reviewer confirms the relationship. The source
quotes, line numbers, commit IDs, and hashes remain available for verification.
"""

from __future__ import annotations

import hashlib
import re


_BULLET = re.compile(r"^\s*(?:[-*•]\s+|\d+(?:\.\d+)*[.、）)]\s*|[（(]\d+[）)]\s*)")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_DIFF = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}")
_STOP = {"需求", "系统", "支持", "功能", "进行", "需要", "相关", "页面", "接口", "数据", "信息", "用户", "处理", "新增"}


def _terms(text: str) -> set[str]:
    terms: set[str] = set()
    for match in _WORD.finditer(text.lower()):
        value = match.group()
        if value in _STOP:
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]+", value):
            terms.update(value[index:index + 2] for index in range(len(value) - 1)
                         if value[index:index + 2] not in _STOP)
        else:
            terms.add(value)
    return terms


def _overlap(statement: str, candidate: str) -> int:
    if len(statement.strip()) >= 8 and statement.strip() in candidate:
        return 100
    return len(_terms(statement) & _terms(candidate))


def split_requirement_items(section_text: str, title: str, source_url: str,
                            source_line: int = 1) -> list[dict]:
    """Preserve source wording and line positions; never invent acceptance text."""
    lines = section_text.splitlines()
    if not lines or lines[0].strip() != title:
        raise ValueError("需求章节标题与正文不一致")
    indexed = list(enumerate(lines[1:], start=1))
    content_markers = {"内容：", "内容:", "需求内容：", "需求内容:", "需求：", "需求:"}
    content_start = next((offset for offset, raw in indexed
                          if raw.strip() in content_markers), None)
    if content_start is not None:
        indexed = [(offset, raw) for offset, raw in indexed if offset > content_start]
    context = "；".join(raw.strip() for raw in lines[1:]
                       if re.match(r"^(?:接口名称|接口地址|接口路径)[:：]", raw.strip()))
    standalone = {"背景：", "背景:", "内容：", "内容:", "需求内容：", "需求内容:",
                  "需求：", "需求:", "调整内容：", "调整内容:", "验收标准：", "验收标准:"}
    indexed = [(offset, raw) for offset, raw in indexed
               if raw.strip() not in standalone
               and not re.match(r"^(?:接口名称|接口地址|接口路径)[:：]", raw.strip())]
    blocks: list[tuple[int, str]] = []
    has_bullets = any(_BULLET.match(raw) for _, raw in indexed if raw.strip())
    if has_bullets:
        current: list[str] = []
        first_line = 0
        previous_offset = 0
        for offset, raw in indexed:
            if not raw.strip() or _BULLET.match(raw) or (current and offset != previous_offset + 1):
                if current:
                    blocks.append((first_line, "\n".join(current).strip()))
                    current = []
            if not raw.strip():
                continue
            if not current:
                first_line = offset
            current.append(raw)
            previous_offset = offset
        if current:
            blocks.append((first_line, "\n".join(current).strip()))
    else:
        for offset, raw in indexed:
            if not raw.strip():
                continue
            for part in re.findall(r"[^。；;]+[。；;]?", raw):
                quote = part.strip()
                if quote:
                    blocks.append((offset, quote))
    if not blocks:
        return []
    prefix = hashlib.sha256(title.encode("utf-8")).hexdigest()[:8].upper()
    items = []
    for index, (offset, quote) in enumerate(blocks, start=1):
        items.append({
            "item_key": f"REQ-{prefix}-{index:03d}",
            "statement": quote,
            "context": context,
            "acceptance": "",
            "source_url": source_url,
            "source_line": source_line + offset,
            "source_quote": quote,
            "source_sha256": hashlib.sha256(quote.encode("utf-8")).hexdigest(),
        })
    return items


def candidate_design_links(items: list[dict], documents: list[dict]) -> dict[str, list[dict]]:
    result = {item["item_key"]: [] for item in items}
    for document in documents:
        for line_number, line in enumerate(document["text"].splitlines(), start=1):
            quote = line.strip()
            if len(quote) < 8:
                continue
            for item in items:
                score = _overlap(item["statement"] + " " + item.get("context", ""), quote)
                if score < 2:
                    continue
                result[item["item_key"]].append({
                    "url": document["url"], "document_sha256": document["sha256"],
                    "line": line_number, "quote": quote, "status": "候选", "overlap": score,
                })
    for item in items:
        result[item["item_key"]] = sorted(result[item["item_key"]],
                                          key=lambda link: (-link["overlap"], link["url"], link["line"]))[:3]
    return result


def patch_lines(patch: str) -> list[dict]:
    """Extract exact code lines with their commit, path, and new-file line."""
    result: list[dict] = []
    commit = ""
    path = ""
    line_number: int | None = None
    for raw in patch.splitlines():
        if raw.startswith("COMMIT "):
            commit = raw.removeprefix("COMMIT ").strip()
            continue
        diff = _DIFF.match(raw)
        if diff:
            path = diff.group(2)
            line_number = None
            continue
        hunk = _HUNK.match(raw)
        if hunk:
            line_number = int(hunk.group(1))
            continue
        if line_number is None or not path or raw.startswith(("+++", "---")):
            continue
        if raw.startswith("+") or raw.startswith(" "):
            quote = raw[1:]
            if quote.strip():
                result.append({"commit_sha": commit, "code_path": path,
                               "line": line_number, "quote": quote,
                               "change": "added" if raw.startswith("+") else "context"})
            line_number += 1
        elif raw.startswith("-"):
            continue
    return result


def candidate_code_links(items: list[dict], patch: str, changed_files: tuple[str, ...]) -> dict[str, list[dict]]:
    result = {item["item_key"]: [] for item in items}
    for source in patch_lines(patch):
        if source["code_path"] not in changed_files:
            continue
        for item in items:
            score = _overlap(item["statement"] + " " + item.get("context", ""),
                             source["quote"] + " " + source["code_path"])
            if score < 2:
                continue
            result[item["item_key"]].append({**source, "status": "候选", "overlap": score})
    for item in items:
        result[item["item_key"]] = sorted(result[item["item_key"]],
                                          key=lambda link: (-link["overlap"], link["code_path"], link["line"]))[:5]
    return result


def build_evidence_chain(items: list[dict], documents: list[dict], patch: str,
                         changed_files: tuple[str, ...], commit_shas: tuple[str, ...]) -> list[dict]:
    designs = candidate_design_links(items, documents)
    code = candidate_code_links(items, patch, changed_files)
    return [{**item, "design_links": designs[item["item_key"]],
             "design_status": "候选" if designs[item["item_key"]] else "未定位",
             "code_evidence": code[item["item_key"]],
             "code_status": "候选" if code[item["item_key"]] else "未定位",
             "code_scope": {"commit_shas": list(commit_shas),
                            "changed_files": list(changed_files)}} for item in items]
