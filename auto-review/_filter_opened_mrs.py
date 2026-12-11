from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from threading import local
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

REVIEW_COVERAGE_SCRIPT_DIR = Path(r"C:/Users/your-user/.codex/skills/gitlab-mr-review/scripts")
if str(REVIEW_COVERAGE_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(REVIEW_COVERAGE_SCRIPT_DIR))
import review_coverage  # noqa: E402

CONFIG_PATH = Path(r"C:/Users/your-user/.codex/skills/gitlab-mr-review/config.ini")
AUTO_REVIEW_DIR = Path(r"C:/ai_work/your-repo/mr-auto-review")
STATE_PATH = AUTO_REVIEW_DIR / "reviewed_state.json"
OUT_PATH = AUTO_REVIEW_DIR / "opened_mr_filter_result.json"
TASK_STATE_PATH = AUTO_REVIEW_DIR / "TASK_STATE_gitlab_mr_auto_review.md"
AUTOMATION_MEMORY_PATH = Path(r"C:/Users/your-user/.codex/automations/gitlab-mr/memory.md")
PROJECT_PATH = "group/your-repo"
REVIEWER_TARGET = "ReviewerA"
# 自动审查评论的固定署名标记：gitlab_comment.py 的 format_review_comment() 每条行评论都会写入该串。
# 预筛用它把「自动审查留下的评论」与「人工评论」区分开：只有前者才代表这个 head_sha 已经审过；
# 人工评论不阻断自动审查，否则一条人工意见就会让该 MR 永久不再自动审。
AUTO_REVIEW_COMMENT_MARKER = "代码审查自动生成"
# 这些 outcome 是 runner 在模型未完成审查时写的兜底记录，不能作为“当前 head 已审过”的依据。
# 历史记录没有 review_incomplete 字段，因此保留 outcome 兼容判断；新记录以 review_incomplete 为准。
INCOMPLETE_REVIEW_OUTCOMES = {
    "record_missing_runner_fallback",
    "review_timeout_comments_delivered_runner_fallback",
}
# 审核报告与关联中间产物统一保留 30 天，便于在监控面板中追溯近期审查。
RETENTION_DAYS = 30
# reviewed_state.json 里 records / attempts 的保留窗口。
# 取值和报告目录一致的 30 天：面板本身只展示近 30 天且报告文件仍存在的记录，
# 更早的记录既不显示、对应报告目录也已被清理，长期保留只会让状态文件无限膨胀
# （实测 2026-09-23 已达 125 条 / 162KB，其中仅 23 条在 30 天内）。
# 注意不要把这个值调到小于 RETENTION_DAYS：records 还承担 project+iid+head_sha 去重，
# 窗口过短会让报告仍在展示的 MR 被当成新候选重复审查。
STATE_RETENTION_DAYS = RETENTION_DAYS
LIST_PAGE_SIZE = 100
# GitLab API 请求使用有限并发，避免单个慢请求阻塞整轮巡检，同时不触发过高并发。
MAX_HTTP_WORKERS = 8
# 连接和读取超时分开设置；连接失败快速返回，GitLab 响应慢时最多等待 20 秒。
REQUEST_TIMEOUT = (5, 20)
# 单个 GitLab 请求的自动重试次数；网络抖动或 5xx 时自动重试，
# 避免一个 MR 的审批读取失败就把整轮巡检拖成失败（原先无重试，单点失败即整轮失败）。
HTTP_RETRY_TOTAL = 2
# 触发重试的 HTTP 状态码；429 与 5xx 属于可恢复的临时故障。
HTTP_RETRY_STATUS_CODES = (429, 500, 502, 503, 504)
# 审查失败重试退避：同一 head_sha 连续失败达到该次数后，在冷却时间内不再作为候选。
# 上游模型渠道故障时单轮审查可能空跑 30 分钟以上，必须阻止每 20 分钟重复拉取 diff 并启动模型。
MAX_REVIEW_ATTEMPTS = 3
REVIEW_RETRY_COOLDOWN_HOURS = 6
# runner 超时专用退避：超时是 runner 自身资源限制，不能算作审查失败（否则误伤进 6 小时冷却），
# 但也不能完全不退避——实测 MR !41460 被每 20 分钟重捞 15 次、每轮烧满 14 分钟硬预算仍无结论。
# 因此单独按 timeout_count 走一个短冷却：连续超时达到上限后短暂让路，冷却结束自动重试。
MAX_REVIEW_TIMEOUTS = 2
MAX_INCOMPLETE_RECOVERY_ROUNDS = 4
REVIEW_TIMEOUT_COOLDOWN_HOURS = 2
# 超时冷却按连续超时次数递增（2026-10-13 新增）：固定 2 小时对「环境性持续超时」不够，
# 实测 MR !41460 连续超时 18 轮、每轮烧满 14 分钟硬预算仍拿不到结论，冷却结束立刻又被捞起。
# 递增后第 2 次超时冷却 2h、第 3 次 4h、第 4 次 8h…… 单 MR 的无效重试成本随次数快速下降，
# 同时保留自动重试（环境恢复后仍能拿到结论），不会永久放弃。
REVIEW_TIMEOUT_COOLDOWN_MAX_HOURS = 24
# 审查结束后立即回收的重型子目录前缀：含完整仓库检出与 Maven 编译产物，单目录可达数百 MB。
HEAVY_SUBDIR_PREFIXES = ("worktree", "source")
# 回收宽限期：目录最后修改时间在该小时数内视为可能有审查正在进行，本轮暂不回收。
WORKTREE_CLEANUP_GRACE_HOURS = 4
TEMP_FILE_NAMES = {
    "opened_mr_filter_result.json",
    "TASK_STATE_gitlab_mr_auto_review.md",
}
_thread_local = local()


def now_local() -> datetime:
    return datetime.now().astimezone()


def iso_local(dt: datetime | None = None) -> str:
    return (dt or now_local()).isoformat(timespec="seconds")


def fmt_local(dt: datetime | None = None) -> str:
    return (dt or now_local()).strftime("%Y-%m-%d %H:%M:%S %z")


def is_older_than(path: Path, *, days: int = 0, hours: int = 0) -> bool:
    """判断路径的最后修改时间是否早于指定时间窗口。

    :param path: 待判断的文件或目录。
    :param days: 天数窗口。
    :param hours: 小时窗口，与 ``days`` 叠加使用。
    :return: True 表示已超过该时间窗口。
    """
    if not path.exists():
        return False
    modified = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
    return modified < now_local() - timedelta(days=days, hours=hours)


def create_http_session(headers: dict[str, str]) -> requests.Session:
    """创建带连接池的 GitLab HTTP 会话。

    每个工作线程独立持有会话，避免跨线程共享 ``requests.Session`` 的状态；
    连接池复用 TCP 连接，减少并发轮询时的握手开销。

    :param headers: GitLab API 请求头，包含认证令牌。
    :return: 配置完成的 HTTP 会话。
    """
    session = requests.Session()
    # 显式禁用读取系统/环境变量代理，防止本机代理客户端关闭后导致内网 GitLab 报 ProxyError
    session.trust_env = False
    session.headers.update(headers)
    # 只重试幂等的 GET 请求；连接类错误与可恢复状态码交给 urllib3 处理。
    # raise_on_status=False 保证重试耗尽后仍由调用方的 raise_for_status() 抛出可读错误。
    retry = Retry(
        total=HTTP_RETRY_TOTAL,
        connect=HTTP_RETRY_TOTAL,
        read=HTTP_RETRY_TOTAL,
        status=HTTP_RETRY_TOTAL,
        backoff_factor=0.5,
        status_forcelist=HTTP_RETRY_STATUS_CODES,
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(
        pool_connections=MAX_HTTP_WORKERS,
        pool_maxsize=MAX_HTTP_WORKERS,
        max_retries=retry,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def get_thread_http_session(headers: dict[str, str]) -> requests.Session:
    """返回当前线程复用的 GitLab HTTP 会话。

    :param headers: GitLab API 请求头，包含认证令牌。
    :return: 当前线程专属的 HTTP 会话。
    """
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = create_http_session(headers)
        _thread_local.session = session
    return session


def remove_tree_with_long_paths(target: Path) -> None:
    """删除目录，Windows 下绕过 260 字符的 MAX_PATH 限制。

    报告目录里的 ``worktree`` 会保留 Maven ``target/classes`` 等深层编译产物，实测最长路径
    超过 300 字符；在未开启 ``LongPathsEnabled`` 的机器上 ``shutil.rmtree`` 会以
    “目录不是空的”（WinError 145）失败，导致过期报告目录永远删不掉、30 天保留策略失效。
    因此 Windows 下统一改用 ``\\\\?\\`` 扩展长度前缀删除，其它平台保持原行为。

    :param target: 待删除的目录。
    """
    if os.name != "nt":
        shutil.rmtree(target)
        return
    resolved = os.path.abspath(str(target))
    # 已经是扩展长度路径时不再重复添加前缀。
    if not resolved.startswith("\\\\?\\"):
        resolved = "\\\\?\\" + resolved
    shutil.rmtree(resolved)


def remove_linked_worktrees(report_dir: Path) -> list[str]:
    """在删除过期报告目录前，先从 Git worktree 注册表移除关联工作树。

    MR 审查目录中可能包含 ``worktree`` 或 ``worktree-head-*``。直接递归删除会在
    主仓库留下失效的 worktree 记录，因此发现 ``.git`` 指针文件时必须先调用
    ``git worktree remove --force``；任一工作树移除失败时中止本目录清理并上报。

    :param report_dir: 已判定过期的 ``mr-*`` 报告目录。
    :return: 已失去 Git 注册信息、无需移除工作树的路径说明列表。
    """
    skipped_worktrees: list[str] = []
    worktree_dirs = sorted(
        (git_marker.parent for git_marker in report_dir.rglob(".git") if git_marker.is_file()),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for worktree_dir in worktree_dirs:
        discovery = subprocess.run(
            ["git", "-C", str(worktree_dir), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if discovery.returncode != 0:
            detail = discovery.stderr.strip() or discovery.stdout.strip() or "unknown git discovery error"
            # 工作树注册目录（.git/worktrees/<name>）已被清理或主仓库已迁移时，git 无法解析主仓库；
            # 此时不存在需要移除的 worktree 记录，跳过该工作树继续执行 30 天清理策略，
            # 否则过期报告目录会永久残留在 mr-auto-review 下。
            skipped_worktrees.append(f"{worktree_dir}（{detail}）")
            continue
        common_git_dir = Path(discovery.stdout.strip())
        if not common_git_dir.is_absolute():
            common_git_dir = (worktree_dir / common_git_dir).resolve()
        repository_root = common_git_dir.parent
        # Windows 不允许进程删除自己的当前工作目录，因此必须从主仓库发起 worktree remove。
        completed = subprocess.run(
            ["git", "-C", str(repository_root), "worktree", "remove", "--force", str(worktree_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip() or "unknown git worktree error"
            raise OSError(f"移除 Git worktree 失败：{worktree_dir}：{detail}")

    return skipped_worktrees


def reclaim_heavy_subdirs(report_dir: Path) -> list[str]:
    """回收单个审查目录里的重型检出目录，只保留报告与 JSON 产物。

    审查过程会在 ``mr-<iid>`` 下创建完整仓库检出（``worktree`` / ``source``），
    其中的 Maven ``target`` 等编译产物单目录可达数百 MB；等 30 天保留期统一删除时
    会一次性释放数 GB，且删除逻辑位于预筛关键路径上。
    这里在审查结束后（超过 ``WORKTREE_CLEANUP_GRACE_HOURS`` 宽限期）提前回收，
    报告、diff、评论等轻量产物不受影响。

    :param report_dir: 单个 ``mr-*`` 报告目录。
    :return: 已回收的目录路径列表。
    """
    targets = [
        child
        for child in report_dir.iterdir()
        if child.is_dir()
        and child.name.startswith(HEAVY_SUBDIR_PREFIXES)
        # 宽限期内可能仍有审查在写入，本轮不动，留给下一轮回收。
        and is_older_than(child, hours=WORKTREE_CLEANUP_GRACE_HOURS)
    ]
    if not targets:
        return []

    # 已注册的 Git worktree 必须先注销，否则主仓库会残留失效记录。
    # 该步骤需要遍历目录查找 .git，放在确认存在待回收目标之后执行，避免无谓的整目录扫描。
    remove_linked_worktrees(report_dir)
    reclaimed: list[str] = []
    for child in targets:
        remove_tree_with_long_paths(child)
        reclaimed.append(str(child))
    return reclaimed


def cleanup_artifacts() -> dict:
    summary = {
        "deleted_old_mr_dirs": [],
        "failed_old_mr_dirs": [],
        # 记录已失去 Git 注册信息、无需移除工作树的过期目录，便于追溯清理过程。
        "skipped_invalid_worktrees": [],
        "deleted_temp_files": [],
        "deleted_expired_memory": False,
        # 审查结束后提前回收的重型检出目录（worktree / source）。
        "reclaimed_heavy_dirs": [],
        "failed_reclaimed_dirs": [],
    }

    AUTO_REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    for child in AUTO_REVIEW_DIR.iterdir():
        if child.is_dir() and child.name.startswith("mr-") and is_older_than(child, days=RETENTION_DAYS):
            try:
                skipped_worktrees = remove_linked_worktrees(child)
                remove_tree_with_long_paths(child)
                summary["deleted_old_mr_dirs"].append(str(child))
                summary["skipped_invalid_worktrees"].extend(skipped_worktrees)
            except OSError as exc:
                summary["failed_old_mr_dirs"].append({"path": str(child), "error": str(exc)})
            continue
        if child.is_dir() and child.name.startswith("mr-"):
            # 未过期的目录只回收重型检出，保留报告与中间 JSON。
            try:
                summary["reclaimed_heavy_dirs"].extend(reclaim_heavy_subdirs(child))
            except OSError as exc:
                summary["failed_reclaimed_dirs"].append({"path": str(child), "error": str(exc)})
        elif child.is_file() and child.name in TEMP_FILE_NAMES:
            child.unlink()
            summary["deleted_temp_files"].append(str(child))

    if AUTOMATION_MEMORY_PATH.exists() and is_older_than(AUTOMATION_MEMORY_PATH, days=RETENTION_DAYS):
        AUTOMATION_MEMORY_PATH.unlink()
        summary["deleted_expired_memory"] = True

    return summary


def parse_state_timestamp(value) -> datetime | None:
    """把状态文件里的时间字段解析成带时区的 datetime；无法识别时返回 None。

    reviewed_state.json 是长期累积文件，历史记录里 ``reviewed_at`` 同时存在
    字符串（"2026-06-18 17:07:55 +08:00"）和 ISO 字符串两种写法，早期还出现过
    无时区值。这里统一兜住，避免清理逻辑因为个别脏数据把整轮巡检打断。

    :param value: 记录里的时间字段，可能是字符串、数字或 None。
    :return: 带时区的 datetime；无法解析时返回 None。
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value)).astimezone()
        except (OSError, OverflowError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    # 兼容 "2026-06-18 17:07:55 +08:00" 这类带空格分隔的写法。
    normalized = text.replace(" ", "T", 1) if " " in text and "T" not in text else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def prune_review_state(state: dict) -> dict:
    """按保留窗口裁剪状态文件里的历史 records 与失效 attempts。

    只保留 ``reviewed_at`` 在 ``STATE_RETENTION_DAYS`` 内的 records；
    attempts 是失败退避依据，超过保留窗口后既不可能仍在冷却期内，也不会再被
    预筛使用，同样可以清掉。时间字段无法解析的记录按“保守保留”处理，
    避免因为脏数据误删仍在使用的去重依据。

    :param state: 已读取的状态字典，会被就地修改。
    :return: 裁剪统计，便于写入本轮巡检摘要。
    """
    cutoff = now_local() - timedelta(days=STATE_RETENTION_DAYS)
    stats = {"records_before": 0, "records_after": 0, "pruned_records": 0,
             "pruned_attempts": 0}

    records = state.get("records")
    if isinstance(records, list):
        stats["records_before"] = len(records)
        kept = []
        for record in records:
            if not isinstance(record, dict):
                continue
            reviewed_at = parse_state_timestamp(record.get("reviewed_at"))
            # 解析不出来时保留，宁可多留一条也不误删去重依据。
            if reviewed_at is not None and reviewed_at < cutoff:
                continue
            kept.append(record)
        stats["records_after"] = len(kept)
        stats["pruned_records"] = stats["records_before"] - len(kept)
        state["records"] = kept

    attempts = state.get("attempts")
    if isinstance(attempts, list):
        kept_attempts = []
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            failed_at = parse_state_timestamp(attempt.get("last_fail_at"))
            if failed_at is not None and failed_at < cutoff:
                continue
            kept_attempts.append(attempt)
        stats["pruned_attempts"] = len(attempts) - len(kept_attempts)
        state["attempts"] = kept_attempts

    return stats


def load_review_state() -> dict:
    """读取审核状态文件；结构非法或读取失败时返回空状态，避免阻断巡检。"""
    if not STATE_PATH.exists():
        return {"records": [], "attempts": []}
    try:
        loaded = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"records": [], "attempts": []}
    if not isinstance(loaded, dict):
        return {"records": [], "attempts": []}
    return loaded


def is_completed_review_record(record: dict | None) -> bool:
    """判断一条 record 是否代表一次完整审查。

    runner 在模型提前退出、硬超时或只交付评论时也会写 record，但这些记录只用于
    ``review_incomplete`` 明细与面板展示，不能参与“已审过/已有评论不再审”的判定，
    否则同一 head_sha 会被失败兜底记录永久挡住。
    """
    if not isinstance(record, dict):
        return False
    if not review_coverage.record_has_current_identity(record):
        return False
    if record.get("coverage_required") is not True or record.get("coverage_complete") is not True:
        return False
    if record.get("review_incomplete") is True:
        return False
    review_state = str(record.get("review_state") or "").strip().lower()
    if review_state == "incomplete":
        return False
    if record.get("coverage_complete") is False:
        return False
    if record.get("coverage_required") is True or record.get("coverage_path"):
        try:
            if not review_coverage.record_coverage_allows_completion(record, allow_missing_requirement=True):
                return False
        except Exception:
            return False
    # 新记录显式标记 completed 时，优先于历史 fallback outcome 判断。
    if review_state == "completed":
        return True
    outcome = str(record.get("outcome") or "").strip().lower()
    # 兼容历史记录：旧版 runner 没有 review_incomplete 字段，只能用 outcome 识别。
    if outcome in INCOMPLETE_REVIEW_OUTCOMES or outcome.startswith("review_timeout"):
        return False
    return True


def record_version_key(record: dict | None) -> str:
    identity = review_coverage.record_review_identity(record)
    return str(identity.get("version_key") or "")


def review_version_key(project: str, iid: int, head_sha: str, base_sha: str, start_sha: str) -> str:
    identity = review_coverage.build_review_identity(
        project,
        iid,
        {"head_sha": head_sha, "base_sha": base_sha, "start_sha": start_sha},
    )
    return str(identity.get("version_key") or "")


def load_seen_reviews(state: dict | None = None) -> set[str]:
    state = state if state is not None else load_review_state()
    return {
        record_version_key(record)
        for record in (state.get("records", []) or [])
        if is_completed_review_record(record) and record_version_key(record)
    }


def load_incomplete_review_keys(state: dict | None = None) -> set[str]:
    """Return full review-version keys that only have incomplete records."""
    state = state if state is not None else load_review_state()
    incomplete_keys = {
        record_version_key(record)
        for record in (state.get("records", []) or [])
        if isinstance(record, dict) and record_version_key(record) and not is_completed_review_record(record)
    }
    return incomplete_keys - load_seen_reviews(state)


def load_latest_review_record(state: dict | None = None) -> dict[str, dict]:
    """Return the latest completed record for each full review-version key."""
    state = state if state is not None else load_review_state()
    result: dict[str, dict] = {}
    for record in state.get("records", []) or []:
        if not is_completed_review_record(record):
            continue
        key = record_version_key(record)
        if not key:
            continue
        current = result.get(key)
        if current is None:
            result[key] = record
            continue
        current_at = parse_state_timestamp(current.get("reviewed_at"))
        candidate_at = parse_state_timestamp(record.get("reviewed_at"))
        if candidate_at is not None and (current_at is None or candidate_at > current_at):
            result[key] = record
    return result

def review_followup_needed(
    record: dict | None,
    discussion_state: dict,
    reviewed_records: list[dict] | None = None,
) -> tuple[bool, str | None]:
    """判断同一 head_sha 上“当前这组自动评论已全部解决”是否需要复查。

    只有同时满足下面条件才触发：
    - 本版本已有 reviewed_state 记录；
    - 全部自动审查 discussion 都 resolved=true；
    - 当前没有其他未解决讨论；
    - 当前这组“已解决评论”的指纹尚未被一次审查记录消费。
    不能只比较 resolved_at 与 reviewed_at：模型收尾、runner 补记录可能晚于作者
    resolve，导致评论明明已全部解决却被误判为“解决动作没晚于审查”，永久不再复查。
    指纹由 discussion/note 与 resolved_at 组成；复查完成时 runner 把它写进 record，
    因而同一解决状态只复查一次，新评论或再次 resolve 形成新指纹后会再次触发。
    """
    if not record:
        return False, None
    candidates = discussion_state.get("auto_review_comment_candidates") or []
    if not candidates:
        return False, None
    if any(not bool(item.get("resolved")) for item in candidates):
        return False, None
    if discussion_state.get("has_unresolved_discussions"):
        return False, None

    fingerprint = discussion_state.get("resolved_comment_fingerprint")
    if fingerprint:
        audit_records = reviewed_records if reviewed_records is not None else [record]
        if any(
            str(item.get("reviewed_resolved_comment_fingerprint") or "") == fingerprint
            for item in audit_records
            if isinstance(item, dict)
        ):
            return False, None
        return True, "recheck_after_comments_resolved"

    # 兼容尚未写指纹的历史记录：解决时间晚于上次审查时仍按旧口径复查一次。
    reviewed_at = parse_state_timestamp(record.get("reviewed_at"))
    if reviewed_at is None:
        return False, None
    latest_action = None
    for item in candidates:
        for value in (item.get("resolved_at"), item.get("human_reply_at")):
            parsed = parse_state_timestamp(value)
            if parsed is not None and (latest_action is None or parsed > latest_action):
                latest_action = parsed
    if latest_action is not None and latest_action > reviewed_at:
        return True, "recheck_after_comments_resolved"
    return False, None


def classify_author_disposition(body: str) -> str:
    """把作者回复归为“不需要处理/已修复/其他”，用于展示与同题评论防重。

    该分类只作为讨论上下文和同题评论防重信息，不决定是否复查；所有已 resolved
    且无未解决讨论的自动评论，都必须按解决指纹复查一次。
    """
    normalized = (body or "").strip().lower()
    if not normalized:
        return "none"
    not_needed_markers = (
        "不成立", "误报", "不需要", "无需", "不用", "暂不", "不处理",
        "不是问题", "没有问题", "不会发生", "到不了", "not a bug",
        "false positive", "won't fix", "wontfix", "no need",
    )
    fixed_markers = (
        "已修复", "已经修复", "已解决", "已修改", "已处理", "已完成",
        "fixed", "resolved", "done",
    )
    if any(marker in normalized for marker in not_needed_markers):
        return "not_needed"
    if any(marker in normalized for marker in fixed_markers):
        return "fixed"
    return "other"


def infer_original_severity(body: str) -> str:
    """从自动审查评论正文推断原始严重度，作为复查上下文保留。"""
    normalized = (body or "").lower()
    severity_markers = (
        ("critical", ("[严重]", "🔴")),
        ("high", ("[高]", "🟠")),
        ("medium", ("[中]", "🟡")),
        ("low", ("[低]", "🟢")),
    )
    for severity, markers in severity_markers:
        if any(marker in normalized for marker in markers):
            return severity
    return "unknown"


def build_resolved_comment_fingerprint(discussion_state: dict) -> str | None:
    """为当前全部已解决的自动审查评论生成稳定指纹。

    指纹只使用 discussion/note 身份与解决时间，不包含评论正文，避免正文变化或
    脱敏处理影响复查去重。任一自动评论仍未解决时返回 None。
    """
    candidates = discussion_state.get("auto_review_comment_candidates") or []
    if not candidates or any(not bool(item.get("resolved")) for item in candidates):
        return None
    parts = sorted(
        "|".join(
            [
                str(item.get("discussion_id") or ""),
                str(item.get("note_id") or ""),
                str(item.get("resolved_at") or ""),
                str(item.get("human_reply_at") or ""),
            ]
        )
        for item in candidates
    )
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    return digest[:16]


def build_discussion_activity_fingerprint(discussion_state: dict) -> str | None:
    """为本系统全部自动评论的最新互动状态（含未解决时的作者新回复）生成稳定指纹。"""
    candidates = discussion_state.get("auto_review_comment_candidates") or []
    if not candidates:
        return None
    parts = sorted(
        "|".join(
            [
                str(item.get("discussion_id") or ""),
                str(item.get("note_id") or ""),
                "1" if item.get("resolved") else "0",
                str(item.get("resolved_at") or ""),
                str(item.get("human_reply_at") or ""),
                str(item.get("latest_auto_at") or item.get("created_at") or ""),
            ]
        )
        for item in candidates
    )
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    return digest[:16]


def review_author_reply_followup_needed(
    record: dict | None,
    discussion_state: dict,
    reviewed_records: list[dict] | None = None,
) -> tuple[bool, str | None]:
    """判断作者是否在本系统最后一次发言后新增了回复（无论是否点击 Resolve），需立即触发代码核验。"""
    if not record:
        return False, None
    if not discussion_state.get("has_unverified_author_reply"):
        return False, None
    activity_fp = str(discussion_state.get("discussion_activity_fingerprint") or "").strip()
    if not activity_fp:
        return False, None
    audit_records = reviewed_records if reviewed_records is not None else [record]
    if any(
        str(item.get("reviewed_discussion_activity_fingerprint") or "") == activity_fp
        for item in audit_records
        if isinstance(item, dict)
    ):
        return False, None
    return True, "recheck_after_author_reply"


def is_passed_waiting_discussions_record(record: dict | None) -> bool:
    """判断该版本是否已通过本系统代码审查（无中高风险），仅因存在未解决讨论暂缓自动批准。"""
    if not isinstance(record, dict) or not is_completed_review_record(record):
        return False
    if bool(record.get("approved")):
        return False
    outcome = str(record.get("outcome") or "").strip().lower()
    waiting_flag = outcome == "passed_waiting_discussions" or bool(record.get("awaiting_discussions_resolved"))
    if not waiting_flag:
        return False
    sev = record.get("severity") if isinstance(record.get("severity"), dict) else {}
    blocking = sum(int(sev.get(k) or 0) for k in ("critical", "high", "medium"))
    return blocking == 0


def _parse_changes_count_sort_key(value: object) -> int:
    """把 GitLab MR changes_count（如 '7'、'20+'）转为用于短作业优先排序的整数。"""
    raw = str(value or "").strip()
    if not raw:
        return 999
    if raw.endswith("+"):
        raw = raw[:-1]
        try:
            return int(raw) + 50
        except ValueError:
            return 999
    try:
        return int(raw)
    except ValueError:
        return 999


def load_review_attempts(state: dict | None = None) -> dict[str, dict]:
    """读取每个完整 review version 的失败记录；旧 head-only attempts 不再参与新版本退避。"""
    state = state if state is not None else load_review_state()
    attempts = {}
    for record in state.get("attempts", []) or []:
        if not isinstance(record, dict):
            continue
        key = record_version_key(record)
        if key:
            attempts[key] = record
    return attempts


def is_retry_backed_off(attempt: dict | None) -> bool:
    """判断某次审查失败是否仍在退避冷却期内。

    上游模型渠道故障时单轮审查可能空跑 30 分钟以上；没有退避时同一 MR 会被每 20 分钟
    重新捞起、重复拉取 diff 并启动模型。连续失败达到 ``MAX_REVIEW_ATTEMPTS`` 后，
    在 ``REVIEW_RETRY_COOLDOWN_HOURS`` 小时内不再作为候选，冷却结束自动恢复重试。

    ``error_kind == "runner_timeout"`` 的记录不占用上面那套真实失败冷却（那是 runner 被计划
任务执行上限强杀造成的，与 MR 本身是否可审无关，按真实失败算会误伤进 6 小时冷却）；
    但连续超时同样要止损：按 ``timeout_count`` 达到 ``MAX_REVIEW_TIMEOUTS`` 后进入
    ``REVIEW_TIMEOUT_COOLDOWN_HOURS`` 小时的短冷却。

    :param attempt: runner 写入的失败记录，可能为空。
    :return: True 表示本轮应跳过该 MR。
    """
    if not attempt:
        return False
    is_timeout = str(attempt.get("error_kind") or "") == "runner_timeout"
    try:
        fail_count = int(attempt.get("fail_count") or 0)
    except (TypeError, ValueError):
        fail_count = 0
    try:
        timeout_count = int(attempt.get("timeout_count") or 0)
    except (TypeError, ValueError):
        timeout_count = 0
    if is_timeout:
        # 超时记录：只看 timeout_count，不看 fail_count（避免把一次超时当成一次真实失败）。
        if timeout_count < MAX_REVIEW_TIMEOUTS:
            return False
        # 递增冷却：2h -> 4h -> 8h -> 16h -> 24h（封顶）。同一 MR 连续超时越多，
        # 说明越可能是环境/规模问题而非偶发，用指数退避把无效重试成本压下来。
        over = max(0, timeout_count - MAX_REVIEW_TIMEOUTS)
        cooldown_hours = min(
            REVIEW_TIMEOUT_COOLDOWN_HOURS * (2 ** over),
            REVIEW_TIMEOUT_COOLDOWN_MAX_HOURS,
        )
    else:
        if fail_count < MAX_REVIEW_ATTEMPTS:
            return False
        cooldown_hours = REVIEW_RETRY_COOLDOWN_HOURS
    last_fail_at = attempt.get("last_fail_at")
    if not last_fail_at:
        return False
    try:
        failed_at = datetime.fromisoformat(str(last_fail_at))
    except ValueError:
        return False
    if failed_at.tzinfo is None:
        failed_at = failed_at.astimezone()
    return now_local() - failed_at < timedelta(hours=cooldown_hours)


def match_user(user: dict, target: str) -> dict | None:
    name = user.get("name") or ""
    username = user.get("username") or ""
    if name == target or username == target:
        return {"id": user.get("id"), "name": name, "username": username, "match": "exact"}
    if target in name or target in username:
        return {"id": user.get("id"), "name": name, "username": username, "match": "contains"}
    return None


def build_unfetched_approval_state() -> dict:
    """构造“本轮未请求审批接口”的占位状态。

    ``already_approved`` 取 False，与“未审批通过”一致：这类 MR 既不进入面板待审列表
    （reviewer 未命中），也不会成为候选，因此不会因占位值被误审。
    """
    return {
        "approved": None,
        "approvals_required": None,
        "approvals_left": None,
        "approved_by": [],
        "matched_approvers": [],
        "already_approved": False,
        "already_approved_by_target": False,
        "fetched": False,
    }


def build_failed_approval_state(error: str) -> dict:
    """构造审批接口读取失败的状态。

    approval 不再决定是否审查当前 head；读取失败只影响面板展示与 summary.fetch_failed，
    不能把未知状态伪造成“已审批”，也不能因此跳过当前 head 的代码审查。
    """
    state = build_unfetched_approval_state()
    state.update({"fetch_error": error, "fetch_failed": True, "already_approved": False})
    return state


def build_failed_discussion_state(error: str) -> dict:
    """构造讨论接口读取失败的状态。

    ``has_unresolved_discussions`` 取 True，使该 MR 本轮不成为候选：讨论状态未知时
    保守跳过，避免重复评论；失败原因会写入 summary 供排查。
    """
    return {
        "has_unresolved_discussions": True,
        "unresolved_discussion_count": 0,
        "unresolved_discussions": [],
        # 讨论状态读取失败时按「本轮跳过」处理；自动评论计数保持 0，
        # 避免把未知状态误当成「本版本已审过」而永久漏审。
        "auto_review_comment_count": 0,
        "fetch_error": error,
        "fetch_failed": True,
        # 讨论 API 失败时没有读到当前 MR 列表项；让调用方用预采集的 head_sha 判断是否是失败后恢复审查。
        "head_sha": None,
    }


def fetch_approval_state(session: requests.Session, base_url: str, iid: int) -> dict:
    """读取 MR 审批状态。

    GitLab 在 approvals_required=0 且 approved_by=[] 时也可能返回 approved=true，
    这只表示“无需审批”，不是用户说的“已经审核通过”。因此跳过条件采用：
    1) approved_by 非空；或
    2) 明确有 approvals_required > 0 且 approvals_left == 0。
    """
    approval_url = f"{base_url}/api/v4/projects/{quote(PROJECT_PATH, safe='')}/merge_requests/{iid}/approvals"
    resp = session.get(approval_url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    approval = resp.json()

    approved_by = []
    matched_approvers = []
    for item in approval.get("approved_by") or []:
        user = item.get("user") or {}
        approved_user = {"id": user.get("id"), "name": user.get("name"), "username": user.get("username")}
        approved_by.append(approved_user)
        matched = match_user(user, REVIEWER_TARGET)
        if matched:
            matched_approvers.append(matched)

    approvals_required = approval.get("approvals_required")
    approvals_left = approval.get("approvals_left")
    approved_flag = bool(approval.get("approved"))
    explicit_approved = bool(approved_by)
    required_approval_satisfied = (
        approved_flag
        and isinstance(approvals_required, int)
        and approvals_required > 0
        and approvals_left == 0
    )
    already_approved = explicit_approved or required_approval_satisfied

    return {
        "approved": approved_flag,
        "approvals_required": approvals_required,
        "approvals_left": approvals_left,
        "approved_by": approved_by,
        "matched_approvers": matched_approvers,
        "already_approved": already_approved,
        "already_approved_by_target": bool(matched_approvers),
        # 标记为真实读取，便于区分“未请求接口”的占位状态与真实结果。
        "fetched": True,
    }


def fetch_discussion_state(
    session: requests.Session,
    base_url: str,
    iid: int,
    head_sha: str | None = None,
) -> dict:
    """读取 MR 讨论状态：未解决主题数量 + 本版本已有的自动审查行评论数量。

    自动巡检只在同时满足下面两条时才重新进入代码审查：
    - 当前没有未解决主题：有未解决主题说明上一轮评论仍待作者处理，跳过避免重复评论/重复通知；
    - 当前 head_sha 尚未审过、或本版本没有留下自动审查评论：同一 head_sha 已经贴过行级反馈时，
      再跑一遍只会得到同样结论、白花十几分钟和一轮 token；作者 push 新提交后 head_sha 变化，
      records 里没有新版本，会自动重新进入审查，因此不会漏审任何代码变更。

    只有 ``resolvable=true 且 resolved=false`` 的 note 才算未解决主题；普通不可解决 MR note、
    系统 note 不参与阻塞判断。自动评论按正文里的固定署名标记（``AUTO_REVIEW_COMMENT_MARKER``）
    识别，人工评论不计入，避免把人工意见误当成「本版本已自动审过」而漏审。

    这里只统计「MR 上共有多少条自动审查行评论」，**不判断它们属于哪个版本**：
    GitLab 会在新提交后改写旧评论的 ``position.head_sha``，按评论位置判版本会把旧评论
    误认成本版本已审、导致新提交漏审（实测 MR !41316）。版本判定由调用方用
    ``reviewed_state.json`` 的 records 完成。

    :param session: 用于请求 GitLab API 的会话。
    :param base_url: GitLab 服务地址。
    :param iid: MR IID。
    :param head_sha: 保留参数以兼容调用方；本函数不再用它做版本判定。
    :return: 讨论状态字典，含未解决主题明细与自动评论总数。
    """
    discussions_url = (
        f"{base_url}/api/v4/projects/{quote(PROJECT_PATH, safe='')}"
        f"/merge_requests/{iid}/discussions"
    )
    unresolved = []
    self_unresolved_count = 0
    other_unresolved_count = 0
    auto_review_comment_candidates = []
    auto_review_comment_count = 0
    latest_approval_at = ""
    latest_approval_dt = None
    latest_target_approval_at = ""
    latest_target_approval_dt = None
    page = 1
    while True:
        resp = session.get(
            discussions_url,
            params={"per_page": LIST_PAGE_SIZE, "page": page},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        for discussion in resp.json():
            notes = discussion.get("notes") or []
            for note in notes:
                if not note.get("system"):
                    continue
                note_body = str(note.get("body") or "").strip().lower()
                if note_body == "approved this merge request" or (
                    note_body.startswith("approved this merge request") and "unapproved" not in note_body
                ):
                    created_at = str(note.get("created_at") or "").strip()
                    parsed_at = parse_state_timestamp(created_at)
                    if created_at and parsed_at is not None:
                        if latest_approval_dt is None or parsed_at > latest_approval_dt:
                            latest_approval_dt = parsed_at
                            latest_approval_at = created_at
                        if match_user(note.get("author") or {}, REVIEWER_TARGET):
                            if latest_target_approval_dt is None or parsed_at > latest_target_approval_dt:
                                latest_target_approval_dt = parsed_at
                                latest_target_approval_at = created_at
            unresolved_notes = [
                note for note in notes
                if note.get("resolvable") and not note.get("resolved")
            ]
            if unresolved_notes:
                first_note = unresolved_notes[0]
                position = first_note.get("position") or {}
                is_self_unresolved = any(
                    (not n.get("system"))
                    and (
                        AUTO_REVIEW_COMMENT_MARKER in str(n.get("body") or "")
                        or "<!-- codex-review:" in str(n.get("body") or "")
                    )
                    for n in notes
                )
                if is_self_unresolved:
                    self_unresolved_count += 1
                else:
                    other_unresolved_count += 1
                unresolved.append(
                    {
                        "discussion_id": discussion.get("id"),
                        "note_id": first_note.get("id"),
                        "author": (first_note.get("author") or {}).get("name"),
                        "created_at": first_note.get("created_at"),
                        "is_self_auto": is_self_unresolved,
                        "file": position.get("new_path") or position.get("old_path"),
                        "line": position.get("new_line") or position.get("old_line"),
                        "body_preview": str(first_note.get("body") or "")[:160],
                    }
                )
            # 单独统计自动审查留下的行评论（含已被作者 resolve 的）。
            # 注意：不能用 note.position.head_sha 判断「评论属于哪个版本」——GitLab 在
            # 作者 push 新提交后，会把仍能定位的旧评论 position.head_sha 改写成最新 head
            # （实测 MR !41316：10-08 创建的评论，head_sha 被改写成 10-09 的新提交），
            # 用它做判定会把旧评论误认成本版本已审，导致新提交永久漏审。
            # 「本版本是否已审」一律以本地 reviewed_state.json 的 records 为准。
            auto_notes_in_discussion = []
            for note in notes:
                if note.get("system"):
                    continue
                body_str = str(note.get("body") or "")
                is_auto_note = (AUTO_REVIEW_COMMENT_MARKER in body_str) or ("<!-- codex-review:" in body_str)
                if not is_auto_note:
                    continue
                if note.get("position") or {}:
                    auto_review_comment_count += 1
                auto_notes_in_discussion.append(note)
            if auto_notes_in_discussion:
                # GitLab 的 resolved 是 discussion 级状态；同一 discussion 的自动评论和
                # 作者回复各自是 note。用“自动 note 后是否有更新的作者/评审人回复”
                # 判断该主题是否在审查后被处理过。
                first_auto = min(auto_notes_in_discussion, key=lambda n: str(n.get("created_at") or ""))
                latest_auto = max(auto_notes_in_discussion, key=lambda n: str(n.get("created_at") or ""))
                latest_human = None
                for note in notes:
                    if note.get("system"):
                        continue
                    if note in auto_notes_in_discussion:
                        continue
                    # 自动评论本身已单独收集；这里只保留作者/评审人的处理回复。
                    # 不按固定用户名排除，避免不同 MR 的人工作业被误丢弃。
                    if not latest_human or str(note.get("created_at") or "") > str(latest_human.get("created_at") or ""):
                        latest_human = note
                latest_auto_at = str(latest_auto.get("created_at") or "")
                latest_human_at = str(latest_human.get("created_at") or "") if latest_human else ""
                has_unverified_reply = bool(latest_human and latest_human_at > latest_auto_at)
                pos_src = (first_auto.get("position") or {}) or (latest_auto.get("position") or {})
                auto_review_comment_candidates.append(
                    {
                        "discussion_id": discussion.get("id"),
                        "note_id": first_auto.get("id"),
                        "created_at": first_auto.get("created_at"),
                        "latest_auto_at": latest_auto_at,
                        "resolved": bool(next((n.get("resolved") for n in notes if n.get("resolvable")), first_auto.get("resolved"))),
                        "resolved_at": next((n.get("resolved_at") for n in notes if n.get("resolvable") and n.get("resolved") and n.get("resolved_at")), None),
                        "human_reply_at": latest_human_at or None,
                        "human_reply_author": ((latest_human.get("author") or {}).get("name") if latest_human else None),
                        "human_reply_body": (str(latest_human.get("body") or "").strip()[:300] if latest_human else ""),
                        "has_unverified_author_reply": has_unverified_reply,
                        "author_disposition": classify_author_disposition(
                            str(latest_human.get("body") or "") if latest_human else ""
                        ),
                        "original_severity": infer_original_severity(
                            str(first_auto.get("body") or "")
                        ),
                        "file": pos_src.get("new_path") or pos_src.get("old_path"),
                        "line": pos_src.get("new_line") or pos_src.get("old_line"),
                        "title": str(first_auto.get("body") or "").splitlines()[0] if first_auto.get("body") else "",
                    }
                )

        next_page = resp.headers.get("X-Next-Page")
        if not next_page:
            break
        page = int(next_page)

    return {
        "head_sha": head_sha,
        "has_unresolved_discussions": bool(unresolved),
        "unresolved_discussion_count": len(unresolved),
        "self_unresolved_discussion_count": self_unresolved_count,
        "other_unresolved_discussion_count": other_unresolved_count,
        "has_self_unresolved_discussions": self_unresolved_count > 0,
        "has_other_unresolved_discussions": other_unresolved_count > 0,
        "has_unverified_author_reply": any(
            bool(item.get("has_unverified_author_reply")) for item in auto_review_comment_candidates
        ),
        "unresolved_discussions": unresolved,
        "auto_review_comment_count": auto_review_comment_count,
        "resolved_auto_review_comment_count": sum(
            1 for item in auto_review_comment_candidates if item.get("resolved")
        ),
        "auto_review_comment_candidates": auto_review_comment_candidates,
        "resolved_comment_fingerprint": build_resolved_comment_fingerprint(
            {"auto_review_comment_candidates": auto_review_comment_candidates}
        ),
        "discussion_activity_fingerprint": build_discussion_activity_fingerprint(
            {"auto_review_comment_candidates": auto_review_comment_candidates}
        ),
        "latest_approval_at": latest_approval_at,
        "latest_target_approval_at": latest_target_approval_at,
    }


def fetch_opened_merge_requests(session: requests.Session, list_url: str) -> list[dict]:
    """分页读取全部 opened MR，避免超过 100 条时静默漏检。

    :param session: 用于请求 GitLab API 的会话。
    :param list_url: 项目 opened MR 列表接口地址。
    :return: 按 GitLab 返回顺序排列的 opened MR 列表。
    """
    items = []
    page = 1
    while True:
        resp = session.get(
            list_url,
            params={
                "state": "opened",
                "per_page": LIST_PAGE_SIZE,
                "page": page,
                "order_by": "updated_at",
                "sort": "desc",
            },
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        page_items = resp.json()
        if not page_items:
            break
        items.extend(page_items)
        next_page = resp.headers.get("X-Next-Page")
        if not next_page:
            break
        page = int(next_page)
    return items


def fetch_approval_state_for_mr(item: dict, *, base_url: str, headers: dict[str, str]) -> tuple[int, dict]:
    """在线程池中读取单个 MR 的审批状态。

    :param item: GitLab opened MR 列表项。
    :param base_url: GitLab 服务地址。
    :param headers: GitLab API 请求头。
    :return: MR IID 与审批状态的二元组。
    """
    iid = int(item["iid"])
    session = get_thread_http_session(headers)
    try:
        return iid, fetch_approval_state(session, base_url, iid)
    except Exception as exc:  # noqa: BLE001 - 单个 MR 读取失败不应炸掉整轮巡检
        # 原先任一线程抛错会让整轮预筛失败，51 个 MR 的巡检被一个接口异常拖垮；
        # 这里降级为“该 MR 本轮跳过”，并通过 summary.fetch_failed 显式上报，避免静默漏审。
        return iid, build_failed_approval_state(f"{type(exc).__name__}: {exc}")


def fetch_discussion_state_for_mr(item: dict, *, base_url: str, headers: dict[str, str]) -> tuple[int, dict]:
    """在线程池中读取单个候选 MR 的讨论状态（未解决主题 + 本版本自动评论）。

    :param item: GitLab opened MR 列表项。
    :param base_url: GitLab 服务地址。
    :param headers: GitLab API 请求头。
    :return: MR IID 与讨论状态的二元组。
    """
    iid = int(item["iid"])
    head_sha = item.get("sha") or (item.get("diff_refs") or {}).get("head_sha")
    session = get_thread_http_session(headers)
    try:
        return iid, fetch_discussion_state(session, base_url, iid, head_sha)
    except Exception as exc:  # noqa: BLE001 - 同上，单点失败降级为跳过该 MR
        return iid, build_failed_discussion_state(f"{type(exc).__name__}: {exc}")


def fetch_mr_detail_for_iid(item: dict, *, base_url: str, headers: dict[str, str]) -> tuple[int, dict]:
    """Fetch MR detail so review identity uses the current full diff refs from the detail API."""
    iid = int(item["iid"])
    session = get_thread_http_session(headers)
    project = quote(PROJECT_PATH, safe="")
    url = f"{base_url}/api/v4/projects/{project}/merge_requests/{iid}"
    try:
        response = session.get(url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        payload = response.json()
        return iid, payload if isinstance(payload, dict) else {"fetch_error": "detail response is not an object"}
    except Exception as exc:  # noqa: BLE001 - a single detail failure must not abort the whole scan
        return iid, {"fetch_error": f"{type(exc).__name__}: {exc}"}


def fetch_latest_version_created_at(
    session: requests.Session,
    base_url: str,
    iid: int,
    head_sha: str = "",
) -> str:
    """获取当前 MR 最新 diff version 在 GitLab 的推送/生成时间。"""
    versions_url = (
        f"{base_url}/api/v4/projects/{quote(PROJECT_PATH, safe='')}"
        f"/merge_requests/{iid}/versions"
    )
    try:
        resp = session.get(versions_url, params={"per_page": 20, "page": 1}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        versions = resp.json()
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(versions, list) or not versions:
        return ""
    target_sha = str(head_sha or "").strip()
    if target_sha:
        for item in versions:
            if isinstance(item, dict) and str(item.get("head_commit_sha") or "").strip() == target_sha:
                return str(item.get("created_at") or "").strip()
    first = versions[0]
    return str(first.get("created_at") or "").strip() if isinstance(first, dict) else ""


def apply_current_version_approval_evidence(
    session: requests.Session | None,
    base_url: str,
    iid: int,
    head_sha: str,
    approval_state: dict,
    discussion_state: dict,
    latest_completed_record: dict | None = None,
) -> dict:
    """结合本地完整记录与 GitLab 实时审批时间戳，判断当前最新代码是否已被人工点击审查通过。"""
    if not isinstance(approval_state, dict) or approval_state.get("fetch_failed"):
        return approval_state
    if latest_completed_record and approval_state.get("already_approved_by_target") is True:
        approval_state["approved_for_current_head"] = True
        return approval_state

    is_approved_now = bool(
        approval_state.get("already_approved_by_target") is True
        or approval_state.get("already_approved") is True
    )
    if not is_approved_now:
        approval_state["approved_for_current_head"] = False
        return approval_state

    approval_ts = ""
    if isinstance(discussion_state, dict):
        if approval_state.get("already_approved_by_target") is True:
            approval_ts = str(discussion_state.get("latest_target_approval_at") or "").strip()
        if not approval_ts:
            approval_ts = str(discussion_state.get("latest_approval_at") or "").strip()
    approval_dt = parse_state_timestamp(approval_ts)
    if approval_dt is None or session is None:
        approval_state["approved_for_current_head"] = False
        return approval_state

    version_ts = fetch_latest_version_created_at(session, base_url, iid, head_sha)
    version_dt = parse_state_timestamp(version_ts)
    if version_dt is not None and approval_dt >= version_dt:
        approval_state["approved_for_current_head"] = True
        approval_state["current_head_approved_at"] = approval_ts
        approval_state["current_version_created_at"] = version_ts
    else:
        approval_state["approved_for_current_head"] = False
    return approval_state


def current_version_human_disposition(record: dict | None, approval: dict) -> str:
    if not isinstance(approval, dict) or approval.get("fetch_failed"):
        return ""
    # 1. 最新代码版本推送后在 GitLab 产生了新的批准事件（即使本地尚无完整自动审查记录，
    #    或上轮是 incomplete），也必须立即尊重人工点击的“审查通过”并停止审查；
    # 2. 兼容本地已有当前版本完整完成记录 + 目标审查人保持批准状态的旧路径。
    if approval.get("approved_for_current_head") is True:
        return "current_version_reviewer_approved"
    if not record:
        return ""
    if approval.get("already_approved_by_target") is True:
        return "current_version_reviewer_approved"
    if review_coverage.record_requires_manual_requirement_check(record):
        return "manual_requirement_check"
    return ""


def incomplete_recovery_wait_reason(
    *,
    incomplete_review_recovery: bool,
    has_unresolved_discussions: bool,
    followup_needed: bool,
    discussion_state: dict | None,
    head_records: list[dict] | None,
) -> str:
    """判定同版本未完成审查是否应停止继续自动捞起，避免死循环重跑与重复发信。

    - 若线上已存在本系统留下的自动审查评论（auto_review_comment_count > 0）
      且 MR 当前仍存在未解决讨论（has_unresolved_discussions=True），说明已明确阻塞待作者修复，
      挂起等待新 commit 或全部 resolve 后再复查；
    - 即使暂未挂出自动评论，同一 version_key 连续未完成补审达到上限后也自动熔断。
    """
    if not incomplete_review_recovery or followup_needed:
        return ""
    auto_count = int((discussion_state or {}).get("auto_review_comment_count") or 0)
    if has_unresolved_discussions and auto_count > 0:
        return "waiting_author_fix_with_unresolved"
    rounds = 0
    for rec in head_records or []:
        if not isinstance(rec, dict):
            continue
        try:
            rounds = max(rounds, int(rec.get("incomplete_recovery_rounds") or 0))
        except (TypeError, ValueError):
            pass
    if rounds >= MAX_INCOMPLETE_RECOVERY_ROUNDS:
        return "incomplete_recovery_round_limit"
    return ""


def determine_review_disposition(
    *,
    matched: bool,
    is_draft: bool,
    already_reviewed: bool,
    has_unresolved_discussions: bool,
    already_commented_same_head_sha: bool,
    followup_needed: bool,
    backed_off: bool,
    incomplete_review_recovery: bool,
    identity_complete: bool = True,
    human_disposition: str = "",
    incomplete_waiting_reason: str = "",
    external_only_unresolved: bool = False,
    unreviewed_head_recheck: bool = False,
    author_reply_followup: bool = False,
    auto_approve_ready: bool = False,
) -> tuple[bool, list[str]]:
    """只按当前 head 的审查状态决定是否进入自动审查。

    当前版本由完整审查身份决定，不用旧批准推断新版本；
    - 他人/外部工具留下的未解决讨论不挡住本系统对该版本的首次审查（external_only_unresolved=True）；
    - 作者推送新 commit 产生尚未完整审查的新版本时（unreviewed_head_recheck=True），不被旧版本遗留的未解决讨论挡住，自动复核最新代码是否已解决问题；
    - 作者在本系统讨论下新增回复后（即使尚未点 Resolve），立即触发代码核验（author_reply_followup=True）；
    - 已通过本系统审查且所有未解决讨论均已清零的版本走免模型秒批（auto_approve_ready=True）。
    """
    reasons: list[str] = []
    if not identity_complete:
        reasons.append("review_identity_incomplete")
    if human_disposition:
        reasons.append(human_disposition)
    if is_draft:
        reasons.append("draft_or_wip")
    if not matched:
        reasons.append("reviewer_not_match")
    if auto_approve_ready:
        reasons.append("ready_for_auto_approve_only")
    any_followup = bool(followup_needed or author_reply_followup)
    if incomplete_waiting_reason and not author_reply_followup:
        reasons.append(incomplete_waiting_reason)
    elif (
        has_unresolved_discussions
        and not incomplete_review_recovery
        and not external_only_unresolved
        and not unreviewed_head_recheck
        and not author_reply_followup
    ):
        reasons.append("unresolved_discussions")
    if already_commented_same_head_sha and not any_followup and not incomplete_review_recovery:
        reasons.append("already_commented_same_head_sha")
    elif already_reviewed and not any_followup and not incomplete_review_recovery:
        reasons.append("already_reviewed_same_head_sha")
    if backed_off:
        reasons.append("retry_backoff")
    return not reasons, reasons


def build_result() -> dict:
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    base_url = cfg.get("gitlab", "url").rstrip("/")
    token = cfg.get("gitlab", "token")
    headers = {"PRIVATE-TOKEN": token}
    state = load_review_state()
    seen = load_seen_reviews(state)
    incomplete_review_keys = load_incomplete_review_keys(state)
    review_attempts = load_review_attempts(state)
    latest_review_records = load_latest_review_record(state)
    all_review_records = [
        record for record in (state.get("records") or [])
        if is_completed_review_record(record)
    ]

    session = create_http_session(headers)
    list_url = f"{base_url}/api/v4/projects/{quote(PROJECT_PATH, safe='')}/merge_requests"
    # 列表接口已经包含 reviewer、draft、sha 等筛选字段，无需再为每个 MR 请求详情接口。
    items = fetch_opened_merge_requests(session, list_url)

    result = {
        "project": PROJECT_PATH,
        "opened_count": len(items),
        "reviewer_target": REVIEWER_TARGET,
        "generated_at": None,
        "summary": {
            "candidate_count": 0,
            "draft_or_wip_count": 0,
            "reviewer_not_match_count": 0,
            "already_approved_count": 0,
            "reviewer_match_but_already_approved_count": 0,
            "stale_approval_count": 0,
            "already_reviewed_same_head_sha_count": 0,
            "reviewer_match_but_already_reviewed_count": 0,
            "unresolved_discussion_mr_count": 0,
            "unresolved_discussion_count": 0,
            "reviewer_match_but_unresolved_discussion_count": 0,
            "reviewer_match_recheck_after_discussions_resolved_count": 0,
            "already_commented_same_head_sha_count": 0,
            "reviewer_match_but_already_commented_count": 0,
            "followup_after_comments_resolved_count": 0,
            "author_reply_followup_count": 0,
            "auto_approve_ready_count": 0,
            "incomplete_review_recovery_count": 0,
            "incomplete_review_recovery_with_unresolved_count": 0,
            "reviewer_match_waiting_review_count": 0,
            "retry_backoff_count": 0,
            "fetch_failed_count": 0,
        },
        "mrs": [],
    }

    prepared_items = []
    for item in items:
        iid = int(item["iid"])
        mr = item
        reviewers = mr.get("reviewers") or []
        matched = []
        for rv in reviewers:
            matched_user = match_user(rv, REVIEWER_TARGET)
            if matched_user:
                matched.append(matched_user)

        is_draft = bool(
            mr.get("draft")
            or mr.get("work_in_progress")
            or str(mr.get("title", "")).lower().startswith(("draft:", "wip:"))
        )
        diff_refs = mr.get("diff_refs") or {}
        head_sha = mr.get("sha") or diff_refs.get("head_sha")
        base_sha = diff_refs.get("base_sha")
        start_sha = diff_refs.get("start_sha")
        review_identity = review_coverage.build_review_identity(
            PROJECT_PATH,
            iid,
            {"head_sha": head_sha, "base_sha": base_sha, "start_sha": start_sha},
        )
        identity_complete = review_coverage.review_identity_complete(review_identity)
        identity_key = str(review_identity.get("version_key") or "")
        already_reviewed = bool(identity_complete and identity_key in seen)
        prepared_items.append(
            {
                "item": item,
                "iid": iid,
                "reviewers": reviewers,
                "matched": matched,
                "is_draft": is_draft,
                "head_sha": head_sha,
            "base_sha": base_sha,
            "start_sha": start_sha,
            "review_identity": review_identity,
            "identity_complete": identity_complete,
            "review_version_key": identity_key,
                "already_reviewed": already_reviewed,
            }
        )

    # 审批状态只对“reviewer 命中且非 draft”的 MR 才有判定意义：
    # 其余 MR 无论审批结果如何都会被 reviewer/draft 条件拒绝，逐条请求属于纯浪费
    # （实测 51 个 opened MR 中 47 次结果从未被使用）。未请求的 MR 统一填占位状态。
    # MR 列表接口通常不返回完整 diff_refs；reviewer 命中的非 Draft MR 必须读取详情，
    # 否则 base/start 为空会把所有候选误判为 review_identity_incomplete。
    detail_targets = [
        context["item"]
        for context in prepared_items
        if context["matched"] and not context["is_draft"]
    ]
    detail_states: dict[int, dict] = {}
    if detail_targets:
        detail_worker = partial(fetch_mr_detail_for_iid, base_url=base_url, headers=headers)
        worker_count = min(MAX_HTTP_WORKERS, len(detail_targets))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            for detail_iid, detail_payload in executor.map(detail_worker, detail_targets):
                detail_states[detail_iid] = detail_payload

    for context in prepared_items:
        if context["iid"] not in detail_states:
            continue
        detail = detail_states[context["iid"]]
        merged_item = dict(context["item"])
        if not detail.get("fetch_error"):
            merged_item.update(detail)
            detail_reviewers = detail.get("reviewers")
            if isinstance(detail_reviewers, list):
                context["reviewers"] = detail_reviewers
                context["matched"] = [
                    matched_user
                    for reviewer in detail_reviewers
                    if (matched_user := match_user(reviewer, REVIEWER_TARGET))
                ]
            context["is_draft"] = bool(
                detail.get("draft")
                or detail.get("work_in_progress")
                or str(detail.get("title", "")).lower().startswith(("draft:", "wip:"))
            )
        else:
            context["detail_fetch_error"] = detail.get("fetch_error")
        context["item"] = merged_item
        diff_refs = merged_item.get("diff_refs") or {}
        head_sha = merged_item.get("sha") or diff_refs.get("head_sha")
        base_sha = diff_refs.get("base_sha")
        start_sha = diff_refs.get("start_sha")
        identity = review_coverage.build_review_identity(
            PROJECT_PATH,
            context["iid"],
            {"head_sha": head_sha, "base_sha": base_sha, "start_sha": start_sha},
        )
        context["head_sha"] = head_sha
        context["base_sha"] = base_sha
        context["start_sha"] = start_sha
        context["review_identity"] = identity
        context["identity_complete"] = review_coverage.review_identity_complete(identity)
        context["review_version_key"] = str(identity.get("version_key") or "")
        context["already_reviewed"] = bool(context["identity_complete"] and context["review_version_key"] in seen)

    approval_targets = [
        context["item"]
        for context in prepared_items
        if context["matched"] and not context["is_draft"]
    ]
    approval_states = {
        int(context["iid"]): build_unfetched_approval_state()
        for context in prepared_items
        if not (context["matched"] and not context["is_draft"])
    }
    if approval_targets:
        approval_worker = partial(fetch_approval_state_for_mr, base_url=base_url, headers=headers)
        worker_count = min(MAX_HTTP_WORKERS, len(approval_targets))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            for iid, approval_state in executor.map(approval_worker, approval_targets):
                approval_states[iid] = approval_state

    discussion_candidates = [
        context["item"]
        for context in prepared_items
        if context["matched"]
        and not context["is_draft"]
    ]
    discussion_states = {}
    if discussion_candidates:
        discussion_worker = partial(fetch_discussion_state_for_mr, base_url=base_url, headers=headers)
        worker_count = min(MAX_HTTP_WORKERS, len(discussion_candidates))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            for iid, discussion_state in executor.map(discussion_worker, discussion_candidates):
                discussion_states[iid] = discussion_state

    for context in prepared_items:
        mr = context["item"]
        iid = context["iid"]
        reviewers = context["reviewers"]
        matched = context["matched"]
        is_draft = context["is_draft"]
        head_sha = context["head_sha"]
        base_sha = context["base_sha"]
        start_sha = context["start_sha"]
        review_identity = context["review_identity"]
        identity_complete = context["identity_complete"]
        review_key = context["review_version_key"]
        already_reviewed = context["already_reviewed"]
        approval_state = approval_states[iid]
        already_approved = bool(approval_state["already_approved"])
        discussion_state = {
            "has_unresolved_discussions": False,
            "unresolved_discussion_count": 0,
            "unresolved_discussions": [],
            "auto_review_comment_count": 0,
        }
        # reviewer 命中的非 Draft MR 一律拉 discussions：旧 approval 不能掩盖当前 head 的人工阻塞意见。
        if iid in discussion_states:
            discussion_state = discussion_states[iid]
        has_unresolved_discussions = bool(discussion_state["has_unresolved_discussions"])
        # 本版本（同一 head_sha）已经审过、并且当时留下了自动审查行评论时，不再重复审查：
        # 代码没变、结论不会变，重跑只会再花十几分钟和一轮 token。
        # 判定必须同时满足「records 里有当前 head_sha」与「MR 上存在自动审查行评论」：
        #   - 只看评论：GitLab 会改写旧评论 position.head_sha，新提交后会把旧评论误认成本版本（漏审）；
        #   - 只看 records：审过但没留下评论（例如直接批准）时不适用，且审批状态已单独处理。
        # 作者 push 新提交后 head_sha 变化、records 里没有新版本，会自动重新进入审查，不会漏审。
        auto_review_comment_count = int(discussion_state.get("auto_review_comment_count", 0))
        already_commented_same_head_sha = bool(already_reviewed and auto_review_comment_count > 0)
        # 同一 head 只有兜底/未完成记录时，仍属于需要重新审查。若此时有人新增
        # 未解决讨论，也不能把该 MR 永久挡在候选外；恢复审查后由评论脚本按位置/标题去重。
        incomplete_review_recovery = review_key in incomplete_review_keys
        prior_review_records = [
            record
            for record in all_review_records
            if record_version_key(record) == review_key
        ]
        head_records = [
            record
            for record in (state.get("records") or [])
            if record_version_key(record) == review_key
        ]
        head_records.sort(key=lambda item: str(item.get("reviewed_at") or ""))
        latest_head_record = head_records[-1] if head_records else {}
        coverage_resume = bool(incomplete_review_recovery and latest_head_record.get("coverage_required") is True)
        reviewed_unit_ids = list(latest_head_record.get("reviewed_unit_ids") or [])
        remaining_unit_ids = list(latest_head_record.get("remaining_unit_ids") or [])
        findings_delivered = latest_head_record.get("findings_delivered")
        followup_needed, followup_reason = review_followup_needed(
            latest_review_records.get(review_key),
            discussion_state,
            prior_review_records,
        )
        author_reply_followup, author_reply_reason = review_author_reply_followup_needed(
            latest_review_records.get(review_key),
            discussion_state,
            prior_review_records,
        )
        # 已批准或待人工核对都只对同一已覆盖版本生效。
        # 审查失败退避：同一 head_sha 连续失败达上限后冷却一段时间，
        # 避免上游渠道故障期间每轮重复拉 diff 并启动模型空跑。
        attempt = review_attempts.get(review_key)
        backed_off = is_retry_backed_off(attempt)
        latest_record_for_head = latest_review_records.get(review_key)
        if matched and not is_draft:
            apply_current_version_approval_evidence(
                session,
                base_url,
                iid,
                head_sha,
                approval_state,
                discussion_state,
                latest_record_for_head,
            )
        human_disposition = current_version_human_disposition(latest_record_for_head, approval_state)
        prior_records_for_iid = [
            record for record in all_review_records
            if (record.get("project"), str(record.get("iid"))) == (PROJECT_PATH, str(iid))
        ]
        reviewed_head_sha = str((latest_record_for_head or {}).get("head_sha") or "")
        head_review_status = (
            "current" if already_reviewed else "stale" if prior_records_for_iid else "unreviewed"
        )
        # approval 仅当未命中本版本真实批准时间证据、且本地无当前头完整记录时才视为过时批准。
        stale_approval = bool(
            already_approved
            and not approval_state.get("approved_for_current_head")
            and head_review_status != "current"
        )
        # 已通过本系统审查（无中高风险）、之前因外部讨论未清零而暂缓批准的版本：
        # 一旦全 MR 未解决讨论归零，走免模型自动秒批路径。
        auto_approve_ready = bool(
            matched
            and not is_draft
            and identity_complete
            and not human_disposition
            and not has_unresolved_discussions
            and is_passed_waiting_discussions_record(latest_record_for_head)
        )
        # 他人/其他工具留下的未解决讨论不挡住本系统对当前版本的首次审查；
        # 自动审批阶段仍由 gitlab_approve.py 强制检查零未解决讨论。
        external_only_unresolved = bool(
            has_unresolved_discussions
            and not bool(discussion_state.get("has_self_unresolved_discussions"))
            and not already_reviewed
        )
        # 作者推送新 commit（当前版本尚未完成审查）时，只要讨论状态读取正常，
        # 不再被旧版本遗留的未解决讨论（含本系统自动评论/追问）挡住，自动进入审查核验新代码是否已修复；
        # 本版本完整审完后 already_reviewed=True 会立即恢复拦截，避免同版本反复空跑。
        unreviewed_head_recheck = bool(
            has_unresolved_discussions
            and not bool(discussion_state.get("fetch_failed"))
            and not already_reviewed
            and not incomplete_review_recovery
        )
        candidate, reason = determine_review_disposition(
            matched=matched,
            is_draft=is_draft,
            already_reviewed=already_reviewed,
            has_unresolved_discussions=has_unresolved_discussions,
            already_commented_same_head_sha=already_commented_same_head_sha,
            followup_needed=followup_needed,
            backed_off=backed_off,
            incomplete_review_recovery=incomplete_review_recovery,
            identity_complete=identity_complete,
            human_disposition=human_disposition,
            incomplete_waiting_reason=incomplete_recovery_wait_reason(
                incomplete_review_recovery=incomplete_review_recovery,
                has_unresolved_discussions=has_unresolved_discussions,
                followup_needed=bool(followup_needed or author_reply_followup),
                discussion_state=discussion_state,
                head_records=head_records,
            ),
            external_only_unresolved=external_only_unresolved,
            unreviewed_head_recheck=unreviewed_head_recheck,
            author_reply_followup=author_reply_followup,
            auto_approve_ready=auto_approve_ready,
        )
        recheck_after_discussions_resolved = bool(candidate and already_reviewed)
        if author_reply_followup:
            recheck_after_discussions_resolved = True
            recheck_reason = author_reply_reason or "recheck_after_author_reply"
        elif followup_needed:
            # 问题已解决且解决动作晚于本版本审查记录 -> 必须重新审查。
            recheck_after_discussions_resolved = True
            recheck_reason = followup_reason or "recheck_after_comments_resolved"
        elif recheck_after_discussions_resolved:
            # 这是候选的说明字段，不放入 reject_reasons，避免把可审查 MR 误标成被拒绝。
            recheck_reason = "recheck_after_discussions_resolved"
        elif candidate and unreviewed_head_recheck and prior_records_for_iid:
            # 新 commit 触发的历史未解决讨论自动复核标记，便于观测与排查。
            recheck_reason = "recheck_new_head_with_unresolved"
        else:
            recheck_reason = None
        if candidate:
            result["summary"]["candidate_count"] += 1
        if is_draft:
            result["summary"]["draft_or_wip_count"] += 1
        if not matched:
            result["summary"]["reviewer_not_match_count"] += 1
        if already_approved:
            result["summary"]["already_approved_count"] += 1
        if matched and already_approved:
            result["summary"]["reviewer_match_but_already_approved_count"] += 1
        if matched and stale_approval:
            result["summary"]["stale_approval_count"] += 1
        if already_reviewed:
            result["summary"]["already_reviewed_same_head_sha_count"] += 1
        if matched and already_reviewed:
            result["summary"]["reviewer_match_but_already_reviewed_count"] += 1
        if has_unresolved_discussions:
            result["summary"]["unresolved_discussion_mr_count"] += 1
            result["summary"]["unresolved_discussion_count"] += discussion_state["unresolved_discussion_count"]
        if matched and has_unresolved_discussions:
            result["summary"]["reviewer_match_but_unresolved_discussion_count"] += 1
        if matched and recheck_after_discussions_resolved:
            result["summary"]["reviewer_match_recheck_after_discussions_resolved_count"] += 1
        if already_commented_same_head_sha:
            result["summary"]["already_commented_same_head_sha_count"] += 1
        if followup_needed:
            result["summary"]["followup_after_comments_resolved_count"] += 1
        if author_reply_followup:
            result["summary"]["author_reply_followup_count"] += 1
        if auto_approve_ready:
            result["summary"]["auto_approve_ready_count"] += 1
        if incomplete_review_recovery:
            result["summary"]["incomplete_review_recovery_count"] += 1
        if incomplete_review_recovery and has_unresolved_discussions:
            result["summary"]["incomplete_review_recovery_with_unresolved_count"] += 1
        if matched and already_commented_same_head_sha:
            result["summary"]["reviewer_match_but_already_commented_count"] += 1
        if candidate and matched:
            result["summary"]["reviewer_match_waiting_review_count"] += 1
        if backed_off:
            result["summary"]["retry_backoff_count"] += 1
        if approval_state.get("fetch_failed"):
            result["summary"]["fetch_failed_count"] += 1
        if discussion_state.get("fetch_failed"):
            result["summary"]["fetch_failed_count"] += 1

        result["mrs"].append(
            {
                "iid": iid,
                "title": mr.get("title"),
                "web_url": mr.get("web_url"),
                "author": (mr.get("author") or {}).get("name"),
                "source_branch": mr.get("source_branch"),
                "target_branch": mr.get("target_branch"),
                "draft": is_draft,
                "head_sha": head_sha,
                "base_sha": base_sha,
                "start_sha": start_sha,
                "review_identity": review_identity,
                "review_identity_complete": identity_complete,
                "review_version_key": review_key,
                "updated_at": mr.get("updated_at"),
                "reviewers": [
                    {"id": rv.get("id"), "name": rv.get("name"), "username": rv.get("username")} for rv in reviewers
                ],
                "matched_reviewers": matched,
                "approval": approval_state,
                "reviewed_head_sha": reviewed_head_sha,
                "head_review_status": head_review_status,
                "stale_approval": stale_approval,
                "discussion_state": discussion_state,
                "auto_review_comment_count": auto_review_comment_count,
                "resolved_auto_review_comment_count": int(
                    discussion_state.get("resolved_auto_review_comment_count", 0)
                ),
                "already_commented_same_head_sha": already_commented_same_head_sha,
                "already_reviewed_same_head_sha": already_reviewed,
                "followup_after_comments_resolved": followup_needed,
                "author_reply_followup": author_reply_followup,
                "auto_approve_ready": auto_approve_ready,
                "changes_count": mr.get("changes_count"),
                "human_disposition": human_disposition,
                "incomplete_review_recovery": incomplete_review_recovery,
            "coverage_resume": coverage_resume,
            "reviewed_unit_ids": reviewed_unit_ids,
            "remaining_unit_ids": remaining_unit_ids,
            "findings_delivered": findings_delivered,
                "resolved_comment_fingerprint": discussion_state.get("resolved_comment_fingerprint"),
                "discussion_activity_fingerprint": discussion_state.get("discussion_activity_fingerprint"),
                "recheck_after_discussions_resolved": recheck_after_discussions_resolved,
                "recheck_reason": recheck_reason,
                "retry_backoff": backed_off,
                "retry_attempt": attempt or None,
                "candidate": candidate,
                "reject_reasons": reason,
            }
        )

    # 候选按短作业优先排序：作者回复复核/评论已解决复查优先，其次按改动文件数由小到大，避免大 MR 卡死小 MR。
    candidate_items = [m for m in result["mrs"] if m["candidate"]]
    candidate_items.sort(
        key=lambda m: (
            0 if (m.get("author_reply_followup") or m.get("followup_after_comments_resolved")) else 1,
            _parse_changes_count_sort_key(m.get("changes_count")),
            -int(m.get("iid") or 0),
        )
    )
    candidate_iids = [m["iid"] for m in candidate_items]
    auto_approve_ready_iids = [m["iid"] for m in result["mrs"] if m.get("auto_approve_ready")]
    non_candidate_iids = [m["iid"] for m in result["mrs"] if not m["candidate"]]
    result["generated_at"] = iso_local()
    result["summary"]["non_candidate_count"] = len(non_candidate_iids)
    result["summary"]["candidate_iids"] = candidate_iids
    result["summary"]["auto_approve_ready_iids"] = auto_approve_ready_iids
    result["summary"]["non_candidate_iids"] = non_candidate_iids
    return result


def write_review_state_snapshot(result: dict) -> None:
    """把本轮筛选摘要写入审核状态，同时保留按 MR head 记录的历史审核结果。

    ``records`` 继续只承担 ``project + iid + head_sha`` 去重，避免无候选巡检被误认为
    已审核某个 MR；``last_run`` 单独记录每轮 heartbeat，供自动化恢复和人工核验。

    :param result: 本轮 opened MR 筛选结果。
    """
    state = {"records": []}
    if STATE_PATH.exists():
        loaded = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict) or not isinstance(loaded.get("records", []), list):
            raise ValueError(f"审核状态文件结构无效：{STATE_PATH}")
        state = loaded
    # attempts 由 runner 在审查失败时写入，这里必须原样保留，否则退避依据会被每轮预筛清空。
    if not isinstance(state.get("attempts"), list):
        state["attempts"] = []

    # 每轮写入前先按保留窗口裁剪：报告目录有 30 天清理，records/attempts 原先没有，
    # 导致状态文件只增不减（实测已到 125 条 / 162KB，仅 23 条在窗口内）。
    prune_stats = prune_review_state(state)
    result["prune_stats"] = prune_stats

    summary = result["summary"]
    candidate_iids = summary["candidate_iids"]
    if candidate_iids:
        run_note = f"本轮已触发，存在候选 MR：{candidate_iids}。"
    else:
        run_note = (
            "本轮已触发、无候选 MR；"
            f"主要过滤原因：draft/wip={summary['draft_or_wip_count']}，"
            f"reviewer_not_match={summary['reviewer_not_match_count']}，"
            f"already_approved={summary['already_approved_count']}，"
            f"unresolved_discussion_mr={summary['unresolved_discussion_mr_count']}，"
            f"already_commented_same_head_sha={summary['already_commented_same_head_sha_count']}，"
            f"already_reviewed_same_head_sha={summary['already_reviewed_same_head_sha_count']}，"
            f"incomplete_review_recovery={summary['incomplete_review_recovery_count']}。"
        )
    state["last_run"] = {
        "generated_at": result["generated_at"],
        "opened_count": result["opened_count"],
        "candidate_iids": candidate_iids,
        "note": run_note,
        "summary": {
            "candidate_count": summary["candidate_count"],
            "draft_or_wip_count": summary["draft_or_wip_count"],
            "reviewer_not_match_count": summary["reviewer_not_match_count"],
            "already_approved_count": summary["already_approved_count"],
            "stale_approval_count": summary["stale_approval_count"],
            "already_reviewed_same_head_sha_count": summary["already_reviewed_same_head_sha_count"],
            "already_commented_same_head_sha_count": summary["already_commented_same_head_sha_count"],
            "reviewer_match_recheck_after_discussions_resolved_count": summary["reviewer_match_recheck_after_discussions_resolved_count"],
            "incomplete_review_recovery_count": summary["incomplete_review_recovery_count"],
            "incomplete_review_recovery_with_unresolved_count": summary["incomplete_review_recovery_with_unresolved_count"],
            "reviewer_match_waiting_review_count": summary["reviewer_match_waiting_review_count"],
            "retry_backoff_count": summary["retry_backoff_count"],
            "fetch_failed_count": summary["fetch_failed_count"],
        },
    }
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def build_task_state(result: dict, cleanup_summary: dict) -> str:
    summary = result["summary"]
    candidate_iids = summary["candidate_iids"]
    if candidate_iids:
        key_conclusion = f"`candidate_iids={candidate_iids}`，本轮已触发且存在候选 MR，需要进入后续审查闭环。"
        next_step = f"继续处理候选 MR：{candidate_iids}。"
    else:
        key_conclusion = (
            "`candidate_iids=[]`，本轮已触发、无候选 MR；"
            f"主要过滤原因：draft/wip={summary['draft_or_wip_count']}，"
            f"reviewer_not_match={summary['reviewer_not_match_count']}，"
            f"already_approved={summary['already_approved_count']}，"
            f"unresolved_discussion_mr={summary['unresolved_discussion_mr_count']}，"
            f"already_commented_same_head_sha={summary['already_commented_same_head_sha_count']}，"
            f"already_reviewed_same_head_sha={summary['already_reviewed_same_head_sha_count']}，"
            f"incomplete_review_recovery={summary['incomplete_review_recovery_count']}，"
            f"retry_backoff={summary['retry_backoff_count']}。"
        )
        next_step = "等待下次 heartbeat；如未解决主题全部解决、或出现新的 MR/head_sha 候选，再进入完整审查闭环。"

    cleanup_lines = []
    if cleanup_summary["deleted_old_mr_dirs"]:
        cleanup_lines.append(f"  - 删除过期 mr-* 目录：{len(cleanup_summary['deleted_old_mr_dirs'])} 个。")
    if cleanup_summary["skipped_invalid_worktrees"]:
        # 目录本身已按 30 天策略删除，仅其中的 worktree 因 Git 注册信息丢失无需移除。
        cleanup_lines.append(
            f"  - 过期目录内已失效的 worktree：{len(cleanup_summary['skipped_invalid_worktrees'])} 个（Git 注册信息已不存在，无需移除）。"
        )
    if cleanup_summary.get("reclaimed_heavy_dirs"):
        cleanup_lines.append(
            f"  - 回收审查检出目录（worktree/source）：{len(cleanup_summary['reclaimed_heavy_dirs'])} 个，仅保留报告与 JSON 产物。"
        )
    if cleanup_summary.get("failed_reclaimed_dirs"):
        first_reclaim_error = str(cleanup_summary["failed_reclaimed_dirs"][0].get("error", ""))[:160]
        cleanup_lines.append(
            f"  - 审查检出目录回收失败：{len(cleanup_summary['failed_reclaimed_dirs'])} 个（首个原因：{first_reclaim_error}）。"
        )
    if cleanup_summary["deleted_temp_files"]:
        cleanup_lines.append(f"  - 删除临时文件：{', '.join(Path(p).name for p in cleanup_summary['deleted_temp_files'])}。")
    if cleanup_summary["deleted_expired_memory"]:
        cleanup_lines.append("  - 删除过期 automation memory.md，已按本轮重建。")
    if cleanup_summary["failed_old_mr_dirs"]:
        # 只展示首个失败原因，便于定位是路径过长、文件占用还是 Git 注册异常。
        first_error = str(cleanup_summary["failed_old_mr_dirs"][0].get("error", ""))[:160]
        cleanup_lines.append(
            f"  - 过期目录清理失败：{len(cleanup_summary['failed_old_mr_dirs'])} 个；已保留目录并记录原因（首个原因：{first_error}）。"
        )
    if not cleanup_lines:
        cleanup_lines.append("  - 本轮无过期目录/文件需要删除。")

    return "\n".join(
        [
            "# TASK_STATE_gitlab_mr_auto_review",
            "",
            "- 当前目标：执行本轮 GitLab MR 自动代码审核巡检，仅处理 reviewer 命中“ReviewerA”、未处于审核通过状态的 opened MR；未完成审查的 head 允许在新增评论后恢复审查。",
            "- 成功标准：完成产物清理与 opened MR 复核筛选；正常已审版本且有自动评论时跳过；仅 runner 兜底/未完成的记录不算已审；恢复审查时必须复用已有评论去重，避免重复发同题评论。",
            "- 工作目录：`C:/workspace/your-repo`",
            "- 产物目录：`C:/ai_work/your-repo/mr-auto-review`",
            "- Git 状态：未修改业务代码；未执行 approve / merge / push。",
            "- 已完成：",
            *cleanup_lines,
            "  - 运行 `_filter_opened_mrs.py` 复核 opened MR，并刷新 `opened_mr_filter_result.json` / 本状态文件 / automation memory。",
            "- 正在做：根据 `candidate_iids` 决定是否进入 MR 审查。",
            "- 阻塞点：无。",
            "- 关键结论：",
            f"  - `generated_at={result['generated_at']}`",
            f"  - `opened_count={result['opened_count']}`",
            f"  - `candidate_count={summary['candidate_count']}`",
            f"  - `draft_or_wip_count={summary['draft_or_wip_count']}`",
            f"  - `reviewer_not_match_count={summary['reviewer_not_match_count']}`",
            f"  - `already_approved_count={summary['already_approved_count']}`",
            f"  - `already_reviewed_same_head_sha_count={summary['already_reviewed_same_head_sha_count']}`",
            f"  - `already_commented_same_head_sha_count={summary['already_commented_same_head_sha_count']}`",
            f"  - `reviewer_match_recheck_after_discussions_resolved_count={summary['reviewer_match_recheck_after_discussions_resolved_count']}`",
            f"  - `incomplete_review_recovery_count={summary['incomplete_review_recovery_count']}`",
            f"  - `incomplete_review_recovery_with_unresolved_count={summary['incomplete_review_recovery_with_unresolved_count']}`",
            f"  - `unresolved_discussion_mr_count={summary['unresolved_discussion_mr_count']}`",
            f"  - `unresolved_discussion_count={summary['unresolved_discussion_count']}`",
            f"  - `reviewer_match_waiting_review_count={summary['reviewer_match_waiting_review_count']}`",
            f"  - `retry_backoff_count={summary['retry_backoff_count']}`",
            f"  - `fetch_failed_count={summary['fetch_failed_count']}`",
            f"  - {key_conclusion}",
            f"- 下一步：{next_step}",
            "- 关键文件/命令：",
            "  - `C:/ai_work/your-repo/mr-auto-review/_filter_opened_mrs.py`",
            "  - `python -X utf8 C:/ai_work/your-repo/mr-auto-review/_filter_opened_mrs.py`",
            "  - `C:/ai_work/your-repo/mr-auto-review/opened_mr_filter_result.json`",
            "  - `C:/ai_work/your-repo/mr-auto-review/reviewed_state.json`",
            "  - `C:/Users/your-user/.codex/automations/gitlab-mr/memory.md`",
            f"- 最后更新时间：{fmt_local()}",
            "",
        ]
    )


def build_automation_memory(result: dict, cleanup_summary: dict) -> str:
    summary = result["summary"]
    candidate_iids = summary["candidate_iids"]
    if candidate_iids:
        note = (
            f"本轮 heartbeat 已触发，存在候选 MR {candidate_iids}；"
            "如果后续未进入审查闭环，应优先检查本线程是否继续产生活动 turn。"
        )
    else:
        note = (
            "本轮已触发、无候选 MR；"
            f"过滤摘要：draft/wip={summary['draft_or_wip_count']}，"
            f"reviewer_not_match={summary['reviewer_not_match_count']}，"
            f"already_approved={summary['already_approved_count']}，"
            f"unresolved_discussion_mr={summary['unresolved_discussion_mr_count']}，"
            f"already_commented_same_head_sha={summary['already_commented_same_head_sha_count']}，"
            f"already_reviewed_same_head_sha={summary['already_reviewed_same_head_sha_count']}，"
            f"retry_backoff={summary['retry_backoff_count']}。"
        )
    cleanup_note = []
    if cleanup_summary["deleted_old_mr_dirs"]:
        cleanup_note.append(f"deleted_old_mr_dirs={len(cleanup_summary['deleted_old_mr_dirs'])}")
    if cleanup_summary.get("reclaimed_heavy_dirs"):
        cleanup_note.append(f"reclaimed_heavy_dirs={len(cleanup_summary['reclaimed_heavy_dirs'])}")
    if cleanup_summary.get("failed_reclaimed_dirs"):
        cleanup_note.append(f"failed_reclaimed_dirs={len(cleanup_summary['failed_reclaimed_dirs'])}")
    if cleanup_summary["deleted_temp_files"]:
        cleanup_note.append(
            f"deleted_temp_files={','.join(Path(p).name for p in cleanup_summary['deleted_temp_files'])}"
        )
    if cleanup_summary["deleted_expired_memory"]:
        cleanup_note.append("deleted_expired_memory=true")
    if cleanup_summary["failed_old_mr_dirs"]:
        cleanup_note.append(f"failed_old_mr_dirs={len(cleanup_summary['failed_old_mr_dirs'])}")

    lines = [
        "# gitlab-mr automation memory",
        "",
        f"- last_run_started_at: {fmt_local()}",
        f"- last_run_result: generated_at={result['generated_at']}; opened_count={result['opened_count']}; candidate_iids={candidate_iids}; candidate_count={summary['candidate_count']}; draft_or_wip_count={summary['draft_or_wip_count']}; reviewer_not_match_count={summary['reviewer_not_match_count']}; already_approved_count={summary['already_approved_count']}; unresolved_discussion_mr_count={summary['unresolved_discussion_mr_count']}; unresolved_discussion_count={summary['unresolved_discussion_count']}; already_reviewed_same_head_sha_count={summary['already_reviewed_same_head_sha_count']}; already_commented_same_head_sha_count={summary['already_commented_same_head_sha_count']}; incomplete_review_recovery_count={summary['incomplete_review_recovery_count']}; incomplete_review_recovery_with_unresolved_count={summary['incomplete_review_recovery_with_unresolved_count']}; reviewer_match_recheck_after_discussions_resolved_count={summary['reviewer_match_recheck_after_discussions_resolved_count']}; reviewer_match_waiting_review_count={summary['reviewer_match_waiting_review_count']}; retry_backoff_count={summary['retry_backoff_count']}; fetch_failed_count={summary['fetch_failed_count']}.",
        f"- note: {note}",
    ]
    if cleanup_note:
        lines.append(f"- cleanup: {'; '.join(cleanup_note)}.")
    lines.append("")
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    """解析命令行参数。

    默认（无参数）行为保持不变：巡检 opened MR、写共享快照与审核状态，
    供 runner 与计划任务使用。

    ``--snapshot-only`` 是监控面板手动「刷新」专用模式：只读 GitLab 生成一份
    独立快照文件，不写 reviewed_state.json / TASK_STATE / automation memory，
    也不做 30 天清理。面板刷新可能在 runner 运行期间发生，若两边都写同一批
    共享文件会互相覆盖，因此这里强制隔离。
    """
    parser = argparse.ArgumentParser(
        description="执行 opened MR 预筛，生成审查候选快照。"
    )
    parser.add_argument(
        "--output",
        default="",
        help=f"快照输出路径；不传时写入默认快照 {OUT_PATH}。",
    )
    parser.add_argument(
        "--snapshot-only",
        action="store_true",
        help="只生成快照文件，不写共享状态与任务文件，也不执行过期清理。",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    output_path = Path(args.output) if args.output else OUT_PATH
    if args.snapshot_only:
        # 面板手动刷新：独立快照 + 零共享写入，避免与正在运行的 runner 争抢文件。
        cleanup_summary: dict = {}
        result = build_result()
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        cleanup_summary = cleanup_artifacts()
        result = build_result()
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        write_review_state_snapshot(result)
        TASK_STATE_PATH.write_text(build_task_state(result, cleanup_summary), encoding="utf-8")
        AUTOMATION_MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        AUTOMATION_MEMORY_PATH.write_text(build_automation_memory(result, cleanup_summary), encoding="utf-8")
    print(
        json.dumps(
            {
                "opened_count": result["opened_count"],
                "candidate_iids": result["summary"]["candidate_iids"],
                "auto_approve_ready_iids": result["summary"].get("auto_approve_ready_iids", []),
                "non_candidate_iids": result["summary"]["non_candidate_iids"],
                "summary": result["summary"],
                "generated_at": result["generated_at"],
                "cleanup": cleanup_summary,
                "prune_stats": result.get("prune_stats", {}),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
