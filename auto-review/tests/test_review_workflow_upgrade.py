#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MR 自动审查架构升级全链路离线单元测试。

覆盖：
1. 全量历史讨论与作者回复账本采集与渲染（含本系统/同事/其他 AI 评论）；
2. 跨提交、跨来源与自然语言回复防重（不依赖写死否定词与窄行号窗口）；
3. 筛选器新规则：只看 Reviewer、外部讨论不挡首次审查、作者新回复即时触发、
   外部讨论清零走免模型秒批、短作业优先排序；
4. gitlab_approve.py 门禁：禅道缺失/异常放行 + 全量零未解决讨论硬阻断；
5. deliver_review_result.py 闭环：自动确认关闭、原线程追问/重开、防重去重、
   自动批准与等待外部讨论分流、免模型补批；
6. run-gitlab-mr-auto-review.ps1 新增函数的 StrictMode 实跑校验。
"""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REVIEW_ROOT = Path(r"C:/ai_work/your-repo/mr-auto-review")
SKILL_SCRIPTS = Path(r"C:/Users/your-user/.codex/skills/gitlab-mr-review/scripts")
RUNNER_PATH = Path(r"C:/Users/your-user/.codex/automations/gitlab-mr/run-gitlab-mr-auto-review.ps1")

if str(SKILL_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SKILL_SCRIPTS))


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


filter_mod = _load_module("_filter_opened_mrs_upgrade", REVIEW_ROOT / "_filter_opened_mrs.py")
recheck_mod = _load_module("recheck_candidate_eligibility_upgrade", REVIEW_ROOT / "recheck_candidate_eligibility.py")
mr_fast_context = _load_module("mr_fast_context_upgrade", SKILL_SCRIPTS / "mr_fast_context.py")
gitlab_comment = _load_module("gitlab_comment_upgrade", SKILL_SCRIPTS / "gitlab_comment.py")
gitlab_approve = _load_module("gitlab_approve_upgrade", SKILL_SCRIPTS / "gitlab_approve.py")
deliver_mod = _load_module("deliver_review_result_upgrade", SKILL_SCRIPTS / "deliver_review_result.py")
review_coverage = _load_module("review_coverage_upgrade", SKILL_SCRIPTS / "review_coverage.py")


class DiscussionsDigestAndDedupTests(unittest.TestCase):
    def test_discussions_digest_keeps_all_sources_and_author_replies(self) -> None:
        raw = [
            {
                "id": "disc-self-1",
                "notes": [
                    {
                        "id": 101,
                        "system": False,
                        "resolvable": True,
                        "resolved": False,
                        "created_at": "2026-12-08T01:53:28Z",
                        "author": {"name": "ReviewerA"},
                        "position": {"new_path": "src/Service.java", "new_line": 180},
                        "body": "## 🟠 [高] 仅按本地状态判断未开始\n\n代码审查自动生成\n<!-- codex-review:v=abc;k=Service.exit:localStatus:wrongDeactivate -->",
                    },
                    {
                        "id": 102,
                        "system": False,
                        "resolvable": True,
                        "resolved": False,
                        "created_at": "2026-12-08T02:56:03Z",
                        "author": {"name": "DevB"},
                        "body": "此处属于极窄临界时间窗口，当前仍按 OA 本地活动状态判断，按确认业务口径保留。",
                    },
                ],
            },
            {
                "id": "disc-other-1",
                "notes": [
                    {
                        "id": 201,
                        "system": False,
                        "resolvable": True,
                        "resolved": False,
                        "created_at": "2026-12-08T02:01:01Z",
                        "author": {"name": "ReviewerC"},
                        "position": {"new_path": "src/Mapper.xml", "new_line": 435},
                        "body": "[P2][blocking] 无规格售后商品按父/子SKU筛选会被漏掉",
                    },
                ],
            },
        ]
        digest = mr_fast_context.build_discussions_digest(raw, {"src/Service.java"})
        self.assertEqual(2, digest["total"])
        self.assertEqual(2, digest["unresolved_count"])
        self.assertEqual(1, digest["self_unresolved_count"])
        self.assertEqual(1, digest["other_unresolved_count"])
        self.assertEqual(1, digest["replied_count"])
        self.assertEqual(1, digest["needs_verification_count"])

        first = digest["items"][0]
        self.assertEqual("disc-self-1", first["discussion_id"])
        self.assertEqual("self_auto", first["source"])
        self.assertEqual("Service.exit:localStatus:wrongDeactivate", first["issue_key"])
        self.assertIn("极窄临界时间窗口", first["latest_human_reply_body"])

        md = mr_fast_context.render_discussions_digest_markdown(digest)
        self.assertIn("disc-self-1", md)
        self.assertIn("DevB", md)
        self.assertIn("极窄临界时间窗口", md)
        self.assertIn("disc-other-1", md)

    def test_cross_commit_natural_language_reply_and_ledger_block_duplicate(self) -> None:
        discussions = [
            {
                "id": "disc-replied-natural",
                "notes": [
                    {
                        "id": 301,
                        "system": False,
                        "resolvable": True,
                        "resolved": True,
                        "position": {"new_path": "src/Api.java", "new_line": 305},
                        "body": "## 🟡 [中] 全部库存活动discountCount为空直接过滤，需确认退出SKU回包\n\n代码审查自动生成",
                    },
                    {
                        "id": 302,
                        "system": False,
                        "resolvable": True,
                        "resolved": True,
                        "author": {"name": "DevB"},
                        "body": "discountCount 是立减库存，全部库存活动创建时必传整数，退出改0也会原样回传。",
                    },
                ],
            }
        ]
        # 行号漂移 25 行 + 换措辞标题 + 作者回复不含旧 12 个写死否定词
        hit = gitlab_comment.find_replied_or_similar_discussion(
            discussions,
            file_path="src/Api.java",
            line=330,
            title="全部库存活动discountCount为空被直接过滤导致退出SKU丢失",
            issue_key="Api.parse:discountCountNull:skip",
        )
        self.assertIsNotNone(hit)
        self.assertEqual("disc-replied-natural", hit["id"])

        # 验证跨提交已核验接受台账拦截
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "accepted-discussions.json"
            ledger.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "records": [
                            {
                                "discussion_id": "disc-replied-natural",
                                "file": "src/Api.java",
                                "title": "全部库存活动discountCount为空直接过滤",
                                "issue_key": "Api.parse:discountCountNull:skip",
                                "verdict": "accepted",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            recs = gitlab_comment.load_accepted_discussions(str(ledger))
            matched = gitlab_comment.is_accepted_in_ledger(
                {"file": "src/Api.java", "title": "换个说法的标题", "issue_key": "Api.parse:discountCountNull:skip"},
                recs,
            )
            self.assertIsNotNone(matched)


class FilterAndApprovalGateTests(unittest.TestCase):
    def test_external_unresolved_does_not_block_first_review_and_author_reply_triggers_recheck(self) -> None:
        # 1. 首次审查遇到他人未解决讨论（external_only_unresolved=True）应放行进入审查
        cand, reasons = filter_mod.determine_review_disposition(
            matched=True,
            is_draft=False,
            already_reviewed=False,
            has_unresolved_discussions=True,
            already_commented_same_head_sha=False,
            followup_needed=False,
            backed_off=False,
            incomplete_review_recovery=False,
            external_only_unresolved=True,
        )
        self.assertTrue(cand)
        self.assertEqual([], reasons)

        # 2. 作者在未解决的本系统讨论下发出新回复（未点 Resolve）应立即触发复核
        disc_state = {
            "has_unverified_author_reply": True,
            "auto_review_comment_candidates": [
                {
                    "discussion_id": "d1",
                    "note_id": 11,
                    "resolved": False,
                    "resolved_at": None,
                    "human_reply_at": "2026-12-08T03:02:00Z",
                    "latest_auto_at": "2026-12-08T01:53:00Z",
                }
            ],
        }
        disc_state["discussion_activity_fingerprint"] = filter_mod.build_discussion_activity_fingerprint(disc_state)
        rec = {"reviewed_at": "2026-12-08T01:55:00Z", "review_state": "completed"}
        needed, reason = filter_mod.review_author_reply_followup_needed(rec, disc_state, [rec])
        self.assertTrue(needed)
        self.assertEqual("recheck_after_author_reply", reason)

        # 消费活动指纹后不再重复触发
        rec_consumed = dict(rec, reviewed_discussion_activity_fingerprint=disc_state["discussion_activity_fingerprint"])
        needed_after, _ = filter_mod.review_author_reply_followup_needed(rec_consumed, disc_state, [rec_consumed])
        self.assertFalse(needed_after)

        # 3. 已通过本系统审查（passed_waiting_discussions）且讨论清零后走免模型秒批，不重复跑模型
        refs = {"head_sha": "a" * 40, "base_sha": "b" * 40, "start_sha": "c" * 40}
        identity = review_coverage.build_review_identity("group/your-repo", 44021, refs)
        req_prefetch = {"required": False, "ok": True, "status": "not_required"}
        snap_fp = review_coverage.build_snapshot_fingerprint(identity, "patch-fp", "req-fp", "art-fp")
        manifest = review_coverage.build_coverage_manifest(
            [{"path": "src/A.java", "risk_score": 10, "diff_available": True, "patch_complete": True, "patch_reviewable": True, "diff_content": "@@ -1,1 +1,1 @@\n-old\n+new\n"}],
            req_prefetch,
            None,
            snapshot_fingerprint=snap_fp,
        )
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            qc_obj = {
                "project": "group/your-repo",
                "mr": {"iid": 44021, "title": "demo", "diff_refs": refs},
                "ids": {"task_ids": [], "bug_ids": []},
                "requirement_prefetch": req_prefetch,
                "review_identity": identity,
                "snapshot": {
                    "complete": True,
                    "protocol_version": review_coverage.REVIEW_PROTOCOL_VERSION,
                    "version_key": identity["version_key"],
                    "file_patch_fingerprint": "patch-fp",
                    "requirement_fingerprint": "req-fp",
                    "snapshot_fingerprint": snap_fp,
                    "coverage_manifest_fingerprint": manifest["fingerprint"],
                    "artifact_fingerprint": "art-fp",
                },
                "prefetch_integrity": {"ok": True, "manifest_verified": True, "diff_unavailable_files": []},
                "changed_files": [{"path": "src/A.java", "risk_score": 10, "diff_available": True}],
                "coverage_manifest": manifest,
            }
            cov_obj = deliver_mod.build_structured_coverage(qc_obj, {"summary": "ok"}, [], [])
            qc_f, cov_f = td / "qc.json", td / "cov.json"
            qc_f.write_text(json.dumps(qc_obj, ensure_ascii=False), encoding="utf-8")
            cov_f.write_text(json.dumps(cov_obj, ensure_ascii=False), encoding="utf-8")
            waiting_rec = {
                "project": "group/your-repo",
                "iid": 44021,
                "head_sha": refs["head_sha"],
                "review_identity": identity,
                "snapshot_fingerprint": snap_fp,
                "coverage_required": True,
                "coverage_complete": True,
                "quick_context_path": str(qc_f),
                "coverage_path": str(cov_f),
                "review_state": "completed",
                "outcome": "passed_waiting_discussions",
                "approved": False,
                "awaiting_discussions_resolved": True,
                "severity": {"critical": 0, "high": 0, "medium": 0, "low": 1},
            }
            self.assertTrue(filter_mod.is_passed_waiting_discussions_record(waiting_rec))
        cand_auto, reasons_auto = filter_mod.determine_review_disposition(
            matched=True,
            is_draft=False,
            already_reviewed=True,
            has_unresolved_discussions=False,
            already_commented_same_head_sha=False,
            followup_needed=False,
            backed_off=False,
            incomplete_review_recovery=False,
            auto_approve_ready=True,
        )
        self.assertFalse(cand_auto)
        self.assertIn("ready_for_auto_approve_only", reasons_auto)

    def test_new_commit_triggers_recheck_even_with_self_unresolved_discussion(self) -> None:
        """新 commit 产生未审查版本时，即使存在本系统未解决追问也自动放行复核；审完后同版本恢复拦截。"""
        # 1. 新版本未审查（unreviewed_head_recheck=True）时，有本系统未解决讨论也应放行
        cand_new, reasons_new = filter_mod.determine_review_disposition(
            matched=True,
            is_draft=False,
            already_reviewed=False,
            has_unresolved_discussions=True,
            already_commented_same_head_sha=False,
            followup_needed=False,
            backed_off=False,
            incomplete_review_recovery=False,
            external_only_unresolved=False,
            unreviewed_head_recheck=True,
        )
        self.assertTrue(cand_new)
        self.assertEqual([], reasons_new)

        # 2. 同版本已审查完成且仍有未解决讨论（无作者新回复）时，必须继续拦截，避免重复空跑
        cand_same, reasons_same = filter_mod.determine_review_disposition(
            matched=True,
            is_draft=False,
            already_reviewed=True,
            has_unresolved_discussions=True,
            already_commented_same_head_sha=True,
            followup_needed=False,
            backed_off=False,
            incomplete_review_recovery=False,
            external_only_unresolved=False,
            unreviewed_head_recheck=False,
        )
        self.assertFalse(cand_same)
        self.assertIn("unresolved_discussions", reasons_same)

        # 3. 实时资格复核 recheck_one 同步验证：旧 head 已审完 + 新 head 推送且仍有本系统未解决讨论 -> 放行；
        #    讨论接口读取失败（fetch_failed=True） -> 仍保守拦截
        old_refs = {"head_sha": "1" * 40, "base_sha": "b" * 40, "start_sha": "c" * 40}
        new_refs = {"head_sha": "2" * 40, "base_sha": "b" * 40, "start_sha": "c" * 40}
        old_identity = review_coverage.build_review_identity("group/your-repo", 44173, old_refs)
        old_record = {
            "project": "group/your-repo",
            "iid": 44173,
            "head_sha": old_refs["head_sha"],
            "review_identity": old_identity,
            "coverage_required": True,
            "coverage_complete": True,
            "review_state": "completed",
            "reviewed_at": "2026-12-11T05:41:20Z",
        }
        state = {"records": [old_record], "attempts": []}
        self_unresolved_disc = {
            "has_unresolved_discussions": True,
            "unresolved_discussion_count": 1,
            "has_self_unresolved_discussions": True,
            "unresolved_discussions": [{"discussion_id": "d-self", "is_self_auto": True}],
            "auto_review_comment_candidates": [],
            "fetch_failed": False,
        }
        failed_disc = dict(self_unresolved_disc, fetch_failed=True)

        class _FakeFilterMod:
            PROJECT_PATH = "group/your-repo"
            REQUEST_TIMEOUT = 10

            def __init__(self, disc: dict):
                self._disc = disc

            def load_review_state(self):
                return state

            def load_seen_reviews(self, st):
                return {old_identity["version_key"]}

            def load_incomplete_review_keys(self, st):
                return set()

            def load_latest_review_record(self, st):
                return {old_identity["version_key"]: old_record}

            def is_completed_review_record(self, rec):
                return True

            def record_version_key(self, rec):
                return str((rec.get("review_identity") or {}).get("version_key") or "")

            def review_version_key(self, project, iid, head, base, start):
                return filter_mod.review_version_key(project, iid, head, base, start)

            def get_thread_http_session(self, headers):
                return object()

            def fetch_approval_state(self, session, base_url, iid):
                return {"approved_by": [], "approvals_required": 0, "approvals_left": 0, "already_approved": False}

            def fetch_discussion_state(self, session, base_url, iid, head_sha):
                return self._disc

            def current_version_human_disposition(self, rec, approval):
                return ""

            def review_followup_needed(self, rec, disc, prior):
                return False, None

            def review_author_reply_followup_needed(self, rec, disc, prior):
                return False, None

            def incomplete_recovery_wait_reason(self, **kwargs):
                return ""

        with mock.patch.object(recheck_mod, "fetch_current_review_refs", return_value=new_refs):
            res_new = recheck_mod.recheck_one(_FakeFilterMod(self_unresolved_disc), {}, "https://gitlab", 44173)
        self.assertTrue(res_new["eligible"])
        self.assertEqual([], res_new["reasons"])

        with mock.patch.object(recheck_mod, "fetch_current_review_refs", return_value=old_refs):
            res_old = recheck_mod.recheck_one(_FakeFilterMod(self_unresolved_disc), {}, "https://gitlab", 44173)
        self.assertFalse(res_old["eligible"])
        self.assertIn("unresolved_discussions", res_old["reasons"])

        with mock.patch.object(recheck_mod, "fetch_current_review_refs", return_value=new_refs):
            res_failed = recheck_mod.recheck_one(_FakeFilterMod(failed_disc), {}, "https://gitlab", 44173)
        self.assertFalse(res_failed["eligible"])
        self.assertIn("unresolved_discussions", res_failed["reasons"])

    def test_approve_allows_missing_zentao_and_blocks_any_unresolved_discussion(self) -> None:
        head = "a" * 40
        refs = {"head_sha": head, "base_sha": "b" * 40, "start_sha": "c" * 40}
        identity = review_coverage.build_review_identity("group/your-repo", 44021, refs)
        req_prefetch = {"required": True, "ok": False, "status": "failed", "error": "timeout"}
        snap_fp = review_coverage.build_snapshot_fingerprint(identity, "patch-fp", "req-fp", "art-fp")
        manifest = review_coverage.build_coverage_manifest(
            [{"path": "src/A.java", "risk_score": 10, "diff_available": True, "patch_complete": True, "patch_reviewable": True, "diff_content": "@@ -1,1 +1,1 @@\n-old\n+new\n"}],
            req_prefetch,
            None,
            snapshot_fingerprint=snap_fp,
        )
        quick = {
            "project": "group/your-repo",
            "mr": {"iid": 44021, "title": "feat(#18799): demo", "diff_refs": refs},
            "ids": {"task_ids": ["18799"], "bug_ids": []},
            "requirement_prefetch": req_prefetch,
            "review_identity": identity,
            "snapshot": {
                "complete": True,
                "protocol_version": review_coverage.REVIEW_PROTOCOL_VERSION,
                "version_key": identity["version_key"],
                "file_patch_fingerprint": "patch-fp",
                "requirement_fingerprint": "req-fp",
                "snapshot_fingerprint": snap_fp,
                "coverage_manifest_fingerprint": manifest["fingerprint"],
                "artifact_fingerprint": "art-fp",
            },
            "prefetch_integrity": {"ok": True, "manifest_verified": True, "diff_unavailable_files": []},
            "changed_files": [{"path": "src/A.java", "risk_score": 10, "diff_available": True}],
            "coverage_manifest": manifest,
        }
        cov = deliver_mod.build_structured_coverage(quick, {"summary": "代码静态无中高风险"}, [], [])
        report_text = f"- head_sha: {head}\n- MR：feat(#18799): demo\n\n## 覆盖矩阵\n- src/A.java confirmed\n\n未读禅道（接口超时）\n"

        # 默认门禁仍会拦禅道失败（兼容旧调用）
        strict_blockers = gitlab_approve.approval_blockers(
            quick, [], report_text, mr_head_sha=head, coverage=cov,
            require_structured_coverage=True, current_review_identity=identity, allow_missing_requirement=False
        )
        self.assertTrue(len(strict_blockers) > 0)

        # 开启 allow_missing_requirement 后禅道失败放行
        relaxed_blockers = gitlab_approve.approval_blockers(
            quick, [], report_text, mr_head_sha=head, coverage=cov,
            require_structured_coverage=True, current_review_identity=identity, allow_missing_requirement=True
        )
        self.assertEqual([], relaxed_blockers)

        # CLI 实测 --require-zero-unresolved-discussions：有同事未解决讨论时必须阻断，解决后成功 POST /approve
        mr_url = "https://gitlab.example.com/group/your-repo/-/merge_requests/44021"
        mr_path = "/api/v4/projects/group%2Fyour-repo/merge_requests/44021"
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            qc_p, cov_p, cmt_p, rep_p = td / "qc.json", td / "cov.json", td / "cmt.json", td / "rep.md"
            qc_p.write_text(json.dumps(quick, ensure_ascii=False), encoding="utf-8")
            cov_p.write_text(json.dumps(cov, ensure_ascii=False), encoding="utf-8")
            cmt_p.write_text("[]", encoding="utf-8")
            rep_p.write_text(report_text, encoding="utf-8")

            state = {"unresolved": True, "posts": 0}

            def fake_api(_u, _t, method, path, _data=None):
                if method == "GET" and path == mr_path:
                    return 200, {"iid": 44021, "sha": head, "state": "opened", "draft": False, "diff_refs": refs, "web_url": mr_url}
                if method == "GET" and path == f"{mr_path}/approvals":
                    return 200, {"user_has_approved": False, "approved_by": [], "approvals_required": 1, "approvals_left": 1}
                if method == "GET" and path.startswith(f"{mr_path}/discussions"):
                    return 200, [{
                        "id": "ext-1",
                        "notes": [{"id": 9, "system": False, "resolvable": True, "resolved": not state["unresolved"], "body": "同事意见"}],
                    }]
                if method == "POST" and path == f"{mr_path}/approve":
                    state["posts"] += 1
                    return 201, {"approved": True, "user_has_approved": True}
                raise AssertionError(f"unexpected {method} {path}")

            argv = [
                "gitlab_approve.py", "--mr-url", mr_url,
                "--quick-context", str(qc_p), "--coverage-file", str(cov_p),
                "--comments-file", str(cmt_p), "--report", str(rep_p),
                "--require-review-coverage", "--allow-missing-requirement", "--require-zero-unresolved-discussions",
            ]
            with mock.patch.object(gitlab_approve, "load_config", return_value={"enabled": True, "gitlab_url": "https://gitlab.example.com", "token": "t"}):
                with mock.patch.object(gitlab_approve, "api_request", side_effect=fake_api):
                    with mock.patch.object(sys, "argv", argv):
                        buf1 = io.StringIO()
                        with redirect_stdout(buf1):
                            rc1 = gitlab_approve.main()
            self.assertEqual(1, rc1)
            self.assertEqual(0, state["posts"])
            self.assertTrue(json.loads(buf1.getvalue()).get("waiting_discussions"))

            # 同事讨论全部解决后应立刻通过
            state["unresolved"] = False
            with mock.patch.object(gitlab_approve, "load_config", return_value={"enabled": True, "gitlab_url": "https://gitlab.example.com", "token": "t"}):
                with mock.patch.object(gitlab_approve, "api_request", side_effect=fake_api):
                    with mock.patch.object(sys, "argv", argv):
                        buf2 = io.StringIO()
                        with redirect_stdout(buf2):
                            rc2 = gitlab_approve.main()
            self.assertEqual(0, rc2)
            self.assertEqual(1, state["posts"])


class DeterministicDeliveryEngineTests(unittest.TestCase):
    def _build_qc(self, tmp: Path, head: str) -> Path:
        refs = {"head_sha": head, "base_sha": "b" * 40, "start_sha": "c" * 40}
        identity = review_coverage.build_review_identity("group/your-repo", 44099, refs)
        digest_path = tmp / "discussions-digest.json"
        digest_path.write_text(
            json.dumps(
                {
                    "items": [
                        {
                            "discussion_id": "d-self-1",
                            "source": "self_auto",
                            "file": "src/Service.java",
                            "line": 50,
                            "title": "未校验空指针",
                            "issue_key": "Service.run:nullParam:npe",
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        qc = {
            "project": "group/your-repo",
            "mr": {
                "iid": 44099,
                "title": "feat(#19999): 测试确定性交付",
                "web_url": "https://gitlab.example.com/group/your-repo/-/merge_requests/44099",
                "diff_refs": refs,
            },
            "ids": {"task_ids": ["19999"], "bug_ids": []},
            "requirement_prefetch": {"required": True, "ok": False, "status": "failed"},
            "review_identity": identity,
            "snapshot": {"snapshot_fingerprint": "snap-99"},
            "prefetch_integrity": {"ok": True, "diff_unavailable_files": []},
            "totals": {"files": 1, "added": 10, "removed": 2},
            "discussions_digest": {"ok": True, "path": str(digest_path)},
            "changed_files": [
                {"path": "src/Service.java", "risk_score": 30, "diff_available": True, "commentable_lines": [50, 51, 52]}
            ],
            "coverage_manifest": {
                "fingerprint": "mf-99",
                "required_units": [{"unit_id": "src/Service.java", "path": "src/Service.java", "required_hunk_ids": []}],
                "required_requirement_items": [],
            },
        }
        qc_path = tmp / "mr-44099-quick-context.json"
        qc_path.write_text(json.dumps(qc, ensure_ascii=False), encoding="utf-8")
        return qc_path

    def test_deliver_accepts_reply_closes_thread_dedups_and_approves(self) -> None:
        head = "e" * 40
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            qc_path = self._build_qc(td, head)
            review_dir = td / "mr-44099"
            review_dir.mkdir(parents=True, exist_ok=True)
            state_path = td / "reviewed_state.json"
            result_path = review_dir / "mr-44099-result.json"
            # 模型既接受了 d-self-1，又不小心在 findings 里重复提了同一问题 -> 应被自动去重并正常通过
            result_path.write_text(
                json.dumps(
                    {
                        "iid": 44099,
                        "head_sha": head,
                        "summary": "已核对作者回复，空指针已由上游校验兜底。",
                        "chain_check": "Controller -> Service -> Mapper",
                        "discussion_verdicts": [
                            {
                                "discussion_id": "d-self-1",
                                "verdict": "accepted",
                                "reason": "核对 Controller L22 已做 Objects.requireNonNull 拦截",
                                "reply_body": "",
                            }
                        ],
                        "findings": [
                            {
                                "file": "src/Service.java",
                                "line": 50,
                                "level": "high",
                                "title": "未校验空指针",
                                "issue_key": "Service.run:nullParam:npe",
                                "current_logic": "repeat",
                                "trigger_condition": "repeat",
                                "incorrect_result": "repeat",
                                "suggestion": "repeat",
                            }
                        ],
                        "low_risk_notes": ["方法命名可更语义化"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            live_discs = [
                {
                    "id": "d-self-1",
                    "notes": [
                        {
                            "id": 1,
                            "system": False,
                            "resolvable": True,
                            "resolved": False,
                            "created_at": "2026-12-08T01:00:00Z",
                            "position": {"new_path": "src/Service.java", "new_line": 50},
                            "body": "## 🟠 [高] 未校验空指针\n\n代码审查自动生成",
                        },
                        {
                            "id": 2,
                            "system": False,
                            "resolvable": True,
                            "resolved": False,
                            "created_at": "2026-12-08T01:10:00Z",
                            "author": {"name": "作者"},
                            "body": "Controller 入口已经校验非空",
                        },
                    ],
                }
            ]
            resolved_calls = []
            approve_calls = []

            def fake_confirm(_u, _t, _p, _iid, disc_id, msg):
                resolved_calls.append((disc_id, msg))
                live_discs[0]["notes"][0]["resolved"] = True
                live_discs[0]["notes"][1]["resolved"] = True
                return {"discussion_id": disc_id, "resolved": True}

            def fake_subproc(cmd, timeout=60):
                if "gitlab_approve.py" in " ".join(cmd):
                    approve_calls.append(cmd)
                    return 0, {"ok": True, "already_approved": False}, ""
                if "finalize_review_record.py" in " ".join(cmd):
                    return 0, {"ok": True}, ""
                return 0, {}, ""

            with mock.patch.object(deliver_mod, "load_gitlab_cfg", return_value={"url": "https://gitlab.example.com", "token": "t", "enabled": True}), \
                 mock.patch.object(deliver_mod.gitlab_comment, "get_mr_info", return_value={"state": "opened", "sha": head, "diff_refs": {"head_sha": head}}), \
                 mock.patch.object(deliver_mod.gitlab_approve, "api_request", return_value=(200, {"user_has_approved": False})), \
                 mock.patch.object(deliver_mod.gitlab_comment, "get_mr_discussions", side_effect=lambda *a, **k: live_discs), \
                 mock.patch.object(deliver_mod.gitlab_comment, "confirm_and_resolve_discussion", side_effect=fake_confirm), \
                 mock.patch.object(deliver_mod.gitlab_comment, "batch_add_comments", side_effect=AssertionError("重复问题不应调发评论")), \
                 mock.patch.object(deliver_mod, "run_subprocess_json", side_effect=fake_subproc):
                summary = deliver_mod.deliver_result(
                    quick_context_path=qc_path,
                    result_path=result_path,
                    review_dir=review_dir,
                    config_path=td / "config.ini",
                    state_path=state_path,
                    review_model="deepseek-v4.1-flash",
                    review_client="Codex",
                )
            self.assertTrue(summary["ok"])
            self.assertEqual("mergeable", summary["outcome"])
            self.assertTrue(summary["approved"])
            self.assertEqual(1, len(resolved_calls))
            self.assertEqual(1, len(approve_calls))
            self.assertIn("--allow-missing-requirement", approve_calls[0])
            self.assertIn("--require-zero-unresolved-discussions", approve_calls[0])
            # 验证已写入跨提交台账
            self.assertTrue((review_dir / "accepted-discussions.json").exists())

    def test_deliver_still_broken_replies_in_existing_thread_without_new_discussion(self) -> None:
        head = "f" * 40
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            qc_path = self._build_qc(td, head)
            review_dir = td / "mr-44099"
            review_dir.mkdir(parents=True, exist_ok=True)
            result_path = review_dir / "mr-44099-result.json"
            result_path.write_text(
                json.dumps(
                    {
                        "iid": 44099,
                        "head_sha": head,
                        "summary": "作者称已修复但 Service L50 仍直接调用 .get()",
                        "discussion_verdicts": [
                            {
                                "discussion_id": "d-self-1",
                                "verdict": "still_broken",
                                "reason": "批量导入入口未经过 Controller，仍会 NPE",
                                "reply_body": "经核对 `Service.java:50`，批量异步入口直接调用该方法未判空，请补充判空。",
                            }
                        ],
                        "findings": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            live_discs = [
                {
                    "id": "d-self-1",
                    "notes": [
                        {
                            "id": 1, "system": False, "resolvable": True, "resolved": True,
                            "created_at": "2026-12-08T01:00:00Z",
                            "position": {"new_path": "src/Service.java", "new_line": 50},
                            "body": "## 🟠 [高] 未校验空指针\n\n代码审查自动生成",
                        },
                        {
                            "id": 2, "system": False, "resolvable": True, "resolved": True,
                            "created_at": "2026-12-08T01:10:00Z",
                            "author": {"name": "作者"},
                            "body": "已修复",
                        },
                    ],
                }
            ]
            reopen_calls = []
            sub_cmds = []

            def fake_reopen(_u, _t, _p, _iid, disc_id, comment, was_resolved=False):
                reopen_calls.append((disc_id, was_resolved, comment))
                return {"discussion_id": disc_id, "reopened": was_resolved}

            def fake_sub(cmd, timeout=60):
                sub_cmds.append(" ".join(cmd))
                return 0, {"ok": True, "sent": True}, ""

            with mock.patch.object(deliver_mod, "load_gitlab_cfg", return_value={"url": "https://gitlab.example.com", "token": "t", "enabled": True}), \
                 mock.patch.object(deliver_mod.gitlab_comment, "get_mr_info", return_value={"state": "opened", "sha": head, "diff_refs": {"head_sha": head}}), \
                 mock.patch.object(deliver_mod.gitlab_approve, "api_request", return_value=(200, {"user_has_approved": False})), \
                 mock.patch.object(deliver_mod.gitlab_comment, "get_mr_discussions", return_value=live_discs), \
                 mock.patch.object(deliver_mod.gitlab_comment, "reopen_and_reply_discussion", side_effect=fake_reopen), \
                 mock.patch.object(deliver_mod, "run_subprocess_json", side_effect=fake_sub):
                summary = deliver_mod.deliver_result(
                    quick_context_path=qc_path,
                    result_path=result_path,
                    review_dir=review_dir,
                    config_path=td / "config.ini",
                    state_path=td / "reviewed_state.json",
                    review_model="deepseek-v4.1-flash",
                )
            self.assertEqual("needs_fix", summary["outcome"])
            self.assertFalse(summary["approved"])
            self.assertEqual(1, len(reopen_calls))
            self.assertTrue(reopen_calls[0][1])  # 原讨论已被作者误点 resolved，必须 reopen
            self.assertFalse(any("gitlab_approve.py" in c for c in sub_cmds))


class RunnerUpgradeFunctionsTests(unittest.TestCase):
    def test_runner_new_helpers_and_prompt_injection_under_strict_mode(self) -> None:
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            self.skipTest("需要 PowerShell 7")
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            disc_md = td / "discussions-digest.md"
            disc_md.write_text("1. `discussion_id=d1` 作者回复：已在 Controller 校验非空", encoding="utf-8")
            bundle_md = td / "review-bundle.md"
            bundle_md.write_text("# bundle", encoding="utf-8")
            base_prompt = td / "base-prompt.md"
            base_prompt.write_text("# base prompt\n", encoding="utf-8")
            out_prompt = td / "out-prompt.md"

            script = td / "check-runner.ps1"
            script.write_text(
                rf"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{RUNNER_PATH}', [ref]$null, [ref]$null)
foreach ($name in @('Get-PrefetchField', 'Get-AutoApproveReadyIidsFromJson', 'New-ReviewPromptWithPrefetch')) {{
    $fn = $ast.Find({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name }}, $true)
    if ($null -eq $fn) {{ throw "Missing function: $name" }}
    . ([scriptblock]::Create($fn.Extent.Text))
}}
$ready = @(Get-AutoApproveReadyIidsFromJson -JsonText '{{"candidate_iids":[44021],"auto_approve_ready_iids":[43955,44011]}}')
$prefetch = [ordered]@{{
    '44021' = [ordered]@{{
        iid = 44021
        title = 'feat: demo'
        web_url = 'https://gitlab.example.com/group/your-repo/-/merge_requests/44021'
        head_sha = 'abc123'
        base_sha = 'def456'
        quick_context_path = '{td / "qc.json"}'
        signal_diff_path = '{td / "signal.diff"}'
        signal_diff_lines = 20
        signal_diff_bytes = 900
        signal_read_limit_bytes = 8000
        signal_one_read_ok = $true
        signal_index_path = '{td / "signal-index.txt"}'
        signal_summary_path = '{td / "signal-summary.txt"}'
        signal_aux_dir = '{td / "signal"}'
        raw_diff_path = '{td / "raw.diff"}'
        raw_diff_dir = '{td / "raw"}'
        full_diff_path = '{td / "full.diff"}'
        head_dir = '{td / "head"}'
        hunk_context_dir = '{td / "hunk"}'
        hunk_context_map = @()
        hunk_context_pad_lines = 12
        files = 2
        added = 10
        removed = 1
        high_risk = @()
        head_file_map = @()
        test_files = @()
        prefetch_integrity_ok = $true
        diff_recovered_files = @()
        diff_unavailable_files = @()
        coverage_manifest_fingerprint = 'mf1'
        review_identity = [ordered]@{{ version_key = 'vk1'; protocol_version = 'p1' }}
        snapshot_fingerprint = 'sf1'
        coverage_required_units = 2
        coverage_requirement_items = 0
        semantic_risk_files = @()
        prefetch_ok = $true
        prefetch_error = ''
        followup_after_comments_resolved = $false
        author_reply_followup = $true
        recheck_after_discussions_resolved = $true
        resolved_comment_fingerprint = ''
        discussion_activity_fingerprint = 'afp1'
        resolved_comment_count = 0
        coverage_resume = $false
        remaining_unit_ids = @()
        discussions_digest_path = '{td / "discussions-digest.json"}'
        discussions_digest_md_path = '{disc_md}'
        discussions_total = 1
        discussions_unresolved = 1
        discussions_replied = 1
        review_bundle_path = '{bundle_md}'
        review_bundle_bytes = 100
        review_bundle_inline_diff = $true
    }}
}}
[void](New-ReviewPromptWithPrefetch -PromptPath '{base_prompt}' -Prefetch $prefetch -ToolBudget 12 -HardTimeoutMinutes 8 -OutputPath '{out_prompt}' -ReviewBaseRepo 'C:\workspace\your-repo' -EligibilityNote 'ok')
$promptText = Get-Content -LiteralPath '{out_prompt}' -Raw -Encoding utf8
[ordered]@{{
    ready = $ready
    has_reply_text = ($promptText -like '*已在 Controller 校验非空*')
    has_result_json_hint = ($promptText -like '*mr-44021-result.json*')
    has_bundle_hint = ($promptText -like '*review-bundle.md*')
}} | ConvertTo-Json -Compress
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [pwsh, "-NoProfile", "-NonInteractive", "-File", str(script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            res = json.loads(proc.stdout.strip())
            self.assertEqual([43955, 44011], res["ready"])
            self.assertTrue(res["has_reply_text"])
            self.assertTrue(res["has_result_json_hint"])
            self.assertTrue(res["has_bundle_hint"])

    def test_p0_p1_optimization_suite(self) -> None:
        """集中验证 P0-1/P0-2/P0-3/P1-4/P1-5 全部升级逻辑。"""
        # P0-1: still_broken 按提交去重追问与防刷屏上限
        notes_same_head = [
            {"body": "原人工问题"},
            {"body": "复核追问\n*此复核追问由 Codex / deepseek 代码审查自动生成*\n<!-- codex-followup:head=146392b9 -->"},
        ]
        can_same, _ = deliver_mod.should_post_still_broken_followup(
            notes_same_head, expected_head="146392b98eb9", prev_reviewed_head="34159191"
        )
        self.assertFalse(can_same)

        can_new, reason_new = deliver_mod.should_post_still_broken_followup(
            notes_same_head, expected_head="abcdef123456", prev_reviewed_head="146392b9"
        )
        self.assertTrue(can_new)
        self.assertEqual("new_head_followup", reason_new)

        # 兼容无 head 标记的历史追问：推了新 commit 且有不同前序基线时放行
        notes_legacy_auto = [
            {"body": "原人工问题"},
            {"body": "旧追问\n*此复核追问由 Codex / deepseek 代码审查自动生成*"},
        ]
        can_legacy_new, _ = deliver_mod.should_post_still_broken_followup(
            notes_legacy_auto, expected_head="abcdef123456", prev_reviewed_head="146392b9"
        )
        self.assertTrue(can_legacy_new)

        # 连续自动追问达上限 3 条时熔断防刷屏
        notes_capped = [
            {"body": "原问题"},
            {"body": "追问1 代码审查自动生成\n<!-- codex-followup:head=11111111 -->"},
            {"body": "追问2 代码审查自动生成\n<!-- codex-followup:head=22222222 -->"},
            {"body": "追问3 代码审查自动生成\n<!-- codex-followup:head=33333333 -->"},
        ]
        can_capped, _ = deliver_mod.should_post_still_broken_followup(
            notes_capped, expected_head="44444444", prev_reviewed_head="33333333"
        )
        self.assertFalse(can_capped)

        # P0-2: 他人发起 + 含本系统追问的未解决线程，accepted 后补发闭环确认（不重复发、纯他人讨论不插话）
        self.assertTrue(deliver_mod.should_post_external_thread_confirm(notes_same_head, "abcdef12"))
        notes_already_confirmed = notes_same_head + [
            {"body": "✅ 已修复\n*此复核确认由 Codex 代码审查自动生成*\n<!-- codex-followup-resolved:head=abcdef12 -->"}
        ]
        self.assertFalse(deliver_mod.should_post_external_thread_confirm(notes_already_confirmed, "abcdef12"))
        notes_pure_external = [{"body": "同事意见"}, {"body": "作者回复"}]
        self.assertFalse(deliver_mod.should_post_external_thread_confirm(notes_pure_external, "abcdef12"))

        # P0-3: extract_protected_discussion_files 保护同事未解决讨论和作者待核验讨论涉及的文件
        raw_discs = [
            {
                "id": "d-colleague-open",
                "notes": [
                    {
                        "id": 1, "system": False, "resolvable": True, "resolved": False,
                        "created_at": "2026-12-11T04:00:00Z", "author": {"name": "ReviewerB"},
                        "position": {"new_path": "src/ColleagueOpen.java", "new_line": 42},
                        "body": "这里异常处理不严谨",
                    }
                ],
            },
            {
                "id": "d-closed-clean",
                "notes": [
                    {
                        "id": 2, "system": False, "resolvable": True, "resolved": True,
                        "created_at": "2026-12-11T03:00:00Z", "author": {"name": "ReviewerB"},
                        "position": {"new_path": "src/AlreadyClosed.java", "new_line": 10},
                        "body": "小问题",
                    }
                ],
            },
        ]
        protected = mr_fast_context.extract_protected_discussion_files(raw_discs)
        self.assertEqual(["src/ColleagueOpen.java"], protected)

        # P1-4: review-bundle.md 48KB 内联阈值 + 直出禅道状态与人工忽略台账
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            sig_diff = td / "signal.diff"
            sig_content = "+line\n" * 5500  # ~33KB: 超过旧 24KB、低于新 48KB
            sig_diff.write_text(sig_content, encoding="utf-8")
            sig_idx = td / "signal-index.txt"
            sig_idx.write_text("1. src/A.java", encoding="utf-8")
            fake_ctx = {
                "project": "group/your-repo",
                "mr": {"iid": 44173, "title": "demo", "source_branch": "f", "target_branch": "dev", "diff_refs": {"head_sha": "a" * 40}},
                "requirement_prefetch": {"required": False, "ok": False, "status": "not_applicable"},
                "signal_diff": {"path": str(sig_diff), "bytes": sig_diff.stat().st_size, "index_path": str(sig_idx)},
                "discussions_digest": {},
            }
            bundle_res = mr_fast_context.export_review_bundle(fake_ctx, td)
            self.assertTrue(bundle_res["inline_diff_included"])
            bundle_txt = Path(bundle_res["path"]).read_text(encoding="utf-8")
            self.assertIn("禅道需求预采集", bundle_txt)
            self.assertIn("人工忽略台账命中", bundle_txt)

        # P1-4 & P1-5: PowerShell StrictMode 实跑动态推理档位与 result.json 落盘探测
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            self.skipTest("需要 PowerShell 7")
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            mr_dir = td / "mr-44173"
            mr_dir.mkdir(parents=True, exist_ok=True)
            (mr_dir / "mr-44173-result.json").write_text('{"iid":44173}', encoding="utf-8")
            ps_script = td / "test_p1.ps1"
            ps_script.write_text(
                rf"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{RUNNER_PATH}', [ref]$null, [ref]$null)
$dupFns = @($ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }}, $true) | Group-Object Name | Where-Object Count -gt 1)
if ($dupFns.Count -gt 0) {{ throw ("Duplicate functions in runner: " + (($dupFns | ForEach-Object {{ $_.Name }}) -join ', ')) }}
foreach ($name in @('Get-PrefetchField', 'Resolve-AdaptiveReasoningEffort', 'Resolve-FreshReviewReport', 'Test-FreshReviewOutputPresent')) {{
    $fn = $ast.Find({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name }}, $true)
    if ($null -eq $fn) {{ throw "Missing function: $name" }}
    . ([scriptblock]::Create($fn.Extent.Text))
}}
$supported = @{{ 'ccs-cch-ep/deepseek-v4.1-flash' = @('low','medium','high','max') }}
$small = @{{ '1' = @{{ prefetch_ok=$true; diff_unavailable_files=@(); files=3; added=80; removed=20; author_reply_followup=$false; followup_after_comments_resolved=$false; recheck_after_discussions_resolved=$false; master_sync_prev_head='' }} }}
$recheck = @{{ '2' = @{{ prefetch_ok=$true; diff_unavailable_files=@(); files=5; added=1191; removed=5; author_reply_followup=$false; followup_after_comments_resolved=$false; recheck_after_discussions_resolved=$false; master_sync_prev_head='34159191' }} }}
$large = @{{ '3' = @{{ prefetch_ok=$true; diff_unavailable_files=@(); files=12; added=1800; removed=200; author_reply_followup=$false; followup_after_comments_resolved=$false; recheck_after_discussions_resolved=$false; master_sync_prev_head='' }} }}
$rSmall = Resolve-AdaptiveReasoningEffort -ConfiguredEffort 'max' -Model 'ccs-cch-ep/deepseek-v4.1-flash' -Prefetch $small -SupportedEffortsByModel $supported
$rRecheck = Resolve-AdaptiveReasoningEffort -ConfiguredEffort 'max' -Model 'ccs-cch-ep/deepseek-v4.1-flash' -Prefetch $recheck -SupportedEffortsByModel $supported
$rLarge = Resolve-AdaptiveReasoningEffort -ConfiguredEffort 'max' -Model 'ccs-cch-ep/deepseek-v4.1-flash' -Prefetch $large -SupportedEffortsByModel $supported
$rKeep = Resolve-AdaptiveReasoningEffort -ConfiguredEffort 'medium' -Model 'ccs-cch-ep/deepseek-v4.1-flash' -Prefetch $small -SupportedEffortsByModel $supported
$freshDetected = Test-FreshReviewOutputPresent -Iid 44173 -ReviewRoot '{td}' -StartedAt ((Get-Date).AddMinutes(-1))
$staleDetected = Test-FreshReviewOutputPresent -Iid 44173 -ReviewRoot '{td}' -StartedAt ((Get-Date).AddMinutes(1))
[ordered]@{{
    small_eff = $rSmall.effort; small_adj = $rSmall.adjusted
    recheck_eff = $rRecheck.effort; recheck_adj = $rRecheck.adjusted
    large_eff = $rLarge.effort; large_adj = $rLarge.adjusted
    keep_eff = $rKeep.effort; keep_adj = $rKeep.adjusted
    fresh_ok = $freshDetected; stale_ok = $staleDetected
}} | ConvertTo-Json -Compress
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [pwsh, "-NoProfile", "-NonInteractive", "-File", str(ps_script)],
                capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            out = json.loads(proc.stdout.strip())
            self.assertEqual("high", out["small_eff"])
            self.assertTrue(out["small_adj"])
            self.assertEqual("high", out["recheck_eff"])
            self.assertTrue(out["recheck_adj"])
            self.assertEqual("max", out["large_eff"])
            self.assertFalse(out["large_adj"])
            self.assertEqual("medium", out["keep_eff"])
            self.assertFalse(out["keep_adj"])
            self.assertTrue(out["fresh_ok"])
            self.assertFalse(out["stale_ok"])


if __name__ == "__main__":
    unittest.main()
