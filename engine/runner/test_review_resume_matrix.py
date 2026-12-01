"""test_review_resume_matrix.py() 用临时多页源码、确定性模型及事件屏障核验固定版本续审，不调用真实账户。

现有矩阵覆盖目标 assessment、调查检查点与阶段恢复；reply() 默认没有 findings，不能据此认定发现处置已累计。
D01 的分批发现台账、同单元重复与有效反向结论冲突仍待实现，现有用例和断言继续保护当前协议。
"""

from concurrent.futures import ThreadPoolExecutor
import argparse
from contextlib import redirect_stdout
import copy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import review_tasks as tasks
from review_context import ContextStore, prepare_snapshot_context
from review_snapshot import freeze_snapshot


EVENTS = ("R", "P+", "P0", "C", "V", "E", "Q")
MATRIX_CASES = {f"M{i}{j}": (left, right)
                for i, left in enumerate(EVENTS, 1) for j, right in enumerate(EVENTS, 1)}


def packet_from(prompt):
    return json.loads(prompt.rsplit("\n", 1)[1])


def reply(packet, paths=None, *, status="clear", investigation=None):
    """reply() 为已经实际检查的目标交结论，调查摘要独立保存，不能扩张 covered_paths。

    默认 findings、resolved 与 unresolved_ids 都为空；只有调用者显式加入发现时，样本才涉及发现去向。
    """
    paths = list(packet["remaining_targets"] if paths is None else paths)
    output = {"snapshot_id": packet["snapshot_id"], "status": status,
              "covered_paths": paths, "findings": [], "resolved": [], "unresolved_ids": [],
              "current_category": "", "summary": "Checked the selected frozen source against the adopted rule.",
              "incomplete_reason": "More investigation remains." if status == "partial" else "",
              "assessments": [{"path": path, "status": "clear",
                               "reason": "The selected frozen source has no forbidden marker."} for path in paths]}
    if investigation is not None:
        output["investigation"] = investigation
    return output


def investigation(path="large.py", *, end=200):
    """investigation() 标明已证事实和待查方向；分页边界只定位证据，不证明文件已完成。"""
    return {"focus": path,
            "established_facts": [f"The frozen first {end} lines define independent numeric constants."],
            "open_questions": ["Check whether later definitions introduce the forbidden marker."],
            "next_steps": [f"Continue the unresolved source investigation at line {end + 1}."],
            "evidence": [{"path": path, "version": "current", "start_line": 1, "end_line": end}]}


class Lane:
    def __init__(self, event):
        self.event = event
        self.ready = threading.Event()
        self.release = threading.Event()
        self.calls = 0
        self.packets = []


class ResumeFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="clarity-resume-matrix-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for name in ("large.py", "second.py"):
            (self.repo / name).write_text("".join(f"value_{line} = {line}\n" for line in range(1, 631)))
        (self.repo / "outside.py").write_text("outside_value = 1\n")
        self.snapshot = freeze_snapshot(self.repo, self.root / "state", includes=["large.py", "second.py"])
        self.context = {"snapshot_root": str(self.snapshot.root), "current_files": self.snapshot.files,
                        "baseline_changed_files": self.snapshot.baseline_files,
                        "target_paths": self.snapshot.target_paths, "follow_context": True, "line_ranges": {}}
        prepare_snapshot_context(self.context)
        self.directory = self.root / "state/tasks/matrix"
        self.request = {"snapshot_id": "matrix", "tree": self.snapshot.tree, "baseline_tree": None,
                        "snapshot_root": str(self.snapshot.root),
                        "repository": {"worktree_root": str(self.repo)},
                        "rules": {"rules.md": {"text": "Do not leave BLOCK tokens in reviewed code."}},
                        "responses": [], "config": {"reviewers": 2}}
        tasks.save(self.directory / "request.json", self.request)
        tasks.result_record(self.directory, self.request, "paused", "Ready")
        self.changed = threading.Condition()
        original_save = tasks.save

        def observed_save(path, value):
            original_save(path, value)
            with self.changed:
                self.changed.notify_all()

        self.save_patch = patch.object(tasks, "save", side_effect=observed_save)
        self.save_patch.start()
        self.addCleanup(self.save_patch.stop)

    def wait_for(self, predicate, description):
        with self.changed:
            if not self.changed.wait_for(predicate, timeout=10):
                self.fail(description)

    def saved(self, name):
        path = self.directory / "stages" / (name + ".json")
        return tasks.load(path) if path.exists() else {}

    def result(self):
        return tasks.load(self.directory / "result.json")

    def read_paths(self, paths):
        """read_paths() 实际走多页冻结读取，调用方只能在整项规则检查后交 assessment。"""
        store = ContextStore(self.snapshot.root)
        for path in paths:
            cursor = {"start_line": 1, "start_column": 1}
            while cursor is not None:
                page = store.read_file(path, **cursor)
                self.assertNotIn("BLOCK", page["text"])
                cursor = page["next"]

    def matrix_case(self, left, right, *, resume_active=False, schedule=None):
        """matrix_case() 用屏障固定两路事件与退出顺序，核对真实阶段保存和归并，不猜线程时机。"""
        lanes = {"reviewer-1": Lane(left), "reviewer-2": Lane(right)}
        simultaneous = threading.Barrier(3) if schedule == "simultaneous" else None
        invoked = []
        owner = self

        class Model:
            def run(self, prompt, schema, stage_dir, **kwargs):
                name = stage_dir.parent.name
                invoked.append(name)
                packet = packet_from(prompt)
                if name not in lanes:
                    owner.read_paths(packet["remaining_targets"])
                    return reply(packet)
                lane = lanes[name]
                lane.calls += 1
                lane.packets.append(packet)
                if lane.event == "P+" and lane.calls == 1:
                    paths = packet["remaining_targets"][:1]
                    owner.read_paths(paths)
                    return reply(packet, paths, status="partial")
                if lane.event == "P0" and lane.calls == 1:
                    page = ContextStore(owner.snapshot.root).read_file("large.py")
                    owner.assertEqual(page["next"]["start_line"], 201)
                    return reply(packet, [], status="partial", investigation=investigation())
                lane.ready.set()
                if not lane.release.wait(10):
                    raise RuntimeError("Matrix release barrier was not reached")
                if simultaneous is not None:
                    simultaneous.wait(10)
                if lane.event == "E":
                    raise RuntimeError("Synthetic non-429 lane failure: " + name)
                if lane.event == "V":
                    output = reply(packet)
                    output["snapshot_id"] = "wrong-frozen-version-" + name
                    return output
                if lane.event == "Q":
                    raise tasks.TaskPaused("Synthetic safe pause: " + name)
                owner.read_paths(packet["remaining_targets"])
                return reply(packet)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(tasks.execute, self.directory, lambda config: Model())
            try:
                for name, lane in lanes.items():
                    self.assertTrue(lane.ready.wait(10), name + " did not reach its controlled event")
                for name, lane in lanes.items():
                    if lane.event == "P0":
                        saved = self.saved(name)
                        self.assertEqual(saved.get("assessments"), [])
                        self.assertEqual(saved.get("investigation"), investigation())
                        self.assertEqual(lane.packets[-1]["saved_stage_progress"]["investigation"], investigation())
                    if schedule is None and lane.event in {"V", "E", "Q"}:
                        lane.release.set()
                stopped = [name for name, lane in lanes.items() if lane.event in {"V", "E", "Q"}]
                if schedule is None and stopped:
                    self.wait_for(lambda: all(self.result().get("stages", {}).get(name, {}).get("status")
                                             in {"paused", "interrupted"} for name in stopped),
                                  "Stopped reviewer was hidden by aggregate running")
                    if any(lane.event not in {"V", "E", "Q"} for lane in lanes.values()):
                        self.assertEqual(self.result()["status"], "running")
                        if resume_active:
                            with patch.object(tasks.subprocess, "Popen") as spawn:
                                tasks.launch(self.directory, 0)
                                spawn.assert_not_called()
                if schedule in {"r1_first", "r2_first"}:
                    order = ("reviewer-1", "reviewer-2") if schedule == "r1_first" else ("reviewer-2", "reviewer-1")
                    for index, name in enumerate(order):
                        lane = lanes[name]
                        lane.release.set()
                        expected_status = "interrupted" if lane.event in {"V", "E"} else "paused" if lane.event == "Q" else "complete"
                        self.wait_for(lambda name=name, status=expected_status:
                                      self.result().get("stages", {}).get(name, {}).get("status") == status,
                                      name + " did not publish its ordered exit")
                        if index == 0:
                            self.assertFalse(future.done())
                            self.assertEqual(self.result()["status"], "running")
                            self.assertNotIn("cross", invoked)
                else:
                    for lane in lanes.values():
                        lane.release.set()
                    if simultaneous is not None:
                        simultaneous.wait(10)
                result = future.result(timeout=10)
            finally:
                for lane in lanes.values():
                    lane.release.set()
                if simultaneous is not None:
                    simultaneous.abort()
        expected = "interrupted" if {left, right} & {"V", "E"} else "paused" if "Q" in {left, right} else "clear"
        self.assertEqual(result["status"], expected)
        for name, lane in lanes.items():
            expected_lane = "interrupted" if lane.event in {"V", "E"} else "paused" if lane.event == "Q" else "complete"
            self.assertEqual(result["stages"][name]["status"], expected_lane)
        self.assertEqual(invoked.count("cross"), int(expected == "clear"))
        self.assertEqual(invoked.count("summary"), int(expected == "clear"))
        self.assertEqual(result["tree"], self.snapshot.tree)

    def stage(self, callback, *, name="reviewer-1", role="reviewer", prior=()):
        class Model:
            def run(inner, prompt, schema, stage_dir, **kwargs):
                return callback(packet_from(prompt), stage_dir, kwargs)
        return tasks.run_stage(self.directory, self.request, self.snapshot, name, role, list(prior), Model())

    def model(self, callback=None):
        owner = self
        class Model:
            def run(inner, prompt, schema, stage_dir, **kwargs):
                packet = packet_from(prompt)
                if callback is not None:
                    return callback(stage_dir.parent.name, packet, kwargs)
                owner.read_paths(packet["remaining_targets"])
                return reply(packet)
        return Model()

    def paused_investigation(self, *, end=200, name="reviewer-1", role="reviewer"):
        """paused_investigation() 在真实多页源的中途存调查并协作暂停，禁止补交任何整项结论。"""
        def partial(packet, stage_dir, options):
            page = ContextStore(self.snapshot.root).read_file("large.py", start_line=end - 199)
            self.assertEqual(page["end_line"], end)
            (self.directory / "pause.request").touch()
            return reply(packet, [], status="partial", investigation=investigation(end=end))
        with self.assertRaises(tasks.TaskPaused):
            self.stage(partial, name=name, role=role)
        self.assertFalse(self.saved(name)["complete"])
        self.assertEqual(self.saved(name)["assessments"], [])

    def clear_pause(self):
        (self.directory / "pause.request").unlink(missing_ok=True)


class ResumeLifecycleTests(ResumeFixture):
    def test_L01_foreground_wait_does_not_stop_actual_worker(self):
        entered, release = threading.Barrier(3), threading.Event()
        calls = []
        def callback(name, packet, options):
            calls.append(name)
            if name.startswith("reviewer-"):
                entered.wait(10)
                self.assertTrue(release.wait(10))
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(tasks.execute, self.directory, lambda config: self.model(callback))
            try:
                entered.wait(10)
                with patch.object(tasks.subprocess, "Popen") as spawn:
                    tasks.launch(self.directory, 0)
                    spawn.assert_not_called()
                self.assertTrue(tasks.worker_alive(self.directory))
                self.assertFalse(future.done())
                self.assertEqual(self.result()["status"], "running")
            finally:
                release.set()
            self.assertEqual(future.result(10)["status"], "clear")

    def test_L02_pause_before_model_call(self):
        (self.directory / "pause.request").touch()
        calls = []
        def callback(name, packet, options):
            calls.append(name)
            return reply(packet)
        result = tasks.execute(self.directory, lambda config: self.model(callback))
        self.assertEqual(result["status"], "paused")
        self.assertEqual(calls, [])
        self.assertEqual({row["status"] for row in result["stages"].values()}, {"paused"})

    def test_L03_inflight_pause_saves_both_unfinished_investigations(self):
        entered, release = threading.Barrier(3), threading.Event()
        def callback(name, packet, options):
            self.assertTrue(name.startswith("reviewer-"))
            entered.wait(10)
            self.assertTrue(release.wait(10))
            ContextStore(self.snapshot.root).read_file("large.py")
            return reply(packet, [], status="partial", investigation=investigation())
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(tasks.execute, self.directory, lambda config: self.model(callback))
            try:
                entered.wait(10)
                (self.directory / "pause.request").touch()
                self.assertFalse(future.done())
            finally:
                release.set()
            result = future.result(10)
        self.assertEqual(result["status"], "paused")
        for name in ("reviewer-1", "reviewer-2"):
            self.assertEqual(self.saved(name)["investigation"], investigation())
            self.assertEqual(self.saved(name)["assessments"], [])

    def test_L04_fault_is_not_hidden_by_other_lane_pause(self):
        self.matrix_case("Q", "E")
        self.assertIn("Synthetic non-429 lane failure", self.result()["summary"])
        self.assertIn("Synthetic safe pause", self.result()["summary"])

    def test_L05_completed_lane_is_not_called_again_after_other_lane_pause(self):
        self.stage(lambda packet, path, options: reply(packet))
        self.paused_investigation(name="reviewer-2")
        self.clear_pause()
        calls = []
        def callback(name, packet, options):
            calls.append(name)
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        result = tasks.execute(self.directory, lambda config: self.model(callback))
        self.assertEqual(result["status"], "clear")
        self.assertNotIn("reviewer-1", calls)
        self.assertEqual(calls.count("reviewer-2"), 1)

    def test_L06_active_worker_resume_keeps_one_execution(self):
        self.test_L01_foreground_wait_does_not_stop_actual_worker()

    def test_L07_failed_lane_is_visible_while_healthy_lane_is_running(self):
        self.matrix_case("E", "R", resume_active=True)

    def test_L08_resume_uses_frozen_a_and_saved_investigation(self):
        # TODO: D01 在固定版本恢复场景中另验发现台账身份；不能把新版本或其他审核执行单元的结论混入旧任务。
        # 当前用例证明冻结源码与调查续作，不覆盖已接受处置、重复／冲突记录的版本隔离。
        self.paused_investigation()
        before = (self.directory / "request.json").read_bytes()
        (self.repo / "large.py").write_text("BLOCK_NEW_LIVE_VERSION\n")
        self.clear_pause()
        def resumed(packet, path, options):
            self.assertEqual(packet["saved_stage_progress"]["investigation"], investigation())
            self.assertNotIn("BLOCK_NEW_LIVE_VERSION", ContextStore(self.snapshot.root).read_file("large.py")["text"])
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        result = self.stage(resumed)
        self.assertTrue(result["complete"])
        self.assertEqual((self.directory / "request.json").read_bytes(), before)
        self.assertEqual((self.repo / "large.py").read_text(), "BLOCK_NEW_LIVE_VERSION\n")

    def test_L09_simultaneous_resume_starts_one_worker(self):
        released, acquired = threading.Event(), threading.Event()
        workers = ThreadPoolExecutor(max_workers=1)
        children = []
        def worker():
            with tasks.task_lock(self.directory / "worker.lock"):
                acquired.set()
                self.assertTrue(released.wait(10))
                tasks.result_record(self.directory, self.request, "clear", "Synthetic worker completed")
        class Process:
            pid = 0

            def poll(inner):
                return None
        def spawn(*args, **kwargs):
            children.append(workers.submit(worker))
            return Process()
        try:
            with patch.object(tasks.subprocess, "Popen", side_effect=spawn) as popen:
                with ThreadPoolExecutor(max_workers=2) as callers:
                    pending = [callers.submit(tasks.launch, self.directory, 0) for _ in range(2)]
                    for item in pending:
                        item.result(10)
                self.assertTrue(acquired.is_set())
                self.assertEqual(popen.call_count, 1)
        finally:
            released.set()
            workers.shutdown(wait=True)
        for child in children:
            child.result(10)

    def test_L10_terminal_task_resume_is_not_a_new_review(self):
        result = tasks.execute(self.directory, lambda config: self.model())
        before = {path.name: path.read_bytes() for path in (self.directory / "stages").glob("*.json")}
        with patch.object(tasks.subprocess, "Popen") as spawn:
            tasks.launch(self.directory, 0)
            spawn.assert_not_called()
        self.assertEqual(self.result()["status"], result["status"])
        self.assertEqual(before, {path.name: path.read_bytes() for path in (self.directory / "stages").glob("*.json")})

    def test_L11_mid_file_checkpoint_is_not_an_assessment(self):
        self.paused_investigation()
        self.assertEqual(self.saved("reviewer-1")["investigation"]["evidence"][0]["end_line"], 200)
        self.assertEqual(self.saved("reviewer-1")["assessments"], [])

    def test_L12_three_interruptions_continue_one_multi_page_file(self):
        self.snapshot.target_paths = ["large.py"]
        self.snapshot.save()
        starts = []
        for end in (200, 400, 600):
            def partial(packet, stage_dir, options, end=end):
                prior = packet["saved_stage_progress"].get("investigation", {})
                start = prior.get("evidence", [{}])[-1].get("end_line", 0) + 1
                starts.append(start)
                page = ContextStore(self.snapshot.root).read_file("large.py", start_line=start)
                self.assertEqual(page["end_line"], end)
                (self.directory / "pause.request").touch()
                return reply(packet, [], status="partial", investigation=investigation(end=end))
            with self.assertRaises(tasks.TaskPaused):
                self.stage(partial)
            self.assertEqual(self.saved("reviewer-1")["assessments"], [])
            self.clear_pause()
        def finish(packet, stage_dir, options):
            start = packet["saved_stage_progress"]["investigation"]["evidence"][-1]["end_line"] + 1
            starts.append(start)
            tail = ContextStore(self.snapshot.root).read_file("large.py", start_line=start)
            self.assertEqual(tail["end_line"], 630)
            self.assertIsNone(tail["next"])
            return reply(packet)
        self.assertTrue(self.stage(finish)["complete"])
        self.assertEqual(starts, [1, 201, 401, 601])

    def test_L13_repeated_checkpoint_stops_without_fabricating_completion(self):
        calls = {}
        def repeated(name, packet, options):
            calls[name] = calls.get(name, 0) + 1
            if calls[name] > 8:
                raise RuntimeError("Test guard detected an unbounded repeated checkpoint")
            ContextStore(self.snapshot.root).read_file("large.py")
            return reply(packet, [], status="partial", investigation=investigation())
        result = tasks.execute(self.directory, lambda config: self.model(repeated))
        self.assertEqual(result["status"], "interrupted")
        self.assertNotIn("Test guard", result["summary"])
        self.assertRegex(result["summary"], "(?i)repeat|stagn|progress")
        self.assertTrue(all(1 < count <= 8 for count in calls.values()))
        self.assertEqual(self.saved("reviewer-1")["assessments"], [])

    def test_L14_final_validation_failure_preserves_saved_investigation(self):
        self.paused_investigation()
        self.clear_pause()
        def invalid(packet, stage_dir, options):
            output = reply(packet)
            output["snapshot_id"] = "another-version"
            return output
        with self.assertRaises(Exception):
            self.stage(invalid)
        self.assertEqual(self.saved("reviewer-1")["investigation"], investigation())
        self.assertFalse(self.saved("reviewer-1")["complete"])

    def test_L15_pause_at_cross_boundary_preserves_completed_first_reviews(self):
        original_stage = tasks.run_stage
        calls = []
        def boundary(directory, request, snapshot, name, role, prior, client):
            if name == "cross":
                (directory / "pause.request").touch()
            return original_stage(directory, request, snapshot, name, role, prior, client)
        def callback(name, packet, options):
            calls.append(name)
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        with patch.object(tasks, "run_stage", side_effect=boundary):
            self.assertEqual(tasks.execute(self.directory, lambda config: self.model(callback))["status"], "paused")
        self.assertNotIn("cross", calls)
        self.clear_pause()
        self.assertEqual(tasks.execute(self.directory, lambda config: self.model(callback))["status"], "clear")
        self.assertEqual({name: calls.count(name) for name in set(calls)},
                         {"reviewer-1": 1, "reviewer-2": 1, "cross": 1, "summary": 1})

    def recover_later_stage(self, target):
        calls = {}
        def callback(name, packet, options):
            calls[name] = calls.get(name, 0) + 1
            if name == target and calls[name] == 1:
                ContextStore(self.snapshot.root).read_file("large.py")
                (self.directory / "pause.request").touch()
                return reply(packet, [], status="partial", investigation=investigation())
            if name == target:
                self.assertEqual(packet["saved_stage_progress"]["investigation"], investigation())
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        self.assertEqual(tasks.execute(self.directory, lambda config: self.model(callback))["status"], "paused")
        if target == "cross":
            self.assertNotIn("summary", calls)
        self.clear_pause()
        self.assertEqual(tasks.execute(self.directory, lambda config: self.model(callback))["status"], "clear")
        self.assertEqual(calls["reviewer-1"], 1)
        self.assertEqual(calls["reviewer-2"], 1)
        self.assertEqual(calls[target], 2)

    def test_L16_cross_resumes_its_own_investigation(self):
        self.recover_later_stage("cross")

    def test_L17_summary_resumes_its_own_investigation(self):
        self.recover_later_stage("summary")

    def recover_failed_later_stage(self, target, event):
        """recover_failed_later_stage() 先保存阶段内调查，再注入最终校验错误或异常，恢复只能接续该阶段。"""
        calls = {}
        def callback(name, packet, options):
            calls[name] = calls.get(name, 0) + 1
            if name == target and calls[name] == 1:
                ContextStore(self.snapshot.root).read_file("large.py")
                return reply(packet, [], status="partial", investigation=investigation())
            if name == target and calls[name] == 2:
                if event == "E":
                    raise RuntimeError("Synthetic later-stage non-429 failure: " + target)
                output = reply(packet)
                output["snapshot_id"] = "invalid-later-stage-version"
                return output
            if name == target:
                self.assertEqual(packet["saved_stage_progress"]["investigation"], investigation())
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        first = tasks.execute(self.directory, lambda config: self.model(callback))
        self.assertEqual(first["status"], "interrupted")
        self.assertEqual(first["stages"][target]["status"], "interrupted")
        self.assertEqual(self.saved(target)["investigation"], investigation())
        self.assertFalse(self.saved(target)["complete"])
        self.assertEqual(self.saved(target)["assessments"], [])
        if target == "cross":
            self.assertNotIn("summary", calls)
        else:
            self.assertTrue(self.saved("cross")["complete"])
        first_bytes = {name: (self.directory / "stages" / (name + ".json")).read_bytes()
                       for name in ("reviewer-1", "reviewer-2")}
        final = tasks.execute(self.directory, lambda config: self.model(callback))
        self.assertEqual(final["status"], "clear")
        self.assertEqual(calls["reviewer-1"], 1)
        self.assertEqual(calls["reviewer-2"], 1)
        self.assertEqual(calls[target], 3)
        self.assertEqual(calls["cross" if target == "summary" else "summary"], 1)
        for name, body in first_bytes.items():
            self.assertEqual((self.directory / "stages" / (name + ".json")).read_bytes(), body)
        history = [json.loads(line) for line in (self.directory / "stage-events.jsonl").read_text().splitlines()]
        self.assertTrue(any(row["stage"] == target and row["status"] == "interrupted" for row in history))

    def test_L16_cross_validation_failure_resumes_cross_only(self):
        self.recover_failed_later_stage("cross", "V")

    def test_L16_cross_runtime_failure_resumes_cross_only(self):
        self.recover_failed_later_stage("cross", "E")

    def test_L17_summary_validation_failure_resumes_summary_only(self):
        self.recover_failed_later_stage("summary", "V")

    def test_L17_summary_runtime_failure_resumes_summary_only(self):
        self.recover_failed_later_stage("summary", "E")

    def later_stage_partial_targets(self, target):
        """later_stage_partial_targets() 核验 cross／summary 的目标结论分批合并和首审复用，样本没有发现处置。"""
        # TODO: D01 另补首审结论经 cross 反证解除的阶段台账场景，保留原 ID 去向和各阶段来源。
        # 首审成立而 cross 判误报是正常复核，不能用同阶段同执行单元的冲突规则禁止反证。
        calls = {}
        def callback(name, packet, options):
            calls[name] = calls.get(name, 0) + 1
            if name == target and calls[name] == 1:
                self.read_paths(["large.py"])
                return reply(packet, ["large.py"], status="partial")
            if name == target:
                self.assertEqual(packet["remaining_targets"], ["second.py"])
                self.assertEqual(packet["saved_stage_progress"]["concluded_paths"], ["large.py"])
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        self.assertEqual(tasks.execute(self.directory, lambda config: self.model(callback))["status"], "clear")
        self.assertEqual(calls[target], 2)
        self.assertEqual(calls["reviewer-1"], 1)
        self.assertEqual(calls["reviewer-2"], 1)

    def test_L16_cross_partial_conclusions_accumulate(self):
        self.later_stage_partial_targets("cross")

    def test_L17_summary_partial_conclusions_accumulate(self):
        self.later_stage_partial_targets("summary")

    def test_L18_both_faults_remain_in_stage_records_and_summary(self):
        self.matrix_case("E", "E")
        result = self.result()
        for name in ("reviewer-1", "reviewer-2"):
            self.assertIn(name, result["stages"][name]["reason"])
            self.assertIn("Synthetic non-429 lane failure: " + name, result["summary"])

    def test_L19_repeated_assessment_does_not_count_as_new_target(self):
        """test_L19_repeated_assessment_does_not_count_as_new_target() 核对按路径累计目标数，不能证明 finding 的完成数去重。"""
        # TODO: D01 另验同单元同稳定 ID 重交相同有效结论时保留补充记录，但不重复计完成数。
        # 反馈须指出已做项与剩余项，并区分完整待办集合、展示预览和实际总数。
        calls = []
        def callback(packet, stage_dir, options):
            calls.append(packet)
            if len(calls) == 1:
                self.read_paths(["large.py"])
                return reply(packet, ["large.py"], status="partial")
            if len(calls) == 2:
                ContextStore(self.snapshot.root).read_file("second.py")
                return reply(packet, ["large.py"], status="partial", investigation=investigation("second.py"))
            self.assertEqual(packet["remaining_targets"], ["second.py"])
            self.assertEqual(packet["saved_stage_progress"]["investigation"], investigation("second.py"))
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        result = self.stage(callback)
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["assessments"]), 2)
        self.assertEqual(len(calls), 3)

    def test_L20_all_assessments_partial_can_finish_stage_without_new_target(self):
        """test_L20_all_assessments_partial_can_finish_stage_without_new_target() 核验全目标已存的 partial 仍须后续收口，样本没有 findings。"""
        # TODO: D01 最终收口还须核对全部累计待核发现的有效去向；目标齐全不能代替发现处置完成。
        # 状态不明／冲突可报告缺口并停止该项自动循环，但不能计为 clear 或已核实完成。
        count = 0
        def callback(packet, stage_dir, options):
            nonlocal count
            count += 1
            if count == 1:
                self.read_paths(packet["remaining_targets"])
                return reply(packet, status="partial", investigation=investigation(end=630))
            self.assertEqual(packet["remaining_targets"], [])
            self.assertFalse(self.saved("reviewer-1")["complete"])
            self.assertIn("summary", packet["saved_stage_progress"])
            self.assertIn("incomplete_reason", packet["saved_stage_progress"])
            return reply(packet)
        self.assertTrue(self.stage(callback)["complete"])
        self.assertEqual(count, 2)

    def test_L21_new_finding_without_assessment_is_retained(self):
        """test_L21_new_finding_without_assessment_is_retained() 保全有引用的发现后，下轮主动重交同项并完成目标。

        这证明证据保全，不证明发现的真实语义成立，也不证明只交本批变化已被接受。
        """
        # TODO: D01 补39项分批处置：首批8项得结论后剩31项，次批再交7项有效结论、10仍调查。
        # 累计15项有结论，待核为10与17–39共24项；未提到的旧项沿用，调查不计完成，后来新项也须入账。
        # 后包只交本批变化，不靠本例主动重交同一 finding 来证明发现处置已累计。
        # TODO: D01 另验同单元已有有效结论后收到相反有效结论，保留双方原文、理由、证据、来源和顺序。
        # 该项标为状态不明／冲突并停止自动反复调查，其他项继续；不能后写覆盖、投票或自动解除。
        self.request["rules"] = {"rules.md": {"text": "Do not assign the value 1."}}
        issue = {"id": "forbidden-one", "category": "logic", "title": "Forbidden constant", "path": "large.py",
                 "line": 1, "question": "Why is the forbidden value assigned?", "reason": "This definition assigns 1.",
                 "code_quote": "value_1 = 1", "rule_path": "rules.md", "rule_line": 1,
                 "rule_quote": "Do not assign the value 1.", "origin": "uncertain", "baseline_line": 0,
                 "origin_reason": "No historical source establishes introduction.",
                 "counterevidence": "The literal rule has no exemption for this constant."}
        count = 0
        def callback(packet, stage_dir, options):
            nonlocal count
            count += 1
            ContextStore(self.snapshot.root).read_file("large.py")
            output = reply(packet, [] if count == 1 else None, status="partial" if count == 1 else "issues")
            output["findings"] = [copy.deepcopy(issue)]
            output["current_category"] = "logic"
            for row in output["assessments"]:
                if row["path"] == "large.py":
                    row["status"] = "issues"
            if count == 1:
                self.assertIsNone(options["reply_feedback"](json.dumps(output)))
            return output
        result = self.stage(callback)
        self.assertTrue(result["complete"])
        self.assertEqual(count, 2)
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(len(result["assessments"]), 2)

    def test_L22_partial_keeps_another_unfinished_target_investigation(self):
        count = 0
        def callback(packet, stage_dir, options):
            nonlocal count
            count += 1
            if count == 1:
                self.read_paths(["large.py"])
                ContextStore(self.snapshot.root).read_file("second.py")
                return reply(packet, ["large.py"], status="partial", investigation=investigation("second.py"))
            self.assertEqual(packet["saved_stage_progress"]["investigation"], investigation("second.py"))
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        self.assertTrue(self.stage(callback)["complete"])
        self.assertEqual(count, 2)

    def test_L23_format_feedback_does_not_accept_invalid_output(self):
        def corrected(packet, stage_dir, options):
            bad = reply(packet)
            del bad["assessments"]
            correction = options["reply_feedback"](json.dumps(bad))
            self.assertIn("assessments", correction)
            good = reply(packet)
            self.assertIsNone(options["reply_feedback"](json.dumps(good)))
            return good
        self.assertTrue(self.stage(corrected)["complete"])

    def test_L24_sessions_are_stable_for_resume_and_separate_for_reviewers(self):
        directories = []
        def partial(packet, stage_dir, options):
            directories.append(options["context"]["session_dir"])
            (self.directory / "pause.request").touch()
            return reply(packet, [], status="partial", investigation=investigation())
        for name in ("reviewer-1", "reviewer-1", "reviewer-2"):
            with self.assertRaises(tasks.TaskPaused):
                self.stage(partial, name=name)
            self.clear_pause()
        self.assertEqual(directories[0], directories[1])
        self.assertNotEqual(directories[0], directories[2])
        self.assertEqual(self.saved("reviewer-2")["assessments"], [])

    def test_L25_checkpoint_write_failure_is_not_completed_work(self):
        # TODO: D01 扩展落盘失败与恢复场景到已接受处置、重复／冲突及完整相关交付记录；保存成功后才确认收到。
        # 当前检查点可靠性仍须保留，不能只凭目标／调查的保存测试宣称新状态机已验收。
        original_save = tasks.save
        def fail_checkpoint(path, value):
            if Path(path).name == "reviewer-1.json" and value.get("investigation"):
                raise OSError("Synthetic checkpoint storage failure")
            original_save(path, value)
        def callback(name, packet, options):
            if name == "reviewer-1":
                return reply(packet, [], status="partial", investigation=investigation())
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        with patch.object(tasks, "save", side_effect=fail_checkpoint):
            result = tasks.execute(self.directory, lambda config: self.model(callback))
        self.assertEqual(result["status"], "interrupted")
        self.assertIn("checkpoint storage failure", result["summary"])
        self.assertFalse(self.saved("reviewer-1").get("complete", False))
        self.assertNotIn("investigation", self.saved("reviewer-1"))
        self.assertTrue(self.saved("reviewer-2")["complete"])

    def test_L26_status_does_not_overwrite_terminal_result(self):
        tasks.result_record(self.directory, self.request, "clear", "The completed result is authoritative")
        with patch.object(tasks, "worker_alive", return_value=False), redirect_stdout(io.StringIO()):
            self.assertEqual(tasks.emit(self.directory, as_json=True), 0)
        self.assertEqual(self.result()["status"], "clear")

    def wait_for_file(self, path, process):
        """wait_for_file() 等待子进程明确发布屏障，进程退出或期限耗尽即报告实际失败。"""
        deadline = time.monotonic() + 10
        while not path.exists():
            self.assertIsNone(process.poll(), "Fixture process exited before publishing its barrier")
            self.assertLess(time.monotonic(), deadline, "Fixture barrier was not published")
            threading.Event().wait(0.01)

    def test_L26_slow_real_worker_start_is_not_an_interruption_or_duplicate(self):
        """test_L26_slow_real_worker_start_is_not_an_interruption_or_duplicate() 用真实进程身份覆盖拿锁前的交接，不等待十秒墙钟。"""
        runner = self.root / "delayed_worker.py"
        runner.write_text("""import json,pathlib,sys,time
sys.path.insert(0, sys.argv[sys.argv.index('--repo') + 1])
import review_tasks as tasks
d=pathlib.Path(sys.argv[-1]); (d/'process.ready').touch()
while not (d/'take-lock').exists(): time.sleep(0.01)
with tasks.task_lock(d/'worker.lock'):
    (d/'lock.ready').touch()
    while not (d/'finish-worker').exists(): time.sleep(0.01)
    tasks.result_record(d, tasks.load(d/'request.json'), 'clear', 'Fixture worker completed')
""")
        request = copy.deepcopy(self.request)
        request["runner"] = str(runner)
        request["repository"]["worktree_root"] = str(Path(tasks.__file__).resolve().parent)
        tasks.save(self.directory / "request.json", request)
        actual_popen, spawned = subprocess.Popen, []
        def spawn(arguments, **kwargs):
            process = actual_popen(arguments, **kwargs)
            if "_work" in arguments:
                spawned.append(process)
            return process
        try:
            with patch.object(tasks.subprocess, "Popen", side_effect=spawn), \
                    patch.object(tasks.time, "monotonic", side_effect=[0, 11, 11, 11]):
                tasks.launch(self.directory, 0)
            self.assertEqual(len(spawned), 1)
            process = spawned[0]
            self.wait_for_file(self.directory / "process.ready", process)
            self.assertFalse(tasks.worker_alive(self.directory))
            self.assertTrue(tasks.worker_starting(self.directory, self.result()))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(tasks.emit(self.directory, as_json=True), 0)
            self.assertEqual(self.result()["status"], "running")
            with patch.object(tasks.subprocess, "Popen", side_effect=spawn):
                tasks.launch(self.directory, 0)
            self.assertEqual(len(spawned), 1)
            (self.directory / "take-lock").touch()
            self.wait_for_file(self.directory / "lock.ready", process)
            self.assertTrue(tasks.worker_alive(self.directory))
        finally:
            (self.directory / "take-lock").touch()
            (self.directory / "finish-worker").touch()
            for process in spawned:
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                    self.fail("Fixture worker did not exit after its release barrier")
        self.assertEqual(self.result()["status"], "clear")

    def test_L26_cross_process_terminal_write_is_serialized_with_status(self):
        """test_L26_cross_process_terminal_write_is_serialized_with_status() 让终态写入者先持结果锁，防止观察者用旧 running 覆写它。"""
        tasks.result_record(self.directory, self.request, "running", "Fixture worker is finishing")
        script = """import pathlib,sys
sys.path.insert(0, sys.argv[1]); import review_tasks as tasks
d=pathlib.Path(sys.argv[2])
with tasks.result_lock(d):
    result=tasks.load(d/'result.json')
    print('locked', flush=True); sys.stdin.readline()
    result.update(status='clear', summary='Durable terminal result', incomplete_reason='')
    tasks.save(d/'result.json', result)
"""
        process = subprocess.Popen([sys.executable, "-c", script, str(Path(tasks.__file__).resolve().parent), str(self.directory)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(pool.submit(process.stdout.readline).result(10).strip(), "locked")
                observing = threading.Event()
                def observe():
                    observing.set()
                    with redirect_stdout(io.StringIO()):
                        return tasks.emit(self.directory, as_json=True)
                pending = pool.submit(observe)
                self.assertTrue(observing.wait(10))
                process.stdin.write("publish\n")
                process.stdin.flush()
                self.assertEqual(pending.result(10), 0)
            self.assertEqual(process.wait(timeout=10), 0, process.stderr.read())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()
        self.assertEqual(self.result()["status"], "clear")
        self.assertEqual(self.result()["summary"], "Durable terminal result")

    def test_L27_pause_after_interruption_preserves_fault_reason(self):
        def failed(name, packet, options):
            raise RuntimeError("Synthetic original lane fault: " + name)
        before = tasks.execute(self.directory, lambda config: self.model(failed))
        args = argparse.Namespace(command="pause", task=str(self.directory), wait=0, json=True)
        with patch.object(tasks, "select_task", return_value=self.directory), redirect_stdout(io.StringIO()):
            tasks.command(self.repo, self.root / "state", args)
        after = self.result()
        self.assertEqual(after["status"], "interrupted")
        self.assertEqual(after["summary"], before["summary"])
        self.assertEqual(after["stages"], before["stages"])
        self.assertTrue(after["pause_requested"])

    def test_L28_fragment_scope_preserves_context_as_nonblocking(self):
        self.snapshot.line_ranges = {"large.py": [[450, 450]]}
        self.snapshot.target_paths = ["large.py"]
        self.snapshot.save()
        page = ContextStore(self.snapshot.root).read_file("outside.py")
        self.assertIn("outside_value", page["text"])
        def callback(packet, stage_dir, options):
            self.assertEqual(packet["required_targets"], ["large.py"])
            self.assertEqual(packet["line_ranges"], {"large.py": [[450, 450]]})
            self.assertTrue(packet["follow_context"])
            return reply(packet)
        self.assertTrue(self.stage(callback)["complete"])
        self.assertEqual(len(self.saved("reviewer-1")["assessments"]), 1)

    def test_L28_baseline_evidence_can_use_lines_outside_current_fragment(self):
        """test_L28_baseline_evidence_can_use_lines_outside_current_fragment() 核对真实Git两端；当前第100行授权不截断同目标的旧版比较证据。"""
        for arguments in (("init", "-q", "-b", "main"), ("add", "."),
                          ("-c", "user.name=Offline Review Fixture", "-c", "user.email=review@example.invalid",
                           "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Initial frozen baseline")):
            subprocess.run(["git", "-C", str(self.repo), *arguments], check=True, capture_output=True)
        source = self.repo / "large.py"
        source.write_text(source.read_text().replace("value_100 = 100\n", "value_100 = 101\n"))
        snapshot = freeze_snapshot(self.repo, self.root / "baseline-state", baseline="HEAD", includes=["large.py"],
                                   line_ranges=["large.py:100:100"], follow_context=False)
        context = {"snapshot_root": str(snapshot.root), "current_files": snapshot.files,
                   "baseline_changed_files": snapshot.baseline_files, "target_paths": snapshot.target_paths,
                   "follow_context": False, "line_ranges": snapshot.line_ranges}
        prepare_snapshot_context(context)
        store = ContextStore(snapshot.root)
        self.assertIn("value_20 = 20", store.read_file("large.py", "baseline", start_line=20, line_count=1)["text"])
        with self.assertRaises(ValueError):
            store.read_file("large.py", "current", start_line=20, line_count=1)
        request = {**self.request, "tree": snapshot.tree, "baseline_tree": snapshot.baseline_tree}
        packet = packet_from(tasks.make_prompt(request, snapshot, "reviewer", ["large.py"], [], {}))
        record = investigation()
        record["evidence"] = [{"path": "large.py", "version": "baseline", "start_line": 20, "end_line": 20}]
        output = reply(packet, [], status="partial", investigation=record)
        self.assertEqual(tasks.validate_reply(output, request, snapshot, tasks.LazySources(snapshot))["investigation"], record)
        output["investigation"]["evidence"][0]["version"] = "current"
        with self.assertRaisesRegex(Exception, "line range"):
            tasks.validate_reply(output, request, snapshot, tasks.LazySources(snapshot))

    def test_L29_end_of_protocol_does_not_accept_missing_final_answer(self):
        def no_answer(packet, stage_dir, options):
            return None
        with self.assertRaises(Exception):
            self.stage(no_answer)
        self.assertFalse(self.saved("reviewer-1").get("complete", False))

    def test_L30_independent_reviewers_can_legitimately_read_same_source(self):
        """test_L30_independent_reviewers_can_legitimately_read_same_source() 核验各阶段可读同一冻结源码，回包没有 findings。"""
        # TODO: D01 另验两名独立首审对同目标交同本地 ID 时各自保留，不互相覆盖或被当作重复冻结。
        # 稳定发现身份须包含固定版本、阶段与审核员；同目标和同源码读取不等于同一个审核执行单元。
        reads = []
        def callback(name, packet, options):
            page = ContextStore(self.snapshot.root).read_file("large.py")
            reads.append((name, page["oid"], page["start_line"]))
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        result = tasks.execute(self.directory, lambda config: self.model(callback))
        self.assertEqual(result["status"], "clear")
        self.assertEqual({name for name, oid, start in reads}, {"reviewer-1", "reviewer-2", "cross", "summary"})
        self.assertEqual(len({oid for name, oid, start in reads}), 1)
        self.assertEqual({start for name, oid, start in reads}, {1})

    def test_L31_missing_worker_keeps_last_reliable_checkpoint(self):
        self.paused_investigation()
        saved = (self.directory / "stages/reviewer-1.json").read_bytes()
        tasks.result_record(self.directory, self.request, "running", "Worker has disappeared")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(tasks.emit(self.directory, as_json=True), 2)
        self.assertEqual(self.result()["status"], "interrupted")
        self.assertEqual((self.directory / "stages/reviewer-1.json").read_bytes(), saved)

    def test_L32_non_pause_interrupted_error_is_a_real_fault(self):
        def failed(name, packet, options):
            raise InterruptedError("Synthetic interrupted I/O: " + name)
        result = tasks.execute(self.directory, lambda config: self.model(failed))
        self.assertEqual(result["status"], "interrupted")
        for stage in result["stages"].values():
            self.assertEqual(stage["status"], "interrupted")
            self.assertIn("Synthetic interrupted I/O", stage["reason"])

    def test_L13_focus_whitespace_and_reordering_are_not_new_investigation(self):
        """test_L13_focus_whitespace_and_reordering_are_not_new_investigation() 排除调查文字整理造成的假推进，不核验有效结论去重。"""
        # TODO: D01 按稳定发现状态区分同结论补充与纯重交，纯重交不能增加完成数或无限延续调查。
        # 冲突冻结项不得再驱动自动调查，同时仍应允许其他待核项推进。
        calls = {}
        def repeated(name, packet, options):
            calls[name] = calls.get(name, 0) + 1
            if calls[name] > 8:
                raise RuntimeError("Test guard detected focus-only progress")
            record = investigation()
            record["focus"] = "rotated focus " + str(calls[name])
            record["established_facts"] = ["First fact", "Second fact"]
            record["evidence"].append({"path": "large.py", "version": "current", "start_line": 201, "end_line": 400})
            if calls[name] % 2:
                record["established_facts"] = ["  Second  fact ", " First fact  "]
                record["evidence"].reverse()
            return reply(packet, [], status="partial", investigation=record)
        result = tasks.execute(self.directory, lambda config: self.model(repeated))
        self.assertEqual(result["status"], "interrupted")
        self.assertNotIn("Test guard", result["summary"])
        self.assertTrue(all(count == 3 for count in calls.values()))

    def test_L21_evidence_only_partial_is_real_progress_and_needs_no_correction(self):
        """test_L21_evidence_only_partial_is_real_progress_and_needs_no_correction() 核验仅调查证据可保存，不把调查计作目标结论。"""
        # TODO: D01 另验待核项从调查推进到有效结论；已有有效结论后再交调查不能重开待办或覆盖结论。
        count = 0
        def callback(packet, stage_dir, options):
            nonlocal count
            count += 1
            if count == 1:
                ContextStore(self.snapshot.root).read_file("large.py")
                record = investigation()
                for key in ("established_facts", "open_questions", "next_steps"):
                    record[key] = []
                output = reply(packet, [], status="partial", investigation=record)
                self.assertIsNone(options["reply_feedback"](json.dumps(output)))
                return output
            self.assertEqual(packet["saved_stage_progress"]["investigation"]["evidence"][0]["end_line"], 200)
            self.read_paths(packet["remaining_targets"])
            return reply(packet)
        self.assertTrue(self.stage(callback)["complete"])
        self.assertEqual(count, 2)

    def test_L14_checkpoint_cannot_claim_nonexistent_or_forbidden_source(self):
        invalid = []
        record = investigation(end=631)
        invalid.append(record)
        record = investigation()
        record["evidence"][0]["path"] = "does-not-exist.py"
        invalid.append(record)
        record = investigation()
        record["evidence"][0]["version"] = "baseline"
        invalid.append(record)
        record = investigation()
        record["established_facts"] = ["fact"] * 21
        invalid.append(record)
        for index, record in enumerate(invalid):
            with self.subTest(case=index):
                with self.assertRaisesRegex(Exception, "checkpoint|evidence|source|line"):
                    self.stage(lambda packet, path, options: reply(packet, [], status="partial", investigation=record),
                               name="invalid-" + str(index))
                self.assertNotIn("investigation", self.saved("invalid-" + str(index)))

    def test_L27_resume_keeps_historical_fault_events(self):
        def fail(name, packet, options):
            raise RuntimeError("Synthetic fault retained across resume: " + name)
        first = tasks.execute(self.directory, lambda config: self.model(fail))
        self.assertEqual(first["status"], "interrupted")
        history = self.directory / "stage-events.jsonl"
        before = history.read_bytes()
        self.assertEqual(tasks.execute(self.directory, lambda config: self.model())["status"], "clear")
        self.assertTrue(history.read_bytes().startswith(before))
        events = [json.loads(line) for line in history.read_text().splitlines()]
        for name in ("reviewer-1", "reviewer-2"):
            self.assertTrue(any(row["stage"] == name and row["status"] == "interrupted"
                                and "retained across resume" in row["reason"] for row in events))

    def test_L26_launch_cannot_reopen_concurrently_completed_task(self):
        tasks.result_record(self.directory, self.request, "running", "Fixture worker is finishing")
        script = """import pathlib,sys
sys.path.insert(0, sys.argv[1]); import review_tasks as tasks
d=pathlib.Path(sys.argv[2])
with tasks.result_lock(d):
    result=tasks.load(d/'result.json')
    print('locked', flush=True); sys.stdin.readline()
    result.update(status='clear', summary='Durable completion before launch decision', incomplete_reason='')
    tasks.save(d/'result.json', result)
"""
        process = subprocess.Popen([sys.executable, "-c", script, str(Path(tasks.__file__).resolve().parent), str(self.directory)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(pool.submit(process.stdout.readline).result(10).strip(), "locked")
                entered = threading.Event()
                def resume():
                    entered.set()
                    tasks.launch(self.directory, 0)
                with patch.object(tasks.subprocess, "Popen") as spawn:
                    pending = pool.submit(resume)
                    self.assertTrue(entered.wait(10))
                    process.stdin.write("publish\n")
                    process.stdin.flush()
                    pending.result(10)
                    spawn.assert_not_called()
            self.assertEqual(process.wait(timeout=10), 0, process.stderr.read())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()
        self.assertEqual(self.result()["status"], "clear")


class Non429FailureTests(ResumeFixture):
    def assert_interrupted(self, callback, reason):
        result = tasks.execute(self.directory, lambda config: self.model(callback))
        self.assertEqual(result["status"], "interrupted")
        self.assertRegex(result["summary"], reason)
        self.assertNotIn("cross", result["stages"])
        self.assertNotIn("summary", result["stages"])
        return result

    def test_V1_invalid_schema_is_not_a_completed_stage(self):
        # TODO: D01 在已有有效结论后另交结构／引用错误包，验证定位拒收且不覆盖历史结论，不制造语义冲突。
        # 本组当前仍须拒绝坏结构、假引文和凭空 unresolved；累计沿用已核验证据不等于允许无证据 ID。
        def invalid(name, packet, options):
            output = reply(packet)
            del output["assessments"]
            return output
        self.assert_interrupted(invalid, "required fields")

    def test_V2_forged_source_quote_is_rejected(self):
        self.request["rules"] = {"rules.md": {"text": "Do not assign the value 1."}}
        tasks.save(self.directory / "request.json", self.request)
        def forged(name, packet, options):
            output = reply(packet, status="issues")
            output["findings"] = [{"id": "forged", "category": "logic", "title": "Forbidden constant", "path": "large.py",
                "line": 1, "question": "Why is the forbidden value assigned?", "reason": "This definition assigns 1.",
                "code_quote": "nonexistent_forged_source = 1", "rule_path": "rules.md", "rule_line": 1,
                "rule_quote": "Do not assign the value 1.", "origin": "uncertain", "baseline_line": 0,
                "origin_reason": "No historical source establishes introduction.", "counterevidence": "No exemption exists."}]
            output["current_category"] = "logic"
            for item in output["assessments"]:
                if item["path"] == "large.py":
                    item["status"] = "issues"
            return output
        self.assert_interrupted(forged, "(?i)quote|original|large.py")

    def test_V3_unresolved_id_without_evidence_is_rejected(self):
        def invalid(name, packet, options):
            output = reply(packet)
            output["unresolved_ids"] = ["missing-evidence-id"]
            return output
        self.assert_interrupted(invalid, "(?i)unresolved|retained")

    def test_E1_authentication_or_protocol_failure_keeps_real_reason(self):
        from model_common import ModelFailure
        def failed(name, packet, options):
            raise ModelFailure("Synthetic authentication failure before source access: " + name)
        self.assert_interrupted(failed, "authentication failure")

    def test_E2_non429_capacity_and_underlying_timeout_are_real_faults(self):
        from model_common import ModelFailure
        for error in (ModelFailure("Synthetic request exceeds context character limit"),
                      ModelFailure("Synthetic non-429 upstream HTTP 503"),
                      subprocess.TimeoutExpired(["synthetic-offline-adapter"], 0.01)):
            with self.subTest(error=type(error).__name__, reason=str(error)):
                def failed(name, packet, options):
                    raise error
                result = self.assert_interrupted(failed, "context character limit|HTTP 503|TimeoutExpired")
                self.assertNotEqual(result["status"], "paused")

    def test_E3_missing_frozen_source_does_not_read_live_replacement(self):
        (self.snapshot.root / "current/large.py").unlink()
        (self.repo / "large.py").write_text("LIVE_REPLACEMENT_MUST_NOT_BE_USED\n")
        def failed(name, packet, options):
            ContextStore(self.snapshot.root).read_file("large.py")
            return reply(packet)
        self.assert_interrupted(failed, "(?i)large.py|frozen|source|file")

    def test_E5_worker_process_startup_failure_is_not_reviewer_partial(self):
        runner = self.root / "failed_worker.py"
        runner.write_text("raise SystemExit(4)\n")
        request = copy.deepcopy(self.request)
        request["runner"] = str(runner)
        tasks.save(self.directory / "request.json", request)
        tasks.launch(self.directory, 0)
        result = self.result()
        self.assertEqual(result["status"], "interrupted")
        self.assertIn("could not start", result["summary"].lower())
        self.assertEqual(list((self.directory / "stages").glob("*.json")), [])


class OrderedReviewerMatrixTests(ResumeFixture):
    pass


class ReviewerExitScheduleTests(ResumeFixture):
    pass


def matrix_test(left, right, schedule=None):
    def test(self):
        self.matrix_case(left, right, schedule=schedule)
    return test


for case_id, events in MATRIX_CASES.items():
    setattr(OrderedReviewerMatrixTests, "test_" + case_id + "_" + "_".join(event.replace("+", "plus") for event in events),
            matrix_test(*events))
    for schedule in ("r1_first", "r2_first", "simultaneous"):
        setattr(ReviewerExitScheduleTests,
                "test_" + case_id + "_" + "_".join(event.replace("+", "plus") for event in events) + "_" + schedule,
                matrix_test(*events, schedule=schedule))


# 记录的是可执行用例落点；原生适配器能力和真实模型验收必须另引自己的运行证据。
CASE_TESTS = {case_id: ("OrderedReviewerMatrixTests.test_" + case_id + "_" +
                       "_".join(event.replace("+", "plus") for event in events), *(
                       "ReviewerExitScheduleTests.test_" + case_id + "_" +
                       "_".join(event.replace("+", "plus") for event in events) + "_" + schedule
                       for schedule in ("r1_first", "r2_first", "simultaneous")))
              for case_id, events in MATRIX_CASES.items()}
CASE_TESTS.update({f"L{number:02}": tuple("ResumeLifecycleTests." + name for name in dir(ResumeLifecycleTests)
                                       if name.startswith(f"test_L{number:02}_")) for number in range(1, 33)})
CASE_TESTS.update({category: tuple("Non429FailureTests." + name for name in dir(Non429FailureTests)
                                 if name.startswith("test_" + category + "_"))
                   for category in ("V1", "V2", "V3", "E1", "E2", "E3", "E5")})
CASE_TESTS["E4"] = ("ResumeLifecycleTests.test_L25_checkpoint_write_failure_is_not_completed_work",)


if __name__ == "__main__":
    unittest.main()
