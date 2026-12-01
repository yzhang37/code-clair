"""test_review_tasks.py 核对固定审核任务的状态、范围及现行整包交接，不调用付费模型。

目标 assessment 分批合并与发现引用保全不等于 D01 的累计发现处置；D01 仍未实现，相关 TODO 是未来验收要求。
"""

import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import review_tasks as tasks
from review_snapshot import freeze_snapshot


class FakeReviewer:
    def __init__(self, *, partial=False, issue=None, advisory=None, fail=False):
        self.partial, self.issue, self.advisory, self.fail = partial, issue, advisory, fail
        self.calls = 0

    def run(self, prompt, schema, stage_dir, **kwargs):
        """run() 主动重交保存及前序阶段的全部发现，为现行整包协议提供确定性回包。

        旧发现由替身合回本包且按 ID 去重，测试通过不能证明生产端已接受只交本批更新的 D01 协议。
        """
        self.calls += 1
        if self.fail:
            raise RuntimeError("Synthetic adapter disconnected")
        packet = json.loads(prompt.rsplit("\n", 1)[1])
        paths = packet["remaining_targets"][:1] if self.partial else packet["remaining_targets"]
        findings = [item for item in (self.issue, self.advisory) if item]
        # TODO: D01 实现后另用只交本批更新的替身验证历史状态沿用，保留本替身对现行全包协议的回归价值。
        findings.extend(item for item in packet["saved_stage_progress"]["findings"] if item not in findings)
        findings.extend(item for review in packet["prior_stage_reviews"] for item in review["findings"] if item not in findings)
        findings = list({item["id"]: item for item in findings}.values())
        return {"snapshot_id": packet["snapshot_id"], "status": "partial" if self.partial and len(packet["remaining_targets"]) > len(paths) else "issues" if findings else "clear",
            "covered_paths": paths, "findings": findings, "resolved": [], "unresolved_ids": [],
            "current_category": "logic" if findings else "", "summary": "Checked selected behavior and counterevidence.",
            "incomplete_reason": "", "assessments": [{"path": path,
                "status": "issues" if any(f["path"] == path for f in findings) else "clear",
                "reason": "Checked the selected implementation under the adopted rules."} for path in paths]}


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        for name in ("a.py", "b.py", "outside.py"):
            (self.repo / name).write_text("value = 1\n")
        self.snapshot = freeze_snapshot(self.repo, self.state, includes=["a.py", "b.py"])
        self.directory = self.state / "tasks" / "test"
        rule = "Avoid invalid values."
        self.request = {"snapshot_id": "test", "tree": self.snapshot.tree,
            "baseline_tree": None, "snapshot_root": str(self.snapshot.root),
            "repository": {"worktree_root": str(self.repo)},
            "rules": {"rules.md": {"text": rule}}, "responses": [], "config": {"reviewers": 2}}
        tasks.save(self.directory / "request.json", self.request)
        tasks.result_record(self.directory, self.request, "paused", "Ready")

    def tearDown(self):
        self.temp.cleanup()

    def issue(self, path="a.py"):
        return {"id": "invalid-value", "category": "logic", "title": "Invalid value", "path": path,
            "question": "Is the value valid?", "reason": "The selected value violates the explicit rule.",
            "code_quote": "value = 1", "rule_path": "rules.md", "rule_quote": "Avoid invalid values.",
            "origin_reason": "No reliable historical evidence.", "counterevidence": "Checked alternative interpretation.",
            "line": 1, "rule_line": 1, "baseline_line": 0, "origin": "uncertain"}

    def test_partial_replies_finish_all_stages_and_keep_checkpoints(self):
        # 这里只验证两目标 assessment 分批合并及已完成阶段复用，没有发现处置，不能作为 D01 台账验收。
        clients = []
        def factory(config):
            client = FakeReviewer(partial=True)
            clients.append(client)
            return client
        result = tasks.execute(self.directory, factory)
        self.assertEqual(result["status"], "clear")
        self.assertEqual(len(result["assessments"]), 2)
        self.assertEqual([c.calls for c in clients], [2, 2, 2, 2])
        again = tasks.execute(self.directory, factory)
        self.assertEqual(again["status"], "clear")
        self.assertEqual([c.calls for c in clients[4:]], [0, 0, 0, 0])

    def test_outside_association_reports_without_blocking(self):
        # TODO: D01 另测仅范围外发现尚未核实或存在同单元冲突时，保留完整未决说明及交付记录，仍不阻断本次必审范围。
        # 本例只证明已有证据的范围外 finding 被投影为 advisory，不能冒充尚未实现的未决／冲突矩阵通过。
        result = tasks.execute(self.directory, lambda config: FakeReviewer(advisory=self.issue("outside.py")))
        self.assertEqual(result["status"], "clear")
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["advisories"][0]["path"], "outside.py")

    def test_target_findings_complete_as_issues(self):
        result = tasks.execute(self.directory, lambda config: FakeReviewer(issue=self.issue()))
        self.assertEqual(result["status"], "issues")
        self.assertTrue(result["findings"])
        self.assertTrue(all(item["path"] == "a.py" for item in result["findings"]))

    def test_live_work_changes_do_not_invalidate_fixed_review(self):
        (self.repo / "a.py").write_text("value = 200\n")
        result = tasks.execute(self.directory, lambda config: FakeReviewer(issue=self.issue()))
        self.assertEqual(result["status"], "issues")
        self.assertEqual(self.snapshot.read("a.py")["text"], "value = 1\n")

    def test_real_fault_is_interrupted_and_resume_reuses_checkpoint(self):
        result = tasks.execute(self.directory, lambda config: FakeReviewer(fail=True))
        self.assertEqual(result["status"], "interrupted")
        self.assertIn("disconnected", result["summary"])
        result = tasks.execute(self.directory, lambda config: FakeReviewer())
        self.assertEqual(result["status"], "clear")

    def test_pause_stops_at_checkpoint_and_resume_keeps_same_tree(self):
        (self.directory / "pause.request").touch()
        result = tasks.execute(self.directory, lambda config: FakeReviewer())
        self.assertEqual(result["status"], "paused")
        (self.directory / "pause.request").unlink()
        result = tasks.execute(self.directory, lambda config: FakeReviewer())
        self.assertEqual(result["tree"], self.snapshot.tree)
        self.assertEqual(result["status"], "clear")

    def test_forged_quote_is_not_accepted(self):
        issue = self.issue()
        issue["code_quote"] = "forged source"
        result = tasks.execute(self.directory, lambda config: FakeReviewer(issue=issue))
        self.assertEqual(result["status"], "interrupted")
        self.assertIn("a.py", result["summary"])

    def test_readable_source_cannot_be_silently_skipped(self):
        packet = FakeReviewer().run(tasks.make_prompt(self.request, self.snapshot, "reviewer", ["a.py"], [],
            {"findings": []}), {}, self.directory)
        packet["assessments"][0]["status"] = "not_reviewable"
        with self.assertRaisesRegex(Exception, "semantic assessment"):
            tasks.validate_reply(packet, self.request, self.snapshot, tasks.LazySources(self.snapshot))

    def test_wrong_version_is_not_accepted(self):
        packet = FakeReviewer().run(tasks.make_prompt(self.request, self.snapshot, "reviewer", ["a.py"], [],
            {"findings": []}), {}, self.directory)
        packet["snapshot_id"] = "different-version"
        with self.assertRaises(Exception):
            tasks.validate_reply(packet, self.request, self.snapshot, tasks.LazySources(self.snapshot))

    def test_line_scope_does_not_promote_outside_line_finding(self):
        self.snapshot.line_ranges = {"a.py": [[2, 2]]}
        self.assertFalse(tasks.in_scope(self.snapshot, self.issue()))

    def test_empty_scope_is_not_an_approval(self):
        self.snapshot.target_paths = []
        self.snapshot.save()
        result = tasks.execute(self.directory, lambda config: FakeReviewer())
        self.assertEqual(result["status"], "not_run")

    def test_kernel_lock_detects_worker_not_stale_pid(self):
        self.assertFalse(tasks.worker_alive(self.directory))
        with tasks.task_lock(self.directory / "worker.lock"):
            self.assertTrue(tasks.worker_alive(self.directory))
        self.assertFalse(tasks.worker_alive(self.directory))

    def test_wait_timeout_returns_while_actual_worker_continues(self):
        code = """import fcntl,json,pathlib,sys,time
p=pathlib.Path(sys.argv[1]); f=(p/'worker.lock').open('a'); fcntl.flock(f,fcntl.LOCK_EX)
time.sleep(0.6)
r=json.loads((p/'result.json').read_text()); r['status']='clear'
(p/'result.json').write_text(json.dumps(r))
"""
        actual = subprocess.Popen
        children = []
        def spawn(*args, **kwargs):
            child = actual([os.sys.executable, "-c", code, str(self.directory)], **kwargs)
            children.append(child)
            return child
        with patch.object(tasks.subprocess, "Popen", side_effect=spawn):
            tasks.launch(self.directory, 0.01)
        self.assertTrue(tasks.worker_alive(self.directory))
        self.assertEqual(tasks.load(self.directory / "result.json")["status"], "running")
        children[0].wait(timeout=5)
        self.assertEqual(tasks.load(self.directory / "result.json")["status"], "clear")

    def test_cross_cannot_drop_previous_findings(self):
        # 当前整包协议将本包漏旧 ID 视为漏交；本例保留这个现状，不证明生产端已经维护 D01 的累计去向。
        # TODO: D01 另测本批缺席但累计台账仍有记录可接收，最终台账真的没有有效去向仍不得收口。
        class Dropping(FakeReviewer):
            def run(inner, *args, **kwargs):
                result = super(Dropping, inner).run(*args, **kwargs)
                result["findings"] = []
                for item in result["assessments"]:
                    item["status"] = "clear"
                return result
        calls = [0]
        def factory(config):
            calls[0] += 1
            return FakeReviewer(issue=self.issue()) if calls[0] <= 2 else Dropping()
        result = tasks.execute(self.directory, factory)
        self.assertEqual(result["status"], "interrupted")
        self.assertTrue(result["summary"].startswith("Incomplete:"))

    def test_unresolved_id_without_retained_evidence_cannot_clear(self):
        # 凭空 ID 没有已接受的历史证据；D01 沿用旧证据的设计不授权放过本例的悬空引用。
        class Dangling(FakeReviewer):
            def run(inner, *args, **kwargs):
                result = super(Dangling, inner).run(*args, **kwargs)
                result["unresolved_ids"] = ["no-evidence"]
                return result
        self.assertEqual(tasks.execute(self.directory, lambda config: Dangling())["status"], "interrupted")

    def test_revised_assessment_replaces_old_conclusion(self):
        # 目标 assessment 的合法修订与同阶段同执行单元 finding 的反向有效结论不是同一状态转换。
        # TODO: D01 冲突验收按稳定 finding 身份另测，不能禁止本例已有的目标状态修订或正常跨阶段反证。
        old = {"assessments": [{"path": "a.py", "status": "issues", "reason": "Old issue."}]}
        reply = {"status": "clear", "findings": [], "assessments": [
            {"path": "a.py", "status": "clear", "reason": "Counterevidence resolved it."},
            {"path": "b.py", "status": "clear", "reason": "Reviewed."}]}
        result = tasks.aggregate_assessments(old, reply, self.snapshot)
        self.assertEqual({item["path"]: item["status"] for item in result}, {"a.py": "clear", "b.py": "clear"})
        reply["assessments"].pop(0)
        with self.assertRaisesRegex(Exception, "Revise"):
            tasks.aggregate_assessments(old, reply, self.snapshot)

    def test_partial_all_paths_is_not_terminal_without_stage_conclusion(self):
        class NotFinished(FakeReviewer):
            def run(inner, *args, **kwargs):
                result = super(NotFinished, inner).run(*args, **kwargs)
                result["status"] = "partial"
                result["incomplete_reason"] = "Further judgment is required."
                return result
        self.assertEqual(tasks.execute(self.directory, lambda config: NotFinished())["status"], "interrupted")

    def test_progress_rationales_do_not_overflow_later_prompts(self):
        rows = [{"path": f"file{i}.py", "status": "clear", "reason": "x" * 2000} for i in range(1565)]
        progress = {"assessments": rows, "findings": [], "resolved": [], "unresolved_ids": []}
        prompt = tasks.make_prompt(self.request, self.snapshot, "cross", [], [progress, progress], progress)
        self.assertLess(len(prompt), 200_000)

    def test_preexisting_origin_without_old_quote_becomes_uncertain(self):
        issue = self.issue()
        issue.update(origin="pre_existing", baseline_line=1)
        result = tasks.execute(self.directory, lambda config: FakeReviewer(issue=copy.deepcopy(issue)))
        self.assertEqual(result["status"], "issues")
        self.assertTrue(all(item["origin"] == "uncertain" for item in result["findings"]))

    def test_associated_assessments_do_not_reject_valid_target_conclusions(self):
        class WithContext(FakeReviewer):
            def run(inner, *args, **kwargs):
                result = super(WithContext, inner).run(*args, **kwargs)
                result["assessments"].append({"path": "outside.py", "status": "clear",
                    "reason": "Associated context only, not a required review target."})
                result["covered_paths"].append("outside.py")
                return result
        result = tasks.execute(self.directory, lambda config: WithContext())
        self.assertEqual(result["status"], "clear")
        self.assertEqual({item["path"] for item in result["assessments"]}, {"a.py", "b.py"})

    def test_accounting_failure_retains_new_verified_finding_for_resume(self):
        # 新发现先通过引用后被保全，后包仍因整包漏旧 ID 拒收；保全不是语义成立，也不是本批结论已接受。
        outer = self
        class OmittedPrior(FakeReviewer):
            def run(inner, *args, **kwargs):
                result = super(OmittedPrior, inner).run(*args, **kwargs)
                path = "a.py" if inner.calls == 1 else "b.py"
                issue = outer.issue(path)
                issue["id"] = "first" if inner.calls == 1 else "new-second"
                result.update(status="partial", covered_paths=[path], findings=[issue], current_category="logic",
                    assessments=[{"path": path, "status": "issues", "reason": "Verified this selected source."}])
                return result
        with self.assertRaises(Exception):
            tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], OmittedPrior())
        saved = tasks.load(self.directory / "stages/reviewer-1.json")
        self.assertEqual({item["id"] for item in saved["findings"]}, {"reviewer-1:first", "reviewer-1:new-second"})
        visible = tasks.load(self.directory / "result.json")["partial_findings"]
        self.assertEqual(len(visible), 2)

    def test_terminal_reply_cannot_discard_its_declared_essential_gap(self):
        class EssentialGap(FakeReviewer):
            def run(inner, *args, **kwargs):
                result = super(EssentialGap, inner).run(*args, **kwargs)
                result.update(status="issues", incomplete_reason="Essential source context has not been reviewed.")
                return result
        self.assertEqual(tasks.execute(self.directory, lambda config: EssentialGap())["status"], "interrupted")

    def test_aggregate_failure_retains_new_verified_finding(self):
        # 此处的 Contradiction 指目标聚合不一致；它未验证 D01 同一 finding 的相反有效结论冻结。
        # TODO: D01 另测无效新包不覆盖旧有效结论，并把引用保全、有效处置与语义冲突三种状态分开验收。
        outer = self
        class Contradiction(FakeReviewer):
            def run(inner, *args, **kwargs):
                result = super(Contradiction, inner).run(*args, **kwargs)
                path = "a.py" if inner.calls == 1 else "b.py"
                issue = outer.issue(path)
                issue["id"] = path
                result.update(status="partial" if inner.calls == 1 else "issues", covered_paths=[path], findings=[issue],
                    current_category="logic", assessments=[{"path": path, "status": "issues", "reason": "Verified source evidence."}])
                return result
        with self.assertRaises(Exception):
            tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], Contradiction())
        result = tasks.load(self.directory / "stages/reviewer-1.json")
        self.assertEqual({item["path"] for item in result["findings"]}, {"a.py", "b.py"})
        self.assertFalse(result["complete"])

    def test_only_binary_targets_do_not_claim_code_approval_or_call_agent(self):
        (self.repo / "image.bmp").write_bytes(b"BM\0binary")
        snapshot = freeze_snapshot(self.repo, self.state, includes=["image.bmp"])
        self.request.update(tree=snapshot.tree, snapshot_root=str(snapshot.root))
        tasks.save(self.directory / "request.json", self.request)
        def unexpected(config):
            self.fail("Binary-only selection must not start a semantic code reviewer")
        result = tasks.execute(self.directory, unexpected)
        self.assertEqual(result["status"], "not_run")
        self.assertEqual(result["limitations"][0]["path"], "image.bmp")

    def test_format_feedback_names_missing_fields_and_exact_rule_line(self):
        issue = self.issue()
        del issue["baseline_line"]
        issue["rule_quote"] = " Avoid invalid values."
        text = tasks.correction_feedback({"findings": [issue]}, ["findings/0: baseline_line is required"],
            self.request, tasks.LazySources(self.snapshot))
        self.assertIn("baseline_line", text)
        self.assertIn("rules.md:1", text)
        self.assertIn('"Avoid invalid values."', text)

    def test_feedback_category_preview_only_offers_complete_retained_identifiers(self):
        """test_feedback_category_preview_only_offers_complete_retained_identifiers() 核对混合、全超长及超出条数预算的类别提示，不让显示裁剪制造新标识。"""
        for categories in (["logic", "category-" + "x" * 161], ["x" * 170],
                           [f"category-{index}" for index in range(40)], ["  logic  ", ""]):
            with self.subTest(categories=len(categories), longest=max(map(len, categories))):
                candidate = {"findings": [{**self.issue(), "id": str(index), "category": value}
                                          for index, value in enumerate(categories)]}
                before = copy.deepcopy(candidate)
                text = tasks.correction_feedback(candidate, ["current_category does not match"],
                                                self.request, tasks.LazySources(self.snapshot))
                shown = []
                for line in text.splitlines():
                    if line.startswith(("Retained category identifiers", "current_category must exactly equal one retained category identifier:")):
                        shown.extend(json.loads(line.split(": ", 1)[1]))
                retained = {value for value in categories if value.strip()}
                for value in shown:
                    self.assertIn(value, retained)
                self.assertLessEqual(len(shown), 32)
                if len(shown) < len(retained):
                    self.assertIn("omitted", text)
                    self.assertIn("full category", text)
                self.assertEqual(candidate, before)

    def test_feedback_preview_budget_does_not_reject_a_valid_long_category(self):
        """test_feedback_preview_budget_does_not_reject_a_valid_long_category() 保持类别核验与显示预算分离，完整长标识仍是有效回包的一部分。"""
        issue = self.issue()
        issue["category"] = "category-" + "x" * 161
        prompt = tasks.make_prompt(self.request, self.snapshot, "reviewer", self.snapshot.target_paths, [], {})
        answer = FakeReviewer(issue=issue).run(prompt, None, None)
        answer["current_category"] = issue["category"]
        result = tasks.validate_reply(answer, self.request, self.snapshot, tasks.LazySources(self.snapshot))
        self.assertEqual(result["current_category"], issue["category"])
        text = tasks.correction_feedback(answer, ["A field needs correction"], self.request,
                                         tasks.LazySources(self.snapshot))
        self.assertIn("omitted", text)
        self.assertEqual(answer["findings"][0]["category"], issue["category"])

    def test_feedback_marks_truncated_code_and_rule_excerpts_at_the_display_boundary(self):
        """test_feedback_marks_truncated_code_and_rule_excerpts_at_the_display_boundary() 用真实冻结长行核对两类摘录的截断标记，不将展示片段当成整行。"""
        for length in (1600, 1601):
            with self.subTest(length=length):
                code_line, rule_line = "x" * length, "r" * length
                (self.repo / "a.py").write_text(code_line + "\n")
                snapshot = freeze_snapshot(self.repo, self.root / f"excerpt-state-{length}", includes=["a.py"])
                request = {**self.request, "rules": {"rules.md": {"text": rule_line}}}
                issue = {**self.issue(), "code_quote": "Wrong code quotation", "rule_quote": "Wrong rule quotation"}
                candidate = {"findings": [issue]}
                before = copy.deepcopy((candidate, request))
                text = tasks.correction_feedback(candidate, ["Quotation differs from frozen text"], request,
                                                tasks.LazySources(snapshot))
                self.assertIn("a.py:1", text)
                self.assertIn("rules.md:1", text)
                self.assertIn(json.dumps(code_line[:1600]), text)
                self.assertIn(json.dumps(rule_line[:1600]), text)
                self.assertEqual(text.count("excerpt truncated"), 2 if length > 1600 else 0)
                if length > 1600:
                    self.assertIn("re-read the full frozen line", text)
                self.assertEqual((candidate, request), before)

    def test_feedback_preserves_primary_errors_without_inventing_source_for_invalid_locations(self):
        """test_feedback_preserves_primary_errors_without_inventing_source_for_invalid_locations() 坏结构或无效位置只保留已有错误，不猜另一行原文填补提示。"""
        invalid_issues = [None, {}, {**self.issue(), "line": True}, {**self.issue(), "line": "1"},
                          {**self.issue(), "path": "missing.py"}, {**self.issue(), "line": 0},
                          {**self.issue(), "line": 2}, {**self.issue(), "code_quote": None, "rule_quote": None}]
        candidates = [None, [], {}, {"findings": None}, {"findings": invalid_issues}]
        for candidate in candidates:
            with self.subTest(candidate_type=type(candidate).__name__):
                before = copy.deepcopy(candidate)
                text = tasks.correction_feedback(candidate, ["findings/0: invalid source location"],
                                                self.request, tasks.LazySources(self.snapshot))
                self.assertIn("findings/0: invalid source location", text)
                self.assertNotIn("use an exact substring of the original", text)
                self.assertEqual(candidate, before)

    def test_mixed_binary_cannot_be_mislabeled_as_text_clear(self):
        (self.repo / "image.bmp").write_bytes(b"BM\0binary")
        snapshot = freeze_snapshot(self.repo, self.state)
        self.request.update(tree=snapshot.tree, snapshot_root=str(snapshot.root))
        tasks.save(self.directory / "request.json", self.request)
        result = tasks.execute(self.directory, lambda config: FakeReviewer())
        self.assertEqual(result["status"], "clear")
        self.assertIn("image.bmp", {item["path"] for item in result["limitations"]})
        self.assertEqual(next(item for item in result["assessments"] if item["path"] == "image.bmp")["status"], "not_reviewable")

    def test_direct_hook_does_not_inherit_make_scope_after_sidecar_removal(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        result = subprocess.run([os.sys.executable, str(Path(tasks.__file__).with_name("review.py")),
            "hook", "pre-commit", "--repo", str(self.repo)], capture_output=True, text=True,
            env={**os.environ, "CLARITY_REVIEW_ARGS": "--include an-old-make-scope.py --target old-ref"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_same_session_feedback_identifies_omitted_prior_ids(self):
        # 当前反馈定位漏项后由替身重交全包收口；这仍是现行协议，不是只交本批更新的验收。
        # TODO: D01 另测同结论重交明确指出已做项与剩余范围，纯缺席沿用旧状态，纯重复不算新完成。
        outer = self
        seen = []
        prior = [{"findings": [self.issue()], "assessments": []}]
        class Repair(FakeReviewer):
            def run(inner, prompt, schema, stage_dir, **kwargs):
                output = super(Repair, inner).run(prompt, schema, stage_dir, **kwargs)
                bad = copy.deepcopy(output)
                bad.update(status="clear", findings=[], current_category="")
                for item in bad["assessments"]:
                    item["status"] = "clear"
                message = kwargs["reply_feedback"](json.dumps(bad))
                seen.append(message)
                return output
        result = tasks.run_stage(self.directory, self.request, self.snapshot, "cross", "cross", prior, Repair())
        self.assertTrue(result["complete"])
        self.assertIn("invalid-value", seen[0])


if __name__ == "__main__":
    unittest.main()
