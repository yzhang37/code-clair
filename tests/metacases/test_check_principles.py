#!/usr/bin/env python3
"""test_check_principles.py 离线检查 check_principles.py 怎样摆材料、对答案，不调用模型，也不证明 principles.md 本身有效。"""

import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import check_principles

METACASES = check_principles.read_answers()["metacases"]

PRINCIPLES = "1. 说清因果。\n7. 写一类问题。\n8. 同一判断放一个文件。\n"
ANCHORS = {"generic": ["写一类问题"], "one-file": ["同一判断放一个文件"]}


def result(*lines, status="failed"):
    """result() 模拟检查结果，每个行号代表一条引用该行 Principles 的意见。"""
    findings = [{"material_line": 1, "principle_line": line, "reason": "fixture"} for line in lines]
    return {"status": status, "materials": [{"path": "a.md", "findings": findings}]}


class GradeTests(unittest.TestCase):
    """GradeTests() 防止坏材料因别的原因被打回，或检查没跑完时，仍被算成答对。"""

    def grade(self, principle, expect, outcome):
        return check_principles.grade({"principle": principle, "expect": expect}, ANCHORS, PRINCIPLES, outcome)[0]

    def test_bad_material_counts_only_when_the_tested_principle_rejects_it(self):
        self.assertEqual(self.grade("generic", "reject", result(2)), "match")
        self.assertEqual(self.grade("generic", "reject", result(1, 3)), "mismatch")
        self.assertEqual(self.grade("generic", "reject", result(status="passed")), "mismatch")

    def test_good_material_may_have_other_findings_but_none_from_the_tested_principles(self):
        self.assertEqual(self.grade("generic", "accept", result(1)), "match")
        self.assertEqual(self.grade("generic", "accept", result(3)), "mismatch")

    def test_an_unfinished_check_is_never_an_answer(self):
        self.assertEqual(self.grade("generic", "reject", result(2, status="incomplete")), "unfinished")
        self.assertEqual(self.grade("generic", "accept", None), "unfinished")

    def test_every_metacase_has_material_and_a_known_answer(self):
        self.assertEqual(set(METACASES), {path.name for path in ROOT.iterdir() if path.is_dir() and path.name != "__pycache__"})
        for answer in METACASES.values():
            self.assertIn(answer["principle"], check_principles.read_answers()["principles"])
            self.assertIn(answer["expect"], {"accept", "reject"})

    def test_material_is_placed_where_the_checker_reads_it(self):
        """放错位置时，检查会说没有材料，看起来像没跑完，其实是这里摆错了。"""
        for kind in ("rules", "cases"):
            name = next(name for name, answer in METACASES.items() if answer["material"] == kind)
            seen = []

            def run(command, cwd, **_):
                current = Path(cwd) / ".clarity/current"
                seen.extend(sorted(path.relative_to(current).as_posix() for path in current.rglob("*.md")))
                return SimpleNamespace(stdout="", stderr="")

            with patch.object(check_principles.subprocess, "run", run):
                check_principles.check(name, kind, check_principles.ENGINE, next(iter(check_principles.AGENTS)))
            files = sorted(path.name for path in (ROOT / name).iterdir())
            self.assertEqual(seen, ["rules.md"] if kind == "rules" else ["cases/" + file for file in files])

    def test_the_requested_agent_wins_over_the_environment(self):
        """环境变量优先于项目设置；不一起改掉，用的就会是另一家。"""
        first, second = list(check_principles.AGENTS)[:2]
        name, answer = next(iter(METACASES.items()))
        with patch.dict(os.environ, {"CLAIR_AGENT": first}), \
                patch.object(check_principles.subprocess, "run", return_value=SimpleNamespace(stdout="", stderr="")) as run:
            check_principles.check(name, answer["material"], check_principles.ENGINE, second)
        self.assertEqual(run.call_args.kwargs["env"]["CLAIR_AGENT"], second)

    def test_it_does_not_choose_an_agent_by_itself(self):
        with patch.dict(os.environ), patch.object(sys, "argv", ["check_principles.py"]), patch.object(sys, "stdin", None), \
                patch.object(check_principles, "check", side_effect=AssertionError("must not start")):
            os.environ.pop("CLAIR_AGENT", None)
            with self.assertRaises(SystemExit) as stopped:
                check_principles.main()
        self.assertIn("CLAIR_AGENT", str(stopped.exception.code))


if __name__ == "__main__":
    unittest.main()
