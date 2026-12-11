#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动模型前的候选 MR 实时资格复核（runner 侧 A1 优化）。

背景
----
外层预筛（``get_pending_mr_review_candidates.py`` -> ``_filter_opened_mrs.py``）
与模型实际启动之间存在时间差。预筛判定为候选的 MR，可能在模型启动前被审批通过、
或被作者/评审人补上未解决讨论，此时模型再去审查属于白跑。

实测 2026-10-09 14:26 轮 MR !41356：预筛产物生成于 14:26:31（当时
``approved_by=[]``、无未解决讨论），14:29:59 新增未解决行评论、14:32:00 审批通过，
模型醒来后做了 30 次工具调用、耗时 457 秒才判定「跳过」，整轮预算被浪费。

本脚本在 runner 里、**启动模型之前**再跑一次实时资格复核：
- 命中「当前 head 已完整审查」或「存在未解决可解决讨论主题」的候选直接从本轮剔除；
- 复核失败（网络/接口异常）时保守处理，视为仍然合格，交给模型自己判断，避免漏审。

只读 GitLab API，不拉 diff、不写任何产物、不修改 MR、不发通知。

使用方式::

    python -X utf8 recheck_candidate_eligibility.py --iids 41356,41316
"""

from __future__ import annotations

import argparse
import configparser
import importlib.util
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

# 与 _filter_opened_mrs.py 共用同一份筛选逻辑与常量，避免两处判定口径漂移。
RUNTIME_DIR = Path(r"C:/ai_work/your-repo/mr-auto-review")
FILTER_SCRIPT = RUNTIME_DIR / "_filter_opened_mrs.py"
CONFIG_PATH = Path(r"C:/Users/your-user/.codex/skills/gitlab-mr-review/config.ini")


def configure_utf8() -> None:
    """保证 Windows 控制台下中文与 JSON 输出不乱码。"""
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def load_filter_module() -> Any:
    """按文件路径加载筛选模块，复用其审批/讨论读取与并发会话实现。

    该模块的 ``main()`` 有 ``if __name__ == "__main__"`` 保护，导入不会触发巡检。
    """
    if not FILTER_SCRIPT.exists():
        raise FileNotFoundError(f"缺少候选筛选脚本：{FILTER_SCRIPT}")
    spec = importlib.util.spec_from_file_location("_filter_opened_mrs", FILTER_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载筛选模块：{FILTER_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="候选 MR 启动前实时资格复核")
    parser.add_argument(
        "--iids",
        required=True,
        help="逗号分隔的候选 MR IID，例如 41356,41316",
    )
    return parser.parse_args()


def parse_iids(raw: str) -> list[int]:
    """把逗号分隔的 IID 字符串解析成去重后的整数列表，非法值直接忽略。"""
    result: list[int] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            iid = int(token)
        except ValueError:
            continue
        if iid > 0 and iid not in result:
            result.append(iid)
    return result


def fetch_current_review_refs(fmod: Any, session: Any, base_url: str, iid: int) -> dict[str, str]:
    project = fmod.quote(fmod.PROJECT_PATH, safe="")
    url = f"{base_url}/api/v4/projects/{project}/merge_requests/{iid}"
    response = session.get(url, timeout=getattr(fmod, "REQUEST_TIMEOUT", 25))
    response.raise_for_status()
    payload = response.json() or {}
    refs = payload.get("diff_refs") or {}
    return {
        "head_sha": str(refs.get("head_sha") or payload.get("sha") or ""),
        "base_sha": str(refs.get("base_sha") or ""),
        "start_sha": str(refs.get("start_sha") or ""),
    }


def fetch_current_head_sha(fmod: Any, session: Any, base_url: str, iid: int) -> str:
    return fetch_current_review_refs(fmod, session, base_url, iid).get("head_sha", "")


def recheck_one(fmod: Any, headers: dict[str, str], base_url: str, iid: int) -> dict[str, Any]:
    """复核单个 MR 的实时资格，使用完整 review version 与预筛同口径。"""
    reasons: list[str] = []
    fetch_failed = False
    approval_summary: dict[str, Any] = {}
    discussion_summary: dict[str, Any] = {}
    followup_needed = False
    followup_reason = ""
    refs = {"head_sha": "", "base_sha": "", "start_sha": ""}
    review_key = ""
    identity_complete = False
    state = fmod.load_review_state()
    seen_reviews = fmod.load_seen_reviews(state)
    incomplete_review_keys = fmod.load_incomplete_review_keys(state)
    latest_records = fmod.load_latest_review_record(state)
    completed_records = [
        record
        for record in (state.get("records") or [])
        if isinstance(record, dict) and fmod.is_completed_review_record(record)
    ]
    already_reviewed_same_version = False

    try:
        session = fmod.get_thread_http_session(headers)
        refs = fetch_current_review_refs(fmod, session, base_url, iid)
        review_key = fmod.review_version_key(
            fmod.PROJECT_PATH,
            iid,
            refs.get("head_sha", ""),
            refs.get("base_sha", ""),
            refs.get("start_sha", ""),
        )
        identity_complete = bool(review_key)
        if not identity_complete:
            reasons.append("review_identity_incomplete")
        approval = fmod.fetch_approval_state(session, base_url, iid)
        approval_summary = {
            "approved_by": [u.get("name") for u in approval.get("approved_by") or []],
            "approvals_required": approval.get("approvals_required"),
            "approvals_left": approval.get("approvals_left"),
            "head_sha": refs.get("head_sha", ""),
        }
        already_reviewed_same_version = bool(identity_complete and review_key in seen_reviews)
    except Exception as exc:  # noqa: BLE001 - 任何读取异常都按保守放行处理
        fetch_failed = True
        approval_summary = {"error": str(exc)}
        approval = {}

    try:
        session = fmod.get_thread_http_session(headers)
        discussion = fmod.fetch_discussion_state(session, base_url, iid, refs.get("head_sha") or None)
        if hasattr(fmod, "apply_current_version_approval_evidence") and approval:
            fmod.apply_current_version_approval_evidence(
                session,
                base_url,
                iid,
                refs.get("head_sha", ""),
                approval,
                discussion,
                latest_records.get(review_key),
            )
            approval_summary["approved_for_current_head"] = bool(approval.get("approved_for_current_head"))
            if approval.get("current_head_approved_at"):
                approval_summary["current_head_approved_at"] = approval["current_head_approved_at"]
        human_disposition = fmod.current_version_human_disposition(latest_records.get(review_key), approval)
        if human_disposition:
            reasons.append(human_disposition)
        unresolved = discussion.get("unresolved_discussions") or []
        discussion_summary = {
            "unresolved_discussion_count": discussion.get("unresolved_discussion_count", 0),
            "unresolved_discussions": unresolved[:5],
            "head_sha": refs.get("head_sha", ""),
        }
        prior_records = [
            record
            for record in completed_records
            if fmod.record_version_key(record) == review_key
        ]
        followup_needed, followup_reason = fmod.review_followup_needed(
            latest_records.get(review_key),
            discussion,
            prior_records,
        )
        author_reply_followup = False
        author_reply_reason = ""
        if hasattr(fmod, "review_author_reply_followup_needed"):
            author_reply_followup, author_reply_reason = fmod.review_author_reply_followup_needed(
                latest_records.get(review_key),
                discussion,
                prior_records,
            )
            if author_reply_followup and not followup_reason:
                followup_reason = author_reply_reason or "recheck_after_author_reply"
        any_followup = bool(followup_needed or author_reply_followup)
        incomplete_review_recovery = review_key in incomplete_review_keys
        head_records = [
            record
            for record in (state.get("records") or [])
            if isinstance(record, dict) and fmod.record_version_key(record) == review_key
        ]
        head_records.sort(key=lambda item: str(item.get("reviewed_at") or ""))
        wait_reason = ""
        if hasattr(fmod, "incomplete_recovery_wait_reason"):
            wait_reason = fmod.incomplete_recovery_wait_reason(
                incomplete_review_recovery=incomplete_review_recovery,
                has_unresolved_discussions=bool(discussion.get("has_unresolved_discussions")),
                followup_needed=any_followup,
                discussion_state=discussion,
                head_records=head_records,
            )
        has_self_unresolved = bool(
            discussion.get("has_self_unresolved_discussions")
            if "has_self_unresolved_discussions" in discussion
            else discussion.get("has_unresolved_discussions")
        )
        external_only_unresolved = bool(
            discussion.get("has_unresolved_discussions")
            and not has_self_unresolved
            and not already_reviewed_same_version
        )
        # 与 _filter_opened_mrs.py 保持同口径：新 commit 产生未审查版本时，不被旧版本遗留的未解决讨论拦截。
        unreviewed_head_recheck = bool(
            discussion.get("has_unresolved_discussions")
            and not bool(discussion.get("fetch_failed"))
            and not already_reviewed_same_version
            and not incomplete_review_recovery
        )
        if wait_reason and not author_reply_followup:
            reasons.append(wait_reason)
        elif (
            discussion.get("has_unresolved_discussions")
            and not incomplete_review_recovery
            and not any_followup
            and not external_only_unresolved
            and not unreviewed_head_recheck
        ):
            reasons.append("unresolved_discussions")
        if already_reviewed_same_version and not any_followup:
            reasons.append("already_reviewed_same_version")
    except Exception as exc:  # noqa: BLE001
        fetch_failed = True
        discussion_summary = {"error": str(exc)}
        if approval:
            human_disposition = fmod.current_version_human_disposition(latest_records.get(review_key), approval)
            if human_disposition:
                reasons.append(human_disposition)
        if already_reviewed_same_version:
            reasons.append("already_reviewed_same_version")

    return {
        "iid": iid,
        "head_sha": refs.get("head_sha", ""),
        "base_sha": refs.get("base_sha", ""),
        "start_sha": refs.get("start_sha", ""),
        "review_version_key": review_key,
        "review_identity_complete": identity_complete,
        "eligible": not reasons,
        "reasons": list(dict.fromkeys(reasons)),
        "fetch_failed": fetch_failed,
        "approval": approval_summary,
        "discussion": discussion_summary,
        "followup_after_comments_resolved": followup_needed,
        "recheck_reason": followup_reason,
    }

def main() -> int:
    configure_utf8()
    args = parse_args()
    iids = parse_iids(args.iids)
    if not iids:
        print(json.dumps({"eligible_iids": [], "skipped": [], "fetch_failed_iids": []}, ensure_ascii=False))
        return 0

    try:
        fmod = load_filter_module()
    except Exception as exc:  # noqa: BLE001
        # 模块加载失败无法判定：保守放行全部候选，由调用方决定是否继续。
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "eligible_iids": iids,
                    "skipped": [],
                    "fetch_failed_iids": [],
                },
                ensure_ascii=False,
            )
        )
        return 0

    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    base_url = cfg.get("gitlab", "url").rstrip("/")
    headers = {"PRIVATE-TOKEN": cfg.get("gitlab", "token")}

    results: list[dict[str, Any]] = []
    worker_count = min(int(getattr(fmod, "MAX_HTTP_WORKERS", 8)), len(iids))
    with ThreadPoolExecutor(max_workers=max(1, worker_count)) as executor:
        for outcome in executor.map(lambda iid: recheck_one(fmod, headers, base_url, iid), iids):
            results.append(outcome)

    eligible_iids = [item["iid"] for item in results if item["eligible"]]
    skipped = [item for item in results if not item["eligible"]]
    fetch_failed_iids = [item["iid"] for item in results if item["fetch_failed"]]

    print(
        json.dumps(
            {
                "eligible_iids": eligible_iids,
                "skipped": skipped,
                "fetch_failed_iids": fetch_failed_iids,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
