#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared output storage helpers for gitlab-mr-review artifacts."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any


DEFAULT_OUTPUT_ROOT = Path(
    os.environ.get("QIN_MR_REVIEW_OUTPUT", r"C:\ai_work\your-repo\mr-review")
)


def retention_days_from_env() -> int:
    raw = os.environ.get("QIN_MR_REVIEW_RETENTION_DAYS", "7").strip()
    try:
        value = int(raw)
    except ValueError:
        return 7
    return value if value > 0 else 7


def mr_output_dir(iid: int | str, output_root: Path | None = None) -> Path:
    root = output_root or DEFAULT_OUTPUT_ROOT
    return root / f"mr-{iid}"


def default_quick_context_path(iid: int | str, output_root: Path | None = None) -> Path:
    directory = mr_output_dir(iid, output_root=output_root)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"mr-{iid}-quick-context.json"


def default_comments_path(iid: int | str, output_root: Path | None = None) -> Path:
    directory = mr_output_dir(iid, output_root=output_root)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"mr-{iid}-comments.json"


def prune_old_review_outputs(output_root: Path | None = None, retention_days: int | None = None) -> dict[str, Any]:
    root = output_root or DEFAULT_OUTPUT_ROOT
    keep_days = retention_days if retention_days is not None else retention_days_from_env()
    result = {
        "root": str(root),
        "retention_days": keep_days,
        "removed_count": 0,
        "removed_paths": [],
        "failed_paths": [],
    }
    if keep_days <= 0 or not root.exists():
        return result

    cutoff = time.time() - keep_days * 24 * 60 * 60
    for child in root.iterdir():
        if not child.name.lower().startswith("mr-"):
            continue
        try:
            child_stat = child.stat()
        except OSError:
            result["failed_paths"].append(str(child))
            continue
        if child_stat.st_mtime >= cutoff:
            continue
        try:
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
            result["removed_paths"].append(str(child))
        except OSError:
            result["failed_paths"].append(str(child))
    result["removed_count"] = len(result["removed_paths"])
    return result
