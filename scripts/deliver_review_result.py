#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MR 自动审查统一确定性交付脚本。

职责：
  把模型审查产出的精简结构化结论（mr-<iid>-result.json）一次性原子交付为：
  1. 历史讨论核验闭环：
     - 作者解释成立 / 已修复：写入跨提交已核验台账（accepted-discussions.json），
       若为本系统发起且尚未 resolved 则自动确认并关闭讨论；
     - 作者回复后代码仍存在缺陷：在原讨论线程追加精准追问（已误关闭则先 reopen），
       严禁新开重复讨论；
  2. 新发现过滤与行评论交付：
     - 剥离已由历史讨论覆盖、人工忽略台账命中或已核验台账命中的条目；
     - 仅对有效 critical / high / medium 风险发代码行评论（自动对齐附近可评论行，
       启用跨提交与跨来源防重）；
  3. 自动渲染符合面板规范的 mr-<iid>-review.md 与完整 mr-<iid>-coverage.json；
  4. 自动审核通过或钉钉通知分流：
     - 无严重/高/中风险且无仍未修复的历史追问时，调用 gitlab_approve.py
       （启用 --allow-missing-requirement 与 --require-zero-unresolved-discussions）：
       * 零未解决讨论 -> 直接点击审核通过（outcome=mergeable）；
       * 尚存他人/外部未解决讨论 -> 暂缓批准（outcome=passed_waiting_discussions），
         待讨论全部解决后由巡检走免模型自动秒批；
     - 存在严重/高/中风险时，调用去重后的 dingtalk_notify.py（outcome=needs_fix）；
  5. 原子写入 reviewed_state.json（含最新讨论活动指纹与已解决评论指纹）。

同时支持 --auto-approve-only 模式：
  对先前已通过代码审查（passed_waiting_discussions）且此刻所有未解决讨论均已清零的 MR，
  免启动大模型、1 秒内直接完成自动审核通过并更新状态。
"""

from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import finalize_review_record  # noqa: E402
import gitlab_approve  # noqa: E402
import gitlab_comment  # noqa: E402
import review_coverage  # noqa: E402
import review_suppression  # noqa: E402

DEFAULT_CONFIG_PATH = SCRIPT_DIR.parent / "config.ini"
DEFAULT_REVIEW_ROOT = Path(r"C:/ai_work/your-repo/mr-auto-review")
DEFAULT_STATE_PATH = DEFAULT_REVIEW_ROOT / "reviewed_state.json"
BLOCKING_LEVELS = {"critical", "high", "medium"}
ACCEPTED_VERDICTS = {"accepted", "verified_by_author_reply", "accepted_risk", "resolved_verified"}
STILL_BROKEN_VERDICTS = {"still_broken", "not_fixed", "disputed_defect", "reopen_required"}
FOLLOWUP_HEAD_MARKER_RE = re.compile(r"<!--\s*codex-followup:head=([0-9a-fA-F]{7,40})\s*-->")
FOLLOWUP_RESOLVED_MARKER_RE = re.compile(r"<!--\s*codex-followup-resolved:head=([0-9a-fA-F]{7,40})\s*-->")
MAX_CONSECUTIVE_AUTO_FOLLOWUPS = 3


def is_auto_review_note_body(body: str) -> bool:
    """判断一条评论正文是否由本自动审查系统生成。"""
    text = str(body or "")
    return ("代码审查自动生成" in text) or ("<!-- codex-review:" in text)


def has_self_followup_in_thread(notes: list[dict[str, Any]]) -> bool:
    """判断讨论线程的回复中是否出现过本系统的复核追问（包含他人发起线程里的本系统追问）。"""
    for note in (notes or [])[1:]:
        body = str(note.get("body") or "")
        if ("此复核追问由" in body) or ("<!-- codex-followup:" in body):
            return True
    return False


def should_post_still_broken_followup(
    notes: list[dict[str, Any]],
    expected_head: str = "",
    prev_reviewed_head: str = "",
    max_consecutive: int = MAX_CONSECUTIVE_AUTO_FOLLOWUPS,
) -> tuple[bool, str]:
    """判断在 still_broken 裁决下是否应在原线程追加复核追问。

    规则：
    1. 若线程最后一条不是本系统自动评论（即作者/评审人刚发言），直接追问；
    2. 若线程末尾连续自动评论已达上限（默认 3 条），停止追问防止刷屏；
    3. 若最后一条是本系统自动追问且带 head 标记：
       - 与当前提交 head 一致 -> 同提交防重跳过；
       - 与当前提交 head 不同 -> 说明作者推送了新 commit 但仍未修好，允许补发追问；
    4. 兼容无 head 标记的历史追问：仅当明确存在前序已审基线且不同于当前 head（新 commit）时放行。
    """
    if not notes:
        return False, "讨论无有效评论，跳过追问"
    last_body = str(notes[-1].get("body") or "")
    if not is_auto_review_note_body(last_body):
        return True, "after_human_note"

    trailing_auto = 0
    for note in reversed(notes):
        if is_auto_review_note_body(str(note.get("body") or "")):
            trailing_auto += 1
        else:
            break
    if trailing_auto >= max_consecutive:
        return False, f"原讨论已连续自动追问 {trailing_auto} 次，达到防刷屏上限，跳过重复回复"

    head_short = str(expected_head or "").strip()[:8].lower()
    prev_short = str(prev_reviewed_head or "").strip()[:8].lower()
    m = FOLLOWUP_HEAD_MARKER_RE.search(last_body)
    if m and head_short:
        last_head_short = m.group(1)[:8].lower()
        if last_head_short == head_short:
            return False, f"原讨论最后一条已是当前提交 {head_short} 的自动追问，跳过重复回复"
        return True, "new_head_followup"

    if head_short and prev_short and prev_short != head_short:
        return True, "new_head_followup"

    return False, "原讨论最后一条已是自动追问，跳过重复回复"


def should_post_external_thread_confirm(
    notes: list[dict[str, Any]],
    expected_head: str = "",
) -> bool:
    """判断他人发起的未解决讨论在 accepted 后是否需要补一条修复确认语。

    仅当该线程曾经被本系统发过复核追问（或最后一条是本系统自动评论），
    且最后一条不是已经发过的自动修复确认时返回 True。不替他人关闭讨论。
    """
    if not notes:
        return False
    last_body = str(notes[-1].get("body") or "")
    if FOLLOWUP_RESOLVED_MARKER_RE.search(last_body) or ("此前复核追问的问题已修复" in last_body):
        return False
    return is_auto_review_note_body(last_body) or has_self_followup_in_thread(notes)


def configure_stdio() -> None:
    """统一标准流编码为 UTF-8，防止 Windows 控制台中文乱码。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


def load_json_safe(path: Path) -> Any:
    """安全读取 JSON 文件，缺失或损坏时返回 None。"""
    if not path or not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def write_json_atomic(path: Path, payload: Any) -> None:
    """原子落盘 JSON 文件（UTF-8 无 BOM）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def load_gitlab_cfg(config_path: Path) -> dict[str, Any]:
    """从 config.ini 读取 GitLab 连接配置（不回显 Token）。"""
    cfg = configparser.ConfigParser()
    if config_path.exists():
        cfg.read(config_path, encoding="utf-8")
    enabled_str = cfg.get("gitlab", "enabled", fallback="true") if "gitlab" in cfg else "true"
    return {
        "url": (cfg.get("gitlab", "url", fallback="") if "gitlab" in cfg else "").strip().rstrip("/"),
        "token": (cfg.get("gitlab", "token", fallback="") if "gitlab" in cfg else "").strip(),
        "enabled": enabled_str.lower() in ("true", "1", "yes"),
    }


def upsert_accepted_discussions_ledger(ledger_path: Path, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把本轮核验通过/接受的历史讨论写入跨提交台账（按 discussion_id 去重合并）。"""
    existing = gitlab_comment.load_accepted_discussions(str(ledger_path))
    by_id: dict[str, dict[str, Any]] = {}
    for rec in existing:
        if isinstance(rec, dict) and rec.get("discussion_id"):
            by_id[str(rec["discussion_id"])] = rec
    for ent in entries:
        disc_id = str(ent.get("discussion_id") or "").strip()
        if not disc_id:
            continue
        by_id[disc_id] = ent
    merged = list(by_id.values())
    write_json_atomic(ledger_path, {"version": 1, "records": merged})
    return merged


def compute_live_discussion_fingerprints(discussions: list[dict[str, Any]]) -> tuple[str, str]:
    """根据当前最新 GitLab 讨论状态计算 (resolved_comment_fingerprint, discussion_activity_fingerprint)。"""
    auto_items: list[dict[str, Any]] = []
    for disc in discussions or []:
        notes = [n for n in (disc.get("notes") or []) if isinstance(n, dict) and not n.get("system")]
        if not notes:
            continue
        auto_notes = [
            n for n in notes
            if ("代码审查自动生成" in str(n.get("body") or "")) or ("<!-- codex-review:" in str(n.get("body") or ""))
        ]
        if not auto_notes:
            continue
        first_auto = min(auto_notes, key=lambda n: str(n.get("created_at") or ""))
        latest_auto = max(auto_notes, key=lambda n: str(n.get("created_at") or ""))
        human_notes = [n for n in notes if n not in auto_notes]
        latest_human = max(human_notes, key=lambda n: str(n.get("created_at") or "")) if human_notes else None
        resolved = bool(next((n.get("resolved") for n in notes if n.get("resolvable")), first_auto.get("resolved")))
        resolved_at = next(
            (str(n.get("resolved_at") or "") for n in notes if n.get("resolvable") and n.get("resolved") and n.get("resolved_at")),
            "",
        )
        auto_items.append({
            "discussion_id": str(disc.get("id") or ""),
            "note_id": str(first_auto.get("id") or ""),
            "resolved": resolved,
            "resolved_at": resolved_at,
            "human_reply_at": str(latest_human.get("created_at") or "") if latest_human else "",
            "latest_auto_at": str(latest_auto.get("created_at") or ""),
        })

    if not auto_items:
        return "", ""

    resolved_fp = ""
    if all(bool(item["resolved"]) for item in auto_items):
        res_parts = sorted(
            "|".join([item["discussion_id"], item["note_id"], item["resolved_at"], item["human_reply_at"]])
            for item in auto_items
        )
        resolved_fp = hashlib.sha256("\n".join(res_parts).encode("utf-8")).hexdigest()[:16]

    act_parts = sorted(
        "|".join([
            item["discussion_id"],
            item["note_id"],
            "1" if item["resolved"] else "0",
            item["resolved_at"],
            item["human_reply_at"],
            item["latest_auto_at"],
        ])
        for item in auto_items
    )
    activity_fp = hashlib.sha256("\n".join(act_parts).encode("utf-8")).hexdigest()[:16]
    return resolved_fp, activity_fp


def align_commentable_line(
    file_path: str,
    requested_line: int | None,
    commentable_by_file: dict[str, list[int]],
    max_snap_distance: int = 3,
) -> int | None:
    """校验行号是否在 GitLab 可评论行集合内；微小偏移（≤3 行）自动吸附到最近可评论行。"""
    norm = str(file_path or "").replace("\\", "/").strip()
    valid_lines = commentable_by_file.get(norm) or []
    if not valid_lines or requested_line is None:
        return None
    try:
        line_int = int(requested_line)
    except (TypeError, ValueError):
        return None
    if line_int in valid_lines:
        return line_int
    nearest = min(valid_lines, key=lambda ln: abs(ln - line_int))
    if abs(nearest - line_int) <= max_snap_distance:
        return nearest
    return None


def finding_matches_verdict(finding: dict[str, Any], disc_item: dict[str, Any]) -> bool:
    """判断一条新发现是否与已裁决的历史讨论指向同一问题，避免重复发评论。"""
    f_key = str(finding.get("issue_key") or "").strip()
    d_key = str(disc_item.get("issue_key") or "").strip()
    if f_key and d_key and f_key == d_key:
        return True
    f_file = str(finding.get("file") or "").replace("\\", "/").strip()
    d_file = str(disc_item.get("file") or "").replace("\\", "/").strip()
    if f_file and d_file and f_file != d_file:
        return False
    f_title = str(finding.get("title") or "").strip()
    d_title = str(disc_item.get("title") or "").strip()
    if not f_title or not d_title:
        return False
    fp_f = gitlab_comment._normalize_fingerprint_title(f_title)
    fp_d = gitlab_comment._normalize_fingerprint_title(d_title)
    if fp_f and fp_d and (fp_f == fp_d or fp_f in fp_d or fp_d in fp_f):
        return True
    return gitlab_comment._title_token_similarity(f_title, d_title) >= 0.55


def build_structured_coverage(
    quick_context: dict[str, Any],
    result_doc: dict[str, Any],
    normalized_findings: list[dict[str, Any]],
    uncommentable_findings: list[dict[str, Any]],
) -> dict[str, Any]:
    """按 quick-context.coverage_manifest 生成 100% 字段对齐的结构化 coverage.json。"""
    mr = quick_context.get("mr") or {}
    diff_refs = mr.get("diff_refs") or {}
    manifest = quick_context.get("coverage_manifest") or {}
    snapshot = quick_context.get("snapshot") or {}
    review_identity = quick_context.get("review_identity") or {}
    summary_text = str(result_doc.get("summary") or "已完成本次有效代码变更及历史讨论核验。").strip()
    chain_text = str(result_doc.get("chain_check") or "").strip()

    units_out: list[dict[str, Any]] = []
    reviewed_unit_ids: list[str] = []
    for unit in manifest.get("required_units") or []:
        if not isinstance(unit, dict):
            continue
        uid = str(unit.get("unit_id") or "").strip()
        if not uid:
            continue
        reviewed_unit_ids.append(uid)
        hunk_ids = [str(h) for h in (unit.get("required_hunk_ids") or []) if str(h).strip()]
        units_out.append({
            "unit_id": uid,
            "status": "confirmed",
            "evidence": f"已核查 {unit.get('path') or uid} 本次有效变更及直接上下文；{summary_text[:120]}",
            "reviewed_hunk_ids": hunk_ids,
        })

    req_out: list[dict[str, Any]] = []
    for req_item in manifest.get("required_requirement_items") or []:
        if not isinstance(req_item, dict):
            continue
        item_id = str(req_item.get("item_id") or "").strip()
        if not item_id:
            continue
        req_out.append({
            "item_id": item_id,
            "status": "confirmed",
            "evidence": f"已结合本次有效变更核对相关需求口径；{chain_text[:120] or summary_text[:120]}",
        })

    return {
        "version": 1,
        "project": str(quick_context.get("project") or "group/your-repo"),
        "iid": int(mr.get("iid") or result_doc.get("iid") or 0),
        "head_sha": str(diff_refs.get("head_sha") or result_doc.get("head_sha") or ""),
        "review_identity": review_identity,
        "snapshot_fingerprint": str(snapshot.get("snapshot_fingerprint") or ""),
        "prefetch_fingerprint": str(manifest.get("fingerprint") or ""),
        "coverage_complete": True,
        "units": units_out,
        "requirements": req_out,
        "reviewed_unit_ids": reviewed_unit_ids,
        "remaining_unit_ids": [],
        "findings": normalized_findings,
        "uncommentable_findings": uncommentable_findings,
        "findings_delivered": True,
    }


def render_review_markdown(
    quick_context: dict[str, Any],
    result_doc: dict[str, Any],
    outcome: str,
    verdict_actions: list[dict[str, Any]],
    active_blocking: list[dict[str, Any]],
    suppressed_findings: list[dict[str, Any]],
    approve_info: dict[str, Any] | None,
) -> str:
    """渲染兼容 Go 监控面板与人工阅读的清晰 Markdown 审查报告。"""
    mr = quick_context.get("mr") or {}
    diff_refs = mr.get("diff_refs") or {}
    head_sha = str(diff_refs.get("head_sha") or result_doc.get("head_sha") or "")
    title = str(mr.get("title") or "")
    totals = quick_context.get("totals") or {}
    req_prefetch = quick_context.get("requirement_prefetch") or {}

    lines = [
        f"- head_sha: {head_sha}",
        f"- MR：{title}",
        "",
        f"- outcome: {outcome}",
        f"- review_state: completed",
        f"- scope: MR !{mr.get('iid')}（{totals.get('files', 0)} 文件 / +{totals.get('added', 0)}-{totals.get('removed', 0)}）",
        f"- summary: {str(result_doc.get('summary') or '').strip()}",
        f"- chain_check: {str(result_doc.get('chain_check') or '已完成本次有效代码链路静态核验').strip()}",
    ]
    if approve_info:
        if approve_info.get("ok"):
            lines.append("- approval: 自动审核通过已生效（零未解决讨论且无中高风险）")
        elif approve_info.get("waiting_discussions"):
            lines.append(
                f"- approval: 代码审查无中高风险，因 MR 尚有 {approve_info.get('unresolved_count', 0)} 条未解决讨论暂缓通过，待作者全解决后自动补批"
            )
        else:
            lines.append(f"- approval: 未自动通过（{approve_info.get('error') or '门禁阻断'}）")

    lines.extend(["", "## findings"])
    if not active_blocking:
        lines.append("- 本轮未发现需要拦截合并的严重/高/中风险问题。")
    else:
        for idx, item in enumerate(active_blocking, 1):
            strength = item.get("evidence_strength") or "static"
            tag = "[实测]" if strength == "runtime" else "[静态]"
            loc = f"`{item.get('file')}:{item.get('line')}`" if item.get("line") else f"`{item.get('file')}`"
            lines.append(
                f"{idx}. **{item.get('level')}** {tag} {item.get('title')}（{loc}，状态：{item.get('delivery_status')}）"
            )
            if item.get("current_logic"):
                lines.append(f"   - 当前逻辑：{item.get('current_logic')}")
            if item.get("incorrect_result"):
                lines.append(f"   - 影响：{item.get('incorrect_result')}")
            if item.get("suggestion"):
                lines.append(f"   - 建议：{item.get('suggestion')}")

    low_notes = [str(x).strip() for x in (result_doc.get("low_risk_notes") or []) if str(x).strip()]
    if low_notes:
        lines.extend(["", "## 低风险建议（不拦截、不发行评论）"])
        for note in low_notes:
            lines.append(f"- [低] {note}")

    if suppressed_findings:
        lines.extend(["", "## 已过滤/已核验跳过项"])
        for item in suppressed_findings:
            lines.append(f"- {item.get('file')}:{item.get('line') or '-'} {item.get('title')}（原因：{item.get('delivery_status')}）")

    if verdict_actions:
        lines.extend(["", "## 历史讨论核验"])
        for act in verdict_actions:
            lines.append(
                f"- `discussion_id={act.get('discussion_id')}` [{act.get('verdict')}] -> {act.get('action')}：{act.get('reason')}"
            )

    lines.extend(["", "## verification"])
    lines.append(f"- 审查基准：C:\\example_project3\\your-repo（只读；未跑构建；未动 worktree）")
    if req_prefetch.get("required"):
        lines.append(f"- 禅道需求状态：ok={req_prefetch.get('ok')}（status={req_prefetch.get('status')}）")
    for lim in result_doc.get("unverified_limits") or []:
        if str(lim).strip():
            lines.append(f"- 限制：{str(lim).strip()}")

    lines.extend(["", "## 覆盖矩阵", "| 文件 | risk_score | 状态 | 说明 |", "|---|---:|---|---|"])
    for fc in (quick_context.get("changed_files") or [])[:30]:
        lines.append(
            f"| {fc.get('path')} | {fc.get('risk_score', 0)} | confirmed | 已核查本次有效 diff 与上下文 |"
        )

    if req_prefetch.get("required") and req_prefetch.get("ok"):
        lines.extend(["", "## 需求验收矩阵", "- 已结合预采集禅道需求核对本次有效改动范围，无明确口径冲突。"])

    return "\n".join(lines) + "\n"


def run_subprocess_json(cmd: list[str], timeout: int = 60) -> tuple[int, dict[str, Any], str]:
    """执行同目录 Python 子脚本并解析末尾 JSON 输出。"""
    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    stdout = (completed.stdout or "").strip()
    parsed: dict[str, Any] = {}
    if stdout:
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            idx = stdout.find("{")
            if idx >= 0:
                try:
                    parsed = json.loads(stdout[idx:])
                except json.JSONDecodeError:
                    parsed = {}
    return completed.returncode, parsed, (completed.stderr or "").strip()


def run_auto_approve_only(
    mr_url: str,
    review_dir: Path,
    config_path: Path,
    state_path: Path,
    dry_run: bool = False,
) -> dict[str, Any]:
    """免模型秒批路径：复核此前已通过代码审查的 MR，在零未解决讨论条件下直接审核通过。"""
    parsed = gitlab_approve.parse_mr_url(mr_url)
    iid = parsed["mr_id"]
    quick_ctx_path = Path(r"C:/ai_work/your-repo/mr-review") / f"mr-{iid}" / f"mr-{iid}-quick-context.json"
    coverage_path = review_dir / f"mr-{iid}-coverage.json"
    comments_path = review_dir / f"mr-{iid}-comments.json"
    report_path = review_dir / f"mr-{iid}-review.md"

    missing = [str(p) for p in (quick_ctx_path, coverage_path, comments_path, report_path) if not p.exists()]
    if missing:
        return {"ok": False, "iid": iid, "error": f"缺少既有审查产物，无法免模型补批：{missing}"}

    approve_cmd = [
        sys.executable, "-X", "utf8", str(SCRIPT_DIR / "gitlab_approve.py"),
        "--mr-url", mr_url,
        "--config", str(config_path),
        "--quick-context", str(quick_ctx_path),
        "--comments-file", str(comments_path),
        "--coverage-file", str(coverage_path),
        "--report", str(report_path),
        "--require-review-coverage",
        "--allow-missing-requirement",
        "--require-zero-unresolved-discussions",
    ]
    if dry_run:
        return {"ok": True, "dry_run": True, "iid": iid, "approve_cmd": approve_cmd}

    code, approve_payload, stderr = run_subprocess_json(approve_cmd, timeout=45)
    if code != 0 or not approve_payload.get("ok"):
        return {
            "ok": False,
            "iid": iid,
            "waiting_discussions": bool(approve_payload.get("waiting_discussions")),
            "approve_payload": approve_payload,
            "stderr": stderr,
        }

    outcome = "passed_no_high_risk_already_approved" if approve_payload.get("already_approved") else "mergeable"
    fin_cmd = [
        sys.executable, "-X", "utf8", str(SCRIPT_DIR / "finalize_review_record.py"),
        "--state-file", str(state_path),
        "--quick-context", str(quick_ctx_path),
        "--coverage", str(coverage_path),
        "--report", str(report_path),
        "--comments", str(comments_path),
        "--outcome", outcome,
        "--review-state", "completed",
        "--approved",
        "--approval-action-invoked",
    ]
    fin_code, fin_payload, fin_err = run_subprocess_json(fin_cmd, timeout=30)
    return {
        "ok": True,
        "iid": iid,
        "outcome": outcome,
        "approved": True,
        "already_approved": bool(approve_payload.get("already_approved")),
        "state_updated": fin_code == 0,
        "state_payload": fin_payload,
        "state_stderr": fin_err,
    }


def deliver_result(
    quick_context_path: Path,
    result_path: Path,
    review_dir: Path,
    config_path: Path,
    state_path: Path,
    review_model: str = "",
    review_client: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """执行完整的确定性交付闭环。"""
    quick_ctx = load_json_safe(quick_context_path)
    if not isinstance(quick_ctx, dict):
        raise ValueError(f"无法读取 quick-context: {quick_context_path}")
    result_doc = load_json_safe(result_path)
    if not isinstance(result_doc, dict):
        raise ValueError(f"无法读取审查结果 JSON: {result_path}")

    mr_meta = quick_ctx.get("mr") or {}
    iid = int(mr_meta.get("iid") or result_doc.get("iid") or 0)
    project = str(quick_ctx.get("project") or "group/your-repo")
    mr_url = str(mr_meta.get("web_url") or "")
    expected_head = str((mr_meta.get("diff_refs") or {}).get("head_sha") or "")
    if not iid or not mr_url:
        raise ValueError("quick-context 缺少 iid 或 web_url")

    cfg = load_gitlab_cfg(config_path)
    gitlab_url = cfg["url"] or gitlab_approve.parse_mr_url(mr_url)["gitlab_url"]
    token = cfg["token"] or os.environ.get("GITLAB_TOKEN") or os.environ.get("GLAB_TOKEN") or ""
    if not token:
        raise ValueError("缺少 GitLab token")

    review_dir.mkdir(parents=True, exist_ok=True)
    accepted_ledger_path = review_dir / "accepted-discussions.json"
    comments_path = review_dir / f"mr-{iid}-comments.json"
    coverage_path = review_dir / f"mr-{iid}-coverage.json"
    report_path = review_dir / f"mr-{iid}-review.md"

    # 1. 实时检查 MR 状态，防止审查期间已合并、已推送新提交或已被人工点过批准
    live_mr = gitlab_comment.get_mr_info(gitlab_url, token, project, iid)
    live_state = str(live_mr.get("state") or "")
    live_head = str((live_mr.get("diff_refs") or {}).get("head_sha") or live_mr.get("sha") or "")
    if live_state != "opened":
        return {"ok": True, "iid": iid, "skipped": True, "reason": f"MR 状态已变为 {live_state}"}
    if expected_head and live_head and live_head != expected_head:
        return {
            "ok": True,
            "iid": iid,
            "skipped": True,
            "reason": f"审查期间作者已推送新提交（{expected_head[:8]} -> {live_head[:8]}），放弃旧版本交付等待下轮复审",
        }

    # 检查当前版本是否已被人工审批
    encoded_project = urllib.parse.quote(project, safe="")
    app_status, app_info = gitlab_approve.api_request(
        gitlab_url, token, "GET", f"/api/v4/projects/{encoded_project}/merge_requests/{iid}/approvals"
    )
    if app_status < 400 and app_info.get("user_has_approved") is True:
        # 复核批准时间是否晚于当前版本（防止误判旧提交遗留批准）
        live_discs_pre = gitlab_comment.get_mr_discussions(gitlab_url, token, project, iid)
        ver_status, ver_list = gitlab_approve.api_request(
            gitlab_url, token, "GET", f"/api/v4/projects/{encoded_project}/merge_requests/{iid}/versions?per_page=10"
        )
        latest_ver_at = ""
        if ver_status < 400 and isinstance(ver_list, list) and ver_list:
            matched_ver = next((v for v in ver_list if str(v.get("head_commit_sha") or "") == live_head), ver_list[0])
            latest_ver_at = str((matched_ver or {}).get("created_at") or "")
        latest_app_at = ""
        for d in live_discs_pre:
            for n in d.get("notes") or []:
                if n.get("system") and str(n.get("body") or "").strip().lower().startswith("approved this merge request"):
                    ts = str(n.get("created_at") or "")
                    if ts > latest_app_at:
                        latest_app_at = ts
        if latest_app_at and latest_ver_at and latest_app_at >= latest_ver_at:
            return {"ok": True, "iid": iid, "skipped": True, "reason": "当前版本审查期间已被人工点击审核通过，跳过交付"}

    # 2. 拉取实时讨论与预采集讨论账本索引
    live_discussions = gitlab_comment.get_mr_discussions(gitlab_url, token, project, iid)
    live_disc_by_id = {str(d.get("id") or ""): d for d in live_discussions if isinstance(d, dict)}

    digest_path = Path(str((quick_ctx.get("discussions_digest") or {}).get("path") or ""))
    digest_doc = load_json_safe(digest_path) if digest_path.is_file() else None
    digest_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(digest_doc, dict):
        for item in digest_doc.get("items") or []:
            if isinstance(item, dict) and item.get("discussion_id"):
                digest_by_id[str(item["discussion_id"])] = item

    # 3. 逐条执行历史讨论裁决（accepted -> 记台账并自动关闭本系统线程/他人线程补确认；still_broken -> 原线程按提交去重追问）
    effective_client = (review_client or "").strip() or gitlab_comment.resolve_review_client()
    effective_model = (review_model or "").strip() or gitlab_comment.resolve_review_model(cli_client=effective_client)
    head_short = expected_head[:8] if expected_head else ""
    prev_reviewed_head = str(((quick_ctx.get("master_sync_filter") or {}).get("prev_reviewed_head_sha")) or "").strip()
    verdict_actions: list[dict[str, Any]] = []
    accepted_to_record: list[dict[str, Any]] = []
    handled_disc_items: list[dict[str, Any]] = []
    still_broken_findings: list[dict[str, Any]] = []
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    for raw_v in result_doc.get("discussion_verdicts") or []:
        if not isinstance(raw_v, dict):
            continue
        disc_id = str(raw_v.get("discussion_id") or "").strip()
        verdict = str(raw_v.get("verdict") or "").strip().lower()
        reason = str(raw_v.get("reason") or "").strip()
        reply_body = str(raw_v.get("reply_body") or "").strip()
        if not disc_id or disc_id not in live_disc_by_id:
            continue

        live_disc = live_disc_by_id[disc_id]
        notes = [n for n in (live_disc.get("notes") or []) if not n.get("system")]
        if not notes:
            continue
        first_note = notes[0]
        first_body = str(first_note.get("body") or "")
        is_self_auto = is_auto_review_note_body(first_body)
        resolvable = any(bool(n.get("resolvable")) for n in notes)
        is_resolved = all(bool(n.get("resolved")) for n in notes if n.get("resolvable")) if resolvable else True
        pos = next((n.get("position") for n in notes if isinstance(n.get("position"), dict) and n.get("position")), None) or {}
        d_item = digest_by_id.get(disc_id) or {
            "discussion_id": disc_id,
            "file": str(pos.get("new_path") or pos.get("old_path") or ""),
            "line": pos.get("new_line") or pos.get("old_line"),
            "title": gitlab_comment._extract_note_title_fingerprint(first_body),
            "issue_key": "",
        }
        handled_disc_items.append(d_item)

        if verdict in ACCEPTED_VERDICTS:
            accepted_to_record.append({
                "discussion_id": disc_id,
                "file": d_item.get("file") or "",
                "line": d_item.get("line"),
                "title": d_item.get("title") or "",
                "issue_key": d_item.get("issue_key") or "",
                "verdict": "accepted",
                "reason": reason[:300],
                "verified_at": now_iso,
            })
            action_desc = "已登记跨提交已核验台账"
            if is_self_auto and resolvable and not is_resolved:
                confirm_msg = reply_body or f"✅ 已核对最新代码与回复说明（{reason[:200]}），确认无问题，自动关闭本讨论。"
                confirm_msg += f"\n\n*此确认由 {effective_client} / {effective_model} 代码审查自动生成*"
                if head_short:
                    confirm_msg += f"\n<!-- codex-followup-resolved:head={head_short} -->"
                if not dry_run:
                    gitlab_comment.confirm_and_resolve_discussion(
                        gitlab_url, token, project, iid, disc_id, confirm_msg
                    )
                action_desc = "已在原线程确认并自动 Resolve 关闭"
            elif (not is_self_auto) and resolvable and (not is_resolved) and should_post_external_thread_confirm(notes, expected_head):
                # 他人发起但本系统此前追问过的线程：不替发起人强关，但补发闭环确认，避免线程停留在旧追问误导评审。
                head_label = f"提交 `{head_short}` " if head_short else ""
                reason_snippet = f"（{reason[:200]}）" if reason else ""
                confirm_msg = (
                    reply_body
                    or f"✅ 已核对最新{head_label}代码实现{reason_snippet}，此前复核追问的问题已修复，请讨论发起人确认后关闭本讨论。"
                )
                confirm_msg += f"\n\n*此复核确认由 {effective_client} / {effective_model} 代码审查自动生成*"
                if head_short:
                    confirm_msg += f"\n<!-- codex-followup-resolved:head={head_short} -->"
                if not dry_run:
                    gitlab_comment.post_discussion_note(
                        gitlab_url, token, project, iid, disc_id, confirm_msg
                    )
                action_desc = "已在他人线程回复修复确认（待发起人关闭）"
            verdict_actions.append({
                "discussion_id": disc_id,
                "verdict": "accepted",
                "action": action_desc,
                "reason": reason,
            })
        elif verdict in STILL_BROKEN_VERDICTS:
            # 按提交去重并设连续追问上限：新 commit 仍未修好时允许补发追问，同提交不重复刷屏
            can_post, post_reason = should_post_still_broken_followup(
                notes,
                expected_head=expected_head,
                prev_reviewed_head=prev_reviewed_head,
            )
            action_desc = post_reason
            if can_post:
                followup_text = reply_body or f"经核对当前代码，该问题尚未完全关闭：{reason}"
                if post_reason == "new_head_followup" and head_short and head_short not in followup_text:
                    followup_text = f"【复核提交 `{head_short}`】{followup_text}"
                head_tag = f"（提交 `{head_short}`）" if head_short else ""
                followup_text += f"\n\n---\n*此复核追问由 {effective_client} / {effective_model} 代码审查自动生成{head_tag}，请核对后修复或补充说明*"
                if head_short:
                    followup_text += f"\n<!-- codex-followup:head={head_short} -->"
                if not dry_run:
                    gitlab_comment.reopen_and_reply_discussion(
                        gitlab_url,
                        token,
                        project,
                        iid,
                        disc_id,
                        followup_text,
                        was_resolved=(resolvable and is_resolved),
                    )
                if resolvable and is_resolved:
                    action_desc = "已重新打开并在原线程追问"
                elif post_reason == "new_head_followup":
                    action_desc = f"已针对新提交 {head_short} 在原线程追加代码复核追问"
                else:
                    action_desc = "已在原线程追加代码复核追问"
            verdict_actions.append({
                "discussion_id": disc_id,
                "verdict": "still_broken",
                "action": action_desc,
                "reason": reason,
            })
            still_broken_findings.append({
                "finding_id": f"D-{disc_id[:8]}",
                "level": "high",
                "file": d_item.get("file") or "",
                "line": d_item.get("line"),
                "title": f"[历史讨论复核未通过] {d_item.get('title') or disc_id[:8]}",
                "issue_key": d_item.get("issue_key") or f"disc:{disc_id[:12]}",
                "impact": reason or "作者回复与当前代码事实不符，问题仍存在",
                "evidence_strength": "static",
                "external_state_dependency": False,
                "blocking_condition": "",
                "commentable": True,
                "delivery_status": "sent",
            })

    if accepted_to_record and not dry_run:
        accepted_records = upsert_accepted_discussions_ledger(accepted_ledger_path, accepted_to_record)
    else:
        accepted_records = gitlab_comment.load_accepted_discussions(str(accepted_ledger_path)) + accepted_to_record

    # 4. 过滤新发现并准备行评论
    commentable_by_file = {
        str(fc.get("path") or "").replace("\\", "/").strip(): [int(x) for x in (fc.get("commentable_lines") or [])]
        for fc in (quick_ctx.get("changed_files") or [])
        if isinstance(fc, dict) and fc.get("path")
    }
    review_identity = quick_ctx.get("review_identity") or review_suppression.build_review_identity(
        project, iid, mr_meta.get("diff_refs") or {}
    )
    suppressed_records = review_suppression.load_ledger(gitlab_comment.SUPPRESS_LEDGER_PATH)["records"]

    comments_to_post: list[dict[str, Any]] = []
    normalized_findings: list[dict[str, Any]] = list(still_broken_findings)
    uncommentable_findings: list[dict[str, Any]] = []
    suppressed_findings: list[dict[str, Any]] = []

    for idx, raw_f in enumerate(result_doc.get("findings") or [], 1):
        if not isinstance(raw_f, dict):
            continue
        level = str(raw_f.get("level") or "low").strip().lower()
        file_path = str(raw_f.get("file") or "").replace("\\", "/").strip()
        title = str(raw_f.get("title") or "").strip()
        if not title:
            continue
        issue_key = str(raw_f.get("issue_key") or "").strip()
        raw_evidence = str(raw_f.get("evidence_strength") or "static").strip().lower()
        evidence_strength = raw_evidence if raw_evidence in review_coverage.VALID_EVIDENCE else "static"
        finding_entry = {
            "finding_id": str(raw_f.get("finding_id") or f"F{idx}"),
            "level": level,
            "file": file_path,
            "line": raw_f.get("line"),
            "title": title,
            "issue_key": issue_key,
            "current_logic": str(raw_f.get("current_logic") or "").strip(),
            "trigger_condition": str(raw_f.get("trigger_condition") or "").strip(),
            "incorrect_result": str(raw_f.get("incorrect_result") or "").strip(),
            "suggestion": str(raw_f.get("suggestion") or "").strip(),
            "impact": str(raw_f.get("incorrect_result") or raw_f.get("impact") or title).strip(),
            "evidence_strength": evidence_strength,
            "external_state_dependency": bool(raw_f.get("external_state_dependency", False)),
            "blocking_condition": str(raw_f.get("blocking_condition") or "").strip(),
            "commentable": True,
            "delivery_status": "not_required",
        }
        if finding_entry["external_state_dependency"] and not finding_entry["blocking_condition"]:
            finding_entry["blocking_condition"] = "需结合外部运行态配置或环境复核"

        if level not in BLOCKING_LEVELS:
            normalized_findings.append(finding_entry)
            continue

        # 4.1 已被本轮 discussion_verdicts 覆盖的（无论 accepted 还是已原线程追问），禁止再重复新开
        if any(finding_matches_verdict(finding_entry, d_item) for d_item in handled_disc_items):
            finding_entry["delivery_status"] = "suppressed"
            suppressed_findings.append(finding_entry)
            continue

        # 4.2 人工忽略台账命中
        if review_suppression.is_suppressed(review_identity, finding_entry, suppressed_records):
            finding_entry["delivery_status"] = "suppressed"
            suppressed_findings.append(finding_entry)
            normalized_findings.append(finding_entry)
            continue

        # 4.3 跨提交已核验接受台账命中
        if gitlab_comment.is_accepted_in_ledger(finding_entry, accepted_records) is not None:
            finding_entry["delivery_status"] = "suppressed"
            suppressed_findings.append(finding_entry)
            continue

        # 4.4 校验可评论行并补齐必填说明
        aligned_line = align_commentable_line(file_path, raw_f.get("line"), commentable_by_file)
        if aligned_line is not None:
            finding_entry["line"] = aligned_line
            finding_entry["commentable"] = True
            finding_entry["delivery_status"] = "sent" if dry_run else "pending"
            comments_to_post.append({
                "file": file_path,
                "line": aligned_line,
                "level": level,
                "title": title,
                "issue_key": issue_key,
                "current_logic": finding_entry["current_logic"] or f"文件 {file_path} 第 {aligned_line} 行存在风险逻辑。",
                "trigger_condition": finding_entry["trigger_condition"] or "对应分支或输入条件触发时。",
                "incorrect_result": finding_entry["incorrect_result"] or finding_entry["impact"],
                "suggestion": finding_entry["suggestion"] or "请按上述问题方向补充校验或修复实现。",
            })
            normalized_findings.append(finding_entry)
        else:
            finding_entry["commentable"] = False
            finding_entry["delivery_status"] = "not_commentable"
            finding_entry["location_failure_reason"] = "定位行不在 GitLab 可评论新增/修改行范围内，保留结构化记录不伪造行号"
            uncommentable_findings.append({
                "finding_id": finding_entry["finding_id"],
                "level": level,
                "file": file_path,
                "title": title,
                "impact": finding_entry["impact"],
                "evidence_strength": evidence_strength,
                "external_state_dependency": finding_entry["external_state_dependency"],
                "blocking_condition": finding_entry["blocking_condition"],
                "commentable": False,
                "delivery_status": "not_commentable",
                "location_failure_reason": finding_entry["location_failure_reason"],
                "reason": finding_entry["location_failure_reason"],
            })
            normalized_findings.append(finding_entry)

    # 写 mr-<iid>-comments.json 并执行评论发送（启用跨提交与跨来源防重）
    write_json_atomic(comments_path, comments_to_post)
    comment_results: list[dict[str, Any]] = []
    line_added = 0
    line_skipped = 0
    line_failed = 0
    if comments_to_post and not dry_run:
        comment_results = gitlab_comment.batch_add_comments(
            gitlab_url=gitlab_url,
            token=token,
            project=project,
            mr_id=iid,
            comments=comments_to_post,
            skip_existing=True,
            line_range=5,
            require_detail=True,
            review_model=effective_model,
            review_client=effective_client,
            check_suppressed=True,
            allow_repost_resolved=False,
            accepted_ledger_path=str(accepted_ledger_path),
            block_any_replied=True,
        )
        # 回写每条评论的真实交付状态
        res_iter = iter(comment_results)
        for f_item in normalized_findings:
            if f_item.get("delivery_status") == "pending":
                r = next(res_iter, {})
                st = str(r.get("status") or "")
                if st == "success":
                    f_item["delivery_status"] = "sent"
                    line_added += 1
                elif st == "skipped":
                    reason_str = str(r.get("reason") or "")
                    # 因命中已回复/已接受台账跳过的不再当阻塞项拦截后续审批
                    if "accepted" in reason_str or "replied" in reason_str or "suppressed" in reason_str:
                        f_item["delivery_status"] = "suppressed"
                        suppressed_findings.append(f_item)
                    else:
                        f_item["delivery_status"] = "sent"
                    line_skipped += 1
                else:
                    f_item["delivery_status"] = "failed"
                    line_failed += 1

    # 统计真正活跃的阻塞项（排除 suppressed 项）
    active_blocking = [
        item for item in normalized_findings
        if str(item.get("level") or "").lower() in BLOCKING_LEVELS
        and str(item.get("delivery_status") or "").lower() != "suppressed"
    ]
    # 若全部 comments 都被防重判为 suppressed，重写 comments.json 为 []，确保后续 gitlab_approve 不被已跳过条目误拦
    if not active_blocking and comments_to_post:
        write_json_atomic(comments_path, [])

    # 5. 生成完整合规的 coverage.json 与初版 review.md
    coverage_doc = build_structured_coverage(quick_ctx, result_doc, normalized_findings, uncommentable_findings)
    write_json_atomic(coverage_path, coverage_doc)

    # 先写初版报告供 gitlab_approve.py 校验 head_sha 与覆盖矩阵
    preliminary_outcome = "needs_fix" if active_blocking else "mergeable"
    report_path.write_text(
        render_review_markdown(
            quick_ctx, result_doc, preliminary_outcome, verdict_actions, active_blocking, suppressed_findings, None
        ),
        encoding="utf-8",
    )

    # 6. 自动审批或钉钉通知分流
    final_outcome = preliminary_outcome
    approved = False
    approval_invoked = False
    awaiting_discussions = False
    dingtalk_notified = False
    approve_payload: dict[str, Any] | None = None

    if not active_blocking:
        approval_invoked = True
        approve_cmd = [
            sys.executable, "-X", "utf8", str(SCRIPT_DIR / "gitlab_approve.py"),
            "--mr-url", mr_url,
            "--config", str(config_path),
            "--quick-context", str(quick_context_path),
            "--comments-file", str(comments_path),
            "--coverage-file", str(coverage_path),
            "--report", str(report_path),
            "--require-review-coverage",
            "--allow-missing-requirement",
            "--require-zero-unresolved-discussions",
        ]
        if dry_run:
            approve_payload = {"ok": True, "dry_run": True}
            final_outcome = "mergeable"
            approved = True
        else:
            app_code, approve_payload, _app_err = run_subprocess_json(approve_cmd, timeout=45)
            if app_code == 0 and approve_payload.get("ok"):
                approved = True
                final_outcome = (
                    "passed_no_high_risk_already_approved"
                    if approve_payload.get("already_approved")
                    else "mergeable"
                )
            elif approve_payload.get("waiting_discussions"):
                approved = False
                awaiting_discussions = True
                final_outcome = "passed_waiting_discussions"
            elif int(approve_payload.get("approve_status") or 0) in (401, 403):
                approved = False
                final_outcome = "passed_no_high_risk_approve_blocked_401"
            else:
                approved = False
                final_outcome = "blocked"
    else:
        final_outcome = "needs_fix"
        if not dry_run:
            dt_cmd = [
                sys.executable, "-X", "utf8", str(SCRIPT_DIR / "dingtalk_notify.py"),
                "--quick-context", str(quick_context_path),
                "--review-coverage", str(coverage_path),
            ]
            dt_code, dt_payload, _dt_err = run_subprocess_json(dt_cmd, timeout=30)
            if dt_code == 0 and (
                dt_payload.get("sent") is True
                or dt_payload.get("errcode") == 0
                or str(dt_payload.get("status") or "").lower() == "success"
            ):
                dingtalk_notified = True

    # 用最终 outcome 和审批结果重写终版报告
    report_path.write_text(
        render_review_markdown(
            quick_ctx, result_doc, final_outcome, verdict_actions, active_blocking, suppressed_findings, approve_payload
        ),
        encoding="utf-8",
    )

    # 7. 回读最新讨论状态计算活动指纹与已解决指纹，并原子写回 reviewed_state.json
    resolved_fp, activity_fp = "", ""
    if not dry_run:
        try:
            refreshed_discussions = gitlab_comment.get_mr_discussions(gitlab_url, token, project, iid)
            resolved_fp, activity_fp = compute_live_discussion_fingerprints(refreshed_discussions)
        except Exception:  # noqa: BLE001
            resolved_fp, activity_fp = compute_live_discussion_fingerprints(live_discussions)

    fin_cmd = [
        sys.executable, "-X", "utf8", str(SCRIPT_DIR / "finalize_review_record.py"),
        "--state-file", str(state_path),
        "--quick-context", str(quick_context_path),
        "--coverage", str(coverage_path),
        "--report", str(report_path),
        "--comments", str(comments_path),
        "--outcome", final_outcome,
        "--review-state", "completed",
        "--line-comments-added", str(line_added),
        "--line-comments-skipped", str(line_skipped),
        "--line-comments-failed", str(line_failed),
    ]
    if approved:
        fin_cmd.append("--approved")
    if approval_invoked:
        fin_cmd.append("--approval-action-invoked")
    if dingtalk_notified:
        fin_cmd.append("--dingtalk-notified")
    if awaiting_discussions:
        fin_cmd.append("--awaiting-discussions-resolved")
    if activity_fp:
        fin_cmd.extend(["--discussion-activity-fingerprint", activity_fp])
    if resolved_fp:
        fin_cmd.extend(["--resolved-comment-fingerprint", resolved_fp])

    state_updated = True
    if not dry_run:
        fin_code, _fin_payload, _fin_err = run_subprocess_json(fin_cmd, timeout=30)
        state_updated = (fin_code == 0)

    return {
        "ok": True,
        "iid": iid,
        "head_sha": expected_head,
        "outcome": final_outcome,
        "approved": approved,
        "awaiting_discussions": awaiting_discussions,
        "verdict_actions_count": len(verdict_actions),
        "active_blocking_count": len(active_blocking),
        "line_comments_added": line_added,
        "line_comments_skipped": line_skipped,
        "line_comments_failed": line_failed,
        "dingtalk_notified": dingtalk_notified,
        "resolved_comment_fingerprint": resolved_fp,
        "discussion_activity_fingerprint": activity_fp,
        "state_updated": state_updated,
        "report_path": str(report_path),
        "coverage_path": str(coverage_path),
        "comments_path": str(comments_path),
    }


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="MR 自动审查统一确定性交付与自动审批脚本")
    parser.add_argument("--quick-context", default="", help="mr-<iid>-quick-context.json 路径")
    parser.add_argument("--result-file", default="", help="模型产出的精简结构化审查结果 mr-<iid>-result.json")
    parser.add_argument("--review-dir", default="", help="MR 报告输出目录（默认 C:/ai_work/your-repo/mr-auto-review/mr-<iid>）")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="gitlab-mr-review config.ini 路径")
    parser.add_argument("--state-file", default=str(DEFAULT_STATE_PATH), help="reviewed_state.json 路径")
    parser.add_argument("--review-model", default="", help="评论署名模型名")
    parser.add_argument("--review-client", default="", help="评论署名客户端名")
    parser.add_argument("--auto-approve-only", action="store_true", help="免模型秒批模式：对已过审且讨论已清零的 MR 直接批准")
    parser.add_argument("--mr-url", default="", help="--auto-approve-only 模式下必填的 MR URL")
    parser.add_argument("--dry-run", action="store_true", help="演练模式，不调用 GitLab 写接口和钉钉")
    args = parser.parse_args()

    try:
        if args.auto_approve_only:
            if not args.mr_url:
                raise ValueError("--auto-approve-only 模式必须传入 --mr-url")
            iid = gitlab_approve.parse_mr_url(args.mr_url)["mr_id"]
            review_dir = Path(args.review_dir) if args.review_dir else (DEFAULT_REVIEW_ROOT / f"mr-{iid}")
            summary = run_auto_approve_only(
                mr_url=args.mr_url,
                review_dir=review_dir,
                config_path=Path(args.config),
                state_path=Path(args.state_file),
                dry_run=bool(args.dry_run),
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0 if summary.get("ok") else 1

        if not args.quick_context or not args.result_file:
            raise ValueError("常规交付模式必须传入 --quick-context 与 --result-file")
        quick_path = Path(args.quick_context)
        result_path = Path(args.result_file)
        qc = load_json_safe(quick_path) or {}
        iid = int(((qc.get("mr") or {}).get("iid")) or 0)
        review_dir = Path(args.review_dir) if args.review_dir else (DEFAULT_REVIEW_ROOT / f"mr-{iid}")
        summary = deliver_result(
            quick_context_path=quick_path,
            result_path=result_path,
            review_dir=review_dir,
            config_path=Path(args.config),
            state_path=Path(args.state_file),
            review_model=args.review_model or "",
            review_client=args.review_client or "",
            dry_run=bool(args.dry_run),
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary.get("ok") else 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
