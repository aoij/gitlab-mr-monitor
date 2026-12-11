from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


RUNTIME_DIR = Path(r"C:/ai_work/your-repo/mr-auto-review")
FILTER_SCRIPT = RUNTIME_DIR / "_filter_opened_mrs.py"
FILTER_RESULT_PATH = RUNTIME_DIR / "opened_mr_filter_result.json"
PENDING_RESULT_PATH = RUNTIME_DIR / "pending_review_candidates.json"
ERROR_RESULT_PATH = RUNTIME_DIR / "last_candidate_script_error.txt"


def configure_utf8() -> None:
    """保证候选 JSON 和错误信息不受 Windows 默认代码页影响。"""
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="执行纯脚本 MR 预筛，并输出本次需要交给 Codex 审查的候选 IID。"
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出完整候选 JSON；不传时也保持 JSON 输出，便于脚本和 Codex 统一消费。",
    )
    return parser.parse_args()


def write_utf8(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def run_filter() -> dict[str, Any]:
    """调用现有确定性筛选器；本函数绝不启动模型或发送外部消息。"""
    if not FILTER_SCRIPT.exists():
        raise FileNotFoundError(f"缺少候选筛选脚本：{FILTER_SCRIPT}")

    completed = subprocess.run(
        [sys.executable, "-X", "utf8", str(FILTER_SCRIPT)],
        cwd=str(RUNTIME_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if completed.returncode != 0:
        error = (
            f"exit_code={completed.returncode}\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )
        write_utf8(ERROR_RESULT_PATH, error)
        raise RuntimeError(f"MR 候选筛选失败，exit_code={completed.returncode}")

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        write_utf8(ERROR_RESULT_PATH, completed.stdout)
        raise RuntimeError("MR 候选筛选输出不是合法 JSON") from exc

    ERROR_RESULT_PATH.unlink(missing_ok=True)
    return payload


def load_candidate_details(candidate_iids: list[int]) -> list[dict[str, Any]]:
    """从筛选器生成的详细结果中取候选 MR，避免 Codex 依赖旧的临时文本。"""
    if not FILTER_RESULT_PATH.exists():
        return []
    details = json.loads(FILTER_RESULT_PATH.read_text(encoding="utf-8"))
    wanted = set(candidate_iids)
    return [
        item
        for item in details.get("mrs", [])
        if int(item.get("iid", -1)) in wanted
    ]


def load_selected_iids() -> set[int]:
    """读取面板手动勾选的 MR IID。

    自动任务不设置该环境变量，因此保持原有全量候选行为；面板手动审核时
    只把勾选的候选交给 Codex，避免一次手动操作误审其他 MR。
    """
    raw_value = os.environ.get("CODEX_SELECTED_MRS", "")
    selected: set[int] = set()
    for token in raw_value.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            selected.add(int(token))
        except ValueError:
            # 面板传入的值来自 IID，单个非法值不应阻断整轮自动任务。
            continue
    return selected


def build_pending_result(filter_payload: dict[str, Any]) -> dict[str, Any]:
    candidate_iids = [int(iid) for iid in filter_payload.get("candidate_iids", [])]
    auto_approve_ready_iids = [int(iid) for iid in filter_payload.get("auto_approve_ready_iids", [])]
    selected_iids = load_selected_iids()
    original_candidate_iids = list(candidate_iids)
    if selected_iids:
        candidate_iids = [iid for iid in candidate_iids if iid in selected_iids]
        auto_approve_ready_iids = [iid for iid in auto_approve_ready_iids if iid in selected_iids]
    result = {
        "generated_at": filter_payload.get("generated_at"),
        "candidate_iids": candidate_iids,
        "auto_approve_ready_iids": auto_approve_ready_iids,
        "candidates": load_candidate_details(candidate_iids),
        "summary": filter_payload.get("summary", {}),
        # 透传状态文件裁剪统计，便于在巡检摘要里核对 records 是否按窗口收敛。
        "prune_stats": filter_payload.get("prune_stats", {}),
        "filter_result_path": str(FILTER_RESULT_PATH),
        "source": str(Path(__file__).resolve()),
    }
    if selected_iids:
        result["selected_iids"] = sorted(selected_iids)
        result["selection_skipped_iids"] = sorted(
            selected_iids.difference(original_candidate_iids)
        )
    write_utf8(PENDING_RESULT_PATH, json.dumps(result, ensure_ascii=False, indent=2))
    return result


def main() -> int:
    configure_utf8()
    parse_args()
    try:
        result = build_pending_result(run_filter())
    except Exception as exc:
        print(json.dumps({"candidate_iids": [], "error": str(exc)}, ensure_ascii=False))
        return 1

    # 无论候选是否为空都输出 JSON；空候选时 Codex 必须立即结束，不得自行全量审查。
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
