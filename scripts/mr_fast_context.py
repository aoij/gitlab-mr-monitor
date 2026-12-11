#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fast GitLab MR context collector for code review.

Collects MR metadata, changed files, commentable lines, and risk hints in one
API pass so the review can start from a compact context instead of repeatedly
running curl/git commands.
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
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from review_output_store import (
    DEFAULT_OUTPUT_ROOT,
    default_quick_context_path,
    prune_old_review_outputs,
)
import review_coverage
import review_suppression


def configure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


configure_stdio()

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
REQUIREMENT_SCRIPT = SCRIPT_DIR / "zentao_requirement.py"
REQUIREMENT_TIMEOUT_SECONDS = 60
DEFAULT_CONFIG_PATH = SKILL_DIR / "config.ini"
TOKEN_ENV_NAMES = ("GLAB_TOKEN", "GITLAB_TOKEN", "GITLAB_PRIVATE_TOKEN")
COLLECTOR_VERSION = review_coverage.REVIEW_PROTOCOL_VERSION

MR_URL_RE = re.compile(r"https?://([^/]+)/(.+)/-/merge_requests/(\d+)")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:[ \t].*)?\r?$")
INCOMPLETE_PATCH_FLAGS = ("overflow", "truncated", "too_large", "diff_incomplete")
TASK_RE = re.compile(r"(?i)(?:task|任务|需求)[-_#\s]?(\d+)")
BUG_RE = re.compile(r"(?i)(?:bug|缺陷)[-_#\s]?(\d+)")
FIX_BRANCH_BARE_BUG_RE = re.compile(r"(?i)(?:^|/)(?:fix|hotfix|bugfix)(?:/[^/\s]+)*/(\d{4,6})(?=[-_/#\s]|$)")

GENERATED_PATTERNS = (
    ".min.js",
    ".min.css",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "/target/",
    "/dist/",
    "/build/",
)

RISK_RULES: list[tuple[str, int, list[str], list[str]]] = [
    ("auth-secret", 36, ["auth", "credential", "secret", "token", "remotecontroller", "sys_config"], ["secret", "token", "password", "requestsource", "header", "credential", "sys_config"]),
    ("mapper-xml", 30, ["mapper/", "mapper\\", ".xml"], ["${", "select", "update", "delete", "insert", " join ", " if ", "<foreach"]),
    ("sql", 28, [".sql", "mapper"], ["${", "where", "join", "limit", "order by", "<foreach"]),
    ("transaction", 26, [".java"], ["@Transactional", "@Async", "@Cacheable", "DataSourceKeyEnum", "DynamicDataSource", "TransactionSynchronization", "afterCommit", "readOnly", "timeout"]),
    ("controller-api", 24, ["controller", "facade", "open"], ["@RequestMapping", "@PostMapping", "JsonDataDto", "@RequestBody"]),
    ("mq-job-crawler", 24, ["job", "consumer", "handler", "crawler", "xxl", "cps"], ["@XxlJob", "@RabbitListener", "@KafkaListener", "@Scheduled", "consume", "retry", "timeout", "Thread.sleep"]),
    ("concurrency-large-batch", 24, [".java"], ["ThreadPoolExecutor", "Executors.new", "CompletableFuture", "LinkedBlockingQueue", "awaitTermination", "Lists.partition", "insertList", "updateList", "setNX"]),
    ("platform-api", 22, ["shopee", "lazada", "daraz", "shein", "yandex", "ozon", "temu", "tiktok"], ["success", "fail", "error", "response", "result", "batch"]),
    ("batch-partial-result", 22, ["service", "api", "task", "job"], ["batch", "success", "fail", "partial", "result", "errorlist"]),
    ("filter-condition", 22, [".java", ".xml"], ["where", "join", "filter", "status", "type", "site", "shop", "platform", "ifnull", "is null", "is not null"]),
    ("destructive-write", 22, [".java", ".xml", ".sql"], ["delete", "remove", "update", "truncate", "status", "execute_status"]),
    ("money-time-precision", 20, [".java"], ["BigDecimal", "SimpleDateFormat", "ZoneId", "TimeZone", "exchangeRate", "currency"]),
    ("cache-lock", 20, ["redis", "cache", "lock"], ["Redis", "redis", "lock", "ttl", "expire"]),
    ("import-export", 18, ["import", "export", "excel", "easyexcel"], ["Excel", "导入", "导出", "head", "row"]),
    ("dto-entity-field", 18, ["dto", "vo", "entity", "bean", "param"], ["get", "set", "field", "column", "excel", "json", "query"]),
    ("task-center", 18, ["task", "record", "log"], ["execute_status", "success", "fail", "taskCenter", "任务中心", "result", "message"]),
    ("frontend-lms", 16, ["webapp", "WEB-INF", "views", ".jsp", ".js"], ["layui", "ajax", "table", "form", "click"]),
    ("frontend-vue", 18, [".vue", ".ts", ".tsx", "trade-web"], ["v-html", "permission", "setInterval", "setTimeout", "axios", "router"]),
    ("config", 16, [".yml", ".yaml", ".properties", "nacos"], ["spring.", "redis", "datasource", "timeout"]),
]


def load_config(config_path: Path) -> dict[str, str]:
    config = configparser.ConfigParser()
    if config_path.exists():
        config.read(config_path, encoding="utf-8")
    return {
        "url": config.get("gitlab", "url", fallback="").strip().rstrip("/"),
        "token": config.get("gitlab", "token", fallback="").strip(),
    }


def token_from_env() -> str:
    for name in TOKEN_ENV_NAMES:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def parse_mr_url(mr_url: str) -> dict[str, Any]:
    match = MR_URL_RE.match(mr_url.strip())
    if not match:
        raise SystemExit(f"无法解析 MR URL: {mr_url}")
    host, project, iid = match.groups()
    return {
        "gitlab_url": f"https://{host}",
        "project": urllib.parse.unquote(project),
        "project_encoded": urllib.parse.quote(urllib.parse.unquote(project), safe=""),
        "iid": int(iid),
        "web_url": mr_url.strip(),
    }


def api_get(gitlab_url: str, token: str, path: str, query: dict[str, Any] | None = None) -> Any:
    url = f"{gitlab_url.rstrip('/')}/api/v4{path}"
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=25) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        raise SystemExit(f"GitLab API 请求失败: {exc.code} {url}\n{body}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"GitLab API 连接失败: {url}\n{exc}") from exc


DIFF_UNAVAILABLE_RISK_SCORE = 50
REVIEW_REPO = Path(r"C:\workspace\your-repo")
REVIEWED_STATE_PATH = Path(r"C:\ai_work\your-repo\mr-auto-review\reviewed_state.json")
APPROVED_CLEAN_OUTCOMES = {
    "mergeable",
    "passed_no_high_risk_already_approved",
    "passed_no_high_risk_approve_blocked_401",
}
GIT_TIMEOUT_SECONDS = 60


def _manifest_paths(entries: list[dict[str, Any]]) -> set[str]:
    paths: set[str] = set()
    for item in entries:
        old_path = str(item.get("old_path") or "").replace("\\", "/").strip()
        new_path = str(item.get("new_path") or "").replace("\\", "/").strip()
        if old_path:
            paths.add(old_path)
        if new_path:
            paths.add(new_path)
        fallback = new_path or old_path
        if fallback:
            paths.add(fallback)
    return paths


def _normalized_ref(value: Any) -> str:
    return str(value or "").strip()


def _version_state_is_untrusted(item: dict[str, Any]) -> bool:
    state = str(item.get("state") or "").strip().lower()
    bad_state_markers = ("overflow", "truncat", "incomplete", "unavailable", "failed", "error", "timeout")
    if state and any(marker in state for marker in bad_state_markers):
        return True
    for flag in ("overflow", "truncated", "incomplete", "unavailable", "failed", "error"):
        if item.get(flag) is True:
            return True
    return False


def _version_matches_refs(item: dict[str, Any], head_sha: str, base_sha: str, start_sha: str) -> bool:
    item_head = _normalized_ref(item.get("head_commit_sha"))
    item_base = _normalized_ref(item.get("base_commit_sha"))
    item_start = _normalized_ref(item.get("start_commit_sha"))
    if not item_head or not item_base:
        return False
    if item_head != _normalized_ref(head_sha) or item_base != _normalized_ref(base_sha):
        return False
    if start_sha and item_start != _normalized_ref(start_sha):
        return False
    return True


def _version_detail_matches_refs(payload: dict[str, Any], head_sha: str, base_sha: str, start_sha: str) -> bool:
    refs = payload.get("diff_refs") or {}
    detail_head = _normalized_ref(payload.get("head_commit_sha") or refs.get("head_sha"))
    detail_base = _normalized_ref(payload.get("base_commit_sha") or refs.get("base_sha"))
    detail_start = _normalized_ref(payload.get("start_commit_sha") or refs.get("start_sha"))
    if detail_head and detail_head != _normalized_ref(head_sha):
        return False
    if detail_base and detail_base != _normalized_ref(base_sha):
        return False
    if start_sha and detail_start and detail_start != _normalized_ref(start_sha):
        return False
    if not detail_head and head_sha:
        return False
    if not detail_base and base_sha:
        return False
    if start_sha and not detail_start:
        return False
    return True


def _fetch_trusted_version_manifest(
    gitlab_url: str,
    token: str,
    project_encoded: str,
    iid: int,
    head_sha: str,
    base_sha: str,
    start_sha: str,
) -> tuple[list[dict[str, Any]], str]:
    versions = api_get(gitlab_url, token, f"/projects/{project_encoded}/merge_requests/{iid}/versions")
    if not isinstance(versions, list):
        raise RuntimeError("versions 接口未返回列表")
    selected = next(
        (
            item
            for item in versions
            if isinstance(item, dict) and _version_matches_refs(item, head_sha, base_sha, start_sha)
        ),
        None,
    )
    if selected is None:
        raise RuntimeError("versions 中找不到同一组 head/base/start diff refs")
    if _version_state_is_untrusted(selected):
        raise RuntimeError(f"versions 列表标记不可用或截断：{selected.get('state') or 'unknown'}")
    version_id = _normalized_ref(selected.get("id"))
    if not version_id:
        raise RuntimeError("versions 列表缺少 version id")
    payload = api_get(
        gitlab_url,
        token,
        f"/projects/{project_encoded}/merge_requests/{iid}/versions/{version_id}",
    )
    if not isinstance(payload, dict):
        raise RuntimeError("version 详情不是对象")
    if _version_state_is_untrusted(payload):
        raise RuntimeError(f"version 详情标记不可用或截断：{payload.get('state') or 'unknown'}")
    if not _version_detail_matches_refs(payload, head_sha, base_sha, start_sha):
        raise RuntimeError("version 详情与同一组 head/base/start diff refs 不一致")
    entries = payload.get("diffs")
    if not isinstance(entries, list):
        raise RuntimeError("version 详情缺少完整 diffs 列表")
    return [item for item in entries if isinstance(item, dict)], "gitlab_versions_manifest"


def verify_diff_manifest(
    gitlab_url: str,
    token: str,
    project_encoded: str,
    iid: int,
    head_sha: str,
    base_sha: str,
    changes: list[dict[str, Any]],
    start_sha: str = "",
) -> dict[str, Any]:
    """Verify the changed-file manifest using trusted evidence for the same diff refs."""
    expected = _manifest_paths(changes)
    result: dict[str, Any] = {
        "ok": False,
        "source": "",
        "expected_files": sorted(expected),
        "independent_files": [],
        "expected_refs": {
            "base_sha": _normalized_ref(base_sha),
            "head_sha": _normalized_ref(head_sha),
            "start_sha": _normalized_ref(start_sha),
        },
        "independent_refs": {},
        "missing_files": [],
        "extra_files": [],
        "errors": [],
    }

    try:
        independent_entries, source = _fetch_trusted_version_manifest(
            gitlab_url,
            token,
            project_encoded,
            iid,
            head_sha,
            base_sha,
            start_sha,
        )
        independent = _manifest_paths(independent_entries)
        result["source"] = source
        result["independent_refs"] = result["expected_refs"]
    except (SystemExit, Exception) as exc:
        result["errors"].append(f"versions manifest failed: {exc}")
        try:
            completed = subprocess.run(
                ["git", "-C", str(REVIEW_REPO), "diff", "--name-status", base_sha, head_sha],
                capture_output=True,
                timeout=GIT_TIMEOUT_SECONDS,
                check=False,
            )
            if completed.returncode != 0:
                raise RuntimeError(completed.stderr.decode("utf-8", errors="replace").strip())
            independent = set()
            for raw_line in completed.stdout.decode("utf-8", errors="replace").splitlines():
                parts = raw_line.split("\t")
                for path in parts[1:]:
                    normalized = path.replace("\\", "/").strip()
                    if normalized:
                        independent.add(normalized)
            result["source"] = "git_name_status"
            result["independent_refs"] = result["expected_refs"]
        except (OSError, subprocess.SubprocessError, Exception) as exc2:
            result["errors"].append(f"git manifest failed: {exc2}")
            return result

    result["independent_files"] = sorted(independent)
    result["missing_files"] = sorted(expected - independent)
    result["extra_files"] = sorted(independent - expected)
    result["ok"] = not result["missing_files"] and not result["extra_files"]
    return result

def git_diff_for_path(repo: Path, base_sha: str, head_sha: str, path: str) -> str:
    """从本地只读基准仓恢复指定文件的真实 diff。

    GitLab /changes 在超大 patch 上会返回空 diff，但版本接口和 git 对象仍可能完整。
    这里只做 git diff，不切分支、不建 worktree、不改文件。
    """
    if not repo.exists() or not base_sha or not head_sha or not path:
        return ""
    try:
        completed = subprocess.run(
            [
                "git", "-C", str(repo), "diff", "--no-ext-diff", "--unified=3",
                base_sha, head_sha, "--", path,
            ],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
        if completed.returncode != 0:
            return ""
        return completed.stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def validated_patch_line_counts(diff: str) -> tuple[int, int] | None:
    """Reject any hunk whose body does not account for both declared ranges."""
    remaining: tuple[int, int] | None = None
    marker_allowed = False
    added = removed = 0
    for line in diff.removesuffix("\n").split("\n"):
        if line.startswith("@@"):
            match = HUNK_RE.match(line)
            if not match or remaining not in (None, (0, 0)):
                return None
            remaining = tuple(int(value) if value is not None else 1 for value in (match[2], match[4]))
            marker_allowed = False
            continue
        if remaining is None:
            continue  # Per-file unified diff headers, before the first hunk.
        if line.rstrip("\r") == r"\ No newline at end of file" and marker_allowed:
            marker_allowed = False
            continue
        old, new = remaining
        prefix = line[:1]
        if prefix == " ":
            remaining = old - 1, new - 1
        elif prefix == "-":
            remaining = old - 1, new
            removed += 1
        elif prefix == "+":
            remaining = old, new - 1
            added += 1
        else:
            return None
        if min(remaining) < 0:
            return None
        marker_allowed = True
    return (added, removed) if remaining == (0, 0) else None


def patch_content_state(
    file_ctx: dict[str, Any], diff: str, *, patch_source: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Classify whether a patch is reviewable, special, or incomplete."""
    source = file_ctx if patch_source is None else patch_source
    if any(source.get(flag) is True for flag in INCOMPLETE_PATCH_FLAGS):
        return {"complete": False, "reviewable": False, "state": "text_patch_incomplete", "reason": "source marked patch as truncated or unavailable"}
    change_kind = review_coverage.classify_change(file_ctx, diff)
    if change_kind == "binary":
        return {"complete": True, "reviewable": False, "state": "binary_manual", "reason": "binary change requires manual review"}
    if change_kind == "pure_rename":
        return {"complete": True, "reviewable": False, "state": "rename_manual", "reason": "pure rename requires manual review"}
    counts = validated_patch_line_counts(diff)
    if counts is None:
        return {"complete": False, "reviewable": False, "state": "text_patch_incomplete", "reason": "missing or inconsistent unified diff hunk ranges"}
    added, removed = counts
    if change_kind == "deleted":
        if removed <= 0 or added > 0:
            return {"complete": False, "reviewable": False, "state": "deleted_content_missing", "reason": "deleted patch has no reviewable removed hunk"}
        return {"complete": True, "reviewable": True, "state": "deleted_reviewable", "reason": ""}
    if added + removed <= 0:
        return {"complete": False, "reviewable": False, "state": "text_patch_incomplete", "reason": "text patch has no reviewable hunk"}
    return {"complete": True, "reviewable": True, "state": "text_reviewable", "reason": ""}


def recover_missing_diffs(
    gitlab_url: str,
    token: str,
    project_encoded: str,
    iid: int,
    head_sha: str,
    base_sha: str,
    source_branch: str,
    changes: list[dict[str, Any]],
    start_sha: str = "",
) -> tuple[dict[str, str], list[str], list[str]]:
    """Recover omitted patches only from the exact diff refs or exact Git objects."""
    missing: list[str] = []
    items_by_path: dict[str, dict[str, Any]] = {}
    for item in changes:
        old_path = str(item.get("old_path") or "").replace("\\", "/").strip()
        new_path = str(item.get("new_path") or "").replace("\\", "/").strip()
        path = new_path or old_path
        if path:
            items_by_path[path] = item
        state = patch_content_state(item, str(item.get("diff") or ""))
        if state["complete"] or state["state"] in {"binary_manual", "rename_manual"}:
            continue
        if path and path not in missing:
            missing.append(path)
    if not missing:
        return {}, [], []

    recovered: dict[str, str] = {}
    reasons: list[str] = []
    trusted_version_diffs: dict[str, tuple[str, dict[str, Any]]] = {}
    try:
        trusted_entries, _source = _fetch_trusted_version_manifest(
            gitlab_url,
            token,
            project_encoded,
            iid,
            head_sha,
            base_sha,
            start_sha,
        )
        for entry in trusted_entries:
            path = str(entry.get("new_path") or entry.get("old_path") or "").replace("\\", "/").strip()
            diff = str(entry.get("diff") or "")
            if path and diff.strip():
                trusted_version_diffs[path] = (diff, entry)
    except (SystemExit, Exception) as exc:
        reasons.append(f"versions recovery skipped: {exc}")

    for path in missing:
        file_ctx = items_by_path.get(path) or {"path": path, "old_path": path}

        def patch_is_usable(candidate: str, source: dict[str, Any]) -> bool:
            state = patch_content_state(file_ctx, candidate, patch_source=source)
            return bool(state["complete"] and state["reviewable"])

        diff, source = trusted_version_diffs.get(path, ("", {}))
        if not patch_is_usable(diff, source):
            diff = git_diff_for_path(REVIEW_REPO, base_sha, head_sha, path)
            source = {}
        if not patch_is_usable(diff, source) and source_branch:
            try:
                subprocess.run(
                    ["git", "-C", str(REVIEW_REPO), "fetch", "origin", source_branch],
                    capture_output=True,
                    timeout=GIT_TIMEOUT_SECONDS,
                    check=False,
                )
                diff = git_diff_for_path(REVIEW_REPO, base_sha, head_sha, path)
            except (OSError, subprocess.SubprocessError):
                pass
        if not patch_is_usable(diff, source):
            final_state = patch_content_state(file_ctx, diff, patch_source=source)
            reasons.append(f"{path}: {final_state['reason'] or 'no trusted reviewable patch'}")
            continue
        recovered[path] = diff

    recovered_paths = [path for path in missing if path in recovered]
    return recovered, recovered_paths, reasons


def _clean_dir_files(directory: Path) -> None:
    """清理子目录下的旧分片/快照文件，防止缓存刷新或文件数减少后残留过期分片。"""
    if not directory.exists() or not directory.is_dir():
        return
    for child in directory.iterdir():
        if child.is_file():
            try:
                child.unlink()
            except OSError:
                pass


def _find_previous_reviewed_baseline(
    project: str,
    iid: int,
    head_sha: str,
    git_is_ancestor_fn: Any,
    state_path: Path = REVIEWED_STATE_PATH,
) -> dict[str, Any] | None:
    """在同一 MR 的历史已完成记录中，寻找当前 head_sha 的最近真祖先基线。

    设计目标：
      1. 若上一版 H_prev 已完整覆盖审查且无中高风险通过（mergeable / already_approved），
         作者随后仅 merge 主干或补 1 行单测时，不应把已通过的数十个旧文件全量重审；
      2. 若上一版 H_prev 完整覆盖审查但报了 needs_fix（仅个别文件有中高风险），
         作者推送修复 commit 时，只需审「本次增量修改文件 + 上一版报错待核验文件」，
         不应在其它的二十多个早已审完无问题且未变动的文件上翻旧账挑新刺。
    """
    if not state_path.exists() or not head_sha:
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, list):
        return None

    for rec in reversed(records):
        if not isinstance(rec, dict):
            continue
        if str(rec.get("project") or "group/your-repo") != project:
            continue
        try:
            if int(rec.get("iid") or -1) != int(iid):
                continue
        except (TypeError, ValueError):
            continue
        prev_sha = str(rec.get("head_sha") or "").strip()
        if not prev_sha or prev_sha == head_sha:
            continue
        if rec.get("review_incomplete") is True:
            continue
        if str(rec.get("review_state") or "") != "completed":
            continue
        if rec.get("coverage_complete") is not True:
            continue
        if rec.get("remaining_unit_ids"):
            continue
        if not git_is_ancestor_fn(prev_sha, head_sha):
            continue

        outcome = str(rec.get("outcome") or "").strip()
        sev = rec.get("severity") if isinstance(rec.get("severity"), dict) else {}
        blocking_count = sum(int(sev.get(k) or 0) for k in ("critical", "high", "medium"))
        is_clean_pass = outcome in APPROVED_CLEAN_OUTCOMES and blocking_count == 0

        prev_finding_files: set[str] = set()
        if not is_clean_pass:
            cov_path_str = str(rec.get("coverage_path") or "").strip()
            if cov_path_str and Path(cov_path_str).exists():
                try:
                    cov_doc = json.loads(Path(cov_path_str).read_text(encoding="utf-8"))
                    for f_item in (cov_doc.get("findings") or []):
                        if not isinstance(f_item, dict):
                            continue
                        if str(f_item.get("delivery_status") or "").lower() == "suppressed":
                            continue
                        if str(f_item.get("level") or "").lower() in {"critical", "high", "medium"}:
                            fp = str(f_item.get("file") or "").replace("\\", "/").strip()
                            if fp:
                                prev_finding_files.add(fp)
                except (OSError, json.JSONDecodeError):
                    pass
            if not prev_finding_files:
                cmt_path_str = str(rec.get("comments_path") or "").strip()
                if cmt_path_str and Path(cmt_path_str).exists():
                    try:
                        cmt_doc = json.loads(Path(cmt_path_str).read_text(encoding="utf-8"))
                        cmt_list = cmt_doc.get("comments", []) if isinstance(cmt_doc, dict) else cmt_doc
                        if isinstance(cmt_list, list):
                            for c_item in cmt_list:
                                if isinstance(c_item, dict) and str(c_item.get("level") or "").lower() in {"critical", "high", "medium"}:
                                    fp = str(c_item.get("file") or "").replace("\\", "/").strip()
                                    if fp:
                                        prev_finding_files.add(fp)
                    except (OSError, json.JSONDecodeError):
                        pass
            # 若上一版有阻塞项但未能定位具体报错文件，保守不做增量排除，防止漏掉待复核项
            if blocking_count > 0 and not prev_finding_files:
                continue

        return {
            "prev_head_sha": prev_sha,
            "prev_outcome": outcome,
            "is_clean_pass": is_clean_pass,
            "prev_finding_files": sorted(prev_finding_files),
        }
    return None


def _merge_commit_has_novel_conflict_code(
    git_lines_fn: Any,
    merge_sha: str,
    parents: list[str],
    file_path: str,
) -> bool:
    """检查合并提交中的冲突解决文件是否引入了双亲均不存在的新造代码行。

    若作者在 merge master 时仅把两边各自新增的字段/导入上下拼接保留（每一行都原样存在于
    第一父或第二父中），则属于纯顺序合并，无新造业务逻辑，免予纳入本轮审查。
    只有当合并结果出现了双亲都没有的手改新代码行时，才返回 True 纳入审查。
    """
    if len(parents) < 2:
        return False
    c_m, lines_m, _ = git_lines_fn(["show", f"{merge_sha}:{file_path}"], timeout_sec=10)
    if c_m != 0:
        return True
    parent_line_union: set[str] = set()
    for p_sha in parents:
        c_p, lines_p, _ = git_lines_fn(["show", f"{p_sha}:{file_path}"], timeout_sec=10)
        if c_p == 0:
            for ln in lines_p:
                stripped = ln.strip()
                if stripped:
                    parent_line_union.add(stripped)
    for ln in lines_m:
        stripped = ln.strip()
        if stripped and stripped not in parent_line_union:
            return True
    return False


def filter_dev_master_synced_changes(
    repo: Path,
    project: str,
    iid: int,
    base_sha: str,
    start_sha: str,
    head_sha: str,
    source_branch: str,
    target_branch: str,
    changes: list[dict[str, Any]],
    extra_protected_files: list[str] | set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """三重基线收敛 + Patch 级增量裁剪：彻底剔除非本次 MR 改动的历史/跨线/已审文件与行。

    覆盖全部三类混入场景：
      1. 跨线同步：从 master 切分支提向 dev（或反之 merge 主干），带入他人已上线提交；
      2. 交叉合并（Criss-Cross Merge）：长分支前半段已合入目标分支、后半段又合了 master，
         导致 GitLab merge-base 选偏，把早已合入目标分支的旧提交重新算进 diff；
      3. 同 MR 增量推送：同一 MR 前序 head_sha 已完成全量覆盖审查（已通过或仅特定文件待修），
         后续追加合主干或小修 commit 时，自动裁剪掉未变动的已审通过文件与旧 hunk，仅审真实增量。
    """
    target_clean = str(target_branch or "").strip()
    meta: dict[str, Any] = {
        "active": False,
        "mode": "not_applicable",
        "target_branch": target_clean,
        "master_base_sha": "",
        "prev_reviewed_head_sha": "",
        "prev_reviewed_outcome": "",
        "excluded_bases": [],
        "pending_commit_count": 0,
        "synced_commit_count": 0,
        "raw_file_count": len(changes),
        "effective_file_count": len(changes),
        "excluded_file_count": 0,
        "patch_trimmed_file_count": 0,
        "excluded_files": [],
        "patch_trimmed_files": [],
        "recheck_finding_files": [],
        "discussion_protected_files": [],
        "mixed_files": [],
        "mixed_branch_hunks": {},
        "warning": "",
    }
    if not repo.exists() or not base_sha or not head_sha or not changes:
        meta["mode"] = "skipped_missing_repo_or_refs"
        return changes, meta

    def _git_lines(args: list[str], timeout_sec: int = GIT_TIMEOUT_SECONDS) -> tuple[int, list[str], str]:
        try:
            completed = subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True,
                timeout=timeout_sec,
                check=False,
            )
            out = completed.stdout.decode("utf-8", errors="replace").splitlines()
            err = completed.stderr.decode("utf-8", errors="replace").strip()
            return completed.returncode, out, err
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, [], f"{type(exc).__name__}: {exc}"

    def _commit_exists(ref: str) -> bool:
        if not ref:
            return False
        code, _, _ = _git_lines(["cat-file", "-e", f"{ref}^{{commit}}"], timeout_sec=8)
        return code == 0

    def _is_ancestor(anc: str, desc: str) -> bool:
        if not anc or not desc or not _commit_exists(anc) or not _commit_exists(desc):
            return False
        code, _, _ = _git_lines(["merge-base", "--is-ancestor", anc, desc], timeout_sec=10)
        return code == 0

    fetch_refs: list[str] = []
    for candidate_ref in ("master", "dev", target_clean):
        if candidate_ref and candidate_ref not in fetch_refs:
            fetch_refs.append(candidate_ref)
    if not _commit_exists(head_sha) and source_branch and source_branch not in fetch_refs:
        fetch_refs.append(source_branch)
    code_fetch, _, err_fetch = _git_lines(["fetch", "--quiet", "origin", *fetch_refs], timeout_sec=25)
    if code_fetch != 0:
        meta["warning"] = f"git fetch 失败（使用本地现有引用）: {err_fetch[:200]}"

    if not _commit_exists(head_sha):
        meta["mode"] = "head_commit_missing_locally"
        return changes, meta

    # 1. 收集所有已上线 / 已合入目标分支 / 同 MR 已审完的排除基线
    excluded_refs: list[str] = []
    if _commit_exists(base_sha):
        excluded_refs.append(base_sha)

    target_remote_ref = f"origin/{target_clean}" if target_clean else ""
    if target_remote_ref and _commit_exists(target_remote_ref):
        if not _is_ancestor(head_sha, target_remote_ref):
            # MR 尚未合入目标分支：直接排除目标分支上已有的全部提交（根治 Criss-Cross 选偏 base_sha）
            excluded_refs.append(target_remote_ref)
            if start_sha and _commit_exists(start_sha) and start_sha != head_sha:
                excluded_refs.append(start_sha)
        elif start_sha and _commit_exists(start_sha) and start_sha != head_sha:
            # MR 已合入目标分支（事后回放）：使用合并前的目标分支快照 start_sha
            excluded_refs.append(start_sha)

    if target_clean == "dev" and _commit_exists("origin/master"):
        code_mb, out_mb, _ = _git_lines(["merge-base", "origin/master", head_sha], timeout_sec=12)
        master_base = out_mb[0].strip() if (code_mb == 0 and out_mb) else ""
        if master_base == head_sha and str(source_branch or "").strip().lower() not in {"master", "main"}:
            # 双提 hotfix 先合了 master：回溯 first-parent 中最近一个非本分支的 into 'master' 基线提交
            code_log, out_log, _ = _git_lines(
                ["log", "--first-parent", "--format=%H\t%s", f"{base_sha}..{head_sha}"],
                timeout_sec=15,
            )
            src_clean = str(source_branch or "").strip()
            if code_log == 0:
                for raw_entry in out_log:
                    sha_part, _, subj = raw_entry.partition("\t")
                    sha_part = sha_part.strip()
                    if not sha_part or sha_part == head_sha:
                        continue
                    if re.search(r"into\s+['\"]?master['\"]?\s*$", subj, flags=re.I):
                        if src_clean and f"'{src_clean}'" in subj:
                            continue
                        master_base = sha_part
                        meta["already_merged_to_master"] = True
                        break
        if master_base and master_base != head_sha and _commit_exists(master_base):
            meta["master_base_sha"] = master_base
            if master_base not in excluded_refs:
                excluded_refs.append(master_base)
            if _commit_exists(base_sha):
                c_cnt, o_cnt, _ = _git_lines(["rev-list", "--count", f"{base_sha}..{master_base}"], timeout_sec=10)
                if c_cnt == 0 and o_cnt and o_cnt[0].strip().isdigit():
                    meta["synced_commit_count"] = int(o_cnt[0].strip())

    prev_baseline = _find_previous_reviewed_baseline(
        project=project,
        iid=iid,
        head_sha=head_sha,
        git_is_ancestor_fn=_is_ancestor,
    )
    prev_finding_files: set[str] = set()
    prev_head_sha = ""
    if prev_baseline is not None:
        prev_head_sha = str(prev_baseline["prev_head_sha"])
        meta["prev_reviewed_head_sha"] = prev_head_sha
        meta["prev_reviewed_outcome"] = str(prev_baseline["prev_outcome"])
        prev_finding_files = set(prev_baseline.get("prev_finding_files") or [])
        if prev_head_sha not in excluded_refs:
            excluded_refs.append(prev_head_sha)

    # 去重排除引用
    dedup_excluded: list[str] = []
    for ref in excluded_refs:
        if ref and ref not in dedup_excluded:
            dedup_excluded.append(ref)
    meta["excluded_bases"] = dedup_excluded
    if not dedup_excluded:
        return changes, meta

    # 2. 计算排除所有已知基线后，本次真正新增的独有提交列表（含父提交信息）
    rev_args = ["rev-list", "--parents", head_sha, *[f"^{r}" for r in dedup_excluded]]
    code_rev, out_rev, err_rev = _git_lines(rev_args, timeout_sec=15)
    if code_rev != 0:
        meta["mode"] = "rev_list_failed"
        meta["warning"] = f"rev-list 失败: {err_rev[:160]}"
        return changes, meta

    pending_entries: list[tuple[str, list[str]]] = []
    for line in out_rev:
        tokens = line.strip().split()
        if tokens:
            pending_entries.append((tokens[0], tokens[1:]))
    meta["pending_commit_count"] = len(pending_entries)

    if not pending_entries:
        # 纯分支同步 MR（如 master -> dev）或无额外独有提交：保留原变更，不产生 0 文件空集
        meta["mode"] = "pure_sync_kept"
        return changes, meta

    # 3. 提取本次独有提交真正修改的文件集合
    non_merge_paths: set[str] = set()
    conflict_novel_paths: set[str] = set()
    sync_merge_commits: list[str] = []
    for c_sha, parents in pending_entries:
        if len(parents) <= 1:
            c_dt, o_dt, _ = _git_lines(["diff-tree", "--no-commit-id", "-r", "--name-status", c_sha], timeout_sec=15)
            if c_dt == 0:
                for dt_line in o_dt:
                    for p in dt_line.split("\t")[1:]:
                        norm = p.replace("\\", "/").strip()
                        if norm:
                            non_merge_paths.add(norm)
        else:
            sync_merge_commits.append(c_sha)
            c_rm, o_rm, _ = _git_lines(["log", "-1", "--remerge-diff", "--name-only", "--pretty=format:", c_sha], timeout_sec=15)
            if c_rm == 0:
                for p in o_rm:
                    norm = p.replace("\\", "/").strip()
                    if norm and _merge_commit_has_novel_conflict_code(_git_lines, c_sha, parents, norm):
                        conflict_novel_paths.add(norm)

    discussion_protected: set[str] = {
        str(p).replace("\\", "/").strip()
        for p in (extra_protected_files or [])
        if str(p).strip()
    }
    if discussion_protected:
        meta["discussion_protected_files"] = sorted(discussion_protected)[:50]
    protected_recheck_files = prev_finding_files | discussion_protected

    effective_paths = non_merge_paths | conflict_novel_paths | protected_recheck_files
    if not effective_paths:
        # 例如本次 push 只是一个纯干净的无冲突 merge commit，没有任何业务代码改动：
        # 保留最小锚点或回退？若前序版本已 clean pass 且本次仅无冲突 merge master，
        # 保留最后 1 个最轻量的变更文件并标注“纯同步合并无新代码”，避免审批门禁因 0 单元报错。
        if prev_head_sha:
            lightest = min(
                changes,
                key=lambda x: sum(count_diff_lines(str(x.get("diff") or ""))),
            )
            lp = str(lightest.get("new_path") or lightest.get("old_path") or "").replace("\\", "/").strip()
            if lp:
                effective_paths.add(lp)
                meta["pure_merge_after_approved"] = True
        else:
            meta["mode"] = "pure_merge_kept"
            return changes, meta

    # 4. 确定用于 Patch 级增量裁剪的最佳单点基准 commit（best_patch_base）
    # 沿 head_sha 的 first-parent 寻找：若存在融合了前序基线与上游的 merge commit（且文件不在冲突新代码集中），
    # 用该 merge commit 作 diff 起点最为干净；否则用 first-parent 链上进入已排除基线的首个祖先。
    best_merge_base = sync_merge_commits[-1] if sync_merge_commits else ""
    fallback_patch_base = ""
    if prev_head_sha and _is_ancestor(prev_head_sha, head_sha):
        fallback_patch_base = prev_head_sha
    elif meta.get("master_base_sha") and _is_ancestor(str(meta["master_base_sha"]), head_sha):
        fallback_patch_base = str(meta["master_base_sha"])

    effective_changes: list[dict[str, Any]] = []
    excluded_files: list[dict[str, Any]] = []
    patch_trimmed_files: list[dict[str, Any]] = []
    recheck_kept_files: list[str] = []

    for item in changes:
        old_p = str(item.get("old_path") or "").replace("\\", "/").strip()
        new_p = str(item.get("new_path") or "").replace("\\", "/").strip()
        primary_p = new_p or old_p
        in_effective = bool((new_p and new_p in effective_paths) or (old_p and old_p in effective_paths))
        if not in_effective:
            added, removed = count_diff_lines(str(item.get("diff") or ""))
            excluded_files.append({"path": primary_p, "added": added, "removed": removed})
            continue

        item_copy = dict(item)
        raw_diff = str(item.get("diff") or "")
        raw_added, raw_removed = count_diff_lines(raw_diff)
        is_recheck_only = (
            primary_p in protected_recheck_files
            and primary_p not in non_merge_paths
            and primary_p not in conflict_novel_paths
        )
        if is_recheck_only:
            recheck_kept_files.append(primary_p)
            item_copy["_recheck_unmodified_finding"] = True
            effective_changes.append(item_copy)
            continue

        if meta.get("pure_merge_after_approved"):
            item_copy["_pure_merge_anchor"] = True
            effective_changes.append(item_copy)
            continue

        # 尝试用增量基准生成更精准的 Patch（剔除同一文件内前序已审旧行或上游同步行）
        candidate_patch_base = ""
        if best_merge_base and primary_p not in conflict_novel_paths and _is_ancestor(best_merge_base, head_sha):
            candidate_patch_base = best_merge_base
        elif fallback_patch_base and fallback_patch_base != base_sha:
            candidate_patch_base = fallback_patch_base

        if candidate_patch_base and primary_p:
            inc_raw = git_diff_for_path(repo, candidate_patch_base, head_sha, primary_p)
            # git diff 输出包含头部（diff --git / index / --- / +++），提取从第一个 @@ 开始的 unified body 或保留标准头
            if inc_raw.strip():
                inc_lines = inc_raw.splitlines()
                body_start = next((i for i, ln in enumerate(inc_lines) if ln.startswith("--- ") or ln.startswith("@@ ")), 0)
                inc_diff = "\n".join(inc_lines[body_start:]) + "\n"
                inc_counts = validated_patch_line_counts(inc_diff)
                if inc_counts is not None:
                    inc_added, inc_removed = inc_counts
                    if inc_added + inc_removed == 0:
                        # 增量实际无变化（例如先改后还原），直接剥离
                        excluded_files.append({"path": primary_p, "added": raw_added, "removed": raw_removed})
                        continue
                    if (inc_added + inc_removed) < (raw_added + raw_removed):
                        # 保存 GitLab 原始可评论行集合，确保后续行评论定位 100% 在 GitLab diff 锚点内
                        item_copy["_gitlab_raw_commentable_lines"] = parse_commentable_lines(raw_diff)
                        item_copy["diff"] = inc_diff
                        item_copy["new_file"] = "--- /dev/null" in inc_raw
                        item_copy["deleted_file"] = "+++ /dev/null" in inc_raw
                        patch_trimmed_files.append(
                            {
                                "path": primary_p,
                                "raw_added": raw_added,
                                "raw_removed": raw_removed,
                                "effective_added": inc_added,
                                "effective_removed": inc_removed,
                                "patch_base_sha": candidate_patch_base,
                            }
                        )

        if primary_p in conflict_novel_paths and primary_p not in non_merge_paths:
            item_copy["_conflict_resolution_only"] = True
        effective_changes.append(item_copy)

    if not effective_changes:
        meta["mode"] = "fallback_empty_effective"
        return changes, meta

    active = bool(excluded_files or patch_trimmed_files)
    mode = "no_non_current_changes"
    if active:
        if prev_head_sha and excluded_files:
            mode = "filtered_prev_reviewed_and_synced_changes"
        elif prev_head_sha and patch_trimmed_files:
            mode = "trimmed_incremental_patches_from_prev_reviewed"
        elif excluded_files:
            mode = "filtered_upstream_synced_files"
        else:
            mode = "trimmed_upstream_synced_patches"

    meta.update(
        {
            "active": active,
            "mode": mode,
            "effective_file_count": len(effective_changes),
            "excluded_file_count": len(excluded_files),
            "patch_trimmed_file_count": len(patch_trimmed_files),
            "excluded_files": excluded_files[:100],
            "patch_trimmed_files": patch_trimmed_files[:100],
            "recheck_finding_files": recheck_kept_files[:50],
        }
    )
    return effective_changes, meta

def parse_commentable_lines(diff: str) -> list[int]:
    new_line = 0
    lines: list[int] = []
    for raw in diff.splitlines():
        if raw.startswith("@@"):
            match = HUNK_RE.match(raw)
            if match:
                new_line = int(match.group(3)) - 1
            continue
        if raw.startswith("+") and not raw.startswith("+++"):  # added line
            new_line += 1
            lines.append(new_line)
        elif raw.startswith("-") and not raw.startswith("---"):
            continue
        else:
            new_line += 1
    return lines


def compact_ranges(numbers: list[int]) -> list[str]:
    if not numbers:
        return []
    ranges: list[str] = []
    start = prev = numbers[0]
    for number in numbers[1:]:
        if number == prev + 1:
            prev = number
            continue
        ranges.append(f"{start}-{prev}" if start != prev else str(start))
        start = prev = number
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return ranges


def count_diff_lines(diff: str) -> tuple[int, int]:
    added = removed = 0
    for raw in diff.splitlines():
        if raw.startswith("+++") or raw.startswith("---"):
            continue
        if raw.startswith("+"):
            added += 1
        elif raw.startswith("-"):
            removed += 1
    return added, removed


def hunk_headers(diff: str) -> list[str]:
    return [line for line in diff.splitlines() if line.startswith("@@")][:20]


def is_generated(path: str) -> bool:
    normalized = path.replace("\\", "/")
    lower = normalized.lower()
    return any(pattern.lower() in lower for pattern in GENERATED_PATTERNS)


def risk_for_file(path: str, diff: str) -> tuple[int, list[str]]:
    path_lower = path.replace("\\", "/").lower()
    changed_only_lines = [
        raw[1:]
        for raw in (diff or "").splitlines()
        if raw.startswith(("+", "-")) and not raw.startswith(("+++", "---"))
    ]
    diff_lower = ("\n".join(changed_only_lines) if changed_only_lines else (diff or "")).lower()
    labels: list[str] = []
    score = 0
    for label, points, path_needles, diff_needles in RISK_RULES:
        path_hit = any(needle.lower() in path_lower for needle in path_needles)
        diff_hit = any(needle.lower() in diff_lower for needle in diff_needles)
        if label == "mapper-xml":
            # Avoid tagging every Java file with "if" as mapper/xml. This rule
            # should primarily match XML/mapper paths, or explicit ${} SQL risk.
            if path_hit and (path_lower.endswith(".xml") or diff_hit):
                labels.append(label)
                score += points
            elif "${" in diff:
                labels.append(label)
                score += points
            continue
        if label == "sql":
            if path_hit and diff_hit:
                labels.append(label)
                score += points
            elif path_lower.endswith(".sql") or "${" in diff:
                labels.append(label)
                score += max(12, points // 2)
            continue
        if label in {"transaction", "concurrency-large-batch", "money-time-precision"}:
            # 仅按 diff 关键字触发，避免普通 .java 文件被无谓拉高分数拖慢审查速度。
            if diff_hit:
                labels.append(label)
                score += points if path_hit else max(10, points // 2)
            continue
        if label == "frontend-vue":
            if path_hit:
                labels.append(label)
                score += points if diff_hit else max(10, points // 2)
            continue
        if label in {"filter-condition", "destructive-write"}:
            # These labels are too broad by path (.java/.xml). Require actual
            # diff keywords so normal Java/XML edits are not promoted as risky.
            if diff_hit:
                labels.append(label)
                score += points if path_hit else max(10, points // 2)
            continue
        if label == "batch-partial-result":
            # Batch/partial-result risk is meaningful when the diff touches
            # success/fail/result semantics; a service path alone is too broad.
            if diff_hit:
                labels.append(label)
                score += points if path_hit else max(10, points // 2)
            continue
        if path_hit and diff_hit:
            labels.append(label)
            score += points
        elif path_hit or diff_hit:
            labels.append(label)
            score += max(6, points // 3)
    added, removed = count_diff_lines(diff)
    if added + removed > 600:
        labels.append("large-diff")
        score += 18
    for semantic_check in review_coverage.semantic_checks_for_file(path, diff):
        label = str(semantic_check.get("check_id") or "")
        if label and label not in labels:
            labels.append(label)
            score += int(semantic_check.get("score") or 0)
    if is_generated(path):
        labels.append("generated-or-lock")
        score -= 20
    return max(score, 0), sorted(set(labels))


def _clean_diff_line(line: str) -> str:
    if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
        return line[1:]
    return line


def extract_xml_ids(diff: str) -> list[str]:
    ids: list[str] = []
    for raw in diff.splitlines():
        line = _clean_diff_line(raw)
        for match in re.finditer(r'\b(?:select|insert|update|delete|sql)\s+[^>]*\bid=["\']([^"\']+)["\']', line, flags=re.I):
            value = match.group(1)
            if value and value not in ids:
                ids.append(value)
    return ids[:12]


def extract_java_methods(diff: str) -> list[str]:
    methods: list[str] = []
    method_re = re.compile(
        r"\b(?:public|protected|private)\s+(?:static\s+)?(?:final\s+)?[\w$<>\[\], ?]+\s+([A-Za-z_$][\w$]*)\s*\("
    )
    for raw in diff.splitlines():
        line = _clean_diff_line(raw)
        match = method_re.search(line)
        if not match:
            continue
        name = match.group(1)
        if name not in methods and name not in {"if", "for", "while", "switch", "catch"}:
            methods.append(name)
    return methods[:12]


def review_hints_for_file(path: str, diff: str, risk_labels: list[str]) -> dict[str, Any]:
    """Generate lightweight anti-miss hints for the human/model reviewer.

    These hints deliberately do not decide correctness. They only point the
    reviewer to the minimum call-chain and same-feature checks that often catch
    business bugs missed by diff-only review.
    """
    normalized = path.replace("\\", "/")
    lower = normalized.lower()
    xml_ids = extract_xml_ids(diff)
    java_methods = extract_java_methods(diff)
    class_name = Path(normalized).stem if normalized.endswith(".java") else ""
    search_terms: list[str] = []
    gates: list[str] = []

    for value in [class_name, *xml_ids, *java_methods]:
        if value and value not in search_terms:
            search_terms.append(value)

    diff_lower = diff.lower()
    if lower.endswith(".xml") or "mapper/" in lower:
        gates.append("必须搜索 XML id / Mapper 方法调用方，确认本次 SQL 是真实运行路径；不能只因 SQL 名称像需求就判定已修复。")
        gates.append("对新增/放宽 where/join/filter 条件，检查同 DTO/同 where 片段/同类 Mapper 是否也需要同步。")
        if "<foreach" in diff_lower:
            gates.append("MyBatis <foreach> 必须确认外层有非空判空（list != null and list.size() > 0），防止空集合拼出 IN () 语法异常。")
        if " limit " in diff_lower or "\n+limit " in diff_lower or "pagehelper" in diff_lower:
            gates.append("分页/LIMIT 查询必须确认有稳定 ORDER BY 且无无上限全表扫描风险。")
    if lower.endswith(".java") and any(part in lower for part in ("service", "controller", "consumer", "job", "task", "handler")):
        gates.append("至少追一条入口 -> service -> mapper/API/MQ/job -> 状态或返回值的闭环。")
    if "transaction" in risk_labels:
        gates.append("Spring 事务/异步检查：核对 @Transactional/@Async/@Cacheable 无同类 this 自调用或 private 失效、rollbackFor 覆盖受检异常、事务内不发 MQ/写 Redis/调慢速外部 HTTP（需 afterCommit 或移出事务）。")
    if any(label in risk_labels for label in ("concurrency-large-batch", "mq-job-crawler")):
        gates.append("大批量/定时/MQ 场景检查：核对线程池与队列有界、批量 SQL 分片上限、跨部署窗口幂等/锁 TTL/断点恢复、MQ 异常防无限重回队列、定时/MQ 入口放 cps 模块且无重复注册。")
    if "money-time-precision" in risk_labels:
        gates.append("金额与时区精度检查：BigDecimal 禁用 double 构造、禁用 equals 比较（改用 compareTo == 0）、除法显式指定 RoundingMode；跨站点时间核对时区一致性并禁用 SimpleDateFormat。")
    if any(label in risk_labels for label in ("auth-secret", "controller-api")):
        gates.append("检查鉴权是否可伪造、是否返回 token/secret/password 等敏感字段、是否有内部调用白名单或签名。")
    if any(label in risk_labels for label in ("platform-api", "batch-partial-result")):
        gates.append("检查第三方批量/部分成功结果是否按真实成功项映射，失败项是否回写任务中心/日志/本地状态。")
    if any(label in risk_labels for label in ("dto-entity-field", "import-export")):
        gates.append("字段变更必须核对保存、查询、回显、导入、导出、模板、排序和默认值；只改 DTO/Entity 不算闭环。")
    if any(label in risk_labels for label in ("config", "auth-secret")):
        gates.append("配置与多环境检查：核对旧配置 fallback、缓存刷新、历史默认值，以及示例环境A(EP)/示例环境B(MX)两套生产环境配置是否齐备、无单环境硬编码。")
    if "frontend-vue" in risk_labels:
        gates.append("Vue 前端检查：核对路由/按钮权限标识一致、提交防重防抖、雪花 Long ID 按字符串处理防精度丢失、组件卸载清理定时器/监听。")
    if any(label in risk_labels for label in ("destructive-write", "task-center")):
        gates.append("写库/状态变更必须核对事务、幂等、部分失败、任务中心汇总和异常分支状态。")
    semantic_checks = review_coverage.semantic_checks_for_file(path, diff)
    if any(item.get("check_id") == "comparison-boundary" for item in semantic_checks):
        gates.append("比较边界发生变化：先对照改动前后条件、等值/不等值包含关系及直接上下游调用，不能按小改轻审。")
    if any(item.get("check_id") == "null-default" for item in semantic_checks):
        gates.append("null/默认值语义发生变化：核对空值来源、缺省分支、持久化默认值和调用方兼容性。")
    if any(item.get("check_id") == "status-transition" for item in semantic_checks):
        gates.append("状态/枚举变化：核对全部状态分支、历史数据映射、幂等与失败回滚。")
    if any(item.get("check_id") == "unit-conversion" for item in semantic_checks):
        gates.append("时间、金额或数量单位变化：核对字段单位、边界换算、精度和上下游展示/持久化。")
    if any(item.get("check_id") == "dedup-key" for item in semantic_checks):
        gates.append("去重键变化：核对 key 组成、空值、大小写/规范化、跨页/跨批稳定性及重复数据影响。")
    if any(item.get("check_id") == "query-condition" for item in semantic_checks):
        gates.append("查询条件变化：核对 where/join/in/exists 的包含关系、索引可用性和同语义 Mapper 是否同步。")

    return {
        "symbols": {
            "class": class_name,
            "xml_ids": xml_ids,
            "java_methods": java_methods,
        },
        "search_terms": search_terms[:20],
        "gates": gates,
        "semantic_checks": semantic_checks,
    }


def truncate_diff(diff: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(diff) <= limit:
        return diff
    head = diff[: max(0, limit // 2)]
    tail = diff[-max(0, limit // 2) :]
    return f"{head}\n\n... <diff truncated: {len(diff) - len(head) - len(tail)} chars omitted> ...\n\n{tail}"


def extract_ids(*values: str) -> dict[str, list[str]]:
    task_ids: list[str] = []
    bug_ids: list[str] = []
    for value in values:
        if not value:
            continue
        for task_id in TASK_RE.findall(value):
            if task_id not in task_ids:
                task_ids.append(task_id)
        for bug_id in BUG_RE.findall(value):
            if bug_id not in bug_ids:
                bug_ids.append(bug_id)
        for bug_id in FIX_BRANCH_BARE_BUG_RE.findall(value):
            if bug_id not in bug_ids:
                bug_ids.append(bug_id)
    return {"task_ids": task_ids, "bug_ids": bug_ids}


def write_full_diff(path: Path, pairs: list[tuple[dict[str, Any], str]]) -> int:
    """把 MR 全部文件的完整 diff 一次性落盘，供审查时一次读完。

    2026-09-24 新增。背景：实测 MR !41153（26 文件 / +681-3）在审查时对同一个
    文件重复读取，全轮产生 99 次工具调用、单轮耗时 26 分钟；而 quick-context
    只包含风险排序前 N 个文件的截断摘要（默认 6000 字符），模型拿不到完整 diff，
    只能逐个文件 git show / Get-Content 重取。

    这里直接把 GitLab /changes 返回的原始 diff 全量写出，模型只需 1~2 次分块读取
    即可覆盖全部变更，把「每文件一轮模型往返」压缩成「整份 diff 一轮读完」。

    :param path: 落盘路径，通常是 quick-context 同目录下的 full.diff
    :param pairs: (文件上下文, 原始 diff) 列表，已按风险降序排序
    :return: 写入的文件数，便于调用方打印进度
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer: list[str] = []
    for file_ctx, diff in pairs:
        # old_path 在新增文件时可能为 None，回退到 new_path 保证 diff 头完整
        old_path = file_ctx.get("old_path") or file_ctx.get("path") or ""
        new_path = file_ctx.get("path") or old_path
        buffer.append(f"diff --git a/{old_path} b/{new_path}\n")
        if diff:
            # GitLab 返回的 diff 末行不一定带换行，补齐避免下一个文件头粘连
            buffer.append(diff if diff.endswith("\n") else diff + "\n")
    path.write_text("".join(buffer), encoding="utf-8", newline="\n")
    return len(pairs)


def file_patch_fingerprint(pairs: list[tuple[dict[str, Any], str]]) -> str:
    """Hash all file identities and patches used by one review snapshot."""
    digest = hashlib.sha256()
    for file_ctx, diff in sorted(pairs, key=lambda pair: str(pair[0].get("path") or pair[0].get("old_path") or "")):
        path = str(file_ctx.get("path") or file_ctx.get("old_path") or "")
        digest.update(path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(file_ctx.get("change_kind") or "").encode("utf-8"))
        digest.update(b"\0")
        digest.update((diff or "").encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def artifact_fingerprint(paths: list[Path | None]) -> str:
    digest = hashlib.sha256()
    for path in paths:
        if path is None or not path.exists():
            return ""
        digest.update(str(path.name).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def safe_file_name(path: str) -> str:
    """把仓库相对路径转成扁平文件名，避免不同模块下的同名文件互相覆盖。

    例如 trade-module/a/SysSalesAcctConfig.java 与 trade-module/b/SysSalesAcctConfig.java
    会分别写成 trade-module__a__SysSalesAcctConfig.java 与 trade-module__b__SysSalesAcctConfig.java。
    """
    return path.replace("/", "__").replace("\\", "__")


# signal.diff 过滤规则常量（2026-09-24 新增）：
# 目的 = 把 full.diff 里的「无审查价值行」整段丢掉，只留会改变判断的信号行，
# 让模型 1 次工具调用就能读完，而不是分 2~3 块 + 被输出上限截断后重读。
# 纯 import / package 行：只影响依赖声明，不承载业务逻辑，审查价值极低。
SIGNAL_IMPORT_RE = re.compile(r"^\s*(?:import|from|package)\s+")
# 纯注释行前缀：Java / JS / XML / Shell 常见写法；注释文案调整不构成审查信号。
SIGNAL_COMMENT_PREFIXES = ("//", "/*", "*", "*/", "<!--", "-->", "#")
# 只由括号、分号、逗号、空白组成的行（如单独的 "{" / "}" / ");"），单独看无信息量。
SIGNAL_NOISE_ONLY_RE = re.compile(r"^[\s{}()\[\];,]*$")

# 单次工具读取的安全上限（2026-09-29 实测修正）：exec 工具单次返回约 1 万字符，
# 超出后「保留头尾、丢弃中间」（比截尾更危险，会静默漏掉中间代码）。
# 实测：8210 bytes 的真实 diff 完整返回；11283 bytes 与 30023 bytes 均被截断，
# 且把 max_output_tokens 提到 60000 也无效——说明这是工具返回上限，不是可调参数。
# 因此按 8000 bytes 保守切块（UTF-8 下字符数 <= 字节数），保证每块一次读完不截断。
SIGNAL_READ_LIMIT_BYTES = 8000
SIGNAL_PART_MAX_BYTES = 8000

# hunk 上下文导出（2026-10-13 新增）：
# signal.diff 只给变更行，模型要判断「这段 SQL 在哪个方法/哪段 where 里」时只能自己去
# 4000 行级源文件里按区段捞。实测 MR !41460 单轮 32 次调用里 17 次在读 head 快照
# （P-Mapper.xml 被读 12 次），全部是「按区段补上下文」这一件事。
# 这里在预采集阶段就把每个 hunk 的前后各 N 行一次性拼好，模型读 1 个文件即可，
# 不必再按区段反复读源文件。N 取 12：实测 9 文件 MR 拼出来约 52KB，分片后每片 <= 8KB。
HUNK_CONTEXT_PAD_LINES = 12
HUNK_CONTEXT_MAX_BYTES = 8000
# 单个文件最多导出多少段上下文：超大 MR（例如 50 个 hunk 的 Mapper）全量导出会让
# ctx 文件数量爆炸、prompt 映射行也跟着膨胀。这里按行号顺序保留前 N 段，
# 并在文件头标注省略了多少段，模型需要时仍可按行号去 head 快照补读。
HUNK_CONTEXT_MAX_RANGES = 12
HUNK_CONTEXT_HEADER_RE = re.compile(r"^@@ -(\d+),?(\d*) \+(\d+),?(\d*) @@")


def _signal_body(line: str) -> str:
    """去掉 diff 行首的 +/-/空格标记，只留下真实源码文本。

    diff 行首一个字符是状态标记：`+` 新增、`-` 删除、空格 上下文。
    判断「是不是注释 / import / 纯括号」必须针对标记之后的真实文本，
    否则 `+import java.util.List;` 这类行会被误判成信号行。
    """
    if line[:1] in ("+", "-") and not line.startswith(("+++", "---")):
        return line[1:]
    if line[:1] == " ":
        return line[1:]
    return line


def _is_signal_noise(line: str) -> bool:
    """判断一行 diff 是否属于「无审查价值行」，供 _signal_block 丢弃。

    只用于 +/- 变更行：命中任意一条即丢弃（import/package、纯注释、纯括号空白）。
    `+++` / `---` 文件路径行由调用方单独处理，不走这里。
    """
    text = _signal_body(line).strip()
    if text == "":
        return True
    if SIGNAL_NOISE_ONLY_RE.match(text):
        return True
    if SIGNAL_IMPORT_RE.match(text):
        return True
    return text.startswith(SIGNAL_COMMENT_PREFIXES)


def _signal_block(file_ctx: dict[str, Any], diff: str) -> tuple[str, int, int]:
    """构建单个文件的 signal 块文本，返回 (文本, 保留行数, 省略行数)。

    2026-09-29 抽出：signal.diff、索引、单文件分片、定长分块四种产物必须共用
    同一套过滤规则，避免多处实现各自漂移。
    """
    # old_path 在新增文件时可能为 None，回退到 new_path 保证 diff 头完整
    old_path = file_ctx.get("old_path") or file_ctx.get("path") or ""
    new_path = file_ctx.get("path") or old_path
    buffer: list[str] = [f"diff --git a/{old_path} b/{new_path}\n"]
    skipped = 0
    pending_skipped = 0
    in_hunk = False
    for line in (diff or "").splitlines():
        if line.startswith("@@"):
            if pending_skipped:
                buffer.append(f"... [省略 {pending_skipped} 行上下文/噪声]\n")
                pending_skipped = 0
            buffer.append(line + "\n")
            in_hunk = True
            continue
        if line.startswith("+++") or line.startswith("---"):
            # 文件路径行：信息与上面的 diff --git 头重复，直接丢弃
            continue
        if line.startswith(("+", "-")):
            if pending_skipped:
                buffer.append(f"... [省略 {pending_skipped} 行上下文]\n")
                pending_skipped = 0
            # signal 只负责排序/导航，不能丢真实增删行。import、括号和删除行都可能
            # 改变语义，必须原样保留；上下文由 full.diff / hunk-context 提供。
            buffer.append(line + "\n")
            continue
        # 上下文行 / 反斜杠结尾标记等：只在 hunk 内计入省略统计，不落盘
        if in_hunk:
            skipped += 1
            pending_skipped += 1
    if pending_skipped:
        buffer.append(f"... [省略 {pending_skipped} 行上下文/噪声]\n")
    text = "".join(buffer)
    # 行数必须按实际落盘文本统计（含「... [省略 N 行]」标记行），
    # 否则索引里的 start_line/end_line 与 signal.diff 实际行号对不上。
    return text, text.count("\n"), skipped


def _build_signal_blocks(pairs: list[tuple[dict[str, Any], str]]) -> list[dict[str, Any]]:
    """一次性算出每个文件的 signal 块与统计，供后续四种产物复用。"""
    blocks: list[dict[str, Any]] = []
    for file_ctx, diff in pairs:
        text, lines, skipped = _signal_block(file_ctx, diff)
        blocks.append(
            {
                "path": file_ctx.get("path") or file_ctx.get("old_path") or "",
                "risk_score": file_ctx.get("risk_score", 0),
                "added": file_ctx.get("added", 0),
                "removed": file_ctx.get("removed", 0),
                "lines": lines,
                "skipped": skipped,
                "bytes": len(text.encode("utf-8")),
                "text": text,
            }
        )
    return blocks


def write_raw_diff_outputs(path: Path, pairs: list[tuple[dict[str, Any], str]]) -> dict[str, Any]:
    """Write raw diffs and <=8KB shards without signal-line filtering."""
    raw_dir = path.parent / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    _clean_dir_files(raw_dir)
    raw_diff_path = path.parent / "raw.diff"
    write_full_diff(raw_diff_path, pairs)
    lines = raw_diff_path.read_text(encoding="utf-8").splitlines(keepends=True)
    parts: list[dict[str, Any]] = []
    start = 0
    while start < len(lines):
        end = start
        used = 0
        while end < len(lines) and (
            used + len(lines[end].encode("utf-8")) <= SIGNAL_PART_MAX_BYTES or end == start
        ):
            used += len(lines[end].encode("utf-8"))
            end += 1
        part_path = raw_dir / ("part-" + str(len(parts) + 1).zfill(2) + ".diff")
        text = "".join(lines[start:end])
        part_path.write_text(text, encoding="utf-8", newline="\n")
        parts.append(
            {
                "name": part_path.name,
                "path": str(part_path),
                "bytes": len(text.encode("utf-8")),
                "start_line": start + 1,
                "end_line": end,
            }
        )
        start = end

    files: list[dict[str, Any]] = []
    for file_ctx, diff in pairs:
        old_path = file_ctx.get("old_path") or file_ctx.get("path") or ""
        new_path = file_ctx.get("path") or old_path
        raw_path = raw_dir / (safe_file_name(str(new_path)) + ".diff")
        text = f"diff --git a/{old_path} b/{new_path}\n{diff or ''}"
        if text and not text.endswith("\n"):
            text += "\n"
        raw_path.write_text(text, encoding="utf-8", newline="\n")
        files.append({"path": str(new_path), "raw_path": str(raw_path), "bytes": len(text.encode("utf-8"))})
    return {
        "raw_path": str(raw_diff_path),
        "raw_dir": str(raw_dir),
        "raw_parts": parts,
        "raw_files": files,
    }


def write_signal_outputs(path: Path, pairs: list[tuple[dict[str, Any], str]]) -> dict[str, Any]:
    """一次性落盘 signal 相关的全部读取产物（2026-09-29 新增，解决大 MR 读不完）。

    背景：MR !41247（35 文件 / +1962-8）的 signal.diff 达到 102060 bytes，超过单次
    工具输出上限，「首轮一次读完 signal.diff」的假设失效，模型退化成 15 次手工分块
    重读。根因是该 MR 新增内容几乎全是 Mapper SQL 信号行，signal 压缩率只有 1.2x
    （常规 MR 约 1.9x），过滤规则拿不到额外收益。

    产物：
      - signal.diff            全量信号行（供本地 grep / 精确定位）
      - signal-index.txt       每文件起始行号 + 风险分 + 增删行 + 分片名（先读这个）
      - signal/part-NN.diff    按字节上限切块，每块 <= SIGNAL_PART_MAX_BYTES，一次一块不截断
      - signal/<扁平名>.diff   单文件分片，只关心少数高风险文件时按需读

    :param path: signal.diff 落盘路径
    :param pairs: (文件上下文, 原始 diff) 列表，已按风险降序排序
    :return: 供 quick-context JSON 与 stdout 使用的统计字典
    """
    blocks = _build_signal_blocks(pairs)
    content = "".join(block["text"] for block in blocks)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    total_bytes = len(content.encode("utf-8"))

    # 单文件分片与索引行号必须在同一次遍历里算，否则行号与分片内容容易对不上
    aux_dir = path.parent / "signal"
    aux_dir.mkdir(parents=True, exist_ok=True)
    _clean_dir_files(aux_dir)
    files: list[dict[str, Any]] = []
    cursor = 1
    for block in blocks:
        shard_path = aux_dir / (safe_file_name(block["path"]) + ".diff")
        shard_path.write_text(block["text"], encoding="utf-8", newline="\n")
        end_line = cursor + max(block["lines"] - 1, 0)
        # 单文件分片自身也可能超过一次读取上限（实测 16798 / 14121 bytes 两个文件），
        # 超限时再按行切成 shard-<文件名>-NN.diff，保证「按文件读」这条路也不会被截断。
        sub_shards: list[dict[str, Any]] = []
        if block["bytes"] > SIGNAL_PART_MAX_BYTES:
            block_lines = block["text"].splitlines(keepends=True)
            start = 0
            sub_no = 1
            while start < len(block_lines):
                end = start
                used = 0
                while end < len(block_lines) and (
                    used + len(block_lines[end].encode("utf-8")) <= SIGNAL_PART_MAX_BYTES or end == start
                ):
                    used += len(block_lines[end].encode("utf-8"))
                    end += 1
                sub_path = aux_dir / (shard_path.stem + "-" + str(sub_no).zfill(2) + ".diff")
                sub_path.write_text("".join(block_lines[start:end]), encoding="utf-8", newline="\n")
                sub_shards.append(
                    {
                        "name": sub_path.name,
                        "path": str(sub_path),
                        "bytes": sub_path.stat().st_size,
                        "start_line": start + 1,
                        "end_line": end,
                    }
                )
                sub_no += 1
                start = end
        files.append(
            {
                "path": block["path"],
                "risk_score": block["risk_score"],
                "added": block["added"],
                "removed": block["removed"],
                "lines": block["lines"],
                "bytes": block["bytes"],
                "start_line": cursor,
                "end_line": end_line,
                "shard": shard_path.name,
                "shard_path": str(shard_path),
                "sub_shards": sub_shards,
            }
        )
        cursor = end_line + 1

    # 定长分块：按行贪心切块，保证每块 <= SIGNAL_PART_MAX_BYTES。
    # 不能按整文件打包：单个大文件（例如 100KB 的 Mapper SQL）会独自撑爆一块，
    # 又回到「读一块被截断」的老问题，所以必须允许在文件内部按行切开。
    all_lines = content.splitlines(keepends=True)
    line_bytes = [len(line.encode("utf-8")) for line in all_lines]
    parts: list[dict[str, Any]] = []
    start = 0
    while start < len(all_lines):
        end = start
        used = 0
        while end < len(all_lines) and (used + line_bytes[end] <= SIGNAL_PART_MAX_BYTES or end == start):
            used += line_bytes[end]
            end += 1
        # all_lines 的 [start, end) 对应 signal.diff 的第 start+1 行到第 end 行
        part_start_line = start + 1
        part_end_line = end
        covered = [
            item["path"]
            for item in files
            if item["end_line"] >= part_start_line and item["start_line"] <= part_end_line
        ]
        part_path = aux_dir / ("part-" + str(len(parts) + 1).zfill(2) + ".diff")
        text = "".join(all_lines[start:end])
        part_path.write_text(text, encoding="utf-8", newline="\n")
        parts.append(
            {
                "name": part_path.name,
                "path": str(part_path),
                "bytes": len(text.encode("utf-8")),
                "lines": end - start,
                "start_line": part_start_line,
                "end_line": part_end_line,
                "files": covered,
            }
        )
        start = end

    # 索引：先读它拿到「哪些文件值得看、各自在哪一块」，避免盲目读全量 signal.diff
    # 注意：索引里的 parts= 列依赖上面的 parts 计算结果，因此索引必须在分片切完之后写。
    index_path = path.parent / "signal-index.txt"
    index_buffer = [
        "# signal-index (2026-09-29)：先读本文件，再决定读哪些 signal/ 分片或 part-NN.diff",
        f"# total {len(files)} files, {total_bytes} bytes, single-read limit {SIGNAL_READ_LIMIT_BYTES} bytes",
        "# start_line/end_line 是 signal.diff 内的行号，不是源码行号；源码行号以 full.diff 为准",
        "# 单文件分片读法：signal/<path 里的 / 换成 __>.diff（例如 signal/a__b__C.java.diff）",
    ]
    # 先算出每个文件覆盖哪些 part，索引里直接给出 part 号，读之前不用自己换算
    file_parts: dict[str, list[int]] = {item["path"]: [] for item in files}
    for part_index, part in enumerate(parts, start=1):
        # 循环变量不能叫 path：会遮蔽函数参数 path（signal.diff 落盘路径），
        # 导致 stdout 打印出错误的 SIGNAL_DIFF 路径。
        for covered_path in part["files"]:
            if covered_path in file_parts and part_index not in file_parts[covered_path]:
                file_parts[covered_path].append(part_index)
    for item in files:
        part_text = ",".join("p" + str(no) for no in file_parts.get(item["path"], [])) or "-"
        index_buffer.append(
            f"{item['start_line']:>6}-{item['end_line']:<6} {item['bytes']:>7}B "
            f"risk={item['risk_score']:<3} +{item['added']}/-{item['removed']:<4} "
            f"parts={part_text:<7} {item['path']}"
        )
    index_content = "\n".join(index_buffer) + "\n"
    index_path.write_text(index_content, encoding="utf-8", newline="\n")

    # 摘要文件（2026-09-29 新增）：每个文件只列 hunk 头（@@ 行自带所在方法/SQL 上下文）
    # 与所属分片名。大 MR 分片可能十几个，先读摘要即可判断该看哪几个文件，
    # 不必把全部 part 读完——这是把「大 MR 读 13 次」压回「读 1 次摘要 + 少数分片」的关键。
    summary_path = path.parent / "signal-summary.txt"
    # 分诊文件必须自己能一次读完（实测工具单次输出约 1 万字符，超了会「保留头尾丢中间」）。
    # 所以分两段写：
    #   第一段 = 全部文件的紧凑一行（序号 + risk + 增删 + 分片 + 短名），一定放得下；
    #   第二段 = 在剩余预算内，按 risk 降序展开高风险文件的 hunk 头（@@ 行自带方法/SQL 上下文）。
    # 这样即使只读这一个文件，也能判断该去读哪几个单文件分片，不必把 14 个 part 全读完。
    summary_header = [
        "# signal-summary (2026-09-29)：全文件分诊 + 高风险文件 hunk 头（本文件保证一次读完）",
        "# 读法：读本文件 -> 选定文件 -> 只读 signal/<扁平名>.diff（超限文件读其二级分片）",
        "# 行号区间与完整路径见 signal-index.txt；源码行号以 full.diff 为准",
    ]
    summary_buffer = list(summary_header)
    summary_bytes = sum(len(line.encode("utf-8")) + 1 for line in summary_buffer)

    # 第一段：全文件紧凑行。用短名（保留模块内相对位置）避免长路径撑爆预算。
    for idx, item in enumerate(files, start=1):
        part_text = ",".join("p" + str(no) for no in file_parts.get(item["path"], [])) or "-"
        short_name = item["path"].split("/")[-1]
        summary_buffer.append(
            f"[{idx:02d}] risk={item['risk_score']:<3} +{item['added']}/-{item['removed']:<4} "
            f"{part_text:<7} {short_name}"
        )
        summary_bytes += len(summary_buffer[-1].encode("utf-8")) + 1

    # 第二段：剩余预算内展开 hunk 头（按 risk 降序，blocks 已排序）
    summary_buffer.append("")
    summary_buffer.append("# 以下按 risk 降序展开 hunk 头（@@ 行号 = 源码行号区间，尾部文字 = 所在方法/SQL）：")
    summary_bytes += len(summary_buffer[-1].encode("utf-8")) + 1
    expanded = 0
    for idx, (block, item) in enumerate(zip(blocks, files), start=1):
        hunks = re.findall(r"^@@.*$", block["text"], re.M)
        if not hunks:
            continue
        sub_text = ""
        if item.get("sub_shards"):
            sub_text = f" [需读二级分片 {len(item['sub_shards'])} 个]"
        head = f"## [{idx:02d}] {item['path'].split('/')[-1]} risk={item['risk_score']}{sub_text}"
        chunk = [head] + ["   " + h for h in hunks]
        chunk_bytes = sum(len(line.encode("utf-8")) + 1 for line in chunk)
        # 预留 400 bytes 给尾部「其余 N 个文件未展开」提示行，避免 summary 自身超限
        if summary_bytes + chunk_bytes > SIGNAL_PART_MAX_BYTES - 400:
            break
        summary_buffer.extend(chunk)
        summary_bytes += chunk_bytes
        expanded += 1
    if expanded < len(files):
        summary_buffer.append(
            f"# 其余 {len(files) - expanded} 个文件未展开 hunk 头（预算优先给高风险文件）；需要时按序号查 signal-index.txt 再读对应分片"
        )
    summary_content = "\n".join(summary_buffer) + "\n"
    summary_path.write_text(summary_content, encoding="utf-8", newline="\n")

    raw_outputs = write_raw_diff_outputs(path, pairs)
    return {
        "path": str(path),
        "lines": content.count("\n"),
        "bytes": total_bytes,
        "skipped": sum(block["skipped"] for block in blocks),
        "read_limit_bytes": SIGNAL_READ_LIMIT_BYTES,
        "part_max_bytes": SIGNAL_PART_MAX_BYTES,
        "one_read_ok": total_bytes <= SIGNAL_READ_LIMIT_BYTES,
        "index_path": str(index_path),
        "index_bytes": len(index_content.encode("utf-8")),
        "summary_path": str(summary_path),
        "summary_bytes": len(summary_content.encode("utf-8")),
        "aux_dir": str(aux_dir),
        "parts": parts,
        "files": files,
        **raw_outputs,
    }


def export_head_files(
    context: dict[str, Any],
    target_dir: Path,
    repo: Path | None = None,
) -> dict[str, Any]:
    """用一条批量流程把 MR head 版本的全部改动文件导出到本地目录。

    2026-09-24 新增。背景：审查经常需要看「改动后的完整文件」而不只是 diff，
    实测自动化轮对 head 快照文件重复读取（head.java 35 次、head.xml 19 次），
    且每个文件都要单独 git show 一次，每次都是一轮模型往返。

    这里一次性导出全部 head 文件，模型只需按需分块读本地文件，把「每文件一轮
    往返」压成「一次导出 + 少量分块读取」。全程只读：不建 worktree、不改仓库文件。

    :param context: build_context 的返回值，用于取 head_sha / source_branch / 改动文件列表
    :param target_dir: 导出目录，通常是 quick-context 同目录下的 head/
    :param repo: 审查基准仓库，默认 REVIEW_REPO
    :return: 含 dir / exported / skipped / errors 的统计信息
    """
    result: dict[str, Any] = {"dir": str(target_dir), "exported": 0, "skipped": [], "errors": []}
    repo = repo or REVIEW_REPO
    head_sha = (((context.get("mr") or {}).get("diff_refs") or {}).get("head_sha") or "").strip()
    source_branch = ((context.get("mr") or {}).get("source_branch") or "").strip()
    if not head_sha:
        result["errors"].append("缺少 head_sha，跳过 head 文件导出")
        return result
    if not repo.exists():
        result["errors"].append(f"审查基准仓库不存在：{repo}")
        return result

    def run_git_bytes(args: list[str]) -> tuple[int, bytes, str]:
        """执行只读 git 命令，返回 (退出码, 原始字节, stderr)。

        取字节而非文本：导出的是源文件原样内容，避免编码转换破坏非 UTF-8 文件。
        失败时返回错误文本，不抛异常打断审查主流程。
        """
        try:
            completed = subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True,
                timeout=GIT_TIMEOUT_SECONDS,
                check=False,
            )
            stderr = completed.stderr.decode("utf-8", errors="replace").strip()
            return completed.returncode, completed.stdout, stderr
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, b"", f"{type(exc).__name__}: {exc}"

    # head 提交不在本地对象库时才 fetch（只读；R2 禁止 worktree 操作）
    code, _, _ = run_git_bytes(["cat-file", "-e", f"{head_sha}^{{commit}}"])
    if code != 0 and source_branch:
        run_git_bytes(["fetch", "origin", source_branch])

    target_dir.mkdir(parents=True, exist_ok=True)
    _clean_dir_files(target_dir)
    for file_ctx in context.get("changed_files", []):
        path = file_ctx.get("path") or ""
        if not path:
            continue
        # 删除的文件在 head 版本不存在，无法导出，直接跳过
        if file_ctx.get("deleted_file"):
            result["skipped"].append(path)
            continue
        code, raw, err = run_git_bytes(["show", f"{head_sha}:{path}"])
        if code != 0:
            result["errors"].append(f"{path}: {err[:200]}")
            continue
        try:
            (target_dir / safe_file_name(path)).write_bytes(raw)
            result["exported"] += 1
        except OSError as exc:
            result["errors"].append(f"{path}: {type(exc).__name__}: {exc}")
    return result


def hunk_new_ranges(diff: str, pad: int) -> list[tuple[int, int]]:
    """把 diff 里的每个 hunk 换算成「新文件行号区间」，并向外扩 pad 行。

    只取新文件侧（`+` 后面的起始行与长度）：审查要看的上下文是改动后的真实文件，
    用 head 快照按这个区间切片即可，不需要再关心旧文件行号。
    """
    ranges: list[tuple[int, int]] = []
    for line in (diff or "").splitlines():
        match = HUNK_CONTEXT_HEADER_RE.match(line)
        if not match:
            continue
        start = int(match.group(3))
        length = int(match.group(4) or 1)
        if length <= 0:
            length = 1
        ranges.append((max(1, start - pad), start + length - 1 + pad))
    return ranges


def merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """合并重叠或相邻的行号区间，避免同一段代码被重复切出来。

    合并后相邻区间至少隔开 2 行，模型看到的是「几段不重叠的上下文」，
    比原始 hunk 列表更短，也更容易一次读完。
    """
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def split_full_diff_by_path(full_diff_path: Path) -> dict[str, str]:
    """把已落盘的 full.diff 拆成 {仓库相对路径: 该文件 diff}。

    hunk 上下文需要每个文件自己的 diff 才能算出 hunk 行号；full.diff 是预采集
    已经落盘的产物，直接复用比在内存里多传一份 pairs 更省事，也让缓存命中路径
    （build_context 直接返回 JSON、没有内存 pairs）同样能生成上下文。
    """
    result: dict[str, str] = {}
    try:
        content = full_diff_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    current: str | None = None
    buffer: list[str] = []
    for line in content.splitlines():
        if line.startswith("diff --git "):
            if current is not None:
                result[current] = "\n".join(buffer)
            # 取 b/ 后面的新路径；删除文件时只有 a/，回退到 a/
            marker = " b/"
            if marker in line:
                current = line.split(marker, 1)[1]
            elif " a/" in line:
                current = line.split(" a/", 1)[1]
            else:
                current = None
            buffer = []
            continue
        if current is not None:
            buffer.append(line)
    if current is not None:
        result[current] = "\n".join(buffer)
    return result


def export_hunk_contexts(
    changed_files: list[dict[str, Any]],
    full_diff_path: Path,
    target_dir: Path,
    head_dir: Path,
    pad: int = HUNK_CONTEXT_PAD_LINES,
) -> dict[str, Any]:
    """按 hunk 位置从 head 快照切出「带上下文的改动片段」，一次落盘。

    2026-10-13 新增。背景：signal.diff 只保留变更行，模型为了判断改动落在哪个
    方法 / 哪段 SQL 内部，必须回读 4000 行级的源文件；实测单轮 32 次调用里 17 次
    是这种「按区段补上下文」的读取（同一个 Mapper.xml 读了 12 次），每次都是一轮
    模型往返（当前约 26 秒）。这里在预采集阶段把每个 hunk 前后各 pad 行拼成片段，
    模型读 1 个文件即可覆盖全部改动点，把十几次往返压成 1~3 次。

    产物：hunk-context/<扁平名>.ctx（超过 HUNK_CONTEXT_MAX_BYTES 时切成
    <扁平名>-NN.ctx），行号前缀便于行评论定位。落盘失败只告警，不阻断主流程。

    :param changed_files: build_context 返回的改动文件列表（按风险降序）
    :param full_diff_path: 预采集落盘的 full.diff，用于还原每个文件自己的 diff
    :param target_dir: hunk-context 输出目录
    :param head_dir: head 快照目录（同一套扁平文件名）
    :param pad: 每个 hunk 前后各保留的上下文行数
    :return: 含 dir / files / bytes / skipped 的统计字典
    """
    result: dict[str, Any] = {"dir": str(target_dir), "pad_lines": pad, "files": [], "bytes": 0, "skipped": []}
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        _clean_dir_files(target_dir)
    except OSError as exc:
        result["skipped"].append(f"{type(exc).__name__}: {exc}")
        return result

    diff_by_path = split_full_diff_by_path(full_diff_path)
    if not diff_by_path:
        result["skipped"].append(f"无法从 full.diff 解析改动：{full_diff_path}")
        return result

    for file_ctx in changed_files:
        path = file_ctx.get("path") or ""
        if not path:
            continue
        diff = diff_by_path.get(path, "")
        if not diff:
            result["skipped"].append(path)
            continue
        # 删除的文件在 head 版本不存在，无上下文可切
        if file_ctx.get("deleted_file"):
            result["skipped"].append(path)
            continue
        head_path = head_dir / safe_file_name(path)
        if not head_path.exists():
            result["skipped"].append(path)
            continue
        ranges = merge_ranges(hunk_new_ranges(diff, pad))
        if not ranges:
            result["skipped"].append(path)
            continue
        # 超大 MR 保护：段数超上限时只保留前 N 段，并在头部标注省略数量，
        # 避免 ctx 文件数与 prompt 映射行随 hunk 数线性膨胀。
        omitted_ranges = 0
        if len(ranges) > HUNK_CONTEXT_MAX_RANGES:
            omitted_ranges = len(ranges) - HUNK_CONTEXT_MAX_RANGES
            ranges = ranges[:HUNK_CONTEXT_MAX_RANGES]
        try:
            source_lines = head_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            result["skipped"].append(f"{path}: {type(exc).__name__}: {exc}")
            continue

        buffer: list[str] = []
        if omitted_ranges:
            buffer.append(
                f"# {path}：改动点较多，此处只列出前 {HUNK_CONTEXT_MAX_RANGES} 段，"
                f"省略 {omitted_ranges} 段；需要时按 full.diff 行号去 head 快照补读。"
            )
        for start, end in ranges:
            # 区间可能超出文件尾部（diff 行号与实际文件不一致时保守裁剪）
            real_end = min(end, len(source_lines))
            if real_end < start:
                continue
            buffer.append(f"=== {path} L{start}-{real_end} ===")
            for lineno in range(start, real_end + 1):
                buffer.append(f"{lineno:>6}| {source_lines[lineno - 1]}")
        if not buffer:
            result["skipped"].append(path)
            continue

        text = "\n".join(buffer) + "\n"
        raw = text.encode("utf-8")
        flat = safe_file_name(path)
        shards: list[dict[str, Any]] = []
        if len(raw) <= HUNK_CONTEXT_MAX_BYTES:
            out_path = target_dir / (flat + ".ctx")
            out_path.write_bytes(raw)
            shards.append({"name": out_path.name, "path": str(out_path), "bytes": len(raw)})
        else:
            # 超限时按行贪心切块，保证每片一次读完不截断
            lines = text.splitlines(keepends=True)
            start_idx = 0
            shard_no = 1
            while start_idx < len(lines):
                end_idx = start_idx
                used = 0
                while end_idx < len(lines) and (
                    used + len(lines[end_idx].encode("utf-8")) <= HUNK_CONTEXT_MAX_BYTES or end_idx == start_idx
                ):
                    used += len(lines[end_idx].encode("utf-8"))
                    end_idx += 1
                out_path = target_dir / (flat + "-" + str(shard_no).zfill(2) + ".ctx")
                out_path.write_text("".join(lines[start_idx:end_idx]), encoding="utf-8", newline="\n")
                shards.append({"name": out_path.name, "path": str(out_path), "bytes": out_path.stat().st_size})
                shard_no += 1
                start_idx = end_idx
        result["bytes"] += sum(shard["bytes"] for shard in shards)
        result["files"].append(
            {
                "path": path,
                "risk_score": file_ctx.get("risk_score", 0),
                "ranges": len(ranges),
                "omitted_ranges": omitted_ranges,
                "shards": shards,
            }
        )
    return result


def default_output_path_for_iid(iid: int | str) -> Path:
    return default_quick_context_path(iid, output_root=DEFAULT_OUTPUT_ROOT)


def collector_options(
    diff_excerpt_chars: int,
    include_raw_diff: bool,
    max_review_files: int,
    metadata_only_low_risk: bool,
) -> dict[str, Any]:
    return {
        "collector_version": COLLECTOR_VERSION,
        "diff_excerpt_chars": diff_excerpt_chars,
        "include_raw_diff": include_raw_diff,
        "max_review_files": max_review_files,
        "metadata_only_low_risk": metadata_only_low_risk,
        "effective_change_filter_v2": True,
    }


def _requirement_snapshot_fingerprint(requirement_prefetch: dict[str, Any] | None) -> str:
    if not isinstance(requirement_prefetch, dict):
        return ""
    return str(requirement_prefetch.get("requirement_sha256") or "")


def load_cached_context(
    cache_path: Path,
    review_identity: dict[str, Any],
    requirement_prefetch: dict[str, Any] | None,
    options: dict[str, Any],
    refresh: bool,
    full_diff_path: Path | None = None,
    signal_diff_path: Path | None = None,
    raw_diff_path: Path | None = None,
    signal_index_path: Path | None = None,
) -> dict[str, Any] | None:
    """Reuse a snapshot only when full refs, protocol, fingerprints and artifacts all match."""
    if refresh or not cache_path.exists():
        return None
    if not review_coverage.review_identity_complete(review_identity):
        return None
    required_artifacts = [full_diff_path, signal_diff_path, raw_diff_path, signal_index_path]
    if any(path is None or not path.exists() for path in required_artifacts):
        return None
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(cached, dict):
        return None
    if cached.get("collector_options") != options:
        return None
    cached_identity = cached.get("review_identity") or {}
    if not review_coverage.review_identity_complete(cached_identity):
        return None
    if cached_identity.get("version_key") != review_identity.get("version_key"):
        return None
    snapshot = cached.get("snapshot") or {}
    if snapshot.get("complete") is not True:
        return None
    if snapshot.get("protocol_version") != COLLECTOR_VERSION:
        return None
    if snapshot.get("version_key") != review_identity.get("version_key"):
        return None
    if not str(snapshot.get("file_patch_fingerprint") or ""):
        return None
    if str(snapshot.get("requirement_fingerprint") or "") != _requirement_snapshot_fingerprint(requirement_prefetch):
        return None
    expected_snapshot_fingerprint = review_coverage.build_snapshot_fingerprint(
        cached_identity,
        str(snapshot.get("file_patch_fingerprint") or ""),
        str(snapshot.get("requirement_fingerprint") or ""),
        str(snapshot.get("artifact_fingerprint") or ""),
    )
    if snapshot.get("snapshot_fingerprint") != expected_snapshot_fingerprint:
        return None
    cached_artifact_fingerprint = artifact_fingerprint([full_diff_path, signal_diff_path, raw_diff_path, signal_index_path])
    if not cached_artifact_fingerprint or snapshot.get("artifact_fingerprint") != cached_artifact_fingerprint:
        return None
    manifest = cached.get("coverage_manifest") or {}
    if not manifest or manifest.get("fingerprint") != snapshot.get("coverage_manifest_fingerprint"):
        return None
    if manifest.get("snapshot_fingerprint") != snapshot.get("snapshot_fingerprint"):
        return None
    integrity = cached.get("prefetch_integrity") or {}
    if integrity.get("ok") is not True or integrity.get("manifest_verified") is not True:
        return None
    if integrity.get("diff_unavailable_files") or integrity.get("patch_incomplete_files"):
        return None
    cached.setdefault("cache", {})
    cached["cache"].update(
        {
            "hit": True,
            "path": str(cache_path),
            "reason": "same full review identity, protocol, requirement, patch fingerprint and artifacts",
            "review_identity_key": review_identity.get("version_key"),
        }
    )
    return cached

def prefetch_requirement_context(
    *,
    mr_url: str,
    ids: dict[str, Any],
    head_sha: str,
    output_path: Path | None,
    config_path: Path,
) -> dict[str, Any]:
    """预采集 task/bug 需求，并把完整正文写入独立文件。

    quick-context 只保存路径、状态和校验信息，避免把禅道正文反复塞进模型上下文。
    有 task/bug 编号时，批准门禁要求 required=true 且 ok=true。
    """
    task_ids = [str(item) for item in (ids.get("task_ids") or [])]
    bug_ids = [str(item) for item in (ids.get("bug_ids") or [])]
    required = bool(task_ids or bug_ids)
    info: dict[str, Any] = {
        "required": required,
        "ok": not required,
        "status": "not_applicable" if not required else "pending",
        "path": "",
        "requirement_sha256": "",
        "head_sha": head_sha,
        "task_ids": task_ids,
        "bug_ids": bug_ids,
        "error": "",
    }
    if not required:
        return info
    if output_path is None:
        info.update({"ok": False, "status": "error", "error": "缺少 requirement 输出路径"})
        return info
    if not REQUIREMENT_SCRIPT.exists():
        info.update({"ok": False, "status": "error", "error": f"未找到需求预采集脚本：{REQUIREMENT_SCRIPT}"})
        return info

    stdout = ""
    stderr = ""
    payload: dict[str, Any] = {}
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(REQUIREMENT_SCRIPT),
                "--mr-url",
                mr_url,
                "--gitlab-config",
                str(config_path),
            ],
            capture_output=True,
            timeout=REQUIREMENT_TIMEOUT_SECONDS,
            check=False,
        )
        stdout = completed.stdout.decode("utf-8", errors="replace").strip()
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        if stdout:
            start = stdout.find("{")
            end = stdout.rfind("}")
            if start >= 0 and end >= start:
                payload = json.loads(stdout[start : end + 1])
        found_ids = {
            ("task", str(item.get("id"))) for item in (payload.get("tasks") or []) if item.get("id") is not None
        }
        found_ids.update({
            ("bug", str(item.get("id"))) for item in (payload.get("bugs") or []) if item.get("id") is not None
        })
        expected_ids = {("task", item) for item in task_ids} | {("bug", item) for item in bug_ids}
        status = str(payload.get("status") or ("error" if completed.returncode else "fail"))
        ok = completed.returncode == 0 and status == "success" and expected_ids == found_ids
        if not ok:
            error = stderr or str(payload.get("message") or "")
            if not error and payload.get("failures"):
                error = json.dumps(payload.get("failures"), ensure_ascii=False)
            info.update({"ok": False, "status": status, "error": error[:2000] or "需求预采集未返回成功结果"})
        else:
            info.update({"ok": True, "status": status})
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        info.update({"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}"})

    info["path"] = str(output_path)
    info["requirement_sha256"] = hashlib.sha256(stdout.encode("utf-8")).hexdigest() if stdout else ""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "prefetch": info,
        "payload": payload,
        "stderr": stderr[-2000:],
    }
    output_path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    return info


def build_context(
    mr_url: str,
    config_path: Path,
    diff_excerpt_chars: int,
    include_raw_diff: bool,
    max_review_files: int,
    metadata_only_low_risk: bool,
    cache_path: Path | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    parsed = parse_mr_url(mr_url)
    config = load_config(config_path)
    gitlab_url = parsed["gitlab_url"] or config.get("url")
    token = token_from_env() or config.get("token", "")
    if not token:
        raise SystemExit("缺少 GitLab token：请在 config.ini 或 GLAB_TOKEN/GITLAB_TOKEN/GITLAB_PRIVATE_TOKEN 中配置")

    project_encoded = parsed["project_encoded"]
    iid = parsed["iid"]
    mr = api_get(gitlab_url, token, f"/projects/{project_encoded}/merge_requests/{iid}")
    options = collector_options(
        diff_excerpt_chars=diff_excerpt_chars,
        include_raw_diff=include_raw_diff,
        max_review_files=max_review_files,
        metadata_only_low_risk=metadata_only_low_risk,
    )
    diff_refs = mr.get("diff_refs") or {}
    review_identity = review_coverage.build_review_identity(parsed["project"], iid, diff_refs, COLLECTOR_VERSION)
    head_sha = str(review_identity.get("head_sha") or "")
    source_branch = mr.get("source_branch", "")
    title = mr.get("title", "")
    description = mr.get("description", "") or ""
    ids = extract_ids(source_branch, title, description)
    requirement_path = (cache_path.parent / f"mr-{iid}-requirement.json") if cache_path else None
    full_diff_path = (cache_path.parent / "full.diff") if cache_path else None
    signal_diff_path = (cache_path.parent / "signal.diff") if cache_path else None
    raw_diff_path = (cache_path.parent / "raw.diff") if cache_path else None
    signal_index_path = (cache_path.parent / "signal-index.txt") if cache_path else None
    current_requirement_prefetch: dict[str, Any] | None = None
    if cache_path and review_coverage.review_identity_complete(review_identity):
        current_requirement_prefetch = prefetch_requirement_context(
            mr_url=mr.get("web_url") or parsed["web_url"],
            ids=ids,
            head_sha=head_sha,
            output_path=requirement_path,
            config_path=config_path,
        )
        cached = load_cached_context(
            cache_path,
            review_identity,
            current_requirement_prefetch,
            options,
            refresh,
            full_diff_path,
            signal_diff_path,
            raw_diff_path,
            signal_index_path,
        )
        if cached is not None:
            cached["requirement_prefetch"] = current_requirement_prefetch
            cached.setdefault("audit_gates", [])
            requirement_gate = "存在 task/bug 编号时 requirement_prefetch.ok 必须为 true；结构化覆盖和快照指纹必须一致。"
            if requirement_gate not in cached["audit_gates"]:
                cached["audit_gates"].append(requirement_gate)
            cached.setdefault("notes", [])
            requirement_note = "缓存命中要求完整 review identity、采集协议、requirement fingerprint、patch fingerprint 与产物全部一致。"
            if requirement_note not in cached["notes"]:
                cached["notes"].append(requirement_note)
            return cached

    changes_payload = api_get(gitlab_url, token, f"/projects/{project_encoded}/merge_requests/{iid}/changes")
    changes = changes_payload.get("changes", [])
    diff_manifest = verify_diff_manifest(
        gitlab_url=gitlab_url,
        token=token,
        project_encoded=project_encoded,
        iid=iid,
        head_sha=head_sha,
        base_sha=(((mr.get("diff_refs") or {}).get("base_sha")) or "").strip(),
        start_sha=(((mr.get("diff_refs") or {}).get("start_sha")) or "").strip(),
        changes=changes,
    )
    recovered_diffs, recovered_paths, diff_recovery_errors = recover_missing_diffs(
        gitlab_url=gitlab_url,
        token=token,
        project_encoded=project_encoded,
        iid=iid,
        head_sha=head_sha,
        base_sha=(((mr.get("diff_refs") or {}).get("base_sha")) or "").strip(),
        source_branch=mr.get("source_branch") or "",
        start_sha=(((mr.get("diff_refs") or {}).get("start_sha")) or "").strip(),
        changes=changes,
    )
    prefetched_discussions: list[dict[str, Any]] | None = None
    discussion_protected_files: list[str] = []
    try:
        prefetched_discussions = fetch_mr_discussions_all(gitlab_url, token, project_encoded, iid)
        discussion_protected_files = extract_protected_discussion_files(prefetched_discussions)
    except Exception:  # noqa: BLE001 - 讨论拉取失败不阻断基础 diff 预采集
        prefetched_discussions = None
        discussion_protected_files = []

    effective_changes, master_sync_filter = filter_dev_master_synced_changes(
        repo=REVIEW_REPO,
        project=parsed["project"],
        iid=iid,
        base_sha=(((mr.get("diff_refs") or {}).get("base_sha")) or "").strip(),
        start_sha=(((mr.get("diff_refs") or {}).get("start_sha")) or "").strip(),
        head_sha=head_sha,
        source_branch=mr.get("source_branch") or "",
        target_branch=str(mr.get("target_branch") or ""),
        changes=changes,
        extra_protected_files=discussion_protected_files,
    )
    mixed_branch_hunks = master_sync_filter.get("mixed_branch_hunks") or {}

    changed_file_pairs: list[tuple[dict[str, Any], str]] = []
    totals = {
        "added": 0,
        "removed": 0,
        "files": len(effective_changes),
        "raw_gitlab_files": len(changes),
        "excluded_master_synced_files": int(master_sync_filter.get("excluded_file_count") or 0),
        "patch_trimmed_files": int(master_sync_filter.get("patch_trimmed_file_count") or 0),
        "diff_recovered": len(recovered_paths),
        "diff_unavailable": 0,
        "patch_incomplete": 0,
    }
    for item in effective_changes:
        path = item.get("new_path") or item.get("old_path") or ""
        norm_path = path.replace("\\", "/").strip()
        recovered_patch = recovered_diffs.get(norm_path)
        # 若该文件已被增量 Patch 裁剪，优先使用裁剪后的增量 diff；否则回退恢复或原始 diff
        if "_gitlab_raw_commentable_lines" in item:
            diff = str(item.get("diff") or "")
        else:
            diff = recovered_patch if recovered_patch is not None else str(item.get("diff") or "")
        added, removed = count_diff_lines(diff)
        totals["added"] += added
        totals["removed"] += removed
        raw_commentable_allow = item.get("_gitlab_raw_commentable_lines")
        parsed_commentable = parse_commentable_lines(diff)
        if isinstance(raw_commentable_allow, list):
            allow_set = set(raw_commentable_allow)
            commentable = [ln for ln in parsed_commentable if ln in allow_set]
        else:
            commentable = parsed_commentable
        risk_score, risk_labels = risk_for_file(path, diff)
        change_kind = review_coverage.classify_change(item, diff)
        patch_state = patch_content_state(
            item,
            diff,
            patch_source={} if (recovered_patch is not None or "_gitlab_raw_commentable_lines" in item) else None,
        )
        diff_unavailable = not bool(patch_state["complete"])
        if diff_unavailable:
            totals["diff_unavailable"] += 1
            totals["patch_incomplete"] += 1
            risk_score = max(risk_score, DIFF_UNAVAILABLE_RISK_SCORE)
            if "diff-unavailable" not in risk_labels:
                risk_labels = sorted(set(risk_labels) | {"diff-unavailable"})
        elif change_kind in {"binary", "pure_rename"}:
            risk_score = max(risk_score, 24)
            special_label = "special-" + change_kind
            if special_label not in risk_labels:
                risk_labels = sorted(set(risk_labels) | {special_label})
        review_hints = review_hints_for_file(path, diff, risk_labels)
        if item.get("_recheck_unmodified_finding"):
            review_hints.setdefault("gates", []).insert(
                0,
                "该文件在本轮增量提交中未修改，仅因上一轮已审版本在此文件留有待处理中高风险项而保留复核；请仅核对原问题是否仍成立，严禁在该文件扩审其他历史代码。",
            )
        if item.get("_conflict_resolution_only"):
            review_hints.setdefault("gates", []).insert(
                0,
                "该文件仅在合并上游分支解决冲突时发生修改；请仅核对冲突合并处是否有语法错误或代码误删，严禁重审已通过的既有业务逻辑。",
            )
        if item.get("_pure_merge_anchor"):
            review_hints.setdefault("gates", []).insert(
                0,
                "本轮提交仅为已通过版本之上的无冲突上游分支同步合并，无任何新造业务代码；确认无异常后直接放行。",
            )
        if norm_path in mixed_branch_hunks:
            hunk_tip = ", ".join(mixed_branch_hunks[norm_path])
            review_hints.setdefault("gates", []).insert(
                0,
                f"该文件同时含 origin/master 已合入改动与本分支改动；本分支相对 origin/master 真实修改区块：{hunk_tip}。请仅聚焦本分支改动，勿将上游改动误判为混入无关任务。",
            )
        file_ctx = {
            "path": path,
            "old_path": item.get("old_path"),
            "new_file": bool(item.get("new_file")),
            "renamed_file": bool(item.get("renamed_file")),
            "deleted_file": bool(item.get("deleted_file")),
            "binary": bool(item.get("binary")),
            "change_kind": change_kind,
            "generated_or_lock": is_generated(path),
            "added": added,
            "removed": removed,
            "diff_available": not diff_unavailable,
            "diff_unavailable": bool(diff_unavailable),
            "patch_complete": bool(patch_state["complete"]),
            "patch_reviewable": bool(patch_state["reviewable"]),
            "patch_state": str(patch_state["state"]),
            "patch_state_reason": str(patch_state["reason"]),
            "diff_recovered": path in recovered_paths,
            "risk_score": risk_score,
            "risk_labels": risk_labels,
            "hunks": hunk_headers(diff),
            "commentable_lines": commentable[:300],
            "commentable_ranges": compact_ranges(commentable),
            "review_hints": review_hints,
            "semantic_checks": review_coverage.semantic_checks_for_file(path, diff),
        }
        changed_file_pairs.append((file_ctx, diff))

    changed_file_pairs.sort(key=lambda pair: (pair[0]["risk_score"], pair[0]["added"] + pair[0]["removed"]), reverse=True)

    # 全量 diff 一次性落盘：审查时只需 1~2 次分块读取即可覆盖所有变更，
    # 避免模型对单个文件反复 git show / Get-Content（实测 99 次工具调用 / 26 分钟）。
    # 落盘失败不影响主流程，只记录状态，quick-context 仍可正常使用。
    full_diff_written = 0
    full_diff_error = ""
    if full_diff_path is not None:
        try:
            full_diff_written = write_full_diff(full_diff_path, changed_file_pairs)
        except OSError as exc:
            full_diff_error = f"{type(exc).__name__}: {exc}"

    # 信号行压缩版 diff 一次性落盘：只留会改变审查判断的 +/- 行（丢弃 import / 纯注释 /
    # 纯括号与上下文行），让首轮 1 次工具调用就能读完，不再被输出上限截断后重读。
    # 落盘失败同样不影响主流程，只记录状态。
    signal_diff_info: dict[str, Any] = {
        "path": str(signal_diff_path) if signal_diff_path else "",
        "lines": 0,
        "bytes": 0,
        "skipped": 0,
        "error": "",
    }
    if signal_diff_path is not None:
        try:
            # write_signal_outputs 一次落盘 signal.diff + signal-index.txt + signal/part-NN.diff
            # + signal/<扁平名>.diff 四种产物；大 MR 读 signal.diff 会被截断，索引/分片是唯一
            # 能一次读完的入口（2026-09-29 改造）。
            signal_diff_info.update(write_signal_outputs(signal_diff_path, changed_file_pairs))
        except OSError as exc:
            signal_diff_info["error"] = f"{type(exc).__name__}: {exc}"

    max_review_files = max(0, max_review_files)
    for index, (file_ctx, diff) in enumerate(changed_file_pairs):
        include_excerpt = False
        if include_raw_diff:
            include_excerpt = True
            file_ctx["diff_excerpt"] = diff
        elif diff_excerpt_chars > 0:
            include_excerpt = (not metadata_only_low_risk) or index < max_review_files
            if include_excerpt:
                file_ctx["diff_excerpt"] = truncate_diff(diff, diff_excerpt_chars)
        file_ctx["diff_excerpt_included"] = include_excerpt

    changed_files = [pair[0] for pair in changed_file_pairs]
    changed_files.sort(key=lambda item: (item["risk_score"], item["added"] + item["removed"]), reverse=True)
    requirement_prefetch = current_requirement_prefetch or prefetch_requirement_context(
        mr_url=mr.get("web_url") or parsed["web_url"],
        ids=ids,
        head_sha=head_sha,
        output_path=requirement_path,
        config_path=config_path,
    )
    requirement_doc: dict[str, Any] | None = None
    requirement_doc_path = str(requirement_prefetch.get("path") or "")
    if requirement_doc_path and Path(requirement_doc_path).exists():
        try:
            loaded_requirement = json.loads(Path(requirement_doc_path).read_text(encoding="utf-8"))
            requirement_doc = loaded_requirement if isinstance(loaded_requirement, dict) else None
        except (OSError, json.JSONDecodeError):
            requirement_doc = None
    coverage_inputs: list[dict[str, Any]] = []
    for file_ctx, diff in changed_file_pairs:
        coverage_input = dict(file_ctx)
        coverage_input["diff_content"] = diff
        coverage_inputs.append(coverage_input)
    patch_fingerprint = file_patch_fingerprint(changed_file_pairs)
    requirement_fingerprint = _requirement_snapshot_fingerprint(requirement_prefetch)
    snapshot_artifact_fingerprint = artifact_fingerprint([full_diff_path, signal_diff_path, raw_diff_path, signal_index_path])
    snapshot_fingerprint = review_coverage.build_snapshot_fingerprint(
        review_identity,
        patch_fingerprint,
        requirement_fingerprint,
        snapshot_artifact_fingerprint,
    )
    coverage_manifest = review_coverage.build_coverage_manifest(
        coverage_inputs,
        requirement_prefetch,
        requirement_doc,
        snapshot_fingerprint=snapshot_fingerprint,
    )
    snapshot_complete = bool(
        review_coverage.review_identity_complete(review_identity)
        and diff_manifest.get("ok")
        and totals["patch_incomplete"] == 0
    )
    snapshot = {
        "complete": snapshot_complete,
        "protocol_version": COLLECTOR_VERSION,
        "version_key": review_identity.get("version_key") or "",
        "file_patch_fingerprint": patch_fingerprint,
        "requirement_fingerprint": requirement_fingerprint,
        "snapshot_fingerprint": snapshot_fingerprint,
        "coverage_manifest_fingerprint": coverage_manifest.get("fingerprint") or "",
        "artifact_fingerprint": snapshot_artifact_fingerprint,
    }

    return {
        "collector_options": options,
        "cache": {"hit": False},
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": parsed["project"],
        "mr": {
            "iid": iid,
            "title": title,
            "state": mr.get("state"),
            "author": (mr.get("author") or {}).get("name") or (mr.get("author") or {}).get("username"),
            "source_branch": source_branch,
            "target_branch": mr.get("target_branch"),
            "web_url": mr.get("web_url") or parsed["web_url"],
            "changes_count": mr.get("changes_count"),
            "merge_status": mr.get("merge_status"),
            "detailed_merge_status": mr.get("detailed_merge_status"),
            "diff_refs": mr.get("diff_refs") or {},
        },
        "ids": ids,
        "requirement_prefetch": requirement_prefetch,
        "master_sync_filter": master_sync_filter,
        "totals": totals,
        "review_identity": review_identity,
        "snapshot": snapshot,
        "prefetch_integrity": {
        "ok": totals["patch_incomplete"] == 0 and bool(diff_manifest.get("ok")),
        "manifest_verified": bool(diff_manifest.get("ok")),
        "manifest_source": str(diff_manifest.get("source") or ""),
        "manifest_missing_files": diff_manifest.get("missing_files") or [],
        "manifest_extra_files": diff_manifest.get("extra_files") or [],
        "manifest_errors": diff_manifest.get("errors") or [],
            "diff_recovered_files": recovered_paths,
            "diff_unavailable_files": [item["path"] for item in changed_files if not item.get("diff_available", True)],
            "patch_incomplete_files": [item["path"] for item in changed_files if not item.get("patch_complete", True)],
            "manual_review_files": [item["path"] for item in changed_files if item.get("patch_complete") and not item.get("patch_reviewable")],
            "errors": diff_recovery_errors,
        },
    "coverage_manifest": coverage_manifest,
        # full.diff 落盘信息：审查流程按此路径一次读完全部变更，不要再逐文件重取
        "full_diff": {
            "path": str(full_diff_path) if full_diff_path else "",
            "file_count": full_diff_written,
            "bytes": full_diff_path.stat().st_size if (full_diff_path and full_diff_path.exists()) else 0,
            "error": full_diff_error,
        },
        # signal.diff 落盘信息：首轮优先读这个（体积约为 full.diff 的 1/2），
        # 只有需要确认上下文时才回读 full.diff 对应区段
        "signal_diff": signal_diff_info,
        "review_order": [item["path"] for item in changed_files[:20]],
        "high_risk_files": [item for item in changed_files if item["risk_score"] >= 24][:20],
        "changed_files": changed_files,
        "audit_gates": [
            "结论为可以合并前，至少证明一条 需求/bug -> 入口 -> service -> mapper/API/MQ/job -> 返回/状态/页面 的真实闭环。",
            "Bugfix MR 必须读取 bug/task 正文和最近评论；只有 task_ids 为空但 bug_ids 非空时，也必须拉取禅道 Bug。",
            "XML/Mapper 改动必须搜索 mapper id 或接口方法调用方，确认改动命中真实执行 SQL。",
            "字段/配置/DTO/Entity 改动必须检查保存、查询、回显、导入、导出、缓存刷新和默认值。",
            "权限、凭证、token、secret、远程 controller 改动必须单独检查鉴权边界和敏感字段暴露。",
            "平台批量 API / MQ / Job 改动必须检查部分成功、顺序映射、幂等、重试和任务中心结果汇总。",
            "prefetch_integrity 不为 ok 时禁止给出可以合并结论或自动批准；必须先恢复 diff，仍缺失则报告 blocked。",
            "所有 diff-unavailable 或高风险文件必须逐文件给出覆盖状态；核心 Service/Job/Controller 未审时不得自动批准。",
            "存在 task/bug 编号时 requirement_prefetch.ok 必须为 true；报告必须包含需求验收矩阵，未读或读取失败不得自动批准。",
        "自动批准必须按 quick-context.coverage_manifest 逐项写结构化覆盖结果；只写 Markdown 标题或口头声明不算完成。",
        "signal.diff 仅用于排序/导航；实际增删行与完整上下文以 raw.diff/raw 分片、full.diff 和 hunk-context 为准。",
        ],
        "notes": [
            "默认按 risk_score 降序审查；generated_or_lock 文件通常只看是否异常改动。",
            "commentable_lines 只包含 GitLab diff 中新增/修改行，可用于行评论定位。",
            "默认只为风险排序前 max_review_files 个文件写入 diff_excerpt；低风险文件只保留元数据，避免大 MR JSON 过大。",
            "diff_excerpt 可能被截断；需要完整上下文时再对单个高风险文件读取本地代码或用 --include-raw-diff/--include-low-risk-diff 重新采集。",
            "若输出文件里 head_sha 和采集参数未变化，默认复用缓存；需要重新拉取 /changes 时使用 --refresh。",
            "review_hints.gates 是防漏检最低检查项；不满足时不要直接给“可以合并”。",
        "存在 task/bug 编号时，requirement_prefetch.path 指向预采集需求正文；测试断言不能替代需求口径。",
        "coverage_manifest.required_units 为全部变更文件；高风险/语义风险文件还包含必审 hunk ID。",
        "requirement_decomposition.ready=false 时必须人工拆分需求，不得自动批准。",
        ],
        # 仅用于当次运行内存内复用，避免 export_discussions_digest 再次重复请求 GitLab API；
        # main() 在落盘 quick-context.json 前会 pop 清除该临时键。
        "_prefetched_discussions": prefetched_discussions,
    }


def default_output_path(context: dict[str, Any]) -> Path:
    iid = context.get("mr", {}).get("iid", "unknown")
    return default_output_path_for_iid(iid)


DISCUSSION_AUTO_MARKER = "代码审查自动生成"
DISCUSSION_CODEX_MARKER_RE = re.compile(r"<!--\s*codex-review:v=[^;]+;k=([^>\s]+)\s*-->")
DISCUSSION_OTHER_AI_MARKERS = (
    "AI 审查",
    "[blocking]",
    "code-review-trade:",
    "### 🔴 [P0]",
    "### 🟠 [P1]",
    "### 🟡 [P2]",
    "[P0][blocking]",
    "[P1][blocking]",
    "[P2][blocking]",
)


def _clean_discussion_title(body: str) -> str:
    """提取评论首行标题并剥离 Markdown 标题符号与风险徽章。"""
    first_line = str(body or "").strip().splitlines()[0] if str(body or "").strip() else ""
    cleaned = re.sub(r"^\s*#{1,6}\s*(?:[\U0001F300-\U0001FAFF]+\s*)?", "", first_line)
    cleaned = re.sub(r"^\[[^\]]+\]\s*", "", cleaned).strip()
    return (cleaned or first_line)[:140]


def _classify_discussion_source(body: str) -> str:
    """区分讨论来源：本系统自动审查、其他 AI 审查工具或人工评论。"""
    text = str(body or "")
    if DISCUSSION_AUTO_MARKER in text or DISCUSSION_CODEX_MARKER_RE.search(text):
        return "self_auto"
    if any(marker in text for marker in DISCUSSION_OTHER_AI_MARKERS):
        return "other_ai"
    return "human"


def _compact_note_text(body: str, limit: int = 420) -> str:
    """裁剪单条讨论正文并去除隐藏 HTML 注释标记，保留可读核心内容。"""
    cleaned = DISCUSSION_CODEX_MARKER_RE.sub("", str(body or ""))
    cleaned = re.sub(r"<!--.*?-->", "", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"\r\n?", "\n", cleaned).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit].rstrip() + "…"


def fetch_mr_discussions_all(
    gitlab_url: str,
    token: str,
    project_encoded: str,
    iid: int,
) -> list[dict[str, Any]]:
    """分页拉取 MR 全部讨论线程，避免默认 per_page=20 遗漏作者回复。"""
    discussions: list[dict[str, Any]] = []
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    page = 1
    per_page = 100
    while True:
        url = (
            f"{gitlab_url.rstrip('/')}/api/v4/projects/{project_encoded}"
            f"/merge_requests/{iid}/discussions?per_page={per_page}&page={page}"
        )
        req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
        with opener.open(req, timeout=25) as response:
            chunk = json.loads(response.read().decode("utf-8"))
            next_page = (response.headers.get("X-Next-Page") or "").strip() if response.headers else ""
        if not isinstance(chunk, list) or not chunk:
            break
        discussions.extend(chunk)
        if next_page:
            parsed_next = int(next_page)
            if parsed_next <= page:
                break
            page = parsed_next
            continue
        if len(chunk) < per_page:
            break
        page += 1
    return discussions


def build_discussions_digest(
    discussions: list[dict[str, Any]],
    changed_paths: set[str],
) -> dict[str, Any]:
    """把 GitLab 原始讨论列表汇总成面向模型核验与防重的结构化账本。"""
    items: list[dict[str, Any]] = []
    unresolved_count = 0
    self_unresolved_count = 0
    other_unresolved_count = 0
    replied_count = 0
    needs_verification_count = 0

    for disc in discussions or []:
        if not isinstance(disc, dict):
            continue
        notes = [n for n in (disc.get("notes") or []) if isinstance(n, dict) and not n.get("system")]
        if not notes:
            continue
        first_note = notes[0]
        first_body = str(first_note.get("body") or "")
        pos = next((n.get("position") for n in notes if isinstance(n.get("position"), dict) and n.get("position")), None) or {}
        file_path = str(pos.get("new_path") or pos.get("old_path") or "").replace("\\", "/").strip()
        line_no = pos.get("new_line") or pos.get("old_line")
        resolvable = any(bool(n.get("resolvable")) for n in notes)
        resolved = all(bool(n.get("resolved")) for n in notes if n.get("resolvable")) if resolvable else True
        resolved_at = next(
            (str(n.get("resolved_at") or "") for n in notes if n.get("resolvable") and n.get("resolved") and n.get("resolved_at")),
            "",
        )
        source = _classify_discussion_source(first_body)
        marker_match = DISCUSSION_CODEX_MARKER_RE.search(first_body)
        issue_key = marker_match.group(1) if marker_match else ""

        if resolvable and not resolved:
            unresolved_count += 1
            if source == "self_auto":
                self_unresolved_count += 1
            else:
                other_unresolved_count += 1

        latest_auto_at = str(first_note.get("created_at") or "") if source == "self_auto" else ""
        replies: list[dict[str, Any]] = []
        latest_human_reply: dict[str, Any] | None = None
        for note in notes[1:]:
            body = str(note.get("body") or "")
            is_auto = (DISCUSSION_AUTO_MARKER in body) or bool(DISCUSSION_CODEX_MARKER_RE.search(body))
            created_at = str(note.get("created_at") or "")
            if is_auto and created_at > latest_auto_at:
                latest_auto_at = created_at
            reply_entry = {
                "note_id": note.get("id"),
                "author": str((note.get("author") or {}).get("name") or (note.get("author") or {}).get("username") or ""),
                "created_at": created_at,
                "is_auto": is_auto,
                "body": _compact_note_text(body, limit=480),
            }
            replies.append(reply_entry)
            if not is_auto:
                if latest_human_reply is None or created_at >= str(latest_human_reply.get("created_at") or ""):
                    latest_human_reply = reply_entry

        # 只保留最近 6 条回复，避免超长对话撑爆上下文。
        if len(replies) > 6:
            replies = replies[-6:]

        has_human_reply = latest_human_reply is not None
        if has_human_reply:
            replied_count += 1
        latest_human_reply_at = str(latest_human_reply.get("created_at") or "") if latest_human_reply else ""
        latest_human_reply_author = str(latest_human_reply.get("author") or "") if latest_human_reply else ""
        latest_human_reply_body = str(latest_human_reply.get("body") or "") if latest_human_reply else ""
        latest_note_is_auto = bool(replies[-1]["is_auto"]) if replies else (source == "self_auto")
        file_in_diff = bool(file_path and file_path in changed_paths)
        needs_verification = bool(
            has_human_reply
            and (
                (source == "self_auto" and (not resolved or (latest_human_reply_at > latest_auto_at)))
                or file_in_diff
            )
        )
        if needs_verification:
            needs_verification_count += 1

        items.append({
            "discussion_id": str(disc.get("id") or ""),
            "source": source,
            "resolvable": resolvable,
            "resolved": resolved,
            "resolved_at": resolved_at,
            "file": file_path,
            "line": line_no,
            "file_in_current_diff": file_in_diff,
            "first_note_id": first_note.get("id"),
            "first_author": str((first_note.get("author") or {}).get("name") or (first_note.get("author") or {}).get("username") or ""),
            "first_created_at": str(first_note.get("created_at") or ""),
            "title": _clean_discussion_title(first_body),
            "issue_key": issue_key,
            "first_body_summary": _compact_note_text(first_body, limit=360),
            "replies": replies,
            "has_human_reply": has_human_reply,
            "latest_human_reply_at": latest_human_reply_at,
            "latest_human_reply_author": latest_human_reply_author,
            "latest_human_reply_body": latest_human_reply_body,
            "latest_auto_at": latest_auto_at,
            "latest_note_is_auto": latest_note_is_auto,
            "needs_verification": needs_verification,
        })

    # 排序：需要核验作者回复的本系统未解决讨论排最前，其次其他未解决讨论，再其次已解决带回复的历史讨论。
    items.sort(
        key=lambda item: (
            0 if (item["source"] == "self_auto" and not item["resolved"] and item["has_human_reply"]) else
            1 if (item["source"] == "self_auto" and item["needs_verification"]) else
            2 if (item["resolvable"] and not item["resolved"]) else
            3 if item["has_human_reply"] else 4,
            str(item.get("latest_human_reply_at") or item.get("first_created_at") or ""),
        )
    )

    return {
        "total": len(items),
        "unresolved_count": unresolved_count,
        "self_unresolved_count": self_unresolved_count,
        "other_unresolved_count": other_unresolved_count,
        "replied_count": replied_count,
        "needs_verification_count": needs_verification_count,
        "items": items,
    }


def render_discussions_digest_markdown(digest: dict[str, Any], max_items: int = 25) -> str:
    """生成紧凑可读的 Markdown 历史讨论与作者回复账本，供直接内联到 Prompt。"""
    items = digest.get("items") or []
    lines = [
        f"历史非系统讨论共 {digest.get('total', 0)} 条（未解决 {digest.get('unresolved_count', 0)} 条："
        f"本系统 {digest.get('self_unresolved_count', 0)} / 他人或外部工具 {digest.get('other_unresolved_count', 0)}；"
        f"含人工/作者回复 {digest.get('replied_count', 0)} 条，待结合代码核验 {digest.get('needs_verification_count', 0)} 条）。",
        "",
    ]
    if not items:
        lines.append("- 本 MR 当前无历史审查讨论。")
        return "\n".join(lines) + "\n"

    source_label = {
        "self_auto": "本系统自动审查",
        "other_ai": "其他AI审查",
        "human": "人工讨论",
    }
    for idx, item in enumerate(items[:max_items], 1):
        status = "已解决" if item.get("resolved") else ("未解决" if item.get("resolvable") else "普通评论")
        loc = f"{item.get('file')}:{item.get('line')}" if item.get("file") else "全局评论"
        tag = source_label.get(str(item.get("source") or ""), "讨论")
        key_part = f" | issue_key=`{item['issue_key']}`" if item.get("issue_key") else ""
        verify_flag = " **[需核对作者回复]**" if item.get("needs_verification") else ""
        lines.append(
            f"{idx}. `discussion_id={item.get('discussion_id')}` [{tag} / {status}]{verify_flag} `{loc}`{key_part}"
        )
        lines.append(f"   - 原问题：{item.get('title') or item.get('first_body_summary', '')[:120]}")
        replies = item.get("replies") or []
        if replies:
            for rp in replies[-3:]:
                role = "自动回复" if rp.get("is_auto") else f"回复({rp.get('author')})"
                lines.append(f"   - {role} [{str(rp.get('created_at') or '')[:19]}]：{rp.get('body')}")
        else:
            lines.append("   - 暂无作者回复。")
    if len(items) > max_items:
        lines.append(f"\n（其余 {len(items) - max_items} 条历史讨论见 discussions-digest.json）")
    return "\n".join(lines) + "\n"


def extract_protected_discussion_files(discussions: list[dict[str, Any]]) -> list[str]:
    """提取所有未解决或待核验历史讨论（含同事/外部工具发起）关联的文件路径，避免被增量裁剪误剔除。"""
    digest = build_discussions_digest(discussions or [], set())
    protected: set[str] = set()
    for item in digest.get("items") or []:
        if not isinstance(item, dict):
            continue
        if (not item.get("resolved")) or bool(item.get("needs_verification")):
            fp = str(item.get("file") or "").replace("\\", "/").strip()
            if fp:
                protected.add(fp)
    return sorted(protected)


def export_discussions_digest(
    gitlab_url: str,
    token: str,
    project_encoded: str,
    iid: int,
    changed_files: list[dict[str, Any]],
    output_dir: Path,
    prefetched_discussions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """实时拉取（或复用预采集的）MR 全量讨论并落盘 discussions-digest.json 与 discussions-digest.md。"""
    json_path = output_dir / "discussions-digest.json"
    md_path = output_dir / "discussions-digest.md"
    changed_paths = {
        str(item.get("path") or "").replace("\\", "/").strip()
        for item in (changed_files or [])
        if isinstance(item, dict) and item.get("path")
    }
    try:
        raw_discussions = (
            prefetched_discussions
            if isinstance(prefetched_discussions, list)
            else fetch_mr_discussions_all(gitlab_url, token, project_encoded, iid)
        )
        digest = build_discussions_digest(raw_discussions, changed_paths)
        digest["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        digest["iid"] = iid
        output_dir.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(digest, ensure_ascii=False, indent=2), encoding="utf-8")
        md_text = render_discussions_digest_markdown(digest)
        md_path.write_text(md_text, encoding="utf-8")
        return {
            "ok": True,
            "path": str(json_path),
            "md_path": str(md_path),
            "md_bytes": len(md_text.encode("utf-8")),
            "total": digest["total"],
            "unresolved_count": digest["unresolved_count"],
            "self_unresolved_count": digest["self_unresolved_count"],
            "other_unresolved_count": digest["other_unresolved_count"],
            "replied_count": digest["replied_count"],
            "needs_verification_count": digest["needs_verification_count"],
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001 - 讨论拉取失败不应阻断基础 diff 预采集
        return {
            "ok": False,
            "path": str(json_path) if json_path.exists() else "",
            "md_path": str(md_path) if md_path.exists() else "",
            "md_bytes": 0,
            "total": 0,
            "unresolved_count": 0,
            "self_unresolved_count": 0,
            "other_unresolved_count": 0,
            "replied_count": 0,
            "needs_verification_count": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _collect_suppressed_records_for_mr(context: dict[str, Any]) -> list[dict[str, Any]]:
    """筛出与当前 MR（及当前版本）相关的人工忽略台账条目，供 review-bundle.md 直接内联展示。"""
    identity = context.get("review_identity") or {}
    project = str(context.get("project") or identity.get("project") or "")
    iid = str((context.get("mr") or {}).get("iid") or identity.get("iid") or "")
    if not project or not iid:
        return []
    ver_hash = review_suppression.version_hash(identity) if identity else ""
    ledger = review_suppression.load_ledger()
    matched: list[dict[str, Any]] = []
    for rec in ledger.get("records") or []:
        if not isinstance(rec, dict):
            continue
        if str(rec.get("project") or "") != project or str(rec.get("iid") or "") != iid:
            continue
        rec_hash = str(rec.get("review_version_hash") or "").strip()
        if rec_hash and ver_hash and rec_hash != ver_hash:
            continue
        matched.append(rec)
    return matched


def export_review_bundle(context: dict[str, Any], output_dir: Path, inline_diff_limit_bytes: int = 48000) -> dict[str, Any]:
    """把索引、需求/忽略台账状态、历史讨论账本与中小体量 diff 打包为单份 review-bundle.md，减少首轮多次读取往返。"""
    bundle_path = output_dir / "review-bundle.md"
    parts: list[str] = []
    mr = context.get("mr") or {}
    req_meta = context.get("requirement_prefetch") or {}
    suppressed_hits = _collect_suppressed_records_for_mr(context)
    parts.append(f"# MR !{mr.get('iid')} 快速审查上下文包")
    parts.append(f"- 标题：{mr.get('title')}")
    parts.append(f"- 分支：{mr.get('source_branch')} -> {mr.get('target_branch')}")
    parts.append(f"- head_sha：{(mr.get('diff_refs') or {}).get('head_sha') or ''}")
    parts.append(
        f"- 禅道需求预采集：required={bool(req_meta.get('required', False))}, "
        f"ok={bool(req_meta.get('ok', False))}, status={req_meta.get('status') or 'not_applicable'}"
        "（已直出状态，无需再 rg 检索 quick-context.json）"
    )
    parts.append(
        f"- 人工忽略台账命中：{len(suppressed_hits)} 条（已直出，无需再执行 review_suppression.py）"
    )
    for rec in suppressed_hits[:10]:
        parts.append(
            f"  - 忽略：`{rec.get('file') or ''}` | key=`{rec.get('issue_key') or ''}` | {str(rec.get('title') or '')[:100]}"
        )
    parts.append("")

    # 1. 历史讨论与作者回复
    disc_meta = context.get("discussions_digest") or {}
    disc_md_path = Path(str(disc_meta.get("md_path") or ""))
    if disc_md_path.is_file():
        parts.append("## 一、历史讨论与作者回复（必须先核对代码事实，禁止重复提已澄清问题）")
        parts.append(disc_md_path.read_text(encoding="utf-8", errors="replace").strip())
        parts.append("")

    # 2. 禅道需求摘要（如已成功预采集）
    req_meta = context.get("requirement_prefetch") or {}
    req_path = Path(str(req_meta.get("path") or ""))
    if req_meta.get("ok") and req_path.is_file():
        try:
            req_doc = json.loads(req_path.read_text(encoding="utf-8"))
            req_lines: list[str] = ["## 二、禅道需求 / Bug 摘要"]
            for t in (req_doc.get("tasks") or [])[:3]:
                req_lines.append(f"- Task #{t.get('id')}：{t.get('name')}")
                desc = str(t.get("desc_text") or "").strip()
                if desc:
                    req_lines.append(f"  描述：{desc[:800]}")
            for b in (req_doc.get("bugs") or [])[:3]:
                req_lines.append(f"- Bug #{b.get('id')}：{b.get('title')}")
                steps = str(b.get("steps_text") or "").strip()
                if steps:
                    req_lines.append(f"  步骤：{steps[:800]}")
            if len(req_lines) > 1:
                parts.extend(req_lines)
                parts.append("")
        except (OSError, json.JSONDecodeError):
            pass

    # 3. signal-index 索引
    sig_meta = context.get("signal_diff") or {}
    sig_idx_path = Path(str(sig_meta.get("index_path") or ""))
    if sig_idx_path.is_file():
        parts.append("## 三、有效变更文件索引（signal-index）")
        parts.append("```text")
        parts.append(sig_idx_path.read_text(encoding="utf-8", errors="replace").strip()[:4500])
        parts.append("```")
        parts.append("")

    # 4. 中小体量 diff 直接打包内联，模型首轮 1 次读取即可看完
    inline_diff_included = False
    sig_diff_path = Path(str(sig_meta.get("path") or ""))
    sig_bytes = int(sig_meta.get("bytes") or 0)
    if sig_diff_path.is_file() and 0 < sig_bytes <= inline_diff_limit_bytes:
        parts.append("## 四、本次有效改动信号行（signal.diff 全文）")
        parts.append("```diff")
        parts.append(sig_diff_path.read_text(encoding="utf-8", errors="replace").strip())
        parts.append("```")
        inline_diff_included = True
    elif sig_diff_path.is_file() and sig_bytes > inline_diff_limit_bytes:
        parts.append(
            f"> 提示：signal.diff（{sig_bytes} 字节）超过内联阈值 {inline_diff_limit_bytes} 字节。"
            "优先按风险降序读取 `hunk-context/*.ctx`；若需读 `head/` 原文件，请单次切片 ≤180 行，避免 CLI 截断导致重复重读。"
        )

    bundle_text = "\n".join(parts) + "\n"
    output_dir.mkdir(parents=True, exist_ok=True)
    bundle_path.write_text(bundle_text, encoding="utf-8")
    return {
        "path": str(bundle_path),
        "bytes": len(bundle_text.encode("utf-8")),
        "inline_diff_included": inline_diff_included,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="快速采集 GitLab MR 审查上下文")
    parser.add_argument("--mr-url", required=True, help="GitLab MR URL")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="gitlab-mr-review config.ini 路径")
    parser.add_argument("--output", help="输出 JSON 文件；默认写到 C:\\ep_trade_ai_work\\your-repo\\mr-review\\mr-<iid>")
    parser.add_argument("--stdout", action="store_true", help="同时输出 JSON 到 stdout")
    parser.add_argument("--diff-excerpt-chars", type=int, default=6000, help="每个文件保留的 diff 摘要字符数；0 表示不输出 diff 摘要")
    parser.add_argument("--include-raw-diff", action="store_true", help="输出完整 diff（大 MR 会很慢/很大，默认不用）")
    parser.add_argument("--max-review-files", type=int, default=10, help="默认只为风险排序前 N 个文件输出 diff_excerpt；0 表示不输出摘要")
    parser.add_argument("--metadata-only-low-risk", action="store_true", default=True, help="低风险文件只输出元数据（默认启用）")
    parser.add_argument("--include-low-risk-diff", action="store_false", dest="metadata_only_low_risk", help="为低风险文件也输出 diff_excerpt")
    parser.add_argument("--refresh", action="store_true", help="忽略已有 quick-context 缓存，重新拉取 GitLab /changes")
    parser.add_argument(
        "--no-export-head-files",
        action="store_true",
        help="不导出 head 版本文件（默认导出，便于一次读完整文件，避免逐文件 git show）",
    )
    args = parser.parse_args()

    cleanup = prune_old_review_outputs(DEFAULT_OUTPUT_ROOT)
    if cleanup["removed_count"]:
        print(f"[CLEANUP] 已删除 {cleanup['removed_count']} 个超过 {cleanup['retention_days']} 天的 MR 审查产物: {cleanup['root']}")
    if cleanup["failed_paths"]:
        print(f"[CLEANUP_WARN] 以下旧产物删除失败，请手工检查: {', '.join(cleanup['failed_paths'][:10])}")

    parsed_for_output = parse_mr_url(args.mr_url)
    output = Path(args.output) if args.output else default_output_path_for_iid(parsed_for_output["iid"])
    context = build_context(
        mr_url=args.mr_url,
        config_path=Path(args.config),
        diff_excerpt_chars=args.diff_excerpt_chars,
        include_raw_diff=args.include_raw_diff,
        max_review_files=args.max_review_files,
        metadata_only_low_risk=args.metadata_only_low_risk,
        cache_path=output,
        refresh=args.refresh,
    )
    # 一次性导出 head 版本全部改动文件：审查需要看完整文件时直接读本地，
    # 避免逐文件 git show（实测 head 快照被重复读取数十次）。
    # 必须写在 quick-context 落盘之前，否则 head_files 字段进不了 JSON。
    # 导出失败只告警，不影响 quick-context 与 full.diff 的正常使用。
    if not args.no_export_head_files:
        head_export = export_head_files(context, output.parent / "head")
        context["head_files"] = head_export
        if head_export["exported"]:
            print(f"[HEAD_FILES] {head_export['dir']} ({head_export['exported']} files)")
            print("[HEAD_FILES_HINT] 需要看完整文件时按需分块读该目录，不要再逐文件 git show")
        if head_export["errors"]:
            print(f"[HEAD_FILES_WARN] {len(head_export['errors'])} 个文件导出失败，首个：{head_export['errors'][0][:160]}")
        # hunk 上下文片段：把每个改动点前后各 N 行拼好，模型不必再去源文件里按区段补上下文。
        # 必须在 head 导出之后跑（依赖 head 快照），且写在 quick-context 落盘之前。
        try:
            hunk_export = export_hunk_contexts(
                context.get("changed_files") or [],
                output.parent / "full.diff",
                output.parent / "hunk-context",
                output.parent / "head",
            )
            context["hunk_context"] = hunk_export
            if hunk_export["files"]:
                print(
                    f"[HUNK_CONTEXT] {hunk_export['dir']} "
                    f"({len(hunk_export['files'])} files / {hunk_export['bytes']} bytes, "
                    f"每处改动前后各 {hunk_export['pad_lines']} 行)"
                )
            if hunk_export["skipped"]:
                print(f"[HUNK_CONTEXT_WARN] {len(hunk_export['skipped'])} 个文件未生成上下文，首个：{hunk_export['skipped'][0][:160]}")
        except OSError as exc:
            print(f"[HUNK_CONTEXT_WARN] 生成失败：{type(exc).__name__}: {exc}")

    # 每次预采集都实时刷新全量历史讨论与作者回复账本（即便 quick-context 命中同 head_sha 缓存），
    # 彻底避免模型看不到最新作者回复而无脑重复加评论。
    cfg_for_disc = load_config(Path(args.config))
    disc_token = token_from_env() or cfg_for_disc["token"]
    disc_gitlab_url = cfg_for_disc["url"] or parsed_for_output["gitlab_url"]
    prefetched_disc_for_digest = context.pop("_prefetched_discussions", None)
    if disc_token and disc_gitlab_url:
        disc_export = export_discussions_digest(
            gitlab_url=disc_gitlab_url,
            token=disc_token,
            project_encoded=parsed_for_output["project_encoded"],
            iid=parsed_for_output["iid"],
            changed_files=context.get("changed_files") or [],
            output_dir=output.parent,
            prefetched_discussions=prefetched_disc_for_digest if isinstance(prefetched_disc_for_digest, list) else None,
        )
        context["discussions_digest"] = disc_export
        if disc_export.get("ok"):
            print(
                f"[DISCUSSIONS_DIGEST] {disc_export['path']} "
                f"(total={disc_export['total']}, unresolved={disc_export['unresolved_count']}, "
                f"replied={disc_export['replied_count']}, needs_verify={disc_export['needs_verification_count']})"
            )
        elif disc_export.get("error"):
            print(f"[DISCUSSIONS_DIGEST_WARN] 历史讨论拉取失败：{disc_export['error']}")

    try:
        bundle_export = export_review_bundle(context, output.parent)
        context["review_bundle"] = bundle_export
        print(
            f"[REVIEW_BUNDLE] {bundle_export['path']} "
            f"({bundle_export['bytes']} bytes, inline_diff={bundle_export['inline_diff_included']})"
        )
    except OSError as exc:
        print(f"[REVIEW_BUNDLE_WARN] 打包失败：{type(exc).__name__}: {exc}")

    if context.get("cache", {}).get("hit"):
        print(f"[CACHE] 复用 MR 快速上下文: {output}")
        # 缓存命中也刷新一次 JSON，把本轮 head_files / full_diff / signal_diff 的最新信息写回去
        output.write_text(json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[OK] MR 快速上下文已写入: {output}")
    mr = context["mr"]
    totals = context["totals"]
    print(f"[MR] !{mr['iid']} {mr['title']}")
    print(f"[BRANCH] {mr['source_branch']} -> {mr['target_branch']}")
    print(f"[CHANGE] {totals['files']} files, +{totals['added']}/-{totals['removed']}")
    sync_meta = context.get("master_sync_filter") or {}
    if sync_meta.get("active"):
        print(
            f"[EFFECTIVE_CHANGE_FILTER] mode={sync_meta.get('mode')}："
            f"已剥离 {sync_meta.get('excluded_file_count', 0)} 个非本次改动文件、"
            f"增量裁剪 {sync_meta.get('patch_trimmed_file_count', 0)} 个文件"
            f"（原始 GitLab diff {sync_meta.get('raw_file_count', 0)} 文件 -> 本轮有效审查 {sync_meta.get('effective_file_count', 0)} 文件）"
        )
    # 打印信号行压缩版 diff：这是首轮唯一需要读的 diff 产物（体积约为 full.diff 的一半），
    # 只有需要确认上下文时才回读 full.diff 对应区段（2026-09-24 提速改造的关键产物）。
    signal_diff = context.get("signal_diff") or {}
    if signal_diff.get("path") and not signal_diff.get("error"):
        full_bytes = (context.get("full_diff") or {}).get("bytes") or 0
        ratio = f"{full_bytes / signal_diff['bytes']:.1f}x" if signal_diff.get("bytes") else "-"
        print(
            f"[SIGNAL_DIFF] {signal_diff['path']} "
            f"({signal_diff.get('lines', 0)} 行, {signal_diff.get('bytes', 0)} bytes, 压缩 {ratio}, "
            f"省略 {signal_diff.get('skipped', 0)} 行 import/注释/上下文)"
        )
        if signal_diff.get("one_read_ok", True):
            print("[SIGNAL_DIFF_HINT] 首轮先一次读完该文件；仅在需要确认上下文时再回读 full.diff 对应区段")
        else:
            print("[SIGNAL_DIFF_HINT] 本文件超过单次读取上限，禁止硬读整份；按上面的分片/索引读，仅在需要确认上下文时再回读 full.diff 对应区段")
        index_path = signal_diff.get("index_path") or ""
        if index_path:
            print(f"[SIGNAL_INDEX] {index_path} ({signal_diff.get('index_bytes', 0)} bytes, {len(signal_diff.get('files') or [])} files)")
        if not signal_diff.get("one_read_ok", True):
            parts = signal_diff.get("parts") or []
            print(
                f"[SIGNAL_PART] signal.diff 超过单次读取上限 {signal_diff.get('read_limit_bytes', 0)} bytes，"
                f"禁止硬读整份；改读 {len(parts)} 个分片（单块 <= {signal_diff.get('part_max_bytes', 0)} bytes），"
                f"或按 signal-index.txt / signal-summary.txt 只读高风险文件分片"
            )
            for part in parts[:20]:
                print(f"  - {part['name']} ({part['bytes']} bytes, {len(part['files'])} files)")
        print(f"[SIGNAL_AUX] 单文件分片目录：{signal_diff.get('aux_dir', '')}（按需只读高风险文件，不要再逐文件 git show）")
    elif signal_diff.get("error"):
        print(f"[SIGNAL_DIFF_WARN] 信号行 diff 落盘失败：{signal_diff['error']}")
    # 打印全量 diff 落盘位置与体积，便于审查流程按需定位原始上下文，
    # 而不是逐文件重取（这是 2026-09-24 提速改动的关键产物）。
    full_diff = context.get("full_diff") or {}
    if full_diff.get("path") and not full_diff.get("error"):
        print(f"[FULL_DIFF] {full_diff['path']} ({full_diff['file_count']} files, {full_diff['bytes']} bytes)")
        print("[FULL_DIFF_HINT] 作为上下文佐证按需分块读；不要对单个文件重复 git show / Get-Content")
    elif full_diff.get("error"):
        print(f"[FULL_DIFF_WARN] 全量 diff 落盘失败：{full_diff['error']}")

    requirement = context.get("requirement_prefetch") or {}
    if requirement.get("required"):
        print(
            f"[REQUIREMENT] status={requirement.get('status')} ok={requirement.get('ok')} "
            f"path={requirement.get('path')}"
        )
    high_risk = context.get("high_risk_files", [])
    if high_risk:
        print("[HIGH_RISK]")
        for item in high_risk[:10]:
            print(f"  - score={item['risk_score']} +{item['added']}/-{item['removed']} {item['path']} [{', '.join(item['risk_labels'])}]")
    if args.stdout:
        print(json.dumps(context, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
