#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitLab MR 代码行评论脚本

在 MR 的指定代码行上添加评论（讨论），不提交正式评审。
用户可以打开 MR 链接查看评论并决定是否需要修复。

使用方式:
    # 使用配置文件
    python gitlab_comment.py --mr-url "https://gitlab.xxx.com/group/project/-/merge_requests/123" \
        --file "path/to/file.java" --line 100 --comment "问题描述"

    # 指定 token
    python gitlab_comment.py --gitlab-url "https://gitlab.xxx.com" --token "xxx" \
        --project "group/project" --mr-id 123 \
        --file "path/to/file.java" --line 100 --comment "问题描述"

    # 从 JSON 文件批量添加评论
    python gitlab_comment.py --mr-url "https://gitlab.xxx.com/group/project/-/merge_requests/123" \
        --comments-file "comments.json"
"""

import argparse
import configparser
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from typing import Optional, List, Dict

from pathlib import Path

import review_suppression
from review_output_store import (
    DEFAULT_OUTPUT_ROOT,
    default_comments_path,
    prune_old_review_outputs,
)


def configure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


configure_stdio()

# 默认配置文件路径
DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config.ini"
)

# 评论署名中的审查模型来源（按优先级从高到低）：
#   1. --review-model 命令行参数
#   2. 环境变量 MR_REVIEW_MODEL / PI_MODEL（自动审核 runner 会注入本轮真实模型）
#   3. 自动审核配置 review-settings.json；其中 follow_codex_config=true 时
#      模型由 config.toml 决定，需继续读取 Codex 配置，否则署名会用到过期快照
#   4. 兜底文案 "自动审查模型"
# 历史上这里写死过 "GPT-5.6 Sol"，与自动审核实际使用的 deepseek-v4.1-flash 不符，
# 导致评论署名与实际审查模型不一致，因此改为运行时动态解析。
AUTOMATED_REVIEW_SETTINGS_PATH = os.path.join(
    os.path.expanduser("~"), ".codex", "automations", "gitlab-mr", "review-settings.json"
)
# 跟随 Codex 配置模式下的模型来源，与 runner 的 Get-CodexRuntimeInfo 保持一致。
CODEX_CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".codex", "config.toml")
AUTOMATED_REVIEW_MODEL_FALLBACK = "自动审查模型"

# 忽略台账：面板「评论管理」删除评论后写入，自动审查发送前据此跳过同一问题，
# 避免人工判定「不需要」的评论在下一轮又贴回来。路径与 mr_comment_admin.py 保持一致。
SUPPRESS_LEDGER_PATH = r"C:/ai_work/your-repo/mr-auto-review/suppressed_comments.json"


def _normalize_fingerprint_title(title: str) -> str:
    """归一化标题：去掉空白与常见标点，与 mr_comment_admin.py 完全一致。"""
    return re.sub(r"[\s`*_\-\u2014:\uff1a,\uff0c\u3002.\u3001()\uff08\uff09\[\]\u3010\u3011/\\|]+", "", title or "")


def comment_fingerprint(project: str, mr_id: int, file_path: str, title: str) -> str:
    """计算与行号无关的稳定指纹，必须与 mr_comment_admin.py 使用同一算法。"""
    import hashlib

    raw = project + "|" + str(mr_id) + "|" + (file_path or "") + "|" + _normalize_fingerprint_title(title)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def load_suppressed_fingerprints(project: str, mr_id: int) -> set:
    """读取该 MR 已被人工忽略的评论指纹；台账缺失/损坏时返回空集合。"""
    if not os.path.exists(SUPPRESS_LEDGER_PATH):
        return set()
    try:
        with open(SUPPRESS_LEDGER_PATH, "r", encoding="utf-8") as ledger_file:
            ledger = json.load(ledger_file)
    except (OSError, ValueError):
        return set()
    if not isinstance(ledger, dict):
        return set()
    result = set()
    for record in ledger.get("records", []) or []:
        if str(record.get("project")) != project:
            continue
        try:
            if int(record.get("iid", -1)) != int(mr_id):
                continue
        except (TypeError, ValueError):
            continue
        fingerprint = record.get("fingerprint")
        if fingerprint:
            result.add(str(fingerprint))
    return result


def resolve_codex_config_model() -> str:
    """
    读取当前 Codex 配置中生效的模型名。

    仅取 config.toml 行首的顶层 model 键，避免误命中 model_provider /
    model_reasoning_effort 等键；配置缺失或解析失败时返回空串。

    Returns:
        config.toml 中生效的模型名，读取失败时为空串
    """
    try:
        with open(CODEX_CONFIG_PATH, "r", encoding="utf-8") as config_file:
            config_text = config_file.read()
    except OSError:
        return ""
    match = re.search(r'(?m)^\s*model\s*=\s*"([^"]+)"', config_text)
    if not match:
        return ""
    return match.group(1).strip()

# 评论署名中的执行入口名称，可通过 --review-client 覆盖。
AUTOMATED_REVIEW_CLIENT = "Pi"

# 禁止在评论署名中使用的笼统模型泛称（必须带具体代际/版本/规格）。
GENERIC_MODEL_NAMES = {
    "",
    "gemini",
    "gpt",
    "chatgpt",
    "claude",
    "deepseek",
    "qwen",
    "grok",
    "auto",
    "inherit",
    "default",
    AUTOMATED_REVIEW_MODEL_FALLBACK.lower(),
}


def is_generic_model_name(model_name: str) -> bool:
    """判断模型署名是否为空或省略了具体型号代号的泛称。"""
    normalized = re.sub(r"\s*\((?:low|medium|high|xhigh)\)\s*$", "", (model_name or "").strip(), flags=re.IGNORECASE).lower()
    if normalized in GENERIC_MODEL_NAMES:
        return True
    # 拦截只写大版本号未写具体子型号的写法，如 "gemini 4" / "gpt 4" / "claude 4"
    if re.fullmatch(r"(?:gemini|gpt|claude)\s*\d+(?:\.\d+)?", normalized):
        return True
    return False


def resolve_review_client(cli_client: str = "") -> str:
    """
    解析评论署名要使用的执行入口名称（Antigravity / Pi / Codex）。

    优先级：命令行参数 > 环境变量识别 > 默认值。
    按宿主环境变量区分，避免在 Antigravity 会话中把署名误写成 Pi / Codex。

    Args:
        cli_client: 命令行显式传入的入口名，可为空

    Returns:
        用于评论署名的执行入口名称
    """
    if isinstance(cli_client, str) and cli_client.strip():
        return cli_client.strip()
    explicit_client = os.environ.get("MR_REVIEW_CLIENT", "")
    if explicit_client.strip():
        return explicit_client.strip()
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "Antigravity"
    # Codex CLI 运行时存在 CODEX_* 环境变量；Pi 运行时存在 PI_CODING_AGENT。
    if os.environ.get("PI_CODING_AGENT") or os.environ.get("PI_MODEL"):
        return "Pi"
    if any(key.startswith("CODEX_") for key in os.environ):
        return "Codex"
    return AUTOMATED_REVIEW_CLIENT


def resolve_review_model(cli_model: str = "", cli_client: str = "") -> str:
    """
    解析评论署名要使用的审查模型名称。

    优先级：命令行参数 > 环境变量 > 同宿主自动审核配置 > 兜底文案。
    Antigravity 宿主下不跨宿主读取 .codex 配置，避免把 Gemini/Claude 会话误标成 Codex 模型。

    Args:
        cli_model: 命令行显式传入的模型名，可为空
        cli_client: 命令行显式传入的客户端名，可为空

    Returns:
        用于评论署名的模型名称
    """
    candidates = [
        cli_model,
        os.environ.get("MR_REVIEW_MODEL", ""),
        os.environ.get("ANTIGRAVITY_MODEL", ""),
        os.environ.get("PI_MODEL", ""),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()

    effective_client = resolve_review_client(cli_client)
    if effective_client == "Antigravity":
        return AUTOMATED_REVIEW_MODEL_FALLBACK

    try:
        with open(AUTOMATED_REVIEW_SETTINGS_PATH, "r", encoding="utf-8") as settings_file:
            settings = json.load(settings_file)
        # 跟随 Codex 配置时，review-settings.json 里的 model 只是展示快照，
        # 真实模型以 config.toml 为准，避免署名与实际审查模型不一致。
        if settings.get("follow_codex_config", True):
            codex_model = resolve_codex_config_model()
            if codex_model:
                return codex_model
        configured_model = settings.get("model")
        if isinstance(configured_model, str) and configured_model.strip():
            return configured_model.strip()
    except (OSError, ValueError):
        # 配置缺失或损坏时不应阻断评论流程，直接走兜底文案。
        pass

    return AUTOMATED_REVIEW_MODEL_FALLBACK

# 自动审核必须完整描述这四项，避免发出作者无法判断具体故障的抽象评论。
REQUIRED_DETAIL_FIELDS = (
    "current_logic",
    "trigger_condition",
    "incorrect_result",
    "suggestion",
)


def get_missing_detail_fields(comment: Dict) -> List[str]:
    """返回评论中未提供或仅包含空白字符的结构化说明字段。"""
    return [
        field for field in REQUIRED_DETAIL_FIELDS
        if not isinstance(comment.get(field), str) or not comment[field].strip()
    ]


def load_config(config_path: str) -> dict:
    """从配置文件加载 GitLab 配置"""
    config = configparser.ConfigParser()
    config.read(config_path, encoding="utf-8")

    result = {
        "gitlab_url": None,
        "token": None,
        "enabled": True,
    }

    if "gitlab" in config:
        result["gitlab_url"] = config.get("gitlab", "url", fallback=None)
        result["token"] = config.get("gitlab", "token", fallback=None)
        enabled_str = config.get("gitlab", "enabled", fallback="true")
        result["enabled"] = enabled_str.lower() in ("true", "1", "yes")

    return result


def parse_mr_url(mr_url: str) -> dict:
    """
    解析 MR URL，提取 GitLab 地址、项目路径和 MR ID

    示例: https://gitlab.example.com/group/your-repo/-/merge_requests/31862
    返回: {gitlab_url: "https://gitlab.example.com", project: "group/your-repo", mr_id: 31862}
    """
    pattern = r"(https?://[^/]+)/(.+)/-/merge_requests/(\d+)"
    match = re.match(pattern, mr_url)
    if not match:
        raise ValueError(f"无效的 MR URL: {mr_url}")

    return {
        "gitlab_url": match.group(1),
        "project": match.group(2),
        "mr_id": int(match.group(3))
    }


def print_cleanup_result() -> None:
    cleanup = prune_old_review_outputs(DEFAULT_OUTPUT_ROOT)
    if cleanup["removed_count"]:
        print(f"[CLEANUP] 已删除 {cleanup['removed_count']} 个超过 {cleanup['retention_days']} 天的 MR 审查产物: {cleanup['root']}")
    if cleanup["failed_paths"]:
        print(f"[CLEANUP_WARN] 以下旧产物删除失败，请手工检查: {', '.join(cleanup['failed_paths'][:10])}")


def _urlopen_no_proxy(req: urllib.request.Request, timeout: int = 30):
    """使用无代理 opener 访问内网 GitLab，避免本机代理波动影响请求。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout)


def get_mr_info(gitlab_url: str, token: str, project: str, mr_id: int) -> dict:
    """获取 MR 信息，包括 diff_refs"""
    encoded_project = urllib.parse.quote(project, safe="")
    url = f"{gitlab_url}/api/v4/projects/{encoded_project}/merge_requests/{mr_id}"

    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})

    try:
        with _urlopen_no_proxy(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else ""
        raise Exception(f"获取 MR 信息失败: {e.code} - {error_body}")


def get_mr_diffs(gitlab_url: str, token: str, project: str, mr_id: int) -> List[dict]:
    """获取 MR 的 diff 信息"""
    encoded_project = urllib.parse.quote(project, safe="")
    url = f"{gitlab_url}/api/v4/projects/{encoded_project}/merge_requests/{mr_id}/diffs"

    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})

    try:
        with _urlopen_no_proxy(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else ""
        raise Exception(f"获取 MR diffs 失败: {e.code} - {error_body}")


def get_mr_discussions(gitlab_url: str, token: str, project: str, mr_id: int) -> List[dict]:
    """
    分页获取 MR 的全部讨论（评论），避免 GitLab 默认 per_page=20 截断导致去重失明。

    Returns:
        讨论列表，每个讨论包含 notes 数组
    """
    encoded_project = urllib.parse.quote(project, safe="")
    per_page = 100
    page = 1
    discussions: List[dict] = []

    while True:
        url = (
            f"{gitlab_url}/api/v4/projects/{encoded_project}/merge_requests/{mr_id}"
            f"/discussions?per_page={per_page}&page={page}"
        )
        req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
        try:
            with _urlopen_no_proxy(req, timeout=30) as response:
                chunk = json.loads(response.read().decode("utf-8"))
                headers = getattr(response, "headers", None)
                next_page = headers.get("X-Next-Page", "").strip() if headers is not None else ""
        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8") if e.fp else ""
            raise Exception(f"获取 MR 讨论失败: {e.code} - {error_body}")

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


def _extract_note_title_fingerprint(body: str) -> str:
    """从评论首行剥离级别徽章后提取归一化标题，用于跨行号同题匹配。"""
    first_line = str(body or "").splitlines()[0] if body else ""
    cleaned = re.sub(r"^\s*#{1,6}\s*(?:[\U0001F300-\U0001FAFF]+\s*)?", "", first_line)
    cleaned = re.sub(r"^\[[^\]]+\]\s*", "", cleaned).strip()
    return _normalize_fingerprint_title(cleaned or first_line)


def find_existing_duplicate_comment(
    discussions: List[dict],
    file_path: str,
    line: int,
    title: str = "",
    review_identity: Optional[dict] = None,
    issue_key: str = "",
    line_range: int = 5,
    allow_repost_resolved: bool = False,
) -> Optional[str]:
    """多维检查当前讨论列表里是否已存在同类评论，返回跳过原因；未命中返回 None。"""
    if check_existing_comment(discussions, file_path, line, line_range):
        return "existing comment nearby"

    target_title_fp = _normalize_fingerprint_title(title)
    target_version_hash = review_suppression.version_hash(review_identity) if review_identity else ""
    target_issue_key = str(issue_key or "").strip()

    for discussion in discussions:
        for note in discussion.get("notes", []) or []:
            if note.get("system"):
                continue
            position = note.get("position") or {}
            note_file = position.get("new_path") or position.get("old_path")
            body = str(note.get("body") or "")
            is_resolved = bool(note.get("resolved"))

            marker_match = review_suppression.COMMENT_MARKER.search(body)
            note_version_hash = marker_match.group(1) if marker_match else ""
            note_issue_key = marker_match.group(2) if marker_match else ""

            # 同快照版本 + 同 issue_key 的自动评论：普通补审/兜底流程中无论是否被误点 resolved 都不再重复贴；
            # 仅显式开启 allow_repost_resolved 时允许在全解决复查后重提未修复项。
            if (
                target_version_hash
                and note_version_hash == target_version_hash
                and target_issue_key
                and note_issue_key == target_issue_key
            ):
                if (not is_resolved) or (not allow_repost_resolved):
                    return "existing comment with same version issue_key"

            if note_file != file_path:
                continue

            note_title_fp = _extract_note_title_fingerprint(body)
            same_title = bool(
                target_title_fp
                and note_title_fp
                and (target_title_fp == note_title_fp or target_title_fp in note_title_fp or note_title_fp in target_title_fp)
            )
            if not same_title:
                continue

            if not is_resolved:
                return "existing unresolved comment with same title"
            if (
                not allow_repost_resolved
                and target_version_hash
                and note_version_hash == target_version_hash
            ):
                return "existing resolved comment in same version"

    return None


def check_existing_comment(
    discussions: List[dict],
    file_path: str,
    line: int,
    line_range: int = 5
) -> bool:
    """
    检查指定文件和行号附近是否已有评论

    Args:
        discussions: MR 讨论列表
        file_path: 文件路径
        line: 行号
        line_range: 行号范围（前后多少行内算"附近"）

    Returns:
        True 如果附近已有评论，False 否则
    """
    for discussion in discussions:
        notes = discussion.get("notes", [])
        for note in notes:
            if note.get("resolved"):
                continue
            position = note.get("position")
            if not position:
                continue

            note_file = position.get("new_path") or position.get("old_path")
            note_line = position.get("new_line") or position.get("old_line")

            if note_file == file_path and note_line:
                # 检查行号是否在范围内
                if abs(note_line - line) <= line_range:
                    return True

    return False


def find_author_replied_discussion(
    discussions: List[dict],
    file_path: str,
    line: int,
    title: str,
    line_range: int = 8,
) -> dict | None:
    """查找同一问题下已有人工回复的讨论。

    自动审查不能仅按“附近有评论”判断：作者回复后若再次按同一结论发新讨论，
    会形成重复刷屏。这里按文件 + 标题指纹匹配原始自动评论所在讨论，
    只要该讨论存在非自动审查 note（作者/人工回复），就返回该讨论供调用方跳过。
    """
    target_fingerprint = _normalize_fingerprint_title(title)
    for discussion in discussions:
        notes = discussion.get("notes") or []
        auto_notes = []
        human_notes = []
        for note in notes:
            if note.get("system"):
                continue
            position = note.get("position") or {}
            note_file = position.get("new_path") or position.get("old_path")
            note_line = position.get("new_line") or position.get("old_line")
            body = str(note.get("body") or "")
            is_auto = "代码审查自动生成" in body
            if note_file != file_path or not note_line or abs(int(note_line) - int(line)) > line_range:
                continue
            if is_auto:
                auto_notes.append(note)
            else:
                human_notes.append(note)
        if not auto_notes or not human_notes:
            continue
        # 只有作者明确拒绝/否定现有结论时才停止同题重复评论。
        # 作者说“已修复”不在这里拦截：严重/高危问题要靠复查确认修复。
        if not any(author_says_not_needed(str(note.get("body") or "")) for note in human_notes):
            continue
        for auto_note in auto_notes:
            first_line = str(auto_note.get("body") or "").splitlines()[0] if auto_note.get("body") else ""
            if target_fingerprint and target_fingerprint in _normalize_fingerprint_title(first_line):
                return discussion
    return None


def author_says_not_needed(body: str) -> bool:
    """判断作者回复是否明确拒绝/否定现有问题。"""
    normalized = (body or "").strip().lower()
    if not normalized:
        return False
    markers = (
        "不成立", "误报", "不需要", "无需", "不用", "暂不", "不处理",
        "不是问题", "没有问题", "不会发生", "到不了", "not a bug",
        "false positive", "won't fix", "wontfix", "no need",
    )
    return any(marker in normalized for marker in markers)


def _extract_similarity_tokens(text: str) -> set[str]:
    """提取标题中英文字词与中文二元组，用于跨措辞同题相似度判断。"""
    normalized = _normalize_fingerprint_title(text).lower()
    if not normalized:
        return set()
    tokens: set[str] = set()
    for word in re.findall(r"[a-z0-9_]{2,}", normalized):
        tokens.add(word)
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", normalized)
    for run in cjk_runs:
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def _title_token_similarity(title_a: str, title_b: str) -> float:
    """计算两个问题标题的词元 Dice 相似度（0.0 ~ 1.0）。"""
    tokens_a = _extract_similarity_tokens(title_a)
    tokens_b = _extract_similarity_tokens(title_b)
    if not tokens_a or not tokens_b:
        return 0.0
    overlap = len(tokens_a & tokens_b)
    return (2.0 * overlap) / (len(tokens_a) + len(tokens_b))


def load_accepted_discussions(ledger_path: str) -> List[dict]:
    """读取本 MR 已核验通过/接受的历史讨论台账，用于跨提交永久防重复新开。"""
    if not ledger_path or not os.path.exists(ledger_path):
        return []
    try:
        with open(ledger_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return []
    if isinstance(payload, dict):
        records = payload.get("records")
        return records if isinstance(records, list) else []
    return payload if isinstance(payload, list) else []


def is_accepted_in_ledger(comment: Dict, accepted_records: List[dict]) -> Optional[dict]:
    """检查待发评论是否命中已核验接受的历史讨论（支持 issue_key 与同文件标题相似度匹配）。"""
    if not accepted_records:
        return None
    file_path = str(comment.get("file") or "").replace("\\", "/").strip()
    title = str(comment.get("title") or "").strip()
    title_fp = _normalize_fingerprint_title(title)
    issue_key = str(comment.get("issue_key") or "").strip()

    for record in accepted_records:
        if not isinstance(record, dict):
            continue
        if str(record.get("verdict") or "").strip().lower() not in {"accepted", "verified_by_author_reply", "accepted_risk"}:
            continue
        rec_key = str(record.get("issue_key") or "").strip()
        if issue_key and rec_key and issue_key == rec_key:
            return record
        rec_file = str(record.get("file") or "").replace("\\", "/").strip()
        if file_path and rec_file and file_path != rec_file:
            continue
        rec_title = str(record.get("title") or "").strip()
        rec_fp = _normalize_fingerprint_title(rec_title)
        if title_fp and rec_fp and (title_fp == rec_fp or title_fp in rec_fp or rec_fp in title_fp):
            return record
        if title and rec_title and _title_token_similarity(title, rec_title) >= 0.55:
            return record
    return None


def find_replied_or_similar_discussion(
    discussions: List[dict],
    file_path: str,
    line: int,
    title: str,
    issue_key: str = "",
    line_range: int = 40,
) -> Optional[dict]:
    """跨提交、跨审查来源检测已有作者回复的同题/相似讨论，杜绝换措辞无脑新开重复评论。

    与旧 find_author_replied_discussion 的核心区别：
    - 不再限定 12 个写死否定词：只要讨论下存在任意人工/作者回复，且命中同 issue_key
      或同文件相似标题/近邻相似问题，就禁止新开重复讨论（需追问应回复到原 discussion_id）；
    - 不再受限同 head_sha 或单一署名来源（同事与其他 AI 审查已讨论并获作者解释的问题同样保护）。
    """
    norm_file = str(file_path or "").replace("\\", "/").strip()
    target_fp = _normalize_fingerprint_title(title)
    target_issue_key = str(issue_key or "").strip()

    for discussion in discussions or []:
        notes = [n for n in (discussion.get("notes") or []) if not n.get("system")]
        if len(notes) < 2:
            continue
        first_note = notes[0]
        first_body = str(first_note.get("body") or "")
        # 检查是否存在非自动审查的人工/作者回复（忽略后续自动追问 note）
        has_human_reply = any(
            ("代码审查自动生成" not in str(n.get("body") or ""))
            and (not review_suppression.COMMENT_MARKER.search(str(n.get("body") or "")))
            for n in notes[1:]
        )
        if not has_human_reply:
            continue

        marker_match = review_suppression.COMMENT_MARKER.search(first_body)
        note_issue_key = marker_match.group(2) if marker_match else ""
        if target_issue_key and note_issue_key and target_issue_key == note_issue_key:
            return discussion

        pos = next((n.get("position") for n in notes if isinstance(n.get("position"), dict) and n.get("position")), None) or {}
        note_file = str(pos.get("new_path") or pos.get("old_path") or "").replace("\\", "/").strip()
        note_line = pos.get("new_line") or pos.get("old_line")
        if norm_file and note_file and note_file != norm_file:
            continue

        first_title_raw = first_body.splitlines()[0] if first_body else ""
        note_fp = _extract_note_title_fingerprint(first_body)
        if target_fp and note_fp and (target_fp == note_fp or target_fp in note_fp or note_fp in target_fp):
            return discussion

        sim = _title_token_similarity(title, first_title_raw)
        if sim >= 0.65:
            return discussion
        if sim >= 0.45 and note_line and line and abs(int(note_line) - int(line)) <= line_range:
            return discussion

    return None


def add_mr_discussion(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int,
    file_path: str,
    new_line: int,
    comment: str,
    base_sha: str,
    head_sha: str,
    start_sha: str,
    old_line: Optional[int] = None
) -> dict:
    """
    在 MR 的指定代码行上添加讨论（评论）

    Args:
        gitlab_url: GitLab 服务器地址
        token: GitLab API Token
        project: 项目路径 (如 "group/your-repo")
        mr_id: MR ID
        file_path: 文件路径
        new_line: 新文件中的行号
        comment: 评论内容
        base_sha: 基础 commit SHA
        head_sha: 头部 commit SHA
        start_sha: 起始 commit SHA
        old_line: 旧文件中的行号（可选，用于修改的行）

    Returns:
        GitLab API 响应
    """
    encoded_project = urllib.parse.quote(project, safe="")
    url = f"{gitlab_url}/api/v4/projects/{encoded_project}/merge_requests/{mr_id}/discussions"

    # 构建 position 参数
    position = {
        "base_sha": base_sha,
        "head_sha": head_sha,
        "start_sha": start_sha,
        "position_type": "text",
        "new_path": file_path,
        "old_path": file_path,
        "new_line": new_line
    }

    if old_line:
        position["old_line"] = old_line

    data = {
        "body": comment,
        "position": position
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers={
            "PRIVATE-TOKEN": token,
            "Content-Type": "application/json"
        },
        method="POST"
    )

    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else ""
        raise Exception(f"添加评论失败: {e.code} - {error_body}")


def add_mr_note(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int,
    comment: str
) -> dict:
    """
    在 MR 上添加普通评论（非代码行评论）

    用于添加总结性评论或无法定位到具体行的评论
    """
    encoded_project = urllib.parse.quote(project, safe="")
    url = f"{gitlab_url}/api/v4/projects/{encoded_project}/merge_requests/{mr_id}/notes"

    data = {"body": comment}

    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers={
            "PRIVATE-TOKEN": token,
            "Content-Type": "application/json"
        },
        method="POST"
    )

    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else ""
        raise Exception(f"添加评论失败: {e.code} - {error_body}")


def post_discussion_note(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int,
    discussion_id: str,
    comment: str
) -> dict:
    """
    在指定 discussion 下追加一条回复（不新建讨论）

    对应 GitLab API：POST /projects/:id/merge_requests/:iid/discussions/:discussion_id/notes
    """

    encoded_project = urllib.parse.quote(project, safe="")
    encoded_discussion = urllib.parse.quote(str(discussion_id), safe="")
    url = (
        f"{gitlab_url}/api/v4/projects/{encoded_project}/merge_requests/{mr_id}"
        f"/discussions/{encoded_discussion}/notes"
    )
    data = {"body": comment}

    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers={
            "PRIVATE-TOKEN": token,
            "Content-Type": "application/json"
        },
        method="POST"
    )

    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else ""
        raise Exception(f"回复讨论失败: {e.code} - {error_body}")


def update_discussion_note(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int,
    discussion_id: str,
    note_id: int,
    comment: str,
) -> dict:
    """
    原地编辑指定 discussion 下的已有评论正文（例如修正署名或措辞，避免删重发刷屏）

    对应 GitLab API：PUT /projects/:id/merge_requests/:iid/discussions/:discussion_id/notes/:note_id
    """
    encoded_project = urllib.parse.quote(project, safe="")
    encoded_discussion = urllib.parse.quote(str(discussion_id), safe="")
    url = (
        f"{gitlab_url}/api/v4/projects/{encoded_project}/merge_requests/{mr_id}"
        f"/discussions/{encoded_discussion}/notes/{int(note_id)}"
    )
    data = {"body": comment}

    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers={
            "PRIVATE-TOKEN": token,
            "Content-Type": "application/json",
        },
        method="PUT",
    )

    try:
        with _urlopen_no_proxy(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else ""
        raise Exception(f"更新评论失败: {e.code} - {error_body}")


def resolve_discussion(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int,
    discussion_id: str,
    resolved: bool = True
) -> dict:
    """
    把指定 discussion 标记为已解决 / 未解决

    对应 GitLab API：PUT /projects/:id/merge_requests/:iid/discussions/:discussion_id?resolved=true
    """

    encoded_project = urllib.parse.quote(project, safe="")
    encoded_discussion = urllib.parse.quote(str(discussion_id), safe="")
    resolved_flag = "true" if resolved else "false"
    url = (
        f"{gitlab_url}/api/v4/projects/{encoded_project}/merge_requests/{mr_id}"
        f"/discussions/{encoded_discussion}?resolved={resolved_flag}"
    )

    req = urllib.request.Request(
        url,
        headers={"PRIVATE-TOKEN": token},
        method="PUT"
    )

    try:
        with _urlopen_no_proxy(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else ""
        raise Exception(f"解决讨论失败: {e.code} - {error_body}")


def reopen_and_reply_discussion(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int,
    discussion_id: str,
    comment: str,
    was_resolved: bool = False,
) -> dict:
    """作者声称已修复但代码仍存在漏洞时，在原讨论线程追加追问并按需重新打开（绝不新开重复讨论）。"""
    if was_resolved:
        resolve_discussion(gitlab_url, token, project, mr_id, discussion_id, resolved=False)
    note = post_discussion_note(gitlab_url, token, project, mr_id, discussion_id, comment)
    return {"discussion_id": discussion_id, "note_id": note.get("id"), "reopened": bool(was_resolved)}


def confirm_and_resolve_discussion(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int,
    discussion_id: str,
    comment: str = "",
) -> dict:
    """核对作者回复与代码事实一致后，在原讨论确认并自动关闭该讨论线程。"""
    note_id = None
    if comment.strip():
        note = post_discussion_note(gitlab_url, token, project, mr_id, discussion_id, comment.strip())
        note_id = note.get("id")
    resolve_discussion(gitlab_url, token, project, mr_id, discussion_id, resolved=True)
    return {"discussion_id": discussion_id, "note_id": note_id, "resolved": True}


def get_mr_readback(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int
) -> dict:
    """
    回读 MR 与讨论状态，用于评审闭环收尾核对

    Returns:
        blocking_discussions_resolved、has_conflicts，以及仍未解决的可解析讨论清单
    """

    mr = get_mr_info(gitlab_url, token, project, mr_id)
    discussions = get_mr_discussions(gitlab_url, token, project, mr_id)

    unresolved: List[dict] = []
    for discussion in discussions:
        notes = discussion.get("notes", []) or []
        resolvable_notes = [note for note in notes if note.get("resolvable")]
        if not resolvable_notes:
            continue
        if all(note.get("resolved") for note in resolvable_notes):
            continue
        position = next(
            (note.get("position") for note in resolvable_notes if note.get("position")),
            None
        ) or {}
        first_body = (resolvable_notes[0].get("body") or "").strip().splitlines()
        unresolved.append({
            "discussion_id": discussion.get("id"),
            "file": position.get("new_path") or position.get("old_path"),
            "line": position.get("new_line") or position.get("old_line"),
            "notes": len(notes),
            "resolved": False,
            "preview": first_body[0][:80] if first_body else ""
        })

    return {
        "mr": {
            "iid": mr.get("iid"),
            "state": mr.get("state"),
            "draft": bool(mr.get("draft") or mr.get("work_in_progress")),
            "has_conflicts": mr.get("has_conflicts"),
            "blocking_discussions_resolved": mr.get("blocking_discussions_resolved"),
            "detailed_merge_status": mr.get("detailed_merge_status"),
            "web_url": mr.get("web_url")
        },
        "unresolvedDiscussions": unresolved,
        "unresolvedCount": len(unresolved)
    }


def close_discussions(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int,
    entries: List[dict]
) -> List[dict]:
    """
    批量评审闭环：逐条回复并可选 resolve

    entries 结构：[{"discussion_id": "...", "body": "...", "resolve": true}]
    """

    results: List[dict] = []
    for entry in entries:
        discussion_id = str(entry.get("discussion_id", "")).strip()
        body = str(entry.get("body", "")).strip()
        should_resolve = bool(entry.get("resolve", True))
        if not discussion_id or not body:
            results.append({
                "discussion_id": discussion_id,
                "status": "failed",
                "reason": "discussion_id 与 body 必填"
            })
            continue
        record = {"discussion_id": discussion_id, "status": "ok", "resolved": False}
        try:
            note = post_discussion_note(gitlab_url, token, project, mr_id, discussion_id, body)
            record["note_id"] = note.get("id")
            if should_resolve:
                resolve_discussion(gitlab_url, token, project, mr_id, discussion_id, True)
                record["resolved"] = True
        except Exception as exc:  # noqa: BLE001
            record.update({"status": "failed", "reason": str(exc)[:300]})
        results.append(record)
    return results


def format_review_comment(
    level: str,
    title: str,
    problem: str,
    risk: str,
    suggestion: str,
    file_path: str = "",
    line: Optional[int] = None,
    current_logic: str = "",
    trigger_condition: str = "",
    incorrect_result: str = "",
    review_model: str = "",
    review_client: str = ""
) -> str:
    """
    格式化审查评论

    Args:
        level: 问题级别 (critical/high/medium/low)
        title: 问题标题
        problem: 旧版问题描述。未提供 current_logic 时作为当前逻辑说明的兼容兜底。
        risk: 旧版风险说明。未提供 incorrect_result 时作为错误结果的兼容兜底。
        suggestion: 可执行的修复方向
        file_path: 发生问题的 MR 文件路径
        line: 发生问题的 MR 新文件行号
        current_logic: 此行及关联分支当前会执行的行为
        trigger_condition: 能稳定触发问题的输入、数据状态或调用顺序
        incorrect_result: 触发后实际会出现的错误结果或业务影响
        review_model: 署名中展示的审查模型；为空时按环境变量/自动审核配置解析
        review_client: 署名中展示的执行入口；为空时使用默认值
        check_suppressed: 是否跳过忽略台账中的人工已忽略问题（默认启用）

    Returns:
        格式化的 Markdown 评论
    """
    level_emoji = {
        "critical": "🔴",
        "high": "🟠",
        "medium": "🟡",
        "low": "🟢"
    }

    level_text = {
        "critical": "严重",
        "high": "高",
        "medium": "中",
        "low": "低"
    }

    emoji = level_emoji.get(level, "⚪")
    text = level_text.get(level, level)

    # 兼容已有 comments JSON，同时明确提示调用方补齐无法由旧字段表达的复现信息。
    current_logic = current_logic.strip() or problem.strip() or "请说明此处代码在当前分支会执行什么逻辑。"
    trigger_condition = trigger_condition.strip() or "请补充可复现条件：具体输入、数据状态或调用顺序。"
    incorrect_result = incorrect_result.strip() or risk.strip() or "请明确该条件下会产生的实际错误结果。"
    location = f"`{file_path}:{line}`" if file_path and line else "当前 MR 代码行"
    # 署名信息未显式传入时按环境变量/同宿主配置解析，避免写死模型名或跨宿主串配置。
    review_client = review_client.strip() or resolve_review_client()
    review_model = review_model.strip() or resolve_review_model(cli_client=review_client)

    return f"""## {emoji} [{text}] {title}

**代码位置**: {location}

**当前逻辑**: {current_logic}

**触发场景**: {trigger_condition}

**错误结果**: {incorrect_result}

**修复方向**: {suggestion}

---
*此评论由 {review_client} / {review_model} 代码审查自动生成，请核对后修复或回复说明*
"""


def batch_add_comments(
    gitlab_url: str,
    token: str,
    project: str,
    mr_id: int,
    comments: List[Dict],
    skip_existing: bool = True,
    line_range: int = 5,
    require_detail: bool = False,
    review_model: str = "",
    review_client: str = "",
    check_suppressed: bool = True,
    allow_repost_resolved: bool = False,
    accepted_ledger_path: str = "",
    block_any_replied: bool = False,
) -> List[dict]:
    """
    批量添加评论

    Args:
        comments: 评论列表，每个评论包含:
            - file: 文件路径
            - line: 行号
            - level: 问题级别
            - title: 问题标题
            - current_logic: 当前代码行为（必填）
            - trigger_condition: 可复现条件（必填）
            - incorrect_result: 触发后的实际错误结果（必填）
            - suggestion: 修复方向（必填）
            - problem/risk: 旧字段兼容；分别兜底 current_logic/incorrect_result
        skip_existing: 是否跳过已有评论的位置
        line_range: 检查已有评论的行号范围
        require_detail: 要求每条评论提供完整的结构化说明；自动审核应启用
        review_model: 署名中展示的审查模型；为空时自动解析
        review_client: 署名中展示的执行入口；为空时使用默认值

    Returns:
        添加结果列表
    """
    effective_client = (review_client or "").strip() or resolve_review_client()
    effective_model = (review_model or "").strip() or resolve_review_model(cli_client=effective_client)
    if require_detail and is_generic_model_name(effective_model):
        raise ValueError(
            f"评论署名模型不能使用泛称 '{effective_model}'，请通过 --review-model 传入具体模型名（例如 'Gemini 4 (High)' / 'Claude Opus 4.6' / 'deepseek-v4.1-flash'）"
        )

    # 获取 MR 信息
    mr_info = get_mr_info(gitlab_url, token, project, mr_id)
    diff_refs = mr_info.get("diff_refs", {})

    base_sha = diff_refs.get("base_sha")
    head_sha = diff_refs.get("head_sha")
    start_sha = diff_refs.get("start_sha")

    if not all([base_sha, head_sha, start_sha]):
        raise Exception("无法获取 MR 的 diff_refs 信息")

    # 载入人工忽略台账：即使不查已有讨论也必须生效，避免删掉的评论被重新贴回。
    review_identity = review_suppression.build_review_identity(project, mr_id, diff_refs)
    suppressed_records = review_suppression.load_ledger(SUPPRESS_LEDGER_PATH)["records"] if check_suppressed else []
    accepted_records = load_accepted_discussions(accepted_ledger_path) if accepted_ledger_path else []

    # 获取已有讨论
    existing_discussions = []
    if skip_existing:
        try:
            existing_discussions = get_mr_discussions(gitlab_url, token, project, mr_id)
            print(f"[INFO] Found {len(existing_discussions)} existing discussions")
        except Exception as e:
            print(f"[WARN] Failed to get existing discussions: {e}")

    results = []

    for comment in comments:
        file_path = comment.get("file")
        line = comment.get("line")

        if require_detail:
            missing_fields = get_missing_detail_fields(comment)
            if missing_fields:
                error = f"缺少结构化说明字段: {', '.join(missing_fields)}"
                results.append({
                    "status": "failed",
                    "file": file_path,
                    "line": line,
                    "error": error,
                })
                print(f"[FAIL] Comment detail validation failed: {file_path}:{line} - {error}")
                continue

        # 人工已在面板标记「不需要」的问题：直接跳过，不再贴回同一结论。
        if check_suppressed:
            if review_suppression.is_suppressed(review_identity, comment, suppressed_records):
                results.append({
                    "status": "skipped",
                    "file": file_path,
                    "line": line,
                    "reason": "suppressed by manual review",
                })
                print(f"[SKIP] Suppressed by manual review: {file_path}:{line}")
                continue

        # 跨提交已核验接受的历史讨论台账：作者解释已结合代码核验成立，永久不再重复新开。
        if accepted_records:
            accepted_hit = is_accepted_in_ledger(comment, accepted_records)
            if accepted_hit is not None:
                results.append({
                    "status": "skipped",
                    "file": file_path,
                    "line": line,
                    "reason": "accepted by verified author reply ledger",
                    "discussion_id": accepted_hit.get("discussion_id"),
                })
                print(f"[SKIP] Accepted by verified author reply ledger: {file_path}:{line}")
                continue

        # 检查是否已有评论（包含全量讨论、同版本问题键与同批已发出记录）
        if skip_existing and existing_discussions:
            dup_reason = find_existing_duplicate_comment(
                existing_discussions,
                file_path,
                line,
                title=str(comment.get("title", "")),
                review_identity=review_identity,
                issue_key=str(comment.get("issue_key", "")),
                line_range=line_range,
                allow_repost_resolved=allow_repost_resolved,
            )
            if dup_reason:
                results.append({
                    "status": "skipped",
                    "file": file_path,
                    "line": line,
                    "reason": dup_reason
                })
                print(f"[SKIP] {dup_reason}: {file_path}:{line}")
                continue
            replied_discussion = find_author_replied_discussion(
                existing_discussions, file_path, line, str(comment.get("title", "")), line_range=max(line_range, 8)
            )
            if replied_discussion:
                results.append({
                    "status": "skipped",
                    "file": file_path,
                    "line": line,
                    "reason": "author replied on same finding",
                    "discussion_id": replied_discussion.get("id"),
                })
                print(f"[SKIP] Author replied on same finding: {file_path}:{line}")
                continue
            if block_any_replied and not allow_repost_resolved:
                similar_replied = find_replied_or_similar_discussion(
                    existing_discussions,
                    file_path,
                    line,
                    str(comment.get("title", "")),
                    issue_key=str(comment.get("issue_key", "")),
                )
                if similar_replied:
                    results.append({
                        "status": "skipped",
                        "file": file_path,
                        "line": line,
                        "reason": "existing replied discussion (use reply_to instead of duplicate thread)",
                        "discussion_id": similar_replied.get("id"),
                    })
                    print(f"[SKIP] Existing replied discussion: {file_path}:{line}")
                    continue

        try:
            formatted_comment = format_review_comment(
                level=comment.get("level", "medium"),
                title=comment.get("title", "代码问题"),
                problem=comment.get("problem", ""),
                risk=comment.get("risk", ""),
                suggestion=comment.get("suggestion", ""),
                file_path=file_path,
                line=line,
                current_logic=comment.get("current_logic", ""),
                trigger_condition=comment.get("trigger_condition", ""),
                incorrect_result=comment.get("incorrect_result", ""),
                review_model=review_model,
                review_client=review_client
            )

            formatted_comment += review_suppression.marker_for(review_identity, comment)
            result = add_mr_discussion(
                gitlab_url=gitlab_url,
                token=token,
                project=project,
                mr_id=mr_id,
                file_path=file_path,
                new_line=line,
                comment=formatted_comment,
                base_sha=base_sha,
                head_sha=head_sha,
                start_sha=start_sha
            )

            # 同步更新内存中的已存在讨论集合，阻止同一个 comments-file 内同位置/同题评论连发两次。
            result_notes = result.get("notes") if isinstance(result, dict) else None
            existing_discussions.append({
                "id": (result.get("id") if isinstance(result, dict) else None) or f"in-batch-{len(existing_discussions)}",
                "notes": (
                    result_notes
                    if isinstance(result_notes, list) and result_notes
                    else [{
                        "system": False,
                        "resolved": False,
                        "position": {"new_path": file_path, "new_line": line},
                        "body": formatted_comment,
                    }]
                ),
            })

            results.append({
                "status": "success",
                "file": file_path,
                "line": line,
                "discussion_id": result.get("id")
            })
            print(f"[OK] Added comment: {file_path}:{line}")

        except Exception as e:
            results.append({
                "status": "failed",
                "file": file_path,
                "line": line,
                "error": str(e)
            })
            print(f"[FAIL] Add comment failed: {file_path}:{line} - {e}")

    return results


def main():
    parser = argparse.ArgumentParser(description="在 GitLab MR 代码行上添加评论")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="配置文件路径")
    parser.add_argument("--mr-url", help="MR 完整 URL")
    parser.add_argument("--gitlab-url", help="GitLab 服务器地址")
    parser.add_argument("--token", help="GitLab API Token")
    parser.add_argument("--project", help="项目路径")
    parser.add_argument("--mr-id", type=int, help="MR ID")
    parser.add_argument("--file", help="文件路径")
    parser.add_argument("--line", type=int, help="行号")
    parser.add_argument("--level", default="high", help="问题级别 (critical/high/medium/low)")
    parser.add_argument("--title", help="问题标题")
    parser.add_argument("--problem", help="问题描述")
    parser.add_argument("--risk", help="风险说明")
    parser.add_argument("--suggestion", help="修复建议")
    parser.add_argument("--current-logic", help="当前代码行为；建议单条评论必填")
    parser.add_argument("--trigger-condition", help="可复现条件；建议单条评论必填")
    parser.add_argument("--incorrect-result", help="触发后的实际错误结果；建议单条评论必填")
    parser.add_argument("--comment", help="完整评论内容（覆盖格式化）")
    parser.add_argument("--comments-file", help="批量评论 JSON 文件")
    parser.add_argument("--save-comments-file", action="store_true",
                        help="批量评论时把读取到的 comments-file 复制保存到默认 mr-<iid> 产物目录")
    parser.add_argument("--require-detail", action="store_true",
                        help="要求每条评论提供完整的结构化说明（current_logic/trigger_condition/incorrect_result/suggestion）；自动审核应启用")
    parser.add_argument("--review-model", default="",
                        help="评论署名中展示的审查模型；默认按环境变量 MR_REVIEW_MODEL/PI_MODEL 或自动审核配置解析")
    parser.add_argument("--review-client", default="",
                        help="评论署名中展示的执行入口，例如 Pi、Codex；默认按环境变量自动识别")
    parser.add_argument("--summary", help="添加总结性评论（非代码行）")
    parser.add_argument("--skip-existing", action="store_true", default=True,
                        help="跳过已有评论的位置（默认启用）")
    parser.add_argument("--no-skip-existing", action="store_false", dest="skip_existing",
                        help="不跳过已有评论的位置")
    parser.add_argument("--no-check-suppressed", action="store_false", dest="check_suppressed",
                        help="不检查人工忽略台账（默认检查，命中则跳过该条评论）")
    parser.add_argument("--repost-resolved", action="store_true",
                        help="允许在同版本全解决复查后重新贴出虽曾被 resolve 但代码仍未修复的同题评论")
    parser.add_argument("--block-any-replied", action="store_true",
                        help="启用跨提交与跨来源防重：任意已有作者回复的同题/相似讨论均禁止新开重复评论")
    parser.add_argument("--accepted-ledger", default="",
                        help="已核验接受的历史讨论台账 JSON 路径（命中则跨提交跳过重复新开）")
    parser.add_argument("--line-range", type=int, default=5,
                        help="检查已有评论的行号范围（默认5行）")
    parser.add_argument("--reply-to", help="要回复的 discussion ID（配合 --comment 使用）")
    parser.add_argument("--resolve", action="store_true",
                        help="回复后把该 discussion 标记为已解决")
    parser.add_argument("--reopen", action="store_true",
                        help="配合 --reply-to 使用：先重新打开原讨论再追加回复")
    parser.add_argument("--discussions-file",
                        help="批量评审闭环 JSON：[{discussion_id, body, resolve}]")
    parser.add_argument("--readback", action="store_true",
                        help="只回读 MR 与讨论状态并输出 JSON，不发评论")
    parser.add_argument("--relabel-model", default="",
                        help="原地更新当前 MR 未解决自动评论中的模型署名（不删重发），需传具体模型名")

    args = parser.parse_args()
    print_cleanup_result()

    # 加载配置
    config = {}
    if os.path.exists(args.config):
        config = load_config(args.config)
        if not config.get("enabled", True):
            print("Info: GitLab 评论功能已禁用")
            sys.exit(0)

    # 解析 MR URL 或使用单独参数
    if args.mr_url:
        mr_info = parse_mr_url(args.mr_url)
        gitlab_url = mr_info["gitlab_url"]
        project = mr_info["project"]
        mr_id = mr_info["mr_id"]
    else:
        gitlab_url = args.gitlab_url or config.get("gitlab_url")
        project = args.project
        mr_id = args.mr_id

    token = args.token or config.get("token")

    if not all([gitlab_url, token, project, mr_id]):
        print("Error: 缺少必要参数 (gitlab_url, token, project, mr_id)", file=sys.stderr)
        sys.exit(1)

    # 只回读：评审闭环收尾核对 unresolved / blocking_discussions_resolved
    if args.readback:
        readback = get_mr_readback(gitlab_url, token, project, mr_id)
        print(json.dumps(readback, ensure_ascii=False, indent=2))
        sys.exit(0)

    # 原地修正未解决自动评论的模型署名（不新建讨论、不丢隐藏标记）
    if args.relabel_model:
        target_model = args.relabel_model.strip()
        if is_generic_model_name(target_model):
            print(f"Error: --relabel-model 不能使用泛称 '{target_model}'，请传入具体模型名", file=sys.stderr)
            sys.exit(1)
        target_client = (args.review_client or "").strip() or resolve_review_client()
        # 严格限定只修改同客户端发出的评论署名，禁止跨客户端篡改其他审查通道（如 Codex / Pi）的署名
        sig_pattern = re.compile(rf"\*此评论由 {re.escape(target_client)} / .+ 代码审查自动生成，请核对后修复或回复说明\*")
        new_sig = f"*此评论由 {target_client} / {target_model} 代码审查自动生成，请核对后修复或回复说明*"
        discussions = get_mr_discussions(gitlab_url, token, project, mr_id)
        updated = 0
        for discussion in discussions:
            disc_id = discussion.get("id")
            for note in discussion.get("notes") or []:
                if note.get("system") or note.get("resolved"):
                    continue
                body = str(note.get("body") or "")
                if "代码审查自动生成" not in body or new_sig in body:
                    continue
                new_body, count = sig_pattern.subn(new_sig, body)
                if count > 0:
                    update_discussion_note(gitlab_url, token, project, mr_id, disc_id, int(note["id"]), new_body)
                    updated += 1
                    pos = note.get("position") or {}
                    print(f"[OK] Updated signature: {pos.get('new_path')}:{pos.get('new_line')} -> {target_client} / {target_model}")
        print(f"Done: {updated} comment signatures updated")
        sys.exit(0)

    # 批量回复 + resolve：每条已修复的 discussion 都回复说明并标记解决
    if args.discussions_file:
        with open(args.discussions_file, "r", encoding="utf-8") as f:
            entries = json.load(f)
        if not isinstance(entries, list):
            print("Error: --discussions-file 必须是 JSON 数组", file=sys.stderr)
            sys.exit(1)
        results = close_discussions(gitlab_url, token, project, mr_id, entries)
        ok_count = sum(1 for item in results if item["status"] == "ok")
        print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
        print(f"Done: {ok_count} closed, {len(results) - ok_count} failed")
        sys.exit(0 if ok_count == len(results) else 1)

    # 单条回复：可选同时 resolve 或 reopen
    if args.reply_to:
        if not args.comment:
            print("Error: --reply-to 需要配合 --comment 提供回复正文", file=sys.stderr)
            sys.exit(1)
        if args.reopen:
            resolve_discussion(gitlab_url, token, project, mr_id, args.reply_to, False)
            print(f"[OK] Discussion {args.reply_to} reopened")
        note = post_discussion_note(gitlab_url, token, project, mr_id, args.reply_to, args.comment)
        print(f"[OK] Replied to discussion {args.reply_to}, note ID: {note.get('id')}")
        if args.resolve:
            resolve_discussion(gitlab_url, token, project, mr_id, args.reply_to, True)
            print(f"[OK] Discussion {args.reply_to} resolved")
        sys.exit(0)

    # 添加总结性评论
    if args.summary:
        result = add_mr_note(gitlab_url, token, project, mr_id, args.summary)
        print(f"[OK] Summary comment added, ID: {result.get('id')}")
        sys.exit(0)

    # 批量添加评论
    if args.comments_file:
        with open(args.comments_file, "r", encoding="utf-8") as f:
            comments = json.load(f)

        if args.save_comments_file:
            saved_path = default_comments_path(mr_id, output_root=DEFAULT_OUTPUT_ROOT)
            saved_path.parent.mkdir(parents=True, exist_ok=True)
            saved_path.write_text(json.dumps(comments, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[OK] 已保存评论候选副本: {saved_path}")

        results = batch_add_comments(
            gitlab_url, token, project, mr_id, comments,
            skip_existing=args.skip_existing,
            line_range=args.line_range,
            require_detail=args.require_detail,
            review_model=args.review_model or "",
            review_client=args.review_client or "",
            check_suppressed=args.check_suppressed,
            allow_repost_resolved=args.repost_resolved,
            accepted_ledger_path=args.accepted_ledger or "",
            block_any_replied=bool(args.block_any_replied),
        )

        success_count = sum(1 for r in results if r["status"] == "success")
        skipped_count = sum(1 for r in results if r["status"] == "skipped")
        print(f"\nDone: {success_count} added, {skipped_count} skipped, {len(results) - success_count - skipped_count} failed")
        sys.exit(0 if success_count + skipped_count == len(results) else 1)

    # 单条评论
    if not args.file or not args.line:
        print("Error: 单条评论需要指定 --file 和 --line", file=sys.stderr)
        sys.exit(1)

    effective_client = (args.review_client or "").strip() or resolve_review_client()
    effective_model = (args.review_model or "").strip() or resolve_review_model(cli_client=effective_client)
    if not args.comment and args.require_detail and is_generic_model_name(effective_model):
        raise ValueError(
            f"评论署名模型不能使用泛称 '{effective_model}'，请通过 --review-model 传入具体模型名（例如 'Gemini 4 (High)' / 'Claude Opus 4.6' / 'deepseek-v4.1-flash'）"
        )

    # 获取 MR 信息
    mr_info = get_mr_info(gitlab_url, token, project, mr_id)
    diff_refs = mr_info.get("diff_refs", {})

    # 格式化评论
    if args.comment:
        comment_body = args.comment
    else:
        comment_body = format_review_comment(
            level=args.level,
            title=args.title or "代码问题",
            problem=args.problem or "",
            risk=args.risk or "",
            suggestion=args.suggestion or "",
            file_path=args.file,
            line=args.line,
            current_logic=args.current_logic or "",
            trigger_condition=args.trigger_condition or "",
            incorrect_result=args.incorrect_result or "",
            review_model=args.review_model or "",
            review_client=args.review_client or ""
        )

    # 添加评论
    result = add_mr_discussion(
        gitlab_url=gitlab_url,
        token=token,
        project=project,
        mr_id=mr_id,
        file_path=args.file,
        new_line=args.line,
        comment=comment_body,
        base_sha=diff_refs.get("base_sha"),
        head_sha=diff_refs.get("head_sha"),
        start_sha=diff_refs.get("start_sha")
    )

    print(f"[OK] Comment added successfully")
    print(f"Discussion ID: {result.get('id')}")
    print(f"请打开 MR 查看: {args.mr_url or f'{gitlab_url}/{project}/-/merge_requests/{mr_id}'}")


if __name__ == "__main__":
    main()
