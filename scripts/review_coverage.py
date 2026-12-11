#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Structured coverage manifest and validation for automatic MR review.

The model writes a self-reported coverage result, but approval is based on the
deterministic manifest produced from the exact collected diff. Validation does
not claim that the model actually read a file; it verifies that every required
unit and requirement item is explicitly registered for the same MR/HEAD.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
from typing import Any


BLOCKING_LEVELS = {"critical", "high", "medium"}
VALID_LEVELS = BLOCKING_LEVELS | {"low"}
VALID_EVIDENCE = {"static", "runtime"}
VALID_DELIVERY = {"sent", "suppressed", "not_commentable", "failed", "not_required"}
REVIEW_PROTOCOL_VERSION = "2026-11-19-review-identity-v5"
HUNK_RE = re.compile(r"^@@ -(\d+),?(\d*) \+(\d+),?(\d*) @@")
LIST_ITEM_RE = re.compile(
    r"^\s*(?:[-*+]|\d+[.、)]|[一二三四五六七八九十]+[、.)])\s*(.+?)\s*$"
)


def _normalized_ref(value: Any) -> str:
    return str(value or "").strip()


def build_review_identity(project: str, iid: Any, diff_refs: dict[str, Any], protocol_version: str = REVIEW_PROTOCOL_VERSION) -> dict[str, Any]:
    head_sha = _normalized_ref(diff_refs.get("head_sha") or diff_refs.get("head"))
    base_sha = _normalized_ref(diff_refs.get("base_sha") or diff_refs.get("base"))
    start_sha = _normalized_ref(diff_refs.get("start_sha") or diff_refs.get("start"))
    complete = bool(project and str(iid or "").strip() and head_sha and base_sha and start_sha)
    version_key = "|".join([str(project), str(iid), head_sha, base_sha, start_sha])
    return {
        "protocol_version": protocol_version,
        "project": str(project),
        "iid": int(iid) if str(iid or "").isdigit() else iid,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "start_sha": start_sha,
        "complete": complete,
        "version_key": version_key if complete else "",
    }


def review_identity_complete(identity: dict[str, Any] | None, require_current_protocol: bool = True) -> bool:
    if not isinstance(identity, dict) or identity.get("complete") is not True:
        return False
    if not all(_normalized_ref(identity.get(key)) for key in ("project", "head_sha", "base_sha", "start_sha")):
        return False
    if not str(identity.get("iid") or "").strip():
        return False
    if require_current_protocol and identity.get("protocol_version") != REVIEW_PROTOCOL_VERSION:
        return False
    return True


def build_snapshot_fingerprint(
    identity: dict[str, Any],
    file_patch_fingerprint: str,
    requirement_sha256: str,
    artifact_fingerprint: str = "",
) -> str:
    payload = {
        "protocol_version": identity.get("protocol_version"),
        "version_key": identity.get("version_key"),
        "file_patch_fingerprint": file_patch_fingerprint,
        "requirement_sha256": requirement_sha256,
        "artifact_fingerprint": artifact_fingerprint,
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def record_review_identity(record: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(record, dict):
        return {}
    identity = record.get("review_identity")
    return identity if isinstance(identity, dict) else {}


def record_has_current_identity(record: dict[str, Any] | None) -> bool:
    identity = record_review_identity(record)
    if not review_identity_complete(identity):
        return False
    snapshot_fingerprint = str(record.get("snapshot_fingerprint") or "") if isinstance(record, dict) else ""
    return bool(snapshot_fingerprint)


def configure_stdio() -> None:
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _normalize_path(path: str) -> str:
    return (path or "").replace("\\", "/").strip()


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def classify_change(file_ctx: dict[str, Any], diff: str) -> str:
    body = diff or ""
    if bool(file_ctx.get("binary")) or "Binary files " in body:
        return "binary"
    if bool(file_ctx.get("deleted_file")):
        return "deleted"
    if bool(file_ctx.get("new_file")):
        return "added"
    old_path = _normalize_path(str(file_ctx.get("old_path") or ""))
    new_path = _normalize_path(str(file_ctx.get("path") or ""))
    if bool(file_ctx.get("renamed_file")) and old_path != new_path:
        return "renamed_modified" if body.strip() else "pure_rename"
    if not body.strip() and bool(file_ctx.get("diff_unavailable")):
        return "diff_unavailable"
    return "modified"


def extract_hunk_units(path: str, diff: str) -> list[dict[str, Any]]:
    """Split a unified diff into stable hunk IDs for coverage registration."""
    normalized_path = _normalize_path(path)
    lines = (diff or "").splitlines()
    units: list[dict[str, Any]] = []
    current_header = ""
    current_body: list[str] = []

    def flush() -> None:
        nonlocal current_header, current_body
        if not current_header:
            return
        body_text = "\n".join(current_body)
        digest = _sha1(normalized_path + "\n" + current_header + "\n" + body_text)[:16]
        match = HUNK_RE.match(current_header)
        units.append(
            {
                "hunk_id": "hunk:" + digest,
                "header": current_header,
                "old_start": int(match.group(1)) if match else None,
                "old_lines": int(match.group(2) or 1) if match else None,
                "new_start": int(match.group(3)) if match else None,
                "new_lines": int(match.group(4) or 1) if match else None,
                "added": sum(1 for line in current_body if line.startswith("+") and not line.startswith("+++")),
                "removed": sum(1 for line in current_body if line.startswith("-") and not line.startswith("---")),
            }
        )
        current_header = ""
        current_body = []

    for line in lines:
        if line.startswith("@@"):
            flush()
            current_header = line
            continue
        if current_header:
            current_body.append(line)
    flush()
    if not units and (diff or "").strip():
        digest = _sha1(normalized_path + "\n" + (diff or ""))[:16]
        units.append(
            {
                "hunk_id": "hunk:" + digest,
                "header": "non-unified-diff",
                "old_start": None,
                "old_lines": None,
                "new_start": None,
                "new_lines": None,
                "added": sum(1 for line in lines if line.startswith("+") and not line.startswith("+++")),
                "removed": sum(1 for line in lines if line.startswith("-") and not line.startswith("---")),
            }
        )
    return units


SEMANTIC_RULES: list[tuple[str, int, tuple[str, ...]]] = [
    ("comparison-boundary", 28, (r"(?:<=|>=|\bbetween\b|\bif\s*\([^)]*[<>]|\b(?:lt|gt|lessThan|greaterThan)\b)", r"边界", r"包含.*不包含")),
    ("null-default", 26, (r"\bnull\b", r"\bdefault\b", r"orElse", r"Optional\.", r"\bObjects\.(?:isNull|nonNull|requireNonNull)\b", r"\bifNull\b")),
    ("status-transition", 26, (r"\bstatus\b", r"\bstate\b", r"executeStatus", r"\bSUCCESS\b", r"\bFAIL(?:ED)?\b", r"状态")),
    ("unit-conversion", 26, (r"\b(?:ms|millisecond|second|minute|hour|day)s?\b", r"duration", r"timeout", r"\bprice\b", r"\bamount\b", r"\bqty\b", r"\bquantity\b", r"单位")),
    ("dedup-key", 28, (r"\bdistinct\b", r"\bgroup\s+by\b", r"\bunique\b", r"dedup", r"\bhash(?:code|set)?\b", r"\bset\s*<", r"去重")),
    ("query-condition", 26, (r"\bwhere\b", r"\bjoin\b", r"\bexists\b", r"\bnot\s+in\b", r"\bin\s*\(", r"\bhaving\b", r"\bon\s+", r"查询条件")),
]


def semantic_checks_for_file(path: str, diff: str) -> list[dict[str, Any]]:
    """Detect semantic change boundaries that should not be treated as light edits."""
    changed = [
        line[1:]
        for line in (diff or "").splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    ]
    if not changed:
        return []
    text = "\n".join(changed)
    results: list[dict[str, Any]] = []
    for check_id, score, patterns in SEMANTIC_RULES:
        matched_patterns = [pattern for pattern in patterns if re.search(pattern, text, flags=re.I)]
        if not matched_patterns:
            continue
        evidence = []
        for line in changed:
            if any(re.search(pattern, line, flags=re.I) for pattern in matched_patterns):
                compact = line.strip()
                if compact and compact not in evidence:
                    evidence.append(compact[:240])
                if len(evidence) >= 4:
                    break
        results.append({"check_id": check_id, "score": score, "path": _normalize_path(path), "patterns": matched_patterns, "evidence": evidence})
    return results


def build_coverage_unit(file_ctx: dict[str, Any], diff: str) -> dict[str, Any]:
    path = _normalize_path(str(file_ctx.get("path") or file_ctx.get("old_path") or ""))
    change_kind = classify_change(file_ctx, diff)
    hunks = extract_hunk_units(path, diff)
    semantic_checks = semantic_checks_for_file(path, diff)
    risk_score = int(file_ctx.get("risk_score") or 0)
    required_hunks = risk_score >= 24 or bool(semantic_checks) or change_kind in {"binary", "pure_rename", "deleted", "diff_unavailable"}
    auto_approve_blockers: list[str] = []
    if change_kind in {"binary", "pure_rename", "diff_unavailable"} or (
        change_kind == "deleted" and not (diff or "").strip()
    ):
        auto_approve_blockers.append(f"{path}:{change_kind}")
    review_mode = "standard"
    if change_kind in {"binary", "pure_rename", "diff_unavailable"} or (
        change_kind == "deleted" and not (diff or "").strip()
    ):
        review_mode = "manual_required"
    elif semantic_checks:
        review_mode = "semantic"
    elif risk_score >= 24:
        review_mode = "risk"
    return {
        "unit_id": "file:" + _sha1(path)[:16],
        "path": path,
        "old_path": _normalize_path(str(file_ctx.get("old_path") or "")),
        "change_kind": change_kind,
        "risk_score": risk_score,
        "risk_labels": _as_list(file_ctx.get("risk_labels")),
        "semantic_checks": semantic_checks,
        "required": True,
        "review_mode": review_mode,
        "auto_approve_eligible": not auto_approve_blockers,
        "auto_approve_blockers": auto_approve_blockers,
        "required_hunk_ids": [h["hunk_id"] for h in hunks] if required_hunks else [],
        "hunks": hunks,
        "added": int(file_ctx.get("added") or 0),
        "removed": int(file_ctx.get("removed") or 0),
    }


def _clean_requirement_text(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", value or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _extract_requirement_lines(task: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    desc_text = str(task.get("desc_text") or "")
    for line in desc_text.splitlines():
        match = LIST_ITEM_RE.match(line)
        if match:
            candidates.append(_clean_requirement_text(match.group(1)))
    raw_desc = str((task.get("raw") or {}).get("desc") or "")
    for match in re.finditer(r"(?is)<li[^>]*>(.*?)</li>", raw_desc):
        candidates.append(_clean_requirement_text(match.group(1)))
    result: list[str] = []
    for item in candidates:
        if len(item) >= 4 and item not in result:
            result.append(item)
    return result


def build_requirement_items(requirement_prefetch: dict[str, Any], requirement_doc: dict[str, Any] | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    required = bool((requirement_prefetch or {}).get("required"))
    if not required:
        return [], {"required": False, "ready": True, "reason": ""}
    if not requirement_doc:
        return [], {"required": True, "ready": False, "reason": "requirement document unavailable; manual decomposition required"}
    payload = requirement_doc.get("payload") or {}
    items: list[dict[str, Any]] = []
    unresolved: list[str] = []
    for source_kind, payload_key in (("task", "tasks"), ("bug", "bugs")):
        for task in _as_list(payload.get(payload_key)):
            if not isinstance(task, dict):
                continue
            task_id = str(task.get("id") or "").strip()
            lines = _extract_requirement_lines(task)
            if not task_id or not lines:
                unresolved.append(f"{source_kind}:{task_id or 'unknown'}")
                continue
            for index, text in enumerate(lines, start=1):
                items.append({"item_id": f"requirement:{source_kind}:{task_id}:item:{index:03d}", "source_id": task_id, "source_kind": source_kind, "text": text, "required": True})
    if unresolved:
        return items, {"required": True, "ready": False, "reason": "requirement list not reliably decomposable for: " + ", ".join(unresolved)}
    return items, {"required": True, "ready": bool(items), "reason": "" if items else "no stable requirement items found; manual decomposition required"}


def _fingerprint_payload(manifest: dict[str, Any]) -> str:
    payload = {key: value for key, value in manifest.items() if key != "fingerprint"}
    return _sha1(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def build_coverage_manifest(
    changed_files: list[dict[str, Any]],
    requirement_prefetch: dict[str, Any],
    requirement_doc: dict[str, Any] | None,
    snapshot_fingerprint: str = "",
) -> dict[str, Any]:
    units = [build_coverage_unit(item, str(item.get("diff_content") or item.get("diff") or "")) for item in changed_files if isinstance(item, dict)]
    requirement_items, requirement_state = build_requirement_items(requirement_prefetch, requirement_doc)
    blockers: list[str] = []
    for unit in units:
        blockers.extend(unit.get("auto_approve_blockers") or [])
    if requirement_state.get("required") and not requirement_state.get("ready"):
        blockers.append(str(requirement_state.get("reason") or "requirement decomposition unavailable"))
    manifest = {
        "version": 1,
        "snapshot_fingerprint": snapshot_fingerprint,
        "required_units": units,
        "required_requirement_items": requirement_items,
        "requirement_decomposition": requirement_state,
        "auto_approve_blockers": sorted(set(blockers)),
    }
    manifest["fingerprint"] = _fingerprint_payload(manifest)
    return manifest


def _load_json(path: str) -> dict[str, Any]:
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


LEVEL_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}


def _merge_findings(coverage: dict[str, Any]) -> list[dict[str, Any]]:
    """Merge findings and uncommentable_findings by finding_id with conservative severity."""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for source_name in ("findings", "uncommentable_findings"):
        for index, raw in enumerate(_as_list(coverage.get(source_name))):
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            finding_id = str(item.get("finding_id") or "").strip()
            key = finding_id or f"{source_name}:{index}"
            if source_name == "uncommentable_findings":
                item["commentable"] = False
                if not str(item.get("delivery_status") or "").strip():
                    item["delivery_status"] = "not_commentable"
            if key not in merged:
                merged[key] = item
                order.append(key)
                continue
            existing = merged[key]
            existing_rank = LEVEL_RANK.get(str(existing.get("level") or "").lower(), 0)
            item_rank = LEVEL_RANK.get(str(item.get("level") or "").lower(), 0)
            if item_rank > existing_rank:
                existing["level"] = item.get("level")
            for field, value in item.items():
                if field == "level":
                    continue
                if value is None or value == "":
                    continue
                if field not in existing or existing.get(field) in (None, ""):
                    existing[field] = value
                    continue
                if field == "delivery_status" and str(existing.get(field)) != str(value):
                    existing["_delivery_conflict"] = True
                if field == "commentable" and existing.get(field) != value:
                    existing["_delivery_conflict"] = True
            if source_name == "uncommentable_findings":
                existing["commentable"] = False
                existing["delivery_status"] = "not_commentable"
    return [merged[key] for key in order]


def _validate_coverage_common(
    quick_context: dict[str, Any],
    coverage: dict[str, Any],
    mr_head_sha: str = "",
    *,
    for_completion: bool = False,
    allow_missing_requirement: bool = False,
) -> tuple[list[str], list[dict[str, Any]]]:
    blockers: list[str] = []
    if not quick_context:
        return ["缺少 quick-context，无法校验结构化覆盖"], []
    if not coverage:
        return ["缺少结构化覆盖结果"], []
    mr = quick_context.get("mr") or {}
    quick_head = str((mr.get("diff_refs") or {}).get("head_sha") or "")
    expected_head = str(mr_head_sha or quick_head)
    identity = quick_context.get("review_identity") or {}
    snapshot = quick_context.get("snapshot") or {}
    if not review_identity_complete(identity):
        blockers.append("quick-context 缺少完整 review_identity（project/iid/head/base/start/协议）")
    if snapshot.get("complete") is not True:
        blockers.append("quick-context snapshot 未声明完整")
    if snapshot.get("protocol_version") != REVIEW_PROTOCOL_VERSION:
        blockers.append("quick-context snapshot 协议版本不匹配")
    if snapshot.get("version_key") != identity.get("version_key"):
        blockers.append("quick-context snapshot 与 review_identity 不匹配")
    if not str(snapshot.get("artifact_fingerprint") or ""):
        blockers.append("quick-context snapshot 缺少实际产物指纹")
    signal_meta = quick_context.get("signal_diff") or {}
    artifact_paths = [
        str((quick_context.get("full_diff") or {}).get("path") or ""),
        str(signal_meta.get("path") or ""),
        str(signal_meta.get("raw_path") or ""),
        str(signal_meta.get("index_path") or ""),
    ]
    missing_artifacts = [path for path in artifact_paths if path and not os.path.exists(path)]
    if missing_artifacts:
        blockers.append("快照必要产物缺失：" + ", ".join(missing_artifacts[:10]))
    expected_snapshot = build_snapshot_fingerprint(
        identity,
        str(snapshot.get("file_patch_fingerprint") or ""),
        str(snapshot.get("requirement_fingerprint") or ""),
        str(snapshot.get("artifact_fingerprint") or ""),
    ) if isinstance(identity, dict) else ""
    if not expected_snapshot or snapshot.get("snapshot_fingerprint") != expected_snapshot:
        blockers.append("quick-context snapshot 指纹不一致")
    if not quick_head or quick_head != expected_head:
        blockers.append(f"quick-context head 与当前 MR head 不一致：{quick_head} != {expected_head}")
    integrity = quick_context.get("prefetch_integrity") or {}
    if integrity.get("ok") is not True:
        blockers.append("预采集完整性未通过")
    if integrity.get("manifest_verified") is not True:
        blockers.append("缺少独立 diff/文件清单完整性证据")
    unavailable = integrity.get("diff_unavailable_files") or []
    if unavailable:
        blockers.append("diff 不可用文件：" + ", ".join(str(item) for item in unavailable[:10]))
    patch_incomplete = integrity.get("patch_incomplete_files") or []
    if patch_incomplete:
        blockers.append("patch 不完整文件：" + ", ".join(str(item) for item in patch_incomplete[:10]))
    manual_review_files = integrity.get("manual_review_files") or []
    if manual_review_files:
        blockers.append("需人工复核的特殊 diff：" + ", ".join(str(item) for item in manual_review_files[:10]))
    manifest = quick_context.get("coverage_manifest") or {}
    if not manifest:
        blockers.append("quick-context 缺少 coverage_manifest")
        return blockers, _merge_findings(coverage)
    if manifest.get("fingerprint") != _fingerprint_payload(manifest):
        blockers.append("coverage_manifest 指纹不一致")
    if manifest.get("snapshot_fingerprint") != snapshot.get("snapshot_fingerprint"):
        blockers.append("coverage_manifest snapshot_fingerprint 不匹配")
    if snapshot.get("coverage_manifest_fingerprint") != manifest.get("fingerprint"):
        blockers.append("snapshot coverage_manifest_fingerprint 不匹配")
    requirement_state = manifest.get("requirement_decomposition") or {}
    requirement_waits_for_human = bool(requirement_state.get("required") and not requirement_state.get("ready"))
    handoff_only = bool(
        allow_missing_requirement
        or (for_completion and (quick_context.get("requirement_prefetch") or {}).get("ok") is True)
    )
    requirement_reason = str(requirement_state.get("reason") or "requirement decomposition unavailable")
    for blocker in manifest.get("auto_approve_blockers") or []:
        if handoff_only and (
            (requirement_waits_for_human and str(blocker) == requirement_reason)
            or (allow_missing_requirement and any(k in str(blocker).lower() for k in ("requirement", "需求", "禅道", "zentao")))
        ):
            continue
        blockers.append("采集阶段禁止自动批准：" + str(blocker))
    if str(coverage.get("project") or "") != str(quick_context.get("project") or mr.get("project") or ""):
        blockers.append("结构化覆盖结果 project 不匹配")
    if str(coverage.get("iid") or "") != str(mr.get("iid") or ""):
        blockers.append("结构化覆盖结果 iid 不匹配")
    if str(coverage.get("head_sha") or "") != quick_head:
        blockers.append("结构化覆盖结果 head_sha 不匹配")
    if coverage.get("prefetch_fingerprint") != manifest.get("fingerprint"):
        blockers.append("结构化覆盖结果与当前采集清单指纹不一致")
    if coverage.get("snapshot_fingerprint") != snapshot.get("snapshot_fingerprint"):
        blockers.append("结构化覆盖结果 snapshot_fingerprint 不匹配")
    coverage_identity = coverage.get("review_identity") or {}
    if not review_identity_complete(coverage_identity):
        blockers.append("结构化覆盖结果缺少完整 review_identity")
    if coverage_identity.get("version_key") != identity.get("version_key"):
        blockers.append("结构化覆盖结果 review_identity 不匹配")
    if coverage.get("coverage_complete") is not True:
        blockers.append("结构化覆盖结果未声明 coverage_complete=true")
    if not isinstance(coverage.get("findings_delivered"), bool):
        blockers.append("结构化覆盖结果缺少 findings_delivered 布尔值")
    if _as_list(coverage.get("remaining_unit_ids")):
        blockers.append("coverage_complete=true 但仍有 remaining_unit_ids")
    coverage_units = {str(item.get("unit_id") or ""): item for item in _as_list(coverage.get("units")) if isinstance(item, dict)}
    reviewed_unit_ids = {str(value) for value in _as_list(coverage.get("reviewed_unit_ids"))}
    for required in _as_list(manifest.get("required_units")):
        if not isinstance(required, dict):
            continue
        unit_id = str(required.get("unit_id") or "")
        path = str(required.get("path") or unit_id)
        item = coverage_units.get(unit_id)
        if item is None:
            blockers.append(f"必审单位缺失：{path}")
            continue
        if unit_id not in reviewed_unit_ids:
            blockers.append(f"reviewed_unit_ids 缺少必审单位：{path}")
        if str(item.get("status") or "") != "confirmed":
            blockers.append(f"必审单位未确认：{path}")
        if not str(item.get("evidence") or "").strip():
            blockers.append(f"必审单位缺少覆盖证据：{path}")
        reviewed_hunks = {str(value) for value in _as_list(item.get("reviewed_hunk_ids"))}
        for hunk_id in _as_list(required.get("required_hunk_ids")):
            if str(hunk_id) not in reviewed_hunks:
                blockers.append(f"必审改动块未确认：{path}:{hunk_id}")
    if requirement_waits_for_human and not handoff_only:
        blockers.append("需求无法可靠拆分，需人工核对：" + str(requirement_state.get("reason") or ""))
    coverage_requirements = {str(item.get("item_id") or ""): item for item in _as_list(coverage.get("requirements")) if isinstance(item, dict)}
    for required in _as_list(manifest.get("required_requirement_items")):
        if not isinstance(required, dict):
            continue
        item_id = str(required.get("item_id") or "")
        item = coverage_requirements.get(item_id)
        if item is None:
            blockers.append(f"需求验收项缺失：{item_id}")
        elif str(item.get("status") or "") not in {"confirmed", "out_of_mr_scope"}:
            blockers.append(f"需求验收项未确认：{item_id}")
        elif not str(item.get("evidence") or "").strip():
            blockers.append(f"需求验收项缺少证据：{item_id}")

    findings = _merge_findings(coverage)
    for finding in findings:
        title = str(finding.get("title") or finding.get("finding_id") or "未命名发现")
        level = str(finding.get("level") or "").lower()
        if level not in VALID_LEVELS:
            blockers.append(f"发现缺少合法风险等级：{title}")
        if str(finding.get("evidence_strength") or "") not in VALID_EVIDENCE:
            blockers.append(f"发现缺少证据强弱标记：{title}")
        if not str(finding.get("impact") or "").strip():
            blockers.append(f"发现缺少实际影响说明：{title}")
        delivery = str(finding.get("delivery_status") or "")
        if delivery not in VALID_DELIVERY:
            blockers.append(f"发现缺少交付状态：{title}")
        if finding.get("commentable") is True:
            allowed = {"sent", "suppressed", "failed"} if level in BLOCKING_LEVELS else {"sent", "suppressed", "failed", "not_required"}
            if delivery not in allowed:
                blockers.append(f"可评论发现未成功交付：{title}")
        if finding.get("commentable") is False:
            if delivery != "not_commentable":
                blockers.append(f"不可行评论发现未明确标记 not_commentable：{title}")
            if not str(finding.get("location_failure_reason") or "").strip():
                blockers.append(f"不可行评论发现缺少定位失败原因：{title}")
        if finding.get("external_state_dependency") is True and not str(finding.get("blocking_condition") or "").strip():
            blockers.append(f"外部状态依赖发现缺少验证阻断条件：{title}")
        if finding.get("_delivery_conflict") is True:
            blockers.append(f"同一发现存在冲突的交付状态：{title}")
    return list(dict.fromkeys(blockers)), findings


def validate_coverage_for_completion(
    quick_context: dict[str, Any],
    coverage: dict[str, Any],
    mr_head_sha: str = "",
    allow_missing_requirement: bool = False,
) -> list[str]:
    """Validate whether a review is complete without deciding whether it may be approved."""
    blockers, _findings = _validate_coverage_common(
        quick_context,
        coverage,
        mr_head_sha,
        for_completion=True,
        allow_missing_requirement=allow_missing_requirement,
    )
    return blockers


def validate_coverage_result(
    quick_context: dict[str, Any],
    coverage: dict[str, Any],
    mr_head_sha: str = "",
) -> list[str]:
    """Validate completion and approval eligibility; findings do not invalidate completion."""
    blockers, findings = _validate_coverage_common(quick_context, coverage, mr_head_sha)
    for finding in findings:
        level = str(finding.get("level") or "").lower()
        if level in BLOCKING_LEVELS:
            title = str(finding.get("title") or finding.get("finding_id") or "未命名发现")
            blockers.append(f"存在中高风险发现，禁止自动批准：{title}")
    return list(dict.fromkeys(blockers))

def validate_coverage_files(quick_context_path: str, coverage_path: str, mr_head_sha: str = "") -> list[str]:
    return validate_coverage_result(_load_json(quick_context_path), _load_json(coverage_path), mr_head_sha=mr_head_sha)


def validate_coverage_files_for_completion(quick_context_path: str, coverage_path: str, mr_head_sha: str = "") -> list[str]:
    return validate_coverage_for_completion(
        _load_json(quick_context_path),
        _load_json(coverage_path),
        mr_head_sha=mr_head_sha,
    )


def record_coverage_allows_completion(record: dict[str, Any], allow_missing_requirement: bool = False) -> bool:
    """Validate review completion only; approval eligibility is checked separately."""
    if record.get("coverage_required") is not True and not record.get("coverage_path"):
        return True
    if record.get("coverage_complete") is not True:
        return False
    coverage_path = str(record.get("coverage_path") or "")
    quick_context_path = str(record.get("quick_context_path") or "")
    if not coverage_path or not quick_context_path:
        return False
    quick = _load_json(quick_context_path)
    coverage = _load_json(coverage_path)
    if ((quick.get("review_identity") or {}).get("version_key") != record_review_identity(record).get("version_key")
            or (quick.get("snapshot") or {}).get("snapshot_fingerprint") != record.get("snapshot_fingerprint")):
        return False
    return not validate_coverage_for_completion(
        quick,
        coverage,
        mr_head_sha=str(record.get("head_sha") or ""),
        allow_missing_requirement=allow_missing_requirement,
    )


def record_requires_manual_requirement_check(record: dict[str, Any]) -> bool:
    """Only hand off a version whose available code/requirement items were actually covered."""
    quick = _load_json(str(record.get("quick_context_path") or ""))
    requirement = (quick.get("coverage_manifest") or {}).get("requirement_decomposition") or {}
    return bool(requirement.get("required") and not requirement.get("ready")
                and record_coverage_allows_completion(record))


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Validate structured MR review coverage")
    parser.add_argument("--quick-context", required=True)
    parser.add_argument("--coverage", required=True)
    parser.add_argument("--mr-head-sha", default="")
    parser.add_argument("--for-completion", action="store_true")
    parser.add_argument("--expected-version-key", default="")
    parser.add_argument("--expected-snapshot-fingerprint", default="")
    args = parser.parse_args()
    if args.for_completion:
        if not args.expected_version_key or not args.expected_snapshot_fingerprint:
            parser.error("--for-completion requires the expected version key and snapshot fingerprint")
        quick_context = _load_json(args.quick_context)
        blockers = validate_coverage_for_completion(quick_context, _load_json(args.coverage), args.mr_head_sha)
        if (quick_context.get("review_identity") or {}).get("version_key") != args.expected_version_key:
            blockers.append("quick-context 审查版本与本轮不一致")
        if (quick_context.get("snapshot") or {}).get("snapshot_fingerprint") != args.expected_snapshot_fingerprint:
            blockers.append("quick-context 审查快照与本轮不一致")
    else:
        blockers = validate_coverage_files(args.quick_context, args.coverage, args.mr_head_sha)
    print(json.dumps({"ok": not blockers, "blockers": blockers}, ensure_ascii=False, indent=2))
    return 0 if not blockers else 1


if __name__ == "__main__":
    raise SystemExit(main())
