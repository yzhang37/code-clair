"""test_review_finding_ledger.py 用确定性本批交付验收 D01 的累计状态、冻结及生产交接。

台账状态以契约给定的 ID 集合和状态转换为判据，目标 assessment 另按真实冻结文件核对。
客户端只交本次更新；生产代码负责沿用旧项、保留完整消息、保存检查点并生成下一次交接。
同单元相反的有效结论冻结该项，正常独立首审和首次跨阶段反证仍分别经过原有审核链。
存储、发布和调用尾部故障分别注入，验收已接受记录能否从磁盘及对外 JSON 实际取得。
所有规则、问题与反证都是协议样本，不证明真实代码存在 Bug，也不代替模型的语义判断。
测试只使用临时仓库和客户端替身，不连接模型、不启动宿主任务或后台审核。
"""

import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from i18n import tr
from model_common import ModelFailure
from review import Incomplete
from review_snapshot import freeze_snapshot
import review_ledger as ledger
import review_tasks as tasks


class LedgerFixture(unittest.TestCase):
    """LedgerFixture 建立真实冻结源与隔离任务，为纯台账和 runner 路径提供相同的合法样本。

    finding ID 只表示既定稳定身份，样本不要求生产代码猜测多个 ID 是否语义相同。
    预期集合由测试直接指定；构造器不替生产代码合并历史或计算待办。
    """

    def setUp(self):
        """setUp() 冻结两个必审目标和一个关联源，并为每项测试建立独立的私有任务目录。"""
        temporary = tempfile.TemporaryDirectory(prefix="clarity-finding-ledger-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "a.py").write_text("value = 1\nvalue = 2\n", encoding="utf-8")
        (self.repo / "b.py").write_text("other = 1\nother = 2\n", encoding="utf-8")
        (self.repo / "outside.py").write_text("context = 1\ncontext = 2\n", encoding="utf-8")
        self.snapshot = freeze_snapshot(self.repo, self.root / "state", includes=["a.py", "b.py"])
        self.directory = self.root / "state" / "tasks" / "ledger-task"
        self.request = {
            "snapshot_id": "ledger-task", "tree": self.snapshot.tree,
            "baseline_tree": self.snapshot.baseline_tree, "snapshot_root": str(self.snapshot.root),
            "repository": {"worktree_root": str(self.repo)},
            "rules": {"rules.md": {"text": "Avoid invalid values."}},
            "responses": [], "config": {"reviewers": 2},
        }
        tasks.save(self.directory / "request.json", self.request)
        tasks.result_record(self.directory, self.request, "paused", "Ready for isolated D01 acceptance.")
        self.message_number = 0

    def finding(self, identifier="f01", path="a.py", line=1):
        """finding() 为稳定身份提供真实源及正式规则引文，不在构造时声明它已经完成调查。"""
        quote = {"a.py": "value", "b.py": "other", "outside.py": "context"}[path]
        return {
            "id": identifier, "category": "logic", "title": "Check the selected value",
            "path": path, "line": line, "question": "Does this selected value violate the supplied rule?",
            "reason": "The selected value was checked against the supplied rule.",
            "code_quote": f"{quote} = {line}", "rule_path": "rules.md", "rule_line": 1,
            "rule_quote": "Avoid invalid values.", "origin": "uncertain", "baseline_line": 0,
            "origin_reason": "No reliable historical comparison is available.",
            "counterevidence": "The alternative interpretation was checked using the frozen source.",
        }

    def decision(self, identifier, status, reason=None):
        """decision() 仅构造本批一项明确处置，理由不由当前累计状态倒推。"""
        return {"id": identifier, "status": status,
                "reason": reason or f"Frozen evidence supports the {status} disposition of {identifier}."}

    def investigation(self, fact="The selected frozen value was inspected."):
        """investigation() 提供有真实坐标的在途事实，不能替代目标结论或 finding 有效处置。"""
        return {"focus": "Inspect the remaining selected value.", "established_facts": [fact],
                "open_questions": ["Does the remaining candidate withstand counterevidence?"],
                "next_steps": ["Inspect the next remaining candidate."],
                "evidence": [{"path": "a.py", "version": "current", "start_line": 1, "end_line": 1}]}

    def reply(self, paths=(), *, findings=(), decisions=(), resolved=(), unresolved=(),
              partial=False, status=None, investigation=None, statuses=None):
        """reply() 构造只含本批更新的回包，省略项不会在替身中从旧提示回填。

        status 和逐目标状态可由具体场景明确指定，使累计问题与本包目标声明之间的关系可独立验收。
        只有调查或 finding 变化时允许 paths 为空；这不会偷偷生成任何目标已审记录。
        """
        findings = copy.deepcopy(list(findings))
        statuses = statuses or {}
        output = {
            "snapshot_id": self.request["snapshot_id"],
            "status": status or ("partial" if partial else "issues" if any(
                tasks.in_scope(self.snapshot, item) for item in findings) else "clear"),
            "covered_paths": list(paths), "findings": findings,
            "resolved": copy.deepcopy(list(resolved)), "unresolved_ids": list(unresolved),
            "current_category": "logic" if findings else "",
            "summary": "Checked the supplied frozen source and counterevidence.",
            "incomplete_reason": "Some required investigation remains." if partial else "",
            "assessments": [{"path": path, "status": statuses.get(path, "issues" if any(
                item["path"] == path and tasks.in_scope(self.snapshot, item) for item in findings) else "clear"),
                "reason": "Checked this selected target under the supplied formal rule."} for path in paths],
        }
        if decisions:
            output["finding_decisions"] = copy.deepcopy(list(decisions))
        if investigation is not None:
            output["investigation"] = copy.deepcopy(investigation)
        return output

    def new_ledger(self, *, stage="cross", prior=(), progress=None):
        """new_ledger() 用固定请求与持久阶段名调用实际台账入口，不生成会话级替代身份。"""
        return ledger.create_ledger({"snapshot_id": self.request["snapshot_id"], "stage": stage},
                                    prior=prior, progress=progress)

    def merge(self, current, reply, *, raw_text=None, message_id=None, source=None):
        """merge() 调用纯台账生产入口并验证输入不可变，原文和消息身份由本次真实交付提供。"""
        self.message_number += 1
        original = copy.deepcopy((current, reply))
        updated, change = ledger.merge_reply(
            current, reply, message_id=message_id or f"message-{self.message_number}",
            raw_text=raw_text if raw_text is not None else json.dumps(reply, ensure_ascii=False),
            source=source or {"stage": current["binding"]["stage"], "delivery": "feedback"})
        self.assertEqual((current, reply), original)
        return updated, change

    def assert_states(self, current, *, confirmed=(), dismissed=(), pending=(), conflict=()):
        """assert_states() 将生产计数与测试明确给定的完整集合比较，不能只凭总数碰巧相等通过。"""
        expected = {"confirmed": set(confirmed), "dismissed": set(dismissed),
                    "pending": set(pending), "conflict": set(conflict)}
        counts = ledger.ledger_counts(current)
        self.assertEqual(counts["total"], sum(map(len, expected.values())))
        for status, identifiers in expected.items():
            self.assertEqual(set(counts[status + "_ids"]), identifiers)
            self.assertEqual(counts[status], len(identifiers))
        self.assertEqual(set(current["entries"]), set().union(*expected.values()))

    def saved(self, stage="cross"):
        """saved() 每次重新读取阶段检查点，避免把客户端内存误当成已保存结果。"""
        return tasks.load(self.directory / "stages" / (stage + ".json"))

    def run_stage(self, client, *, stage="cross", role="cross", prior=()):
        """run_stage() 通过生产固定任务入口执行隔离客户端，不启动后台任务或真实审核员。"""
        return tasks.run_stage(self.directory, self.request, self.snapshot, stage, role, list(prior), client)

    def emitted_json(self):
        """emitted_json() 解码真正对外打印的 JSON，让完整交接验收包含发布边界。"""
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            self.last_emit_exit = tasks.emit(self.directory, as_json=True)
        return json.loads(stream.getvalue())

    def client(self, handler):
        """client() 把确定性脚本接到真实 client.run 接点，脚本按持久阶段识别角色而非猜并发次序。"""
        outer = self

        class DeltaClient:
            def run(self, prompt, schema, stage_dir, **options):
                """run() 只交由脚本明确构造的本批内容，不从 prior 或 saved 自动回填旧发现。"""
                packet = json.loads(prompt.rsplit("\n", 1)[1])
                outer.assertEqual(packet["snapshot_id"], outer.request["snapshot_id"])
                return handler(Path(stage_dir).parent.name, packet, {**options, "stage_dir": Path(stage_dir)})

        return DeltaClient()

    def write_checkpoint(self, current, *, stage="cross", investigation=None):
        """write_checkpoint() 只准备测试前置状态，后续接收、失败和恢复均由实际 runner 执行。"""
        projection = ledger.ledger_projection(current)
        progress = {"assessments": [], "round": 1, "complete": False, "stalled_rounds": 0,
                    "summary": "Earlier accepted checkpoint.", "current_category": "logic",
                    "incomplete_reason": "Other investigation remains.", "finding_ledger": current,
                    **{key: projection[key] for key in ("findings", "resolved", "unresolved_ids")}}
        if investigation is not None:
            progress["investigation"] = investigation
        tasks.save(self.directory / "stages" / (stage + ".json"), progress)
        return progress

    def prepared_change(self, kind, stage):
        """prepared_change() 分别给五种接收动作准备必要旧证据，避免存储测试在无关校验处提前失败。"""
        current = self.new_ledger(stage=stage)
        if kind in {"dismissed", "duplicate", "conflict"}:
            status = "pending" if kind == "dismissed" else "confirmed"
            current, _ = self.merge(current, self.reply(findings=[self.finding()],
                decisions=[self.decision("f01", status)], partial=True))
        self.write_checkpoint(current, stage=stage)
        if kind == "confirmed":
            answer = self.reply(findings=[self.finding()], partial=True)
        elif kind == "investigation":
            answer = self.reply(investigation=self.investigation(), partial=True)
        else:
            status = "confirmed" if kind == "duplicate" else "dismissed"
            answer = self.reply(decisions=[self.decision("f01", status, "New accepted evidence for this delivery.")], partial=True)
        return answer


class LedgerStateTests(LedgerFixture):
    def test_stable_id_cannot_change_the_accepted_source_or_rule_location(self):
        """test_stable_id_cannot_change_the_accepted_source_or_rule_location() 同结论重交不能改稳定ID的证据身份。"""
        current, _ = self.merge(self.new_ledger(), self.reply(findings=[self.finding()]))
        for field, value in (("path", "outside.py"), ("line", 3), ("rule_path", "other-rules.md"), ("rule_line", 2)):
            with self.subTest(field=field):
                before = copy.deepcopy(current)
                changed = {**self.finding(), field: value}
                with self.assertRaisesRegex(ValueError, "Stable finding identity") as raised:
                    self.merge(current, self.reply(findings=[changed]))
                self.assertIn(field, str(raised.exception))
                self.assertEqual(current, before)

    """LedgerStateTests 按既定稳定身份验收累计转换，不借生产转换结果生成预期答案。"""

    def test_39_findings_accept_two_delta_batches_and_new_finding_40(self):
        """test_39_findings_accept_two_delta_batches_and_new_finding_40() 核对 39→8/31→15/24 及新增项不会漏出统计。"""
        identifiers = [f"f{number:02}" for number in range(1, 40)]
        current = self.new_ledger(prior=[{"findings": [self.finding(value) for value in identifiers]}])
        self.assert_states(current, pending=identifiers)
        first = [self.decision(f"f{number:02}", "confirmed" if number <= 5 else "dismissed")
                 for number in range(1, 9)]
        current, _ = self.merge(current, self.reply(decisions=first, partial=True))
        self.assert_states(current, confirmed=[f"f{number:02}" for number in range(1, 6)],
                           dismissed=["f06", "f07", "f08"], pending=[f"f{number:02}" for number in range(9, 40)])
        second = [self.decision(f"f{number:02}", "confirmed") for number in [9, 11, 12, 13, 14, 15]]
        second += [self.decision("f16", "dismissed"), self.decision("f10", "pending")]
        current, _ = self.merge(current, self.reply(decisions=second, partial=True, investigation=self.investigation()))
        confirmed = [f"f{number:02}" for number in [1, 2, 3, 4, 5, 9, 11, 12, 13, 14, 15]]
        dismissed = ["f06", "f07", "f08", "f16"]
        pending = ["f10", *[f"f{number:02}" for number in range(17, 40)]]
        self.assert_states(current, confirmed=confirmed, dismissed=dismissed, pending=pending)
        self.assertEqual(len(confirmed) + len(dismissed), 15)
        self.assertEqual(len(pending), 24)
        answer = self.reply(findings=[self.finding("f40")], decisions=[self.decision("f40", "pending")], partial=True)
        current, _ = self.merge(current, answer)
        current, duplicate = self.merge(current, answer)
        self.assert_states(current, confirmed=confirmed, dismissed=dismissed, pending=[*pending, "f40"])
        self.assertEqual(ledger.ledger_counts(current)["total"], 40)
        self.assertFalse(duplicate["advanced"])

    def test_pending_changes_only_after_accepted_valid_decision(self):
        """test_pending_changes_only_after_accepted_valid_decision() 分别核对成立与误报仅完成指定项。"""
        for status in ("confirmed", "dismissed"):
            with self.subTest(status=status):
                current = self.new_ledger(prior=[{"findings": [self.finding("f01"), self.finding("f02")]}])
                current, change = self.merge(current, self.reply(decisions=[self.decision("f01", status)], partial=True))
                self.assert_states(current, pending=["f02"], **{status: ["f01"]})
                self.assertTrue(change["advanced"])

    def test_investigation_can_progress_to_a_conclusion_once(self):
        """test_investigation_can_progress_to_a_conclusion_once() 保存调查后允许正常得出有效结论，不把推进误认成冲突。"""
        current = self.new_ledger()
        answer = self.reply(findings=[self.finding()], decisions=[self.decision("f01", "pending")],
                            investigation=self.investigation(), partial=True)
        current, _ = self.merge(current, answer)
        self.assert_states(current, pending=["f01"])
        for status in ("confirmed", "dismissed"):
            with self.subTest(status=status):
                concluded, _ = self.merge(current, self.reply(decisions=[self.decision("f01", status)], partial=True))
                self.assert_states(concluded, **{status: ["f01"]})
                self.assertFalse(concluded["entries"]["f01"]["frozen"])
                self.assertGreaterEqual(len(concluded["entries"]["f01"]["history"]), 2)

    def test_completed_finding_does_not_return_to_pending(self):
        """test_completed_finding_does_not_return_to_pending() 后交调查不撤销已有成立或误报结论。"""
        for status in ("confirmed", "dismissed"):
            with self.subTest(status=status):
                current, _ = self.merge(self.new_ledger(prior=[{"findings": [self.finding()]}]), self.reply(findings=[self.finding()],
                    decisions=[self.decision("f01", status)], partial=True))
                current, change = self.merge(current, self.reply(decisions=[self.decision("f01", "pending")], partial=True))
                self.assert_states(current, **{status: ["f01"]})
                self.assertFalse(change["advanced"])
                self.assertEqual(len([item for item in current["messages"].values() if item["raw_text"] is not None]), 2)

    def test_omitting_old_pending_conclusions_and_conflict_changes_nothing(self):
        """test_omitting_old_pending_conclusions_and_conflict_changes_nothing() 缺席不解除、不完成、不清除调查身份或解冻。"""
        current = self.new_ledger(prior=[{"findings": [self.finding(f"f{number:02}") for number in range(1, 6)]}])
        current, _ = self.merge(current, self.reply(decisions=[self.decision("f02", "confirmed"),
            self.decision("f03", "dismissed"), self.decision("f04", "confirmed")], partial=True))
        current, _ = self.merge(current, self.reply(decisions=[self.decision("f04", "dismissed")], partial=True))
        old_entries = copy.deepcopy(current["entries"])
        current, _ = self.merge(current, self.reply(findings=[self.finding("f06")],
            decisions=[self.decision("f06", "confirmed")], partial=True))
        for identifier, old in old_entries.items():
            self.assertEqual(current["entries"][identifier], old)
        self.assert_states(current, confirmed=["f02", "f06"], dismissed=["f03"],
                           pending=["f01", "f05"], conflict=["f04"])

    def test_replayed_message_and_reordered_duplicate_do_not_advance(self):
        """test_replayed_message_and_reordered_duplicate_do_not_advance() 消息重放幂等，真实重复保留原文但不增加完成。"""
        answer = self.reply(findings=[self.finding("f01"), self.finding("f02")], partial=True)
        current, _ = self.merge(self.new_ledger(), answer, message_id="accepted-answer")
        before = copy.deepcopy(current)
        current, replay = self.merge(current, answer, message_id="accepted-answer")
        self.assertEqual(current, before)
        self.assertTrue(replay["replayed"])
        self.assertFalse(replay["advanced"])
        answer["findings"].reverse()
        answer["summary"] = "The same already delivered conclusions in a different order."
        current, change = self.merge(current, answer)
        self.assertFalse(change["advanced"])
        self.assertEqual(set(change["duplicate_ids"]), {"f01", "f02"})
        self.assert_states(current, confirmed=["f01", "f02"])
        self.assertEqual(len(current["messages"]), 2)

    def test_same_result_supplement_is_retained_without_completing_twice(self):
        """test_same_result_supplement_is_retained_without_completing_twice() 成立与误报的补充对称保留，完成集合各只包含一项。"""
        for status in ("confirmed", "dismissed"):
            with self.subTest(status=status):
                first = self.reply(findings=[self.finding()], decisions=[self.decision("f01", status, "Original evidence.")], partial=True)
                current, _ = self.merge(self.new_ledger(prior=[{"findings": [self.finding()]}]), first)
                supplemental = self.reply(decisions=[self.decision("f01", status, "Additional counterevidence was inspected.")], partial=True)
                current, change = self.merge(current, supplemental)
                self.assert_states(current, **{status: ["f01"]})
                self.assertEqual(change["duplicate_ids"], ["f01"])
                self.assertFalse(change["advanced"])
                self.assertEqual(len([item for item in current["messages"].values() if item["raw_text"] is not None]), 2)
                self.assertEqual(current["entries"]["f01"]["history"][-1]["reason"],
                                 "Additional counterevidence was inspected.")

    def test_opposite_valid_conclusions_freeze_in_both_directions(self):
        """test_opposite_valid_conclusions_freeze_in_both_directions() 同单元双向反转均保存双方消息并冻结该项。"""
        for first, second in (("confirmed", "dismissed"), ("dismissed", "confirmed")):
            with self.subTest(first=first):
                one = self.reply(findings=[self.finding()], decisions=[self.decision("f01", first)], partial=True)
                raw_one = json.dumps(one, ensure_ascii=False, indent=2) + "\n"
                current, _ = self.merge(self.new_ledger(prior=[{"findings": [self.finding()]}]), one, raw_text=raw_one)
                two = self.reply(decisions=[self.decision("f01", second)], partial=True)
                raw_two = "\n" + json.dumps(two, ensure_ascii=False) + "\n"
                current, change = self.merge(current, two, raw_text=raw_two)
                self.assert_states(current, conflict=["f01"])
                self.assertTrue(current["entries"]["f01"]["frozen"])
                self.assertEqual(change["conflict_ids"], ["f01"])
                messages = sorted((item for item in ledger.ledger_view(current)["messages"].values()
                                   if item["raw_text"] is not None), key=lambda item: item["sequence"])
                self.assertEqual([item["raw_text"] for item in messages], [raw_one, raw_two])
                self.assertLess(messages[0]["sequence"], messages[1]["sequence"])
                current, _ = self.merge(current, self.reply(findings=[self.finding("f02")], partial=True))
                self.assert_states(current, confirmed=["f02"], conflict=["f01"])

    def test_third_delivery_restore_and_later_stage_cannot_thaw_conflict(self):
        """test_third_delivery_restore_and_later_stage_cannot_thaw_conflict() 第三份结论、恢复和跨阶段都保留既有冻结。"""
        current, _ = self.merge(self.new_ledger(), self.reply(findings=[self.finding()], partial=True))
        current, _ = self.merge(current, self.reply(decisions=[self.decision("f01", "dismissed")], partial=True))
        for status in ("confirmed", "dismissed", "pending"):
            current = self.new_ledger(progress={"finding_ledger": current})
            current, _ = self.merge(current, self.reply(decisions=[self.decision("f01", status)], partial=True))
            self.assert_states(current, conflict=["f01"])
        inherited = self.new_ledger(stage="summary", prior=[{"finding_ledger": current}])
        inherited, _ = self.merge(inherited, self.reply(decisions=[self.decision("f01", "dismissed")], partial=True))
        self.assert_states(inherited, conflict=["f01"])
        self.assertGreaterEqual(len(ledger.ledger_view(inherited)["messages"]), 6)

    def test_new_stage_accepts_first_counterevidence_without_conflict(self):
        """test_new_stage_accepts_first_counterevidence_without_conflict() 普通首审结论进入 cross 后可首次有效反证。"""
        first, _ = self.merge(self.new_ledger(stage="reviewer-1"), self.reply(findings=[self.finding("reviewer-1:f01")]))
        current = self.new_ledger(prior=[{"finding_ledger": first}])
        self.assert_states(current, pending=["reviewer-1:f01"])
        current, _ = self.merge(current, self.reply(decisions=[self.decision("reviewer-1:f01", "dismissed")]))
        self.assert_states(current, dismissed=["reviewer-1:f01"])
        self.assertFalse(current["entries"]["reviewer-1:f01"]["frozen"])

    def test_persistent_binding_rejects_wrong_snapshot_and_stage(self):
        """test_persistent_binding_rejects_wrong_snapshot_and_stage() 绑定错误明确拒绝，合法恢复保留完整已有状态。"""
        current, _ = self.merge(self.new_ledger(), self.reply(findings=[self.finding()], partial=True))
        for binding in ({"snapshot_id": "another-version", "stage": "cross"},
                        {"snapshot_id": self.request["snapshot_id"], "stage": "summary"}):
            with self.subTest(binding=binding):
                before = copy.deepcopy(current)
                with self.assertRaises(ValueError):
                    ledger.create_ledger(binding, progress={"finding_ledger": current})
                self.assertEqual(current, before)
        restored = self.new_ledger(progress={"finding_ledger": current})
        self.assertEqual(restored, current)

    def test_legacy_shapes_keep_confirmed_human_disputes_and_old_pending_ids(self):
        """test_legacy_shapes_keep_confirmed_human_disputes_and_old_pending_ids() 区分同包证据加未决声明与仅旧 ID 的继续调查。"""
        current, _ = self.merge(self.new_ledger(), self.reply(findings=[self.finding()], unresolved=["f01"]))
        self.assert_states(current, confirmed=["f01"])
        pending = self.new_ledger(prior=[{"findings": [self.finding()]}])
        pending, _ = self.merge(pending, self.reply(unresolved=["f01"], partial=True))
        self.assert_states(pending, pending=["f01"])

    def test_scope_counts_preserve_all_records_and_separate_blocking_set(self):
        """test_scope_counts_preserve_all_records_and_separate_blocking_set() 范围过滤只决定阻断集合，不删范围外未决或冲突。"""
        current, _ = self.merge(self.new_ledger(), self.reply(findings=[self.finding("inside"), self.finding("outside", "outside.py")],
            decisions=[self.decision("inside", "pending"), self.decision("outside", "confirmed")], partial=True))
        current, _ = self.merge(current, self.reply(decisions=[self.decision("outside", "dismissed")], partial=True))
        counts = ledger.ledger_counts(current, blocking=lambda finding: finding["path"] == "a.py")
        self.assertEqual(counts["total"], 2)
        self.assertEqual(counts["conflict_ids"], ["outside"])
        self.assertEqual(counts["blocking_pending_ids"], ["inside"])
        self.assertEqual(counts["blocking_conflict_ids"], [])


class LedgerRunnerTests(LedgerFixture):
    """LedgerRunnerTests 检查累计账在真实核验、落盘、恢复、阶段链及对外交付之间的关系。

    脚本只决定本轮合法回包及故障时点；被省略的历史必须由生产代码保存并交还下一次调用。
    冻结是业务缺口，存储与调用失败才是实际故障，两条路径的最终状态分别断言。
    """

    def test_39_delta_batches_restore_exact_24_and_allow_arbitrary_next_choice(self):
        """test_39_delta_batches_restore_exact_24_and_allow_arbitrary_next_choice() 用实际三次 prompt 核对 8/31、15/24 和自主调查顺序。"""
        prior = [{"findings": [self.finding(f"f{number:02}") for number in range(1, 40)]}]
        calls = []
        expected_pending = ["f10", *[f"f{number:02}" for number in range(17, 40)]]
        notes = self.investigation("Candidate f10 remains under investigation without a conclusion.")

        def batches(stage, packet, options):
            calls.append(packet)
            pending = set(packet["finding_progress"]["pending_ids"])
            if len(calls) == 1:
                self.assertEqual(pending, {f"f{number:02}" for number in range(1, 40)})
                return self.reply(decisions=[self.decision(f"f{number:02}", "confirmed" if number <= 5 else "dismissed")
                    for number in range(1, 9)], partial=True)
            if len(calls) == 2:
                self.assertEqual(pending, {f"f{number:02}" for number in range(9, 40)})
                self.assertEqual(packet["finding_progress"]["confirmed"] + packet["finding_progress"]["dismissed"], 8)
                updates = [self.decision(f"f{number:02}", "confirmed") for number in [9, 11, 12, 13, 14, 15]]
                return self.reply(decisions=[*updates, self.decision("f16", "dismissed"), self.decision("f10", "pending")],
                                  partial=True, investigation=notes)
            self.assertEqual(pending, set(expected_pending))
            self.assertEqual(packet["finding_progress"]["pending"], 24)
            self.assertEqual(packet["saved_stage_progress"]["investigation"], notes)
            raise ModelFailure("Synthetic stop after observing the third-round handoff.")

        with self.assertRaisesRegex(ModelFailure, "third-round handoff"):
            self.run_stage(self.client(batches), prior=prior)
        saved = self.saved()
        confirmed = [f"f{number:02}" for number in [1, 2, 3, 4, 5, 9, 11, 12, 13, 14, 15]]
        self.assert_states(saved["finding_ledger"], confirmed=confirmed, dismissed=["f06", "f07", "f08", "f16"], pending=expected_pending)
        self.assertFalse(saved["complete"])

        def resumed(stage, packet, options):
            self.assertEqual(set(packet["finding_progress"]["pending_ids"]), set(expected_pending))
            self.assertEqual(packet["finding_progress"]["confirmed"] + packet["finding_progress"]["dismissed"], 15)
            self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(
                decisions=[self.decision("f39", "dismissed")], partial=True))))
            raise ModelFailure("Synthetic stop after accepting the chosen last ID first.")

        with self.assertRaisesRegex(ModelFailure, "chosen last ID"):
            self.run_stage(self.client(resumed), prior=prior)
        self.assert_states(self.saved()["finding_ledger"], confirmed=confirmed,
            dismissed=["f06", "f07", "f08", "f16", "f39"], pending=expected_pending[:-1])

    def test_target_assessments_and_finding_dispositions_are_separate_sets(self):
        """test_target_assessments_and_finding_dispositions_are_separate_sets() 一个目标的三个发现不能代替另一个目标结论。"""
        answer = self.reply(["a.py", "b.py"], findings=[self.finding(f"f{number:02}") for number in range(1, 4)])
        result = self.run_stage(self.client(lambda stage, packet, options: answer), stage="reviewer-1", role="reviewer")
        self.assertTrue(result["complete"])
        self.assertEqual({item["path"] for item in result["assessments"]}, {"a.py", "b.py"})
        self.assert_states(result["finding_ledger"], confirmed=["reviewer-1:f01", "reviewer-1:f02", "reviewer-1:f03"])

    def test_bad_opposite_references_preserve_the_accepted_conclusion(self):
        """test_bad_opposite_references_preserve_the_accepted_conclusion() 引用错误须先定位，不能凭相反措辞冻结旧结论。"""
        for key, bad_value, location in (("code_quote", "invented source", "a.py"),
                                         ("rule_quote", "invented rule", "rules.md"),
                                         ("line", 200, "a.py")):
            with self.subTest(field=key):
                stage = "bad-reference-" + key
                def invalid(stage_name, packet, options):
                    good = self.reply(findings=[self.finding()], partial=True)
                    self.assertIsNone(options["reply_feedback"](json.dumps(good)))
                    before = copy.deepcopy(self.saved(stage)["finding_ledger"])
                    issue = {**self.finding(), key: bad_value}
                    bad = self.reply(findings=[issue], decisions=[self.decision("f01", "dismissed")], partial=True)
                    feedback = options["reply_feedback"](json.dumps(bad))
                    self.assertIsInstance(feedback, str)
                    self.assertIn(location, feedback)
                    self.assertEqual(self.saved(stage)["finding_ledger"], before)
                    raise ModelFailure("Synthetic stop after a rejected reference.")
                with self.assertRaisesRegex(ModelFailure, "rejected reference"):
                    self.run_stage(self.client(invalid), stage=stage)
                self.assert_states(self.saved(stage)["finding_ledger"], confirmed=["f01"])

    def test_malformed_followups_preserve_accepted_records(self):
        """test_malformed_followups_preserve_accepted_records() 坏结构、非法新 ID 和空解除理由均不覆盖已有有效结论。"""
        def invalid(stage, packet, options):
            self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(findings=[self.finding()], partial=True))))
            before = copy.deepcopy(self.saved()["finding_ledger"])
            malformed = self.reply(partial=True)
            del malformed["resolved"]
            wrong_type = {**self.reply(partial=True), "finding_decisions": "not an array"}
            dangling = self.reply(decisions=[self.decision("unknown-id", "confirmed")], partial=True)
            empty_reason = self.reply(resolved=[{"id": "f01", "reason": " "}], partial=True)
            for candidate, identifier in ((malformed, "resolved"), (wrong_type, "finding_decisions"),
                                          (dangling, "unknown-id"),
                                          (empty_reason, tr("A withdrawn finding has no retained counterevidence rationale"))):
                feedback = options["reply_feedback"](json.dumps(candidate))
                self.assertIsInstance(feedback, str)
                self.assertIn(identifier, feedback)
                self.assertEqual(self.saved()["finding_ledger"], before)
            raise ModelFailure("Synthetic stop after rejected structures.")
        with self.assertRaisesRegex(ModelFailure, "rejected structures"):
            self.run_stage(self.client(invalid))

    def test_duplicate_feedback_names_completed_and_remaining_ids(self):
        """test_duplicate_feedback_names_completed_and_remaining_ids() 成立和误报重交都保存补充，再指出已做项与真实余项。"""
        for status in ("confirmed", "dismissed"):
            with self.subTest(status=status):
                stage = "duplicate-" + status
                prior = [{"findings": [self.finding("f01"), self.finding("f02")]}]
                def duplicate(stage_name, packet, options):
                    first = self.reply(decisions=[self.decision("f01", status)], partial=True)
                    self.assertIsNone(options["reply_feedback"](json.dumps(first)))
                    extra = self.reply(decisions=[self.decision("f01", status, "Supplemental evidence retained.")], partial=True)
                    feedback = options["reply_feedback"](json.dumps(extra))
                    self.assertIsInstance(feedback, str)
                    self.assertIn("f01", feedback)
                    self.assertIn("f02", feedback)
                    self.assert_states(self.saved(stage)["finding_ledger"], pending=["f02"], **{status: ["f01"]})
                    self.assertEqual(self.saved(stage)["finding_ledger"]["entries"]["f01"]["history"][-1]["reason"],
                                     "Supplemental evidence retained.")
                    raise ModelFailure("Synthetic stop after accepting duplicate supplementation.")
                with self.assertRaisesRegex(ModelFailure, "duplicate supplementation"):
                    self.run_stage(self.client(duplicate), stage=stage, prior=prior)

    def test_wrong_snapshot_followup_cannot_modify_accepted_ledger(self):
        """test_wrong_snapshot_followup_cannot_modify_accepted_ledger() 相同 ID 的错版本回包既不能覆盖也不能制造本版冲突。"""
        def invalid(stage, packet, options):
            self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(findings=[self.finding()], partial=True))))
            before = copy.deepcopy(self.saved()["finding_ledger"])
            wrong = self.reply(decisions=[self.decision("f01", "dismissed")], partial=True)
            wrong["snapshot_id"] = "a-different-frozen-version"
            feedback = options["reply_feedback"](json.dumps(wrong))
            self.assertIsInstance(feedback, str)
            self.assertEqual(self.saved()["finding_ledger"], before)
            raise ModelFailure("Synthetic stop after a rejected version.")
        with self.assertRaisesRegex(ModelFailure, "rejected version"):
            self.run_stage(self.client(invalid))
        self.assert_states(self.saved()["finding_ledger"], confirmed=["f01"])

    def test_repeated_reordered_conclusions_do_not_refresh_stalled_work(self):
        """test_repeated_reordered_conclusions_do_not_refresh_stalled_work() 改摘要和排列不能让纯重复无限刷新停滞。"""
        calls = []
        prior = [{"findings": [self.finding("f01"), self.finding("f02"), self.finding("f03")]}]
        def repeated(stage, packet, options):
            calls.append(packet)
            self.assertLessEqual(len(calls), 5, "Pure duplicates must reach the existing bounded stop.")
            identifiers = ["f01", "f02"] if len(calls) % 2 else ["f02", "f01"]
            answer = self.reply(decisions=[self.decision(value, "confirmed", f"Same conclusion phrased on delivery {len(calls)}.")
                                          for value in identifiers], partial=True)
            answer["summary"] += str(len(calls))
            return answer
        with self.assertRaises(Incomplete):
            self.run_stage(self.client(repeated), prior=prior)
        self.assert_states(self.saved()["finding_ledger"], confirmed=["f01", "f02"], pending=["f03"])
        self.assertGreaterEqual(self.saved()["stalled_rounds"], 2)

    def test_feedback_and_final_return_share_one_completion_and_round(self):
        """test_feedback_and_final_return_share_one_completion_and_round() 收据证明同一真实回答，反馈与最终返回只记一次。"""
        def duplicate(stage, packet, options):
            answer = self.reply(["a.py", "b.py"], findings=[self.finding()])
            raw = json.dumps(answer)
            self.assertIsNone(options["reply_feedback"](raw))
            saved = self.saved()
            self.assertFalse(saved["complete"])
            self.assertEqual(saved["round"], 1)
            self.assert_states(saved["finding_ledger"], confirmed=["f01"])
            # 测试显式模拟适配器的交付收据，不能只因两个字典相等就替生产代码假定同一消息。
            (options["stage_dir"] / "output.json").write_bytes(raw.encode())
            tasks.save(options["stage_dir"] / "reply-receipt.json", {"schema": 1, "raw_path": "output.json",
                "final_answer_index": 1, "feedback_index": 1, "feedback_accepted": True})
            return answer
        result = self.run_stage(self.client(duplicate))
        self.assertTrue(result["complete"])
        self.assertEqual(result["round"], 1)
        self.assertEqual(len(result["finding_ledger"]["messages"]), 1)
        self.assertEqual(result["stalled_rounds"], 0)

    def test_new_same_json_final_delivery_keeps_its_exact_original_text(self):
        """test_new_same_json_final_delivery_keeps_its_exact_original_text() 预算尾答虽同JSON仍是新交付，合法JSON的CRLF/空白逐字保留。"""
        current, _ = self.merge(self.new_ledger(), self.reply(findings=[self.finding("f01"), self.finding("f02")],
            decisions=[self.decision("f01", "confirmed"), self.decision("f02", "pending")], partial=True))
        self.write_checkpoint(current)
        calls, final_raw = [], []
        def duplicate(stage, packet, options):
            calls.append(packet)
            if len(calls) > 1:
                raise ModelFailure("Synthetic stop after the distinct final delivery.")
            answer = self.reply(findings=[self.finding("f01")], partial=True)
            raw_feedback = json.dumps(answer)
            self.assertIsInstance(options["reply_feedback"](raw_feedback), str)
            # 协议仍只接受JSON，不能用拒收的Markdown围栏来伪造有效终答；本例只改变合法JSON排版。
            raw = " \r\n" + json.dumps(answer, ensure_ascii=False, indent=2).replace("\n", "\r\n") + "\r\n "
            final_raw.append(raw)
            (options["stage_dir"] / "output.json").write_bytes(raw.encode("utf-8"))
            tasks.save(options["stage_dir"] / "reply-receipt.json", {"schema": 1, "raw_path": "output.json",
                "final_answer_index": 2, "feedback_index": None, "feedback_accepted": False})
            return answer
        with self.assertRaisesRegex(ModelFailure, "distinct final delivery"):
            self.run_stage(self.client(duplicate))
        saved = self.saved()["finding_ledger"]
        self.assertEqual(len(saved["messages"]), 3)
        messages = sorted(saved["messages"].values(), key=lambda item: item["sequence"])
        self.assertEqual(messages[-1]["raw_text"], final_raw[0])
        self.assertEqual(messages[-1]["source"]["raw_format"], "adapter-original")
        self.assert_states(saved, confirmed=["f01"], pending=["f02"])

    def test_rebinding_a_stable_id_cannot_move_a_blocking_finding_to_advisory(self):
        """test_rebinding_a_stable_id_cannot_move_a_blocking_finding_to_advisory() 合法范围外引文也不能替换已接受的范围内稳定身份。"""
        def review(stage, packet, options):
            if stage == "reviewer-1":
                self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(["a.py"],
                    findings=[self.finding("stable")], partial=True))))
                before = copy.deepcopy(self.saved(stage)["finding_ledger"])
                moved = self.reply(["a.py", "b.py"], findings=[self.finding("stable", "outside.py")], status="clear")
                feedback = options["reply_feedback"](json.dumps(moved))
                self.assertIn("Stable finding identity", feedback)
                self.assertIn("a.py", feedback)
                self.assertIn("outside.py", feedback)
                self.assertEqual(self.saved(stage)["finding_ledger"], before)
                return self.reply(["b.py"])
            if stage == "reviewer-2":
                return self.reply(packet["remaining_targets"])
            return self.reply(packet["remaining_targets"], findings=[self.finding("reviewer-1:stable")])
        result = tasks.execute(self.directory, lambda config: self.client(review))
        self.assertEqual(result["status"], "issues")
        self.assertEqual([(item["id"], item["path"]) for item in result["findings"]], [("reviewer-1:stable", "a.py")])
        self.assertEqual(result["advisories"], [])

    def test_frozen_finding_invalidates_earlier_target_clear_coverage(self):
        """test_frozen_finding_invalidates_earlier_target_clear_coverage() 冻结前已保存clear不能在最后假装该目标仍有有效全覆盖。"""
        def review(stage, packet, options):
            if stage != "summary":
                return self.reply(packet["remaining_targets"])
            self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(["a.py"], partial=True))))
            self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(findings=[self.finding()], partial=True))))
            self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(
                decisions=[self.decision("f01", "dismissed")], partial=True))))
            return self.reply(["b.py"])
        result = tasks.execute(self.directory, lambda config: self.client(review))
        self.assertEqual(result["status"], "needs_attention")
        self.assertEqual(result["coverage_gaps"], ["a.py"])
        self.assertEqual(self.saved("summary")["attention_targets"], ["a.py"])
        self.assertEqual([item["path"] for item in result["assessments"]], ["b.py"])
        self.assertEqual(result["progress"]["concluded"], 1)
        self.assertFalse(result["review_complete"])

    def test_new_finding_invalidates_old_clear_without_losing_another_target(self):
        """test_new_finding_invalidates_old_clear_without_losing_another_target() 新发现使旧clear过时，合法b进度先存再更新a结论。"""
        calls = []
        def review(stage, packet, options):
            calls.append(packet)
            if len(calls) == 1:
                self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(["a.py"], partial=True))))
                self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(findings=[self.finding()], partial=True))))
                return self.reply(["b.py"])
            self.assertEqual(packet["remaining_targets"], ["a.py"])
            self.assertEqual([item["path"] for item in self.saved()["assessments"]], ["b.py"])
            self.assertEqual([item["id"] for item in packet["saved_stage_progress"]["findings"]], ["f01"])
            return self.reply(["a.py"], status="issues", statuses={"a.py": "issues"})
        result = self.run_stage(self.client(review))
        self.assertTrue(result["complete"])
        self.assertEqual(len(calls), 2)
        self.assert_states(result["finding_ledger"], confirmed=["f01"])
        self.assertEqual({item["path"]: item["status"] for item in result["assessments"]}, {"a.py": "issues", "b.py": "clear"})

    def test_all_record_kinds_must_save_before_acknowledgment(self):
        """test_all_record_kinds_must_save_before_acknowledgment() 五种接受动作写入失败均传播存储故障，不返回成功或模型纠错。"""
        for kind in ("confirmed", "dismissed", "investigation", "duplicate", "conflict"):
            with self.subTest(kind=kind):
                stage = "write-failure-" + kind
                answer = self.prepared_change(kind, stage)
                path = self.directory / "stages" / (stage + ".json")
                before = path.read_bytes()
                original_save = tasks.save
                def failing_save(target, value):
                    if Path(target) == path:
                        raise OSError("Synthetic ledger checkpoint write failure.")
                    return original_save(target, value)
                def submit(stage_name, packet, options):
                    options["reply_feedback"](json.dumps(answer))
                    self.fail("A failed ledger write cannot acknowledge or return correction feedback.")
                with patch.object(tasks, "save", side_effect=failing_save):
                    with self.assertRaisesRegex(OSError, "ledger checkpoint write failure"):
                        self.run_stage(self.client(submit), stage=stage)
                self.assertEqual(path.read_bytes(), before)

    def test_all_accepted_record_kinds_survive_tail_failure_and_restore(self):
        """test_all_accepted_record_kinds_survive_tail_failure_and_restore() 接受后尾故障保留五类完整交付及未完成边界。"""
        for kind in ("confirmed", "dismissed", "investigation", "duplicate", "conflict"):
            with self.subTest(kind=kind):
                stage = "tail-failure-" + kind
                answer = self.prepared_change(kind, stage)
                answer["summary"] = "原始交付保留\n" + "x" * 2000 + "TAIL-END-" + kind
                raw = "\n" + json.dumps(answer, ensure_ascii=False, indent=2) + "\n"
                def submit(stage_name, packet, options):
                    options["reply_feedback"](raw)
                    saved = self.saved(stage)
                    self.assertFalse(saved["complete"])
                    self.assertIn(raw, [message["raw_text"] for message in saved["finding_ledger"]["messages"].values()])
                    raise ModelFailure("Synthetic tail failure after accepted " + kind)
                with self.assertRaisesRegex(ModelFailure, "tail failure after accepted"):
                    self.run_stage(self.client(submit), stage=stage)
                before = copy.deepcopy(self.saved(stage)["finding_ledger"])
                def probe(stage_name, packet, options):
                    self.assertEqual(packet["finding_progress"]["conflict_ids"], ["f01"] if kind == "conflict" else [])
                    self.assertEqual(packet["finding_progress"]["dismissed_ids"], ["f01"] if kind == "dismissed" else [])
                    if kind == "conflict":
                        self.assertEqual(packet["remaining_targets"], ["b.py"])
                        self.assertEqual(packet["saved_stage_progress"]["findings"], [])
                        self.assertEqual([item["id"] for item in packet["frozen_findings"]], ["f01"])
                    if kind == "investigation":
                        self.assertEqual(packet["saved_stage_progress"]["investigation"], self.investigation())
                    raise ModelFailure("Synthetic stop after restore probe.")
                with self.assertRaisesRegex(ModelFailure, "restore probe"):
                    self.run_stage(self.client(probe), stage=stage)
                self.assertEqual(self.saved(stage)["finding_ledger"], before)
                output = self.emitted_json()
                messages = output["finding_ledgers"][stage]["messages"].values()
                self.assertIn(raw, [message["raw_text"] for message in messages])

    def test_publication_failure_keeps_saved_record_kinds(self):
        """test_publication_failure_keeps_saved_record_kinds() 发布失败发生在完整台账保存之后，不能撤销接受前已落盘的数据。"""
        for kind in ("confirmed", "dismissed", "investigation", "duplicate", "conflict"):
            with self.subTest(kind=kind):
                stage = "publication-failure-" + kind
                answer = self.prepared_change(kind, stage)
                before = copy.deepcopy(self.saved(stage)["finding_ledger"])
                raw = json.dumps(answer, ensure_ascii=False)
                def submit(stage_name, packet, options):
                    options["reply_feedback"](raw)
                    self.fail("Publication failure must remain visible as an execution fault.")
                with patch.object(tasks, "publish_progress", side_effect=OSError("Synthetic publication failure after ledger save.")):
                    with self.assertRaisesRegex(OSError, "publication failure"):
                        self.run_stage(self.client(submit), stage=stage)
                saved = self.saved(stage)
                self.assertFalse(saved["complete"])
                self.assertNotEqual(saved["finding_ledger"], before)
                self.assertIn(raw, [message["raw_text"] for message in saved["finding_ledger"]["messages"].values()])

    def test_resume_reuses_complete_reviewer_and_continues_partial_reviewer(self):
        """test_resume_reuses_complete_reviewer_and_continues_partial_reviewer() 一路故障不重做另一路已完整首审。"""
        notes = self.investigation()
        def first(stage, packet, options):
            if stage == "reviewer-1":
                return self.reply(packet["remaining_targets"])
            self.assertEqual(stage, "reviewer-2")
            self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(["a.py"], partial=True, investigation=notes))))
            raise ModelFailure("Synthetic second-reviewer tail failure.")
        result = tasks.execute(self.directory, lambda config: self.client(first))
        self.assertEqual(result["status"], "interrupted")
        self.assertTrue(self.saved("reviewer-1")["complete"])
        self.assertFalse(self.saved("reviewer-2")["complete"])
        calls = []
        def resumed(stage, packet, options):
            self.assertNotEqual(stage, "reviewer-1", "The completed first reviewer must be reused.")
            calls.append(stage)
            if stage == "reviewer-2":
                self.assertEqual(packet["remaining_targets"], ["b.py"])
                self.assertEqual(packet["saved_stage_progress"]["investigation"], notes)
            return self.reply(packet["remaining_targets"])
        result = tasks.execute(self.directory, lambda config: self.client(resumed))
        self.assertEqual(result["status"], "clear")
        self.assertEqual(calls, ["reviewer-2", "cross", "summary"])

    def test_omitted_investigation_remains_in_saved_state_and_handoff(self):
        """test_omitted_investigation_remains_in_saved_state_and_handoff() 合法新包不重抄旧调查，恢复仍能取得原记录。"""
        notes = self.investigation("Earlier useful fact must survive an unrelated delta.")
        calls = []
        def batches(stage, packet, options):
            calls.append(packet)
            if len(calls) == 1:
                return self.reply(["a.py"], partial=True, investigation=notes)
            self.assertEqual(packet["saved_stage_progress"]["investigation"], notes)
            return self.reply(["b.py"])
        result = self.run_stage(self.client(batches))
        self.assertTrue(result["complete"])
        self.assertEqual(result["investigation"], notes)
        self.assertEqual(self.saved()["investigation"], notes)

    def test_disposed_findings_cannot_cover_a_missing_required_target(self):
        """test_disposed_findings_cannot_cover_a_missing_required_target() 全部发现已有处置仍不能把缺失的 b.py 审核当作完成。"""
        prior = [{"findings": [self.finding()]}]
        calls = []
        def incomplete(stage, packet, options):
            calls.append(packet)
            if len(calls) == 1:
                self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(
                    decisions=[self.decision("f01", "dismissed")], partial=True))))
            else:
                # 模型上一调用虽写final，合法a.py仍先保存；下一次明确只剩b.py，纯重交a不能假完成。
                self.assertEqual(packet["remaining_targets"], ["b.py"])
                self.assertEqual([item["path"] for item in self.saved()["assessments"]], ["a.py"])
            return self.reply(["a.py"])
        with self.assertRaises(Incomplete) as raised:
            self.run_stage(self.client(incomplete), prior=prior)
        self.assertIn("b.py", str(raised.exception))
        self.assertFalse(self.saved()["complete"])
        self.assert_states(self.saved()["finding_ledger"], dismissed=["f01"])

    def test_call_end_saves_a_valid_subset_then_continues_the_missing_target(self):
        """test_call_end_saves_a_valid_subset_then_continues_the_missing_target() 调用结束不等于阶段完成，合法子集先存后续作。"""
        calls = []
        def batches(stage, packet, options):
            calls.append(packet)
            if len(calls) == 1:
                # 故意不声明partial，验证接收方仍按真实台账保留a而不是因缺b丢进度或放行。
                return self.reply(["a.py"])
            self.assertEqual(packet["remaining_targets"], ["b.py"])
            self.assertFalse(self.saved()["complete"])
            self.assertEqual([item["path"] for item in self.saved()["assessments"]], ["a.py"])
            return self.reply(["b.py"])
        result = self.run_stage(self.client(batches))
        self.assertEqual(len(calls), 2)
        self.assertTrue(result["complete"])
        self.assertEqual({item["path"] for item in result["assessments"]}, {"a.py", "b.py"})

    def test_all_target_assessments_cannot_hide_pending_new_finding(self):
        """test_all_target_assessments_cannot_hide_pending_new_finding() 最终包省略第 40 项也不能越过累计待核缺口。"""
        calls = []
        def incomplete(stage, packet, options):
            calls.append(packet)
            self.assertLessEqual(len(calls), 4, "Unchanged pending work must reach the bounded stop.")
            if len(calls) == 1:
                answer = self.reply(findings=[self.finding("f40")], decisions=[self.decision("f40", "pending")], partial=True)
                self.assertIsNone(options["reply_feedback"](json.dumps(answer)))
            else:
                self.assertEqual(packet["remaining_targets"], [])
                self.assertEqual(packet["finding_progress"]["pending_ids"], ["f40"])
            # issues在这里是保留发现的目标结论，不把尚未处置的候选伪写为clear；待核阻断由累计台账单独验收。
            return self.reply(["a.py", "b.py"] if len(calls) == 1 else [], status="issues", statuses={"a.py": "issues"})
        with self.assertRaises(Incomplete):
            self.run_stage(self.client(incomplete))
        self.assertFalse(self.saved()["complete"])
        self.assert_states(self.saved()["finding_ledger"], pending=["f40"])
        self.assertEqual(self.emitted_json()["finding_progress"]["cross"]["pending_ids"], ["f40"])

    def test_independent_same_local_ids_allow_normal_cross_counterevidence(self):
        """test_independent_same_local_ids_allow_normal_cross_counterevidence() 双首审互不见意见，cross 首次反证正常完成完整链。"""
        seen = {}
        def review(stage, packet, options):
            seen[stage] = packet
            if stage.startswith("reviewer-"):
                self.assertEqual(packet["prior_stage_reviews"], [])
                if stage == "reviewer-2":
                    self.assertIsNone(options["reply_feedback"](json.dumps(self.reply(
                        findings=[self.finding("same-local-id")],
                        decisions=[self.decision("same-local-id", "pending")], partial=True))))
                    return self.reply(packet["remaining_targets"],
                        decisions=[self.decision("reviewer-2:same-local-id", "dismissed")])
                return self.reply(packet["remaining_targets"], findings=[self.finding("same-local-id")])
            self.assertEqual(set(packet["finding_progress"]["pending_ids"]),
                             {"reviewer-1:same-local-id", "reviewer-2:same-local-id"})
            return self.reply(packet["remaining_targets"], decisions=[self.decision(value, "dismissed")
                for value in ["reviewer-1:same-local-id", "reviewer-2:same-local-id"]])
        result = tasks.execute(self.directory, lambda config: self.client(review))
        self.assertEqual(result["status"], "clear")
        self.assertEqual(len(seen["cross"]["prior_stage_reviews"]), 2)
        self.assertEqual(len(seen["summary"]["prior_stage_reviews"]), 3)
        self.assert_states(self.saved("reviewer-1")["finding_ledger"], confirmed=["reviewer-1:same-local-id"])
        self.assert_states(self.saved("reviewer-2")["finding_ledger"], dismissed=["reviewer-2:same-local-id"])
        for stage in ("cross", "summary"):
            self.assert_states(self.saved(stage)["finding_ledger"], dismissed=["reviewer-1:same-local-id", "reviewer-2:same-local-id"])
        self.assertEqual(self.emitted_json()["status"], "clear")

    def test_complete_chain_reports_confirmed_findings_as_issues(self):
        """test_complete_chain_reports_confirmed_findings_as_issues() 全链有效保留问题时结果为 issues，旧待人解释语义仍可用。"""
        def review(stage, packet, options):
            if stage.startswith("reviewer-"):
                return self.reply(packet["remaining_targets"], findings=[self.finding("local")], unresolved=["local"])
            return self.reply(packet["remaining_targets"], status="issues", statuses={"a.py": "issues"},
                decisions=[self.decision(value, "confirmed") for value in ["reviewer-1:local", "reviewer-2:local"]])
        result = tasks.execute(self.directory, lambda config: self.client(review))
        self.assertEqual(result["status"], "issues")
        self.assertEqual({item["id"] for item in result["findings"]}, {"reviewer-1:local", "reviewer-2:local"})
        self.assertEqual(result["finding_progress"]["summary"]["pending"], 0)
        self.assertEqual(result["finding_progress"]["summary"]["conflict"], 0)

    def test_outside_pending_and_conflict_are_unverified_advisories_without_blocking(self):
        """test_outside_pending_and_conflict_are_unverified_advisories_without_blocking() 文件与行段外的未决或冲突均不扩大必审阻断范围。"""
        for boundary in ("file", "line"):
            for status in ("confirmed", "pending", "conflict"):
                with self.subTest(boundary=boundary, status=status):
                    self.directory = self.root / "state" / "tasks" / ("outside-" + boundary + "-" + status)
                    tasks.save(self.directory / "request.json", self.request)
                    tasks.result_record(self.directory, self.request, "paused", "Ready for outside-scope case.")
                    self.snapshot.line_ranges = {"a.py": [[2, 2]]} if boundary == "line" else {}
                    self.snapshot.save()
                    path = "a.py" if boundary == "line" else "outside.py"
                    def review(stage, packet, options):
                        if stage == "reviewer-1":
                            first = self.reply(packet["remaining_targets"], findings=[self.finding("outside", path)],
                                decisions=[self.decision("outside", "pending" if status == "pending" else "confirmed")], status="clear")
                            if status != "conflict":
                                return first
                            self.assertIsNone(options["reply_feedback"](json.dumps(first)))
                            return self.reply(decisions=[self.decision("outside", "dismissed")])
                        return self.reply(packet["remaining_targets"], decisions=[self.decision(value,
                            "confirmed" if status == "confirmed" else "pending")
                            for value in packet["finding_progress"]["pending_ids"]])
                    result = tasks.execute(self.directory, lambda config: self.client(review))
                    self.assertEqual(result["status"], "clear")
                    self.assertEqual(result["findings"], [])
                    self.assertEqual({item["id"] for item in result["advisories"]}, {"reviewer-1:outside"})
                    self.assertEqual(result["advisories"][0]["path"], path)
                    output = self.emitted_json()
                    counts = output["finding_progress"]["summary"]
                    self.assertEqual(counts[status + "_ids"], ["reviewer-1:outside"])
                    self.assertEqual(counts["blocking_pending_ids"], [])
                    self.assertEqual(counts["blocking_conflict_ids"], [])
                    self.assertEqual(output["finding_ledgers"]["summary"]["entries"]["reviewer-1:outside"]["status"], status)

    def test_conflict_third_delivery_and_stage_chain_emit_complete_ordered_messages(self):
        """test_conflict_third_delivery_and_stage_chain_emit_complete_ordered_messages() 冻结经第三份与后续阶段仍可从真实 JSON 取得双方完整原文。"""
        raw_answers = []
        def review(stage, packet, options):
            if stage == "reviewer-1":
                first = self.reply(["a.py"], findings=[self.finding("local")], partial=True)
                first["summary"] = "成立方原文\n" + "x" * 3600 + "FIRST-RAW-END"
                raw_first = "\n" + json.dumps(first, ensure_ascii=False, indent=2) + "\n"
                self.assertIsNone(options["reply_feedback"](raw_first))
                second = self.reply(decisions=[self.decision("local", "dismissed", "Opposite valid counterevidence.")], partial=True)
                second["summary"] = "误报方原文\n" + "y" * 3600 + "SECOND-RAW-END"
                raw_second = "  " + json.dumps(second, ensure_ascii=False) + "\n"
                options["reply_feedback"](raw_second)
                raw_answers.extend([raw_first, raw_second])
                return self.reply(["b.py"], decisions=[self.decision("local", "confirmed", "Third delivery cannot choose a winner.")])
            if stage in {"cross", "summary"}:
                self.assertEqual(packet["finding_progress"]["pending_ids"], [])
                self.assertEqual(packet["finding_progress"]["conflict_ids"], ["reviewer-1:local"])
                self.assertEqual(packet["saved_stage_progress"]["findings"], [])
                self.assertEqual([item["id"] for item in packet["frozen_findings"]], ["reviewer-1:local"])
            return self.reply(packet["remaining_targets"], decisions=[self.decision(value, "dismissed")
                for value in packet["finding_progress"]["conflict_ids"]])
        result = tasks.execute(self.directory, lambda config: self.client(review))
        self.assertEqual(result["status"], "needs_attention")
        self.assertTrue(result["incomplete_reason"])
        self.assertTrue(result["attention_gaps"])
        output = self.emitted_json()
        self.assertEqual(self.last_emit_exit, 1)
        self.assertEqual(output["status"], "needs_attention")
        for stage in ("reviewer-1", "cross", "summary"):
            self.assertFalse(self.saved(stage)["complete"])
            self.assert_states(self.saved(stage)["finding_ledger"], conflict=["reviewer-1:local"])
            messages = sorted(output["finding_ledgers"][stage]["messages"].values(), key=lambda value: value["sequence"])
            matching = [message for message in messages if message["raw_text"] in raw_answers]
            self.assertEqual([message["raw_text"] for message in matching], raw_answers)
            self.assertLess(matching[0]["sequence"], matching[1]["sequence"])
            self.assertTrue(all(message["source"] for message in matching))
            self.assertTrue(all(message["binding"]["stage"] == "reviewer-1" for message in matching))
            self.assertTrue(all(message["source"]["stage"] == "reviewer-1" for message in matching))
            self.assertTrue(matching[0]["reply"]["summary"].endswith("FIRST-RAW-END"))
            self.assertTrue(matching[1]["reply"]["summary"].endswith("SECOND-RAW-END"))
        original = copy.deepcopy(output["finding_ledgers"])
        def must_not_run(stage, packet, options):
            self.fail("A frozen needs_attention task must not restart automatically.")
        result = tasks.execute(self.directory, lambda config: self.client(must_not_run))
        self.assertEqual(result["status"], "needs_attention")
        self.assertEqual(self.emitted_json()["finding_ledgers"], original)
        with patch.object(tasks.subprocess, "Popen", side_effect=AssertionError("No new worker is allowed.")):
            tasks.launch(self.directory, 0)


if __name__ == "__main__":
    unittest.main()
