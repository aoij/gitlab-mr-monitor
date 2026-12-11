#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容入口：统一转交给 dingtalk-notify 技能。

gitlab-mr-review 的历史调用方使用本路径发送 MR 审查通知；
实际机器人选择、配置读取和发送逻辑只保留一份，避免两套配置漂移。
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import runpy
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from review_coverage import BLOCKING_LEVELS
from review_suppression import comment_fingerprint, load_ledger, partition_findings, read_json

DINGTALK_LEDGER_PATH = Path(r"C:/ai_work/your-repo/mr-auto-review/dingtalk_notify_ledger.json")
LEDGER_RETENTION_DAYS = 30


def configure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


def blocking_findings_digest(project: str, iid: int, blocking: list[dict]) -> str:
    """对当前未忽略的阻塞级发现生成稳定集合摘要，用于同版本钉钉防重发。"""
    parts = sorted(
        "|".join([
            str(item.get("level") or "").lower(),
            str(item.get("issue_key") or "") or comment_fingerprint(
                project,
                iid,
                str(item.get("file") or ""),
                str(item.get("title") or ""),
            ),
        ])
        for item in blocking
    )
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def load_notify_ledger(ledger_path: Path = DINGTALK_LEDGER_PATH) -> dict:
    try:
        if ledger_path.exists():
            data = json.loads(ledger_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("records"), list):
                return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "records": []}


def already_notified_notice(version_key: str, findings_digest: str, ledger_path: Path = DINGTALK_LEDGER_PATH) -> bool:
    """判断同一版本下完全相同的一组阻断问题是否已成功推送过钉钉通知。"""
    if not version_key or not findings_digest:
        return False
    ledger = load_notify_ledger(ledger_path)
    return any(
        isinstance(item, dict)
        and str(item.get("version_key") or "") == version_key
        and str(item.get("findings_digest") or "") == findings_digest
        for item in ledger.get("records") or []
    )


def record_sent_notice(
    version_key: str,
    findings_digest: str,
    iid: int,
    head_sha: str,
    ledger_path: Path = DINGTALK_LEDGER_PATH,
) -> None:
    """原子记录成功发送的钉钉通知，并清理超过保留期的陈旧记录。"""
    ledger = load_notify_ledger(ledger_path)
    cutoff = datetime.now(timezone.utc) - timedelta(days=LEDGER_RETENTION_DAYS)
    kept: list[dict] = []
    for item in ledger.get("records") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("version_key") or "") == version_key and str(item.get("findings_digest") or "") == findings_digest:
            continue
        sent_at = str(item.get("sent_at") or "").strip()
        if sent_at:
            try:
                parsed = datetime.fromisoformat(sent_at.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                if parsed < cutoff:
                    continue
            except ValueError:
                pass
        kept.append(item)

    kept.append({
        "iid": int(iid),
        "head_sha": head_sha,
        "version_key": version_key,
        "findings_digest": findings_digest,
        "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    })
    ledger["records"] = kept
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ledger_path.with_name(f"{ledger_path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        os.replace(tmp_path, ledger_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _build_review_notice_with_meta(quick, coverage, records):
    identity = quick.get("review_identity") or {}
    if (coverage.get("review_identity") != identity
            or not coverage.get("snapshot_fingerprint")
            or coverage["snapshot_fingerprint"] != (quick.get("snapshot") or {}).get("snapshot_fingerprint")):
        raise ValueError("通知的覆盖结果不属于本次审查快照")
    active, _ignored = partition_findings(coverage, records)
    findings = {}
    rank = {"low": 1, "medium": 2, "high": 3, "critical": 4}
    for finding in active:
        key = finding.get("finding_id") or (finding.get("file"), finding.get("title"))
        if rank.get(finding.get("level"), 0) > rank.get(findings.get(key, {}).get("level"), 0):
            findings[key] = finding
    ordered = sorted(findings.values(), key=lambda item: rank[item["level"]], reverse=True)
    blocking = [finding for finding in ordered if finding["level"] in BLOCKING_LEVELS]
    if not blocking:
        return None
    mr = quick.get("mr") or {}
    levels = {"critical": "严重", "high": "高", "medium": "中", "low": "低"}
    counts = [f"{zh} {sum(item['level'] == level for item in ordered)}" for level, zh in levels.items()]
    title = f"MR !{identity['iid']} 代码审查：需修复"
    lines = [f"## {title}", f"- MR：{mr.get('title', '')}", f"- 链接：{mr.get('web_url', '')}",
             f"- 作者：{mr.get('author', '')}", f"- 分支：{mr.get('source_branch', '')} → {mr.get('target_branch', '')}",
             f"- head_sha：{identity['head_sha']}", "- 问题统计：" + " / ".join(counts), "", "### 主要问题"]
    for item in blocking[:5]:
        lines.append(f"- [{levels[item['level']]}] {item.get('title', '未命名发现')}")
    digest = blocking_findings_digest(str(identity.get("project") or ""), int(identity["iid"]), blocking)
    return title, "\n".join(lines), str(identity.get("version_key") or ""), digest, int(identity["iid"]), str(identity.get("head_sha") or "")


def build_review_notice(quick, coverage, records):
    notice = _build_review_notice_with_meta(quick, coverage, records)
    if notice is None:
        return None
    return notice[0], notice[1]


def main() -> None:
    structured = any(arg == "--review-coverage" or arg.startswith("--review-coverage=") for arg in sys.argv[1:])
    if os.environ.get("MR_REVIEW_STRUCTURED_NOTICE") == "1" and not structured:
        raise SystemExit("自动 MR 审查必须使用 --quick-context 和 --review-coverage，不能发送未筛选的正文。")
    dedup_meta = None
    if structured:
        parser = argparse.ArgumentParser(description="只通知当前快照尚未忽略的中高风险发现")
        parser.add_argument("--review-coverage", required=True)
        parser.add_argument("--quick-context", required=True)
        parser.add_argument("--dry-run", action="store_true")
        args = parser.parse_args()
        try:
            notice = _build_review_notice_with_meta(read_json(args.quick_context), read_json(args.review_coverage), load_ledger()["records"])
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        if notice is None:
            print("SKIP: 没有未忽略的中高风险发现，不发钉钉。")
            return
        title, content, version_key, findings_digest, iid, head_sha = notice
        if not args.dry_run and already_notified_notice(version_key, findings_digest):
            print("SKIP: 本版本同组中高风险问题已通知过钉钉，跳过重复推送。")
            return
        if not args.dry_run:
            dedup_meta = (version_key, findings_digest, iid, head_sha)
        sys.argv[1:] = ["--title", title, "--content", content, "--project", "your-repo"]
        if args.dry_run:
            sys.argv.append("--dry-run")
    codex_home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    target = os.path.join(codex_home, "skills", "dingtalk-notify", "scripts", "dingtalk_notify.py")
    if not os.path.isfile(target):
        print(f"Error: 未找到统一钉钉通知脚本: {target}", file=sys.stderr)
        raise SystemExit(1)
    if dedup_meta is None:
        runpy.run_path(target, run_name="__main__")
        return
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        runpy.run_path(target, run_name="__main__")
    captured = buf.getvalue()
    sys.stdout.write(captured)
    sys.stdout.flush()
    if "Status: Success" in captured and '"errcode": 0' in captured:
        record_sent_notice(*dedup_meta)


if __name__ == "__main__":
    configure_stdio()
    main()
