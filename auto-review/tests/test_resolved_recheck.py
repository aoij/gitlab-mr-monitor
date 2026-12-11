from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path


FILTER_PATH = Path(__file__).with_name("_filter_opened_mrs.py")
SPEC = importlib.util.spec_from_file_location("_filter_opened_mrs", FILTER_PATH)
assert SPEC is not None and SPEC.loader is not None
FILTER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FILTER)

COMMENT_SCRIPT_PATH = Path(r"C:/Users/your-user/.codex/skills/gitlab-mr-review/scripts/gitlab_comment.py")
sys.path.insert(0, str(COMMENT_SCRIPT_PATH.parent))
COMMENT_SPEC = importlib.util.spec_from_file_location("gitlab_comment", COMMENT_SCRIPT_PATH)
assert COMMENT_SPEC is not None and COMMENT_SPEC.loader is not None
COMMENT = importlib.util.module_from_spec(COMMENT_SPEC)
COMMENT_SPEC.loader.exec_module(COMMENT)


def build_discussion(
    *,
    resolved: bool = True,
    human_replied: bool = False,
    second_resolved_at: str = "2026-11-11T06:39:14Z",
) -> dict:
    candidates = [
        {
            "discussion_id": "59fee4127412536df4c8a1f6a1e667a25c4ef9d9",
            "note_id": 278525,
            "resolved": resolved,
            "resolved_at": "2026-11-11T06:15:13Z",
            "human_reply_at": "2026-11-11T06:15:12Z" if human_replied else None,
        },
        {
            "discussion_id": "66163632bdb94266aaa5e1e133370a22ccf93569",
            "note_id": 278526,
            "resolved": resolved,
            "resolved_at": "2026-11-11T06:14:18Z",
            "human_reply_at": "2026-11-11T06:14:17Z" if human_replied else None,
        },
        {
            "discussion_id": "11ab9e4daa71cb325f0d91e1fde836874e32b2b1",
            "note_id": 278545,
            "resolved": resolved,
            "resolved_at": second_resolved_at,
            "human_reply_at": "2026-11-11T06:39:12Z" if human_replied else None,
        },
        {
            "discussion_id": "16e8585f351d9d882be8d7a0e953111e9bd6eff8",
            "note_id": 278546,
            "resolved": resolved,
            "resolved_at": "2026-11-11T06:39:14Z",
            "human_reply_at": "2026-11-11T06:39:13Z" if human_replied else None,
        },
    ]
    state = {
        "has_unresolved_discussions": not resolved,
        "auto_review_comment_candidates": candidates,
    }
    state["resolved_comment_fingerprint"] = FILTER.build_resolved_comment_fingerprint(state)
    return state


def build_author_replied_discussion(
    *, severity: str = "medium", disposition_text: str = "这条不成立，竞态到不了。"
) -> dict:
    """模拟 !42931 的真实讨论：自动审查结论后，作者已解释并 resolve。"""
    severity_label = {"critical": "严重", "high": "高", "medium": "中", "low": "低"}[severity]
    candidates = [
        {
            "discussion_id": "47c53139b36b50f6dd871a91c35a443281f2cca0",
            "note_id": 278950,
            "resolved": True,
            "resolved_at": "2026-11-12T01:48:47.556Z",
            "human_reply_at": "2026-11-12T01:48:37.284Z",
            "human_reply_body": disposition_text,
            "author_disposition": FILTER.classify_author_disposition(disposition_text),
            "original_severity": severity,
            "file": "trade-module/multi_trade/component/src/main/java/com/example/trade/component/service/lazada/product/LazadaImportUpdateTitleService.java",
            "line": 219,
            "title": f"## [{severity_label}] 栅栏删除后缺少最终计数检查，任务可能长期停留在处理中",
        }
    ]
    state = {
        "has_unresolved_discussions": False,
        "auto_review_comment_candidates": candidates,
    }
    state["resolved_comment_fingerprint"] = FILTER.build_resolved_comment_fingerprint(state)
    return state


class ResolvedCommentRecheckTest(unittest.TestCase):
    def test_author_rejects_old_finding_still_triggers_one_recheck(self) -> None:
        """作者表示“不成立”也属于 resolved 状态，应复查一次；指纹负责阻止重复。"""
        record = {"reviewed_at": "2026-11-12T10:05:17+08:00"}
        discussion = build_author_replied_discussion()
        followup, reason = FILTER.review_followup_needed(record, discussion, [record])
        self.assertTrue(followup)
        self.assertEqual("recheck_after_comments_resolved", reason)

    def test_medium_fixed_triggers_recheck(self) -> None:
        """已解决评论不区分严重级别；medium 修复后也必须按指纹复查一次。"""
        record = {"reviewed_at": "2026-11-12T10:05:17+08:00"}
        discussion = build_author_replied_discussion(severity="medium", disposition_text="已修复，已补充最终检查。")
        followup, reason = FILTER.review_followup_needed(record, discussion, [record])
        self.assertTrue(followup)
        self.assertEqual("recheck_after_comments_resolved", reason)

    def test_high_fixed_still_triggers_recheck(self) -> None:
        record = {"reviewed_at": "2026-11-12T10:05:17+08:00"}
        discussion = build_author_replied_discussion(severity="high", disposition_text="已修复，已补充最终检查。")
        followup, reason = FILTER.review_followup_needed(record, discussion, [record])
        self.assertTrue(followup)
        self.assertEqual("recheck_after_comments_resolved", reason)

    def test_high_not_needed_still_triggers_one_recheck(self) -> None:
        record = {"reviewed_at": "2026-11-12T10:05:17+08:00"}
        discussion = build_author_replied_discussion(severity="high", disposition_text="不成立，已有串行锁。")
        followup, reason = FILTER.review_followup_needed(record, discussion, [record])
        self.assertTrue(followup)
        self.assertEqual("recheck_after_comments_resolved", reason)

    def test_rechecks_even_when_resolution_precedes_last_review(self) -> None:
        """!42931 的 4 条评论在 06:39Z 前解决，而记录审查在 06:42Z 之后。"""
        record = {
            "project": "group/your-repo",
            "iid": 42931,
            "head_sha": "f33b2a7d97a96ffae1398a812df673048c7b87b9",
            "reviewed_at": "2026-11-12T09:42:48+08:00",
        }
        discussion = build_discussion()
        followup, reason = FILTER.review_followup_needed(record, discussion, [record])
        self.assertTrue(followup)
        self.assertEqual("recheck_after_comments_resolved", reason)

    def test_same_resolved_state_is_only_rechecked_once(self) -> None:
        discussion = build_discussion()
        fingerprint = discussion["resolved_comment_fingerprint"]
        record = {
            "reviewed_at": "2026-11-12T09:42:48+08:00",
            "reviewed_resolved_comment_fingerprint": fingerprint,
        }
        followup, reason = FILTER.review_followup_needed(record, discussion, [record])
        self.assertFalse(followup)
        self.assertIsNone(reason)

    def test_new_resolved_state_triggers_another_recheck(self) -> None:
        old_discussion = build_discussion()
        record = {
            "reviewed_at": "2026-11-12T09:42:48+08:00",
            "reviewed_resolved_comment_fingerprint": old_discussion["resolved_comment_fingerprint"],
        }
        new_discussion = build_discussion(second_resolved_at="2026-11-12T09:50:00Z")
        followup, reason = FILTER.review_followup_needed(record, new_discussion, [record])
        self.assertTrue(followup)
        self.assertEqual("recheck_after_comments_resolved", reason)

    def test_unresolved_comment_does_not_trigger_recheck(self) -> None:
        discussion = build_discussion(resolved=False)
        record = {"reviewed_at": "2026-11-12T09:42:48+08:00"}
        followup, reason = FILTER.review_followup_needed(record, discussion, [record])
        self.assertFalse(followup)
        self.assertIsNone(reason)


class DuplicateCommentGuardTest(unittest.TestCase):
    def test_author_rejects_same_finding_comment(self) -> None:
        discussion = {
            "id": "dup-discussion",
            "notes": [
                {
                    "body": "## 🟡 [中] 栅栏删除后缺少最终计数检查，任务可能长期停留在处理中\n\n代码审查自动生成",
                    "position": {"new_path": "x.java", "new_line": 219},
                },
                {
                    "body": "这条不成立。自旋锁保证竞态不会发生。",
                    "position": {"new_path": "x.java", "new_line": 219},
                },
            ],
        }
        matched = COMMENT.find_author_replied_discussion(
            [discussion],
            "x.java",
            219,
            "栅栏删除后缺少最终计数检查，任务可能长期停留在处理中",
        )
        self.assertIsNotNone(matched)

    def test_author_says_fixed_does_not_block_recheck_comment(self) -> None:
        discussion = {
            "id": "fixed-discussion",
            "notes": [
                {
                    "body": "## 🟠 [高] 栅栏删除后缺少最终计数检查\n\n代码审查自动生成",
                    "position": {"new_path": "x.java", "new_line": 219},
                },
                {
                    "body": "已修复，已补充最终检查。",
                    "position": {"new_path": "x.java", "new_line": 219},
                },
            ],
        }
        self.assertIsNone(
            COMMENT.find_author_replied_discussion(
                [discussion], "x.java", 219, "栅栏删除后缺少最终计数检查"
            )
        )


class CandidateHeadDispositionTest(unittest.TestCase):
    def base_flags(self, **overrides):
        values = {
            "matched": True,
            "is_draft": False,
            "already_reviewed": False,
            "has_unresolved_discussions": False,
            "already_commented_same_head_sha": False,
            "followup_needed": False,
            "backed_off": False,
            "incomplete_review_recovery": False,
        }
        values.update(overrides)
        return values

    def test_old_head_approval_does_not_block_current_head_review(self) -> None:
        candidate, reasons = FILTER.determine_review_disposition(**self.base_flags())
        self.assertTrue(candidate)
        self.assertEqual(reasons, [])

    def test_unresolved_discussion_blocks_candidate(self) -> None:
        candidate, reasons = FILTER.determine_review_disposition(
            **self.base_flags(has_unresolved_discussions=True)
        )
        self.assertFalse(candidate)
        self.assertIn("unresolved_discussions", reasons)

    def test_current_head_completed_review_skips_candidate(self) -> None:
        candidate, reasons = FILTER.determine_review_disposition(
            **self.base_flags(already_reviewed=True)
        )
        self.assertFalse(candidate)
        self.assertIn("already_reviewed_same_head_sha", reasons)

    def test_resolved_comments_allow_recheck(self) -> None:
        candidate, reasons = FILTER.determine_review_disposition(
            **self.base_flags(
                already_reviewed=True,
                already_commented_same_head_sha=True,
                followup_needed=True,
            )
        )
        self.assertTrue(candidate)
        self.assertEqual(reasons, [])

    def test_approval_fetch_failure_is_not_reported_as_approved(self) -> None:
        state = FILTER.build_failed_approval_state("timeout")
        self.assertFalse(state["already_approved"])
        self.assertTrue(state["fetch_failed"])

    def test_incomplete_review_can_recover_despite_existing_comments(self) -> None:
        candidate, reasons = FILTER.determine_review_disposition(
            **self.base_flags(
                already_commented_same_head_sha=True,
                incomplete_review_recovery=True,
            )
        )
        self.assertTrue(candidate)
        self.assertEqual(reasons, [])


if __name__ == "__main__":
    unittest.main()
