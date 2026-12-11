#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""原子收口并写入 MR 自动审查状态记录（reviewed_state.json）。

设计目的：
  消除模型在收尾阶段手拼数千字符 PowerShell/Python 单行命令更新 reviewed_state.json
  触发 `blocked by policy` 重试空转或残留 record.tmp.json 的问题。

支持两种调用姿势：
  1. 推荐直接由现有产物自动组装并原子写入：
     python -X utf8 finalize_review_record.py \
       --quick-context <mr-iid-quick-context.json> \
       --coverage <mr-iid-coverage.json> \
       --report <mr-iid-review.md> \
       --outcome <mergeable|needs_fix|blocked|skipped|passed_no_high_risk_already_approved|passed_no_high_risk_approve_blocked_401> \
       [--comments <mr-iid-comments.json>] \
       [--line-comments-added 0] [--approved] [--approval-action-invoked] [--dingtalk-notified]
  2. 兼容传入临时覆盖 JSON（写入成功后自动清理该临时文件）：
     python -X utf8 finalize_review_record.py --record-json <record.tmp.json> [--delete-record-json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_STATE_PATH = Path(r"C:/ai_work/your-repo/mr-auto-review/reviewed_state.json")
ALLOWED_OUTCOMES = {
    "mergeable",
    "needs_fix",
    "blocked",
    "skipped",
    "passed_waiting_discussions",
    "passed_no_high_risk_already_approved",
    "passed_no_high_risk_approve_blocked_401",
}
ALLOWED_REVIEW_STATES = {"completed", "incomplete", "skipped"}


def configure_stdio() -> None:
    """统一将标准流编码设为 UTF-8，避免中文标题在 Windows 终端乱码。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


def load_json_file(path_str: str, label: str) -> Any:
    """读取 JSON 文件并在缺失或语法错误时给出明确诊断。"""
    path = Path(path_str)
    if not path.exists():
        raise FileNotFoundError(f"{label} 不存在: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} JSON 解析失败 ({path}): {exc}") from exc


def normalize_posix_path(path_str: str) -> str:
    """统一转为正斜杠路径，与历史 records 字段风格保持一致。"""
    return str(path_str or "").replace("\\", "/").strip()


def compute_severity_from_coverage(coverage: dict[str, Any]) -> tuple[dict[str, int], list[Any]]:
    """从 coverage.json 的有效 findings 统计各等级数量与不可行评论项。"""
    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    uncommentable: list[Any] = list(coverage.get("uncommentable_findings") or [])
    seen_ids: set[str] = set()
    for item in coverage.get("findings") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("delivery_status") or "").strip().lower() == "suppressed":
            continue
        fid = str(item.get("finding_id") or "").strip()
        if fid and fid in seen_ids:
            continue
        if fid:
            seen_ids.add(fid)
        level = str(item.get("level") or "").strip().lower()
        if level in counts:
            counts[level] += 1
    return counts, uncommentable


def build_record(args: argparse.Namespace) -> dict[str, Any]:
    """根据 quick-context、coverage 与命令行参数组装标准审查记录。"""
    override: dict[str, Any] = {}
    if args.record_json:
        loaded = load_json_file(args.record_json, "record-json")
        if not isinstance(loaded, dict):
            raise ValueError("record-json 顶层必须是 JSON 对象")
        override = dict(loaded)

    quick_ctx_path = args.quick_context or str(override.get("quick_context_path") or "")
    coverage_path = args.coverage or str(override.get("coverage_path") or "")
    report_path = args.report or str(override.get("report_path") or "")
    comments_path = args.comments or str(override.get("comments_path") or "")

    quick_ctx: dict[str, Any] = {}
    if quick_ctx_path and Path(quick_ctx_path).exists():
        raw_qc = load_json_file(quick_ctx_path, "quick-context")
        if isinstance(raw_qc, dict):
            quick_ctx = raw_qc

    coverage: dict[str, Any] = {}
    if coverage_path and Path(coverage_path).exists():
        raw_cov = load_json_file(coverage_path, "coverage")
        if isinstance(raw_cov, dict):
            coverage = raw_cov

    mr_info = quick_ctx.get("mr") or {}
    diff_refs = mr_info.get("diff_refs") or {}
    req_prefetch = quick_ctx.get("requirement_prefetch") or {}
    snapshot = quick_ctx.get("snapshot") or {}
    manifest = quick_ctx.get("coverage_manifest") or {}

    project = str(override.get("project") or quick_ctx.get("project") or coverage.get("project") or "group/your-repo")
    iid_raw = override.get("iid") or mr_info.get("iid") or coverage.get("iid")
    if iid_raw is None:
        raise ValueError("无法确定 iid（请传 --quick-context 或在 --record-json 中提供 iid）")
    iid = int(iid_raw)

    head_sha = str(
        override.get("head_sha")
        or diff_refs.get("head_sha")
        or coverage.get("head_sha")
        or ""
    ).strip()
    if not head_sha:
        raise ValueError("无法确定 head_sha")

    outcome = str(args.outcome or override.get("outcome") or "").strip()
    if outcome not in ALLOWED_OUTCOMES:
        raise ValueError(f"非法 outcome={outcome!r}，允许枚举：{sorted(ALLOWED_OUTCOMES)}")

    if not comments_path and report_path:
        default_comments = Path(report_path).parent / f"mr-{iid}-comments.json"
        if default_comments.exists():
            comments_path = str(default_comments)

    severity, cov_uncommentable = compute_severity_from_coverage(coverage)
    if isinstance(override.get("severity"), dict):
        for k in ("critical", "high", "medium", "low"):
            if k in override["severity"]:
                severity[k] = int(override["severity"][k])

    review_identity = (
        override.get("review_identity")
        or quick_ctx.get("review_identity")
        or coverage.get("review_identity")
        or {}
    )
    snapshot_fingerprint = str(
        override.get("snapshot_fingerprint")
        or snapshot.get("snapshot_fingerprint")
        or coverage.get("snapshot_fingerprint")
        or ""
    )
    coverage_manifest_fingerprint = str(
        override.get("coverage_manifest_fingerprint")
        or manifest.get("fingerprint")
        or coverage.get("prefetch_fingerprint")
        or ""
    )
    coverage_complete = bool(
        override["coverage_complete"]
        if "coverage_complete" in override
        else coverage.get("coverage_complete", outcome != "skipped")
    )
    review_state = str(
        args.review_state
        or override.get("review_state")
        or ("skipped" if outcome == "skipped" else ("completed" if coverage_complete else "incomplete"))
    ).strip()
    if review_state not in ALLOWED_REVIEW_STATES:
        raise ValueError(f"非法 review_state={review_state!r}，允许枚举：{sorted(ALLOWED_REVIEW_STATES)}")

    approved = bool(args.approved or override.get("approved", outcome in {"mergeable", "passed_no_high_risk_already_approved"}))
    approval_invoked = bool(
        args.approval_action_invoked
        or override.get("approval_action_invoked", outcome in {"mergeable", "passed_no_high_risk_already_approved", "passed_no_high_risk_approve_blocked_401"})
    )
    dingtalk_notified = bool(args.dingtalk_notified or override.get("dingtalk_notified", False))

    line_added = (
        args.line_comments_added
        if args.line_comments_added is not None
        else int(override.get("line_comments_added", 0))
    )
    line_skipped = (
        args.line_comments_skipped
        if args.line_comments_skipped is not None
        else int(override.get("skipped", override.get("line_comments_skipped", 0)))
    )
    line_failed = (
        args.line_comments_failed
        if args.line_comments_failed is not None
        else int(override.get("failed", override.get("line_comments_failed", 0)))
    )
    summary_added = (
        args.summary_comments_added
        if args.summary_comments_added is not None
        else int(override.get("summary_comments_added", 0))
    )
    findings_delivered = bool(
        override["findings_delivered"]
        if "findings_delivered" in override
        else coverage.get("findings_delivered", True)
    )

    reviewed_at = str(override.get("reviewed_at") or datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
    title = str(override.get("title") or mr_info.get("title") or "")

    record: dict[str, Any] = {
        "project": project,
        "iid": iid,
        "head_sha": head_sha,
        "reviewed_at": reviewed_at,
        "outcome": outcome,
        "severity": severity,
        "line_comments_added": line_added,
        "skipped": line_skipped,
        "failed": line_failed,
        "uncommentable_findings": override.get("uncommentable_findings", cov_uncommentable),
        "summary_comments_added": summary_added,
        "approved": approved,
        "dingtalk_notified": dingtalk_notified,
        "compiled": bool(override.get("compiled", False)),
        "tests_run": bool(override.get("tests_run", False)),
        "report_path": normalize_posix_path(report_path),
        "comments_path": normalize_posix_path(comments_path),
        "quick_context_path": normalize_posix_path(quick_ctx_path),
        "approval_action_invoked": approval_invoked,
        "requirement_path": normalize_posix_path(str(override.get("requirement_path") or req_prefetch.get("path") or "")),
        "requirement_sha256": str(override.get("requirement_sha256") or req_prefetch.get("requirement_sha256") or ""),
        "review_identity": review_identity,
        "snapshot_fingerprint": snapshot_fingerprint,
        "coverage_required": bool(override.get("coverage_required", True)),
        "coverage_complete": coverage_complete,
        "coverage_path": normalize_posix_path(coverage_path),
        "coverage_manifest_fingerprint": coverage_manifest_fingerprint,
        "reviewed_unit_ids": list(override.get("reviewed_unit_ids") or coverage.get("reviewed_unit_ids") or []),
        "remaining_unit_ids": list(override.get("remaining_unit_ids") or coverage.get("remaining_unit_ids") or []),
        "review_state": review_state,
        "findings_delivered": findings_delivered,
        "title": title,
    }
    if getattr(args, "awaiting_discussions_resolved", False) or outcome == "passed_waiting_discussions":
        record["awaiting_discussions_resolved"] = True
    if getattr(args, "discussion_activity_fingerprint", ""):
        record["reviewed_discussion_activity_fingerprint"] = str(args.discussion_activity_fingerprint).strip()
    if getattr(args, "resolved_comment_fingerprint", ""):
        record["reviewed_resolved_comment_fingerprint"] = str(args.resolved_comment_fingerprint).strip()
    for extra_key, extra_val in override.items():
        if extra_key not in record:
            record[extra_key] = extra_val
    return record


def _acquire_state_lock(lock_path: Path, timeout_seconds: float = 10.0) -> bool:
    """使用独占锁文件保护并发 worker 写入 reviewed_state.json，避免互相覆盖。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()}".encode("ascii"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            try:
                if lock_path.exists() and (time.time() - lock_path.stat().st_mtime) > 30:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            time.sleep(0.08)
        except OSError:
            return False
    return False


def atomic_upsert_record(state_path: Path, record: dict[str, Any]) -> int:
    """带文件锁原子读取并更新 reviewed_state.json，替换同 version_key 的旧未完成/同版记录。"""
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    locked = _acquire_state_lock(lock_path)
    try:
        return _atomic_upsert_record_unlocked(state_path, record)
    finally:
        if locked:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_upsert_record_unlocked(state_path: Path, record: dict[str, Any]) -> int:
    """原子读取并更新 reviewed_state.json，替换同 version_key 的旧未完成/同版记录。"""
    state: dict[str, Any] = {"records": [], "attempts": []}
    if state_path.exists():
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            state = loaded
    records = state.get("records")
    if not isinstance(records, list):
        records = []

    new_iid = int(record["iid"])
    new_project = str(record.get("project") or "group/your-repo")
    new_head = str(record.get("head_sha") or "")
    new_vk = str((record.get("review_identity") or {}).get("version_key") or "")

    filtered: list[Any] = []
    replaced = 0
    prev_recovery_rounds = 0
    for item in records:
        if not isinstance(item, dict):
            filtered.append(item)
            continue
        same_mr = int(item.get("iid") or -1) == new_iid and str(item.get("project") or "group/your-repo") == new_project
        if not same_mr:
            filtered.append(item)
            continue
        item_vk = str((item.get("review_identity") or {}).get("version_key") or "")
        same_version = (new_vk and item_vk == new_vk) or (not new_vk and not item_vk and str(item.get("head_sha") or "") == new_head)
        if same_version:
            replaced += 1
            try:
                prev_recovery_rounds = max(prev_recovery_rounds, int(item.get("incomplete_recovery_rounds") or 0))
            except (TypeError, ValueError):
                pass
            continue
        filtered.append(item)

    if str(record.get("review_state") or "") == "incomplete":
        record["incomplete_recovery_rounds"] = prev_recovery_rounds + 1
    else:
        record.setdefault("incomplete_recovery_rounds", 0)

    filtered.append(record)
    state["records"] = filtered

    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        os.replace(tmp_path, state_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return replaced


def cleanup_temp_files(record_json_path: str, report_path: str) -> list[str]:
    """清理传入的临时 record.tmp.json，避免遗留脏文件。"""
    cleaned: list[str] = []
    candidates: list[Path] = []
    if record_json_path:
        p = Path(record_json_path)
        if p.name.endswith(".tmp.json") or p.name == "record.tmp.json":
            candidates.append(p)
    if report_path:
        sibling_tmp = Path(report_path).parent / "record.tmp.json"
        if sibling_tmp not in candidates:
            candidates.append(sibling_tmp)
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            try:
                candidate.unlink()
                cleaned.append(str(candidate))
            except OSError:
                pass
    return cleaned


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="原子更新 MR 自动审查 reviewed_state.json 记录并清理临时文件")
    parser.add_argument("--state-file", default=str(DEFAULT_STATE_PATH), help="reviewed_state.json 路径")
    parser.add_argument("--quick-context", default="", help="mr-<iid>-quick-context.json 路径")
    parser.add_argument("--coverage", default="", help="mr-<iid>-coverage.json 路径")
    parser.add_argument("--report", default="", help="mr-<iid>-review.md 路径")
    parser.add_argument("--comments", default="", help="mr-<iid>-comments.json 路径")
    parser.add_argument("--outcome", default="", help="审查结论枚举值")
    parser.add_argument("--review-state", default="", help="completed | incomplete | skipped")
    parser.add_argument("--line-comments-added", type=int, default=None, help="本次新增行评论数")
    parser.add_argument("--line-comments-skipped", type=int, default=None, help="跳过的行评论数")
    parser.add_argument("--line-comments-failed", type=int, default=None, help="失败的行评论数")
    parser.add_argument("--summary-comments-added", type=int, default=None, help="新增总结评论数")
    parser.add_argument("--approved", action="store_true", help="是否已批准")
    parser.add_argument("--approval-action-invoked", action="store_true", help="是否已调用批准脚本")
    parser.add_argument("--dingtalk-notified", action="store_true", help="是否已成功发送钉钉通知")
    parser.add_argument("--awaiting-discussions-resolved", action="store_true", help="无中高风险但尚有未解决讨论，待全解决后自动补批")
    parser.add_argument("--discussion-activity-fingerprint", default="", help="本轮已核验消费的讨论活动指纹")
    parser.add_argument("--resolved-comment-fingerprint", default="", help="本轮已核验消费的已解决评论指纹")
    parser.add_argument("--record-json", default="", help="可选的自定义/覆盖记录 JSON（如 record.tmp.json，写入后自动清理）")
    args = parser.parse_args()

    try:
        record = build_record(args)
        replaced = atomic_upsert_record(Path(args.state_file), record)
        cleaned = cleanup_temp_files(args.record_json, record.get("report_path", ""))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "iid": record["iid"],
                "head_sha": record["head_sha"],
                "outcome": record["outcome"],
                "review_state": record["review_state"],
                "replaced_previous_same_version": replaced,
                "cleaned_temp_files": cleaned,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
