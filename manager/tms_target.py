"""Resolve a single Feishu document to a TmsClient leaf in the selected iteration."""

from collections import Counter, defaultdict
from contextlib import closing

from manager.iteration_review import _normalize
from manager.qa_scan import TmsClient, iteration_stories
from manager.requirement_sync import read_document
from tools.common import ToolFailure
from tools.feishu import read_feishu_doc_title, section_evidence, section_reference


def _story_leaves(node, story_id):
    if not isinstance(node, dict):
        raise ValueError("平台用例树格式错误")
    if node.get("type") != "DIR":
        return
    children = node.get("children")
    if not isinstance(children, list) or any(not isinstance(child, dict) for child in children):
        raise ValueError("平台用例树格式错误")
    directories = [child for child in children if child.get("type") == "DIR"]
    if directories:
        for child in directories:
            yield from _story_leaves(child, story_id)
    elif (node.get("story_id") == story_id and type(node.get("id")) is int
          and node["id"] > 0 and all(child.get("type") == "CASE" for child in children)):
        yield node["id"]


def resolve_tms_target(settings, iteration_id, document_url):
    try:
        title = read_feishu_doc_title(document_url, settings)
    except ToolFailure as exc:
        if exc.code in {"INVALID_DOCUMENT", "UNSUPPORTED_DOCUMENT"}:
            raise
        raise ToolFailure("FEISHU_TITLE_UNAVAILABLE", "无法读取飞书文档标题，请检查文档访问权限") from None
    except Exception:
        raise ToolFailure("FEISHU_TITLE_UNAVAILABLE", "无法读取飞书文档标题，请检查文档访问权限") from None

    title_key = _normalize(title)
    try:
        matches = [story for story in iteration_stories(settings, iteration_id)
                   if title_key and _normalize(story["story_name"]) == title_key]
        if len(matches) == 1:
            story = matches[0]
            story_id = story["story_id"]
            with closing(TmsClient(settings)) as tms:
                tree = tms.request("POST", "/stories/tree", body={"story_id": story_id})
            leaves = list(_story_leaves(tree, story_id))
    except Exception:
        raise ToolFailure("TMS_TARGET_UNAVAILABLE", "无法读取用例平台的迭代需求或用例目录，请检查平台连接") from None

    if not matches:
        raise ToolFailure("TMS_TARGET_CONFLICT", f"所选迭代没有与「{title}」同名的需求，请核对迭代和单条需求文档")
    if len(matches) > 1:
        raise ToolFailure("TMS_TARGET_CONFLICT", f"所选迭代有多条同名需求「{title}」，无法唯一匹配")
    if len(leaves) != 1:
        raise ToolFailure("TMS_TARGET_CONFLICT", f"「{story['story_name']}」没有唯一的用例平台叶子目录，请核对目录归属")
    return {"story_id": story_id, "story_name": story["story_name"], "directory_id": leaves[0]}


def plan_iteration_generation(settings, iteration_id, document_url, *, include_assets=False):
    source = read_document(settings, document_url, heading_fallback=True)
    sections = source["sections"]
    title_counts = Counter(_normalize(section["title"]) for section in sections)
    stories_by_title = defaultdict(list)
    for story in iteration_stories(settings, iteration_id):
        stories_by_title[_normalize(story["story_name"])].append(story)

    ready, skipped = [], []
    with closing(TmsClient(settings)) as tms:
        for section in sections:
            title = section["title"]
            key = _normalize(title)
            matches = stories_by_title.get(key, [])
            text = section["text"].partition("\n")[2].replace("[未解析富文本元素]", "").strip()
            if not text:
                reason = "章节没有可用于生成的正文"
            elif title_counts[key] > 1:
                reason = "文档有重复需求标题"
            elif len(matches) != 1:
                reason = "所选迭代有多条同名需求" if matches else "所选迭代没有同名用例平台需求"
            else:
                story_id = matches[0]["story_id"]
                try:
                    tree = tms.request("POST", "/stories/tree", body={"story_id": story_id})
                    leaves = list(_story_leaves(tree, story_id))
                except Exception:
                    reason = "读取平台用例目录失败"
                else:
                    if len(leaves) == 1:
                        _, fingerprint = section_evidence(settings, section, include_assets=include_assets)
                        ready.append({"title": title, "directory_id": leaves[0],
                                      "source": section_reference(document_url, section["rows"][0]["id"],
                                                                  include_assets=include_assets),
                                      "sha256": fingerprint})
                        continue
                    reason = "没有唯一的用例平台叶子目录"
            skipped.append({"title": title, "reason": reason})
    directory_counts = Counter(item["directory_id"] for item in ready)
    skipped.extend({"title": item["title"], "reason": "多个需求定位到同一用例平台目录"}
                   for item in ready if directory_counts[item["directory_id"]] > 1)
    return [item for item in ready if directory_counts[item["directory_id"]] == 1], skipped
