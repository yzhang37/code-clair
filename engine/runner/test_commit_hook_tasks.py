"""test_commit_hook_tasks.py 核验异步任务成功启动不被提交入口当作审核通过。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


HOOK = Path(__file__).with_name("commit-msg")


class CommitHookTaskTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("git"):
            self.skipTest("git is unavailable")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.repo = Path(self.temporary.name)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.state = self.repo / ".git/clarity"
        runner = self.state / "engine/runner/review.py"
        runner.parent.mkdir(parents=True)
        runner.write_text(
            "import json, os, pathlib, sys\n"
            "repo = pathlib.Path.cwd()\n"
            "fixture = json.loads((repo / 'fixture.json').read_text())\n"
            "(repo / 'argv.json').write_text(json.dumps(sys.argv[1:]))\n"
            "(repo / 'inherited-options.json').write_text(json.dumps(os.environ.get('CLARITY_REVIEW_ARGS')))\n"
            "directory = repo / '.git/clarity/runs/this-task'\n"
            "directory.mkdir(parents=True, exist_ok=True)\n"
            "result = {'status': fixture['status'], 'snapshot_id': 'fixed-A',\n"
            " 'summary': 'The same fixed task is still in progress.',\n"
            " 'incomplete_reason': fixture.get('incomplete_reason', ''), 'current_category': '', 'target_repository': {},\n"
            " 'findings': fixture.get('findings', []), 'partial_findings': fixture.get('partial_findings', []),\n"
            " 'advisories': fixture.get('advisories', []), 'finding_ledgers': fixture.get('finding_ledgers', {}),\n"
            " 'advisory_states': fixture.get('advisory_states', {})}\n"
            "if fixture.get('report', True):\n"
            " (directory / 'result.json').write_text(json.dumps(result))\n"
            "print('CLARITY_REPORT_DIR=' + str(directory))\n"
            "if fixture.get('marker', True):\n"
            " print('CLARITY_STATUS=' + fixture['status'])\n"
            "sys.exit(fixture.get('exit', 0))\n"
        )
        project_runner = self.repo / ".clarity/engine/runner/review.py"
        project_runner.parent.mkdir(parents=True)
        project_runner.write_text("# Installer-owned program is present.\n")
        (self.state / "config.json").write_text(json.dumps({"sidecar_project": str(self.repo)}))
        self.message = self.repo / "message.txt"

    def invoke(self, status, *, note=None, exit_code=0, marker=True, report=True, findings=None, partial_findings=None, advisories=None, inherited_options=None, incomplete_reason="", finding_ledgers=None, advisory_states=None):
        (self.repo / "fixture.json").write_text(json.dumps({
            "status": status, "exit": exit_code, "marker": marker, "report": report,
            "findings": findings or [],
            "partial_findings": partial_findings or [],
            "advisories": advisories or [],
            "incomplete_reason": incomplete_reason,
            "finding_ledgers": finding_ledgers or {},
            "advisory_states": advisory_states or {},
        }))
        self.message.write_text("Business change\n" + ("\nReview-Bypass: " + note + "\n" if note else ""))
        environment = {**os.environ, "CLARITY_LANG": "en"}
        if inherited_options is not None:
            environment["CLARITY_REVIEW_ARGS"] = inherited_options
        return subprocess.run(["sh", str(HOOK), str(self.message)], cwd=self.repo,
                              env=environment, text=True, capture_output=True)

    def test_only_successful_clear_can_use_the_ordinary_commit_path(self):
        cases = [("clear", 0, True, 0), ("clear", 1, True, 1),
                 ("clear", 0, False, 2), ("running", 0, True, 2),
                 ("paused", 0, True, 2), ("interrupted", 0, True, 2),
                 ("not_run", 0, True, 2), ("issues", 0, True, 2),
                 ("needs_attention", 0, True, 2), ("needs_attention", 1, True, 1)]
        for status, exit_code, marker, expected in cases:
            with self.subTest(status=status, exit_code=exit_code, marker=marker):
                result = self.invoke(status, exit_code=exit_code, marker=marker)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                arguments = json.loads((self.repo / "argv.json").read_text())
                self.assertEqual(arguments[:7], ["review", "--target", "index", "--scope", "changes", "--wait", "600"])
                self.assertEqual(self.message.read_text(), "Business change\n")

    def test_frozen_conflict_blocks_without_misreporting_an_interruption(self):
        """test_frozen_conflict_blocks_without_misreporting_an_interruption() 区分正常缺口交付和可恢复的执行故障。"""
        result = self.invoke("needs_attention", exit_code=1)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Review stopped with frozen conflicting conclusions", result.stderr)
        self.assertIn("This is not a pass.", result.stderr)
        self.assertNotIn("its saved task can be inspected or continued", result.stderr)
        self.assertEqual(self.message.read_text(), "Business change\n")

    def test_bypass_records_attention_gap_and_points_to_full_frozen_deliveries(self):
        """test_bypass_records_attention_gap_and_points_to_full_frozen_deliveries() 保留人的单次决定与原始证据，避免把冲突记作确认 Bug。

        提交说明只携带缺口摘要和完整结构化记录的位置，原始交付留在该文件；长消息不会再次膨胀提交说明。
        """
        issue = {"id": "reviewer-1:conflict", "path": "source.py", "line": 8,
                 "origin": "uncertain", "title": "Conflicting retained conclusion",
                 "reason": "The accepted conclusions disagree.", "origin_reason": "Fixed review A."}
        ledger = {"reviewer-1": {"messages": {
            "first": {"raw_text": "ORIGINAL_FIRST_DELIVERY " + "x" * 16000},
            "opposite": {"raw_text": "ORIGINAL_OPPOSITE_DELIVERY " + "y" * 16000}},
            "entries": {issue["id"]: {"status": "conflict", "history": ["first", "opposite"]}}}}
        gap = "source.py:8 has frozen conflicting conclusions; other selected work has stopped normally."
        result = self.invoke("needs_attention", exit_code=1, note="Keep the recorded gap for this one commit.",
                             findings=[issue], incomplete_reason=gap, finding_ledgers=ledger)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        recorded = self.message.read_text()
        report = self.state / "runs/this-task/result.json"
        self.assertIn("Review status: needs_attention", recorded)
        self.assertIn("Review needs attention: " + gap, recorded)
        self.assertIn("retained findings may include unverified conclusions", recorded)
        self.assertIn("Retained findings (including unverified records): 1", recorded)
        self.assertIn("Full review and conflict records: " + str(report.resolve()), recorded)
        self.assertNotIn("ORIGINAL_FIRST_DELIVERY", recorded)
        self.assertNotIn("ORIGINAL_OPPOSITE_DELIVERY", recorded)
        self.assertNotIn("confirmed bug", recorded.lower())
        self.assertEqual(json.loads(report.read_text())["finding_ledgers"], ledger)
        self.assertIn("review results below did not become a pass", recorded)

    def test_explicit_bypass_records_pending_status_and_saved_findings(self):
        findings = [{"path": "source.py", "line": 4, "origin": "uncertain", "title": "Saved finding",
                     "reason": "Evidence remains available.", "origin_reason": "Frozen source A."}]
        result = self.invoke("running", note="Keep this task and make this one commit.", findings=findings)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        recorded = self.message.read_text()
        self.assertIn("Review status: running", recorded)
        self.assertIn("The same fixed task is still in progress.", recorded)
        self.assertIn("source.py:4", recorded)
        self.assertIn("review results below did not become a pass", recorded)
        self.assertIn("Review-Result-End", recorded)

    def test_bypass_keeps_raw_pending_evidence_when_report_is_not_readable(self):
        result = self.invoke("interrupted", note="Preserve the interruption and commit.", report=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        recorded = self.message.read_text()
        self.assertIn("no readable structured report", recorded)
        self.assertIn("CLARITY_STATUS=interrupted", recorded)
        self.assertIn("Review-Result-End", recorded)

    def test_bypass_preserves_partial_candidates_as_pending_when_final_findings_are_empty(self):
        candidate = {"id": "reviewer-1:pending", "path": "source.py", "line": 8, "origin": "uncertain",
                     "title": "Candidate needs counterevidence", "reason": "First review evidence.",
                     "origin_reason": "Fixed review A."}
        result = self.invoke("interrupted", note="Record the interrupted review and commit.",
                             exit_code=2, partial_findings=[candidate, candidate])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        recorded = self.message.read_text()
        self.assertIn("Review status: interrupted", recorded)
        self.assertIn("Partial findings (verification pending): 1", recorded)
        self.assertIn("source.py:8 [verification pending] [uncertain] Candidate needs counterevidence", recorded)
        self.assertNotIn("Findings: 0", recorded)
        self.assertEqual(recorded.count("Candidate needs counterevidence"), 1)

    def test_a_previous_generated_bypass_note_does_not_authorize_this_commit(self):
        self.invoke("running")
        self.message.write_text("Business change\n\nReview-Result-Begin\n"
                                "Review-Bypass: An old instruction only.\nReview-Result-End\n")
        result = subprocess.run(["sh", str(HOOK), str(self.message)], cwd=self.repo,
                                env={**os.environ, "CLARITY_LANG": "en"}, text=True, capture_output=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_bypass_keeps_advisories_separate_and_advisories_do_not_block_clear(self):
        advisory = {"path": "related.py", "line": 12, "origin": "pre_existing", "title": "Related observation",
                    "reason": "This file is not a blocking target.", "origin_reason": "Frozen context A."}
        finding = {"path": "source.py", "line": 4, "origin": "introduced", "title": "Target finding",
                   "reason": "Target evidence.", "origin_reason": "New source A."}
        result = self.invoke("issues", exit_code=1, note="Keep all observations for this one commit.",
                             findings=[finding], advisories=[advisory])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        recorded = self.message.read_text()
        self.assertIn("Advisories (outside target, non-blocking): 1", recorded)
        self.assertIn("related.py:12 [advisory: outside target] [pre_existing] Related observation", recorded)
        self.assertIn("source.py:4 [introduced] Target finding", recorded)
        result = self.invoke("clear", advisories=[advisory])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.message.read_text(), "Business change\n")

    def test_bypass_marks_outside_pending_or_conflicting_advisories_unverified(self):
        """test_bypass_marks_outside_pending_or_conflicting_advisories_unverified() 提交附录也不能把范围外未决说成确认缺陷。"""
        advisory = {"id": "outside", "path": "related.py", "line": 12, "origin": "uncertain",
                    "title": "Unverified related observation", "reason": "Investigation remains open.",
                    "origin_reason": "Frozen context A."}
        for state in ("pending", "conflict"):
            with self.subTest(state=state):
                result = self.invoke("needs_attention", exit_code=1, note="Preserve the actual unresolved result.",
                                     advisories=[advisory], advisory_states={"outside": state})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("advisory: outside target; verification pending", self.message.read_text())

    def test_commit_does_not_inherit_a_previous_make_scope(self):
        result = self.invoke("clear", inherited_options="--include other.py --target HEAD")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(json.loads((self.repo / "inherited-options.json").read_text()))
        arguments = json.loads((self.repo / "argv.json").read_text())
        self.assertEqual(arguments[:7], ["review", "--target", "index", "--scope", "changes", "--wait", "600"])


if __name__ == "__main__":
    unittest.main()
