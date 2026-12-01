"""test_review_task_checkpoints.py 用真实冻结文件和确定性客户端核对阶段检查点的接收、保存与恢复。

场景包括字段与总量诊断、引用局部纠错、已接受进度的故障恢复、旧问题解除的保留、轮次与完成边界，以及写入和发布故障。
客户端替身确定性地构造、提交和修订回包，并控制故障时点；回包核验、阶段文件写入和恢复提示均经过生产代码。
调查引用有效、新发现被保全、整包台账被接受、当前阶段已完成，是这些测试分别观察的状态。
涉及旧 finding ID 的案例分别核对增量缺席沿用、合法反证及坏包拒收；完整发现状态矩阵见 test_review_finding_ledger.py。
目标结论、发现处置和阶段收口分别计量，合法检查点保存不能代替有效处置或完整完成。
测试中的规则、问题和反证文字均为协议样本，不证明真实代码存在问题或模型的语义判断正确。
本文件也不验证真实服务连接、工具读取游标、模型会话恢复或整轮后台调度。
"""

import ast
import copy
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from i18n import tr
from model_common import ModelFailure
from review import Incomplete
from review_snapshot import freeze_snapshot
import review_tasks as tasks


class CheckpointTests(unittest.TestCase):
    """CheckpointTests 为每项测试创建独立冻结源及任务目录，让故障前后的保存状态可直接比较。

    两个目标用于区分已形成结论与仍待审核的文件；没有目标结论时，调查记录也可独立构成进展。
    恢复场景再次进入 run_stage() 并检查实际提示，避免只检查内存变量就声称进度能够恢复。
    所有样本和任务文件仅存在于本测试的临时目录，不使用宿主任务或真实模型。
    """

    # 只交本批发现更新的三轮矩阵由 test_review_finding_ledger.py 验证，两目标 assessment 合并不代替发现处置累计。
    # 39 项待核中，首批 1–5 成立、6–8 误报后应保存 8 项结论，9–39 共 31 项保持待办，不要求重抄旧项。
    # 次批 9、11–15 成立、16 误报、10 仍调查后，应累计 15 项结论，待办准确为 10、17–39 共 24 项。
    # 第三轮交接完整待办集合并允许自主调查顺序；有界展示须另示真实总数及省略量，后来新增发现也要入账。
    # 身份须同时隔离固定版本、阶段、审核员和稳定 finding ID；两个独立首审或首审与反证的意见差异不算同单元冲突。
    def setUp(self):
        """setUp() 冻结两个可读目标并建立未开始的任务，供各场景使用生产保存与恢复路径。

        冻结源提供独立于错误反馈的行数依据，任务目录承载阶段文件与对外进度摘要。
        每个测试重新创建这些资料，不能依赖前一个场景留下的已完成目标或问题处置。
        """
        self.temporary = tempfile.TemporaryDirectory(prefix="clarity-stage-checkpoint-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        # 343 行使后面的 315–354 引用确实越界；合法邻项仍有真实正文，不能靠预制反馈假装核验成功。
        (self.repo / "a.py").write_text(
            "".join(f"value = {number}\n" for number in range(1, 344)), encoding="utf-8")
        (self.repo / "b.py").write_text("other = 1\nother = 2\nother = 3\n", encoding="utf-8")
        self.state = self.root / "state"
        self.snapshot = freeze_snapshot(self.repo, self.state, includes=["a.py", "b.py"])
        # draft 只是本临时任务的标识；恢复继续使用同一份冻结源，不向工作区重新收集另一版正文。
        self.directory = self.state / "tasks" / "draft"
        self.request = {
            "snapshot_id": "draft", "tree": self.snapshot.tree, "baseline_tree": self.snapshot.baseline_tree,
            "snapshot_root": str(self.snapshot.root), "repository": {"worktree_root": str(self.repo)},
            # 这是请求内的测试规则文本，供引文一致性核验使用，不是项目 current/rules.md 的语义审核。
            "rules": {"rules.md": {"text": "Avoid invalid values."}}, "responses": [], "config": {"reviewers": 2},
        }
        tasks.save(self.directory / "request.json", self.request)
        tasks.result_record(self.directory, self.request, "paused", "Ready for isolated regression.")

    def investigation(self, fact="Verified the current selected value."):
        """investigation() 构造带冻结源码坐标的调查摘要，使恢复提示中的调查内容可以逐项比较。

        默认引用落在真实行段内，专门的错误场景再替换它；文字事实是否成立不由这个构造函数证明。
        调查与目标结论分开，提供该对象不意味着 a.py 已审完或整个阶段已完成。
        """
        return {
            "focus": "Inspect the selected value.", "established_facts": [fact],
            "open_questions": ["Finish the second selected target."], "next_steps": ["Inspect b.py."],
            "evidence": [{"path": "a.py", "version": "current", "start_line": 315, "end_line": 343}],
        }

    def reply(self, paths, *, incomplete_reason="", findings=None, resolved=None, investigation=None):
        """reply() 按本包声明的 paths 和问题处置构造候选回包，不在此合并历史进度或保存文件。

        paths 只决定本包提交哪些目标结论；旧结论能否沿用、旧问题是否交代齐，由生产核验与聚合判断。
        非空 incomplete_reason 同时声明 partial 状态与本场景的未完成原因，避免单独的布尔标记和固定原因互相脱节。
        非 partial 且 paths 为空的回包可用于已有全目标结论后的收口，不能单凭本包状态声称覆盖了全部目标。
        可变输入复制到回包中，使后续故意破坏候选内容时不连带改坏测试用来比较的原样本。
        """
        findings = copy.deepcopy(findings or [])
        output = {
            "snapshot_id": self.request["snapshot_id"],
            "status": "partial" if incomplete_reason else "issues" if findings else "clear",
            "covered_paths": list(paths), "findings": findings, "resolved": copy.deepcopy(resolved or []),
            "unresolved_ids": [], "current_category": "logic" if findings else "",
            "summary": "Checked the selected source under the supplied formal rule.",
            # 原因取自当前交付场景；真实剩余目标仍由下面各测试检查保存文件及恢复提示，不能靠这句话认定覆盖。
            "incomplete_reason": incomplete_reason,
            "assessments": [{
                "path": path, "status": "issues" if any(item["path"] == path for item in findings) else "clear",
                "reason": "Checked the selected implementation and its available counterevidence.",
            } for path in paths],
        }
        if investigation is not None:
            output["investigation"] = copy.deepcopy(investigation)
        return output

    def finding(self):
        """finding() 构造带稳定 ID、真实源码引文和测试规则引文的问题记录，供保全及解除场景使用。

        相同 ID 让测试能够判断旧问题是否复活或处置是否丢失；文本匹配只证明引用来源，不证明 value=1 有业务错误。
        这里的问题与反证说明是客户端样本，不能把它们当作真实模型已经完成的判断。
        """
        return {
            "id": "reviewer-1:invalid-value", "category": "logic", "title": "Invalid selected value",
            "path": "a.py", "line": 1, "question": "Is this value valid under the supplied rule?",
            "reason": "The selected value conflicts with the supplied rule.", "code_quote": "value = 1",
            "rule_path": "rules.md", "rule_line": 1, "rule_quote": "Avoid invalid values.",
            "origin": "uncertain", "baseline_line": 0, "origin_reason": "No reliable old evidence is supplied.",
            "counterevidence": "The alternative interpretation was checked against the selected source.",
        }

    def investigation_with_serialized_length(self, characters):
        """investigation_with_serialized_length() 构造字段预算内、JSON 序列化总量恰好为给定字符数的调查。

        六条各1900字符的事实把总量推到12000附近，再用焦点填补差额，避免总量用例先被单字段2000上限挡住。
        原文含中文与需要转义的文字，调用方可分别核对 Unicode 字符、UTF-8 字节和 JSON 包装的差别。
        本构造器只支持当前边界用例的填充范围，调用方仍直接断言实际序列化长度并核对生产校验结果。
        """
        record = self.investigation()
        record["focus"] = ""
        record["established_facts"] = ["界" * 1900] * 6
        record["open_questions"] = ['Check "quotes", \\backslashes and\nnewlines.']
        padding = characters - len(json.dumps(record, ensure_ascii=False))
        if not 0 <= padding <= 2000:
            raise ValueError("Requested test size cannot fit within the focus field budget.")
        record["focus"] = "界" * padding
        return record

    def test_investigation_schema_diagnostics_identify_fields_constraints_and_lengths(self):
        """test_investigation_schema_diagnostics_identify_fields_constraints_and_lengths() 核对结构拒收的具体位置、约束和必要计量值。

        每个具名场景只破坏一个字段或根对象，经生产 validate_reply() 拒收后解码诊断，核对实际失败位置。
        还比较拒收前后的候选，避免完善诊断时裁剪原文；敏感样本文字只用于验证值没有被错误正文回显。
        """
        marker = "SYNTHETIC_SECRET_VALUE_"
        long_text = marker + "x" * (2001 - len(marker))
        valid = self.investigation()
        # 合法对照同时达到焦点2000字符、事实20条及证据40条三项上限；不据此声称覆盖其它字段的许可边界。
        at_field_limits = {**valid, "focus": "x" * 2000, "established_facts": ["fact"] * 20,
                           "evidence": [valid["evidence"][0]] * 40}
        validated = tasks.validate_reply(self.reply([], incomplete_reason="Targets remain unassessed.",
                                                    investigation=at_field_limits),
                                         self.request, self.snapshot, tasks.LazySources(self.snapshot))
        self.assertEqual(validated["investigation"], at_field_limits)
        missing_focus = {key: value for key, value in valid.items() if key != "focus"}
        missing_end = {key: value for key, value in valid["evidence"][0].items() if key != "end_line"}
        invalid = [
            ("long_focus", {**valid, "focus": long_text},
             {"path": ["investigation", "focus"], "constraint": "maxLength", "expected": 2000, "actual_length": 2001}),
            ("too_many_facts", {**valid, "established_facts": ["fact"] * 21},
             {"path": ["investigation", "established_facts"], "constraint": "maxItems", "expected": 20, "actual_length": 21}),
            ("too_many_evidence_entries", {**valid, "evidence": [valid["evidence"][0]] * 41},
             {"path": ["investigation", "evidence"], "constraint": "maxItems", "expected": 40, "actual_length": 41}),
            ("wrong_focus_type", {**valid, "focus": 23},
             {"path": ["investigation", "focus"], "constraint": "type", "expected": "string", "actual_type": "int"}),
            ("missing_focus", missing_focus,
             {"path": ["investigation"], "constraint": "required", "missing_fields": ["focus"]}),
            ("all_fields_missing", {},
             {"path": ["investigation"], "constraint": "required",
              "missing_fields": ["focus", "established_facts", "open_questions", "next_steps", "evidence"]}),
            ("missing_nested_end", {**valid, "evidence": [missing_end]},
             {"path": ["investigation", "evidence", 0], "constraint": "required", "missing_fields": ["end_line"]}),
            ("invalid_version", {**valid, "evidence": [{**valid["evidence"][0], "version": marker}]},
             {"path": ["investigation", "evidence", 0, "version"], "constraint": "enum", "expected": ["current", "baseline"]}),
            ("nonpositive_end", {**valid, "evidence": [{**valid["evidence"][0], "end_line": 0}]},
             {"path": ["investigation", "evidence", 0, "end_line"], "constraint": "minimum", "expected": 1, "actual_value": 0}),
            ("wrong_root_type", [marker],
             {"path": ["investigation"], "constraint": "type", "expected": "object", "actual_type": "list"}),
        ]
        for case, investigation, expected in invalid:
            with self.subTest(case=case):
                candidate = self.reply([], incomplete_reason="Investigation needs correction before any target conclusion.",
                                       investigation=investigation)
                original = copy.deepcopy(candidate)
                with self.assertRaises(Incomplete) as raised:
                    tasks.validate_reply(candidate, self.request, self.snapshot, tasks.LazySources(self.snapshot))
                message = str(raised.exception)
                self.assertIn("investigation checkpoint: schema validation failed", message)
                self.assertIn("actual_serialized_characters=not_evaluated", message)
                diagnostics = [json.loads(line) for line in message.splitlines()[1:]]
                self.assertEqual(len(diagnostics), 1)
                for key, value in expected.items():
                    self.assertEqual(diagnostics[0][key], value)
                self.assertNotIn(marker, message)
                self.assertEqual(candidate, original)

    def test_coordinate_diagnostics_bound_values_without_changing_rejection(self):
        """test_coordinate_diagnostics_bound_values_without_changing_rejection() 核对下限诊断的展示边界及仅类型失败的区别。

        下限失败的案例中，零及64位边界Python整数报告实际值，异常长整数和浮点数只报告省略原因，均按既有schema拒收。
        0.0 在JSON Schema中可满足integer类型，却不满足坐标下限；省略说明只解释展示类型，不能声称它数学上非整数。
        诊断中的实际下限仍是1，且不能因回显非有限数值而出现Infinity，或因原值过长挤大反馈。
        上述案例都触发minimum；另用满足下限的1.5验证仅类型失败时只交付类型诊断，不附数值或省略原因。
        """
        cases = [
            ("zero", 0, None),
            ("largest_displayed_magnitude", -((1 << 64) - 1), None),
            ("beyond_display_magnitude", -(1 << 64), "integer magnitude exceeds 64-bit diagnostic display"),
            ("very_large_integer", -(1 << 200), "integer magnitude exceeds 64-bit diagnostic display"),
            ("integer_valued_float", 0.0, "numeric display requires a Python int"),
            ("fractional_coordinate", -0.5, "numeric display requires a Python int"),
            ("nonfinite_coordinate", float("-inf"), "numeric display requires a Python int"),
        ]
        for name, value, omitted in cases:
            with self.subTest(case=name):
                record = self.investigation()
                record["evidence"][0]["end_line"] = value
                candidate = self.reply([], incomplete_reason="The coordinate needs correction.", investigation=record)
                with self.assertRaises(Incomplete) as raised:
                    tasks.validate_reply(candidate, self.request, self.snapshot, tasks.LazySources(self.snapshot))
                message = str(raised.exception)
                rows = [json.loads(line) for line in message.splitlines()[1:]]
                diagnostic = next(row for row in rows if row["constraint"] == "minimum")
                self.assertEqual(diagnostic["path"], ["investigation", "evidence", 0, "end_line"])
                self.assertEqual(diagnostic["expected"], 1)
                if omitted is None:
                    self.assertEqual(diagnostic["actual_value"], value)
                    self.assertNotIn("actual_value_omitted", diagnostic)
                else:
                    self.assertEqual(diagnostic["actual_value_omitted"], omitted)
                    self.assertNotIn("actual_value", diagnostic)
                    self.assertNotIn(str(value), message)
                self.assertNotIn("Infinity", message)

        # 1.5 满足下限却不满足 integer；单独核对类型分支，避免把下限分支的原值展示策略误当成所有数值错误的保证。
        with self.subTest(case="positive_fraction_fails_type_only"):
            record = self.investigation()
            record["evidence"][0]["end_line"] = 1.5
            candidate = self.reply([], incomplete_reason="The coordinate type needs correction.", investigation=record)
            with self.assertRaises(Incomplete) as raised:
                tasks.validate_reply(candidate, self.request, self.snapshot, tasks.LazySources(self.snapshot))
            diagnostics = [json.loads(line) for line in str(raised.exception).splitlines()[1:]]
            self.assertEqual(diagnostics, [{
                "path": ["investigation", "evidence", 0, "end_line"], "constraint": "type",
                "expected": "integer", "actual_type": "float",
            }])

    def test_investigation_total_budget_counts_unicode_and_json_syntax(self):
        """test_investigation_total_budget_counts_unicode_and_json_syntax() 核对12000总量边界按既有JSON字符口径执行。

        三份资料分别为11999、12000、12001字符，每个字段仍在schema预算内，避免把字段超限误当成总量判断。
        合法两份必须原样接受，超限一份必须报告准确实际总量；中文和转义使字节数、裸正文长度都不能替代这个值。
        """
        for characters in (11999, 12000, 12001):
            with self.subTest(characters=characters):
                record = self.investigation_with_serialized_length(characters)
                serialized = json.dumps(record, ensure_ascii=False)
                self.assertEqual(len(serialized), characters)
                self.assertGreater(len(serialized.encode("utf-8")), characters)
                candidate = self.reply([], incomplete_reason="Neither target has a conclusion yet.", investigation=record)
                original = copy.deepcopy(candidate)
                if characters <= 12000:
                    validated = tasks.validate_reply(candidate, self.request, self.snapshot, tasks.LazySources(self.snapshot))
                    self.assertEqual(validated["investigation"], record)
                else:
                    with self.assertRaises(Incomplete) as raised:
                        tasks.validate_reply(candidate, self.request, self.snapshot, tasks.LazySources(self.snapshot))
                    self.assertIn("serialized character limit exceeded", str(raised.exception))
                    self.assertIn("actual_serialized_characters=12001", str(raised.exception))
                    self.assertIn("max_serialized_characters=12000", str(raised.exception))
                self.assertEqual(candidate, original)

    def test_schema_diagnostic_preview_preserves_short_circuit_and_omission_counts(self):
        """test_schema_diagnostic_preview_preserves_short_circuit_and_omission_counts() 验证多字段结构失败的预览和未计量状态。

        十二条事实各超单项上限，原文累计也大于12000；结构已失败时禁止序列化整份调查，不能捏造总量结果。
        只交付前八组且准确说明其余四组未展示；每组仍须有正确索引、实际长度及上限，原始文字不进入诊断。
        """
        outer = self
        marker = "SYNTHETIC_SECRET_VALUE_"
        record = self.investigation()
        record["established_facts"] = [marker + "x" * (2001 - len(marker))] * 12
        original_dumps = json.dumps

        def forbid_total_serialization(value, *args, **kwargs):
            """forbid_total_serialization() 只禁止重序列化完整调查，诊断元数据仍允许正常编码。"""
            if isinstance(value, dict) and "established_facts" in value and "evidence" in value:
                outer.fail("Schema failure must preserve the unevaluated total-size branch.")
            return original_dumps(value, *args, **kwargs)

        candidate = self.reply([], incomplete_reason="Field budgets need correction.", investigation=record)
        with patch.object(tasks.json, "dumps", side_effect=forbid_total_serialization):
            with self.assertRaises(Incomplete) as raised:
                tasks.validate_reply(candidate, self.request, self.snapshot, tasks.LazySources(self.snapshot))
        message = str(raised.exception)
        self.assertIn("schema_errors=12", message)
        self.assertIn("diagnostic_groups=12", message)
        self.assertIn("shown_diagnostics=8", message)
        self.assertIn("omitted_diagnostics=4", message)
        self.assertIn("actual_serialized_characters=not_evaluated", message)
        diagnostics = [json.loads(line) for line in message.splitlines()[1:]]
        self.assertEqual([item["path"] for item in diagnostics],
                         [["investigation", "established_facts", index] for index in range(8)])
        self.assertTrue(all(item["actual_length"] == 2001 and item["expected"] == 2000 for item in diagnostics))
        self.assertNotIn(marker, message)

    def test_unexpected_field_diagnostics_locate_without_echoing_names_or_values(self):
        """test_unexpected_field_diagnostics_locate_without_echoing_names_or_values() 核对未知字段的安全位置和条目预览。

        十一个未知键包含敏感名字、超长名字和两种换行，值也带敏感标记；诊断按原对象键顺序定位，不回显名字或值。
        只交付前八项的位置与名字长度，明示其余三项未展示，并给出固定schema允许的字段供接收方对照原回包。
        """
        record = self.investigation()
        marker = "SYNTHETIC_SECRET_VALUE_"
        record[marker + "k" * (400 - len(marker))] = marker
        record["line\nseparator\u2028name"] = marker
        record.update({f"extra-{index}": marker for index in range(9)})
        candidate = self.reply([], incomplete_reason="Unexpected investigation fields need removal.", investigation=record)
        with self.assertRaises(Incomplete) as raised:
            tasks.validate_reply(candidate, self.request, self.snapshot, tasks.LazySources(self.snapshot))
        message = str(raised.exception)
        self.assertNotIn(marker, message)
        self.assertEqual(len(message.splitlines()), 2)
        detail = json.loads(message.splitlines()[1])
        self.assertEqual(detail["path"], ["investigation"])
        self.assertEqual(detail["constraint"], "additionalProperties")
        self.assertEqual(detail["unexpected_field_count"], 11)
        self.assertEqual(detail["allowed_fields"], list(self.investigation()))
        self.assertEqual(len(detail["unexpected_fields"]), 8)
        self.assertEqual(detail["omitted_unexpected_fields"], 3)
        self.assertEqual(detail["unexpected_fields"][0], {"property_index": 5, "name_length": 400})
        self.assertEqual(detail["unexpected_fields"][1],
                         {"property_index": 6, "name_length": len("line\nseparator\u2028name")})

    def test_feedback_delivers_schema_and_total_diagnostics_before_accepting_repairs(self):
        """test_feedback_delivers_schema_and_total_diagnostics_before_accepting_repairs() 验证诊断真正经过同会话反馈交给客户端。

        分别提交字段超限、整份总量超限、字段与外层错误并存及多字段错误，检查预检和最终核验使用相同诊断。
        拒收后不得保存坏调查；替身在同一调用中交回合法修订，接受后先读盘确认未完成，正常返回后才收口。
        """
        outer = self
        marker = "SYNTHETIC_SECRET_VALUE_"
        long_text = marker + "x" * (2001 - len(marker))
        valid = self.investigation()
        cases = [
            ("field", {**valid, "focus": long_text}, False, "actual_length"),
            ("total", self.investigation_with_serialized_length(12001), False, "actual_serialized_characters=12001"),
            ("field-and-outer", {**valid, "focus": long_text}, True, '"actual_length": 2001'),
            ("total-and-outer", self.investigation_with_serialized_length(12001), True, "actual_serialized_characters=12001"),
            ("many-fields", {**valid, "established_facts": [long_text] * 12}, False,
             '"path": ["investigation", "established_facts", 7]'),
        ]
        for name, record, invalid_outer, required_detail in cases:
            with self.subTest(case=name):
                stage_name = "diagnostic-" + name
                stage_path = self.directory / "stages" / (stage_name + ".json")

                class RepairingClient:
                    def run(self, prompt, schema, stage_dir, **options):
                        """run() 先核对真实拒收反馈，再在同一调用提交合法修订并检查已保存状态。"""
                        packet = json.loads(prompt.rsplit("\n", 1)[1])
                        candidate = outer.reply(packet["remaining_targets"], investigation=record)
                        if invalid_outer:
                            candidate["snapshot_id"] = [marker]
                        # 对同一坏包直接走最终核验，再与交给客户端的反馈逐字比较，不能仅凭“有诊断”声称两入口一致。
                        with outer.assertRaises(Incomplete) as direct:
                            tasks.validate_reply(candidate, outer.request, outer.snapshot, tasks.LazySources(outer.snapshot))
                        feedback = options["reply_feedback"](json.dumps(candidate))
                        outer.assertIsInstance(feedback, str)
                        outer.assertIn("investigation checkpoint:", feedback)
                        outer.assertIn(required_detail, feedback)
                        outer.assertIn(str(direct.exception), feedback)
                        if invalid_outer:
                            outer.assertIn("snapshot_id", feedback)
                        outer.assertNotIn(marker, feedback)
                        outer.assertFalse(stage_path.exists())
                        # 多字段诊断超过通用800字符摘要，最后一条仍须交付；仅断言存在任意错误文字无法保护这条链路。
                        if name == "many-fields":
                            outer.assertGreater(len(feedback), 800)
                            outer.assertIn("omitted_diagnostics=4", feedback)
                        corrected = outer.reply(packet["remaining_targets"], investigation=valid)
                        outer.assertIsNone(options["reply_feedback"](json.dumps(corrected)))
                        saved = tasks.load(stage_path)
                        outer.assertEqual(saved["investigation"], valid)
                        outer.assertFalse(saved["complete"])
                        return corrected

                result = tasks.run_stage(self.directory, self.request, self.snapshot, stage_name, "reviewer", [], RepairingClient())
                self.assertTrue(result["complete"])
                self.assertEqual({item["path"] for item in result["assessments"]}, set(self.snapshot.target_paths))

    def test_outer_schema_feedback_omits_untrusted_names_and_values(self):
        """test_outer_schema_feedback_omits_untrusted_names_and_values() 验证没有调查诊断时外层错误也不回显候选原文。

        分别把敏感样本放入错误类型、无效枚举和未知键名，真实反馈须给结构化约束位置而不包含这些文字。
        坏包不得写入阶段文件，合法修订接受后仍须保存未完成检查点，最后正常返回才能完成。
        """
        outer = self
        marker = "SYNTHETIC_SECRET_VALUE_"
        cases = [
            ("type", {"snapshot_id": [marker]}, "type"),
            ("enum", {"status": marker}, "enum"),
            ("unknown-name", {marker: "value"}, "additionalProperties"),
        ]
        for name, changes, constraint in cases:
            with self.subTest(case=name):
                stage_name = "outer-diagnostic-" + name
                stage_path = self.directory / "stages" / (stage_name + ".json")

                class OuterOnlyClient:
                    def run(self, prompt, schema, stage_dir, **options):
                        """run() 先提交只有外层结构错误的回包，再修订并核对检查点未提前完成。"""
                        packet = json.loads(prompt.rsplit("\n", 1)[1])
                        candidate = outer.reply(packet["remaining_targets"])
                        candidate.update(changes)
                        feedback = options["reply_feedback"](json.dumps(candidate))
                        outer.assertIsInstance(feedback, str)
                        outer.assertNotIn(marker, feedback)
                        outer.assertIn("review reply schema:", feedback)
                        outer.assertIn(f'"constraint": "{constraint}"', feedback)
                        outer.assertFalse(stage_path.exists())
                        corrected = outer.reply(packet["remaining_targets"])
                        outer.assertIsNone(options["reply_feedback"](json.dumps(corrected)))
                        outer.assertFalse(tasks.load(stage_path)["complete"])
                        return corrected

                result = tasks.run_stage(self.directory, self.request, self.snapshot, stage_name, "reviewer", [], OuterOnlyClient())
                self.assertTrue(result["complete"])
                self.assertEqual({item["path"] for item in result["assessments"]}, set(self.snapshot.target_paths))

    def test_feedback_repairs_the_located_evidence_without_changing_valid_entries(self):
        """test_feedback_repairs_the_located_evidence_without_changing_valid_entries() 验证反馈能定位多条引用中的错项并支持局部修订。

        三条引用中只有第二条越过文件末尾，客户端须从实际反馈取出索引及坐标，再从冻结正文取得真实上限。
        纠正后同时比较合法邻项与整份调查，在客户端返回前读盘确认已保存且未完成，再检查下一轮带回同一调查。
        客户端修订是确定性测试行为，仅证明信息足以执行这次修订，不证明真实模型会选出语义正确的引文。
        """
        outer = self
        original = self.investigation()
        # 第二、三条都指向 a.py；只给文件名不能区分坏项，反馈还必须指出数组索引和申报行段。
        original["evidence"] = [
            {"path": "b.py", "version": "current", "start_line": 1, "end_line": 2},
            {"path": "a.py", "version": "current", "start_line": 315, "end_line": 354},
            {"path": "a.py", "version": "current", "start_line": 10, "end_line": 12},
        ]

        class Reader:
            """Reader 按错误定位读取实际冻结源；没有可解析的定位或真实上限就无法生成修正答复。"""

            def __init__(self):
                """__init__() 只跟踪本测试的回合及反馈，避免把有任意反馈当作已经修正。"""
                self.calls = 0
                self.feedback = None
                self.corrected = None

            def run(self, prompt, schema, stage_dir, **options):
                """run() 首轮在同一调用内经历拒收与纠正，下一轮核对真实交接后补齐目标结论。

                首轮只提交调查，没有把读过的文件冒充已形成结论的目标，因此正常返回 partial 后仍需下一轮。
                """
                self.calls += 1
                packet = json.loads(prompt.rsplit("\n", 1)[1])
                if self.calls == 1:
                    candidate = outer.reply(
                        [], incomplete_reason="Neither target has a conclusion; this reply only checkpoints investigation.",
                        investigation=original)
                    # 接收方必须使用生产 feedback 的真实返回值；任意非空错误文字不足以指导它定位并修订。
                    self.feedback = options["reply_feedback"](json.dumps(candidate))
                    outer.assertIsInstance(self.feedback, str)
                    location = re.search(
                        r"investigation\.evidence\[(\d+)\]:\s*path=('[^']*'|\"[^\"]*\"),\s*"
                        r"version=('[^']*'|\"[^\"]*\"),\s*reported_range=(\d+)-(\d+)",
                        self.feedback)
                    outer.assertIsNotNone(location, self.feedback)
                    index = int(location.group(1))
                    path, version = ast.literal_eval(location.group(2)), ast.literal_eval(location.group(3))
                    reported_start, reported_end = int(location.group(4)), int(location.group(5))
                    outer.assertEqual((index, path, version, reported_start, reported_end),
                                      (1, "a.py", "current", 315, 354))
                    evidence = candidate["investigation"]["evidence"][index]
                    outer.assertEqual((evidence["path"], evidence["version"], evidence["start_line"], evidence["end_line"]),
                                      (path, version, reported_start, reported_end))
                    # 按反馈指向的版本重新取正文，而不是把预先知道的 343 填回去；随后独立核对反馈也给出了这个上限。
                    record = outer.snapshot.read(path, version)
                    outer.assertTrue(record["readable"])
                    actual_limit = len(record["text"].splitlines())
                    outer.assertEqual(actual_limit, 343)
                    outer.assertIn(f"actual_line_count={actual_limit}", self.feedback)
                    # 这个样本故意只错在末尾坐标；在此将其改成真实末尾，不是产品自动截短任意错误引用的策略。
                    evidence["end_line"] = actual_limit
                    self.corrected = copy.deepcopy(candidate["investigation"])
                    outer.assertEqual(self.corrected["evidence"][0], original["evidence"][0])
                    outer.assertEqual(self.corrected["evidence"][2], original["evidence"][2])
                    expected = copy.deepcopy(original)
                    expected["evidence"][index]["end_line"] = actual_limit
                    outer.assertEqual(self.corrected, expected)
                    # 接受信号之后、客户端返回之前直接读盘，防止正常返回的保存路径掩盖反馈确认过早或误标完成的回归。
                    outer.assertIsNone(options["reply_feedback"](json.dumps(candidate)))
                    saved = tasks.load(outer.directory / "stages/reviewer-1.json")
                    outer.assertEqual(saved["investigation"], self.corrected)
                    outer.assertEqual(saved["assessments"], [])
                    outer.assertFalse(saved["complete"])
                    return candidate
                outer.assertEqual(self.calls, 2)
                # 原调用返回后再由生产代码构造下一轮提示；这里核对的是实际保存并交回的调查。
                outer.assertEqual(packet["saved_stage_progress"]["investigation"], self.corrected)
                return outer.reply(packet["remaining_targets"])

        reader = Reader()
        result = tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], reader)
        # 第二轮补齐两目标后才收口；第一次接受调查不能提前把阶段标为 complete。
        self.assertTrue(result["complete"])
        self.assertEqual(reader.calls, 2)

    def test_evidence_and_finding_validation_still_rejects_forbidden_or_false_references(self):
        """test_evidence_and_finding_validation_still_rejects_forbidden_or_false_references() 检查纠错说明改动未放松引用拒收边界。

        关闭关联追踪并只授权 a.py 的 315–343 行，逐项构造末尾、选区、路径、版本和顺序错误，再检查伪造引文。
        本例直接进入 validate_reply()，先核对合法对照，再核对每个负例的实际错误位置与具体拒绝原因。
        每例只改变与预期错误有关的数据，避免被其它检查提前挡住时仍把它当成诊断正确。
        """
        # 已有有效处置后再收坏结构／坏引用，由下方 bad_followup 成对场景核对定位拒收和旧结论不变。
        # 当前只验证单包拒收；错误包不能记为新的有效结论或语义冲突，沿用旧证据也不能放过凭空 ID。
        snapshot = copy.copy(self.snapshot)
        snapshot.target_paths = ["a.py"]
        snapshot.follow_context = False
        snapshot.line_ranges = {"a.py": [[315, 343]]}
        # 合法对照仍没有目标结论，只交调查；它应通过单包核验，否则后面的拒收可能只是公共样本本来就坏了。
        checkpoint_reason = "a.py has no concluded assessment; this reply only checkpoints investigation."
        tasks.validate_reply(self.reply([], incomplete_reason=checkpoint_reason, investigation=self.investigation()),
                             self.request, snapshot, tasks.LazySources(snapshot))
        invalid = [
            # 实际只有 343 行，申报末尾 354 不存在。
            ("beyond_frozen_end", {"path": "a.py", "version": "current", "start_line": 315, "end_line": 354},
             "end_line=354 exceeds actual_line_count=343"),
            # 第 314 行确实存在，但不在调用方授权的当前版本行段内。
            ("outside_selected_lines", {"path": "a.py", "version": "current", "start_line": 314, "end_line": 315},
             "citation exceeds the selected current line range; selected_line_ranges=[[315, 343]]"),
            # b.py 存在且行段合法；关闭追踪后，它仍不属于本次允许引用的目标。
            ("outside_selected_targets", {"path": "b.py", "version": "current", "start_line": 1, "end_line": 2},
             "path is outside selected target_paths while follow_context=false"),
            # 清单中没有该路径，不能为它提供源码坐标。
            ("missing_current_path", {"path": "missing.py", "version": "current", "start_line": 1, "end_line": 2},
             "path is not present in the frozen current source manifest"),
            # 冻结源没有提供该基线文件；同名 current 存在也不能代替 baseline。
            ("missing_baseline_version", {"path": "a.py", "version": "baseline", "start_line": 315, "end_line": 343},
             "path is not present in the frozen baseline source manifest"),
            # 两个端点都在文件内，颠倒的闭区间仍然无效。
            ("reversed_interval", {"path": "a.py", "version": "current", "start_line": 320, "end_line": 315},
             "end_line=315 is less than start_line=320"),
        ]
        for case, evidence, expected_reason in invalid:
            with self.subTest(case=case):
                investigation = self.investigation()
                investigation["evidence"] = [evidence]
                with self.assertRaises(Incomplete) as raised:
                    tasks.validate_reply(self.reply([], incomplete_reason=checkpoint_reason, investigation=investigation), self.request,
                                         snapshot, tasks.LazySources(snapshot))
                # 异常类型只能证明拒收；同时锁住本条索引、版本、坐标及实际原因，才能排除在无关分支拒收的假通过。
                location = (f"investigation.evidence[0]: path={evidence['path']!r}, version={evidence['version']!r}, "
                            f"reported_range={evidence['start_line']}-{evidence['end_line']}")
                self.assertIn(location, str(raised.exception))
                self.assertIn(expected_reason, str(raised.exception))
        # 路径与行号存在仍不够：这里分别破坏代码正文和规则正文，核对引文不能凭空编造。
        finding_reason = "b.py still needs an assessment."
        tasks.validate_reply(self.reply(["a.py"], incomplete_reason=finding_reason, findings=[self.finding()]),
                             self.request, self.snapshot, tasks.LazySources(self.snapshot))
        for case, key, value, expected_path in (
                ("invented_code_quote", "code_quote", "value = 999999", "a.py"),
                ("invented_rule_quote", "rule_quote", "Invented rule text.", "rules.md")):
            with self.subTest(case=case):
                finding = self.finding()
                finding[key] = value
                with self.assertRaises(Incomplete) as raised:
                    tasks.validate_reply(self.reply(["a.py"], incomplete_reason=finding_reason, findings=[finding]), self.request,
                                         self.snapshot, tasks.LazySources(self.snapshot))
                # 共享引文校验会翻译错误前缀；按当前界面语言取预期值，并核对实际失败的是代码路径还是规则路径。
                self.assertEqual(str(raised.exception), tr('Finding quotation differs from snapshot text: ') + expected_path)

    def test_accepted_partial_survives_adapter_failure_and_resumes_remaining_target(self):
        """test_accepted_partial_survives_adapter_failure_and_resumes_remaining_target() 验证接受部分进度后调用尾部失败仍可续作。

        首次调用只交付 a.py 的结论与调查，feedback 接受后故意抛 ModelFailure，使正常返回的保存路径无法执行。
        故障后直接检查阶段文件，再重新进入同一阶段，要求提示保留旧调查且只把 b.py 列为剩余目标。
        续作完成后合并两目标；剩余目标缩小不禁止审核员为关联取证再次读取已结论文件。
        本例没有 finding 处置，只证明目标结论与调查的可靠保存；发现处置的恢复由下方解除及台账矩阵另验。
        """
        outer = self
        investigation = self.investigation()

        class FailingAfterAnswer:
            """FailingAfterAnswer 在真实反馈接受回包后模拟 adapter 退出失败，不将抛错前的答复改作最终成功。"""

            def run(self, prompt, schema, stage_dir, **options):
                """run() 先提交合法 partial，再抛实际模型调用异常类型。"""
                answer = outer.reply(["a.py"], incomplete_reason="b.py still needs an assessment.", investigation=investigation)
                # 故障发生在 None 之后，才能覆盖“已经接受，但 client.run 尚未正常返回”的保存窗口。
                outer.assertIsNone(options["reply_feedback"](json.dumps(answer)))
                raise ModelFailure("Synthetic adapter exited unsuccessfully after the accepted answer.")

        with self.assertRaises(ModelFailure):
            tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], FailingAfterAnswer())
        # 重新从磁盘读取，而非引用客户端内存；a.py 结论和调查须同时保留，阶段仍未收口。
        saved = tasks.load(self.directory / "stages/reviewer-1.json")
        self.assertEqual([item["path"] for item in saved["assessments"]], ["a.py"])
        self.assertEqual(saved["investigation"], investigation)
        self.assertFalse(saved["complete"])

        class Resumer:
            """Resumer 从生产 prompt 核对保存的调查及剩余目标，再交付该目标的本轮结论。"""

            def run(self, prompt, schema, stage_dir, **options):
                """run() 要求 a.py 已结论且仅 b.py 留待本次审核，完整结果由原聚合器合成。"""
                packet = json.loads(prompt.rsplit("\n", 1)[1])
                # 读盘成功还不代表进度真的交给了下一位调用者，必须检查生产代码生成的恢复提示。
                outer.assertEqual(packet["remaining_targets"], ["b.py"])
                outer.assertEqual(packet["saved_stage_progress"]["concluded_paths"], ["a.py"])
                outer.assertEqual(packet["saved_stage_progress"]["investigation"], investigation)
                answer = outer.reply(packet["remaining_targets"])
                outer.assertIsNone(options["reply_feedback"](json.dumps(answer)))
                return answer

        # 使用同一目录和冻结源恢复；第二次调用只交 b.py，也必须得到包含旧 a.py 结论的阶段结果。
        result = tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], Resumer())
        self.assertTrue(result["complete"])
        self.assertEqual({item["path"] for item in result["assessments"]}, {"a.py", "b.py"})

    def test_accepted_resolution_survives_adapter_failure_without_restoring_old_issue(self):
        """test_accepted_resolution_survives_adapter_failure_without_restoring_old_issue() 验证已接受的旧问题解除不会因调用失败回退。

        先保存旧问题并调用展示发布，再接受它的解除、a.py 无问题结论与新调查，随后让调用失败。
        首审记录作为前序材料进入 cross，首次反证可以正常解除；故障后恢复只交 b.py，不重新交付旧解除。
        此例检查解除记录的保存与交接，不由模拟的反证文字证明业务问题确实已被推翻。
        """
        outer = self
        finding = self.finding()
        original = {
            "assessments": [{"path": "a.py", "status": "issues", "reason": "Earlier finding was retained."},
                            {"path": "b.py", "status": "clear", "reason": "The first reviewer concluded the other target."}],
            "findings": [finding], "resolved": [], "unresolved_ids": [finding["id"]], "round": 1,
            "complete": True, "stage": "reviewer-1", "snapshot_id": self.request["snapshot_id"],
            "investigation": self.investigation("Earlier issue needs counterevidence."),
        }
        # 旧状态先进入阶段文件，再调用生产发布函数生成展示；解除后的磁盘与最终展示都将在故障后核对。
        tasks.save(self.directory / "stages/reviewer-1.json", original)
        tasks.publish_progress(self.directory, "reviewer-1", original, self.snapshot)
        # 先锁住旧问题确实可见，再在解除后检查展示为空，排除“发布函数始终给空列表”也通过测试的情况。
        self.assertEqual(tasks.load(self.directory / "result.json")["partial_findings"], [finding])
        resolution = {"id": finding["id"], "reason": "The frozen source provides sufficient counterevidence to withdraw this finding."}
        investigation = self.investigation("Counterevidence resolves the earlier issue.")

        class FailingAfterResolution:
            """FailingAfterResolution 先交付明确解除和 clear 台账，再模拟同一调用的退出失败。"""

            def run(self, prompt, schema, stage_dir, **options):
                """run() 用真实 feedback 验收旧 ID 交代，不跳过生产的处置与聚合检查。"""
                answer = outer.reply(["a.py"], incomplete_reason="b.py still needs an assessment.",
                                     resolved=[resolution], investigation=investigation)
                # 接受的是同一 ID 的明确处置和更新后的目标状态；尾部失败不能恢复到先前 issues 台账。
                outer.assertIsNone(options["reply_feedback"](json.dumps(answer)))
                raise ModelFailure("Synthetic adapter exited unsuccessfully after the accepted resolution.")

        with self.assertRaises(ModelFailure):
            tasks.run_stage(self.directory, self.request, self.snapshot, "cross", "cross", [original], FailingAfterResolution())
        # 同时核对 finding、resolved、assessment 和调查，避免只保存“解除”却仍显示旧问题或旧目标状态。
        saved = tasks.load(self.directory / "stages/cross.json")
        self.assertFalse(saved["complete"])
        self.assertEqual(saved["findings"], [])
        self.assertEqual(saved["resolved"], [resolution])
        self.assertEqual(saved["assessments"][0]["status"], "clear")
        self.assertEqual(saved["investigation"], investigation)
        self.assertEqual(tasks.load(self.directory / "result.json")["partial_findings"], [])

        class Resumer:
            """Resumer 核对最新解除已进入恢复交接，续作只交付第二目标并保留该处置证据。"""

            def run(self, prompt, schema, stage_dir, **options):
                """run() 从实际恢复包取得解除理由，不能靠预写旧 issues 重新构造结果。"""
                packet = json.loads(prompt.rsplit("\n", 1)[1])
                outer.assertEqual(packet["remaining_targets"], ["b.py"])
                progress = packet["saved_stage_progress"]
                # 旧问题不应在恢复提示中复活，解除也不能只留在磁盘而不交给后续调用。
                outer.assertEqual(progress["findings"], [])
                outer.assertEqual(progress["resolved"], [resolution])
                # 本包完全省略旧解除；恢复后的生产累计台账须沿用它，不能要求重抄或让较早首审意见复活。
                answer = outer.reply(packet["remaining_targets"])
                outer.assertIsNone(options["reply_feedback"](json.dumps(answer)))
                return answer

        result = tasks.run_stage(self.directory, self.request, self.snapshot, "cross", "cross", [original], Resumer())
        self.assertTrue(result["complete"])
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["resolved"], [resolution])
        self.assertEqual(tasks.ledger_counts(result["finding_ledger"])["dismissed_ids"], [finding["id"]])
        self.assertEqual(tasks.ledger_counts(result["finding_ledger"])["conflict_ids"], [])

    def test_saved_complete_checkpoint_remains_reusable_after_publication_failure(self):
        """test_saved_complete_checkpoint_remains_reusable_after_publication_failure() 验证完成检查点已写入后发布失败仍能复用阶段。

        客户端直接正常返回全目标结论，不走反馈保存；生产代码写入 complete 后，在发布摘要处注入 OSError。
        重新进入阶段时，任何客户端调用都使测试失败，以区分复用已保存结果与重新审核后碰巧得到相同结果。
        本例只核对阶段复用，不证明失败的展示摘要已被补发，也不把当前阶段完成当成整轮审核完成。
        """
        outer = self

        class ReturningClient:
            """ReturningClient 正常返回完整目标结论，让故障精确发生在阶段文件保存之后。"""

            def run(self, prompt, schema, stage_dir, **options):
                """run() 从真实 prompt 取得剩余目标，不提前模拟或触发 callback 保存。"""
                packet = json.loads(prompt.rsplit("\n", 1)[1])
                return outer.reply(packet["remaining_targets"])

        # 故障只注入发布，不阻断阶段保存；这个位置留下的 complete 检查点应当比发布错误更早落盘。
        with patch.object(tasks, "publish_progress", side_effect=OSError("Synthetic publication failure.")):
            with self.assertRaises(OSError):
                tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], ReturningClient())
        saved = tasks.load(self.directory / "stages/reviewer-1.json")
        self.assertTrue(saved["complete"])

        class MustNotRun:
            """MustNotRun 使任何重做模型调用直接失败，区分真实 checkpoint 复用与重新得出相同结论。"""

            def run(self, *args, **options):
                """run() 拒绝已经完整保存阶段的重复模型调用。"""
                outer.fail("A complete saved stage must be reusable without another client.run call.")

        # 使用会立即失败的替身排除“恢复时重跑但结果一样”；阶段结果须直接来自已有完整检查点。
        resumed = tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], MustNotRun())
        self.assertTrue(resumed["complete"])
        self.assertEqual(resumed["assessments"], saved["assessments"])

    def test_repeated_feedback_and_final_reply_count_each_call_once(self):
        """test_repeated_feedback_and_final_reply_count_each_call_once() 验证轮次属于客户端调用而不是回包保存次数。

        一次交齐目标时只需一轮；先交 a.py 的 partial、再补 b.py 时需要两轮，两种场景分别使用独立阶段名。
        每次调用先将同一回包提交两次反馈，再正常返回它，回调中的检查点始终未完成，最终收口才完成。
        结尾核对调用数、轮数和停滞数，防止重复接受被计成多轮，或最终重交同一内容被误判为没有进展。
        本例没有 finding，只验证调用轮数幂等，不验证稳定 finding 身份的完成计数幂等。
        """
        # 台账矩阵另核对同单元同结论重交及补充证据：保留补充、完成只计一次，反馈点名已做项与剩余范围。
        # 纯重交不能算新调查；仍在调查后取得有效结论才移出待办，完成后再报调查不能覆盖既有有效结论。
        # 同阶段同执行单元出现相反的有效结论时，台账保留双方原文、理由、证据、来源与顺序，冻结该项自动反复调查。
        # 不得后写覆盖或投票择一；还须验证其他项继续推进、外部复核可读完整相关交接，冲突作为明确缺口而非 clear 或程序崩溃。
        # 第三次重交任一方结论、换会话、跨轮或恢复后仍须保留冻结；后续阶段不得静默解冻，正常首次跨阶段反证另验。
        # 独立首审之间或首审成立、cross 误报是阶段隔离下的正常复核，不能借同单元冲突规则阻断。
        outer = self
        for partial_first in (False, True):
            # False 是一轮完整交付，True 是先部分后完整的两轮交付；独立文件防止两种场景共享已保存状态。
            name = "count-partial" if partial_first else "count-complete"
            with self.subTest(partial_first=partial_first):
                class Reviewer:
                    calls = 0

                    def run(self, prompt, schema, stage_dir, **options):
                        """run() 在同一调用中两次交付相同合法回包，再正常返回同一内容。"""
                        self.calls += 1
                        packet = json.loads(prompt.rsplit("\n", 1)[1])
                        # 只有两轮场景的首次调用保留第二目标；后续按真实提示补齐，用于核对旧目标结论由生产聚合保留。
                        partial = partial_first and self.calls == 1
                        paths = packet["remaining_targets"][:1] if partial else packet["remaining_targets"]
                        answer = outer.reply(paths, incomplete_reason="b.py still needs an assessment." if partial else "")
                        # 同次调用内故意重复两次；每次都读磁盘，才能发现“每保存一次就增加一轮”的错误。
                        for _ in range(2):
                            outer.assertIsNone(options["reply_feedback"](json.dumps(answer)))
                            saved = tasks.load(outer.directory / "stages" / (name + ".json"))
                            outer.assertEqual(saved["round"], self.calls)
                            # 完整候选也只能在回调中保存为未完成，不能把客户端尚未返回误写为已完成阶段。
                            outer.assertFalse(saved["complete"])
                        return answer

                reviewer = Reviewer()
                result = tasks.run_stage(self.directory, self.request, self.snapshot, name, "reviewer", [], reviewer)
                self.assertEqual(reviewer.calls, 2 if partial_first else 1)
                self.assertEqual(result["round"], reviewer.calls)
                # 本轮进展应相对调用起点判断；正常返回重复了回调内容，仍应保留本轮已经取得的进展。
                self.assertEqual(result["stalled_rounds"], 0)
                self.assertTrue(result["complete"])

    def test_accepted_full_reply_is_not_complete_after_call_failure(self):
        """test_accepted_full_reply_is_not_complete_after_call_failure() 区分全目标结论已保存与当前阶段已完成。

        首次调用把两目标完整回包交给反馈接受，随后故意失败；磁盘须保留全部结论，但 complete 仍为 False。
        恢复提示应没有剩余目标，客户端只正常返回空的本包台账；收口后的返回值和磁盘文件都须完整保留旧目标结论。
        因此恢复仍有一次调用，但不要求重新交付两份旧目标结论；这与 complete 已落盘后的直接复用不同。
        """
        # 全部目标已有 assessment 但累计发现仍待核或冲突，由台账矩阵另验；仅凭目标覆盖不能完成阶段。
        # 必须核对旧项和后来新增项的有效去向；冲突可停止该项自动循环，但须保留缺口，不能计为已核实完成。
        outer = self

        class FailingAfterFullReply:
            def run(self, prompt, schema, stage_dir, **options):
                """run() 接受全目标回包后模拟调用尾部失败。"""
                answer = outer.reply(outer.snapshot.target_paths)
                outer.assertIsNone(options["reply_feedback"](json.dumps(answer)))
                # 全覆盖不能替代正常返回后的最终核验，故障必须发生在反馈接受之后、调用返回之前。
                raise ModelFailure("Synthetic failure after an accepted full reply.")

        with self.assertRaises(ModelFailure):
            tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], FailingAfterFullReply())
        # 这里必须同时成立“两个目标都保留”和“阶段未完成”，只检查其中一项无法保护收口边界。
        saved = tasks.load(self.directory / "stages/reviewer-1.json")
        self.assertFalse(saved["complete"])
        self.assertEqual(saved["round"], 1)
        self.assertEqual({item["path"] for item in saved["assessments"]}, set(self.snapshot.target_paths))

        class Finisher:
            calls = 0

            def run(self, prompt, schema, stage_dir, **options):
                """run() 不重新交付旧目标结论，只完成未收口的阶段。"""
                self.calls += 1
                packet = json.loads(prompt.rsplit("\n", 1)[1])
                outer.assertEqual(packet["remaining_targets"], [])
                # 空的是本次新增的目标结论，不是要求清空历史；聚合后仍须满足完整目标覆盖才允许收口。
                return outer.reply([])

        finisher = Finisher()
        result = tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], finisher)
        self.assertEqual(finisher.calls, 1)
        self.assertTrue(result["complete"])
        self.assertEqual(result["round"], 2)
        # 收口成功还不够：比较返回值和重新读盘的台账，排除覆盖核验之后、保存时又把旧结论丢掉的回归。
        self.assertEqual(result["assessments"], saved["assessments"])
        self.assertEqual(tasks.load(self.directory / "stages/reviewer-1.json")["assessments"], saved["assessments"])

    def test_delta_followup_keeps_accepted_resolution_and_accepts_new_finding(self):
        """test_delta_followup_keeps_accepted_resolution_and_accepts_new_finding() 核对合法后包只交新项仍保留旧解除。

        先保存旧问题，再在同一调用中接受它的解除和 a.py 结论，随后提交带 b.py 新发现但遗漏旧 ID 处置的回包。
        后包通过核验后连同 b.py 结论和新调查一起接受；随后尾部失败不能撤销两批累计状态。
        坏结构或坏引用由独立负例核对，不能以旧解除缺席冒充坏包，也不能以引用匹配证明样本文字的语义正确。
        """
        outer = self
        finding = self.finding()
        resolution = {"id": finding["id"], "reason": "Frozen counterevidence withdraws the earlier finding."}
        accepted_notes = self.investigation("The earlier issue has sufficient counterevidence.")
        original = {"assessments": [{"path": "a.py", "status": "issues", "reason": "Earlier finding."},
                                    {"path": "b.py", "status": "clear", "reason": "The other target was reviewed."}],
                    "findings": [finding], "resolved": [], "unresolved_ids": [], "round": 1, "complete": True,
                    "stage": "reviewer-1", "snapshot_id": self.request["snapshot_id"]}
        tasks.save(self.directory / "stages/reviewer-1.json", original)
        # 第二份发现引用真实 b.py 正文，与旧发现 ID 不同，使测试能分别观察保全新项和禁止复活旧项。
        new_finding = {**self.finding(), "id": "reviewer-2:other-value", "path": "b.py", "code_quote": "other = 1"}

        followup_notes = self.investigation("The new finding was checked against b.py.")

        class DeltaFollowup:
            def run(self, prompt, schema, stage_dir, **options):
                """run() 先保存合法解除，再只交付新问题，最后模拟调用失败。"""
                accepted = outer.reply(["a.py"], incomplete_reason="b.py still needs an assessment.",
                                       resolved=[resolution], investigation=accepted_notes)
                outer.assertIsNone(options["reply_feedback"](json.dumps(accepted)))
                # 后包故意不交 resolved：旧解除已接受，新包只负责自己的新发现、目标结论与调查。
                followup = outer.reply(["b.py"], findings=[new_finding],
                                       incomplete_reason="The cross-check still needs a final stage conclusion.",
                                       investigation=followup_notes)
                outer.assertIsNone(options["reply_feedback"](json.dumps(followup)))
                raise ModelFailure("Synthetic failure after accepted delta followup.")

        with self.assertRaises(ModelFailure):
            tasks.run_stage(self.directory, self.request, self.snapshot, "cross", "cross", [original], DeltaFollowup())
        saved = tasks.load(self.directory / "stages/cross.json")
        # 旧 ID 仍明确解除，findings 只含新项；从 prior 合并新发现时不能顺便把较早的旧问题恢复。
        self.assertEqual(saved["resolved"], [resolution])
        self.assertEqual({item["id"] for item in saved["findings"]}, {new_finding["id"]})
        self.assertEqual({item["path"] for item in saved["assessments"]}, {"a.py", "b.py"})
        self.assertEqual(saved["investigation"], followup_notes)
        counts = tasks.ledger_counts(saved["finding_ledger"])
        self.assertEqual(counts["dismissed_ids"], [finding["id"]])
        self.assertEqual(counts["confirmed_ids"], [new_finding["id"]])
        self.assertEqual(counts["conflict_ids"], [])
        self.assertFalse(saved["complete"])

    def test_bad_followup_cannot_replace_accepted_resolution_or_investigation(self):
        """test_bad_followup_cannot_replace_accepted_resolution_or_investigation() 核对增量接收仍整包拒收坏结构与坏引文。

        每个独立阶段先接受同一前序 finding 的首次解除，再只破坏新 finding 的一处引用或必填字段。
        错包不得提交新目标、调查、发现或有效冲突；随后尾部故障也不能撤销较早已接受的解除。
        """
        outer = self
        finding = self.finding()
        resolution = {"id": finding["id"], "reason": "Frozen counterevidence withdraws the earlier finding."}
        notes = self.investigation("Accepted counterevidence remains the current investigation.")
        prior = [{**self.reply(self.snapshot.target_paths, findings=[finding]), "stage": "reviewer-1", "complete": True}]
        for case in ("code_quote", "rule_quote", "missing_field"):
            with self.subTest(case=case):
                name = "cross-bad-" + case
                checkpoint_path = self.directory / "stages" / (name + ".json")
                accepted_on_disk = []

                class BadFollowup:
                    def run(self, prompt, schema, stage_dir, **options):
                        """run() 接受合法处置后交付单点损坏的增量包，直接读盘比较拒收前后状态。"""
                        accepted = outer.reply(["a.py"], resolved=[resolution], investigation=notes,
                                               incomplete_reason="b.py still needs an assessment.")
                        outer.assertIsNone(options["reply_feedback"](json.dumps(accepted)))
                        accepted_on_disk.append(tasks.load(checkpoint_path))
                        new_finding = {**outer.finding(), "id": "reviewer-2:new", "path": "b.py", "code_quote": "other = 1"}
                        if case == "missing_field":
                            del new_finding["baseline_line"]
                        else:
                            new_finding[case] = "This quotation does not occur in the frozen text."
                        invalid = outer.reply(["b.py"], findings=[new_finding],
                                              investigation=outer.investigation("Rejected notes must not replace accepted notes."),
                                              incomplete_reason="The final stage conclusion remains.")
                        message = options["reply_feedback"](json.dumps(invalid))
                        outer.assertIsInstance(message, str)
                        outer.assertIn("baseline_line" if case == "missing_field" else "b.py" if case == "code_quote" else "rules.md", message)
                        # 比较完整读盘对象，防止只保住 resolved 却悄悄接收坏包的目标结论、调查或消息历史。
                        outer.assertEqual(tasks.load(checkpoint_path), accepted_on_disk[0])
                        raise ModelFailure("Synthetic tail failure after a rejected malformed followup.")

                with self.assertRaises(ModelFailure):
                    tasks.run_stage(self.directory, self.request, self.snapshot, name, "cross", prior, BadFollowup())
                saved = tasks.load(checkpoint_path)
                self.assertEqual(saved, accepted_on_disk[0])
                self.assertEqual(saved["resolved"], [resolution])
                self.assertEqual(saved["findings"], [])
                self.assertEqual(saved["investigation"], notes)
                self.assertEqual([item["path"] for item in saved["assessments"]], ["a.py"])
                self.assertEqual(tasks.ledger_counts(saved["finding_ledger"])["conflict_ids"], [])
                self.assertFalse(saved["complete"])

    def test_final_delta_inherits_resolution_accepted_in_the_same_call(self):
        """test_final_delta_inherits_resolution_accepted_in_the_same_call() 验证回调与最终返回共享累计解除，并保留正常收口边界。

        先通过反馈接受 a.py 的解除，再让客户端正常返回只含 b.py、没有该解除的 partial 回包。
        partial 可接受并保留两目标与旧解除，但仍须下一次正常非 partial 返回才完成阶段。
        """
        outer = self
        finding = self.finding()
        resolution = {"id": finding["id"], "reason": "Frozen counterevidence withdraws this finding."}
        original = {"assessments": [{"path": "a.py", "status": "issues", "reason": "Earlier finding."},
                                    {"path": "b.py", "status": "clear", "reason": "The other target was reviewed."}],
                    "findings": [finding], "resolved": [], "unresolved_ids": [], "round": 1, "complete": True,
                    "stage": "reviewer-1", "snapshot_id": self.request["snapshot_id"]}
        tasks.save(self.directory / "stages/reviewer-1.json", original)

        class OmittingFinalReply:
            calls = 0

            def run(self, prompt, schema, stage_dir, **options):
                """run() 回调接受解除后只返回新目标；第二次调用完成阶段，始终不重交旧解除。"""
                self.calls += 1
                if self.calls == 2:
                    saved = tasks.load(outer.directory / "stages/cross.json")
                    outer.assertFalse(saved["complete"])
                    outer.assertEqual({item["path"] for item in saved["assessments"]}, {"a.py", "b.py"})
                    outer.assertEqual(saved["resolved"], [resolution])
                    return outer.reply([])
                answer = outer.reply(["a.py"], incomplete_reason="b.py still needs an assessment.", resolved=[resolution])
                outer.assertIsNone(options["reply_feedback"](json.dumps(answer)))
                return outer.reply(["b.py"], incomplete_reason="Both targets are saved; the stage conclusion remains.")

        client = OmittingFinalReply()
        result = tasks.run_stage(self.directory, self.request, self.snapshot, "cross", "cross", [original], client)
        self.assertTrue(result["complete"])
        self.assertEqual(client.calls, 2)
        saved = tasks.load(self.directory / "stages/cross.json")
        self.assertEqual(saved["resolved"], [resolution])
        self.assertEqual(saved["findings"], [])
        self.assertEqual({item["path"] for item in saved["assessments"]}, {"a.py", "b.py"})
        self.assertEqual(tasks.ledger_counts(saved["finding_ledger"])["dismissed_ids"], [finding["id"]])

    def test_checkpoint_write_failure_does_not_acknowledge_the_reply(self):
        """test_checkpoint_write_failure_does_not_acknowledge_the_reply() 验证检查点无法写入时不能向客户端确认接受。

        新阶段尚无检查点，仅让该阶段文件的 save() 抛 OSError，其它任务文件仍走正常写入路径。
        客户端提交合法且无 finding 的 partial，使故障落在整份进度保存处；反馈若正常返回就立即判测试失败。
        最终要求异常传播且阶段文件不存在，本例不模拟已有文件的原子替换或真实磁盘故障。
        """
        # 台账矩阵将本边界扩展到结论、解除、调查及重复／冲突：各类记录先成功落盘才确认，保存失败不能确认接受。
        outer = self
        original_save = tasks.save
        checkpoint_path = self.directory / "stages/reviewer-1.json"

        def failed_save(path, value):
            """failed_save() 只让阶段检查点写入失败，任务状态文件仍可正常记录。"""
            # 精确选择阶段路径，防止任务启动时写其它记录失败，误充为已经测到了“接受前保存失败”。
            if Path(path) == checkpoint_path:
                raise OSError("Synthetic checkpoint write failure.")
            original_save(path, value)

        class SavingClient:
            def run(self, prompt, schema, stage_dir, **options):
                """run() 写入失败时不应取得正常接受信号。"""
                options["reply_feedback"](json.dumps(outer.reply(["a.py"], incomplete_reason="b.py still needs an assessment.")))
                # feedback 即使返回纠错文字也属于错误地吞掉存储故障，不能只检查它是否返回 None。
                outer.fail("A failed checkpoint write must not acknowledge the candidate.")

        with patch.object(tasks, "save", side_effect=failed_save):
            with self.assertRaisesRegex(OSError, "checkpoint write failure"):
                tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], SavingClient())
        # 测试从无检查点开始，失败写入不能制造一个可供恢复时误信的阶段文件。
        self.assertFalse(checkpoint_path.exists())

    def test_callback_publication_failure_preserves_saved_partial_for_resume(self):
        """test_callback_publication_failure_preserves_saved_partial_for_resume() 验证发布失败不撤销已写入的部分检查点。

        提交无 finding 的 a.py 结论与调查，整份进度保存成功后让发布摘要抛 OSError，反馈不能伪装正常返回。
        磁盘须保留新调查且阶段未完成；恢复提示只剩 b.py，补齐后进入第二轮并正常收口。
        它与写入失败的区别是已有可靠进度，与完成后发布失败的区别是恢复仍需要审核剩余目标。
        """
        # 台账矩阵将本边界扩展到累计结论、解除、调查、重复与冲突；尾部或发布失败都不能抹去已接受状态。
        # 从既有私有任务资料读回相关交付原文、理由、证据、来源和顺序，不能只比较合并后的最后一条记录。
        outer = self
        notes = self.investigation()

        class PublishingClient:
            def run(self, prompt, schema, stage_dir, **options):
                """run() 在回调保存成功后的发布处触发故障。"""
                # 不携带 finding，避免故障先发生在“单独保全发现”的发布处，尚未走到整份检查点保存。
                options["reply_feedback"](json.dumps(outer.reply(
                    ["a.py"], incomplete_reason="b.py still needs an assessment.", investigation=notes)))
                outer.fail("Publication failure must remain a task fault.")

        with patch.object(tasks, "publish_progress", side_effect=OSError("Synthetic checkpoint publication failure.")):
            with self.assertRaises(OSError):
                tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], PublishingClient())
        # 发布异常仍是任务故障，但不能把此前成功写入阶段文件的调查与目标进度一起抹掉。
        saved = tasks.load(self.directory / "stages/reviewer-1.json")
        self.assertEqual(saved["investigation"], notes)
        self.assertFalse(saved["complete"])

        class Resumer:
            def run(self, prompt, schema, stage_dir, **options):
                """run() 从实际交接核对剩余目标，再正常结束。"""
                packet = json.loads(prompt.rsplit("\n", 1)[1])
                # 原 a.py 结论须已参与恢复计算；只检查调查存在不足以证明目标台账也已保存。
                outer.assertEqual(packet["remaining_targets"], ["b.py"])
                return outer.reply(["b.py"])

        result = tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], Resumer())
        self.assertTrue(result["complete"])
        self.assertEqual(result["round"], 2)

    def test_investigation_without_concluded_target_survives_call_failure(self):
        """test_investigation_without_concluded_target_survives_call_failure() 验证尚无目标结论时调查摘要仍可独立保存和交接。

        首次调用只提交带有效源码坐标的调查，反馈接受后故意失败；磁盘中 assessments 仍应为空而调查保留。
        恢复提示须带回同一调查，并仍列出全部目标，防止把有调查或读过源码误当成目标已审完。
        此例验证摘要层的进展，不验证工具读取游标或真实模型能否从某一行继续调查。
        """
        outer = self
        notes = self.investigation()

        class InvestigatingClient:
            def run(self, prompt, schema, stage_dir, **options):
                """run() 仅交付有原文依据的调查，再模拟尾部失败。"""
                # 空 paths 不伪造完成目标；新的调查构成可保存进展，不能要求先交一个虚假文件结论才允许保存。
                outer.assertIsNone(options["reply_feedback"](json.dumps(outer.reply(
                    [], incomplete_reason="Neither target has a conclusion; this reply only checkpoints investigation.",
                    investigation=notes))))
                raise ModelFailure("Synthetic tail failure during investigation.")

        with self.assertRaises(ModelFailure):
            tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], InvestigatingClient())
        # 同时保护“调查已经保存”和“没有目标被自动标为已结论”两件事，阶段也须保持未完成。
        saved = tasks.load(self.directory / "stages/reviewer-1.json")
        self.assertEqual(saved["assessments"], [])
        self.assertEqual(saved["investigation"], notes)
        self.assertFalse(saved["complete"])

        class Resumer:
            def run(self, prompt, schema, stage_dir, **options):
                """run() 接回原调查并保持目标范围，没有凭调查记录生成完成结论。"""
                packet = json.loads(prompt.rsplit("\n", 1)[1])
                # 恢复既要带回摘要，又要留下全部必审目标；仅满足其中一项都会丢失进度或制造覆盖假象。
                outer.assertEqual(packet["saved_stage_progress"]["investigation"], notes)
                outer.assertEqual(packet["saved_stage_progress"]["concluded_paths"], [])
                outer.assertEqual(set(packet["remaining_targets"]), set(outer.snapshot.target_paths))
                return outer.reply(packet["remaining_targets"])

        result = tasks.run_stage(self.directory, self.request, self.snapshot, "reviewer-1", "reviewer", [], Resumer())
        self.assertTrue(result["complete"])


if __name__ == "__main__":
    unittest.main()
