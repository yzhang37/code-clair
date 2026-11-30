"""test_review_task_cli.py 用公开 CLI、真实 Git 与离线 ACP 核对固定版本任务。"""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from install import engine_digest, engine_sources


AVAILABLE = all(importlib.util.find_spec(name) is not None for name in ("acp", "jsonschema", "mcp"))
RULE = "Do not leave BLOCK tokens in reviewed code."
ADAPTER = r'''
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from review_context import ContextStore

control_path, runner, capture = map(Path, sys.argv[1:4])
session = "offline-source-review-" + str(os.getpid())
cwd = None
packet = None

def send(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)

def reply(identifier, result):
    send({"jsonrpc": "2.0", "id": identifier, "result": result})

for raw in sys.stdin:
    message = json.loads(raw)
    method, identifier = message.get("method"), message.get("id")
    if method == "initialize":
        reply(identifier, {"protocolVersion": 1, "agentCapabilities": {}})
    elif method == "session/new":
        cwd = Path(message["params"]["cwd"])
        reply(identifier, {"sessionId": session})
    elif method == "session/prompt":
        request = message["params"]["prompt"][0]["text"]
        stage = request.splitlines()[0].removeprefix("Review stage: ")
        if request.rsplit("\n", 1)[-1].startswith("{"):
            packet = json.loads(request.rsplit("\n", 1)[-1])
        control = json.loads(control_path.read_text())
        with capture.open("a") as stream:
            stream.write(json.dumps({"stage": stage, "pid": os.getpid(), "cwd": str(cwd),
                "request_chars": len(request), "targets": packet["required_targets"],
                "responses": packet["human_responses"],
                "updated_runtime": "POST_UPDATE_RUNTIME_MARKER" in request}) + "\n")
        time.sleep(control.get("delay", 0))
        if control.get("fail_once"):
            try:
                descriptor = os.open(str(control_path) + ".failed", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
                send({"jsonrpc": "2.0", "id": identifier, "error": {
                    "code": -32000, "message": "Synthetic offline adapter interruption"}})
                continue
        store = ContextStore(cwd)
        inventory = store.list_files()
        prior = [*packet["saved_stage_progress"]["findings"],
                 *(item for review in packet["prior_stage_reviews"] for item in review["findings"])]
        findings = {item["id"]: item for item in prior}
        selected = packet["remaining_targets"][:1] if control.get("partial") else packet["remaining_targets"]
        investigate = [*selected, *control.get("associated", [])]
        unreadable = {}
        resolved = []
        for path in dict.fromkeys(investigate):
            version = "current" if path in store.files["current"] else "baseline"
            ranges = store.files[version][path].get("line_ranges")
            cursor = {"start_line": ranges[0][0] if ranges else 1, "start_column": 1}
            while cursor is not None:
                page = store.read_file(path, version, **cursor)
                if page.get("readable") is False:
                    unreadable[path] = page["reason"]
                    break
                for offset, line in enumerate(page["text"].splitlines()):
                    number = page["start_line"] + offset
                    if "BLOCK" not in line or any(item["path"] == path and item["line"] == number
                                                   for item in findings.values()):
                        continue
                    category = "second-markers" if "BLOCK_SECOND" in line else "markers"
                    issue = {"id": path + ":" + str(number), "category": category,
                        "title": "Forbidden marker retained", "path": path, "line": number,
                        "question": "Why is this explicit marker retained?", "reason": "The selected line retains a forbidden BLOCK marker.",
                        "code_quote": line, "rule_path": "rules.md", "rule_line": 1,
                        "rule_quote": "Do not leave BLOCK tokens in reviewed code.", "origin": "uncertain",
                        "baseline_line": 0, "origin_reason": "Historical causality has not been established.",
                        "counterevidence": "Read the frozen selected source; no marker exemption is in the rule."}
                    findings[issue["id"]] = issue
                cursor = page["next"]
        if control.get("misattributed_dependency"):
            if stage.startswith("reviewer-"):
                issue = next(item for item in findings.values() if item["path"] == "other.py").copy()
                issue.update(id="incorrect-import-attribution", path="app.py", line=1,
                    code_quote=store.read_file("app.py")["text"].splitlines()[0],
                    reason="The dependency contains a BLOCK token, so this initial review wrongly attributes it to the import.",
                    counterevidence="This is the initial candidate; whether the import itself violates the literal rule needs counterevidence.")
                findings = {issue["id"]: issue}
            else:
                for finding_id, item in list(findings.items()):
                    if item["path"] == "app.py":
                        resolved.append({"id": finding_id, "reason":
                            "The rule forbids actual BLOCK tokens. The quoted import/call has none; only other.py contains the marker. "
                            "Its own defect must remain an outside-target advisory, not an app.py blocker."})
                        del findings[finding_id]
        def blocking(item, path):
            ranges = packet["line_ranges"].get(path)
            return item["path"] == path and (not ranges or any(start <= item["line"] <= end for start, end in ranges))
        assessments = [{"path": path,
            "status": "not_reviewable" if path in unreadable else "issues" if any(blocking(item, path) for item in findings.values()) else "clear",
            "reason": unreadable.get(path, "Checked actual frozen source against the explicit marker rule.")}
            for path in selected]
        if control.get("associated_assessments"):
            for path in control.get("associated", []):
                if path not in selected:
                    assessments.append({"path": path,
                        "status": "issues" if any(item["path"] == path for item in findings.values()) else "clear",
                        "reason": "Associated context conclusion; this path is outside required review targets."})
        partial = len(selected) < len(packet["remaining_targets"])
        output = {"snapshot_id": packet["snapshot_id"], "status": "partial" if partial else "issues" if findings else "clear",
            "covered_paths": [item["path"] for item in assessments], "findings": list(findings.values()), "resolved": resolved, "unresolved_ids": [],
            "current_category": next(iter(findings.values()))["category"] if findings else "",
            "summary": "Offline ACP checked frozen source under the supplied marker rule.",
            "incomplete_reason": "More selected targets remain." if partial else "", "assessments": assessments}
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session,
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": json.dumps(output)}}}})
        reply(identifier, {"stopReason": "end_turn"})
'''


@unittest.skipUnless(AVAILABLE and shutil.which("git"), "Existing ACP/MCP dependencies and Git are required")
class PublicTaskCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = tempfile.TemporaryDirectory(prefix="clarity-public-cli-runtime-")
        cls.engine = Path(cls.shared.name).resolve() / "engine"
        shutil.copytree(Path(__file__).resolve().parents[1], cls.engine,
                        ignore=shutil.ignore_patterns("__pycache__"))
        cls.entry = cls.engine / "runner/review.py"
        cls.engine_identity = engine_digest({name: path.read_bytes() for name, path in engine_sources(cls.engine).items()})

    @classmethod
    def tearDownClass(cls):
        cls.shared.cleanup()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="clarity-public-cli-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.adapter = self.root / "offline_acp.py"
        self.adapter.write_text(ADAPTER)
        self.control = self.root / "control.json"
        self.control.write_text("{}")
        self.capture = self.root / "calls.jsonl"
        self.config = self.root / "config.json"
        self.write_config()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Offline Review Fixture")
        self.git("config", "user.email", "offline-review@example.invalid")
        (self.repo / "app.py").write_text("SAFE\n")
        (self.repo / "other.py").write_text("SAFE_OTHER\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Initial fixture")
        self.tasks = set()
        self.addCleanup(self.stop_workers)

    def write_config(self):
        settings = {"agent": "codex", "agent_command": [sys.executable, str(self.adapter), str(self.control),
                    str(self.engine / "runner"), str(self.capture)], "reviewers": 2, "timeout": 0.01,
                    "engine_digest": self.engine_identity, "basis_source": "local", "basis_worktree": str(self.repo),
                    "basis": ["rules.md"], "basis_selections": ["rules.md"], "basis_snapshot": {"rules.md": {
                    "text": RULE, "mode": "100644", "oid": "sha256:" + hashlib.sha256(RULE.encode()).hexdigest()}}}
        self.config.write_text(json.dumps(settings))

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return result.stdout

    def cli(self, command, *options, expected=None, structured=True):
        arguments = [sys.executable, str(self.entry), command, "--repo", str(self.repo), "--config", str(self.config), *options]
        if structured:
            arguments.append("--json")
        result = subprocess.run(arguments, env={**os.environ, "CLARITY_LANG": "en", "PYTHONDONTWRITEBYTECODE": "1"},
                                capture_output=True, text=True, timeout=25)
        if expected is not None:
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        if not structured:
            return result
        try:
            output = json.loads(result.stdout)
        except ValueError:
            self.fail("Public JSON output is not an object: " + result.stdout + result.stderr)
        self.assertIsInstance(output, dict)
        if "task" in output:
            self.tasks.add(Path(output["task"]))
        return result, output

    def start(self, *options, expected=0, wait=5):
        return self.cli("review", "--wait", str(wait), *options, expected=expected)[1]

    def until(self, states, task=None):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            _, output = self.cli("status", *(["--task", str(task)] if task else []))
            if output["status"] in states:
                return output
            time.sleep(0.04)
        self.fail("Task did not reach expected state: " + repr(output))

    def calls(self):
        return [json.loads(line) for line in self.capture.read_text().splitlines()] if self.capture.exists() else []

    def stop_workers(self):
        for directory in self.tasks:
            if not (directory / "result.json").exists():
                continue
            (directory / "pause.request").touch()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            from review_tasks import worker_alive
            if not any(path.exists() and worker_alive(path) for path in self.tasks):
                return
            time.sleep(0.04)
        processes = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True)
        for line in processes.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or str(self.root) + "/" not in parts[1]:
                continue
            if "offline_acp.py" not in parts[1] and "review.py _work" not in parts[1]:
                continue
            try:
                os.killpg(os.getpgid(int(parts[0])), signal.SIGTERM)
            except ProcessLookupError:
                pass
        self.fail("Offline task worker did not stop at its saved checkpoint")

    def test_public_working_review_includes_dirty_and_new_code_without_changing_the_index(self):
        (self.repo / "app.py").write_text("STAGED\n")
        self.git("add", "app.py")
        (self.repo / "app.py").write_text("WORKING\n")
        (self.repo / "new.py").write_text("NEW\n")
        before = ((self.repo / ".git/index").read_bytes(), self.git("rev-parse", "HEAD"),
                  self.git("status", "--porcelain=v1", "-z"))
        output = self.start("--scope", "changes")
        self.assertEqual(output["status"], "clear")
        self.assertEqual(set(output["scope"]["targets"]), {"app.py", "new.py"})
        request = json.loads((Path(output["task"]) / "request.json").read_text())
        frozen = Path(request["snapshot_root"])
        self.assertEqual((frozen / "current/app.py").read_text(), "WORKING\n")
        self.assertEqual((frozen / "baseline/app.py").read_text(), "SAFE\n")
        after = ((self.repo / ".git/index").read_bytes(), self.git("rev-parse", "HEAD"),
                 self.git("status", "--porcelain=v1", "-z"))
        self.assertEqual(before, after)
        self.assertEqual({item["stage"] for item in self.calls()}, {"reviewer-1", "reviewer-2", "cross", "summary"})

    def test_public_file_scope_can_include_an_ignored_file_and_exclude_a_directory(self):
        (self.repo / ".gitignore").write_text("\ufeffignored/\n")
        (self.repo / "ignored").mkdir()
        (self.repo / "ignored/chosen.py").write_text("CHOSEN\n")
        (self.repo / "ignored/other.py").write_text("OTHER\n")
        (self.repo / "src/generated").mkdir(parents=True)
        (self.repo / "src/code.py").write_text("SOURCE\n")
        (self.repo / "src/generated/build.py").write_text("GENERATED\n")
        output = self.start("--include", "src/", "--include", "ignored/chosen.py", "--exclude", "src/generated/")
        self.assertEqual(output["scope"]["targets"], ["ignored/chosen.py", "src/code.py"])
        self.assertEqual(self.git("ls-files", "--", "ignored/chosen.py"), b"")
        self.assertEqual((self.repo / ".gitignore").read_text(), "\ufeffignored/\n")
        request = json.loads((Path(output["task"]) / "request.json").read_text())
        self.assertFalse((Path(request["snapshot_root"]) / "current/ignored/other.py").exists())

    def test_public_staged_review_does_not_reuse_clear_for_a_new_index(self):
        (self.repo / "app.py").write_text("STAGED_SAFE\n")
        self.git("add", "app.py")
        before = (self.repo / ".git/index").read_bytes()
        (self.repo / "app.py").write_text("BLOCK_WORKING_DRAFT\n")
        first = self.start("--target", "index", "--scope", "changes")
        self.assertEqual(first["status"], "clear")
        self.assertEqual((self.repo / ".git/index").read_bytes(), before)
        self.assertEqual((self.repo / "app.py").read_text(), "BLOCK_WORKING_DRAFT\n")
        self.git("add", "app.py")
        second = self.start("--target", "index", "--scope", "changes", expected=1)
        self.assertEqual(second["status"], "issues")
        self.assertNotEqual((second["tree"], second["task"]), (first["tree"], first["task"]))
        self.assertEqual(json.loads((Path(first["task"]) / "result.json").read_text())["status"], "clear")

    def test_public_single_line_restricts_reads_and_reports_outside_line_as_advisory(self):
        (self.repo / "app.py").write_text("BLOCK_OUTSIDE\nSAFE_SELECTED\n")
        strict = self.start("--line-range", "app.py:2:2", "--no-follow-context")
        self.assertEqual(strict["status"], "clear")
        self.assertEqual(strict["findings"], [])
        self.assertEqual(strict["advisories"], [])
        followed = self.start("--line-range", "app.py:2:2")
        self.assertEqual(followed["status"], "clear")
        self.assertEqual(followed["findings"], [])
        self.assertEqual({item["line"] for item in followed["advisories"]}, {1})

    def test_public_async_pause_resume_keeps_fixed_a_while_working_code_becomes_b(self):
        (self.repo / "third.py").write_text("SAFE_THIRD\n")
        self.control.write_text(json.dumps({"partial": True, "delay": 0.3}))
        output = self.start("--include", "*.py", wait=0)
        self.assertEqual(output["status"], "running")
        task, tree = Path(output["task"]), output["tree"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            _, current = self.cli("status")
            if current.get("progress", {}).get("concluded", 0):
                break
            time.sleep(0.03)
        else:
            self.fail("No partial result was exposed by the public status command")
        self.cli("pause", expected=0)
        paused = self.until({"paused"}, task)
        self.assertEqual(paused["tree"], tree)
        self.assertTrue(paused["progress"])
        (self.repo / "app.py").write_text("BLOCK_NEW_VERSION\n")
        self.control.write_text("{}")
        newer = self.start("--include", "app.py", expected=1)
        self.assertEqual(json.loads((task / "result.json").read_text())["status"], "paused")
        _, resumed = self.cli("resume", "--task", str(task), "--wait", "5", expected=0)
        self.assertEqual(resumed["status"], "clear")
        self.assertEqual((resumed["tree"], resumed["task"]), (tree, str(task)))
        self.assertEqual(newer["status"], "issues")
        self.assertNotEqual(newer["tree"], tree)
        self.assertEqual((self.repo / "app.py").read_text(), "BLOCK_NEW_VERSION\n")

    def test_public_interrupted_adapter_can_resume_the_saved_task(self):
        self.control.write_text(json.dumps({"fail_once": True}))
        output = self.start("--include", "app.py", expected=2)
        self.assertEqual(output["status"], "interrupted")
        tree, task = output["tree"], output["task"]
        _, resumed = self.cli("resume", "--wait", "5", expected=0)
        self.assertEqual(resumed["status"], "clear")
        self.assertEqual((resumed["tree"], resumed["task"]), (tree, task))

    def test_public_respond_preserves_one_category_and_is_passed_to_a_new_task(self):
        (self.repo / "app.py").write_text("BLOCK_FIRST\nBLOCK_SECOND\n")
        output = self.start("--include", "app.py", expected=1)
        self.assertEqual({item["category"] for item in output["findings"]}, {"markers", "second-markers"})
        response = "I dispute this current category; preserve my exact explanation."
        self.cli("respond", "--text", response, expected=0, structured=False)
        saved = json.loads((Path(output["task"]).parent.parent / "responses.json").read_text())[-1]
        self.assertEqual(saved["human_text"], response)
        self.assertEqual(saved["snapshot_id"], output["snapshot_id"])
        self.assertEqual({item["category"] for item in saved["findings"]}, {output["current_category"]})
        newer = self.start("--include", "app.py", expected=1)
        self.assertNotEqual(newer["task"], output["task"])
        self.assertTrue(any(item["responses"] and item["responses"][0]["human_text"] == response for item in self.calls()))

    def test_public_empty_changes_and_bad_include_do_not_fall_back_to_all_files(self):
        empty = self.start("--scope", "changes")
        self.assertEqual(empty["status"], "not_run")
        self.assertEqual(self.calls(), [])
        result = self.cli("review", "--include", "does-not-exist.py", expected=2, structured=False)
        self.assertIn("No files matched", result.stderr)
        self.assertEqual(self.calls(), [])
        excluded = self.start("--exclude", ":(glob)**")
        self.assertEqual(excluded["status"], "not_run")
        self.assertEqual(self.calls(), [])

    def test_public_binary_non_git_directory_keeps_limits_without_initializing_git(self):
        shutil.rmtree(self.repo / ".git")
        (self.repo / "binary.bin").write_bytes(b"\0\xff")
        output = self.start()
        self.assertEqual(output["status"], "clear")
        self.assertFalse((self.repo / ".git").exists())
        self.assertEqual({item["path"] for item in output["limitations"]}, {"binary.bin"})
        self.assertEqual({item["path"] for item in output["assessments"]}, {"app.py", "other.py", "binary.bin"})
        self.assertEqual((self.repo / "binary.bin").read_bytes(), b"\0\xff")

    def test_public_clean_full_snapshot_is_reviewable_without_new_changes(self):
        output = self.start()
        self.assertEqual(output["status"], "clear")
        self.assertEqual(output["scope"]["targets"], ["app.py", "other.py"])
        self.assertEqual(len(self.calls()), 4)

    def test_public_missing_frozen_file_preserves_other_conclusions_and_resumes_after_repair(self):
        (self.repo / "third.py").write_text("SAFE_THIRD\n")
        self.control.write_text(json.dumps({"partial": True, "delay": 0.45}))
        started = self.start("--include", "*.py", wait=0)
        task = Path(started["task"])
        request = json.loads((task / "request.json").read_text())
        missing = Path(request["snapshot_root"]) / "current/other.py"
        original = missing.read_bytes()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            _, current = self.cli("status")
            if current.get("progress", {}).get("concluded", 0):
                break
            time.sleep(0.03)
        else:
            self.fail("No completed source conclusion existed before fault injection")
        missing.unlink()
        interrupted = self.until({"interrupted"}, task)
        self.assertGreaterEqual(interrupted["progress"]["concluded"], 1)
        self.assertEqual(interrupted["tree"], started["tree"])
        self.assertTrue(any("other.py" in path.read_text() for path in (task / "stages").rglob("stderr.log")))
        missing.write_bytes(original)
        missing.chmod(0o444)
        self.control.write_text("{}")
        _, resumed = self.cli("resume", "--wait", "5", expected=0)
        self.assertEqual(resumed["status"], "clear")
        self.assertEqual(resumed["tree"], started["tree"])
        self.assertEqual((self.repo / "other.py").read_bytes(), original)

    def test_public_existing_committed_problem_can_be_reported_without_new_diff(self):
        (self.repo / "app.py").write_text("BLOCK_EXISTING\n")
        self.git("commit", "-qam", "Existing violation fixture")
        self.assertEqual(self.git("diff", "HEAD", "--", "app.py"), b"")
        output = self.start("--include", "app.py", expected=1)
        self.assertEqual(output["status"], "issues")
        self.assertTrue(output["findings"])
        self.assertEqual({item["path"] for item in output["findings"]}, {"app.py"})

    def test_public_excluded_associated_file_is_visible_but_never_blocks_the_target(self):
        (self.repo / "other.py").write_text("BLOCK_ASSOCIATED\n")
        self.control.write_text(json.dumps({"associated": ["other.py"], "associated_assessments": True}))
        output = self.start("--include", "*.py", "--exclude", "other.py")
        self.assertEqual(output["status"], "clear")
        self.assertEqual(output["scope"]["targets"], ["app.py"])
        self.assertEqual(output["findings"], [])
        self.assertEqual({item["path"] for item in output["advisories"]}, {"other.py"})

    def test_public_counterevidence_resolves_dependency_issue_misattributed_to_a_target_call(self):
        (self.repo / "app.py").write_text("from other import run\nrun()\n")
        (self.repo / "other.py").write_text("BLOCK_DEPENDENCY\n")
        self.control.write_text(json.dumps({"associated": ["other.py"], "misattributed_dependency": True}))
        output = self.start("--include", "app.py")
        self.assertEqual(output["status"], "clear")
        self.assertEqual(output["findings"], [])
        self.assertEqual({item["path"] for item in output["advisories"]}, {"other.py"})
        self.assertEqual({item["status"] for item in output["assessments"]}, {"clear"})
        task = Path(output["task"])
        initial_ids = set()
        for name in ("reviewer-1", "reviewer-2"):
            first = json.loads((task / "stages" / (name + ".json")).read_text())
            self.assertEqual({item["path"] for item in first["findings"]}, {"app.py"})
            initial_ids.update(item["id"] for item in first["findings"])
        for name in ("cross", "summary"):
            later = json.loads((task / "stages" / (name + ".json")).read_text())
            self.assertEqual({item["id"] for item in later["resolved"]}, initial_ids)
            self.assertEqual({item["path"] for item in later["findings"]}, {"other.py"})

    def test_public_merge_candidate_uses_combined_objects_without_switching_the_checkout(self):
        self.git("switch", "-qc", "feature")
        (self.repo / "app.py").write_text("FEATURE\n")
        self.git("commit", "-qam", "Feature fixture")
        feature_tree = self.git("rev-parse", "HEAD^{tree}").decode().strip()
        feature_commit = self.git("rev-parse", "HEAD").decode().strip()
        self.git("switch", "-q", "main")
        (self.repo / "other.py").write_text("MAIN_CHANGE\n")
        self.git("commit", "-qam", "Target fixture")
        main_tree = self.git("rev-parse", "HEAD^{tree}").decode().strip()
        self.git("switch", "-q", "feature")
        before = (self.git("rev-parse", "HEAD"), (self.repo / ".git/index").read_bytes())
        output = self.start("--target", "feature", "--merge-target", "main", "--scope", "changes")
        self.assertEqual(output["status"], "clear")
        self.assertEqual(output["baseline_tree"], main_tree)
        self.assertNotEqual(output["tree"], feature_tree)
        request = json.loads((Path(output["task"]) / "request.json").read_text())
        frozen = Path(request["snapshot_root"])
        metadata = json.loads((frozen / "snapshot.json").read_text())
        self.assertEqual((metadata["source_tree"], metadata["source_commit"]), (feature_tree, feature_commit))
        self.assertEqual((frozen / "current/other.py").read_text(), "MAIN_CHANGE\n")
        self.assertEqual((frozen / "current/app.py").read_text(), "FEATURE\n")
        self.assertEqual(before, (self.git("rev-parse", "HEAD"), (self.repo / ".git/index").read_bytes()))

    def test_public_large_repository_small_scope_does_not_inline_unselected_source(self):
        (self.repo / "large.txt").write_text("UNSELECTED_BODY_SENTINEL" * 100_000)
        output = self.start("--include", "app.py")
        self.assertEqual(output["status"], "clear")
        self.assertEqual(output["scope"]["targets"], ["app.py"])
        self.assertTrue(all(item["request_chars"] < 100_000 for item in self.calls()))

    def test_public_release_refs_and_rebased_candidate_keep_explicit_old_versions(self):
        self.git("tag", "release-old")
        old_tree = self.git("rev-parse", "HEAD^{tree}").decode().strip()
        (self.repo / "app.py").write_text("RELEASE_NEW\n")
        self.git("commit", "-qam", "New release fixture")
        self.git("tag", "release-new")
        new_tree = self.git("rev-parse", "HEAD^{tree}").decode().strip()
        release = self.start("--target", "release-new", "--baseline", "release-old", "--scope", "changes")
        self.assertEqual((release["tree"], release["baseline_tree"]), (new_tree, old_tree))
        self.assertEqual(release["scope"]["targets"], ["app.py"])
        default_parent = self.start("--target", "release-new", "--scope", "changes")
        self.assertEqual((default_parent["tree"], default_parent["baseline_tree"]), (new_tree, old_tree))
        self.git("switch", "-qc", "feature", "release-old")
        (self.repo / "other.py").write_text("FEATURE_AFTER_REBASE\n")
        self.git("commit", "-qam", "Feature fixture")
        self.git("rebase", "main")
        before = (self.git("rev-parse", "HEAD"), (self.repo / ".git/index").read_bytes())
        rebased = self.start("--target", "HEAD", "--baseline", "main", "--scope", "changes")
        self.assertEqual(rebased["baseline_tree"], new_tree)
        self.assertEqual(rebased["scope"]["targets"], ["other.py"])
        self.assertEqual(before, (self.git("rev-parse", "HEAD"), (self.repo / ".git/index").read_bytes()))

    def test_public_deleted_and_renamed_paths_keep_both_source_versions(self):
        (self.repo / "moved").mkdir()
        self.git("rm", "-q", "app.py")
        self.git("mv", "other.py", "moved/other.py")
        before = (self.repo / ".git/index").read_bytes()
        output = self.start("--scope", "changes")
        self.assertEqual(output["status"], "clear")
        self.assertEqual(set(output["scope"]["targets"]), {"app.py", "other.py", "moved/other.py"})
        request = json.loads((Path(output["task"]) / "request.json").read_text())
        frozen = Path(request["snapshot_root"])
        self.assertEqual((frozen / "baseline/app.py").read_text(), "SAFE\n")
        self.assertEqual((frozen / "baseline/other.py").read_text(), "SAFE_OTHER\n")
        self.assertEqual((frozen / "current/moved/other.py").read_text(), "SAFE_OTHER\n")
        self.assertEqual((self.repo / ".git/index").read_bytes(), before)
        self.assertEqual({item["stage"] for item in self.calls()}, {"reviewer-1", "reviewer-2", "cross", "summary"})

    def test_public_new_engine_entry_resumes_old_task_with_its_frozen_runtime(self):
        self.control.write_text(json.dumps({"partial": True, "delay": 0.3}))
        started = self.start(wait=0)
        self.cli("pause", expected=0)
        paused = self.until({"paused"}, Path(started["task"]))
        old_request = json.loads((Path(started["task"]) / "request.json").read_text())
        updated = self.root / "updated-engine"
        shutil.copytree(self.engine, updated)
        common = updated / "runner/model_common.py"
        common.write_text(common.read_text().replace('_CODE_JOB_INSTRUCTIONS = """',
                                                    '_CODE_JOB_INSTRUCTIONS = """POST_UPDATE_RUNTIME_MARKER\n'))
        new_digest = engine_digest({name: path.read_bytes() for name, path in engine_sources(updated).items()})
        self.assertNotEqual(new_digest, old_request["engine_digest"])
        config = json.loads(self.config.read_text())
        config["engine_digest"] = new_digest
        self.config.write_text(json.dumps(config))
        self.entry = updated / "runner/review.py"
        self.control.write_text("{}")
        _, resumed = self.cli("resume", "--wait", "5", expected=0)
        self.assertEqual((resumed["status"], resumed["task"], resumed["tree"]),
                         ("clear", started["task"], paused["tree"]))
        self.assertTrue(self.calls())
        self.assertTrue(all(not item["updated_runtime"] for item in self.calls()))
        before_new = len(self.calls())
        newer = self.start()
        new_request = json.loads((Path(newer["task"]) / "request.json").read_text())
        self.assertEqual(new_request["engine_digest"], new_digest)
        self.assertNotEqual(newer["task"], started["task"])
        self.assertTrue(all(item["updated_runtime"] for item in self.calls()[before_new:]))
        self.assertNotEqual(old_request["runner"], new_request["runner"])

    def test_public_1565_target_task_can_wait_pause_and_resume_without_a_full_source_packet(self):
        for index in range(1563):
            (self.repo / f"file-{index:04}.py").write_text("SAFE_" * 210 + "\n")
        self.control.write_text(json.dumps({"partial": True, "delay": 0.4}))
        started = self.start(wait=0.01)
        self.assertEqual(started["status"], "running")
        task, tree = Path(started["task"]), started["tree"]
        request = json.loads((task / "request.json").read_text())
        self.assertEqual(len(request["targets"]), 1565)
        self.cli("pause", expected=0)
        paused = self.until({"paused"}, task)
        self.assertEqual(paused["tree"], tree)
        self.control.write_text("{}")
        _, completed = self.cli("resume", "--wait", "10", expected=0)
        self.assertEqual(completed["status"], "clear")
        self.assertEqual(completed["tree"], tree)
        self.assertEqual(len(completed["assessments"]), 1565)
        self.assertTrue(all(item["request_chars"] < 1_048_576 for item in self.calls()))


if __name__ == "__main__":
    unittest.main()
