#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitLab MR 批准脚本

在用户明确同意后，通过 GitLab API 批准指定 MR。

使用方式:
    python scripts/gitlab_approve.py --mr-url "https://gitlab.example.com/group/your-repo/-/merge_requests/36408"
"""

import argparse
import configparser
import json
import os
import re
import sys
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

import review_coverage


def configure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


configure_stdio()

DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config.ini",
)
DEFAULT_REVIEW_CACHE_ROOT = Path(r"C:\ai_work\your-repo\mr-review")
BLOCKING_LEVELS = {"critical", "high", "medium"}


def load_config(config_path: str) -> dict:
    config = configparser.ConfigParser()
    config.read(config_path, encoding="utf-8")
    if "gitlab" not in config:
        return {"gitlab_url": None, "token": None, "enabled": True}
    enabled_str = config.get("gitlab", "enabled", fallback="true")
    return {
        "gitlab_url": config.get("gitlab", "url", fallback=None),
        "token": config.get("gitlab", "token", fallback=None),
        "enabled": enabled_str.lower() in ("true", "1", "yes"),
    }


def parse_mr_url(mr_url: str) -> dict:
    pattern = r"(https?://[^/]+)/(.+)/-/merge_requests/(\d+)"
    match = re.match(pattern, mr_url)
    if not match:
        raise ValueError(f"无效的 MR URL: {mr_url}")
    return {
        "gitlab_url": match.group(1),
        "project": match.group(2),
        "mr_id": int(match.group(3)),
    }


def api_request(gitlab_url: str, token: str, method: str, path: str, data: dict | None = None) -> tuple[int, dict]:
    url = f"{gitlab_url.rstrip('/')}{path}"
    body = None if data is None else json.dumps(data).encode("utf-8")
    headers = {
        "PRIVATE-TOKEN": token,
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=30) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def load_review_artifacts(quick_context_path: str, comments_path: str) -> tuple[dict, list]:
    """读取自动审查产物；缺失时按空产物处理，由调用方决定是否阻断。"""
    quick_context = {}
    comments = []
    if quick_context_path and os.path.exists(quick_context_path):
        try:
            with open(quick_context_path, "r", encoding="utf-8") as handle:
                quick_context = json.load(handle)
        except (OSError, json.JSONDecodeError):
            quick_context = {}
    if comments_path and os.path.exists(comments_path):
        try:
            with open(comments_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if isinstance(payload, dict):
                payload = payload.get("comments", [])
            if isinstance(payload, list):
                comments = payload
        except (OSError, json.JSONDecodeError):
            comments = []
    return quick_context, comments


def load_report_text(report_path: str) -> str:
    if not report_path or not os.path.exists(report_path):
        return ""
    try:
        with open(report_path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def extract_report_head_sha(report_text: str) -> str:
    match = re.search(r"(?im)^\s*-\s*head_sha\s*[:：]\s*`?([0-9a-f]{7,64})", report_text or "")
    return match.group(1) if match else ""


def validate_requirement_gate(
    quick_context: dict,
    report_text: str,
    allow_missing_requirement: bool = False,
) -> list[str]:
    """校验 task/bug 需求预采集和需求验收矩阵；显式放行缺失/异常需求时不再阻断自动批准。"""
    if allow_missing_requirement:
        return []
    blockers: list[str] = []
    ids = quick_context.get("ids") or {}
    expected_ids = {("task", str(item)) for item in (ids.get("task_ids") or [])}
    expected_ids.update({("bug", str(item)) for item in (ids.get("bug_ids") or [])})
    prefetch = quick_context.get("requirement_prefetch") or {}
    if expected_ids:
        if not prefetch.get("required"):
            blockers.append("存在 task/bug 编号但缺少需求预采集状态")
        if not prefetch.get("ok"):
            blockers.append(
                "task/bug 需求预采集失败：" + str(prefetch.get("error") or prefetch.get("status") or "unknown")
            )
        requirement_path = str(prefetch.get("path") or "")
        if not requirement_path or not os.path.exists(requirement_path):
            blockers.append("缺少 task/bug 需求预采集文件")
        else:
            try:
                with open(requirement_path, "r", encoding="utf-8") as handle:
                    requirement_doc = json.load(handle)
            except (OSError, json.JSONDecodeError) as exc:
                blockers.append(f"需求预采集文件不可读：{type(exc).__name__}: {exc}")
                requirement_doc = {}
            document_prefetch = (requirement_doc or {}).get("prefetch") or {}
            if document_prefetch.get("requirement_sha256") != prefetch.get("requirement_sha256"):
                blockers.append("需求预采集文件校验值不一致")
            found_ids = {("task", str(item)) for item in (document_prefetch.get("task_ids") or [])}
            found_ids.update({("bug", str(item)) for item in (document_prefetch.get("bug_ids") or [])})
            if found_ids != expected_ids:
                blockers.append("需求预采集编号与 quick-context 不一致")
        if not re.search(r"(?im)^(?:#+\s*)?需求验收矩阵", report_text or ""):
            blockers.append("task/bug MR 的报告缺少需求验收矩阵")

    if re.search(r"未读禅道|未读取禅道|未调用禅道|未获取到禅道|未获取禅道", report_text or ""):
        blockers.append("报告声明未读取禅道需求，禁止自动批准")
    return blockers


def _is_requirement_only_blocker(message: str) -> bool:
    """识别仅由禅道需求读取失败或无法拆分产生的门禁文案，便于按业务规则放行。"""
    text = str(message or "").lower()
    markers = (
        "需求预采集",
        "需求未拆分",
        "需求验收",
        "需求条目",
        "需求项",
        "需求无法可靠拆分",
        "required_requirement_items",
        "禅道",
        "requirement",
        "zentao",
    )
    return any(marker in text for marker in markers)


def approval_blockers(
    quick_context: dict,
    comments: list,
    report_text: str = "",
    mr_head_sha: str = "",
    coverage: dict | None = None,
    require_structured_coverage: bool = False,
    current_review_identity: dict | None = None,
    allow_missing_requirement: bool = False,
) -> list[str]:
    """审批前的硬门禁：完整性、覆盖范围和高风险问题都不能被报告自述掩盖。"""
    blockers: list[str] = []
    if current_review_identity is not None:
        if not review_coverage.review_identity_complete(current_review_identity):
            blockers.append("当前 MR 缺少完整 review identity（project/iid/head/base/start）")
        quick_identity = quick_context.get("review_identity") or {}
        if quick_identity.get("version_key") != current_review_identity.get("version_key"):
            blockers.append("quick-context review_identity 与当前 MR 完整 refs 不一致")
    if not quick_context:
        return ["缺少 quick-context，无法证明 diff 完整性和覆盖范围"]

    quick_head_sha = str(((quick_context.get("mr") or {}).get("diff_refs") or {}).get("head_sha") or "")
    if not quick_head_sha:
        blockers.append("quick-context 缺少当前 head_sha")
    elif mr_head_sha and quick_head_sha != mr_head_sha:
        blockers.append(f"quick-context head 与当前 MR head 不一致：{quick_head_sha} != {mr_head_sha}")
    if report_text:
        report_head_sha = extract_report_head_sha(report_text)
        if not quick_head_sha:
            pass
        elif not report_head_sha:
            blockers.append("报告缺少 head_sha，无法绑定当前版本")
        elif report_head_sha != quick_head_sha:
            blockers.append(f"报告 head_sha 与当前审查 head 不一致：{report_head_sha} != {quick_head_sha}")

    integrity = quick_context.get("prefetch_integrity") or {}
    if integrity.get("ok") is False:
        unavailable = integrity.get("diff_unavailable_files") or []
        blockers.append("diff 完整性失败，未恢复文件：" + ", ".join(unavailable[:10]))
    for file_ctx in quick_context.get("changed_files") or []:
        if file_ctx.get("diff_available") is False:
            blockers.append("diff 不可用：" + str(file_ctx.get("path") or ""))
        if file_ctx.get("high_risk_unreviewed") or file_ctx.get("reviewed") is False:
            blockers.append("高风险文件未覆盖：" + str(file_ctx.get("path") or ""))

    high_risk_paths = [
        str(item.get("path") or "")
        for item in quick_context.get("changed_files") or []
        if int(item.get("risk_score") or 0) >= 24 or item.get("diff_available") is False
    ]
    high_risk_paths = [path for path in high_risk_paths if path]

    if report_text:
        # 报告必须显式给出覆盖矩阵；只写“已读 signal.diff”不能证明高风险文件被审。
        has_coverage_section = bool(re.search(r"(?im)^(?:#+\s*)?(?:已审文件|覆盖矩阵|文件覆盖|reviewed files)", report_text))
        if high_risk_paths and not has_coverage_section:
            blockers.append("报告缺少高风险文件覆盖矩阵，无法证明已审")
        if high_risk_paths and re.search(r"未逐行审|未覆盖文件", report_text):
            # 只在“未覆盖”段落出现高风险文件时阻断，避免把普通说明误判。
            for path in high_risk_paths:
                tail = path.rsplit("/", 1)[-1]
                if path in report_text or tail in report_text:
                    blockers.append("报告声明高风险文件未覆盖：" + path)
    if require_structured_coverage:
        cov_blockers = review_coverage.validate_coverage_result(
            quick_context,
            coverage or {},
            mr_head_sha=mr_head_sha,
        )
        if allow_missing_requirement:
            cov_blockers = [msg for msg in cov_blockers if not _is_requirement_only_blocker(msg)]
        blockers.extend(cov_blockers)
    blockers.extend(
        validate_requirement_gate(
            quick_context,
            report_text,
            allow_missing_requirement=allow_missing_requirement,
        )
    )

    for comment in comments:
        level = str(comment.get("level") or "").lower()
        if level in BLOCKING_LEVELS:
            blockers.append(
                "存在未关闭的 {} 风险：{}".format(level, comment.get("title") or comment.get("file") or "")
            )
    return list(dict.fromkeys(blockers))


def summarize_approvals(approvals_info: dict) -> dict:
    """把 approvals 接口返回压成便于判断/展示的字段（字段缺失时给 None，不臆造）。"""
    approved_by = approvals_info.get("approved_by") or []
    return {
        "approved": approvals_info.get("approved"),
        "approved_by": [item.get("user", {}).get("username") for item in approved_by if isinstance(item, dict)],
        "approvals_required": approvals_info.get("approvals_required"),
        "approvals_left": approvals_info.get("approvals_left"),
        "user_has_approved": approvals_info.get("user_has_approved"),
        "user_can_approve": approvals_info.get("user_can_approve"),
    }


def fetch_unresolved_discussions(gitlab_url: str, token: str, mr_path: str) -> tuple[bool, list[dict], str]:
    """实时分页读取 MR 全量讨论，统计所有仍未解决的 resolvable 讨论（含同事与其他工具）。"""
    unresolved: list[dict] = []
    page = 1
    per_page = 100
    while True:
        status, payload = api_request(
            gitlab_url,
            token,
            "GET",
            f"{mr_path}/discussions?per_page={per_page}&page={page}",
        )
        if status >= 400:
            return False, [], f"GET discussions 返回 {status}: {payload}"
        if not isinstance(payload, list) or not payload:
            break
        for disc in payload:
            if not isinstance(disc, dict):
                continue
            notes = [n for n in (disc.get("notes") or []) if isinstance(n, dict) and not n.get("system")]
            resolvable_notes = [n for n in notes if n.get("resolvable")]
            if not resolvable_notes:
                continue
            if all(bool(n.get("resolved")) for n in resolvable_notes):
                continue
            first = resolvable_notes[0]
            pos = first.get("position") or {}
            first_line = str(first.get("body") or "").strip().splitlines()
            unresolved.append({
                "discussion_id": disc.get("id"),
                "author": (first.get("author") or {}).get("name") or (first.get("author") or {}).get("username"),
                "file": pos.get("new_path") or pos.get("old_path") or "",
                "line": pos.get("new_line") or pos.get("old_line"),
                "preview": first_line[0][:100] if first_line else "",
            })
        if len(payload) < per_page:
            break
        page += 1
    return True, unresolved, ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Approve a GitLab merge request.")
    parser.add_argument("--mr-url", required=True, help="GitLab MR URL")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="config.ini path")
    parser.add_argument("--gitlab-url", help="Override GitLab URL")
    parser.add_argument("--token", help="Override GitLab token")
    parser.add_argument(
        "--quick-context",
        default="",
        help="自动审查 quick-context JSON；自动轮次必须传入，用于检查 diff 完整性和覆盖范围",
    )
    parser.add_argument(
        "--comments-file",
        default="",
        help="自动审查评论候选 JSON；有严重/高/中风险时必须阻断审批",
    )
    parser.add_argument(
        "--report",
        default="",
        help="自动审查报告；会校验 head_sha、覆盖矩阵和需求验收矩阵",
    )
    parser.add_argument(
        "--coverage-file",
        default="",
        help="结构化覆盖结果 JSON；与 quick-context.coverage_manifest 逐项核对",
    )
    parser.add_argument(
        "--require-review-coverage",
        action="store_true",
        help="自动审查强制要求 quick-context/report/comments/coverage 齐全，并逐项校验覆盖与需求预采集",
    )
    parser.add_argument(
        "--allow-missing-requirement",
        action="store_true",
        help="允许无禅道编号或禅道接口异常时仅凭代码无中高风险自动审核通过",
    )
    parser.add_argument(
        "--require-zero-unresolved-discussions",
        action="store_true",
        help="批准前实时回读全量 GitLab 讨论；只要存在任何未解决讨论（含同事与其他AI）即阻断批准",
    )
    args = parser.parse_args()

    config = load_config(args.config)
    if not config.get("enabled", True):
        print(json.dumps({"ok": False, "error": "GitLab API 已在 config.ini 中禁用"}, ensure_ascii=False, indent=2))
        return 1

    parsed = parse_mr_url(args.mr_url)
    gitlab_url = (args.gitlab_url or config.get("gitlab_url") or parsed["gitlab_url"]).rstrip("/")
    token = args.token or config.get("token")
    if not token:
        print(json.dumps({"ok": False, "error": "缺少 GitLab token"}, ensure_ascii=False, indent=2))
        return 1

    encoded_project = urllib.parse.quote(parsed["project"], safe="")
    mr_path = f"/api/v4/projects/{encoded_project}/merge_requests/{parsed['mr_id']}"
    approve_path = f"{mr_path}/approve"
    # 读批准状态必须用 /approvals（GET）；/approve 只接受 POST，用 GET 访问会得到 401。
    approvals_path = f"{mr_path}/approvals"

    mr_status, mr_info = api_request(gitlab_url, token, "GET", mr_path)
    if mr_status >= 400:
        print(json.dumps({"ok": False, "step": "get_mr", "status": mr_status, "response": mr_info}, ensure_ascii=False, indent=2))
        return 1

    mr_block = {
        "iid": mr_info.get("iid"),
        "title": mr_info.get("title"),
        "sha": mr_info.get("sha"),
        "draft": bool(mr_info.get("draft") or mr_info.get("work_in_progress")),
        "state": mr_info.get("state"),
        "source_branch": mr_info.get("source_branch"),
        "target_branch": mr_info.get("target_branch"),
        "web_url": mr_info.get("web_url"),
    }
    current_review_identity = review_coverage.build_review_identity(
        parsed["project"],
        parsed["mr_id"],
        mr_info.get("diff_refs") or {},
    )
    if not review_coverage.review_identity_complete(current_review_identity):
        print(json.dumps({"ok": False, "blocked": True, "error": "当前 MR 缺少完整 diff refs，禁止批准", "review_identity": current_review_identity}, ensure_ascii=False, indent=2))
        return 1

    if str(mr_info.get("state") or "") != "opened" or bool(mr_info.get("draft") or mr_info.get("work_in_progress")):
        print(json.dumps({"ok": False, "blocked": True, "error": "MR 不是可批准的 opened 状态", "state": mr_info.get("state"), "draft": bool(mr_info.get("draft") or mr_info.get("work_in_progress"))}, ensure_ascii=False, indent=2))
        return 1

    # 自动审查必须带齐上下文和评论候选。人工确认后仍可显式传入空路径，
    # 但自动轮次调用方会把两条路径都带上，缺失或未恢复 diff 时在这里硬阻断。
    if args.require_review_coverage:
        missing_inputs = [
            name
            for name, value in (
                ("quick-context", args.quick_context),
                ("comments-file", args.comments_file),
                ("report", args.report),
                ("coverage-file", args.coverage_file),
            )
            if not value or not os.path.exists(value)
        ]
        if missing_inputs:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "blocked": True,
                        "error": "审批门禁未通过",
                        "blockers": ["缺少审查产物：" + ", ".join(missing_inputs)],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1

    if args.require_review_coverage or args.quick_context or args.comments_file or args.report or args.coverage_file:
        quick_context, comments = load_review_artifacts(args.quick_context, args.comments_file)
        report_text = load_report_text(args.report)
        coverage = {}
        if args.coverage_file and os.path.exists(args.coverage_file):
            try:
                with open(args.coverage_file, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                coverage = payload if isinstance(payload, dict) else {}
            except (OSError, json.JSONDecodeError):
                coverage = {}
        blockers = approval_blockers(
            quick_context,
            comments,
            report_text,
            mr_head_sha=str(mr_info.get("sha") or ""),
            coverage=coverage,
            require_structured_coverage=bool(args.require_review_coverage),
            current_review_identity=current_review_identity,
            allow_missing_requirement=bool(args.allow_missing_requirement),
        )
        if blockers:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "blocked": True,
                        "error": "审批门禁未通过",
                        "blockers": blockers,
                        "quick_context": args.quick_context,
                        "comments_file": args.comments_file,
                        "report": args.report,
                    "coverage_file": args.coverage_file,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1

    # 先查 approvals 再决定是否 POST（2026-10-14 修复）。
    # 根因：GitLab 对「当前用户已批准过该 MR」的重复 POST /approve 返回 401 Unauthorized，
    # 旧实现把 401 一律当成「token 无权限」，导致已批准的 MR 被误判成审批失败
    # （实测 MR !41530：reviewer_a 于 03:41 已批准，11:35 轮再 approve 得 401，
    # 报告写成「自动 approve 未生效」，模型为此排查 11 次调用并耗尽预算被强杀）。
    approvals_status, approvals_info = api_request(gitlab_url, token, "GET", approvals_path)
    approvals_summary = summarize_approvals(approvals_info) if approvals_status < 400 else None

    if approvals_status < 400 and approvals_info.get("user_has_approved") is True:
        # 当前 token 用户已批准：幂等成功，不再 POST（POST 只会拿到 401）。
        result = {
            "ok": True,
            "already_approved": True,
            "approve_status": approvals_status,
            "mr": mr_block,
            "response": approvals_summary,
            "note": "当前 token 用户已批准该 MR，无需重复批准（跳过 POST /approve）。",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    # 写操作前紧邻回读完整 refs；最终比较只能缩小竞态窗口，不能声明写接口原子绑定。
    fresh_mr_status, fresh_mr_info = api_request(gitlab_url, token, "GET", mr_path)
    if fresh_mr_status >= 400:
        print(json.dumps({"ok": False, "blocked": True, "error": "批准前回读 MR 失败", "status": fresh_mr_status, "response": fresh_mr_info}, ensure_ascii=False, indent=2))
        return 1
    fresh_review_identity = review_coverage.build_review_identity(
        parsed["project"],
        parsed["mr_id"],
        fresh_mr_info.get("diff_refs") or {},
    )
    if not review_coverage.review_identity_complete(fresh_review_identity):
        print(json.dumps({"ok": False, "blocked": True, "error": "批准前最新 MR 缺少完整 diff refs", "review_identity": fresh_review_identity}, ensure_ascii=False, indent=2))
        return 1
    if fresh_review_identity.get("version_key") != current_review_identity.get("version_key"):
        print(json.dumps({"ok": False, "blocked": True, "error": "批准前发现 MR 完整 diff refs 已变化，请重新审查", "expected_review_identity": current_review_identity, "current_review_identity": fresh_review_identity}, ensure_ascii=False, indent=2))
        return 1

    # 强制零未解决讨论硬门禁：只要 MR 上仍有任意未解决讨论（含其他同事或其他 AI），禁止自动通过。
    if args.require_zero_unresolved_discussions:
        disc_ok, unresolved_list, disc_err = fetch_unresolved_discussions(gitlab_url, token, mr_path)
        if not disc_ok:
            print(json.dumps({
                "ok": False,
                "blocked": True,
                "error": "批准前实时回读讨论失败，保守中止自动批准",
                "detail": disc_err,
            }, ensure_ascii=False, indent=2))
            return 1
        if unresolved_list:
            print(json.dumps({
                "ok": False,
                "blocked": True,
                "waiting_discussions": True,
                "error": "MR 仍存在未解决讨论，等待作者全部解决后再自动审核通过",
                "unresolved_count": len(unresolved_list),
                "unresolved_discussions": unresolved_list[:10],
                "blockers": [f"MR 仍存在 {len(unresolved_list)} 条未解决讨论，必须全部解决后才能审核通过"],
            }, ensure_ascii=False, indent=2))
            return 1

    approve_status, approve_info = api_request(gitlab_url, token, "POST", approve_path)
    ok = approve_status < 400

    # POST 返回 401/403 时不要直接下「无权限」结论：再读一次 approvals 复核。
    # 若此时 user_has_approved=true，说明批准实际已生效（或本就已批准），按成功处理；
    # 否则才是真正的认证/权限失败。
    if not ok and approve_status in (401, 403):
        recheck_status, recheck_info = api_request(gitlab_url, token, "GET", approvals_path)
        if recheck_status < 400 and recheck_info.get("user_has_approved") is True:
            ok = True
            result = {
                "ok": True,
                "already_approved": True,
                "approve_status": approve_status,
                "mr": mr_block,
                "response": summarize_approvals(recheck_info),
                "note": "POST /approve 返回 "
                + str(approve_status)
                + "，但复核 approvals 显示当前用户已批准，按成功处理（GitLab 对重复批准返回 401）。",
            }
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

    result = {
        "ok": ok,
        "already_approved": False,
        "approve_status": approve_status,
        "mr": mr_block,
        "response": {
            "approved": approve_info.get("approved"),
            "approved_by": approve_info.get("approved_by"),
            "approvals_required": approve_info.get("approvals_required"),
            "approvals_left": approve_info.get("approvals_left"),
            "user_has_approved": approve_info.get("user_has_approved"),
            "message": approve_info.get("message"),
        },
    }
    if not ok:
        result["raw_response"] = approve_info
        if approve_status in (401, 403):
            result["error_hint"] = (
                "approve 返回 "
                + str(approve_status)
                + "，且复核 approvals 未显示当前用户已批准：属于 token 权限不足或该 MR 不允许当前用户批准，"
                + "不是「已批准」，请人工确认。"
            )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
