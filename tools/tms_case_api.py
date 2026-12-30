"""Shared TmsClient API client and case persistence operations."""

from typing import Any
from urllib.parse import urlsplit

import httpx

from config import Settings


class TmsClient:
    def __init__(self, settings=None) -> None:
        self.settings = settings or Settings()
        if not self.settings.TMS_TOKEN:
            raise RuntimeError("TMS_TOKEN missing")
        origin = urlsplit(self.settings.TMS_API_BASE)
        if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                or origin.password is not None or origin.query or origin.fragment):
            raise ValueError("TMS_API_BASE must be an HTTPS endpoint without credentials")
        self.base = self.settings.TMS_API_BASE.rstrip("/") + "/v1"
        self.client = httpx.Client(
            timeout=self.settings.HTTP_TIMEOUT_SECONDS,
            trust_env=self.settings.HTTP_TRUST_ENV,
            headers={
                "Authorization": self.settings.TMS_TOKEN,
            },
        )

    def close(self) -> None:
        self.client.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        response = self.client.request(method, self.base + path, json=body, params=params)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("code") not in (0, "0"):
            raise RuntimeError(f"TMS API failed: {path}")
        return payload.get("data")


def find_node(node: dict[str, Any], node_id: int) -> dict[str, Any] | None:
    if node.get("id") == node_id:
        return node
    for child in node.get("children") or []:
        found = find_node(child, node_id)
        if found:
            return found
    return None


def create_or_reuse_case(
    tms: TmsClient,
    requirement: dict[str, Any],
    directory_id: int,
    owner: dict[str, Any],
    case: dict[str, Any],
) -> tuple[int, bool]:
    tree = tms.request("POST", "/stories/tree", body={"story_id": requirement["story_id"]})
    directory = find_node(tree, directory_id)
    if directory is None:
        raise RuntimeError(f"Story tree missing directory: {requirement['name']}")
    candidate_titles = {case["title"]}
    if case.get("legacy_title"):
        candidate_titles.add(case["legacy_title"])
    matches = [
        item for item in directory.get("children") or []
        if item.get("type") == "CASE" and item.get("name") in candidate_titles
    ]
    if len(matches) > 1:
        raise RuntimeError(f"Duplicate story cases: {case['title']}")
    if matches:
        existing = matches[0]
        case_id = int(existing["id"])
        if existing.get("name") != case["title"]:
            tms.request("POST", "/cases/rename", body={
                "id": case_id,
                "story_id": requirement["story_id"],
                "name": case["title"],
            })
        if existing.get("case_level") != case["level"]:
            tms.request("POST", "/cases/priority", body={
                "id": case_id,
                "story_id": requirement["story_id"],
                "case_level": case["level"],
            })
        roots = [
            item for item in existing.get("children") or []
            if item.get("type") == "STEP" and item.get("sub_type") in {"PREPARE", "OPERATE", "RESULT"}
        ]
        created_flag = False
    else:
        created = tms.request("POST", "/cases/add", body={
            "parent_id": directory_id,
            "story_id": requirement["story_id"],
            "name": case["title"],
            "case_level": case["level"],
            "owner_id": str(owner["id"]),
            "owner_name": owner["name"],
        })
        if not isinstance(created, dict) or not isinstance(created.get("id"), int):
            raise RuntimeError(f"Case creation failed: {case['title']}")
        case_id = created["id"]
        initialized = tms.request("POST", "/steps/initialize", body={
            "parent_id": case_id,
            "story_id": requirement["story_id"],
        })
        roots = initialized.get("init_step_nodes") if isinstance(initialized, dict) else None
        created_flag = True
    if not isinstance(roots, list) or {item.get("sub_type") for item in roots} != {"PREPARE", "OPERATE", "RESULT"}:
        raise RuntimeError(f"Case steps initialization failed: {case['title']}")
    values = {
        "PREPARE": case["prepare"],
        "OPERATE": case["operate"],
        "RESULT": case["result"],
    }
    for root in roots:
        tms.request("POST", "/steps/rename", body={
            "id": root["id"],
            "story_id": requirement["story_id"],
            "name": values[root["sub_type"]],
        })
    return case_id, created_flag
