#!/usr/bin/env python3
"""test_review.py() 用临时 Git 仓库核验审核编排和 hooks 的拒绝放行边界。

确定性 ACP 夹具只验证输入、证据传输和 Git 行为，不验证真实模型的语义审核能力。
所有目标、commit hook 和模型进程均在 TemporaryDirectory 中；不运行业务测试或联网。
同步 review() helper 回归直接调用旧函数；真实 hook 单独使用新版 task 协议，不能混作公开 CLI 的同一份证明。
旧全量交接证明兼容调用的完整回包边界；D01 的累计处置、重复反馈和同阶段冲突由任务台账矩阵另验。
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parent
BROKEN = "def first(values):\n    return values[0]\n"
FIXED = "def first(values):\n    return values[0] if values else None\n"
TEMPLATE = b"Template fixture: do not replace this with adopted repository rules.\n"
CASE = "# Empty input\n\n## 正例\nGuard empty input before indexing.\n\n## 反例\nIndex without checking empty input.\n\n## 理由与边界\nAn empty input has no first value.\n"


from test_acp_fixture import FAKE_ACP_PRELUDE

FAKE_CODEX = FAKE_ACP_PRELUDE + r'''
import json
import os
from pathlib import Path
import sys
import uuid

fixture_path = Path(__file__).with_suffix(".json")
fixture = json.loads(fixture_path.read_text())
mode = fixture["mode"]
native_turn = int(os.environ.get("CLARITY_FIXTURE_TURN", "1"))
native_feedback = os.environ.get("CLARITY_FIXTURE_FEEDBACK", "")
prompt = sys.stdin.read()
try:
    task_packet = json.loads(prompt.rstrip().rsplit("\n", 1)[1])
except (ValueError, IndexError):
    task_packet = {}
if isinstance(task_packet, dict) and "required_targets" in task_packet:
    # 新公开任务协议只用于真实 hook/CLI 验收；旧 helper 的全量回执夹具继续走下方独立分支。
    packet = task_packet
    output_path = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
    names = {"reviewer-1", "reviewer-2", "cross", "summary"}
    stage = next(parent.name for parent in output_path.parents
                 if parent.name in names or parent.name.startswith("reviewer-"))
    sys.path.insert(0, os.environ["CLARITY_FIXTURE_RUNNER"])
    from review_context import ContextStore
    view = Path.cwd()
    audit_path = Path(os.environ["CLARITY_CONTEXT_LOG"])
    store = ContextStore(view, audit_path)
    manifest = json.loads((view / "context.json").read_text())
    current_files, context = {}, {"current": {}, "baseline": {}}
    for path, record in manifest["current_files"].items():
        if not record["readable"]:
            continue
        cursor, pieces = {"start_line": 1, "start_column": 1}, []
        while True:
            arguments = {"path": path, "version": "current", **cursor, "line_count": 200, "char_limit": 16000}
            payload = store.read_file(**arguments)
            print(json.dumps({"type": "clarity.fixture.context_read", "arguments": arguments,
                              "result": payload, "transport_status": "completed"}))
            pieces.append(payload["text"])
            if payload["next"] is None:
                break
            cursor = payload["next"]
        text = "".join(pieces)
        context["current"][path] = text
        current_files[path] = "\n".join(f"{number}: {line}" for number, line in enumerate(text.splitlines(), 1))
    for path, record in manifest["baseline_changed_files"].items():
        if not record["readable"]:
            continue
        cursor, pieces = {"start_line": 1, "start_column": 1}, []
        while True:
            arguments = {"path": path, "version": "baseline", **cursor, "line_count": 200, "char_limit": 16000}
            payload = store.read_file(**arguments)
            print(json.dumps({"type": "clarity.fixture.context_read", "arguments": arguments,
                              "result": payload, "transport_status": "completed"}))
            pieces.append(payload["text"])
            if payload["next"] is None:
                break
            cursor = payload["next"]
        context["baseline"][path] = "".join(pieces)
    previous = packet["prior_stage_reviews"]
    findings = []
    if previous:
        # 日常任务把待核证据集中在自身进度中，prior只保留来源投影；替身须读取真实交接，不能因prior省略而伪报clear。
        # 两个独立首审的ID均保留，cross与summary按各自待核集合交付结论，旧同步分支仍使用下方完整回包协议。
        findings = [dict(item) for item in packet["saved_stage_progress"]["findings"]]
    else:
        rule_path = next(iter(packet["adopted_rules"]))
        rule_quote = packet["adopted_rules"][rule_path].splitlines()[0].split(": ", 1)[1]
        for path, text in context["current"].items():
            for number, line in enumerate(text.splitlines(), 1):
                if line != "    return values[0]":
                    continue
                old = context["baseline"].get(path, "").splitlines()
                unchanged = (manifest["current_files"][path].get("change") == "unchanged"
                             or number <= len(old) and old[number - 1] == line)
                findings.append({"id": "empty-input:" + path,
                    "category": "boundary" if path == "second.py" else "correctness",
                    "title": "Empty-input fixture", "path": path, "line": number,
                    "question": "What protects the empty-input case?",
                    "reason": "The deterministic fixture identifies this exact source line.",
                    "code_quote": line, "rule_path": rule_path, "rule_line": 1, "rule_quote": rule_quote,
                    "origin": "pre_existing" if unchanged else "introduced", "baseline_line": number if unchanged else 0,
                    "origin_reason": "Frozen unchanged metadata or exact old-line evidence determines this fixture origin.",
                    "counterevidence": "The fixture preserves the question; it does not assess model quality."})
    calls = fixture_path.parent / "calls"
    calls.mkdir(exist_ok=True)
    if stage == "reviewer-1" and fixture.get("mutation"):
        mutation = fixture["mutation"]
        Path(mutation["path"]).write_text(mutation["content"])
    (calls / (uuid.uuid4().hex + ".json")).write_text(json.dumps({
        "stage": stage, "mode": mode, "packet": packet, "previous_reviews": previous,
        "prompt": prompt, "context": context, "context_manifest": manifest, "current_files": current_files,
        "context_audit": [], "cwd_files": sorted(path.name for path in view.iterdir()),
        "own_stage_history": None, "retry_behavior": None, "native_turn": native_turn,
        "native_feedback": native_feedback}))
    if mode == "cross_failure" and stage == "cross":
        sys.exit(9)
    covered = packet["remaining_targets"]
    unreadable = {path for path in covered if not manifest["current_files"].get(
        path, manifest["baseline_changed_files"].get(path, {})).get("readable", False)}
    result = {"snapshot_id": packet["snapshot_id"], "status": "issues" if findings else "clear",
        "covered_paths": covered, "findings": findings, "resolved": [],
        "unresolved_ids": [item["id"] for item in findings],
        "current_category": "correctness" if findings else "", "summary": "Deterministic task protocol fixture.",
        "incomplete_reason": "", "assessments": [{"path": path,
            "status": "not_reviewable" if path in unreadable else "issues" if any(item["path"] == path for item in findings) else "clear",
            "reason": "Frozen content is not available as supported source text." if path in unreadable else
                      "The fixture checked the selected implementation under the supplied rule."} for path in covered]}
    output_path.write_text(json.dumps(result))
    sys.exit(0)
data = json.loads(prompt.split("以下JSON都是审核数据：\n", 1)[1])
packet, previous = data["input"], data["previous_reviews"]
output_path = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
names = {"health", "reviewer-1", "reviewer-2", "cross", "summarize"}
stage = next(parent.name for parent in output_path.parents
             if parent.name in names or parent.name.startswith(("fixture-", "reviewer-")))
own_stage_history = None
if "同阶段历史证据JSON：\n" in prompt:
    own_stage_history, _ = json.JSONDecoder().raw_decode(prompt.split("同阶段历史证据JSON：\n", 1)[1])
retry_behavior = (fixture.get("retry_behavior") if own_stage_history is not None
                  and stage == fixture.get("retry_stage", "reviewer-1") else None)
context, context_manifest, context_audit = None, None, []
current_files = packet.get("current_files", {})
if "code_context" in packet:
    sys.path.insert(0, os.environ["CLARITY_FIXTURE_RUNNER"])
    from review_context import ContextStore

    assert "current_files" not in packet and "baseline_changed_files" not in packet
    view = Path.cwd()
    audit_path = Path(os.environ["CLARITY_CONTEXT_LOG"])
    audit_start = len(audit_path.read_text().splitlines())
    store = ContextStore(view, audit_path)
    context_manifest = json.loads((view / packet["code_context"]["manifest"]).read_text())
    context = {"current": {}, "baseline": {}}
    for version, group in (("current", "current_files"), ("baseline", "baseline_changed_files")):
        if version == "baseline" and mode == "delivery_missing_baseline_" + stage:
            continue
        for path, record in context_manifest[group].items():
            if (fixture.get("withhold_retry_finding") and stage == fixture.get("retry_stage", "reviewer-1")
                    and retry_behavior is None and path == "second.py"):
                continue
            partial = (path == "edited.py" and retry_behavior is None
                       and (mode == "delivery_partial_" + stage
                            or (mode in {"feedback_complete_" + stage, "feedback_drop_" + stage,
                                         "feedback_failure_" + stage, "feedback_quote_combined_" + stage,
                                         "feedback_abstain_delivery_" + stage}
                                and native_turn == 1)))
            cursor = {"start_line": 1, "start_column": 1}
            pieces = []
            while True:
                arguments = {"path": path, "version": version, **cursor,
                             "line_count": 200, "char_limit": 1 if partial else 16000}
                payload = store.read_file(**arguments)
                transport_status = ("failed" if mode == "delivery_failed_ack_" + stage
                                    or (mode == "feedback_recover_ack_" + stage and native_turn == 1)
                                    else "completed")
                print(json.dumps({"type": "clarity.fixture.context_read", "arguments": arguments,
                                  "result": payload, "transport_status": transport_status}, ensure_ascii=False))
                pieces.append(payload["text"])
                if partial or payload["next"] is None:
                    break
                cursor = payload["next"]
            context[version][path] = "".join(pieces)
    context_audit = [json.loads(line) for line in audit_path.read_text().splitlines()[audit_start:]]
    with audit_path.open("a") as audit:
        if mode in {"feedback_invalid_audit_" + stage, "feedback_quote_invalid_audit_" + stage}:
            audit.write("invalid audit record\n")
    current_files = {path: "\n".join(f"{number}: {line}" for number, line in enumerate(text.splitlines(), 1))
                     for path, text in context["current"].items()}
calls = fixture_path.parent / "calls"
calls.mkdir(exist_ok=True)
if stage == "reviewer-1" and fixture.get("mutation"):
    mutation = fixture["mutation"]
    Path(mutation["path"]).write_text(mutation["content"])
(calls / (uuid.uuid4().hex + ".json")).write_text(json.dumps({
    "stage": stage, "mode": mode, "packet": packet, "previous_reviews": previous, "prompt": prompt,
    "context": context, "context_manifest": context_manifest, "current_files": current_files,
    "cwd_files": sorted(path.name for path in Path.cwd().iterdir()), "context_audit": context_audit,
    "own_stage_history": own_stage_history, "retry_behavior": retry_behavior,
    "native_turn": native_turn, "native_feedback": native_feedback,
}, ensure_ascii=False))
if stage not in {"cross", "summarize"} and not stage.startswith("reviewer-"):
    sys.exit(97)
if retry_behavior == "adapter_failure":
    sys.exit(9)
if mode == "feedback_failure_" + stage and native_turn == 2:
    sys.exit(9)

covered = list(context_manifest["current_files"] if context_manifest is not None else current_files)
findings = []
if previous:
    source = previous[-1:] if stage == "summarize" else previous
    findings = [dict(item) for report in source for item in report["findings"]]
else:
    rule_path = next(iter(packet["adopted_rules"]))
    rule_quote = packet["adopted_rules"][rule_path].splitlines()[0].split(": ", 1)[1]
    for path, text in current_files.items():
        for numbered_line in text.splitlines():
            number, line = numbered_line.split(": ", 1)
            if line != "    return values[0]":
                continue
            unchanged = path in packet["unchanged_paths"]
            findings.append({
                "id": "empty-input:" + path,
                "category": "boundary" if path == "second.py" else "correctness",
                "title": "Empty-input fixture", "path": path, "line": int(number),
                "question": "What protects the empty-input case?",
                "reason": "The deterministic fixture identifies this exact source line.",
                "code_quote": line, "rule_path": rule_path, "rule_line": 1,
                "rule_quote": rule_quote,
                "origin": "pre_existing" if unchanged else "introduced",
                "baseline_line": int(number) if unchanged else 0,
                "origin_reason": "The unchanged-path evidence determines this fixture origin.",
                "counterevidence": "The fixture preserves the question; it does not assess model quality.",
            })

result = {
    "snapshot_id": packet["snapshot_id"],
    "status": "issues" if findings else "clear",
    "covered_paths": covered, "findings": findings, "resolved": [],
    "unresolved_ids": [item["id"] for item in findings],
    "current_category": "correctness" if findings else "",
    "summary": "Deterministic protocol fixture; not semantic model validation.",
    "incomplete_reason": "",
}
if retry_behavior in {"drop", "resolved", "replace_with_new"}:
    result["findings"] = ([item for item in findings if item["path"] == "second.py"]
                          if retry_behavior == "replace_with_new" else [])
    result["resolved"] = ([{"id": item["id"], "reason": "Explicit same-stage offline counterevidence."}
                            for item in own_stage_history["findings"]] if retry_behavior == "resolved" else [])
    result["status"] = "issues" if result["findings"] else "clear"
    result["unresolved_ids"] = [item["id"] for item in result["findings"]]
    result["current_category"] = result["findings"][0]["category"] if result["findings"] else ""
if retry_behavior == "quote_then_drop":
    if native_turn == 1:
        result["findings"][0]["line"] = 1
    else:
        result.update(findings=[], resolved=[], unresolved_ids=[], status="clear", current_category="")
if mode in {"feedback_quote_" + stage, "feedback_quote_combined_" + stage,
            "feedback_quote_invalid_audit_" + stage, "feedback_quote_wrong_input_" + stage,
            "feedback_quote_wrong_status_" + stage, "feedback_quote_rule_permission_" + stage} and native_turn == 1:
    result["findings"][0]["line"] = 1
    if mode == "feedback_quote_wrong_input_" + stage:
        result["snapshot_id"] = "wrong-snapshot"
    elif mode == "feedback_quote_wrong_status_" + stage:
        result["status"] = "clear"
    elif mode == "feedback_quote_rule_permission_" + stage:
        result["findings"][0]["rule_path"] = "unadopted-rule.md"
if mode == "feedback_quote_location_" + stage and native_turn == 1:
    result["findings"][0]["line"] = 10000
if mode == "feedback_quote_always_" + stage:
    result["findings"][0]["line"] = 1
if mode == "feedback_abstain_delivery_" + stage and native_turn == 1:
    result.update(status="incomplete", incomplete_reason="The original source delivery is incomplete.")
if mode == "feedback_bad_status_" + stage and native_turn == 1:
    result["status"] = "not-a-status"
if stage == "reviewer-1":
    if mode == "missing_coverage":
        result["covered_paths"] = covered[:-1]
    elif mode == "invalid_reference":
        result["findings"][0]["path"] = "missing-from-snapshot.py"
    elif mode == "invalid_quote":
        result["findings"][0]["code_quote"] = "not present in the cited line"
    elif mode == "wrong_type":
        result["covered_paths"] = "not an array"
    elif mode == "model_failure":
        sys.exit(9)
if stage == "cross" and mode in {"cross_drop", "unresolved"}:
    result["findings"] = []
    result["status"] = "clear"
    result["current_category"] = ""
    result["unresolved_ids"] = []
    if mode == "unresolved":
        result["unresolved_ids"] = [item["id"] for report in previous for item in report["findings"]]
if stage == "cross" and mode in {"cross_resolved", "summary_failure_after_resolution"}:
    result["resolved"] = [{"id": findings[0]["id"], "reason": "Explicit offline counterevidence withdraws this fixture."}]
    result["findings"] = findings[1:]
    result["unresolved_ids"] = [item["id"] for item in result["findings"]]
if ((stage == "reviewer-2" and mode == "model_failure_reviewer2")
        or (stage == "cross" and mode == "cross_failure")
        or (stage == "summarize" and mode in {"summary_failure", "summary_failure_after_resolution"})):
    sys.exit(9)
if mode == "feedback_drop_" + stage and native_turn == 2:
    result.update(status="clear", findings=[], resolved=[], unresolved_ids=[], current_category="")
if mode == "case_as_rule_" + stage:
    case_path = next(path for path in current_files if path.startswith(".clarity/current/cases/"))
    case_quote = current_files[case_path].splitlines()[0].split(": ", 1)[1]
    result["findings"][0].update(rule_path=case_path, rule_line=1, rule_quote=case_quote)
if mode == "principle_as_rule_" + stage:
    result["findings"][0].update(rule_path="engine/principles.md", rule_line=1, rule_quote="# Principles")
if mode == "model_as_rule_" + stage:
    model_path, model_text = next(iter(packet["engine_model"].items()))
    result["findings"][0].update(rule_path=model_path, rule_line=1,
                                rule_quote=model_text.splitlines()[0].split(": ", 1)[1])

output_path.write_text("{invalid JSON" if ((stage == "reviewer-1" and mode == "invalid_json")
                       or (mode == "feedback_format_" + stage and native_turn == 1))
                       else json.dumps(result, ensure_ascii=False))
events = [{"type": "thread.started", "thread_id": "fixture"}, {"type": "turn.started"}]
if stage == "reviewer-1" and mode == "tool_event":
    events.append({"type": "item.completed", "item": {"id": "forbidden", "type": "command_execution"}})
events.extend([
    {"type": "item.completed", "item": {"id": "answer", "type": "agent_message", "text": "fixture"}},
    {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
])
for event in events:
    print(json.dumps(event))
'''


class IsolatedReviewTests(unittest.TestCase):
    """IsolatedReviewTests() 分别测试既有同步 helper 与真实安装 hook，不把旧全量回执当新版任务约束。"""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="clarity-regression-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repository"
        self.repo.mkdir()
        self.environment = {key: value for key, value in os.environ.items()
                            if not key.startswith("GIT_") and key not in {"CODEX_API_KEY", "OPENAI_API_KEY"}}
        self.environment.update({
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "CODEX_HOME": str(self.root / "empty-codex-home"),
            "OPENAI_API_KEY": "synthetic-offline-fixture-key",
        })
        self.fake = self.root / "fake-codex.py"
        self.fake.write_text("#!" + sys.executable + "\n" + FAKE_CODEX)
        self.fake.chmod(0o755)
        self.environment.update(CLARITY_AGENT="codex", CLARITY_AGENT_COMMAND=json.dumps([str(self.fake)]))
        self.fixture_path = self.fake.with_suffix(".json")
        self.fixture_path.write_text(json.dumps({"mode": "normal"}))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Offline Fixture")
        self.git("config", "user.email", "offline-fixture@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.write("rules.md", "Guard empty input before indexing values.\n")
        self.write("legacy.py", BROKEN)
        self.write("edited.py", "VERSION = 1\n")
        template = self.repo / ".clarity" / "initial" / "rules.md"
        template.parent.mkdir(parents=True)
        template.write_bytes(TEMPLATE)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "baseline")

    def execute(self, command, *, input_text=None, environment=None, check=True):
        result = subprocess.run(command, cwd=self.repo, env=environment or self.environment,
                                input=input_text, text=True, capture_output=True, timeout=30)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def git(self, *arguments, **kwargs):
        return self.execute(["git", "-C", str(self.repo), *arguments], **kwargs)

    def write(self, relative, content):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def install(self, *, check=True, basis="rules.md"):
        selections = [] if basis is None else ([basis] if isinstance(basis, str) else basis)
        result = self.execute([
            sys.executable, str(RUNNER / "install.py"), "--repo", str(self.repo),
            *[part for selection in selections for part in ("--basis", selection)],
            "--codex-bin", str(self.fake), "--model", "offline-fixture",
            "--timeout", "3",
        ], check=check)
        self.assertEqual((self.repo / ".clarity/initial/rules.md").read_bytes(), TEMPLATE)
        return result

    def commit_message_hook(self, action, *, check=True):
        """commit_message_hook() 在临时仓库运行真实 Shell 入口，不触碰宿主仓库的安装。"""
        return self.execute(["sh", str(RUNNER / "commit-msg"), action], check=check)

    def prepare_commit_message_installer(self):
        """prepare_commit_message_installer() 提供真实安装依赖和离线 CLI 占位，不启动模型进程。"""
        shutil.copytree(RUNNER.parent, self.repo / ".clarity/engine",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.write(".clarity/current/rules.md", "Guard empty input before indexing values.\n")
        executable = self.root / "bin/codex"
        executable.parent.mkdir()
        executable.write_text("#!/bin/sh\nexit 99\n")
        executable.chmod(0o755)
        self.environment["PATH"] = str(executable.parent) + os.pathsep + self.environment.get("PATH", os.defpath)

    @property
    def state(self):
        return self.repo / ".git" / "clarity"

    @property
    def installed_runner(self):
        return self.state / "engine" / "runner" / "review.py"

    def set_mode(self, mode):
        """set_mode() 同时更换模型配置，避免上一夹具的已验证缓存掩盖本轮故障。"""
        self.fixture_path.write_text(json.dumps({"mode": mode}))
        config_path = self.state / "config.json"
        config = json.loads(config_path.read_text())
        config["model"] = "offline-fixture-" + mode
        config_path.write_text(json.dumps(config))

    def review(self, *, environment=None, target=None):
        """review() 专测既有同步 helper，不把旧全量协议夹具当作新版公开 CLI 的验收。

        这些测试保留旧 index 默认、正文交付回执和重交证据边界；新任务 CLI 另由 test_review_tasks 验收。
        D01 的分批接收须在新任务层另验，不能借此放宽旧 helper 或封闭调用的 account_for 全量交接。
        使用独立脚本让 ensure_runtime 的重执行保留原 argv，而不是通过 python -c 丢失脚本内容。
        """
        harness = self.root / "legacy-review-harness.py"
        harness.write_text('''import json
from pathlib import Path
import sys
import time
sys.path.insert(0, sys.argv[1])
import review as legacy
from acp_runtime import ensure_runtime
ensure_runtime()
repo = Path(sys.argv[2])
state = legacy.control_dir(repo)
config_path = state / "config.json"
try:
    with legacy.run_lock(state):
        config = json.loads(config_path.read_text())
        head = legacy.git(repo, "rev-parse", "--verify", "HEAD", optional=True)
        status = legacy.review(repo, sys.argv[3], "HEAD" if head else "empty", config, state, config_path)
except (legacy.Incomplete, legacy.ModelFailure, legacy.InstallError, OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
    directory = state / "runs" / ("incomplete-" + str(time.time_ns()))
    directory.mkdir(parents=True, exist_ok=True)
    result = {"status": "incomplete", "snapshot_id": "unresolved", "findings": [],
              "current_category": "", "summary": str(error), "incomplete_reason": str(error)}
    legacy.save(directory / "result.json", result)
    legacy.save(state / "latest.json", {"run": str(directory), "snapshot_id": "unresolved", "status": "incomplete"})
    legacy.render(result, directory)
    status = 2
raise SystemExit(status)
''')
        return self.execute([sys.executable, str(harness), str(self.installed_runner.parent),
                             str(self.repo), target or "index"], environment=environment, check=False)

    def latest_result(self):
        latest = json.loads((self.state / "latest.json").read_text())
        return json.loads((Path(latest["run"]) / "result.json").read_text())

    def calls(self, mode=None):
        records = [json.loads(path.read_text()) for path in (self.root / "calls").glob("*.json")]
        return [record for record in records if mode is None or record["mode"] == mode]


    def latest_run(self):
        return Path(json.loads((self.state / "latest.json").read_text())["run"])

    def assert_code_only_calls(self):
        """assert_code_only_calls() 核对完整调用账本，不以过滤维护阶段后的子集证明任务分离。"""
        calls = self.calls()
        self.assertTrue(calls)
        final_stages = {"summary" if "required_targets" in call["packet"] else "summarize" for call in calls}
        self.assertEqual({call["stage"] for call in calls}, {"reviewer-1", "reviewer-2", "cross", *final_stages})
        for call in calls:
            for name in ("basis_health", "fixture_validation", "fixtures", "candidate_fixture_changes", "principles"):
                self.assertNotIn(name, call["packet"])
        return calls

    def test_complete_tracked_index_reports_an_unchanged_existing_problem(self):
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        self.write("edited.py", "VERSION = 999\n")
        self.write("legacy.py", FIXED)
        self.write("untracked.py", "UNTRACKED = True\n")
        result = self.review()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        calls = self.calls()
        self.assertFalse(any(call["stage"].startswith("fixture-") for call in calls))
        code_stages = {"reviewer-1", "reviewer-2", "cross", "summarize"}
        code_calls = [call for call in calls if call["stage"] in code_stages]
        self.assertEqual({call["stage"] for call in code_calls}, code_stages)
        self.assert_code_only_calls()
        self.assertFalse((self.latest_run() / "fixtures.json").exists())
        initial = [call for call in calls if call["stage"].startswith("reviewer-")]
        self.assertEqual(len(initial), 2)
        for call in initial:
            packet = call["packet"]
            self.assertEqual(set(call["current_files"]),
                             {"rules.md", "legacy.py", "edited.py", ".clarity/initial/rules.md"})
            self.assertIn("2:     return values[0]", call["current_files"]["legacy.py"])
            self.assertEqual(call["current_files"]["edited.py"], "1: VERSION = 2")
            self.assertIn("legacy.py", packet["unchanged_paths"])
        report = self.latest_result()
        self.assertEqual(report["status"], "issues")
        self.assertTrue(report["findings"])
        self.assertTrue(all(item["origin"] == "pre_existing" for item in report["findings"]))

    def test_custom_agent_keeps_complete_inline_snapshot_and_closed_cwd(self):
        """test_custom_agent_keeps_complete_inline_snapshot_and_closed_cwd() 核对 custom 仍接收完整固定正文，不取得原生工具视图。"""
        self.environment["CLARITY_AGENT"] = "custom"
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        self.write("edited.py", "VERSION = 999\n")
        self.write("legacy.py", FIXED)
        self.write("untracked.py", "UNTRACKED_MUST_NOT_ENTER_CUSTOM = True\n")
        result = self.review()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.latest_result()["status"], "issues")
        calls = [call for call in self.calls() if call["stage"] != "health"]
        self.assertEqual({call["stage"] for call in calls}, {"reviewer-1", "reviewer-2", "cross", "summarize"})
        expected = {"rules.md": "1: Guard empty input before indexing values.",
                    "legacy.py": "1: def first(values):\n2:     return values[0]",
                    "edited.py": "1: VERSION = 2", ".clarity/initial/rules.md": "1: " + TEMPLATE.decode().strip()}
        for call in calls:
            packet = call["packet"]
            self.assertEqual(packet["current_files"], expected)
            self.assertEqual(packet["baseline_changed_files"], {"edited.py": "1: VERSION = 1"})
            self.assertEqual(call["current_files"], expected)
            self.assertNotIn("code_context", packet)
            self.assertIsNone(call["context"])
            self.assertIsNone(call["context_manifest"])
            self.assertEqual(call["cwd_files"], [])
            self.assertIn("不用也不允许调用任何工具", call["prompt"])
            self.assertNotIn("UNTRACKED_MUST_NOT_ENTER_CUSTOM", call["prompt"])
        self.assertTrue(all(item["origin"] == "pre_existing" for item in self.latest_result()["findings"]))
        run = Path(json.loads((self.state / "latest.json").read_text())["run"])
        self.assertFalse(list(run.glob("*/context-delivery.json")))
        self.assertFalse(list(run.glob("*/attempt-*/context-access.jsonl")))
        for events_path in run.glob("*/attempt-*/events.jsonl"):
            events = [json.loads(line) for line in events_path.read_text().splitlines()]
            self.assertFalse(any(event.get("update", {}).get("sessionUpdate") in
                                 {"tool_call", "tool_call_update"} for event in events))

    def test_custom_oversized_inline_snapshot_stops_before_model_without_truncation(self):
        """test_custom_oversized_inline_snapshot_stops_before_model_without_truncation() 保留 custom 全文容量边界，不能静默改成视图或截断后放行。"""
        self.environment.update(CLARITY_AGENT="custom", CLARITY_LANG="en")
        self.install()
        self.write("oversized.txt", "x" * 1_500_001)
        self.git("add", "oversized.txt")
        result = self.review()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        report = self.latest_result()
        self.assertEqual(report["status"], "incomplete")
        self.assertIn("Complete snapshot exceeds", report["incomplete_reason"])
        self.assertIn("nothing was truncated or automatically passed", report["incomplete_reason"])
        self.assertEqual(self.calls(), [])

    def test_code_context_contains_exact_selected_versions_without_inline_source(self):
        """test_code_context_contains_exact_selected_versions_without_inline_source() 逐版核对冻结原文，防止工作树或提示副本替代选定索引。"""
        self.install()
        added = "nested α/acquired.py"
        selected = "CONTEXT_ONLY_MARKER = 'selected bytes'\r\nVALUE = 2\n"
        self.write(added, selected)
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", added, "edited.py")
        self.git("rm", "--cached", "legacy.py")
        self.write(added, "WORKTREE_ONLY_MARKER = True\n")
        self.write("legacy.py", "DELETED_INDEX_WORKTREE_MARKER = True\n")
        result = self.review()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.latest_result()["status"], "clear")
        expected_current = {"rules.md": "Guard empty input before indexing values.\n",
                            "edited.py": "VERSION = 2\n", added: selected,
                            ".clarity/initial/rules.md": TEMPLATE.decode()}
        expected_baseline = {"edited.py": "VERSION = 1\n", "legacy.py": BROKEN}
        calls = self.calls()
        code_calls = [call for call in calls if call["stage"] != "health"]
        self.assertEqual({call["stage"] for call in code_calls}, {"reviewer-1", "reviewer-2", "cross", "summarize"})
        for call in code_calls:
            packet, context = call["packet"], call["context"]
            self.assertNotIn("current_files", packet)
            self.assertNotIn("baseline_changed_files", packet)
            self.assertEqual(context, {"current": expected_current, "baseline": expected_baseline})
            self.assertEqual(packet["code_context"]["current_file_count"], len(expected_current))
            self.assertEqual(packet["code_context"]["baseline_changed_file_count"], len(expected_baseline))
            self.assertNotIn("CONTEXT_ONLY_MARKER", call["prompt"])
            self.assertNotIn("WORKTREE_ONLY_MARKER", call["prompt"])
            self.assertNotIn("DELETED_INDEX_WORKTREE_MARKER", call["prompt"])
            for group, files in (("current_files", expected_current), ("baseline_changed_files", expected_baseline)):
                manifest = call["context_manifest"][group]
                self.assertEqual(set(manifest), set(files))
                for path, text in files.items():
                    self.assertEqual(manifest[path]["bytes"], len(text.encode()))
                    self.assertEqual(manifest[path]["lines"], len(text.splitlines()))
                    self.assertEqual(manifest[path]["oid"], self.git("hash-object", "--stdin", input_text=text).stdout.strip())
                    self.assertEqual(manifest[path]["mode"], "100644")
        self.assert_code_only_calls()

    def test_partial_source_delivery_cannot_pass_and_retains_valid_findings_at_each_code_stage(self):
        """test_partial_source_delivery_cannot_pass_and_retains_valid_findings_at_each_code_stage() 区分自报路径覆盖和原文交付，缺口不能抹去已核验发现。"""
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        for stage in ("reviewer-1", "cross", "summarize"):
            with self.subTest(stage=stage):
                mode = "delivery_partial_" + stage
                self.set_mode(mode)
                completed = self.review()
                self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
                report = self.latest_result()
                self.assertEqual(report["status"], "incomplete")
                self.assertIn("Frozen source delivery is incomplete in " + stage, report["incomplete_reason"])
                self.assertEqual({item["id"] for item in report["findings"]},
                                 {"reviewer-1:empty-input:legacy.py", "reviewer-2:empty-input:legacy.py"})
                self.assertTrue(all(item["code_quote"] == "    return values[0]" and item["rule_path"] == "rules.md"
                                    for item in report["findings"]))
                run = Path(json.loads((self.state / "latest.json").read_text())["run"])
                validated = json.loads((run / stage / "validated.json").read_text())
                call = next(call for call in self.calls(mode) if call["stage"] == stage)
                self.assertEqual(set(validated["covered_paths"]), set(call["context_manifest"]["current_files"]))
                self.assertEqual(call["context"]["current"]["edited.py"], "V")
                delivery = json.loads((run / stage / "context-delivery.json").read_text())["delivery"]
                self.assertFalse(delivery["complete"])
                self.assertTrue(delivery["audit_valid"])
                self.assertEqual({item["path"] for item in delivery["current"]["missing"]}, {"edited.py"})
                self.assertEqual({item["path"] for item in delivery["baseline"]["missing"]}, {"edited.py"})
                if stage == "reviewer-1":
                    self.assertFalse(any(call["stage"] in {"cross", "summarize"} for call in self.calls(mode)))
                if stage == "cross":
                    self.assertFalse(any(call["stage"] == "summarize" for call in self.calls(mode)))

    def test_complete_current_delivery_still_requires_changed_baseline_text(self):
        """test_complete_current_delivery_still_requires_changed_baseline_text() 完整当前正文不能替代来源判断所需的已改变基线。"""
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        self.set_mode("delivery_missing_baseline_reviewer-1")
        completed = self.review()
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        report = self.latest_result()
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(len(report["findings"]), 2)
        run = Path(json.loads((self.state / "latest.json").read_text())["run"])
        delivery = json.loads((run / "reviewer-1/context-delivery.json").read_text())["delivery"]
        self.assertTrue(delivery["audit_valid"])
        self.assertEqual(delivery["current"]["complete"], delivery["current"]["total"])
        self.assertEqual(delivery["baseline"]["total"], 1)
        self.assertEqual(delivery["baseline"]["complete"], 0)
        self.assertEqual({item["path"] for item in delivery["baseline"]["missing"]}, {"edited.py"})
        self.assertFalse(delivery["complete"])
        self.assertFalse(any(call["stage"] in {"cross", "summarize"} for call in self.calls()))

    def test_same_session_feedback_completes_missing_source_and_reuses_complete_cache(self):
        """test_same_session_feedback_completes_missing_source_and_reuses_complete_cache() 保留首轮有效发现并补齐原文，后续缓存仍绑定同一初始任务。"""
        from review import digest

        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        self.set_mode("feedback_complete_reviewer-1")
        completed = self.review()
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        calls = sorted((call for call in self.calls() if call["stage"] == "reviewer-1"), key=lambda call: call["native_turn"])
        self.assertEqual([call["native_turn"] for call in calls], [1, 2])
        self.assertEqual(calls[0]["prompt"], calls[1]["prompt"])
        self.assertEqual(calls[0]["context"]["current"]["edited.py"], "V")
        self.assertEqual(calls[1]["context"]["current"]["edited.py"], "VERSION = 2\n")
        self.assertIn("original prior reviews and the first reply", calls[1]["native_feedback"])
        run = Path(json.loads((self.state / "latest.json").read_text())["run"])
        records = sorted((run / "reviewer-1").glob("attempt-*/validated-stage.json"))
        self.assertEqual(len(records), 2)
        self.assertTrue(all(json.loads(path.read_text())["accounted"] for path in records))
        final = records[-1].parent
        provenance = json.loads((final / "native-turn.json").read_text())
        self.assertFalse(provenance["independent_session"])
        self.assertEqual(provenance["feedback_sha256"], digest((final / "feedback.txt").read_text()))
        self.assertEqual(provenance["initial_prompt_sha256"], (run / "reviewer-1/prompt.sha256").read_text())
        self.assertTrue((run / "reviewer-1" / provenance["protocol_events"]).is_file())
        self.assertTrue((run / "reviewer-1" / provenance["context_audit"]).is_file())
        self.assertTrue(json.loads((run / "reviewer-1/context-delivery.json").read_text())["delivery"]["complete"])
        for stage in ("reviewer-2", "cross", "summarize"):
            self.assertEqual(len(list((run / stage).glob("attempt-*/validated-stage.json"))), 1)
            self.assertFalse(list((run / stage).glob("attempt-*/native-turn.json")))
        before = len(self.calls())
        self.assertEqual(self.review().returncode, 1)
        self.assertEqual(len(self.calls()), before)

    def test_server_read_with_only_failed_acp_results_cannot_pass_or_cache(self):
        """test_server_read_with_only_failed_acp_results_cannot_pass_or_cache() 服务成功读到全文但 Agent 只收到失败结果时，保持未完成且不可缓存。"""
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        self.set_mode("delivery_failed_ack_reviewer-1")
        completed = self.review()
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        run = Path(json.loads((self.state / "latest.json").read_text())["run"])
        receipt = json.loads((run / "reviewer-1/context-delivery.json").read_text())["delivery"]
        self.assertTrue(receipt["audit_valid"])
        self.assertTrue(receipt["transport_confirmed"])
        self.assertFalse(receipt["complete"])
        self.assertEqual(receipt["current"]["complete"], 0)
        attempts = list((run / "reviewer-1").glob("attempt-*/context-access.jsonl"))
        self.assertEqual(len(attempts), 1)
        audit = [json.loads(line) for line in attempts[0].read_text().splitlines()]
        self.assertTrue(any(row.get("returned_chars", 0) > 0 for row in audit))
        events = [json.loads(line) for line in attempts[0].with_name("events.jsonl").read_text().splitlines()]
        terminal = [event["update"]["status"] for event in events
                    if event.get("update", {}).get("sessionUpdate") == "tool_call_update"]
        self.assertTrue(terminal)
        self.assertEqual(set(terminal), {"failed"})
        before = sum(call["stage"] == "reviewer-1" for call in self.calls())
        self.assertEqual(self.review().returncode, 2)
        self.assertEqual(sum(call["stage"] == "reviewer-1" for call in self.calls()), before + 2)

    def test_failed_source_transport_requires_later_completed_exact_pages(self):
        """test_failed_source_transport_requires_later_completed_exact_pages() 同会话补读必须实际完成并交付全部真实分页，失败首轮的服务记录不补认正文。"""
        self.install()
        text = "# " + "续" * 17000 + "\nVERSION = 2\n"
        self.write("edited.py", text)
        self.git("add", "edited.py")
        self.set_mode("feedback_recover_ack_reviewer-1")
        completed = self.review()
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        calls = sorted((call for call in self.calls() if call["stage"] == "reviewer-1"), key=lambda call: call["native_turn"])
        self.assertEqual([call["native_turn"] for call in calls], [1, 2])
        self.assertTrue(all(call["context"]["current"]["edited.py"] == text for call in calls))
        self.assertTrue(all(sum(row["path"] == "edited.py" and row["version"] == "current"
                                for row in call["context_audit"]) >= 2 for call in calls))
        run = Path(json.loads((self.state / "latest.json").read_text())["run"])
        delivery = json.loads((run / "reviewer-1/context-delivery.json").read_text())["delivery"]
        self.assertTrue(delivery["complete"])
        self.assertTrue(delivery["transport_confirmed"])
        protocol = next((run / "reviewer-1").glob("attempt-*/events.jsonl"))
        events = [json.loads(line) for line in protocol.read_text().splitlines()]
        terminal = [event["update"]["status"] for event in events
                    if event.get("update", {}).get("sessionUpdate") == "tool_call_update"]
        self.assertIn("failed", terminal)
        self.assertIn("completed", terminal)
        self.assertLess(terminal.index("failed"), terminal.index("completed"))

    def test_same_session_feedback_can_repair_json_without_retaining_invalid_first_output(self):
        """test_same_session_feedback_can_repair_json_without_retaining_invalid_first_output() 无效首轮 JSON 只触发结构反馈，不成为已核验发现。"""
        self.install()
        self.set_mode("feedback_format_reviewer-1")
        completed = self.review()
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        calls = sorted((call for call in self.calls() if call["stage"] == "reviewer-1"), key=lambda call: call["native_turn"])
        self.assertEqual([call["native_turn"] for call in calls], [1, 2])
        self.assertTrue(calls[1]["native_feedback"])
        run = Path(json.loads((self.state / "latest.json").read_text())["run"])
        records = list((run / "reviewer-1").glob("attempt-*/validated-stage.json"))
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0].parent.name.endswith("-turn-2"))

    def test_same_session_feedback_cannot_drop_first_verified_ids(self):
        """test_same_session_feedback_cannot_drop_first_verified_ids() 补齐正文不能代替旧发现的保留或反证，原 account_for 继续拒绝漏项。"""
        # 新任务的缺席沿用由 test_review_tasks 的累计保留与待核阻断配对验证，不能据此放宽本同步 helper。
        # 本例仍保护旧兼容链每包交代全部旧 ID 的约定，不能把现有拒收断言改成通过来冒充增量实现。
        self.environment["CLARITY_LANG"] = "en"
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        self.set_mode("feedback_drop_reviewer-1")
        completed = self.review()
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        report = self.latest_result()
        self.assertIn("omitted the disposition", report["incomplete_reason"])
        self.assertEqual({item["id"] for item in report["findings"]},
                         {"reviewer-1:empty-input:legacy.py", "reviewer-2:empty-input:legacy.py"})
        run = Path(json.loads((self.state / "latest.json").read_text())["run"])
        records = [json.loads(path.read_text()) for path in sorted((run / "reviewer-1").glob("attempt-*/validated-stage.json"))]
        self.assertEqual([record["accounted"] for record in records], [True, False])
        self.assertTrue(records[0]["result"]["findings"])
        self.assertEqual(records[1]["result"]["findings"], [])

    def test_same_session_feedback_repairs_original_line_or_quote_after_complete_delivery(self):
        """test_same_session_feedback_repairs_original_line_or_quote_after_complete_delivery() 取得全文仍有引文错位时只重交回答，首答不写有效缓存。"""
        self.install()
        for mode in ("feedback_quote_reviewer-1", "feedback_quote_location_reviewer-1",
                     "feedback_quote_combined_reviewer-1"):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                completed = self.review()
                self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
                calls = sorted((call for call in self.calls(mode) if call["stage"] == "reviewer-1"),
                               key=lambda call: call["native_turn"])
                self.assertEqual([call["native_turn"] for call in calls], [1, 2])
                self.assertIn("Original-source validation rejected", calls[1]["native_feedback"])
                self.assertIn("correct", calls[1]["native_feedback"].lower())
                self.assertIn("withdraw", calls[1]["native_feedback"])
                self.assertLessEqual(len(calls[1]["native_feedback"]), 8000)
                if "combined" in mode:
                    self.assertIn("Source delivery is incomplete", calls[1]["native_feedback"])
                run = Path(json.loads((self.state / "latest.json").read_text())["run"])
                records = list((run / "reviewer-1").glob("attempt-*/validated-stage.json"))
                self.assertEqual(len(records), 1)
                self.assertTrue(records[0].parent.name.endswith("-turn-2"))
                event_path = next((run / "reviewer-1").glob("attempt-*/events.jsonl"))
                events = [json.loads(line) for line in event_path.read_text().splitlines()]
                provisional = next(event for event in events if event["type"] == "answer/provisional")
                self.assertIn('"line": 1' if "location" not in mode else '"line": 10000', provisional["text"])

    def test_same_session_reference_repair_still_rejects_bad_second_reply(self):
        """test_same_session_reference_repair_still_rejects_bad_second_reply() 第二答仍错位则保持未完成，不把反馈记录当作已修好。"""
        self.install()
        self.set_mode("feedback_quote_always_reviewer-1")
        completed = self.review()
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        calls = [call for call in self.calls() if call["stage"] == "reviewer-1"]
        self.assertEqual(sorted(call["native_turn"] for call in calls), [1, 2])
        run = Path(json.loads((self.state / "latest.json").read_text())["run"])
        self.assertFalse((run / "reviewer-1/validated.json").exists())
        self.assertEqual(list((run / "reviewer-1").glob("attempt-*/validated-stage.json")), [])

    def test_reference_repair_preserves_existing_abstention_delivery_and_schema_feedback(self):
        """test_reference_repair_preserves_existing_abstention_delivery_and_schema_feedback() 引文增量不收紧原有未完取材续接或结构格式纠正。"""
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        for mode in ("feedback_abstain_delivery_reviewer-1", "feedback_bad_status_reviewer-1"):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                completed = self.review()
                self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
                calls = sorted((call for call in self.calls(mode) if call["stage"] == "reviewer-1"),
                               key=lambda call: call["native_turn"])
                self.assertEqual([call["native_turn"] for call in calls], [1, 2])
                self.assertNotIn("Original-source validation rejected", calls[1]["native_feedback"])
                expected = ("Source delivery is incomplete" if "abstain_delivery" in mode
                            else "failed strict JSON/object/response-schema validation")
                self.assertIn(expected, calls[1]["native_feedback"])

    def test_same_session_reference_repair_does_not_hide_corrupt_audit_or_identity_errors(self):
        """test_same_session_reference_repair_does_not_hide_corrupt_audit_or_identity_errors() 引文错误不能替审计、输入身份、状态或资料权限的失败开重试后门。"""
        self.install()
        for mode in ("feedback_quote_invalid_audit_reviewer-1", "feedback_quote_wrong_input_reviewer-1",
                     "feedback_quote_wrong_status_reviewer-1", "feedback_quote_rule_permission_reviewer-1"):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                completed = self.review()
                self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
                calls = [call for call in self.calls(mode) if call["stage"] == "reviewer-1"]
                self.assertEqual([call["native_turn"] for call in calls], [1])
                run = Path(json.loads((self.state / "latest.json").read_text())["run"])
                self.assertEqual(list((run / "reviewer-1").glob("attempt-*/feedback.txt")), [])
                self.assertFalse((run / "reviewer-1/validated.json").exists())

    def test_quote_repair_cannot_drop_previously_verified_stage_findings(self):
        """test_quote_repair_cannot_drop_previously_verified_stage_findings() 无效新首答不解除旧发现，续答仍须由原 account_for 拒绝漏交代。"""
        # D01 的累计沿用不取消结构／引文核验；本例的坏引用及后续漏项仍按旧链拒收，不是有效反向结论冲突。
        self.environment["CLARITY_LANG"] = "en"
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        self.set_mode("delivery_partial_reviewer-1")
        self.assertEqual(self.review().returncode, 2)
        before = self.latest_result()
        settings = json.loads(self.fixture_path.read_text())
        settings.update(retry_stage="reviewer-1", retry_behavior="quote_then_drop")
        self.fixture_path.write_text(json.dumps(settings))
        completed = self.review()
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        after = self.latest_result()
        self.assertEqual(after["snapshot_id"], before["snapshot_id"])
        self.assertEqual({item["id"] for item in after["findings"]}, {item["id"] for item in before["findings"]})
        self.assertIn("omitted the disposition", after["incomplete_reason"])
        retried = [call for call in self.calls() if call["retry_behavior"] == "quote_then_drop"]
        self.assertEqual(sorted(call["native_turn"] for call in retried), [1, 2])
        second = next(call for call in retried if call["native_turn"] == 2)
        self.assertIn("Preserve or explicitly resolve", second["native_feedback"])

    def test_same_session_feedback_failure_or_invalid_audit_retains_first_valid_findings(self):
        """test_same_session_feedback_failure_or_invalid_audit_retains_first_valid_findings() 续接失败及反馈前损坏审计都保留已核验首轮证据。"""
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        for mode in ("feedback_failure_reviewer-1", "feedback_invalid_audit_reviewer-1"):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                completed = self.review()
                self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
                self.assertEqual({item["id"] for item in self.latest_result()["findings"]},
                                 {"reviewer-1:empty-input:legacy.py", "reviewer-2:empty-input:legacy.py"})
                run = Path(json.loads((self.state / "latest.json").read_text())["run"])
                records = list((run / "reviewer-1").glob("attempt-*/validated-stage.json"))
                self.assertEqual(len(records), 1)
                record = json.loads(records[0].read_text())
                self.assertTrue(record["accounted"])
                self.assertTrue(record["result"]["findings"])

    def test_same_snapshot_context_retry_failure_retains_own_stage_findings(self):
        """test_same_snapshot_context_retry_failure_retains_own_stage_findings() 重取调用失败仍保留同阶段原已核验发现，不把旧 partial 当成新成功。"""
        from review import digest

        self.environment["CLARITY_LANG"] = "en"
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        for stage in ("reviewer-1", "cross", "summarize"):
            with self.subTest(stage=stage):
                self.set_mode("delivery_partial_" + stage)
                self.assertEqual(self.review().returncode, 2)
                before = self.latest_result()
                run = Path(json.loads((self.state / "latest.json").read_text())["run"])
                prior_record = next((run / stage).glob("attempt-*/validated-stage.json"))
                original = prior_record.read_bytes()
                settings = json.loads(self.fixture_path.read_text())
                settings.update(retry_stage=stage, retry_behavior="adapter_failure")
                self.fixture_path.write_text(json.dumps(settings))
                completed = self.review()
                self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
                after = self.latest_result()
                self.assertEqual(after["status"], "incomplete")
                self.assertEqual(after["snapshot_id"], before["snapshot_id"])
                self.assertEqual({item["id"] for item in after["findings"]}, {item["id"] for item in before["findings"]})
                self.assertEqual(prior_record.read_bytes(), original)
                retry = next(call for call in self.calls(settings["mode"]) if call["retry_behavior"] == "adapter_failure")
                self.assertEqual(retry["own_stage_history"]["stage"], stage)
                if stage == "reviewer-1":
                    self.assertEqual(retry["previous_reviews"], [])
                    self.assertEqual({item["id"] for item in retry["own_stage_history"]["findings"]}, {"empty-input:legacy.py"})
                attempt = sorted((run / stage).glob("attempt-*"))[-1]
                request = json.loads((attempt / "request.json").read_text())
                self.assertEqual(request["base_prompt_sha256"], (run / stage / "base-prompt.sha256").read_text())
                self.assertEqual(request["prompt_sha256"], digest((attempt / "review-prompt.txt").read_text()))
                self.assertNotEqual(request["base_prompt_sha256"], request["prompt_sha256"])
                self.assertFalse((attempt / "validated-stage.json").exists())

    def test_same_snapshot_context_retry_clear_must_account_for_old_findings(self):
        """test_same_snapshot_context_retry_clear_must_account_for_old_findings() 新 clear 没有保留或解除旧 ID 时拒绝，并持久保留旧引用。"""
        self.environment["CLARITY_LANG"] = "en"
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        for stage in ("reviewer-1", "cross", "summarize"):
            with self.subTest(stage=stage):
                self.set_mode("delivery_partial_" + stage)
                self.assertEqual(self.review().returncode, 2)
                before = self.latest_result()
                settings = json.loads(self.fixture_path.read_text())
                settings.update(retry_stage=stage, retry_behavior="drop")
                self.fixture_path.write_text(json.dumps(settings))
                completed = self.review()
                self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
                after = self.latest_result()
                self.assertEqual(after["snapshot_id"], before["snapshot_id"])
                self.assertEqual({item["id"] for item in after["findings"]}, {item["id"] for item in before["findings"]})
                self.assertIn("omitted the disposition", after["incomplete_reason"])
                run = Path(json.loads((self.state / "latest.json").read_text())["run"])
                record = json.loads(sorted((run / stage).glob("attempt-*/validated-stage.json"))[-1].read_text())
                self.assertFalse(record["accounted"])
                self.assertEqual(record["result"]["status"], "clear")
                self.assertEqual(record["result"]["resolved"], [])

    def test_same_snapshot_context_retry_resolution_and_full_delivery_can_continue(self):
        """test_same_snapshot_context_retry_resolution_and_full_delivery_can_continue() 明确反证解除旧 ID 且本轮全文已交付，才按原流程继续审核。"""
        # 本例包括旧 helper 的同阶段重取，验的是既有全量协议；不证明 D01 同执行单元的有效结论翻转已处理。
        self.environment["CLARITY_LANG"] = "en"
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        for stage in ("reviewer-1", "cross", "summarize"):
            with self.subTest(stage=stage):
                self.set_mode("delivery_partial_" + stage)
                self.assertEqual(self.review().returncode, 2)
                before = self.latest_result()
                settings = json.loads(self.fixture_path.read_text())
                settings.update(retry_stage=stage, retry_behavior="resolved")
                self.fixture_path.write_text(json.dumps(settings))
                completed = self.review()
                self.assertEqual(completed.returncode, 1 if stage == "reviewer-1" else 0, completed.stdout + completed.stderr)
                after = self.latest_result()
                self.assertEqual(after["snapshot_id"], before["snapshot_id"])
                self.assertEqual({item["id"] for item in after["findings"]},
                                 {"reviewer-2:empty-input:legacy.py"} if stage == "reviewer-1" else set())
                run = Path(json.loads((self.state / "latest.json").read_text())["run"])
                receipt = json.loads((run / stage / "context-delivery.json").read_text())
                self.assertTrue(receipt["delivery"]["complete"])
                self.assertEqual(receipt["base_prompt_sha256"], (run / stage / "base-prompt.sha256").read_text())
                self.assertEqual(receipt["prompt_sha256"], (run / stage / "prompt.sha256").read_text())
                self.assertNotEqual(receipt["base_prompt_sha256"], receipt["prompt_sha256"])
                record = json.loads(sorted((run / stage).glob("attempt-*/validated-stage.json"))[-1].read_text())
                self.assertTrue(record["accounted"])
                self.assertTrue(record["result"]["resolved"])
                calls = len(self.calls())
                self.assertEqual(self.review().returncode, completed.returncode)
                self.assertEqual(len(self.calls()), calls)

    def test_same_snapshot_context_retries_preserve_new_valid_findings_until_explicit_resolution(self):
        """test_same_snapshot_context_retries_preserve_new_valid_findings_until_explicit_resolution() 连续重取保留漏交代旧 ID 时的新有效发现，后续调用失败也不能丢失。"""
        self.environment["CLARITY_LANG"] = "en"
        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.write("second.py", BROKEN)
        self.git("add", "edited.py", "second.py")
        self.set_mode("delivery_partial_reviewer-1")
        settings = json.loads(self.fixture_path.read_text())
        settings["withhold_retry_finding"] = True
        self.fixture_path.write_text(json.dumps(settings))
        self.assertEqual(self.review().returncode, 2)
        initial = self.latest_result()
        self.assertEqual(len(initial["findings"]), 3)
        expected = {"reviewer-1:empty-input:legacy.py", "reviewer-1:empty-input:second.py",
                    "reviewer-2:empty-input:legacy.py", "reviewer-2:empty-input:second.py"}
        for behavior in ("replace_with_new", "adapter_failure"):
            settings["retry_behavior"] = behavior
            self.fixture_path.write_text(json.dumps(settings))
            completed = self.review()
            self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
            report = self.latest_result()
            self.assertEqual(report["snapshot_id"], initial["snapshot_id"])
            self.assertEqual({item["id"] for item in report["findings"]}, expected)
            self.assertTrue(all(item["code_quote"] == "    return values[0]" for item in report["findings"]))
        last = next(call for call in reversed(self.calls()) if call["retry_behavior"] == "adapter_failure")
        self.assertEqual({item["id"] for item in last["own_stage_history"]["findings"]},
                         {"empty-input:legacy.py", "empty-input:second.py"})
        settings["retry_behavior"] = "resolved"
        self.fixture_path.write_text(json.dumps(settings))
        completed = self.review()
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        report = self.latest_result()
        self.assertEqual(report["snapshot_id"], initial["snapshot_id"])
        self.assertEqual({item["id"] for item in report["findings"]},
                         {"reviewer-2:empty-input:legacy.py", "reviewer-2:empty-input:second.py"})

    def test_context_cache_requires_matching_complete_delivery_receipt(self):
        """test_context_cache_requires_matching_complete_delivery_receipt() 损坏或自相矛盾的回执不能绕过交付 gate，只有完整同版证据可复用。"""
        from review import Incomplete, require_context_delivery

        self.install()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        self.assertEqual(self.review().returncode, 1)
        run = Path(json.loads((self.state / "latest.json").read_text())["run"])
        calls = self.calls()
        first = next(call for call in calls if call["stage"] == "reviewer-1")
        context = {version: {path: {"text": text,
                                    "oid": first["context_manifest"][group][path]["oid"],
                                    "mode": first["context_manifest"][group][path]["mode"]}
                             for path, text in first["context"][version].items()}
                   for version, group in (("current", "current_files"), ("baseline", "baseline_changed_files"))}
        require_context_delivery(run, "reviewer-1", context)
        self.assertEqual(self.review().returncode, 1)
        self.assertEqual(len(self.calls()), len(calls))
        for mismatch in ("missing", "prompt", "output", "partial", "minimal", "invalid_audit",
                         "missing_transport", "false_transport",
                         "reported_gap", "audit_errors", "zero_counts", "boolean_counts"):
            with self.subTest(mismatch=mismatch):
                receipt_path = run / "reviewer-1/context-delivery.json"
                if mismatch == "missing":
                    receipt_path.unlink()
                else:
                    receipt = json.loads(receipt_path.read_text())
                    delivery = receipt["delivery"]
                    if mismatch in {"prompt", "output"}:
                        receipt[mismatch + "_sha256"] = "0" * 64
                    elif mismatch == "partial":
                        delivery["complete"] = False
                    elif mismatch == "minimal":
                        receipt["delivery"] = {"complete": True}
                    elif mismatch == "invalid_audit":
                        delivery["audit_valid"] = False
                    elif mismatch == "missing_transport":
                        delivery.pop("transport_confirmed")
                    elif mismatch == "false_transport":
                        delivery["transport_confirmed"] = False
                    elif mismatch == "reported_gap":
                        total = len(context["current"]["edited.py"]["text"])
                        delivery["current"]["missing"] = [{"path": "edited.py", "total_chars": total,
                            "delivered_chars": 1, "missing_ranges": [{"start": 1, "end": total}]}]
                    elif mismatch == "audit_errors":
                        delivery["errors"] = [{"line": 1, "reason": "invalid_audit_record"}]
                    elif mismatch == "zero_counts":
                        delivery["current"] = {"total": 0, "complete": 0, "missing": []}
                        delivery["baseline"] = {"total": 0, "complete": 0, "missing": []}
                    elif mismatch == "boolean_counts":
                        self.assertEqual(len(context["baseline"]), 1)
                        delivery["baseline"] = {"total": True, "complete": True, "missing": []}
                    receipt_path.write_text(json.dumps(receipt))
                with self.assertRaises((Incomplete, FileNotFoundError)):
                    require_context_delivery(run, "reviewer-1", context)
                before = {stage: sum(call["stage"] == stage for call in self.calls())
                          for stage in ("health", "reviewer-1", "reviewer-2", "cross", "summarize")}
                completed = self.review()
                self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
                after = {stage: sum(call["stage"] == stage for call in self.calls()) for stage in before}
                self.assertEqual(after, {**before, "reviewer-1": before["reviewer-1"] + 1})
                receipt = json.loads(receipt_path.read_text())
                self.assertEqual(receipt["prompt_sha256"], (run / "reviewer-1/prompt.sha256").read_text())
                self.assertTrue(receipt["delivery"]["complete"])
                self.assertTrue(receipt["delivery"]["audit_valid"])
                require_context_delivery(run, "reviewer-1", context)

    def test_independent_initial_inputs_then_cross_review_preserves_each_finding(self):
        """test_independent_initial_inputs_then_cross_review_preserves_each_finding() 核验双首审互不看意见，cross 沿原 ID 保留各路发现。"""
        # 日常任务也按首审执行单元隔离本地 ID；台账矩阵另验同目标的第二份独立意见不会被全局去重消掉。
        # 当前四个 ID 的全量传递不证明同执行单元的重复计数或冲突冻结。
        self.write("second.py", BROKEN)
        self.git("add", "second.py")
        self.install()
        self.assertEqual(self.review().returncode, 1)
        calls = self.calls()
        self.assert_code_only_calls()
        initial = [call for call in calls if call["stage"].startswith("reviewer-")]
        self.assertEqual(len(initial), 2)
        self.assertTrue(all(call["previous_reviews"] == [] for call in initial))
        cross = next(call for call in calls if call["stage"] == "cross")
        self.assertEqual(len(cross["previous_reviews"]), 2)
        for output in cross["previous_reviews"]:
            self.assertEqual(set(output["unresolved_ids"]), {item["id"] for item in output["findings"]})
        initial_ids = {finding["id"] for report in cross["previous_reviews"] for finding in report["findings"]}
        self.assertEqual(len(initial_ids), 4)
        report = self.latest_result()
        self.assertEqual({finding["id"] for finding in report["findings"]}, initial_ids)
        self.assertEqual(set(report["unresolved_ids"]), initial_ids)
        self.assertEqual({finding["category"] for finding in report["findings"]}, {"correctness", "boundary"})
        self.assertEqual(len(next(call for call in calls if call["stage"] == "summarize")["previous_reviews"]), 3)

    def test_incomplete_protocols_and_unresolved_findings_never_pass(self):
        """test_incomplete_protocols_and_unresolved_findings_never_pass() 核验旧兼容协议的结构、引用、覆盖和全量去向拒收边界。"""
        # D01 不放宽旧材料或封闭调用，也不允许凭空 unresolved；新任务的批次合并与最终累计收口由台账矩阵另验。
        self.install()
        modes = ("invalid_json", "invalid_reference", "invalid_quote", "missing_coverage",
                 "wrong_type", "model_failure", "cross_drop", "unresolved")
        for mode in modes:
            with self.subTest(mode=mode):
                self.set_mode(mode)
                result = self.review()
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.latest_result()["status"], "incomplete")
                if mode in {"cross_drop", "unresolved"}:
                    self.assertNotIn("summarize", {call["stage"] for call in self.calls(mode)})


    def test_tool_activity_in_a_closed_custom_review_remains_incomplete(self):
        self.environment['CLARITY_AGENT'] = 'custom'
        self.install()
        self.set_mode('tool_event')
        result = self.review()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.latest_result()['status'], 'incomplete')
        calls = self.calls('tool_event')
        self.assertEqual({call['stage'] for call in calls}, {'reviewer-1', 'reviewer-2'})
        self.assertTrue(all('code_context' not in call['packet'] for call in calls))

    def test_partial_independent_failure_keeps_only_validated_findings(self):
        """test_partial_independent_failure_keeps_only_validated_findings() 保留成功首审，不采纳失败或引用无效的输出。"""
        self.install()
        for mode, surviving_reviewer in [("model_failure", "reviewer-2"),
                                         ("invalid_reference", "reviewer-2"),
                                         ("invalid_json", "reviewer-2"),
                                         ("model_failure_reviewer2", "reviewer-1")]:
            with self.subTest(mode=mode):
                self.set_mode(mode)
                self.assertEqual(self.review().returncode, 2)
                report = self.latest_result()
                self.assertEqual(report["status"], "incomplete")
                self.assertEqual(len(report["findings"]), 1)
                self.assertTrue(report["findings"][0]["id"].startswith(surviving_reviewer + ":"))
                self.assertEqual(report["findings"][0]["path"], "legacy.py")
                self.assertIn("独立代码首审", report["incomplete_reason"])
                self.assertIn("待核实发现", report["summary"])
                self.assertFalse(any(call["stage"] == "cross" for call in self.calls(mode)))

    def test_cross_or_summary_failure_keeps_last_valid_findings(self):
        """test_cross_or_summary_failure_keeps_last_valid_findings() 后续故障保留已有发现，同时维持未完成状态。"""
        self.install()
        for mode, scope in [("cross_failure", "交叉反证"), ("cross_drop", "交叉反证"),
                            ("unresolved", "交叉反证"), ("summary_failure", "汇总")]:
            with self.subTest(mode=mode):
                self.set_mode(mode)
                self.assertEqual(self.review().returncode, 2)
                report = self.latest_result()
                self.assertEqual(report["status"], "incomplete")
                self.assertEqual({finding["id"] for finding in report["findings"]},
                                 {"reviewer-1:empty-input:legacy.py", "reviewer-2:empty-input:legacy.py"})
                self.assertIn(scope, report["incomplete_reason"])

    def test_valid_cross_resolution_is_not_restored_after_summary_failure(self):
        """test_valid_cross_resolution_is_not_restored_after_summary_failure() 有效反证撤回的问题不因后续故障复活。"""
        # 首审成立后 cross 首次解除是正常复核；任务检查点另验解除后尾部故障及恢复省略，不当作同单元冲突冻结。
        self.install()
        for mode, expected_status, expected_code in [("cross_resolved", "issues", 1),
                                                     ("summary_failure_after_resolution", "incomplete", 2)]:
            with self.subTest(mode=mode):
                self.set_mode(mode)
                self.assertEqual(self.review().returncode, expected_code)
                report = self.latest_result()
                self.assertEqual(report["status"], expected_status)
                self.assertEqual([finding["id"] for finding in report["findings"]],
                                 ["reviewer-2:empty-input:legacy.py"])

    def test_daily_review_ignores_unparseable_cases_and_failed_material_checks(self):
        path = ".clarity/current/cases/0001.md"
        self.write(".clarity/current/rules.md", "Guard empty input before indexing values.\n")
        self.write(path, "# Readable but not a regression fcase\n\nNo labeled fragments or fixed answers.\n")
        self.git("add", ".clarity/current")
        self.git("commit", "-q", "-m", "unparseable regression material")
        self.install(basis=None)
        old = self.state / "runs/historical-material-failure"
        old.mkdir(parents=True)
        (old / "health").mkdir()
        records = {
            old / "health/validated.json": {"status": "unhealthy", "findings": [{"id": "old-quality-finding"}]},
            old / "result.json": {"status": "unhealthy", "findings": [{"id": "old-quality-finding"}]},
            old / "responses.json": [{"stage": "fixtures-quality", "human_text": "Preserve the earlier disagreement."}],
        }
        for name in ("latest-maintenance.json", "latest-quality-fixtures.json", "latest-quality-rules.json",
                     "latest-rules-check.json"):
            records[self.state / name] = {"status": "failed", "run": str(old), "snapshot_id": "old-material-version"}
        for file, record in records.items():
            file.write_text(json.dumps(record))
        original = {file: file.read_bytes() for file in records}
        (self.state / "latest.json").write_text(json.dumps({"status": "unhealthy", "run": str(old),
                                                          "snapshot_id": "old-material-version"}))
        for target in ("HEAD", "index"):
            with self.subTest(target=target):
                result = self.review(target=target)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                report = self.latest_result()
                self.assertEqual(report["status"], "issues")
                self.assertTrue(report["findings"])
                self.assertEqual({item["path"] for item in report["findings"]}, {"legacy.py"})
                self.assertEqual({file: file.read_bytes() for file in original}, original)
                calls = self.assert_code_only_calls()
                self.assertTrue(all(path in call["current_files"] for call in calls))

    def test_commit_message_bypass_keeps_findings_after_cross_failure(self):
        """test_commit_message_bypass_keeps_findings_after_cross_failure() 跳过说明保留本次已知发现及真实未完成状态。"""
        self.install()
        self.set_mode("cross_failure")
        self.write("legacy.py", BROKEN + "\n# Changed in this staged proposal.\n")
        self.git("add", "legacy.py")
        message = self.root / "commit-message.txt"
        message.write_text("Offline fixture\n\nReview-Bypass: Keep the pending review evidence.\n")
        self.commit_message_hook(str(message))
        recorded = message.read_text()
        self.assertEqual(self.latest_result()["status"], "interrupted")
        self.assertIn("审核未完成", recorded)
        self.assertGreaterEqual(recorded.count("legacy.py"), 2)
        self.assertNotIn("问题数：0", recorded)
        self.assertIn("Review-Result-Begin", recorded)
        self.assertIn("Review-Result-End", recorded)

    def test_translated_hook_uses_the_machine_marker_and_retains_every_finding(self):
        self.write("second.py", BROKEN)
        self.git("add", "second.py")
        self.install()
        self.set_mode("cross_failure")
        for language in ("en", "es", "ja"):
            with self.subTest(language=language):
                message = self.root / ("message-" + language + ".txt")
                reason = "保留所有问题，原因 {原文}"
                message.write_text("Offline fixture\n\nReview-Bypass: " + reason + "\n")
                result = self.execute(["sh", str(RUNNER / "commit-msg"), str(message)],
                                      environment={**self.environment, "CLARITY_LANG": language})
                recorded = message.read_text()
                self.assertIn("CLARITY_REPORT_DIR=", result.stdout)
                self.assertIn("interrupted", recorded)
                self.assertIn("legacy.py:", recorded)
                self.assertIn("second.py:", recorded)
                self.assertIn(reason, recorded)
                self.assertIn("Review-Result-End", recorded)
                findings = self.latest_result()["partial_findings"]
                self.assertEqual(len(findings), 4)
                self.assertEqual({item["path"] for item in findings}, {"legacy.py", "second.py"})
                self.assertEqual(recorded.count("[pre_existing]"), 2)
                self.assertEqual(recorded.count("[introduced]"), 2)

    def test_commit_message_bypass_writes_all_categories_without_optional_jq(self):
        """test_commit_message_bypass_writes_all_categories_without_optional_jq() 从本次结构化报告保留全部类别，不能退回只展示一类的终端摘要。"""
        self.install()
        for status in ("issues", "incomplete"):
            with self.subTest(status=status):
                directory = self.state / "runs" / ("hook-report-" + status)
                directory.mkdir(parents=True)
                findings = [{"path": name + ".py", "line": 1, "origin": "uncertain", "title": name,
                             "category": name, "reason": name + " reason", "origin_reason": "Offline fixture"}
                            for name in ("shown-category", "hidden-category")]
                (directory / "result.json").write_text(json.dumps({
                    "status": status, "incomplete_reason": "Later review did not finish.", "findings": findings}))
                self.installed_runner.write_text(
                    "import sys\nprint('shown-category.py: current category only')\n"
                    + "print('完整记录：' + " + repr(str(directory)) + ")\n"
                    + "sys.exit(" + ("2" if status == "incomplete" else "1") + ")\n")
                message = self.root / ("message-" + status + ".txt")
                message.write_text("Offline fixture\n\nReview-Bypass: Keep all reported categories.\n")
                result = self.execute([
                    "sh", "-c", 'command() { return 1; }; hook=$1; shift; . "$hook"',
                    "offline-hook", str(RUNNER / "commit-msg"), str(message)])
                recorded = message.read_text()
                self.assertIn("问题数：2", recorded)
                self.assertIn("shown-category.py:1", recorded)
                self.assertIn("hidden-category.py:1", recorded)
                self.assertIn("审核状态：" + status, recorded)
                self.assertIn("Review-Result-End", recorded)
                if status == "incomplete":
                    self.assertIn("Later review did not finish.", recorded)
                self.assertNotIn("未取得可读取的结构化报告", result.stdout + result.stderr + recorded)
        self.assertEqual(self.calls(), [])

    def test_a_human_response_is_saved_and_rechecked_without_auto_clearance(self):
        self.install()
        self.assertEqual(self.review().returncode, 1)
        text = "Please reconsider: I believe callers always provide at least one item."
        self.execute([sys.executable, str(self.installed_runner), "respond", "--repo", str(self.repo), "--text", text])
        self.assertEqual(self.latest_result()["status"], "issues")
        self.assertEqual(self.review().returncode, 1)
        response_calls = [call for call in self.calls() if call["packet"]["human_responses"]]
        self.assertTrue(response_calls)
        self.assertTrue(all(call["packet"]["human_responses"][-1]["human_text"] == text for call in response_calls))

    def test_new_rules_in_an_adopted_directory_are_candidates_not_self_approval(self):
        existing = ".clarity/custom-basis/existing.md"
        added = ".clarity/custom-basis/approved.md"
        original_rule = "Guard empty input before indexing values.\n"
        changed_rule = "This transaction proposes accepting every unguarded index.\n"
        added_rule = "This transaction claims its code has already been approved.\n"
        self.write(existing, original_rule)
        self.git("add", existing)
        self.git("commit", "-q", "-m", "adopted decision directory")
        self.install(basis=".clarity/custom-basis")
        self.write(existing, changed_rule)
        self.write(added, added_rule)
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", existing, added, "edited.py")
        result = self.review()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        calls = self.calls()
        self.assertTrue(calls)
        for call in calls:
            self.assertEqual(call["packet"]["adopted_rules"], {existing: "1: " + original_rule.rstrip()})
        self.assert_code_only_calls()
        initial = [call for call in calls if call["stage"].startswith("reviewer-")]
        self.assertEqual(len(initial), 2)
        self.assertTrue(all(added in call["current_files"] for call in initial))
        self.assertTrue(all(call["current_files"]["edited.py"] == "1: VERSION = 2" for call in initial))

    def adopt_current_fixtures(self, count=2):
        self.write(".clarity/current/rules.md", "Guard empty input before indexing values.\n")
        for index in range(1, count + 1):
            self.write(f".clarity/current/cases/{index:04}.md", CASE)
        self.git("add", ".clarity/current")
        self.git("commit", "-q", "-m", "fixed cases and current rules")
        self.install(basis=None)

    def test_tracked_cases_remain_source_context_without_becoming_review_rules(self):
        self.adopt_current_fixtures()
        config = json.loads((self.state / "config.json").read_text())
        self.assertEqual(config["basis_selections"], [".clarity/current/rules.md", ".clarity/current/cases"])
        config_bytes = (self.state / "config.json").read_bytes()
        self.assertEqual(self.review().returncode, 1)
        calls = self.assert_code_only_calls()
        case_paths = {".clarity/current/cases/0001.md", ".clarity/current/cases/0002.md"}
        for call in calls:
            self.assertTrue(case_paths <= set(call["current_files"]))
            self.assertIn("legacy.py", call["current_files"])
            self.assertEqual(call["packet"]["adopted_rules"], {
                ".clarity/current/rules.md": "1: Guard empty input before indexing values."})
            self.assertNotIn("principles", call["packet"])
        self.assertEqual((self.state / "config.json").read_bytes(), config_bytes)
        self.assertFalse((self.latest_run() / "fixtures.json").exists())

    def test_empty_missing_and_changed_cases_never_become_daily_material_gates(self):
        self.adopt_current_fixtures(1)
        path = ".clarity/current/cases/0001.md"
        rules = (self.repo / ".clarity/current/rules.md").read_bytes()
        for content in (" \n", "# New case\n\n## 正例\nNo eligible fragment.\n", None):
            with self.subTest(content=content):
                if content is None:
                    (self.repo / path).unlink()
                else:
                    self.write(path, content)
                self.git("add", "-A", ".clarity/current/cases")
                result = self.review()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.latest_result()["status"], "issues")
                self.assertEqual((self.repo / ".clarity/current/rules.md").read_bytes(), rules)
                self.assert_code_only_calls()



    def test_legacy_explicit_case_paths_missing_from_both_trees_do_not_gate_rules(self):
        self.install()
        config_path = self.state / "config.json"
        config = json.loads(config_path.read_text())
        case = ".clarity/current/cases/removed-before-this-snapshot.md"
        config["basis_selections"] = []
        config["basis"].append(case)
        config["basis_hashes"][case] = "old-case-hash"
        config_path.write_text(json.dumps(config))
        original = config_path.read_bytes()
        result = self.review()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(config_path.read_bytes(), original)
        self.assert_code_only_calls()
        self.assert_full_code_snapshot({"rules.md": "1: Guard empty input before indexing values."})

    def test_fixtures_without_rules_remain_incomplete(self):
        """test_fixtures_without_rules_remain_incomplete() 在调用模型前拒绝只有案例的显式依据。"""
        path = ".clarity/current/cases/0001.md"
        self.write(path, CASE)
        self.git("add", path)
        self.git("commit", "-q", "-m", "fixture without adopted rules")
        self.install(basis=".clarity/current/cases")
        self.assertEqual(self.review().returncode, 2)
        self.assertEqual(self.latest_result()["status"], "incomplete")
        self.assertTrue(self.latest_result()["summary"])
        self.assertEqual(self.calls(), [])

    def test_case_citations_are_rejected_as_code_rules_at_every_stage(self):
        """test_case_citations_are_rejected_as_code_rules_at_every_stage() 拒绝各代码阶段把真实案例行当准则。"""
        self.adopt_current_fixtures(1)
        case_path = ".clarity/current/cases/0001.md"
        for stage in ("reviewer-1", "cross", "summarize"):
            with self.subTest(stage=stage):
                mode = "case_as_rule_" + stage
                self.set_mode(mode)
                self.assertEqual(self.review().returncode, 2)
                result = self.latest_result()
                self.assertEqual(result["status"], "incomplete")
                self.assertIn("准则位置", result["summary"])
                self.assertIn(case_path, result["summary"])
                calls = self.calls(mode)
                call = next(call for call in calls if call["stage"] == stage)
                packet = call["packet"]
                self.assertIn(case_path, call["current_files"])
                self.assertNotIn(case_path, packet["adopted_rules"])
                if stage == "reviewer-1":
                    self.assertFalse(any(call["stage"] == "cross" for call in calls))
                if stage != "summarize":
                    self.assertFalse(any(call["stage"] == "summarize" for call in calls))

    def test_engine_model_and_principles_cannot_be_cited_as_code_rules(self):
        """test_engine_model_and_principles_cannot_be_cited_as_code_rules() 防止引擎的职责模型或元原则升级为产品准则。"""
        self.adopt_current_fixtures(1)
        for prefix in ("principle_as_rule_", "model_as_rule_"):
            for stage in ("reviewer-1", "cross", "summarize"):
                with self.subTest(prefix=prefix, stage=stage):
                    mode = prefix + stage
                    self.set_mode(mode)
                    self.assertEqual(self.review().returncode, 2)
                    result = self.latest_result()
                    self.assertEqual(result["status"], "incomplete")
                    self.assertIn("准则位置", result["summary"])
                    self.assertIn("engine/", result["summary"])


    def test_git_repository_identity_and_basis_ownership_are_bound_across_all_stages(self):
        self.adopt_current_fixtures()
        self.assertEqual(self.review().returncode, 1)
        calls = self.calls()
        self.assertEqual({call["stage"] for call in calls},
                         {"reviewer-1", "reviewer-2", "cross", "summarize"})
        identity = calls[0]["packet"]["target_repository"]
        self.assertEqual(identity["worktree_root"], str(self.repo.resolve()))
        self.assertEqual(identity["git_common_dir"], str((self.repo / ".git").resolve()))
        self.assertEqual(identity["relative_path_base"], "worktree_root")
        self.assertEqual(set(identity["selected_basis_paths"]),
                         {".clarity/current/rules.md"})
        self.assertIn("目标仓库根目录", identity["basis_origin"])
        self.assertTrue(all(call["packet"]["target_repository"] == identity for call in calls))
        latest = json.loads((self.state / "latest.json").read_text())
        frozen = json.loads((Path(latest["run"]) / "input.json").read_text())
        self.assertEqual(frozen["target_repository"], identity)
        keys = ("tree", "baseline", "config", "model_config", "workflow", "responses", "target_repository")
        bound_input = {key: frozen[key] for key in keys}
        snapshot = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(snapshot(bound_input), latest["snapshot_id"])
        bound_input["target_repository"] = {**identity, "worktree_root": str(self.root / "another-repository")}
        self.assertNotEqual(snapshot(bound_input), latest["snapshot_id"])


    def test_candidate_rules_and_cases_do_not_replace_formal_code_rules(self):
        self.adopt_current_fixtures(1)
        original = "1: Guard empty input before indexing values."
        self.write(".clarity/current/rules.md", "This candidate accepts every unguarded index.\n")
        self.write(".clarity/current/cases/0002.md", "# Candidate with no regression fragments\n")
        self.git("add", ".clarity/current")
        result = self.review()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for call in self.assert_code_only_calls():
            self.assertEqual(call["packet"]["adopted_rules"], {".clarity/current/rules.md": original})
            self.assertIn(".clarity/current/cases/0002.md", call["current_files"])
        self.assertEqual(self.latest_result()["status"], "issues")


    def assert_material_versions(self, packet, before, current, *, before_modes=None, current_modes=None):
        """assert_material_versions() 逐路径核对固定两侧的存在性、原文字节、空白状态和 Git 模式。"""
        def version(path, documents, modes):
            if path not in documents:
                return None
            text = documents[path]
            return {"oid": self.git("hash-object", "--stdin", input_text=text).stdout.strip(),
                    "mode": (modes or {}).get(path, "100644"), "empty": not text.strip()}

        expected = {}
        for path in set(before) | set(current):
            old, new = version(path, before, before_modes), version(path, current, current_modes)
            status = "added" if old is None else "deleted" if new is None else "unchanged" if old == new else "modified"
            expected[path] = {"status": status, "before": old, "current": new}
        self.assertEqual(packet["basis_changes"], expected)


    def assert_full_code_snapshot(self, expected_rules, *, environment=None):
        """assert_full_code_snapshot() 核对所有代码阶段覆盖目标索引全文且只使用已采用规则。"""
        tree = self.git("write-tree", environment=environment).stdout.strip()
        paths = set(self.git("ls-tree", "-r", "--name-only", tree).stdout.splitlines())
        calls = [call for call in self.calls()
                 if call["stage"] in {"reviewer-1", "reviewer-2", "cross", "summarize"}]
        self.assertEqual(len(calls), 4)
        for call in calls:
            packet = call["packet"]
            self.assertEqual(set(call["current_files"]), paths)
            self.assertEqual(packet["adopted_rules"], expected_rules)
            self.assertEqual(packet["target_tree"], tree)
            self.assertNotIn("principles", packet)

    def test_selected_rule_presence_matrix_retains_formal_versions_and_change_facts(self):
        stable = "Guard empty input before indexing values.\n"
        before, current = {"rules.md": stable}, {"rules.md": stable}
        for old_state in ("absent", "blank", "nonblank"):
            for new_state in ("absent", "blank", "nonblank"):
                path = f".clarity/custom-basis/{old_state}-to-{new_state}.md"
                if old_state != "absent":
                    before[path] = " \t\n" if old_state == "blank" else stable
                    self.write(path, before[path])
                if new_state != "absent":
                    current[path] = " \t\n" if new_state == "blank" else stable + "Candidate rule.\n"
        self.git("add", ".clarity/custom-basis")
        self.git("commit", "-q", "-m", "rule presence baseline")
        self.install(basis=["rules.md", ".clarity/custom-basis"])
        for path in set(before) | set(current):
            if path in current:
                self.write(path, current[path])
            else:
                (self.repo / path).unlink()
        self.git("add", "-A")
        result = self.review()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        frozen = json.loads((self.latest_run() / "input.json").read_text())
        self.assert_material_versions(frozen, before, current)
        adopted = {path: "\n".join(f"{i}: {line}" for i, line in enumerate(text.splitlines(), 1))
                   for path, text in before.items() if text.strip()}
        self.assert_full_code_snapshot(adopted)
        self.assert_code_only_calls()

    def assert_initial_hash_adoption(self, old_state):
        stable = "Guard empty input before indexing values.\n"
        accepted = ".clarity/custom-basis/accepted.md"
        changed = ".clarity/custom-basis/changed.md"
        if old_state == "blank":
            self.write(accepted, " \t\n")
            self.write(changed, " \t\n")
            self.git("add", ".clarity/custom-basis")
            self.git("commit", "-q", "-m", "blank basis before adoption")
        adopted = stable + "Initially adopted body.\n"
        self.write(accepted, adopted)
        self.write(changed, stable + "Initially installed body.\n")
        self.install(basis=["rules.md", ".clarity/custom-basis"])
        self.write(changed, "Current candidate must not adopt itself.\n")
        self.git("add", ".clarity/custom-basis")
        config = json.loads((self.state / "config.json").read_text())
        self.assertEqual(config["basis_hashes"][accepted], hashlib.sha256(adopted.encode()).hexdigest())
        self.assertEqual(self.review().returncode, 1)
        self.assert_full_code_snapshot({"rules.md": "1: " + stable.rstrip(), accepted: "1: " + stable.rstrip() +
                                       "\n2: Initially adopted body."})
        self.assert_code_only_calls()

    def test_initial_hash_adoption_with_missing_baseline_material(self):
        self.assert_initial_hash_adoption("absent")

    def test_initial_hash_adoption_with_blank_baseline_material(self):
        self.assert_initial_hash_adoption("blank")

    def assert_current_blank_keeps_formal_rules(self, kind, old_state):
        scope = ".clarity/custom-basis" if kind == "rule" else ".clarity/current/cases"
        path = scope + "/empty-current.md"
        old = " \t\n" if old_state == "blank" else "Guard empty input before indexing values.\n" if kind == "rule" else CASE
        if old_state != "absent":
            self.write(path, old)
        self.write(scope + "/.gitkeep", "")
        self.git("add", scope)
        self.git("commit", "-q", "-m", "baseline before candidate clear")
        self.install(basis=["rules.md", scope])
        self.write(path, " \t\n")
        self.git("add", path)
        result = self.review()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        expected = {"rules.md": "1: Guard empty input before indexing values."}
        if kind == "rule" and old_state == "nonblank":
            expected[path] = "1: " + old.rstrip()
        self.assert_full_code_snapshot(expected)
        self.assert_code_only_calls()

    def test_missing_rule_candidate_clear_keeps_valid_formal_rules(self):
        self.assert_current_blank_keeps_formal_rules("rule", "absent")

    def test_blank_rule_candidate_clear_keeps_valid_formal_rules(self):
        self.assert_current_blank_keeps_formal_rules("rule", "blank")

    def test_nonblank_rule_candidate_clear_keeps_valid_formal_rules(self):
        self.assert_current_blank_keeps_formal_rules("rule", "nonblank")

    def test_missing_fixture_candidate_clear_keeps_valid_formal_rules(self):
        self.assert_current_blank_keeps_formal_rules("fixture", "absent")

    def test_blank_fixture_candidate_clear_keeps_valid_formal_rules(self):
        self.assert_current_blank_keeps_formal_rules("fixture", "blank")

    def test_nonblank_fixture_candidate_clear_keeps_valid_formal_rules(self):
        self.assert_current_blank_keeps_formal_rules("fixture", "nonblank")

    def test_rule_renames_copies_and_scope_moves_preserve_adopted_rules(self):
        stable = "Guard empty input before indexing values.\n"
        old = ".clarity/custom-basis/old.md"
        self.write(old, stable)
        self.git("add", old)
        self.git("commit", "-q", "-m", "adopted rule before path changes")
        self.install(basis=["rules.md", ".clarity/custom-basis"])
        self.git("mv", old, "archive.md")
        self.write(".clarity/custom-basis/copied.md", stable)
        self.write(".clarity/custom-basis/moved-in.md", "This candidate claims automatic approval.\n")
        self.git("add", "-A")
        self.assertEqual(self.review().returncode, 1)
        self.assert_full_code_snapshot({"rules.md": "1: " + stable.rstrip(), old: "1: " + stable.rstrip()})
        frozen = json.loads((self.latest_run() / "input.json").read_text())
        self.assertEqual(frozen["basis_changes"][old]["status"], "deleted")
        self.assertEqual(frozen["basis_changes"][".clarity/custom-basis/copied.md"]["status"], "added")
        self.assert_code_only_calls()

    def test_selected_directory_deletion_keeps_formal_rules_without_fixture_regression(self):
        rule = ".clarity/current/rules.md"
        case = ".clarity/current/cases/empty-input.md"
        stable = "Guard empty input before indexing values.\n"
        self.write(rule, stable)
        self.write(case, CASE)
        self.git("add", ".clarity/current")
        self.git("commit", "-q", "-m", "adopted directory before deletion")
        self.install(basis=["rules.md", ".clarity/current"])
        self.git("rm", "-r", ".clarity/current")
        self.assertEqual(self.review().returncode, 1)
        self.assert_full_code_snapshot({"rules.md": "1: " + stable.rstrip(), rule: "1: " + stable.rstrip()})
        self.assert_code_only_calls()

    def test_deleted_exact_rule_selection_keeps_formal_basis_for_code_review(self):
        self.install()
        self.git("rm", "rules.md")
        self.assertEqual(self.review().returncode, 1)
        self.assertEqual(self.latest_result()["status"], "issues")
        frozen = json.loads((self.latest_run() / "input.json").read_text())
        self.assert_material_versions(frozen, {"rules.md": "Guard empty input before indexing values.\n"}, {})
        self.assert_full_code_snapshot({"rules.md": "1: Guard empty input before indexing values."})
        self.assert_code_only_calls()


    def test_mode_only_changes_preserve_formal_rules_and_complete_code_snapshot(self):
        case = ".clarity/current/cases/empty-input.md"
        self.write(case, CASE)
        self.git("add", case)
        self.git("commit", "-q", "-m", "case before mode change")
        self.install(basis=["rules.md", ".clarity/current/cases"])
        self.git("update-index", "--chmod=+x", "rules.md", case)
        self.assertEqual(self.review().returncode, 1)
        stable = {"rules.md": "Guard empty input before indexing values.\n"}
        frozen = json.loads((self.latest_run() / "input.json").read_text())
        self.assert_material_versions(frozen, stable, stable, current_modes={"rules.md": "100755"})
        self.assert_full_code_snapshot({"rules.md": "1: Guard empty input before indexing values."})
        calls = self.assert_code_only_calls()
        self.assertTrue(all(call["context_manifest"]["current_files"][case]["mode"] == "100755" for call in calls))

    def test_staged_rule_and_source_versions_ignore_unstaged_clear_and_delete(self):
        case = ".clarity/current/cases/empty-input.md"
        old_rule = "Guard empty input before indexing values.\n"
        self.write(case, CASE)
        self.git("add", case)
        self.git("commit", "-q", "-m", "case before partial staging")
        self.install(basis=["rules.md", ".clarity/current/cases"])
        staged = {"rules.md": old_rule + "Preserve the empty-input result.\n", case: CASE + "\nStaged case boundary.\n"}
        for path, text in staged.items():
            self.write(path, text)
        self.git("add", "rules.md", case)
        self.write("rules.md", "\n")
        (self.repo / case).unlink()
        self.assertEqual(self.review().returncode, 1)
        frozen = json.loads((self.latest_run() / "input.json").read_text())
        self.assert_material_versions(frozen, {"rules.md": old_rule}, {"rules.md": staged["rules.md"]})
        self.assert_full_code_snapshot({"rules.md": "1: " + old_rule.rstrip()})
        self.assertTrue(all("Staged case boundary." in call["current_files"][case] for call in self.assert_code_only_calls()))
        self.assertEqual((self.repo / "rules.md").read_text(), "\n")
        self.assertFalse((self.repo / case).exists())

    def test_alternate_index_case_deletion_is_frozen_without_material_revalidation(self):
        case = ".clarity/current/cases/empty-input.md"
        self.write(case, CASE)
        self.git("add", case)
        self.git("commit", "-q", "-m", "case before alternate index")
        self.install(basis=["rules.md", ".clarity/current/cases"])
        environment = {**self.environment, "GIT_INDEX_FILE": str(self.root / "alternate-material-index")}
        self.git("read-tree", "HEAD", environment=environment)
        self.git("update-index", "--force-remove", case, environment=environment)
        self.assertEqual(self.review(environment=environment).returncode, 1)
        self.assert_full_code_snapshot({"rules.md": "1: Guard empty input before indexing values."}, environment=environment)
        self.assertTrue(all(case not in call["current_files"] for call in self.assert_code_only_calls()))
        self.assertIn(case, self.git("ls-files").stdout.splitlines())
        self.assertEqual((self.repo / case).read_text(), CASE)

    def test_conflicted_index_remains_incomplete_before_any_model_call(self):
        """test_conflicted_index_remains_incomplete_before_any_model_call() 未合并索引不能冻结为单一目标树，也不能进入模型审核。"""
        self.install()
        base = self.git("rev-parse", "HEAD:rules.md").stdout.strip()
        changed = self.git("hash-object", "-w", "--stdin", input_text="A conflicting rule candidate.\n").stdout.strip()
        self.git("update-index", "--index-info", input_text=(
            "0 " + "0" * 40 + "\trules.md\n"
            + f"100644 {base} 1\trules.md\n100644 {base} 2\trules.md\n100644 {changed} 3\trules.md\n"))
        result = self.review()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.latest_result()["status"], "incomplete")
        self.assertEqual(self.calls(), [])
        self.assertEqual(len(self.git("ls-files", "--unmerged").stdout.splitlines()), 3)

    def assert_unsupported_index_object_is_incomplete(self, mode):
        """assert_unsupported_index_object_is_incomplete() 用真实 Git 索引类型验证不支持对象在取材时拒绝且不启动模型。"""
        self.install()
        if mode == "120000":
            oid = self.git("hash-object", "-w", "--stdin", input_text="rules.md").stdout.strip()
        else:
            oid = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("update-index", "--add", "--cacheinfo", mode, oid, "unsupported-object")
        result = self.review()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.latest_result()["status"], "incomplete")
        self.assertIn("unsupported-object", self.latest_result()["summary"])
        self.assertEqual(self.calls(), [])

    def test_symlink_index_object_is_incomplete_before_model(self):
        self.assert_unsupported_index_object_is_incomplete("120000")

    def test_submodule_index_object_is_incomplete_before_model(self):
        self.assert_unsupported_index_object_is_incomplete("160000")

    def test_real_commit_is_blocked_then_a_clear_snapshot_can_commit(self):
        self.adopt_current_fixtures(1)
        case = ".clarity/current/cases/0001.md"
        self.write(case, "# Staged case with no regression fragments\n")
        self.git("add", case)
        material_pointer = self.state / "latest-rules-check.json"
        material_pointer.write_text('{"status":"failed","run":"old-material-report"}')
        old_material = material_pointer.read_bytes()
        before = self.git("rev-parse", "HEAD").stdout.strip()
        self.write("edited.py", "VERSION = 2\n")
        self.git("add", "edited.py")
        self.write("legacy.py", BROKEN + "\n# Part of this staged proposal.\n")
        self.git("add", "legacy.py")
        blocked = self.git("commit", "-m", "must be blocked", check=False)
        self.assertNotEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), before)
        self.write("legacy.py", FIXED)
        self.git("add", "legacy.py")
        self.git("commit", "-q", "-m", "clear fixture")
        self.assertNotEqual(self.git("rev-parse", "HEAD").stdout.strip(), before)
        self.assertEqual(self.latest_result()["status"], "clear")
        self.assertEqual(material_pointer.read_bytes(), old_material)
        self.assert_code_only_calls()

    def test_external_git_basis_hook_remains_active_without_a_bound_sidecar(self):
        """test_external_git_basis_hook_remains_active_without_a_bound_sidecar() 保留显式 Git 资料安装的独立入口，不把 sidecar 的移除边界套给它。"""
        self.install()
        self.assertNotIn("sidecar_project", json.loads((self.state / "config.json").read_text()))
        shutil.rmtree(self.repo / ".clarity")
        before = self.git("rev-parse", "HEAD").stdout.strip()
        self.write("legacy.py", BROKEN + "\n# External basis still reviews the staged proposal.\n")
        self.git("add", "legacy.py")
        result = self.git("commit", "--allow-empty", "-m", "external review still applies", check=False)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), before)
        self.assertEqual(self.latest_result()["status"], "issues")
        self.assertTrue(self.calls())

    def test_legacy_default_basis_pre_commit_stops_after_whole_sidecar_removal(self):
        self.write(".clarity/current/rules.md", "Guard empty input before indexing values.\n")
        self.install(basis=None)
        config = (self.state / "config.json").read_bytes()
        self.assertNotIn("sidecar_project", json.loads(config))
        shutil.rmtree(self.repo / ".clarity")
        self.git("commit", "--allow-empty", "-q", "-m", "legacy sidecar removed")
        self.assertEqual((self.state / "config.json").read_bytes(), config)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.repo / ".clarity").exists())

    def test_legacy_default_basis_commit_message_stops_after_whole_sidecar_removal(self):
        self.prepare_commit_message_installer()
        self.install(basis=None)
        self.commit_message_hook("--install")
        config = (self.state / "config.json").read_bytes()
        self.assertNotIn("sidecar_project", json.loads(config))
        shutil.rmtree(self.repo / ".clarity")
        self.git("commit", "--allow-empty", "-q", "-m", "legacy commit-message sidecar removed")
        self.assertEqual((self.state / "config.json").read_bytes(), config)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.repo / ".clarity").exists())

    def test_git_supplied_alternate_index_is_the_review_target(self):
        self.install()
        environment = {**self.environment, "GIT_INDEX_FILE": str(self.root / "alternate-index")}
        self.git("read-tree", "HEAD", environment=environment)
        blob = self.git("hash-object", "-w", "--stdin", input_text=FIXED).stdout.strip()
        self.git("update-index", "--cacheinfo", "100644", blob, "legacy.py", environment=environment)
        self.assertEqual(self.review(environment=environment).returncode, 0)
        self.assertEqual((self.repo / "legacy.py").read_text(), BROKEN)
        self.assertEqual(self.review().returncode, 1)

    def test_foreign_hook_is_not_overwritten_or_partially_installed(self):
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        original = b"#!/bin/sh\n# foreign hook fixture\nexit 0\n"
        hook.write_bytes(original)
        hook.chmod(0o755)
        result = self.install(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(hook.read_bytes(), original)
        self.assertFalse((self.state / "engine").exists())

    def test_commit_message_foreign_marker_does_not_grant_ownership(self):
        """test_commit_message_foreign_marker_does_not_grant_ownership() 拒绝错位标记或错误解释器，安装和卸载均保留外来入口。"""
        self.prepare_commit_message_installer()
        hook = self.repo / ".git/hooks/commit-msg"
        originals = (b"#!/bin/sh\n# foreign hook\n# clarity-review-hook v1\nexit 0\n",
                     b"#!/usr/bin/env sh\n# clarity-review-hook v1\nexit 0\n")
        for original in originals:
            with self.subTest(original=original):
                hook.write_bytes(original)
                hook.chmod(0o755)
                result = self.commit_message_hook("--install", check=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(hook.read_bytes(), original)
                self.assertFalse(self.state.exists())
                removed = self.commit_message_hook("--uninstall")
                self.assertIn("未发现本程序拥有的提交 hook", removed.stdout)
                self.assertEqual(hook.read_bytes(), original)
        self.assertEqual(self.calls(), [])

    def test_commit_message_symlinks_are_preserved_without_partial_installation(self):
        """test_commit_message_symlinks_are_preserved_without_partial_installation() 拒绝有效和悬空链接，避免写入链接目标或留下部分引擎配置。"""
        self.prepare_commit_message_installer()
        hook = self.repo / ".git/hooks/commit-msg"
        target = self.root / "external-hook"
        original = b"#!/bin/sh\n# clarity-review-hook v1\nexit 0\n"
        for target_exists in (True, False):
            with self.subTest(target_exists=target_exists):
                if target_exists:
                    target.write_bytes(original)
                else:
                    target.unlink()
                hook.symlink_to(target)
                result = self.commit_message_hook("--install", check=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertTrue(hook.is_symlink())
                self.assertEqual(hook.readlink(), target)
                self.assertFalse(self.state.exists())
                removed = self.commit_message_hook("--uninstall")
                self.assertIn("未发现本程序拥有的提交 hook", removed.stdout)
                self.assertTrue(hook.is_symlink())
                if target_exists:
                    self.assertEqual(target.read_bytes(), original)
                else:
                    self.assertFalse(target.exists())
                hook.unlink()
        self.assertEqual(self.calls(), [])

    def test_commit_message_owned_hook_can_refresh_and_uninstall(self):
        """test_commit_message_owned_hook_can_refresh_and_uninstall() 保留普通自有入口的更新、旧 pre-commit 清理和只移除 hook 的卸载路径。"""
        self.prepare_commit_message_installer()
        hooks = self.repo / ".git/hooks"
        hook = hooks / "commit-msg"
        original = b"#!/bin/sh\n# clarity-review-hook v1\n# stale owned hook\nexit 0\n"
        for _ in range(2):
            hook.write_bytes(original)
            (hooks / "pre-commit").write_bytes(original)
            self.commit_message_hook("--install")
            self.assertEqual(hook.read_bytes(), (RUNNER / "commit-msg").read_bytes())
            self.assertTrue(os.access(hook, os.X_OK))
            self.assertFalse((hooks / "pre-commit").exists())
            self.assertTrue((self.state / "engine/runner/review.py").is_file())
        config = (self.state / "config.json").read_bytes()
        model = (self.state / "engine/README.md").read_bytes()
        removed = self.commit_message_hook("--uninstall")
        self.assertIn("已移除本程序的提交 hook", removed.stdout)
        self.assertFalse(hook.exists())
        self.assertEqual((self.state / "config.json").read_bytes(), config)
        self.assertEqual((self.state / "engine/README.md").read_bytes(), model)
        self.assertEqual(self.calls(), [])

    def test_engine_metadata_is_rejected_as_product_basis_without_partial_installation(self):
        """test_engine_metadata_is_rejected_as_product_basis_without_partial_installation() 阻止显式或父目录展开把元资料装成产品规则。"""
        self.write(".clarity/engine/principles.md", "Engine writing-quality metadata.\n")
        self.write(".clarity/engine/README.md", "Engine responsibility model.\n")
        for selection in (".clarity/engine/principles.md", ".clarity/engine/README.md", ".clarity/engine", ".clarity"):
            with self.subTest(selection=selection):
                result = self.install(check=False, basis=selection)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("引擎资料不能作为产品依据", result.stdout + result.stderr)
                self.assertFalse(self.state.exists())
                self.assertFalse((self.repo / ".git/hooks/pre-commit").exists())
                self.assertEqual(self.calls(), [])

    def test_existing_config_cannot_promote_engine_metadata_to_product_rules(self):
        """test_existing_config_cannot_promote_engine_metadata_to_product_rules() 在任何模型调用前拒绝旧配置中的元资料依据。"""
        metadata = ".clarity/engine/principles.md"
        self.write(metadata, "Engine writing-quality metadata.\n")
        self.git("add", metadata)
        self.git("commit", "-q", "-m", "engine metadata remains tracked review data")
        self.install()
        self.assertEqual(self.review().returncode, 1)
        calls = self.calls()
        self.assertTrue(calls)
        for call in calls:
            self.assertNotIn(metadata, call["packet"]["adopted_rules"])
            if call["stage"] != "health":
                self.assertIn(metadata, call["current_files"])
        config_path = self.state / "config.json"
        original = json.loads(config_path.read_text())
        configurations = ({"basis": ["rules.md", metadata], "basis_selections": []},
                          {"basis_selections": ["rules.md", ".clarity/engine"]},
                          {"basis_selections": ["rules.md", ".clarity"]})
        for injected in configurations:
            with self.subTest(injected=injected):
                config_path.write_text(json.dumps({**original, **injected}))
                result = self.review()
                self.assertEqual(result.returncode, 2)
                self.assertEqual(self.latest_result()["status"], "incomplete")
                self.assertIn("引擎资料不能作为产品依据", self.latest_result()["summary"])
                self.assertEqual(len(self.calls()), len(calls))

    def test_noncanonical_principles_filename_can_remain_an_explicit_legacy_basis(self):
        """test_noncanonical_principles_filename_can_remain_an_explicit_legacy_basis() 限定拒绝目录而不按任意文件名禁用旧规则。"""
        path = ".clarity/custom-basis/principles.md"
        self.write(path, "Guard empty input before indexing values.\n")
        self.git("add", path)
        self.git("commit", "-q", "-m", "explicit legacy product rule path")
        self.install(basis=path)
        self.assertEqual(self.review().returncode, 1)
        self.assertTrue(self.calls())
        self.assertTrue(all(set(call["packet"]["adopted_rules"]) == {path} for call in self.calls()))

    def test_installed_engine_excludes_templates_and_detects_source_tampering(self):
        self.install()
        hooks = self.repo / ".git" / "hooks"
        active_hooks = {path.name for path in hooks.iterdir()
                        if path.is_file() and not path.name.endswith(".sample")}
        self.assertEqual(active_hooks, {"pre-commit"})
        self.assertFalse((self.state / "engine" / "initial").exists())
        self.assertFalse((self.state / "engine" / "knowledge").exists())
        for name in ("README.md", "principles.md", "workflow.md"):
            with self.subTest(name=name):
                installed = self.state / "engine" / name
                original = installed.read_bytes()
                self.assertEqual(original, (RUNNER.parent / name).read_bytes())
                installed.write_bytes(original + b"\nUnexpected local engine change.\n")
                result = self.review()
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.calls(), [])
                installed.write_bytes(original)


class FixtureReplyFeedbackTests(unittest.TestCase):
    """FixtureReplyFeedbackTests() 验证回包可重交而固定判断、引用和缓存验收不放宽。"""

    def setUp(self):
        import review

        self.runner = review
        self.snapshot = "frozen-fixture-snapshot"
        self.path = ".clarity/current/cases/empty-input.md"
        self.document = {"text": CASE}
        self.rules = {"rules.md": {"text": "Guard empty input before indexing values.\n"}}
        self.expected = review.fixture_expectations(self.path, self.document)
        self.temporary = tempfile.TemporaryDirectory(prefix="clarity-fixture-feedback-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.texts = {"workflow.md": "Fixture transport test.", "prompts/fixtures.md": "Use the fixed expectations."}

    def result(self):
        """result() 用既有测试材料构造可被原固定案例校验器独立验收的回答。"""
        lines = CASE.splitlines()
        checks = []
        for identifier, expectation in self.expected.items():
            line = next(number for number in range(expectation["start_line"], expectation["end_line"] + 1)
                        if lines[number - 1].strip())
            checks.append({"id": identifier, "matches": True, "case_line": line,
                           "case_quote": lines[line - 1], "rule_path": "rules.md", "rule_line": 1,
                           "rule_quote": self.rules["rules.md"]["text"].strip(),
                           "reason": "The original fixed expectation is supported by the supplied rule."})
        return {"snapshot_id": self.snapshot, "case_path": self.path, "status": "matched", "checks": checks,
                "summary": "Fixed transport test result.", "incomplete_reason": ""}

    def feedback(self, result):
        return self.runner.make_fixture_reply_feedback(
            self.snapshot, self.path, self.document, self.rules, self.expected)(
                result if isinstance(result, str) else json.dumps(result, ensure_ascii=False))

    def model(self, first, final=None):
        """model() 模拟一次调用里的首答与唯一续答，不替生产 ACP 测试证明原生会话传输。"""
        class Model:
            calls = 0
            feedback = None

            def run(transport, prompt, schema, stage_dir, *, reply_feedback):
                transport.calls += 1
                transport.feedback = reply_feedback(json.dumps(first, ensure_ascii=False))
                return final if transport.feedback is not None else first

        return Model()

    def run_fixture(self, model):
        return self.runner.run_fixture(model, self.directory, "fixture-0001", self.snapshot, self.path,
                                       self.document, self.rules, "adopted", [], self.texts, {})

    def duplicate_result(self):
        """duplicate_result() 保留同 ID 的两个不同引文，复现真实故障而非复制完全相同的数组元素。"""
        result = self.result()
        second = {**result["checks"][-1], "case_line": len(CASE.splitlines()),
                  "case_quote": CASE.splitlines()[-1], "reason": "A second distinct boundary quotation."}
        result["checks"].append(second)
        return result

    def test_duplicate_boundary_can_be_resubmitted_without_mutating_first_reply(self):
        first = self.duplicate_result()
        original = json.dumps(first, sort_keys=True)
        final = self.result()
        model = self.model(first, final)
        self.assertEqual(self.run_fixture(model), final)
        self.assertEqual(model.calls, 1)
        self.assertIn('"boundary": 2', model.feedback)
        self.assertIn('"boundary": 1', model.feedback)
        self.assertIn("does not require matched", model.feedback)
        self.assertEqual(json.dumps(first, sort_keys=True), original)
        self.assertEqual(json.loads((self.directory / "fixture-0001/validated.json").read_text()), final)

    def test_missing_or_unknown_id_receives_accounting_feedback(self):
        missing = self.result()
        missing["checks"].pop()
        unknown = self.result()
        unknown["checks"][-1]["id"] = "not-an-expectation"
        for result in (missing, unknown):
            with self.subTest(ids=[item["id"] for item in result["checks"]]):
                feedback = self.feedback(result)
                self.assertIn("Each expected ID must appear exactly once", feedback)
                self.assertIn("actual ID counts", feedback)
                self.assertLess(len(feedback), 8000)

    def test_strict_json_or_schema_error_gets_format_feedback(self):
        malformed = "```json\n" + json.dumps(self.result()) + "\n```"
        repeated_key = '{"status":"matched","status":"matched"}'
        missing_field = self.result()
        del missing_field["checks"][0]["reason"]
        for result in (malformed, repeated_key, [], missing_field):
            with self.subTest(result=result):
                self.assertIn("could not be accepted", self.feedback(result))

    def test_known_source_location_quotation_or_section_can_be_rechecked(self):
        mutations = [
            lambda result: result["checks"][0].update(case_quote="not original text"),
            lambda result: result["checks"][0].update(rule_quote="not the supplied rule"),
            lambda result: result["checks"][0].update(case_line=0),
            lambda result: result["checks"][0].update(case_line=len(CASE.splitlines()) + 1),
            lambda result: result["checks"][0].update(rule_line=0),
            lambda result: result["checks"][0].update(rule_line=2),
            lambda result: result["checks"][0].update(case_line=1, case_quote=CASE.splitlines()[0]),
        ]
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                first = self.result()
                mutate(first)
                original = json.dumps(first, sort_keys=True)
                with self.assertRaises(self.runner.Incomplete):
                    self.runner.validate_fixture(first, self.snapshot, self.path,
                                                 self.document, self.rules, self.expected)
                feedback = self.feedback(first)
                self.assertIn("Original-source validation rejected", feedback)
                self.assertIn("paired with its original fixture section", feedback)
                self.assertIn("does not require matched", feedback)
                self.assertLess(len(feedback), 8000)
                self.assertEqual(json.dumps(first, sort_keys=True), original)

    def test_observed_rule_quote_omission_can_be_rechecked_without_changing_first_reply(self):
        self.rules = {"rules.md": {"text": "责任已明确移交且没有其他新增信息时，说明接手方负责后，再说明移交方不再负责，也是重复；换主语或换措辞不会增加规则信息。\n"}}
        final = self.result()
        first = json.loads(json.dumps(final))
        first["checks"][0]["rule_quote"] = first["checks"][0]["rule_quote"].replace("负责后，再说明", "负责，再说明")
        original = json.dumps(first, sort_keys=True)
        model = self.model(first, final)
        self.assertEqual(self.run_fixture(model), final)
        self.assertEqual(model.calls, 1)
        self.assertIn("original-source quotation", model.feedback)
        self.assertEqual(json.dumps(first, sort_keys=True), original)
        self.assertEqual(json.loads((self.directory / "fixture-0001/validated.json").read_text()), final)

    def test_unselected_rule_paths_do_not_get_citation_feedback(self):
        unknown = self.result()
        unknown["checks"][0]["rule_path"] = "not-selected.md"
        later_unknown = self.result()
        later_unknown["checks"][0]["case_quote"] = "not original text"
        later_unknown["checks"][-1]["rule_path"] = "not-selected.md"
        for result in (unknown, later_unknown):
            with self.subTest(result=result):
                self.assertIsNone(self.feedback(result))
                with self.assertRaises(self.runner.Incomplete):
                    self.runner.validate_fixture(result, self.snapshot, self.path,
                                                 self.document, self.rules, self.expected)

    def test_quotation_feedback_preserves_a_valid_mismatch(self):
        final = self.result()
        final["status"] = "mismatched"
        final["checks"][0]["matches"] = False
        first = json.loads(json.dumps(final))
        first["checks"][0]["rule_quote"] = "not the supplied rule"
        model = self.model(first, final)
        self.assertEqual(self.run_fixture(model), final)
        self.assertIn("does not require matched", model.feedback)
        self.assertFalse(final["checks"][0]["matches"])

    def test_valid_mismatch_and_explicit_incomplete_are_not_retried(self):
        mismatch = self.result()
        mismatch["status"] = "mismatched"
        mismatch["checks"][0]["matches"] = False
        model = self.model(mismatch)
        self.assertEqual(self.run_fixture(model), mismatch)
        self.assertIsNone(model.feedback)
        incomplete = self.result()
        incomplete.update(status="incomplete", checks=[], incomplete_reason="The supplied evidence is insufficient.")
        self.assertIsNone(self.feedback(incomplete))
        with self.assertRaisesRegex(self.runner.Incomplete, "supplied evidence is insufficient"):
            self.runner.validate_fixture(incomplete, self.snapshot, self.path, self.document, self.rules, self.expected)

    def test_wrong_identity_unselected_rule_or_inconsistent_status_are_not_repaired(self):
        mutations = [
            lambda result: result.update(snapshot_id="another-snapshot"),
            lambda result: result.update(case_path="another-case.md"),
            lambda result: result["checks"][0].update(rule_path="not-selected.md"),
            lambda result: result["checks"][0].update(matches=False),
        ]
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                result = self.result()
                mutate(result)
                self.assertIsNone(self.feedback(result))
                with self.assertRaises(self.runner.Incomplete):
                    self.runner.validate_fixture(result, self.snapshot, self.path, self.document, self.rules, self.expected)

    def test_second_invalid_answer_is_rejected_without_a_validated_cache(self):
        for bad_final in (self.duplicate_result(), self.result()):
            if len(bad_final["checks"]) == len(self.expected):
                bad_final["checks"][0]["case_quote"] = "not an original quotation"
            with self.subTest(final=bad_final):
                model = self.model(self.duplicate_result(), bad_final)
                with self.assertRaises(self.runner.Incomplete):
                    self.run_fixture(model)
                self.assertEqual(model.calls, 1)
                self.assertIsNotNone(model.feedback)
                self.assertFalse((self.directory / "fixture-0001/validated.json").exists())

    def test_citation_feedback_does_not_accept_a_second_invalid_answer(self):
        mutations = [
            lambda result: result["checks"][0].update(rule_quote="still not the supplied rule"),
            lambda result: result["checks"][0].update(case_line=1, case_quote=CASE.splitlines()[0]),
            lambda result: result["checks"][0].update(rule_path="not-selected.md"),
            lambda result: result["checks"][0].update(matches=False),
            lambda result: result["checks"].pop(),
        ]
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                first = self.result()
                first["checks"][0]["rule_quote"] = "not the supplied rule"
                final = self.result()
                mutate(final)
                model = self.model(first, final)
                with self.assertRaises(self.runner.Incomplete):
                    self.run_fixture(model)
                self.assertEqual(model.calls, 1)
                self.assertIsNotNone(model.feedback)
                self.assertFalse((self.directory / "fixture-0001/validated.json").exists())

    def test_resubmitted_mismatch_keeps_its_verdict(self):
        final = self.result()
        final["status"] = "mismatched"
        final["checks"][0]["matches"] = False
        model = self.model(self.duplicate_result(), final)
        self.assertEqual(self.run_fixture(model), final)
        self.assertIsNotNone(model.feedback)
        self.assertFalse(final["checks"][0]["matches"])

    def test_resubmitted_incomplete_keeps_the_stage_unfinished(self):
        final = self.result()
        final.update(status="incomplete", checks=[], incomplete_reason="The evidence remains insufficient.")
        model = self.model(self.duplicate_result(), final)
        with self.assertRaisesRegex(self.runner.Incomplete, "evidence remains insufficient"):
            self.run_fixture(model)
        self.assertIsNotNone(model.feedback)
        self.assertFalse((self.directory / "fixture-0001/validated.json").exists())

    def test_feedback_does_not_echo_unbounded_unknown_ids(self):
        result = self.result()
        result["checks"][-1]["id"] = "x" * 10000
        feedback = self.feedback(result)
        self.assertLess(len(feedback), 8000)
        self.assertNotIn("x" * 10000, feedback)
        self.assertIn("original input", feedback)

    def test_cached_result_is_revalidated_without_new_feedback_or_model_call(self):
        first = self.model(self.result())
        self.run_fixture(first)
        cached = self.model(self.duplicate_result(), self.result())
        self.assertEqual(self.run_fixture(cached), self.result())
        self.assertEqual(cached.calls, 0)
        target = self.directory / "fixture-0001/validated.json"
        target.write_text(json.dumps(self.duplicate_result()))
        with self.assertRaises(self.runner.Incomplete):
            self.run_fixture(cached)
        self.assertEqual(cached.calls, 0)


if __name__ == "__main__":
    unittest.main()
