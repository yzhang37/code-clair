"""test_git_review_files.py 验证 Git 普通文件的可读正文继续审核，未审材料独立留账。

离线 ACP 夹具只证明取材、引用和结果编排，不代表真实模型理解了图片或其他二进制资源。
"""

import codecs
import json
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch

import test_first_review as first_fixture
from test_review import FIXED
import review as runner


CLASS_BYTES = (b"\xca\xfe\xba\xbe\x00\x00\x00\x34\x00\x05"
               + b"\x01\x00\x01X\x07\x00\x01\x01\x00\x10java/lang/Object\x07\x00\x03"
               + b"\x00\x21\x00\x02\x00\x04\x00\x00\x00\x00\x00\x00\x00\x00")
BITMAP_BYTES = (struct.pack("<2sIHHI", b"BM", 58, 0, 0, 54)
                + struct.pack("<IiiHHIIiiII", 40, 1, 1, 1, 24, 0, 4, 2835, 2835, 0, 0)
                + b"\x00\x00\xff\x00")


class GitReviewFileTests(unittest.TestCase):
    """GitReviewFileTests() 复用真实安装辅助方法，不继承其他类的测试以免重复采集。

    宿主和离线程序均在临时目录，普通 Git blob 的对象标识来自实际 Git 命令。
    """

    run_command = first_fixture.FirstReviewTests.run_command
    git = first_fixture.FirstReviewTests.git
    initialize = first_fixture.FirstReviewTests.initialize
    new_host = first_fixture.FirstReviewTests.new_host
    commit = first_fixture.FirstReviewTests.commit
    directory_state = first_fixture.FirstReviewTests.directory_state
    fill_rules = first_fixture.FirstReviewTests.fill_rules
    result = first_fixture.FirstReviewTests.result
    calls = first_fixture.FirstReviewTests.calls

    def setUp(self):
        first_fixture.FirstReviewTests.setUp(self)
        self.fill_rules()

    def commit_files(self, message, files):
        """commit_files() 先固定原始字节再提交，二进制和文本走同一真实 Git 快照入口。"""
        for name, content in files.items():
            path = self.host / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.git(self.host, "add", "--update")
        self.git(self.host, "add", "--", *files)
        self.git(self.host, "commit", "-q", "-m", message)
        return self.git(self.host, "rev-parse", "HEAD")

    def review(self, *, baseline=None):
        """review() 使用真实安装后的命令，读取最终记录而不是只看终端的成功字样。"""
        command = [sys.executable, str(self.host / ".clarity/engine/runner/review.py"),
                   "review", "--target", "HEAD", "--baseline", baseline or "HEAD"]
        completed = self.run_command(command, check=False)
        report, directory = self.result()
        return completed, report, directory

    def prompt_calls(self, snapshot):
        return [call for call in self.calls() if call["packet"]["snapshot_id"] == snapshot]

    def snapshot(self, directory):
        request = json.loads((directory / 'request.json').read_text())
        return json.loads((Path(request['snapshot_root']) / 'snapshot.json').read_text())

    def assert_code_stages(self, report, current, baseline):
        """assert_code_stages() 分别核对四个代码阶段的实际交付，未审路径不能靠声称覆盖通过。"""
        calls = self.prompt_calls(report["snapshot_id"])
        self.assertEqual({call["stage"] for call in calls},
                         {"reviewer-1", "reviewer-2", "cross", "summary"})
        for call in calls:
            if call["stage"] == "health":
                continue
            self.assertEqual(call["context"], {"current": current, "baseline": baseline})
            self.assertEqual({path for path, item in call["context_manifest"]["current_files"].items() if item['readable']}, set(current))
            self.assertEqual({path for path, item in call["context_manifest"]["baseline_changed_files"].items() if item['readable']}, set(baseline))

    def assert_unreviewed(self, report, directory, expected):
        """assert_unreviewed() 同时核对输入和结果中的原对象身份，不把未审材料静默从范围抹掉。"""
        self.assertIn(report['status'], {'clear', 'issues', 'not_run'})
        source = self.snapshot(directory)
        limitations = {item['path'] for item in report['limitations']}
        for version, names in expected.items():
            entries = source['files'] if version == 'current' else source['baseline_files']
            tree = source["tree"] if version == "current" else source["baseline_tree"]
            for name in names:
                item = entries.get(name, source['files'].get(name, {}))
                self.assertFalse(item['readable'])
                self.assertEqual(item["oid"], self.git(self.host, "rev-parse", tree + ":" + name))
                self.assertEqual(item["mode"], "100644")
                self.assertTrue(item["reason"])
                self.assertNotIn("text", item)
                if version == "current":
                    self.assertIn(name, limitations)
                    self.assertIn(name, (directory / "report.md").read_text())

    def assert_source_encodings(self, report, directory, expected=None):
        """assert_source_encodings() 核对原编码随输入和实际模型请求交付，不从 UTF-8 投影反推原文件编码。"""
        source = self.snapshot(directory)
        code = [call for call in self.prompt_calls(report["snapshot_id"]) if call["stage"] != "health"]
        self.assertEqual(len(code), 4)
        actual = {version: {path: item['encoding'] for path, item in source[key].items()
                            if item.get('encoding') not in (None, 'utf-8')}
                  for version, key in (('current', 'files'), ('baseline', 'baseline_files'))}
        self.assertEqual(actual, expected or {'current': {}, 'baseline': {}})
        for call in code:
            for version, key in (('current', 'current_files'), ('baseline', 'baseline_changed_files')):
                for path, encoding in actual[version].items():
                    self.assertEqual(call['context_manifest'][key][path]['encoding'], encoding)

    def test_unchanged_class_and_bitmap_do_not_stop_source_review_or_erase_findings(self):
        """test_unchanged_class_and_bitmap_do_not_stop_source_review_or_erase_findings() 以未变资源隔离新门槛，保留原源码质疑。"""
        self.commit_files("Existing compiled and image resources", {
            "compiled.class": CLASS_BYTES, "image.bmp": BITMAP_BYTES,
        })
        completed, report, directory = self.review()
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assert_unreviewed(report, directory,
                               {"current": {"compiled.class", "image.bmp"},
                                "baseline": {"compiled.class", "image.bmp"}})
        self.assertEqual(report["status"], "issues")
        self.assertEqual({item['path'] for item in report['assessments'] if item['status'] != 'not_reviewable'}, {"legacy.py"})
        self.assertTrue(report["findings"])
        self.assertTrue(all(item["path"] == "legacy.py" and item["code_quote"] == "    return values[0]"
                            for item in report["findings"]))
        self.assert_code_stages(report, {"legacy.py": "def first(values):\n    return values[0]\n"}, {})
        self.assert_source_encodings(report, directory)
        before_calls = len(self.calls())
        again, repeated, repeated_directory = self.review()
        self.assertEqual(again.returncode, 1)
        self.assertEqual(repeated["snapshot_id"], report["snapshot_id"])
        self.assertEqual(repeated["limitations"], report["limitations"])
        self.assertEqual(repeated_directory, directory)
        self.assertEqual(len(self.calls()), before_calls)
        self.assertEqual(repeated["status"], "issues")

    def test_added_deleted_and_encoding_changed_resources_retain_both_versions(self):
        """test_added_deleted_and_encoding_changed_resources_retain_both_versions() 保留新旧原对象，文本变二进制时仍交付旧正文。"""
        self.commit_files("Baseline resources", {"removed.class": CLASS_BYTES,
                          "legacy-encoding.txt": "你好".encode("gbk"),
                          "becomes-binary.txt": b"BEFORE = True\n"})
        baseline = self.git(self.host, "rev-parse", "HEAD")
        (self.host / "removed.class").unlink()
        decoded = "ENCODING = '明确字节序'\n"
        self.commit_files("Change resource kinds", {
            "image.bmp": BITMAP_BYTES,
            "legacy-encoding.txt": codecs.BOM_UTF16_LE + decoded.encode("utf-16-le"),
            "becomes-binary.txt": b"\xff\x00\x81\x00",
            "legacy.py": FIXED.encode(),
        })
        completed, report, directory = self.review(baseline=baseline)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assert_unreviewed(report, directory,
                               {"current": {"image.bmp", "becomes-binary.txt"},
                                "baseline": {"removed.class", "legacy-encoding.txt"}})
        self.assertEqual(report["status"], "clear")
        self.assertFalse(report["findings"])
        self.assertEqual({item['path'] for item in report['assessments'] if item['status'] != 'not_reviewable'}, {"legacy.py", "legacy-encoding.txt"})
        self.assert_code_stages(report, {"legacy.py": FIXED, "legacy-encoding.txt": decoded},
                                {"legacy.py": "def first(values):\n    return values[0]\n",
                                 "becomes-binary.txt": "BEFORE = True\n"})
        self.assert_source_encodings(report, directory,
                                     {"current": {"legacy-encoding.txt": "utf-16"}, "baseline": {}})

    def test_unknown_encoding_keeps_raw_identity_and_an_explicit_text_review_limitation(self):
        self.commit_files("Unknown encoded text", {"legacy.py": FIXED.encode(),
                          "legacy-encoding.txt": "你好".encode("gbk")})
        completed, report, directory = self.review()
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assert_unreviewed(report, directory,
                               {"current": {"legacy-encoding.txt"}, "baseline": {"legacy-encoding.txt"}})
        self.assertEqual(report["status"], "clear")
        self.assert_code_stages(report, {"legacy.py": FIXED}, {})
        self.assert_source_encodings(report, directory)

    def test_bom_encoded_text_is_decoded_without_changing_its_git_identity(self):
        """test_bom_encoded_text_is_decoded_without_changing_its_git_identity() 审核已确定编码的正文，原 oid 仍指向原始字节。"""
        decoded = "# 明确编码的源码\ndef identity(value):\n    return value\n"
        baseline, baseline_encoding = None, None
        for encoding, bom in (("utf-16-be", codecs.BOM_UTF16_BE), ("utf-32-le", codecs.BOM_UTF32_LE)):
            with self.subTest(encoding=encoding):
                raw = bom + decoded.encode(encoding)
                commit = self.commit_files("Known BOM " + encoding, {"legacy.py": raw})
                completed, report, directory = self.review(baseline=baseline)
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                self.assertEqual(report["status"], "clear")
                self.assertFalse(report['limitations'])
                source = self.snapshot(directory)
                self.assertEqual(source["files"]["legacy.py"]['oid'], self.git(self.host, "rev-parse", "HEAD:legacy.py"))
                for call in self.prompt_calls(report["snapshot_id"]):
                    if call["stage"] != "health":
                        self.assertEqual(call["context"], {"current": {"legacy.py": decoded},
                                         "baseline": {"legacy.py": decoded} if baseline is not None else {}})
                family = encoding.rsplit("-", 1)[0]
                self.assert_source_encodings(report, directory,
                    {"current": {"legacy.py": family},
                     "baseline": {"legacy.py": baseline_encoding} if baseline is not None else {}})
                baseline, baseline_encoding = commit, family

    def test_all_binary_snapshot_records_unreviewed_files_without_calling_a_model(self):
        (self.host / "legacy.py").unlink()
        self.commit_files("Binary-only snapshot", {"compiled.class": CLASS_BYTES})
        completed, report, directory = self.review()
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assert_unreviewed(report, directory,
                               {"current": {"compiled.class"}, "baseline": {"compiled.class"}})
        self.assertFalse(self.calls())
        self.assertNotEqual(report.get("code_review_status"), "clear")

    def test_selected_git_rules_and_cases_cannot_disappear_when_decoding_fails(self):
        """test_selected_git_rules_and_cases_cannot_disappear_when_decoding_fails() 明确选中的依据解码失败仍须报路径，不能按普通资源跳过。

        同时核对当前和旧版依据；目录选择覆盖案例子路径，不借无法解码的旧版伪造一次正常新增或删除。
        """
        baseline = self.commit_files("Unreadable selected Git materials", {
            "binary-rules.md": CLASS_BYTES, "cases/binary-case.md": BITMAP_BYTES,
        })
        selections = (("basis", "binary-rules.md", "binary-rules.md"),
                      ("basis_selections", "cases", "cases/binary-case.md"))
        for version in ("current", "baseline"):
            if version == "baseline":
                self.commit_files("Readable current Git materials", {
                    "binary-rules.md": self.rule.read_bytes(),
                    "cases/binary-case.md": b"# Current readable case\n",
                })
            for key, selection, path in selections:
                with self.subTest(version=version, selection=selection):
                    config = {"basis_source": "git", key: [selection],
                              "engine_digest": runner.engine_digest({name: file.read_bytes()
                              for name, file in runner.engine_sources(runner.ENGINE).items()})}
                    with patch.object(runner, "create_model") as model:
                        with self.assertRaises(runner.Incomplete) as failure:
                            runner.review(self.host, "HEAD", baseline, config, self.state)
                    self.assertIn(path, str(failure.exception))
                    self.assertIn(runner.tr("Selected review material cannot be decoded reliably: "),
                                  str(failure.exception))
                    model.assert_not_called()
        self.assertFalse(self.calls())


    def test_tracked_unreadable_case_is_an_unreviewed_file_without_blocking_code_stages(self):
        case = '.clarity/current/cases/binary-case.md'
        (self.host / case).write_bytes(BITMAP_BYTES)
        self.git(self.host, 'add', '-f', case)
        self.git(self.host, 'commit', '-q', '-m', 'Unreadable tracked case remains in the target snapshot')
        self.run_command(['make', 'review'], check=False)
        config_path = self.state / 'config.json'
        config = json.loads(config_path.read_text())
        config['basis_selections'] = ['.clarity/current/rules.md', '.clarity/current/cases']
        config['basis_snapshot'][case] = {'text': 7, 'mode': 'invalid-case-mode', 'oid': 'invalid-case-oid'}
        config['basis'].append(case)
        config_path.write_text(json.dumps(config))
        original = config_path.read_bytes()
        completed, report, _ = self.review()
        self.assertEqual(report['status'], 'issues', completed.stdout + completed.stderr)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn(case, {item['path'] for item in report['limitations']})
        self.assertEqual(config_path.read_bytes(), original)
        self.assert_code_stages(report, {'legacy.py': 'def first(values):\n    return values[0]\n'}, {})
        self.assertTrue(report['findings'])

    def test_actual_git_object_read_failure_still_stops_before_model_creation(self):
        """test_actual_git_object_read_failure_still_stops_before_model_creation() 不能把取不到字节的故障伪装成可跳过的内容类型。"""
        actual_git = runner.git

        def failing_git(repo, *arguments, **kwargs):
            if arguments[:2] == ("cat-file", "blob"):
                raise runner.Incomplete("Git input collection failed: synthetic unavailable blob")
            return actual_git(repo, *arguments, **kwargs)

        config = {"engine_digest": runner.engine_digest({name: path.read_bytes()
                  for name, path in runner.engine_sources(runner.ENGINE).items()})}
        with patch.object(runner, "git", side_effect=failing_git), patch.object(runner, "create_model") as model:
            with self.assertRaisesRegex(runner.Incomplete, "unavailable blob"):
                runner.review(self.host, "HEAD", "HEAD", config, self.state)
        model.assert_not_called()


if __name__ == "__main__":
    unittest.main()
