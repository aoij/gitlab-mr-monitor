"""Shared, version-scoped suppression policy for MR review outputs."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from review_coverage import build_review_identity, review_identity_complete

LEDGER_PATH = Path(r"C:/ai_work/your-repo/mr-auto-review/suppressed_comments.json")
ISSUE_KEY = re.compile(r"[A-Za-z0-9_.:#/-]{3,160}\Z")
COMMENT_MARKER = re.compile(r"<!-- mr-review-issue ([0-9a-f]{64}) ([A-Za-z0-9_.:#/-]{3,160}) -->")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def load_ledger(path=LEDGER_PATH):
    try:
        data = read_json(path)
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "records": []}


def normalize_title(title):
    return re.sub(r"[\s`*_\-—:：,，。.、()（）\[\]【】/\\|]+", "", title or "")


def comment_fingerprint(project, iid, file_path, title):
    raw = "|".join((project, str(iid), file_path or "", normalize_title(title)))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def version_hash(identity):
    if (not review_identity_complete(identity)
            or identity.get("version_key") != build_review_identity(identity["project"], identity["iid"], identity)["version_key"]):
        return ""
    return hashlib.sha256(identity["version_key"].encode("utf-8")).hexdigest()


def marker_for(identity, finding):
    version = version_hash(identity)
    key = str(finding.get("issue_key") or "")
    if version and ISSUE_KEY.fullmatch(key):
        return f"\n<!-- mr-review-issue {version} {key} -->"
    return ""


def is_suppressed(identity, finding, records):
    digest = version_hash(identity)
    if not digest:
        return False
    project, iid = identity["project"], identity["iid"]
    path = str(finding.get("file") or finding.get("path") or "")
    level = str(finding.get("level") or "").lower()
    title = str(finding.get("title") or "")
    key = str(finding.get("issue_key") or "")
    if not path:
        return False
    for record in records:
        if not isinstance(record, dict) or record.get("project") != project or str(record.get("iid")) != str(iid):
            continue
        if record.get("file") != path:
            continue
        if record.get("level") and str(record["level"]).lower() != level:
            continue
        if record.get("review_version_hash"):
            if record["review_version_hash"] != digest:
                continue
            if record.get("issue_key"):
                if ISSUE_KEY.fullmatch(key) and record["issue_key"] == key:
                    return True
                # 同一个标题不足以把两个不同的稳定标识合并。
                continue
        # 老台账没有版本和问题键，不用相似标题或行号猜测。兼容原有精确指纹。
        if title and normalize_title(title) == normalize_title(str(record.get("title") or "")):
            return True
    return False


def partition_findings(coverage, records):
    identity = coverage.get("review_identity") or {}
    if not version_hash(identity) or any(
        str(coverage.get(field)) != str(identity.get(field)) for field in ("project", "iid", "head_sha")
    ):
        raise ValueError("coverage 缺少一致的完整审查版本")
    active, ignored = [], []
    for name in ("findings", "uncommentable_findings"):
        for finding in coverage.get(name) or []:
            (ignored if is_suppressed(identity, finding, records) else active).append(finding)
    return active, ignored


def filter_report(report, active, ignored, head_sha):
    if not ignored or not re.search(rf"(?im)^-\s*head_sha\s*[:：]\s*`?{re.escape(head_sha)}`?\s*$", report):
        return report
    section = re.search(r"(?ims)^(#{1,6})[ \t]+findings[ \t]*\r?\n.*?(?=^#{1,6}[ \t]+|\Z)", report)
    if section is None:
        return report
    lines = ["## findings", ""]
    if active:
        for item in active:
            lines.append(f"- [{item.get('evidence_strength', 'static')}][{item.get('level', '?')}] "
                         f"{item.get('title', '未命名发现')}：{item.get('impact', '')}")
    else:
        lines.append("没有未忽略的发现。")
    lines.extend(("", f"本轮另有 {len(ignored)} 条人工已忽略发现，不计入待处理问题。", "", ""))
    updated = report[:section.start()] + "\n".join(lines) + report[section.end():]
    if not any(item.get("level") in {"critical", "high", "medium"} for item in active):
        # 不升格为通过，批准门禁和实际批准动作完全不变。
        updated = re.sub(r"(?im)^(-[ \t]*outcome[ \t]*[:：][ \t]*)needs_fix[ \t]*\r?$", r"\g<1>blocked", updated)
    return updated


def main():
    parser = argparse.ArgumentParser(description="按人工忽略台账筛选报告发现，不批准或发送消息")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--coverage")
    source.add_argument("--quick-context", help="审查前只读列出当前 MR 的已忽略问题")
    parser.add_argument("--report", help="可选：过滤本轮报告的标准 findings 区块")
    parser.add_argument("--expected-version-key")
    parser.add_argument("--expected-snapshot-fingerprint")
    parser.add_argument("--started-at")
    args = parser.parse_args()
    records = load_ledger()["records"]
    if args.quick_context:
        identity = read_json(args.quick_context).get("review_identity") or {}
        digest = version_hash(identity)
        if not digest:
            parser.error("quick-context 缺少完整审查版本")
        items = [{field: rec.get(field) for field in ("file", "title", "issue_key")}
                 for rec in records if isinstance(rec, dict) and rec.get("project") == identity['project']
                 and str(rec.get("iid")) == str(identity['iid']) and rec.get("review_version_hash") in (None, "", digest)]
        print(json.dumps({"ignored_references": items}, ensure_ascii=False))
        return
    coverage = read_json(args.coverage)
    active, ignored = partition_findings(coverage, records)
    if args.report:
        identity = coverage["review_identity"]
        if (not args.expected_version_key or identity["version_key"] != args.expected_version_key
                or not args.expected_snapshot_fingerprint
                or coverage.get("snapshot_fingerprint") != args.expected_snapshot_fingerprint
                or not args.started_at):
            parser.error("不能修改不属于本轮快照的报告")
        started = datetime.fromisoformat(args.started_at).timestamp()
        path = Path(args.report)
        if min(path.stat().st_mtime, Path(args.coverage).stat().st_mtime) >= started:
            text = path.read_text(encoding="utf-8-sig")
            filtered = filter_report(text, active, ignored, identity["head_sha"])
            if filtered != text:
                temporary = path.with_suffix(path.suffix + ".tmp")
                temporary.write_text(filtered, encoding="utf-8")
                temporary.replace(path)
    print(json.dumps({"active": active, "ignored": ignored}, ensure_ascii=False))


if __name__ == "__main__":
    main()
